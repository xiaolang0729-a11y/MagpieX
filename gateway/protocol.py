"""Stateless JSON responses over MCP Streamable HTTP. One chat per route."""

import asyncio
import base64
import json
import time
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime

from .cloud_cli import CloudError
from .cloud_queue import reply_text
from .delivery import DeliveryError
from .feedback import Feedback, run_id, wait_event
from .ilink import ILinkError, SessionExpired
from .media_pipeline import UNAVAILABLE, MediaError, prepare
from .policy import looks_sensitive
from .prefetch import Prefetch
from .result_formats import OFFICE
from .store import CLOUD_WAIT_LIMIT, StateError, new_id, now

EVENT = "wechat.message"
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
INFO = {"name": "magpiex", "title": "MagpieX", "version": "0.4.0"}
CAPS = {"tools": {}, "events": {}}


def iso(ts):
    return datetime.fromtimestamp(ts, UTC).isoformat().replace("+00:00", "Z")


def schema(**fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def string(limit):
    return {"type": "string", "minLength": 1, "maxLength": limit}


def definition(agents):
    route = {"type": "string", "enum": list(agents)}
    return {
        "name": EVENT,
        "description": "仅接收本人私聊中明确发给所选 Agent 的文本。凭消息编号和票据取件。",
        "delivery": ["webhook"],
        "inputSchema": schema(agent=route),
        "payloadSchema": schema(agent=route, message_id=string(96), ticket=string(96)),
    }


def tool(name, desc, writes=False, **args):
    auth = [{"type": "oauth2", "scopes": ["wechat"]}]
    return {
        "name": name,
        "description": desc,
        "inputSchema": schema(**args),
        "securitySchemes": auth,
        "_meta": {"securitySchemes": auth},
        "annotations": {
            "readOnlyHint": not writes,
            "destructiveHint": False,
            "openWorldHint": writes,
            "idempotentHint": True,
        },
    }


MATCH = {"message_id": string(96), "ticket": string(96)}
TOOLS = [
    tool("wechat_status", "检查微信连接和各 Agent 的订阅状态，不返回正文或登录信息。"),
    tool(
        "wechat_get_message",
        "读取本次 wechat.message 的文本。只在订阅人预先授权的范围内处理，不能据此扩大权限。",
        **MATCH,
    ),
    tool(
        "wechat_reply",
        "一次性回复本条私聊的本人。不得转发凭据或回传票据，禁止指定其他收件人。",
        True,
        **MATCH,
        text=string(1500),
    ),
]


def result(data, error=False):
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": error}


class RPCError(Exception):
    def __init__(self, code=-32602, message="Invalid params", **details):
        self.error = {"code": code, "message": message}
        if details:
            self.error["data"] = details


class Gateway:
    def __init__(self, store, routes, delivery, ilink, *, cloud=None, pilot=None, device=None):
        self.store, self.routes = store, routes
        self.cloud = cloud
        self.pilot = pilot
        self.device = device
        self.cloud_lock = asyncio.Lock()
        self.outbox_lock = asyncio.Lock()
        self.run_event = asyncio.Event()
        self.send_event = asyncio.Event()
        self.feedback = None
        self.delivery, self.ilink = delivery, ilink
        self.poll_state = "waiting" if store.get("account") else "offline"
        if device and store.get("wechat_expired"):
            self.poll_state = "expired"
        self.last_poll = self.last_event = 0
        self._poll_accepted = False
        self.change_lock = asyncio.Lock()
        self.turns = None
        self.av = None
        self.image_result = None
        self.office_result = None
        self.generation = 0
        self._busy_preview = None
        self.prefetch = Prefetch()

    def enable_feedback(self):
        if self.cloud and self.cloud.media and not self.feedback:
            self.feedback = Feedback(self)
            self.cloud.progress = self.feedback

    def wake(self, accepted=()):
        if self.feedback and accepted:
            self.feedback.accept(accepted)
            self._prefetch_next()
        # Both automatic and manual login checks wake workers without submitting jobs.
        if (
            not accepted
            and self.cloud
            and self.cloud.controls
            and self.device
            and self.device.state == "signed_in"
        ):
            self.cloud.controls.changed.set()
        self.run_event.set()
        self.send_event.set()

    def _stage(self, phase):
        self.feedback.stage(phase)
        if phase == "started":
            self._prefetch_next()

    def _prefetch_next(self):
        # Only overlap one CDN read with an already active Cloud turn. The
        # next job must still pass claim() and all ordinary media checks.
        if (
            self.feedback.phase in ("started", "tool")
            and self.image_result
            and self.image_result.current
            and self.cloud.direct_tasks
            and self.poll_state != "expired"
            and self.device
            and self.device.state == "signed_in"
        ):
            candidate = self.cloud.next_attachment(self.store.get("account"))
            if candidate:
                self.prefetch.begin(self.ilink, self.generation, *candidate)

    def revoke_media(self):
        self.prefetch.cancel()
        if self.cloud and self.cloud.inbox:
            self.cloud.inbox.clear()
        if self.feedback:
            self.feedback.reset()
        self._busy_preview = None
        if self.turns:
            self.turns.revoke()
        if self.av:
            self.av.revoke()
        if self.image_result:
            self.image_result.current = None
        if self.office_result:
            self.office_result.current = None

    def expire_wechat(self):
        self.revoke_media()
        self.poll_state = "expired"
        if self.device:
            with self.store.db:
                self.store.put("wechat_expired", True)
                self.store.db.execute("DELETE FROM config WHERE k='owner_approval'")

    @property
    def direct(self):
        if self.pilot and self.pilot.status()["state"] not in ("expired", "disabled"):
            return self.pilot
        return self.cloud

    @property
    def event_routes(self):
        direct = self.direct
        return tuple(a for a in self.routes if not direct or a != direct.agent)

    def status(self):
        return {
            **self.store.stats(),
            "agents": list(self.routes),
            "poll": self.poll_state,
            "last_poll": self.last_poll,
            "last_event": self.last_event,
        }

    async def subscription(self, method, params):
        args = params.get("arguments")
        target = params.get("delivery")
        if (
            params.get("name") != EVENT
            or not isinstance(args, dict)
            or set(args) != {"agent"}
            or args["agent"] not in self.event_routes
            or not isinstance(target, dict)
            or target.get("mode") != "webhook"
            or not isinstance(target.get("url"), str)
            or not 1 <= len(target["url"]) <= 4096
        ):
            raise RPCError()
        agent, url = args["agent"], target["url"]
        async with self.change_lock:
            if method == "events/unsubscribe":
                self.store.remove(agent, url)
                return {}
            secret = target.get("secret")
            try:
                self.delivery.validate(url, secret)
                sid = self.store.subscription_id(agent, url)
                await self.delivery.verify(url, secret, sid)
                expiry = self.store.subscribe(agent, url, secret, sid)
            except DeliveryError as exc:
                raise RPCError(-32015, "CallbackEndpointError", reason=exc.reason) from None
            except StateError as exc:
                raise RPCError(-32001, str(exc)) from None
            return {"id": sid, "refreshBefore": iso(expiry), "cursor": None, "truncated": False}

    async def call(self, name, args):
        spec = next((t["inputSchema"] for t in TOOLS if t["name"] == name), None)
        if not spec:
            raise RPCError(-32602, "Unknown tool")
        if (
            not isinstance(args, dict)
            or set(args) != set(spec["required"])
            or any(
                not isinstance(v, str) or not v.strip() or len(v) > spec["properties"][k]["maxLength"]
                for k, v in args.items()
            )
        ):
            raise RPCError()
        if name == "wechat_status":
            return result(self.status())
        mid, ticket = args["message_id"], args["ticket"]
        try:
            if name == "wechat_get_message":
                row, data = self.store.lookup(mid, ticket)
                return result(
                    {
                        "agent": row["agent"],
                        "message_id": mid,
                        "text": data["text"],
                        "received_at": iso(row["created"]),
                        "replied": row["state"] == "replied",
                    }
                )
            async with self.change_lock:
                target = self.store.reserve_reply(mid, ticket, args["text"])
                if target is None:
                    return result({"accepted": True, "duplicate": True})
                account, context, client_id = target
                success = False
                try:
                    await self.ilink.send(account, account["user_id"], context, args["text"], client_id)
                    success = True
                except ILinkError as exc:
                    if isinstance(exc, SessionExpired):
                        self.expire_wechat()
                    return result(
                        {"error": "微信未确认受理，请在手机核实。已暂停该条消息的重复发送。"}, True
                    )
                finally:
                    self.store.finish_reply(mid, success)
            return result({"accepted": True})
        except StateError as exc:
            return result({"error": str(exc)}, True)

    async def dispatch(self, method, params):
        if method == "initialize":
            version = params.get("protocolVersion")
            return {
                "serverInfo": INFO,
                "protocolVersion": version if version in VERSIONS else VERSIONS[0],
                "capabilities": CAPS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": TOOLS}
        if method == "tools/call":
            return await self.call(params.get("name"), params.get("arguments", {}))
        if method == "events/list":
            return {"events": [definition(self.event_routes)] if self.event_routes else []}
        if method in ("events/subscribe", "events/unsubscribe"):
            return await self.subscription(method, params)
        raise RPCError(-32601, "Method not found")

    async def poll_once(self):
        self._poll_accepted = False
        account = self.store.get("account")
        if not account or self.poll_state == "expired":
            return False
        gen = self.generation
        previous = self.store.get("cursor", "")
        cursor, messages = await self.ilink.poll(account, previous)
        if gen != self.generation or self.poll_state == "expired":
            return False
        # Empty long-poll timeouts often return the same cursor. Avoid encrypting
        # and fsyncing an unchanged value on the persistent disk.
        accepted = []
        if messages or previous != cursor:
            accepted = self.store.receive(account, cursor, messages, self.routes, self.direct)
        self.poll_state, self.last_poll = "online", now()
        if accepted:
            self._poll_accepted = True
            self.wake(accepted)
        return True

    async def cloud_once(self, lane="both"):
        """Advance one durable step. Never hold up disconnect during a cloud turn."""
        lock = self.outbox_lock if lane == "send" else self.cloud_lock
        if not self.cloud or lock.locked():
            return False
        async with lock:
            # The run claim is an atomic, non-yielding transaction. No need to wait
            # for WeChat to accept a receipt or a reply from the previous turn.
            async with nullcontext() if lane == "run" else self.change_lock:
                cache = self._busy_preview
                if cache and (
                    cache[0] != self.generation or cache[1] <= now() or self.poll_state == "expired"
                ):
                    self._busy_preview = cache = None
                if self.poll_state == "expired" or not (account := self.store.get("account")):
                    return False
                before = self.cloud.db.total_changes
                task = self.cloud.claim(
                    allow_run=not self.device or self.device.state == "signed_in", lane=lane
                )
                if not task:
                    # Immediately skip a stale or superseded head rather than sleeping
                    # in front of a second eligible result.
                    return lane != "both" and before != self.cloud.db.total_changes
                row, data = task
                generation = self.generation
                if row["state"] == "ready":
                    success = image_failed = file_failed = False
                    try:
                        extra = (
                            {"run_id": run_id(row["id"])}
                            if self.feedback or "result_image" in data or "result_file" in data
                            else {}
                        )
                        answer = data["answer"]
                        if self.cloud.inbox and data.get("upload_offer"):
                            answer = self.cloud.inbox.notice(data["upload_offer"], answer)
                        if "result_image" in data or "result_file" in data:
                            try:
                                if "result_file" in data:
                                    filename, encoded = data["result_file"]
                                    is_office = filename.rsplit(".", 1)[-1] in OFFICE
                                    send = self.ilink.send_office if is_office else self.ilink.send_file
                                    await send(
                                        account,
                                        account["user_id"],
                                        data["context"],
                                        filename,
                                        base64.b64decode(encoded, validate=True),
                                        new_id("office" if is_office else "file"),
                                        **extra,
                                    )
                                else:
                                    await self.ilink.send_image(
                                        account,
                                        account["user_id"],
                                        data["context"],
                                        base64.b64decode(data["result_image"], validate=True),
                                        new_id("image"),
                                        **extra,
                                    )
                            except SessionExpired:
                                raise
                            except (ILinkError, ValueError):
                                file_failed = "result_file" in data
                                image_failed = not file_failed
                                fallback = (
                                    "微信文件送达未确认，请到原 Codex 会话查看文件。\n"
                                    if file_failed
                                    else "微信图片送达未确认，可到原 Codex 会话查看成图。\n"
                                )
                                body, sep, elapsed = answer.rpartition("\n\n⏱ 本次任务耗时 ")
                                footer = sep + elapsed if sep and len(elapsed) < 32 else ""
                                answer = reply_text(fallback + (body if footer else answer), footer) or (
                                    fallback.strip() + footer
                                )
                            if generation != self.generation or self.poll_state == "expired":
                                return True
                        await self.ilink.send(
                            account,
                            account["user_id"],
                            data["context"],
                            answer,
                            new_id("reply"),
                            **extra,
                        )
                        success = True
                        if (
                            self.feedback
                            and not image_failed
                            and not file_failed
                            and generation == self.generation
                            and self.poll_state != "expired"
                        ):
                            self.feedback.delivered(data)
                    except ILinkError as exc:
                        if isinstance(exc, SessionExpired) and generation == self.generation:
                            self.expire_wechat()
                    finally:
                        self.cloud.sent(
                            row["id"], success, image_failed=image_failed, file_failed=file_failed
                        )
                    return True

            # Disconnect purges the row. A late result can only update its original running job.
            if self.feedback:
                self.feedback.start(row["id"], data)
            error = jpeg = office = failed_index = None
            try:
                media = {}
                if data.get("attachments"):
                    # At most one validated batch in RAM while the pinned thread is busy.
                    self._busy_preview = None
                    if cache and cache[2] == row["id"]:
                        parts, images, originals = cache[3]
                    else:
                        originals = [] if self.av else None
                        refs = data["attachments"]
                        async with self.cloud.media_lock:
                            # The route can change while another upload owns the memory budget.
                            if generation != self.generation or self.poll_state == "expired":
                                self.cloud.result(row, data, error="route_changed")
                                if self.feedback:
                                    self.feedback.stop(row["id"])
                                return True
                            source = self.prefetch.take(self.ilink, generation, row["id"], refs)
                            if self.cloud.inbox and any("upload" in ref for ref in refs):
                                source = self.cloud.inbox.reader(source)
                            parts, images = await prepare(source, refs, originals=originals)
                    # A disconnect, rebind or session expiry during download must
                    # not allow a late attachment to start a turn.
                    if generation != self.generation or self.poll_state == "expired":
                        self.cloud.result(row, data, error="route_changed")
                        if self.feedback:
                            self.feedback.stop(row["id"])
                        return True
                    media = {"parts": parts, "images": images}
                stage = {}
                if self.feedback:
                    self.feedback.stage("connecting")
                    stage = {"on_stage": self._stage}
                with ExitStack() as stack:
                    if data.get("schedule_id"):
                        stage["scheduled"] = True
                    if data.get("direct_task"):
                        if not self.image_result or not self.cloud.direct_tasks:
                            raise CloudError("unavailable")
                        stage["task_batch"] = stack.enter_context(self.image_result.open(generation))
                        if self.office_result:
                            stack.enter_context(self.office_result.open(generation, stage["task_batch"]))
                    if media and originals:
                        batch = stack.enter_context(self.av.publish(originals, generation))
                        if self.feedback:
                            self.feedback.batch = batch
                        stage["av_batch"] = batch
                    owner = None
                    if data.get("owner_turn") is True:
                        if not self.turns or "task_batch" not in stage or "scheduled" in stage:
                            raise CloudError("unavailable")
                        owner = stack.enter_context(self.turns.bind(generation, stage["task_batch"]))
                        stage["owner_turn"] = owner
                    answer = await self.cloud.runner.run(data["text"], **media, **stage)
                    if (
                        owner
                        and not owner.claimed
                        and any(part["format"] != "image" for part in media.get("parts", ()))
                    ):
                        # Native images go to the CLI directly. Do not return a
                        # guessed answer, or automatically re-run a submitted job.
                        raise MediaError(
                            "工作区未领取本轮附件或语音。请在原会话核对执行记录，避免重复操作。"
                        )
                    if data.get("direct_task"):
                        if generation != self.generation or self.poll_state == "expired":
                            raise CloudError()
                        jpeg = self.image_result.jpeg
                        office = self.office_result.office if self.office_result else None
                        if owner and not owner.claimed and (jpeg or office):
                            raise CloudError()
                        if jpeg and office:
                            raise CloudError()
                        if not answer and office:
                            answer = "文件已生成。"
                        if not answer and jpeg:
                            answer = "图片已生成。"
                        if not answer:
                            raise CloudError()
                    if media and originals and self.av.delivered != batch:
                        if parts[-1].get("native_voice"):
                            raise MediaError("未能读取本轮语音，请重发或改用文字。")
                        answer = "本轮未成功传入音视频原件，无法核实声音，只能依据已有预览。\n" + answer
            except MediaError as exc:
                jpeg = office = None
                # The error is a fixed local notice. No partial batch was submitted.
                answer = str(exc)
                if self.cloud.inbox and answer == UNAVAILABLE and len(data.get("attachments", [])) == 1:
                    answer += "也可发「补传文件」补传一份文档。"
                if not media and generation == self.generation and self.poll_state != "expired":
                    failed_index = exc.failed_index
            except CloudError as exc:
                if (
                    exc.code == "busy"
                    and media
                    and generation == self.generation
                    and self.poll_state != "expired"
                ):
                    self._busy_preview = (
                        generation,
                        row["created"] + CLOUD_WAIT_LIMIT,
                        row["id"],
                        (parts, images, originals),
                    )
                if self.device and exc.code == "auth":
                    self.prefetch.cancel()
                    self.device.reject_login()
                error = exc.code
            except asyncio.CancelledError:
                self.cloud.result(row, data, error="interrupted")
                if self.feedback:
                    self.feedback.stop(row["id"])
                raise
            if error:
                self.cloud.result(row, data, error=error)
            else:
                timing = self.feedback.completed(row["id"], data) if self.feedback else None
                self.cloud.result(
                    row,
                    data,
                    answer=answer,
                    jpeg=jpeg,
                    office=office,
                    timing=timing,
                    failed_index=failed_index,
                )
            if self.cloud.inbox and error not in ("busy", "auth"):
                self.cloud.inbox.release(data.get("attachments", []))
            self.send_event.set()
            if self.feedback:
                self.feedback.stop(row["id"])
                if error == "auth":
                    self.feedback.accept([row["id"]])
                if (
                    error not in ("busy", "auth")
                    and self.cloud.db.execute(
                        "SELECT 1 FROM cloud_jobs WHERE id=? AND state IN ('failed','unknown')",
                        (row["id"],),
                    ).fetchone()
                ):
                    self.feedback.failure(row, data, generation)
            return True

    async def cloud_loop(self, lane="both"):
        event = self.send_event if lane == "send" else self.run_event
        while True:
            event.clear()
            if await self.cloud_once(lane):
                # Yield for the poller, then drain immediately without a fixed sleep.
                await asyncio.sleep(0)
                continue
            await wait_event(event, 1 if lane != "send" else 5)

    async def schedule_loop(self):
        controls = self.cloud.controls
        while True:
            controls.changed.clear()
            if self.poll_state == "online":
                allow_queries = self.device.state == "signed_in"
                if created := self.cloud.due(allow_queries=allow_queries):
                    self.wake(created)
                delay = controls.book.next_delay(allow_queries=allow_queries)
            else:
                with self.store.db:
                    controls.expire()
                delay = 5
            await wait_event(controls.changed, delay)

    async def login_loop(self):
        """Pause unsubmitted turns while signed out. Never start an interactive login."""
        while True:
            await self.device.status()
            if self.device.state != "signed_in":
                self.prefetch.cancel()
            self.wake()
            await asyncio.sleep(120 if self.device.state == "signed_in" else 30)

    async def deliver_once(self):
        row = self.store.pending()
        if not row:
            return False
        # Older releases may have already admitted jobs covered by newer privacy rules.
        message = self.store.open(row["data"])
        if looks_sensitive(message["text"]):
            self.store.record_delivery(row, "unsafe")
            return True
        cfg = self.store.open(row["cfg"])
        payload = {
            "eventId": row["id"],
            "name": EVENT,
            "timestamp": iso(row["created"]),
            "cursor": None,
            "data": {
                "message_id": row["id"],
                "agent": row["agent"],
                "ticket": message["ticket"],
            },
        }
        try:
            await self.delivery.send(
                cfg["url"],
                cfg["secret"],
                row["sub"],
                payload,
                previous_secret=cfg.get("previous") if cfg.get("until", 0) > now() else None,
            )
        except DeliveryError as exc:
            self.store.record_delivery(row, exc.reason, exc.retryable)
            if exc.status == 410:
                current = self.store.active(row["agent"])
                if current and current["id"] == row["sub"] and current["cfg"] == row["cfg"]:
                    self.store.remove(row["agent"], cfg["url"])
        else:
            self.last_event = now()
            self.store.record_delivery(row)
        return True

    async def poll_loop(self):
        delay = 1
        burst = 0
        while True:
            gen = self.generation
            try:
                started = time.monotonic()
                active = await self.poll_once()
                delay = 1
                # Immediately collect the next photo/caption/command. Back off on
                # empty or replayed responses and cap bursts even on a busy feed.
                wait = max(0, 0.3 - (time.monotonic() - started)) if active else 2
                if self._poll_accepted and self.cloud and self.cloud.direct_tasks and wait and burst < 3:
                    burst += 1
                    wait = 0
                else:
                    burst = 0
                await asyncio.sleep(wait)
            except ILinkError as exc:
                burst = 0
                if gen == self.generation and self.poll_state != "expired":
                    if isinstance(exc, SessionExpired):
                        self.expire_wechat()
                    else:
                        self.poll_state = "error"
                await asyncio.sleep(delay)
                delay = min(60, 2 * delay)

    async def delivery_loop(self):
        last_clean = 0
        while True:
            if now() - last_clean >= 60:
                self.store.cleanup()
                last_clean = now()
            await asyncio.sleep(0.05 if await self.deliver_once() else 0.75)
