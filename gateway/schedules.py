"""Confirmed owner schedules. No direct network operations, model calls or credential storage.

The caller validates approvals, supplies the current recipient context and wakes the
normal outbox. A fire and its next due time are committed in the same SQLite transaction.
"""

import json
import re
import secrets
import unicodedata
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone

from . import store as storage
from .policy import SENSITIVE, looks_sensitive, requires_confirmation
from .store import StateError, digest

KEY = "schedule_book"
# Modern Asia/Shanghai, including on minimal Python images with no zoneinfo database.
_LOCAL = timezone(timedelta(hours=8), "Asia/Shanghai")
DAY = 86400
WEEK = 7 * DAY
GRACE = 300
_RETRIES = (5, 20, 60)  # Only before an outbox job exists.
_LIMIT = 15
REMINDER = re.compile(r"提醒我[ ：:]*([^\n]+)")
_WEEKDAYS = "一二三四五六日"
HELP = (
    "定时任务使用北京时间，仅发回本人微信。示例\n"
    "定时 10分钟后 提醒我喝水\n"
    "定时 明天 09:00 提醒我开会\n"
    "定时 每天 08:30 汇总行业新闻\n"
    "定时 每周一 09:00 整理上周工作\n"
    "也可以指定 YYYY-MM-DD HH:MM。发「定时列表」查看编号，发「暂停定时 编号」「恢复定时 编号」「取消定时 编号」管理。"
)
_INVALID = "定时任务已变化、过期或不属于当前绑定，请重新查看「定时列表」。"
_ID = re.compile(r"S[0-9A-F]{6}")
_CONTROL = re.compile(
    r"(?:定时(?:任务)?\s*)?(暂停|恢复|取消|停止)(?:定时(?:任务)?)?\s*#?([Ss][0-9A-Fa-f]{6})"
)
_OP = {"暂停": "pause", "恢复": "resume", "取消": "cancel", "停止": "cancel"}
_LABEL = {"create": "创建", "pause": "暂停", "resume": "恢复", "cancel": "取消"}
_CREATE = re.compile(
    r"定时(?:任务)?[ \t]*(?:"
    r"(?P<delay>[0-9]{1,5})[ \t]*(?P<units>分钟|小时)后|"
    r"(?P<day>每天|每日|每周[一二三四五六日天]|今天|明天|后天|[0-9]{4}-[0-9]{1,2}-[0-9]{1,2})[ \t]*"
    r"(?P<h>[0-9]{1,2})[:：](?P<m>[0-9]{2})"
    r")[ \t，,]+(?P<text>.+)"
)
_FIELDS = {"op", "scope", "id", "version", "due", "period", "text"}


def _date(ts):
    return datetime.fromtimestamp(ts, _LOCAL)


def _when(action):
    stamp = _date(action["due"])
    if action["period"] == DAY:
        return stamp.strftime("每天 %H:%M")
    if action["period"] == WEEK:
        return "每周" + _WEEKDAYS[stamp.weekday()] + stamp.strftime(" %H:%M")
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


def _parse_time(m, now):
    if m["delay"] is not None:
        seconds = 60 if m["units"] == "分钟" else 3600
        return now + int(m["delay"]) * seconds, 0
    day = m["day"]
    when = time(int(m["h"]), int(m["m"]))
    today = _date(now).date()
    period = 0
    if day.startswith("每周"):
        weekday = _WEEKDAYS.index(day[-1].replace("天", "日"))
        at = today + timedelta(days=(weekday - today.weekday()) % 7)
        period = WEEK
    elif day in {"每日", "每天"}:
        at = today
        period = DAY
    elif day in {"今天", "明天", "后天"}:
        at = today + timedelta(days={"今天": 0, "明天": 1, "后天": 2}[day])
    else:
        at = date(*map(int, day.split("-")))
    due = int(datetime.combine(at, when, tzinfo=_LOCAL).timestamp())
    return due + period if due <= now else due, period


def _safe(text):
    if not isinstance(text, str) or not 0 < len(text) <= 500 or text != text.strip():
        raise StateError("定时任务内容请限制在 1 至 500 字内。")
    if looks_sensitive(text):
        raise StateError(SENSITIVE)
    if (
        any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in text)
        or text.startswith(("/", "／", "定时", "批准", "确认", "同意", "拒绝", "暂停定时", "恢复定时"))
        or requires_confirmation(text)
    ):
        raise StateError("定时任务仅限个人提醒和只读查询。请勿设置修改、删除、审批或对外发送操作。")


def _visible(text):
    try:
        _safe(text)
    except StateError:
        return "内容已隐藏，仅可取消"
    return text


def _advance(due, period, now):
    if not period or due > now:
        return due
    return due + ((now - due) // period + 1) * period


def _source(scope, sid, due):
    return digest(f"scheduled:{scope}:{sid}:{due}")


class ScheduleBook:
    def __init__(self, store, target):
        self.store = store
        self.db = store.db
        self.target = target

    def _scope(self):
        account = self.store.get("account")
        bound = self.store.get("bound_ms")
        route = self.store.get("cloud_route")
        if (
            not account
            or not account.get("user_id")
            or not account.get("bot_id")
            or not bound
            or (route and route.get("target") != self.target)
        ):
            return None
        return digest(json.dumps([self.target, account["user_id"], account["bot_id"], bound]))

    def _book(self):
        scope = self._scope()
        book = self.store.get(KEY)
        if not scope or not book or book["scope"] != scope:
            return {"scope": scope, "tasks": {}, "retired": []}
        return book

    def count(self):
        return sum(t["state"] == "active" for t in self._book()["tasks"].values())

    def needs_route(self):
        # A one-shot rule becomes done when enqueued, before the reply is sent.
        return any(
            t["state"] == "active" or self._job_state(t) in {"queued", "running", "ready", "sending"}
            for t in self._book()["tasks"].values()
        )

    def _queries_enabled(self, allow_queries):
        return allow_queries and not self.store.get("cloud_auth_rejected")

    def next_delay(self, *, allow_queries=True):
        now = storage.now()
        tasks = self._book()["tasks"]
        queries = self._queries_enabled(allow_queries)
        next_at = min(
            (
                t.get("retry_at", t["due"])
                for t in tasks.values()
                if t["state"] == "active" and (queries or REMINDER.fullmatch(t["text"]))
            ),
            default=now + 60,
        )
        return max(1, min(60, next_at - now))

    def _job_state(self, item):
        if not item.get("job"):
            return None
        row = self.db.execute("SELECT state FROM cloud_jobs WHERE id=?", (item["job"],)).fetchone()
        return row["state"] if row else None

    def _list(self, book):
        entries = book["tasks"]
        if not entries:
            return "当前没有定时任务。发「定时帮助」查看用法。"
        lines = ["定时任务（北京时间）"]
        for sid, item in sorted(entries.items(), key=lambda p: p[1]["due"]):
            state = {"active": "启用", "paused": "暂停", "done": "已到期"}[item["state"]]
            result = item.get("note", "")
            if item.get("job"):
                result = {
                    "queued": "排队中",
                    "running": "处理中",
                    "ready": "待发送",
                    "sending": "发送中",
                    "replied": "接口已受理",
                    "unknown": "结果待核实",
                    "failed": "未成功",
                    "superseded": "已停止",
                }.get(self._job_state(item), "上次记录已过期")
            note = (" · " + result) if result else ""
            text = _visible(item["text"])
            preview = text[:24] + ("…" if len(text) > 24 else "")
            lines.append(f"{sid} {state} · {_when(item)}{note}\n{preview}")
        lines.append("发「暂停定时 编号」「恢复定时 编号」或「取消定时 编号」管理。")
        return "\n".join(lines)

    def propose(self, text):
        """Never mutate here. Only an approved, structured proposal can reach apply()."""
        text = text.strip()
        if text in {"定时帮助", "定时任务帮助", "定时", "定时任务"}:
            return HELP
        if text in {"定时列表", "定时任务列表", "查看定时", "查看定时任务", "我的定时任务"}:
            return self._list(self._book())
        cmd = _CONTROL.fullmatch(text)
        if not cmd and not text.startswith(("定时", "暂停定时", "恢复定时", "取消定时", "停止定时")):
            return None
        book = self._book()
        if not book["scope"]:
            return "请先核对当前绑定和目标会话。"
        tasks = book["tasks"]
        if cmd:
            op, sid = _OP[cmd[1]], cmd[2].upper()
            if sid not in tasks:
                return _INVALID
            item = tasks[sid]
            proposal = {k: item[k] for k in ("due", "period", "text", "version")}
        else:
            m = _CREATE.fullmatch(text)
            if not m:
                return HELP
            try:
                due, period = _parse_time(m, storage.now())
            except (ValueError, OverflowError, OSError):
                return "日期或时间无效，请核对后重发。"
            sid = "S" + secrets.token_hex(3).upper()
            op = "create"
            proposal = {"due": due, "period": period, "text": m["text"].strip(), "version": 0}
        proposal.update(id=sid, scope=book["scope"], op=op)
        try:
            self._check(proposal, book)
        except StateError as exc:
            return str(exc)
        return proposal

    def _check(self, a, book):
        if (
            not isinstance(a, dict)
            or set(a) != _FIELDS
            or not book["scope"]
            or a["scope"] != book["scope"]
            or not isinstance(a["id"], str)
            or not _ID.fullmatch(a["id"])
            or not isinstance(a["op"], str)
            or a["op"] not in _LABEL
            or type(a["due"]) is not int
            or not 0 < a["due"] < 253402214400
            or type(a["period"]) is not int
            or a["period"] not in (0, DAY, WEEK)
            or type(a["version"]) is not int
        ):
            raise StateError(_INVALID)
        if a["op"] != "cancel":
            _safe(a["text"])
        tasks, sid, op = book["tasks"], a["id"], a["op"]
        if op == "create":
            if a["version"] != 0 or sid in tasks or sid in book["retired"]:
                raise StateError(_INVALID)
            if a["due"] <= storage.now():
                raise StateError("设定的时间已过，请重发未来的时间。")
            if len(tasks) >= _LIMIT and not self._evictable(tasks):
                raise StateError("已达 15 项上限，请先取消不再需要的任务。")
            if any(t["text"] == a["text"] and _when(t) == _when(a) for t in tasks.values()):
                raise StateError("已有相同任务，请发「定时列表」核对。")
            return
        item = tasks.get(sid)
        if not item or any(item[k] != a[k] for k in ("due", "period", "text", "version")):
            raise StateError(_INVALID)
        if op == "pause" and item["state"] != "active":
            raise StateError(_INVALID)
        if op == "resume" and (
            item["state"] != "paused" or (not a["period"] and a["due"] <= storage.now())
        ):
            raise StateError(_INVALID)

    def describe(self, action):
        self._check(action, self._book())
        return (
            f"{_LABEL[action['op']]}定时任务 {action['id']}（北京时间）\n"
            f"{_when(action)} · {_visible(action['text'])}\n仅发回本人微信。"
            + ("已发出的消息无法撤回。" if action["op"] in ("pause", "cancel") else "")
        )

    def _evictable(self, tasks):
        return next(
            (
                sid
                for sid, t in tasks.items()
                if t["state"] == "done"
                and self._job_state(t) not in {"queued", "running", "ready", "sending"}
            ),
            None,
        )

    @staticmethod
    def _remove(book, sid):
        del book["tasks"][sid]
        book["retired"] = (book["retired"] + [sid])[-64:]

    def apply(self, action):
        with nullcontext() if self.db.in_transaction else self.db:
            book = self._book()
            self._check(action, book)
            tasks, sid, op = book["tasks"], action["id"], action["op"]
            if op == "create":
                if len(tasks) >= _LIMIT:
                    self._remove(book, self._evictable(tasks))
                item = {k: action[k] for k in ("due", "period", "text")}
                tasks[sid] = item
                item.update(state="active", version=1)
            else:
                item = tasks[sid]
                item["version"] += 1
                if op == "resume":
                    item["due"] = _advance(item["due"], item["period"], storage.now())
                    item["state"] = "active"
                else:
                    if item.get("job"):
                        self.db.execute(
                            """UPDATE cloud_jobs SET state='superseded', data=NULL, updated=?
                               WHERE id=? AND source=? AND state IN ('queued','running','ready')""",
                            (storage.now(), item["job"], _source(book["scope"], sid, item["last_due"])),
                        )
                    item.pop("retry_at", None)
                    item.pop("attempts", None)
                    if op == "cancel":
                        self._remove(book, sid)
                    else:
                        item["state"] = "paused"
            self.store.put(KEY, book)
            label = _LABEL[op]
            suffix = (
                f"。下次 {_date(item['due']):%Y-%m-%d %H:%M:%S}（北京时间）"
                if item["state"] == "active" and op != "cancel"
                else ""
            )
            return f"已{label}定时任务 {sid}{suffix}。"

    def tick(self, enqueue, *, allow_queries=True):
        """Sync enqueue(sid, text, source) returns a job id, or None if not inserted yet.

        The callback must only perform SQL on this connection, never commit, send or call
        the model. Existing cloud_jobs.source and the schedule advance are the dedup fence.
        """
        created = []
        with nullcontext() if self.db.in_transaction else self.db:
            book, now = self._book(), storage.now()
            if not book["scope"] or self.store.get("wechat_expired"):
                return []
            queries = self._queries_enabled(allow_queries)
            dirty = False
            for sid, item in sorted(book["tasks"].items(), key=lambda p: p[1]["due"]):
                if item["state"] != "active" or item.get("retry_at", item["due"]) > now:
                    continue
                if not queries and not REMINDER.fullmatch(item["text"]):
                    continue
                dirty = True
                period = item["period"]
                due = item["due"]
                if period and now - due >= period:
                    due = due + (now - due) // period * period
                    item.pop("attempts", None)
                item.pop("job", None)
                item.pop("retry_at", None)
                if now - due >= GRACE:
                    item["note"] = "错过已跳过"
                elif looks_sensitive(item["text"]) or requires_confirmation(item["text"]):
                    item["note"] = "权限限制"
                    item["state"] = "paused"
                else:
                    source = _source(book["scope"], sid, due)
                    lookup = "SELECT id FROM cloud_jobs WHERE source=?"
                    existing = self.db.execute(lookup, (source,)).fetchone()
                    if existing:
                        item["job"] = existing["id"]
                    else:
                        job = enqueue(sid, item["text"], source)
                        # Even a callback returning None after a dedup conflict must not cause replay.
                        saved = self.db.execute(lookup, (source,)).fetchone()
                        if saved or job:
                            item["job"] = saved["id"] if saved else job
                            created.append(item["job"])
                    if not item.get("job"):
                        n = item.get("attempts", 0)
                        item["note"] = "等待可用的私聊通道"
                        if n < len(_RETRIES):
                            item.update(
                                due=due, attempts=n + 1, retry_at=min(due + GRACE, now + _RETRIES[n])
                            )
                            continue
                        item["note"] = "通道不可用，未提交"
                item["last_due"] = due
                item["version"] += 1
                item.pop("attempts", None)
                if period:
                    item["due"] = due + period
                else:
                    item["state"] = "done"
            if dirty:
                self.store.put(KEY, book)
        return created
