"""Owner-only progress, independent of the durable result and Cloud worker.

Notifications are deliberately ephemeral. The cursor transaction deduplicates
new arrivals, and a restart never replays an earlier progress message.
"""

import asyncio
import time
from collections import deque
from hashlib import sha256
from uuid import UUID

from . import attachments
from . import store as storage
from .ilink import ILinkError, SessionExpired

BLOCKED_AFTER = 0.5
TYPING_RETRY = 2
TYPING_INTERVAL = 5
SEND_LIMIT = 2.0
RECENT_EXPIRY = 30 * 60
PHASES = {
    "preparing": "正在读取附件",
    "connecting": "正在连接 Codex",
    "started": "Codex 正在处理",
    "tool": "Codex 正在使用工具处理任务",
    "responding": "正在整理回复",
}
FAILURES = {
    "approval": "需要在原 Codex 会话中确认，请回到原会话查看。",
    "unknown": "暂时无法确认处理结果，请查看原 Codex 会话，网关不会重复提交。",
    "unavailable": "暂时无法连接 Codex，请稍后再试。",
    "unsafe": "结果无法安全回传，请在原 Codex 会话中查看。",
}


def _wall_ms():
    return time.time_ns() // 1_000_000


def _tick_ms():
    return time.monotonic_ns() // 1_000_000


def run_id(mid):
    # Independent of any account, chat, transport credential or message body.
    return str(UUID(bytes=sha256(mid.encode()).digest()[:16], version=4))


async def wait_event(event, timeout):
    try:
        async with asyncio.timeout(timeout):
            await event.wait()
    except TimeoutError:
        pass


class Feedback:
    def __init__(self, gw):
        self.gw = gw
        self.db = gw.store.db
        self.blocked = {}
        self.failures = deque(maxlen=16)
        self.last_typing_ok = None
        self.latency = None
        self._marks = {}
        self.active = None
        self.phase = None
        self.batch = None
        self.changed = asyncio.Event()
        self.typing_changed = asyncio.Event()

    def reset(self):
        self.last_typing_ok = None
        self.latency = None
        self._marks.clear()
        self.blocked.clear()
        self.failures.clear()
        self.active = self.phase = self.batch = None
        self.changed.set()
        self.typing_changed.set()

    def accept(self, ids):
        """Only retain a one-shot alert for tasks that need the owner's attention."""
        paused = self.gw.device and self.gw.device.state != "signed_in"
        for mid in ids:
            row = self.db.execute("SELECT state FROM cloud_jobs WHERE id=?", (mid,)).fetchone()
            if row and (row["state"] == "review" or (paused and row["state"] == "queued")):
                self.blocked[mid] = time.monotonic() + BLOCKED_AFTER
                self.changed.set()
            else:
                self.blocked.pop(mid, None)

    def start(self, mid, data):
        self.blocked.pop(mid, None)
        self.active = mid
        self.phase = "preparing" if data.get("attachments") else "connecting"
        self.batch = None
        self._marks.clear()
        if data.get("direct_task") and "received_ms" in data:
            self._marks = {
                "queue_ms": max(0, _wall_ms() - data["received_ms"]),
                "begin": _tick_ms(),
            }
        self.typing_changed.set()

    def stage(self, stage):
        if self.active and stage in PHASES:
            self.phase = stage
            if self._marks and stage in ("connecting", "started"):
                self._marks.setdefault(stage, _tick_ms())

    def completed(self, mid, data):
        """Only the last successful attempt goes into its own encrypted outbox row."""
        marks = self._marks
        if mid != self.active or "connecting" not in marks:
            return None
        connect = marks["connecting"]
        started = marks.get("started")
        prepare_ms = connect - marks["begin"] if data.get("attachments") else 0
        return {
            "ingress_ms": data.get("ingress_ms"),
            "queue_ms": marks["queue_ms"] + connect - marks["begin"] - prepare_ms,
            "prepare_ms": prepare_ms,
            "connect_ms": None if started is None else started - connect,
            "process_ms": _tick_ms() - (connect if started is None else started),
            "ready_ms": _wall_ms(),
        }

    def delivered(self, data):
        """Keep only durations. A notice, failed send or unconfirmed image cannot replace them."""
        if timing := data.get("timing"):
            sample = timing.copy()
            sample["send_ms"] = max(0, _wall_ms() - sample.pop("ready_ms"))
            sample["total_ms"] = sum(value or 0 for key, value in sample.items() if key != "ingress_ms")
            self.latency = sample

    def last_duration(self):
        sample = self.latency
        if not sample:
            return "暂无完整耗时记录。下一次任务成功回复后再发「耗时明细」查看。"

        def duration(key):
            ms = sample[key]
            return f"{ms} 毫秒" if ms < 1000 else f"{ms / 1000:.1f} 秒"

        lines = [f"上次任务从网关收到指令到微信接口接受回复，共 {duration('total_ms')}。"]
        lines.append("排队与重试 " + duration("queue_ms"))
        if sample["prepare_ms"]:
            lines.append("准备附件 " + duration("prepare_ms"))
        if sample["connect_ms"] is None:
            lines.append("连接与处理 " + duration("process_ms"))
        else:
            lines.append("连接 Codex " + duration("connect_ms"))
            lines.append("处理任务 " + duration("process_ms"))
        lines.append("发送回复 " + duration("send_ms"))
        if sample["ingress_ms"] is not None:
            lines.append(f"另计微信到网关约 {duration('ingress_ms')}。")
        return "\n".join(lines)

    def stop(self, mid):
        if self.active == mid:
            self.active = self.phase = self.batch = None
            self._marks.clear()
            self.typing_changed.set()

    def progress(self, row):
        if row["state"] == "review":
            return "待审核，请在微信接入服务管理页查看"
        if row["state"] == "running":
            if self.batch and self.gw.av and self.gw.av.delivered == self.batch:
                return "音视频已交给接收器，正在等候分析结果"
            return PHASES.get(self.phase, "任务处理中")
        if self.gw.device and self.gw.device.state != "signed_in":
            if self.gw.device.state == "checking":
                return "正在检查 Codex 登录状态"
            return "任务已排队，请在管理页检查 Codex 登录状态"
        if row["error"] == "busy":
            return "原会话正在处理其他任务，已排队，无需重发"
        ahead = self.db.execute(
            """SELECT count(*) FROM cloud_jobs WHERE rowid<?
               AND (state='running' OR (state='queued' AND created>?))""",
            (row["rowid"], storage.now() - storage.CLOUD_WAIT_LIMIT),
        ).fetchone()[0]
        return f"已排队，前面还有 {ahead} 个任务" if ahead else "正在等待 Codex 接手"

    def _recent_expiries(self, now):
        # Only aggregate counts. The original messages are scrubbed on expiry.
        # Include jobs whose deadline just elapsed before the next cleanup pass.
        bound = self.gw.store.get("bound_ms")
        if not bound:
            return 0
        since = max(bound, self.gw.cloud.start_ms) // 1000
        cutoff = now - storage.CLOUD_WAIT_LIMIT
        return self.db.execute(
            """SELECT count(*) FROM cloud_jobs WHERE created>=:since AND (
                (state='failed' AND error='expired' AND updated>:now-:window AND updated<=:now)
                OR (state IN ('review','queued') AND created>:cutoff-:window AND created<=:cutoff)
                OR (state='ready' AND updated>:cutoff-:window AND updated<=:cutoff))""",
            {"since": since, "now": now, "cutoff": cutoff, "window": RECENT_EXPIRY},
        ).fetchone()[0]

    def summary(self):
        now = storage.now()
        rows = self.db.execute(
            """SELECT rowid,id,created,state,error FROM cloud_jobs
               WHERE state='running' OR (state IN ('queued','review') AND created>?)
               ORDER BY state='running' DESC,state='review',rowid""",
            (now - storage.CLOUD_WAIT_LIMIT,),
        ).fetchall()
        pending = self.gw.store.get("pending_media")
        if rows:
            row = rows[0]
            total = sum(r["state"] == "queued" for r in rows)
            review = sum(r["state"] == "review" for r in rows)
            seconds = max(0, now - row["created"])
            text = f"#{run_id(row['id'])[:4]} {self.progress(row)}。距收到任务已过 {seconds} 秒。"
            text += f"\n排队 {total} 个，待审核 {review} 个。"
        else:
            text = "目前没有正在处理或排队的微信任务。"
        if count := self._recent_expiries(now):
            text += f"\n最近 {RECENT_EXPIRY // 60} 分钟有 {count} 条任务或待发回复已过期，请先在原 Codex 会话核对结果。"
        if pending and pending["until"] > now:
            if pending.get("issues"):
                text += "\n" + attachments.partial_notice(pending, can_upload=bool(self.gw.cloud.inbox))
            elif any("upload" in ref for ref in pending["refs"]):
                text += f"\n另有 {len(pending['refs'])} 个附件等你提问，含已补传的文档。"
            else:
                text += f"\n另有 {len(pending['refs'])} 个附件等你提问，尚未下载。"
        return text

    def details(self, mid):
        if self.gw.poll_state == "expired":
            return None
        row = self.db.execute(
            "SELECT rowid,id,created,state,error,data FROM cloud_jobs WHERE id=? AND state IN ('queued','running','review')",
            (mid,),
        ).fetchone()
        if not row or (
            row["state"] != "running" and row["created"] + storage.CLOUD_WAIT_LIMIT <= storage.now()
        ):
            return None
        data = self.gw.store.open(row["data"])
        account = self.gw.store.get("account")
        if not account or (data["owner"], data["bot"], data["target"]) != (
            account["user_id"],
            account["bot_id"],
            self.gw.cloud.target,
        ):
            return None
        return row, account, data["context"]

    async def send(self, mid, account, context, text):
        gen = self.gw.generation
        try:
            async with asyncio.timeout(SEND_LIMIT):
                await self.gw.ilink.send(
                    account,
                    account["user_id"],
                    context,
                    f"#{run_id(mid)[:4]} {text}",
                    storage.new_id("status"),
                    run_id=run_id(mid),
                )
            return True
        except SessionExpired:
            if self.gw.generation == gen:
                self.gw.expire_wechat()
        except (ILinkError, TimeoutError):
            # An ambiguous notification must never be retried or suppress the answer.
            pass
        return False

    def failure(self, row, data, gen):
        # Isolate optional error notices from the next Cloud turn. Never retain
        # the prompt, file references or diagnostic text.
        if gen == self.gw.generation and self.gw.poll_state != "expired":
            address = {key: data[key] for key in ("owner", "bot", "target", "context")}
            footer = self.gw.cloud.elapsed_footer(row, data)
            self.failures.append((row["id"], address, gen, time.monotonic(), footer))
            self.changed.set()

    async def failed(self, mid, data, gen, when, footer):
        async with self.gw.change_lock:
            if self.gw.generation != gen or self.gw.poll_state == "expired" or time.monotonic() - when > 60:
                return
            row = self.db.execute(
                "SELECT error FROM cloud_jobs WHERE id=? AND state IN ('failed','unknown')", (mid,)
            ).fetchone()
            account = self.gw.store.get("account")
            if (
                row
                and row[0] in FAILURES
                and account
                and (account["user_id"], account["bot_id"], self.gw.cloud.target)
                == (data["owner"], data["bot"], data["target"])
            ):
                await self.send(mid, account, data["context"], FAILURES[row[0]] + footer)

    async def notify_blocked(self, mid):
        async with self.gw.change_lock:
            # The queue, owner or login can change while waiting behind a reply.
            if self.blocked.pop(mid, None) is None:
                return
            info = self.details(mid)
            if not info:
                return
            row, account, context = info
            if row["state"] == "queued" and self.gw.device:
                if self.gw.device.state == "checking":
                    self.blocked[mid] = time.monotonic() + BLOCKED_AFTER
                    return
                if self.gw.device.state == "signed_in":
                    return
            elif row["state"] != "review":
                return
            await self.send(mid, account, context, self.progress(row) + "。")

    async def loop(self):
        while True:
            self.changed.clear()
            if self.failures:
                await self.failed(*self.failures.popleft())
            elif not self.blocked:
                await self.changed.wait()
            else:
                mid = min(self.blocked, key=self.blocked.get)
                delay = self.blocked[mid] - time.monotonic()
                if delay > 0:
                    await wait_event(self.changed, delay)
                else:
                    await self.notify_blocked(mid)

    async def typing_loop(self):
        """Only the active turn owns the native indicator. Serialize stop before the next start."""
        while True:
            self.typing_changed.clear()
            mid, gen = self.active, self.gw.generation
            info = self.details(mid) if mid else None
            if not info or info[0]["state"] != "running":
                await self.typing_changed.wait()
                continue
            _, account, context = info
            await self._indicate(mid, gen, account, context)

    async def _indicate(self, mid, gen, account, context):
        def current():
            # A busy turn may stop and restart with the same id during a request.
            return (
                not self.typing_changed.is_set()
                and self.active == mid
                and self.gw.generation == gen
                and self.gw.poll_state != "expired"
            )

        ticket = stop_ticket = None
        retry = TYPING_RETRY
        try:
            while current():
                if not ticket:
                    ticket = await self.gw.ilink.typing_ticket(account, context)
                    if not current():
                        break
                accepted = False
                if ticket:
                    # A timeout can still mean the server received the start.
                    stop_ticket = stop_ticket or ticket
                    accepted = await self.gw.ilink.typing(account, ticket, True)
                    if not current():
                        break
                self.last_typing_ok = accepted
                if accepted:
                    stop_ticket = ticket
                    retry = TYPING_RETRY
                    await wait_event(self.typing_changed, TYPING_INTERVAL)
                else:
                    # Refresh a missing or rejected ticket only while the turn is alive.
                    ticket = None
                    await wait_event(self.typing_changed, retry)
                    retry = min(30, retry * 2)
        finally:
            if stop_ticket and gen == self.gw.generation and self.gw.poll_state != "expired":
                await self.gw.ilink.typing(account, stop_ticket, False)
