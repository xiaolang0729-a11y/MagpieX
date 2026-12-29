"""Bound owner's short-lived, typed operations. Never turn an approval into a free-form prompt."""

import asyncio
import re
import secrets
from datetime import UTC, datetime, timedelta, timezone

from . import store as storage
from .policy import SENSITIVE, looks_sensitive
from .schedules import ScheduleBook

LIFE = 300
ZONE = timezone(timedelta(hours=8))
DECISION = re.compile(r"(批准|确认|拒绝)\s*([A-Fa-f0-9]{10})")
INVALID = "这条确认已过期、已处理或编号不匹配。没有执行新操作。"
_CARD_HELP = (
    "只在本人私聊中发文字。发「定时帮助」查看定时任务用法，发「排队列表」查看尚未运行的任务。"
    "发「取消排队 Q编号」或「清空排队」可申请撤销。\n"
    "核对对象与影响后，复制回复完整的批准或拒绝指令。有效期最长 5 分钟，以卡片截止时间为准。新申请替代旧申请。"
)
HELP = _CARD_HELP + "付款、授权、修改外部系统或给别人发消息仍须回原 Codex 会话确认。"
OWNER_HELP = _CARD_HELP + "符合条件的新私聊可按原会话权限开发、提交或部署，仍需遵守平台审批规则。"


def _deadline(action, until):
    # Match ScheduleBook._check. Repeating schedules can resume after a missed occurrence.
    if action["op"] == "create" or (action["op"] == "resume" and not action["period"]):
        return min(until, action["due"])
    return until


def clear(store, *, schedules=False):
    store.db.execute("DELETE FROM config WHERE k='owner_approval'")
    if schedules:
        store.db.execute("DELETE FROM config WHERE k IN ('push_route','schedule_book')")


class OwnerOps:
    """All local command mutations join the ingress transaction and cursor advance."""

    def __init__(self, store, target, *, owner_turns=False):
        self.owner_turns = owner_turns
        self.store = store
        self.target = target
        self.book = ScheduleBook(store, target)
        self.changed = asyncio.Event()

    def scope(self, account):
        return storage.digest(
            "\n".join(
                [self.target, account["user_id"], account["bot_id"], str(self.store.get("bound_ms", 0))]
            )
        )

    def _approval(self):
        record = self.store.get("owner_approval")
        if record:
            # Also bound the lifetime of pre-upgrade approvals already stored on disk.
            record["until"] = _deadline(record["action"], record["until"])
        return record

    def _pending(self):
        record = self._approval()
        if record and record["until"] > storage.now():
            return record
        return None

    def summary(self):
        pending = self._pending()
        return {"active": self.book.count(), "approval_until": pending["until"] if pending else 0}

    def expire(self):
        pending = self._approval()
        if pending and pending["until"] <= storage.now():
            self._discard()

    def current_card(self, account, answer):
        pending = self._pending()
        return bool(pending and pending["scope"] == self.scope(account) and answer == self._card(pending))

    def _discard(self):
        self.store.db.execute("DELETE FROM config WHERE k='owner_approval'")

    def _queue(self, account):
        rows = self.store.db.execute(
            "SELECT id,data FROM cloud_jobs WHERE state='queued' ORDER BY rowid LIMIT 11"
        )
        jobs = []
        for row in rows:
            data = self.store.open(row["data"])
            if (data["target"], data["owner"], data["bot"]) != (
                self.target,
                account["user_id"],
                account["bot_id"],
            ):
                continue
            tag = "Q" + storage.digest(row["id"])[:8].upper()
            preview = SENSITIVE if looks_sensitive(data["text"]) else " ".join(data["text"].split())
            if len(preview) > 58:
                preview = preview[:57] + "…"
            jobs.append((row["id"], tag, preview))
        return jobs

    def _drop(self, account, action):
        jobs = self._queue(account)
        ids = action["ids"]
        current = [i for i, _, _ in jobs if action["all"] or i in ids]
        if not current or current != ids:
            return "队列已变化，没有取消任务。请重新查看排队列表。"
        self.store.db.executemany(
            "UPDATE cloud_jobs SET state='superseded',updated=?,data=NULL WHERE id=? AND state='queued'",
            [(storage.now(), i) for i in ids],
        )
        return f"已取消 {len(ids)} 个排队任务，运行中的任务不受影响。"

    def _decide(self, account, match, msg):
        pending = self._pending()
        if (
            not pending
            or not secrets.compare_digest(pending["code"], match[2].upper())
            or pending["scope"] != self.scope(account)
            or msg.get("sent_ms", pending["at"] * 1000) // 1000 < pending["at"] - 3
        ):
            return INVALID
        self._discard()
        if match[1] == "拒绝":
            return "已拒绝，本次申请失效，没有执行操作。"
        action = pending["action"]
        if action.get("op") == "drop":
            return self._drop(account, action)
        try:
            result = self.book.apply(action)
        except storage.StateError as exc:
            return str(exc)
        self.changed.set()
        return result

    def handle(self, account, msg, text):
        # The caller validated the owner and deduplicated the wire message.
        # Do not let an attachment, ASR, quoted text or a tool approve anything.
        if msg.get("sender") != account["user_id"]:
            return None
        if (
            msg.get("attachments")
            or msg.get("media_error")
            or msg.get("native_voice")
            or msg.get("voice_transcript")
        ):
            if DECISION.fullmatch(text):
                return "语音或附件不能授权，请单独发送文字确认。"
            return None
        if match := DECISION.fullmatch(text):
            if msg.get("text", "").strip() != text:
                return "请单独发送完整的批准或拒绝指令，不要追加内容。"
            return self._decide(account, match, msg)
        if re.match(r"^(?:批准|确认|拒绝)\s*[A-Fa-f0-9]{5,}", text):
            return "请单独发送完整的批准或拒绝指令，不要追加内容。"
        if text in {"审批帮助", "确认帮助"}:
            return OWNER_HELP if self.owner_turns else HELP
        if text in {"待确认", "待审批"} or (text in {"确认", "同意", "批准", "拒绝"} and self._pending()):
            pending = self._pending()
            if pending and pending["scope"] == self.scope(account):
                return self._card(pending)
            return "当前没有待确认操作。"
        if text in {"排队列表", "清空排队"} or text.startswith("取消排队"):
            jobs = self._queue(account)
            if not jobs:
                return "目前没有可取消的排队任务。"
            if text == "排队列表":
                return "排队任务（最多显示前 10 个）\n" + "\n".join(f"{tag} {p}" for _, tag, p in jobs[:10])
            if text == "清空排队":
                if len(jobs) > 10:
                    return "排队超过 10 个，先发「排队列表」，按编号单独取消。"
            else:
                tag = text.removeprefix("取消排队").strip().upper()
                jobs = [j for j in jobs if j[1] == tag]
                if len(jobs) != 1:
                    return "没有匹配的唯一任务，请发「排队列表」核对编号。"
            action = {"op": "drop", "all": text == "清空排队", "ids": [i for i, _, _ in jobs]}
            detail = "取消以下排队任务，内容将被清除，不能撤销。不会中止正在执行的任务或删除定时规则。\n"
            detail += "\n".join(f"{tag} {p}" for _, tag, p in jobs)
        else:
            action = self.book.propose(text)
            if not isinstance(action, dict):
                return action
            try:
                detail = self.book.describe(action)
            except storage.StateError as exc:
                return str(exc)
        if len(detail) > 1200 or looks_sensitive(detail):
            return "操作说明过长或包含敏感信息，未发起审批，请检查后重试。"
        now = storage.now()
        until = _deadline(action, now + LIFE)
        if until <= now:
            return "设定的时间已过，请重发未来的时间。"
        record = {
            "at": now,
            "until": until,
            "scope": self.scope(account),
            "action": action,
            "code": secrets.token_hex(5).upper(),
            "detail": detail,
        }
        self.store.put("owner_approval", record)
        return self._card(record)

    @staticmethod
    def _card(pending):
        code = pending["code"]
        expiry = datetime.fromtimestamp(pending["until"], UTC).astimezone(ZONE).strftime("%H:%M:%S")
        return (
            "待本人确认 · 尚未执行\n"
            + pending["detail"]
            + f"\n\n北京时间 {expiry} 前单独回复一行\n批准 {code}\n拒绝 {code}"
        )

    def remember(self, account, context):
        # Never publish or log the opaque iLink context. Remember only when needed.
        if self.book.needs_route():
            self.store.put("push_route", {"scope": self.scope(account), "context": context})
        elif self.store.get("push_route"):
            self.store.db.execute("DELETE FROM config WHERE k='push_route'")

    def prune_route(self):
        if self.store.get("push_route") and not self.book.needs_route():
            self.store.db.execute("DELETE FROM config WHERE k='push_route'")
