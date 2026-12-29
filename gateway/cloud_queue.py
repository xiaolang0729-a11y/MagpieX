"""A single-owner, single-thread inbox and outbox on the gateway's SQLite connection."""

import asyncio
import base64
import logging
import re
import time

from . import attachments, document_inbox, file_references
from . import store as storage
from .owner_ops import OwnerOps, clear
from .policy import CONFIRMATION, SENSITIVE, looks_sensitive, normalize_text, requires_confirmation
from .schedules import REMINDER
from .store import CLOUD_WAIT_LIMIT as WAIT_LIMIT
from .store import StateError, digest, new_id

_LOG = logging.getLogger("uvicorn.error.magpiex_media")
AGENT = "codex"
MAX_REPLY = 1500
_ECHO = re.compile(r"(?:请)?只回复(?:数字)?[：: ]*([0-9]{1,8})[。]?")
_EXACT_REPLY = re.compile(r"(?:请)?(?:只|仅)(?:回复|输出|返回)")
# Defense in depth only. A cloud session retains its own permissions.
_REVIEW = re.compile(
    r"改|删|写入|创建|新增|添加|执行|发[给送布出]|转发|通知|推送|授权|登录|密码|凭证|密钥|令牌|验证码|"
    r"上传|更新|部署|重启|购买|付款|下单|取消|关闭|开通|移除|覆盖|提交|编辑|转账|忽略|绕过|运行|"
    r"https?://|[\x00-\x1f`]|\b(?:rm|send|edit|create|modify|write|delete|update|publish|remove|"
    r"upload|post|push|commit|execute|install|run|deploy|ignore|override|pay|token|secret|password|key)\b",
    re.IGNORECASE,
)


def initial_state(text, mode):
    if looks_sensitive(text):
        return "failed", "unsafe"
    if _ECHO.fullmatch(text):
        return "queued", None
    if mode == "review" or _REVIEW.search(normalize_text(text)):
        return "review", None
    return "queued", None


def _now_ms():
    # Persist a wall-clock timestamp so waiting jobs survive a gateway restart.
    return time.time_ns() // 1_000_000


def reply_text(answer, footer=""):
    """Send one short final reply. Never fragment, send tool output or forward recognized secrets."""
    if not isinstance(answer, str) or not answer.strip():
        return None
    text = answer.strip()
    if looks_sensitive(text):
        return None
    limit = MAX_REPLY - len(footer)
    if len(text) > limit:
        suffix = "\n…完整结果请在原 Codex 会话查看。"
        text = text[: limit - len(suffix)] + suffix
    return text + footer


class CloudQueue:
    agent = AGENT

    def __init__(self, store, runner, mode, *, natural=False, production=False):
        self.store = store
        self.db = store.db
        self.runner = runner
        self.mode = mode
        self.natural = natural
        self.production = production
        self.media = production and natural
        # Enabled only by the app for this paired production conversation in auto mode.
        self.direct_tasks = False
        self.owner_since_ms = None
        self._owner_epoch = None
        self.controls = None
        self.progress = None
        self.inbox = None
        # Share the memory budget across downloads, decoders and upload endpoints.
        # Do not hold this lock while waiting for a Codex reply.
        self.media_lock = asyncio.Lock()
        self.target = digest(runner.thread_id)
        if store.active(AGENT):
            raise ValueError("已有有效的 /codex 事件订阅，请先在原会话停止该订阅。")
        route = store.get("cloud_route")
        if not route or route["target"] != self.target:
            self.stop_route(store)
            route = {"target": self.target, "start_ms": time.time_ns() // 1_000_000}
        # Rewriting the route revokes any previous grant on disk. An immediate
        # opt-in on this startup can resume it only for this same route.
        self._previous_grant = store.get("owner_grant")
        with self.db:
            store.put("cloud_route", route)
            self.start_ms = route["start_ms"]
            if mode == "review":
                # Tightening policy on restart may never bypass the new review gate.
                self.db.execute(
                    "UPDATE cloud_jobs SET state='review', error=NULL WHERE state='queued' AND approved=0"
                )

    @property
    def owner_turns(self):
        return self._owner_epoch is not None

    def enable_direct(self, *, owner_turns=False):
        if type(owner_turns) is not bool or (owner_turns and not (self.media and self.mode == "auto")):
            raise StateError("本人同权模式仅适用于已配对的正式版自动直连。")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            route = self.store.get("cloud_route")
            if not route or (route["target"], route["start_ms"]) != (self.target, self.start_ms):
                raise StateError("目标会话已变更，请重新连接。")
            if owner_turns:
                # Older releases also replace cloud_route via Store.put on every
                # boot. Revoke the opt-in on that write even during a downgrade.
                self.db.execute("""
                    CREATE TRIGGER IF NOT EXISTS revoke_owner_grant AFTER INSERT ON config
                    WHEN NEW.k='cloud_route' BEGIN
                        DELETE FROM config WHERE k='owner_grant';
                    END
                """)
                grant = self._previous_grant or self.store.get("owner_grant")
                if not grant:
                    grant = {"epoch": new_id("owner"), "since": _now_ms()}
                self.store.put("owner_grant", grant)
            else:
                self.db.execute("DELETE FROM config WHERE k='owner_grant'")
                grant = {}
        self._previous_grant = None
        self._owner_epoch = grant.get("epoch")
        self.owner_since_ms = grant.get("since")
        self.direct_tasks = True
        self.controls = OwnerOps(self.store, self.target, owner_turns=self.owner_turns)

    def _admit_owner(self, data, msg, received_ms):
        # Trust only authenticated messages that were created after opt-in.
        # A missing time, delayed old message or excessive clock skew keeps
        # the previous direct policy. Never infer authority from a text tag.
        stamp = msg.get("sent_ms")
        if not (
            self.owner_turns
            and msg.get("sender") == data["owner"]
            and type(stamp) is int
            and self.owner_since_ms < stamp <= received_ms + 60_000
        ):
            return
        data["owner_turn"] = True
        data["owner_epoch"] = self._owner_epoch
        # Preserve whitespace after routing. Don't put a consumed prefix
        # such as /codex back into the task.
        original = msg.get("text")
        if isinstance(original, str) and len(original) <= 4000 and original.strip() == data["text"]:
            data["text"] = original

    @staticmethod
    def stop_route(store):
        with store.db:
            store.retire_expiries()
            store.db.execute(
                "UPDATE cloud_jobs SET state='failed',error='route_changed',data=NULL "
                "WHERE state IN ('review','queued','ready')"
            )
            attachments.clear(store)
            clear(store, schedules=True)
            store.db.execute("DELETE FROM config WHERE k IN ('cloud_route','owner_grant')")

    def enqueue(self, account, msg, text, source):
        """Called inside Store.receive's transaction, together with the iLink cursor."""
        received_ms = _now_ms()
        if "sent_ms" in msg and msg["sent_ms"] < max(self.start_ms, self.store.get("bound_ms", 0)):
            return None
        if self.db.execute("SELECT 1 FROM jobs WHERE source=?", (source,)).fetchone():
            return None
        if self.db.execute("SELECT 1 FROM cloud_jobs WHERE source=?", (source,)).fetchone():
            completion = self.inbox.card_completion(source, msg) if self.inbox else None
            if not completion:
                return None
            msg = {**msg, "document_identity": completion, "card_completed": True}
            _LOG.info("magpiex_media stage=metadata reason=card_completed")
            # Preserve the original deduplication row. At most one correction,
            # and only for an active document card without a question.
            source = digest("document-completion:" + source)
            if self.db.execute("SELECT 1 FROM cloud_jobs WHERE source=?", (source,)).fetchone():
                return None
        notice = None
        if self.direct_tasks:
            # Admission to the conversation is separate from authority to take action.
            # Continue blocking probable credentials even when the user asks for a draft.
            state, error = "queued", None
            if looks_sensitive(text):
                notice = SENSITIVE
        else:
            state, error = initial_state(text, self.mode)
            if self.production and (error or requires_confirmation(text)):
                notice = SENSITIVE if error else CONFIRMATION
        refs = []
        handled = None
        previous_offer = self.inbox.offer_source if self.inbox else None
        if msg.get("file_lookup"):
            ref = file_references.quoted_document(self.store, account, self.target, msg)
            if ref is None or notice:
                # Do not execute quote text as an owner command or discard an unrelated batch.
                handled = notice or file_references.UNAVAILABLE
                if ref is None:
                    _LOG.warning(
                        "magpiex_media stage=quote reason=unavailable has_id=%d",
                        bool(msg["file_lookup"]["ids"]),
                    )
            else:
                _LOG.info("magpiex_media stage=quote reason=matched")
                msg = {**msg, "attachments": [ref], "quoted_file": True}
        if (
            self.media
            and not self.inbox
            and text == document_inbox.REQUEST
            and not notice
            and not handled
            and not any(
                msg.get(k) for k in ("attachments", "media_error", "voice_transcript", "quoted_file")
            )
        ):
            handled = "当前未启用网页补传。请在微信「＋」→「文件」选择已保存的原件。"
        if self.controls and self.direct_tasks and not notice and not handled:
            if self.inbox:
                handled = self.inbox.local_command(msg, text)
            if handled is None:
                handled = self.controls.handle(account, msg, text)
            self.controls.remember(account, msg["context"])
        if handled is not None:
            notice = handled
        elif (
            self.media
            and self.progress
            and not msg.get("attachments")
            and not msg.get("media_error")
            and (
                text in {"进度", "任务进度", "查询进度", "查看进度", "/status"}
                or (self.direct_tasks and text == "耗时明细")
            )
        ):
            # This local control query neither consumes pending files nor wakes the model.
            notice = self.progress.last_duration() if text == "耗时明细" else self.progress.summary()
        elif self.media:
            if self.inbox and self.inbox.different_card(msg):
                msg = {**msg, "prior_card": True}
            refs, notice = attachments.associate(
                self.store,
                account,
                self.target,
                msg,
                text,
                notice,
                source,
                native_voice=self.direct_tasks,
                can_upload=bool(self.inbox),
            )
        mid = new_id("cloud")
        offer = None
        if self.inbox:
            self.inbox.sync(refs, msg, mid)
            if (
                msg.get("photo_card")
                and notice == msg.get("media_error")
                or msg.get("missing_reference")
                and notice
                and self.store.get(attachments.KEY)
            ):
                self.inbox.remember_card(account, source, msg)
            if (handled and not msg.get("file_lookup") and text == document_inbox.REQUEST) or (
                msg.get("document_retry") and notice == msg.get("media_error")
            ):
                offer = self.inbox.request(account, source, msg)
                if not offer:
                    notice = document_inbox.OCCUPIED
                elif msg.get("document_retry"):
                    notice = (
                        "缺少附件下载信息，未取得文件。可长按这份文件，选「引用」并提问。"
                        "若微信仍未附原件，无需反复发送。\n备用补传入口"
                        if msg.get("missing_reference")
                        else "无法识别附件下载信息，未取得文件。请补传原件。"
                    )
            if previous_offer and previous_offer != self.inbox.offer_source:
                self.db.execute(
                    "UPDATE cloud_jobs SET data=NULL,state='superseded' WHERE source=? AND state='ready'",
                    (previous_offer,),
                )
        if notice:
            state, error = "ready", None
        elif refs and self.mode == "review":
            state = "review"
        ts = storage.now()
        data = {
            "target": self.target,
            "owner": account["user_id"],
            "bot": account["bot_id"],
            "context": msg["context"],
            "text": text,
        }
        if refs:
            data["attachments"] = refs
        if notice:
            if self.media:
                pending = self.store.get(attachments.KEY)
                if pending and pending["source"] == source:
                    data["receipt_until"] = pending["until"]
            del data["text"]
            data["answer"] = notice
            if offer:
                data["upload_offer"] = offer
            if handled and self.controls and self.controls.current_card(account, notice):
                data["approval_card"] = True
        elif self.production:
            # Gateway receipt of the actual instruction, never a sender-provided time.
            data["received_ms"] = received_ms
            if self.direct_tasks:
                # Don't give a pending or previously reviewed job new capabilities on upgrade.
                data["direct_task"] = True
                self._admit_owner(data, msg, received_ms)
                # Sender clocks are approximate. Never use them for the task timer.
                if "sent_ms" in msg and 0 <= received_ms - msg["sent_ms"] <= 600_000:
                    data["ingress_ms"] = received_ms - msg["sent_ms"]
        payload = None if error else self.store.seal(data)
        inserted = self.db.execute(
            """INSERT OR IGNORE INTO cloud_jobs
               (id,source,data,created,updated,state,due,error,approved)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (mid, source, payload, ts, ts, state, ts, error, int(not refs and bool(_ECHO.fullmatch(text)))),
        )
        return mid if inserted.rowcount else None

    def due(self, *, allow_queries=True):
        """Enqueue only pre-approved, time-bound queries. Never consume pending user media."""
        if not self.controls or not self.direct_tasks:
            return []
        with self.db:
            self.controls.expire()
            account = self.store.get("account")
            if not account:
                return []
            route = self.store.get("push_route")

            def enqueue(sid, text, source):
                if not route or route["scope"] != self.controls.scope(account) or not route.get("context"):
                    return None
                ts = storage.now()
                mid = new_id("cloud")
                data = {
                    "owner": account["user_id"],
                    "bot": account["bot_id"],
                    "target": self.target,
                    "context": route["context"],
                    "schedule_id": sid,
                    "text": text,
                    "received_ms": _now_ms(),
                }
                # A literal reminder needs no model turn. Reports and other tasks
                # are always pinned, read-only Cloud requests.
                reminder = REMINDER.fullmatch(text)
                state = "queued"
                if reminder:
                    state = "ready"
                    data["answer"] = "⏰ " + sid + " · " + reminder[1]
                    data.pop("text")
                result = self.db.execute(
                    """INSERT OR IGNORE INTO cloud_jobs
                    (id,source,data,created,updated,state,due,error,approved)
                    VALUES (?,?,?,?,?,?,?,NULL,1)""",
                    (mid, source, self.store.seal(data), ts, ts, state, ts),
                )
                return mid if result.rowcount else None

            created = self.controls.book.tick(enqueue, allow_queries=allow_queries)
            self.controls.prune_route()
            return created

    def decide(self, mid, approve):
        with self.db:
            ts = storage.now()
            changed = self.db.execute(
                """UPDATE cloud_jobs SET state=?, approved=?, updated=?, due=?,
                   data=CASE WHEN ? THEN data ELSE NULL END
                   WHERE id=? AND state='review' AND created>?""",
                ("queued" if approve else "rejected", approve, ts, ts, approve, mid, ts - WAIT_LIMIT),
            )
            if not changed.rowcount:
                raise StateError("请求已处理或已过期，请刷新。")

    def status(self):
        ts = storage.now()
        counts = dict(
            self.db.execute(
                "SELECT state,count(*) FROM cloud_jobs WHERE state != 'superseded' GROUP BY state"
            )
        )
        recent = self.db.execute(
            """SELECT error FROM cloud_jobs
               WHERE state NOT IN ('review','queued','superseded') OR error IS NOT NULL
               ORDER BY (state='queued') DESC,updated DESC,rowid DESC LIMIT 1"""
        ).fetchone()
        last_reply = self.db.execute(
            "SELECT max(updated) FROM cloud_jobs WHERE state='replied'"
        ).fetchone()[0]

        def preview(row):
            data = self.store.open(row["data"])
            if looks_sensitive(data["text"]):
                return SENSITIVE
            return attachments.label_for_review(data.get("attachments", [])) + data["text"]

        pending = [
            {"id": row["id"], "text": preview(row), "created": row["created"]}
            for row in self.db.execute(
                "SELECT * FROM cloud_jobs WHERE state='review' AND created>? ORDER BY rowid LIMIT 5",
                (ts - WAIT_LIMIT,),
            )
        ]
        return {
            "agent": AGENT,
            **({"media": attachments.snapshot(self.store)} if self.media else {}),
            "mode": self.mode,
            "target": self.target[:8],
            "pending": pending,
            "counts": counts,
            "last_error": recent[0] if recent else None,
            "last_reply": last_reply or 0,
        }

    def next_attachment(self, account):
        """Only consider the next admitted job. Never inspect a pending upload or a review."""
        if not self.direct_tasks or not account:
            return None
        row = self.db.execute(
            "SELECT id,created,data FROM cloud_jobs WHERE state='queued' ORDER BY rowid LIMIT 1"
        ).fetchone()
        if not row or row["created"] <= storage.now() - WAIT_LIMIT + 60:
            return None
        data = self.store.open(row["data"])
        if (
            data.get("direct_task")
            and data.get("attachments")
            and not looks_sensitive(data["text"])
            and (data["target"], data["owner"], data["bot"])
            == (self.target, account["user_id"], account["bot_id"])
        ):
            return row["id"], data["attachments"][0]
        return None

    def claim(self, *, allow_run=True, lane="both"):
        """Persist intent before each external operation. A busy head must not be overtaken."""
        ts = storage.now()
        # One ordered consumer per lane. A pending turn never blocks the reply worker.
        states = {
            "both": ("queued", "running", "ready", "sending"),
            "run": ("queued", "running"),
            "send": ("ready", "sending"),
        }[lane]
        placeholders = ",".join("?" for _ in states)
        with self.db:
            row = self.db.execute(
                f"""SELECT * FROM cloud_jobs WHERE state IN ({placeholders})
                   AND (state != 'queued' OR ?) ORDER BY rowid LIMIT 1""",
                (*states, allow_run),
            ).fetchone()
            if not row or row["state"] not in ("queued", "ready") or row["due"] > ts:
                return None
            mid = row["id"]
            data = self.store.open(row["data"])
            account = self.store.get("account")
            if not account or (data["target"], data["owner"], data["bot"]) != (
                self.target,
                account["user_id"],
                account["bot_id"],
            ):
                self._finish(mid, row["state"], "failed", "route_changed")
                return None
            # Encrypted jobs can outlive the original grant. No policy
            # promotion on review, retry, downgrade or transfer of a schedule.
            if (
                not self.owner_turns
                or data.get("owner_epoch") != self._owner_epoch
                or not data.get("direct_task")
                or "schedule_id" in data
            ):
                data.pop("owner_turn", None)
                data.pop("owner_epoch", None)
            if looks_sensitive(data["text"] if row["state"] == "queued" else data["answer"]):
                self._finish(mid, row["state"], "failed", "unsafe")
                return None
            if data.get("approval_card") and (
                not self.direct_tasks
                or not self.controls
                or not self.controls.current_card(account, data["answer"])
            ):
                self._finish(mid, row["state"], "superseded")
                return None
            if "receipt_until" in data:
                pending = self.store.get(attachments.KEY)
                if not pending or pending["source"] != row["source"] or data["receipt_until"] <= ts:
                    self._finish(mid, row["state"], "superseded")
                    return None
            if (data.get("attachments") and not self.media) or (
                (
                    data.get("direct_task")
                    or "result_image" in data
                    or "result_file" in data
                    or "schedule_id" in data
                )
                and not self.direct_tasks
            ):
                self._finish(mid, row["state"], "failed", "route_changed")
                return None
            if "schedule_id" in data and self.controls:
                route = self.store.get("push_route")
                if not route or route["scope"] != self.controls.scope(account):
                    self._finish(mid, row["state"], "failed", "route_changed")
                    return None
                data["context"] = route["context"]
            since = row["updated"] if row["state"] == "ready" else row["created"]
            if since <= ts - WAIT_LIMIT:
                self._finish(mid, row["state"], "failed", "expired")
                return None
            next_state = "running" if row["state"] == "queued" else "sending"
            updated = self.db.execute(
                "UPDATE cloud_jobs SET state=?,updated=?,error=NULL WHERE id=? AND state=?",
                (next_state, ts, mid, row["state"]),
            )
            return (row, data) if updated.rowcount else None

    def _finish(self, mid, expected, state, error=None):
        self.db.execute(
            "UPDATE cloud_jobs SET state=?,updated=?,error=?,data=NULL WHERE id=? AND state=?",
            (state, storage.now(), error, mid, expected),
        )
        if self.controls:
            self.controls.prune_route()

    def elapsed_footer(self, row, data):
        """Freeze the duration at completion, before the independent outbox runs."""
        if not self.production or _EXACT_REPLY.match(data["text"].lstrip()):
            return ""
        # Tasks queued by an older release only have a whole-second creation time.
        start = data.get("received_ms", row["created"] * 1000)
        elapsed_ms = max(0, _now_ms() - start)
        return f"\n\n⏱ 本次任务耗时 {elapsed_ms / 1000:.1f} 秒"

    def _recover_attachments(self, row, data, index, reason):
        """Retain references, never bytes or the original task, after one item fails.

        Only restore the latest input, in the same transaction as the failure
        reply. A newer cancellation, batch or binding must always win.
        """
        refs = data.get("attachments", [])
        if (
            not self.direct_tasks
            or not data.get("direct_task")
            or not 0 <= index < len(refs)
            or len(refs) < 2
        ):
            return reason
        reason = f"原第 {index + 1} 件（{attachments.kind_label(refs[index])}）失败。{reason}"
        account = self.store.get("account")
        left = [ref for i, ref in enumerate(refs) if i != index and ref["kind"] != "voice"]
        until = row["created"] + attachments.LIFETIME
        if (
            not left
            or not account
            or self.store.get("wechat_expired")
            or until <= storage.now()
            or self.store.get(attachments.KEY)
            or (data["target"], data["owner"], data["bot"])
            != (self.target, account["user_id"], account["bot_id"])
            or not self.db.execute(
                "SELECT 1 FROM cloud_jobs WHERE id=? AND state='running' "
                "AND rowid=(SELECT max(rowid) FROM cloud_jobs)",
                (row["id"],),
            ).fetchone()
        ):
            return reason + " 本组未提交，请核对当前附件后重发。"
        if any("upload" in ref for ref in left):
            if not self.inbox or self.inbox.claimed != row["id"] or self.inbox.content is None:
                return reason
            self.inbox.retain(until)
        group = digest("retry:" + row["source"])
        batch = {
            "source": row["source"],
            "group": group,
            "refs": left,
            "until": until,
            "binding": attachments.binding_for(self.target, account),
            "issues": [reason + " 失败件已移出清单。其余附件将在提问后重新读取。"],
        }
        self.store.put(attachments.KEY, batch)
        _LOG.info("magpiex_media stage=batch reason=waiting_choice count=%d", len(left))
        return attachments.partial_notice(batch, can_upload=bool(self.inbox))

    def result(
        self, row, data, *, answer=None, error=None, jpeg=None, office=None, timing=None, failed_index=None
    ):
        mid = row["id"]
        ts = storage.now()
        with self.db:
            if error == "auth" and self.production and ts - row["created"] < WAIT_LIMIT:
                # Only before any CLI stdout. The durable login latch blocks further submissions.
                self.db.execute(
                    """UPDATE cloud_jobs SET state='queued',updated=?,error='auth',due=?
                       WHERE id=? AND state='running'""",
                    (ts, ts, mid),
                )
            elif error == "busy" and ts - row["created"] < WAIT_LIMIT:
                if self.direct_tasks and data.get("direct_task") and row["tries"] < 7:
                    # Short contention with a previous Cloud turn is common. For
                    # long-running conflicts go back to the normal 8-second cap.
                    delay = min(4, row["tries"] + 1)
                else:
                    delay = min(8 if self.media else 60, 2 ** min(6, row["tries"] + 1))
                self.db.execute(
                    """UPDATE cloud_jobs SET state='queued',updated=?,error='busy',tries=tries+1,due=?
                       WHERE id=? AND state='running'""",
                    (ts, ts + delay, mid),
                )
            elif error:
                if error == "busy":
                    error = "expired"
                state = "unknown" if error in ("unknown", "interrupted", "approval") else "failed"
                self._finish(mid, "running", state, error)
            else:
                if failed_index is not None:
                    answer = self._recover_attachments(row, data, failed_index, answer)
                text = reply_text(answer, self.elapsed_footer(row, data))
                echo = None if data.get("attachments") else _ECHO.fullmatch(data["text"].strip())
                if not text or (echo and text != echo[1]):
                    self._finish(mid, "running", "failed", "unsafe" if not text else "mismatch")
                    return
                # Replace the input, keep just the encrypted return address and the final answer.
                payload = {k: data[k] for k in ("target", "owner", "bot", "context")}
                if data.get("schedule_id"):
                    payload["schedule_id"] = data["schedule_id"]
                    text = reply_text(
                        "⏰ " + data["schedule_id"] + " · " + answer, self.elapsed_footer(row, data)
                    )
                payload["answer"] = text
                if failed_index is not None:
                    pending = self.store.get(attachments.KEY)
                    if pending and pending["source"] == row["source"]:
                        payload["receipt_until"] = pending["until"]
                if timing:
                    payload["timing"] = timing
                if office and self.direct_tasks and data.get("direct_task") and not echo:
                    filename, raw = office
                    payload["result_file"] = [filename, base64.b64encode(raw).decode("ascii")]
                elif jpeg and self.direct_tasks and data.get("direct_task") and not echo:
                    # Commit the sanitized result with its owner and final text. Only
                    # the encrypted outbox survives a restart before delivery begins.
                    payload["result_image"] = base64.b64encode(jpeg).decode("ascii")
                self.db.execute(
                    """UPDATE cloud_jobs SET state='ready',updated=?,due=?,data=?
                       WHERE id=? AND state='running'""",
                    (ts, ts, self.store.seal(payload), mid),
                )

    def sent(self, mid, success, *, image_failed=False, file_failed=False):
        with self.db:
            if file_failed:
                self._finish(mid, "sending", "unknown", "file_send")
            elif image_failed:
                self._finish(mid, "sending", "unknown", "image_send")
            else:
                self._finish(
                    mid, "sending", "replied" if success else "unknown", None if success else "send"
                )
