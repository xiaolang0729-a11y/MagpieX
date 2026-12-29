import asyncio
import base64
import io
import json
import os
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import qrcode
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from qrcode.image.svg import SvgPathFillImage

from .av_transfer import paired
from .cloud_cli import CloudCLI
from .cloud_queue import AGENT, CloudQueue
from .delivery import Delivery
from .demo import simulate
from .document_inbox import DocumentInbox
from .ilink import ILink, ILinkError, SessionExpired
from .image_result import ImageResult
from .oauth import OAuth
from .office_result import OfficeResult
from .pairing import Pairing
from .pilot import Pilot
from .production import check_files, pin_storage, validate_layout
from .protocol import Gateway, RPCError
from .store import StateError, Store, now
from .workspace_turn import WorkspaceTurns

STATIC = Path(__file__).with_name("static")
SAFE_HOSTS = "chatgpt.com,*.chatgpt.com,openai.com,*.openai.com"


def _lock_state(directory):
    # Recovery must not classify a second, still-running worker's operations as interrupted.
    import fcntl

    handle = (directory / ".gateway.lock").open("a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise ValueError("此数据目录已由另一个微信网关使用。") from None
    return handle


async def read_json(request, limit=65536):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "需要 JSON。")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(413, "请求过长。")
        body.extend(chunk)
    try:
        obj = json.loads(body)
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode()
        if isinstance(obj, dict):
            return obj
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "无效 JSON。")


def qr_image(value):
    if len(value.encode()) > 1800:
        raise HTTPException(502, "微信二维码内容过长，请重试。")
    buffer = io.BytesIO()
    qrcode.make(value, image_factory=SvgPathFillImage).save(buffer)
    return "data:image/svg+xml;base64," + base64.b64encode(buffer.getvalue()).decode()


def create_app(settings=None, *, transport=None, delivery=None, workers=True):
    cfg = os.environ if settings is None else settings
    mode = cfg.get("GATEWAY_MODE", "demo")
    routes = tuple(a.strip() for a in cfg.get("AGENTS", "codex,research").split(","))
    if (
        not 1 <= len(routes) <= 12
        or len(set(routes)) != len(routes)
        or not all(re.fullmatch("[a-z][a-z0-9_-]{0,19}", a) for a in routes)
    ):
        raise ValueError("Invalid AGENTS")
    if mode not in ("live", "demo"):
        raise ValueError("Invalid GATEWAY_MODE")
    live = mode == "live"
    production = cfg.get("GATEWAY_PRODUCTION", "0") == "1"
    natural = cfg.get("CODEX_CLOUD_NATURAL", "0") == "1"
    if cfg.get("GATEWAY_PRODUCTION", "0") not in ("0", "1") or cfg.get("CODEX_CLOUD_NATURAL", "0") not in (
        "0",
        "1",
    ):
        raise ValueError("Production and natural-language switches must be 0 or 1")
    owner_mode = cfg.get("MAGPIEX_OWNER_TURNS", "0")
    if owner_mode not in ("0", "1"):
        raise ValueError("MAGPIEX_OWNER_TURNS must be 0 or 1")
    cloud_mode = cfg.get("CODEX_CLOUD_MODE", "off")
    if cloud_mode not in ("off", "review", "auto"):
        raise ValueError("Invalid CODEX_CLOUD_MODE")
    pilot_hash = cfg.get("PILOT_TOKEN_SHA256", "")
    pilot_deadline = cfg.get("PILOT_EXPIRES", "")
    pilot = None
    if (pilot_hash or pilot_deadline) and (
        not live
        or AGENT not in routes
        or cloud_mode != "off"
        or not re.fullmatch("[a-f0-9]{64}", pilot_hash)
        or not re.fullmatch("[0-9]{10}", pilot_deadline)
    ):
        raise ValueError("Invalid temporary Weixin pilot configuration")
    runner = None
    if cloud_mode != "off":
        if not live or AGENT not in routes or not cfg.get("STATE_DIR") or os.name != "posix":
            raise ValueError("Cloud mode requires live, codex, a persistent STATE_DIR and a POSIX host")
        runner = CloudCLI(
            cfg.get("CODEX_CLOUD_BIN", ""),
            cfg.get("CODEX_CLOUD_HOME", ""),
            cfg.get("CODEX_CLOUD_THREAD_ID", ""),
        )
    origin = (cfg.get("PUBLIC_URL") or cfg.get("RENDER_EXTERNAL_URL", "")).rstrip("/")
    admin = cfg.get("ADMIN_KEY", "")
    device = None
    if natural and not runner:
        raise ValueError("Natural mode requires direct Codex Cloud")
    if production:
        from .device import DeviceLogin

        if routes != (AGENT,):
            raise ValueError("Use an isolated production deployment for codex")
        data_key = validate_layout(cfg, runner, origin)
    qr_lock = asyncio.Lock()
    state_lock = http = None

    def check_admin(value):
        return isinstance(value, str) and value.isascii() and secrets.compare_digest(admin, value)

    if live:
        if not re.fullmatch("[!-~]{32,256}", admin):
            raise ValueError("Set a high entropy ADMIN_KEY (32-256 characters)")
        directory = Path(cfg.get("STATE_DIR", "state"))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name == "posix":
            state_lock = _lock_state(directory)
        db = None
        try:
            if production:
                check_files(directory)
            oauth = OAuth(origin, str(directory / "oauth.db"), check_admin, production=production)
            db = Store(str(directory / "gateway.db"), data_key if production else cfg["DATA_KEY"].encode())
            if production:
                pin_storage(db, directory, runner.thread_id)
                device = DeviceLogin(runner, db)
            removed_routes = set(db.stats()["subscriptions"]) - set(routes)
            if (runner or pilot_hash) and removed_routes:
                raise ValueError("直连配置会移除已有订阅。请使用独立目录或保留已有 Agent。")
            if pilot_hash and int(pilot_deadline) > now():
                pilot = Pilot(db, pilot_hash, int(pilot_deadline))
            elif db.get("pilot_job"):
                with db.db:
                    db.db.execute("DELETE FROM config WHERE k='pilot_job'")
            cloud = (
                CloudQueue(db, runner, cloud_mode, natural=natural, production=production)
                if runner
                else None
            )
            if not cloud and db.get("cloud_route"):
                CloudQueue.stop_route(db)
        except Exception:
            if db:
                db.db.close()
            if state_lock:
                state_lock.close()
            raise
        http = httpx.AsyncClient(timeout=40, transport=transport, limits=httpx.Limits(keepalive_expiry=45))
        hosts = tuple(cfg.get("CALLBACK_HOSTS", SAFE_HOSTS).split(","))
        gateway = Gateway(
            db,
            routes,
            delivery or Delivery(hosts),
            ILink(http, media=production and natural),
            cloud=cloud,
            pilot=pilot,
            device=device,
        )
        if production and natural:
            gateway.av = paired(cfg.get("MAGPIEX_AV_PAIR", ""), origin, cloud.target)
            if gateway.av and cloud_mode == "auto":
                gateway.image_result = ImageResult(cloud.target, gateway.av.public.public_bytes_raw())
                gateway.office_result = OfficeResult(cloud.target, gateway.av.public.public_bytes_raw())
                gateway.ilink.native_voice = True
                if owner_mode == "1":
                    gateway.turns = WorkspaceTurns(origin, gateway.av)
                    runner.owner_timeout = 1800
                cloud.enable_direct(owner_turns=gateway.turns is not None)
                cloud.inbox = DocumentInbox(origin, cloud)

                runner.timeout = 600  # Image generation may take several minutes.
        for removed in removed_routes:
            db.remove(removed)
    else:
        db = Store(":memory:", Fernet.generate_key())
        gateway = Gateway(db, routes, None, None)

    pairing = Pairing(gateway, background=workers)
    tasks = []

    @asynccontextmanager
    async def lifespan(app):
        if live and workers:
            tasks.extend(
                [asyncio.create_task(gateway.poll_loop()), asyncio.create_task(gateway.delivery_loop())]
            )
            if gateway.cloud and gateway.cloud.media:
                gateway.enable_feedback()
                if gateway.cloud.controls:
                    tasks.append(asyncio.create_task(gateway.schedule_loop()))
                tasks.extend(
                    [
                        asyncio.create_task(gateway.cloud_loop("run")),
                        asyncio.create_task(gateway.cloud_loop("send")),
                        asyncio.create_task(gateway.feedback.loop()),
                        asyncio.create_task(gateway.feedback.typing_loop()),
                    ]
                )
            elif gateway.cloud:
                tasks.append(asyncio.create_task(gateway.cloud_loop()))
            if device:
                tasks.append(asyncio.create_task(gateway.login_loop()))
        try:
            yield
        finally:
            await pairing.reset()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await gateway.prefetch.close()
            if gateway.cloud and gateway.cloud.inbox:
                gateway.cloud.inbox.clear()
            if device:
                await device.close()
            if http:
                await http.aclose()
            db.db.close()
            if state_lock:
                state_lock.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.gateway = gateway
    if live and not production:
        app.include_router(oauth.router)

    @app.middleware("http")
    async def boundaries(request: Request, call_next):
        path = request.url.path
        if production and (path.startswith(("/oauth/", "/api/pilot/")) or path == "/mcp"):
            return Response(status_code=404)
        if path.startswith("/api/pilot/"):
            header = request.headers.get("authorization", "")
            if not pilot or not header.startswith("Bearer ") or not pilot.authorized(header[7:]):
                return JSONResponse({"detail": "验收不可用。"}, 401, headers={"Cache-Control": "no-store"})
            if "origin" in request.headers:
                return Response(status_code=403)
        elif path.startswith("/api/") and live:
            header = request.headers.get("authorization", "")
            if not header.startswith("Bearer ") or not check_admin(header[7:]):
                return JSONResponse({"detail": "请输入正确的管理员密钥。"}, 401)
            if request.headers.get("origin", origin) != origin:
                return JSONResponse({"detail": "请使用配置的服务地址。"}, 403)
            if production and request.method != "GET" and request.headers.get("origin") != origin:
                return JSONResponse({"detail": "请从本服务管理页发起。"}, 403)
        if not live and (
            path.startswith(("/oauth/", "/api/qr")) or path in ("/mcp", "/api/remove", "/api/disconnect")
        ):
            return JSONResponse({"detail": "演示模式不连接微信和云端会话。"}, 403)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        )
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/")
    async def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/ui.css")
    async def css():
        return FileResponse(STATIC / "ui.css", media_type="text/css")

    @app.get("/ui.js")
    async def script():
        return FileResponse(STATIC / "ui.js", media_type="text/javascript")

    if gateway.cloud and gateway.cloud.inbox:

        @app.get("/attach")
        async def attach_page():
            return FileResponse(STATIC / "attach.html")

        @app.get("/attach.css")
        async def attach_css():
            return FileResponse(STATIC / "attach.css", media_type="text/css")

        @app.get("/attach.js")
        async def attach_script():
            return FileResponse(STATIC / "attach.js", media_type="text/javascript")

        @app.post("/attach")
        async def attach_document(request: Request):
            return Response(status_code=await gateway.cloud.inbox.receive(request))

    if gateway.av:

        @app.post("/av/pull")
        async def pull_av(request: Request):
            return gateway.av.pull(request, gateway)

    if gateway.turns:

        @app.post("/av/turn")
        async def read_turn(request: Request):
            return gateway.turns.exchange(request, gateway)

    if gateway.image_result:

        @app.post("/av/result")
        async def receive_image(request: Request):
            return await gateway.image_result.receive(request, gateway)

    if gateway.office_result:

        @app.post("/av/office")
        async def receive_office(request: Request):
            return await gateway.office_result.receive(request, gateway)

    @app.get("/health")
    async def health():
        ok = not any(task.done() for task in tasks)
        return JSONResponse({"mode": mode, "ok": ok}, 200 if ok else 503)

    @app.get("/api/status")
    async def status():
        data = {
            **gateway.status(),
            "mode": mode,
            "mcp_url": origin + "/mcp" if live and not production else "",
        }
        if live:
            data.update(server_now=now(), pairing=pairing.snapshot())
        if gateway.cloud:
            data["cloud"] = gateway.cloud.status()
            data["cloud"].update(production=production, natural=natural)
            data["cloud"]["direct_tasks"] = gateway.cloud.direct_tasks
            data["cloud"]["owner_turns"] = gateway.cloud.owner_turns
            if gateway.cloud.controls:
                data["cloud"]["operations"] = gateway.cloud.controls.summary()
            if gateway.feedback:
                data["cloud"]["progress"] = gateway.feedback.summary()
                data["cloud"]["last_typing_ok"] = gateway.feedback.last_typing_ok
                data["cloud"]["latency"] = gateway.feedback.latency
            if gateway.av:
                data["cloud"]["av_paired"] = True
            if device:
                data["cloud"]["login_state"] = device.state
        if pilot:
            data["pilot"] = {**pilot.status(), "agent": pilot.agent}
        return data

    @app.get("/api/cloud/login")
    async def login_status():
        if not device:
            raise HTTPException(404)
        state = await device.status()
        gateway.wake()
        return state

    @app.post("/api/cloud/login")
    async def start_login(request: Request):
        if not device:
            raise HTTPException(404)
        from .device import DeviceError

        if await read_json(request, 512):
            raise HTTPException(400, "仅接受空对象。")
        try:
            return await device.start()
        except DeviceError:
            raise HTTPException(409, "无法开始新授权。请先刷新并确认登录状态。") from None

    @app.get("/api/pilot/status")
    async def pilot_status():
        return {**pilot.status(), "bound": bool(db.get("account")), "poll": gateway.poll_state}

    @app.get("/api/pilot/diagnostic")
    async def pairing_progress():
        # No QR, account, verification code, host, or login capability.
        return {
            "pairing": pairing.snapshot()["status"],
            "checks": pairing.checks,
            "bound": bool(db.get("account")),
            "poll": gateway.poll_state,
            "last_poll": gateway.last_poll,
        }

    @app.post("/api/pilot/claim")
    async def pilot_claim(request: Request):
        if await read_json(request, 512):
            raise HTTPException(400, "仅接受空对象。")
        async with gateway.change_lock:
            if gateway.poll_state == "expired":
                raise HTTPException(409, "微信授权已过期。")
            return pilot.claim()

    @app.post("/api/pilot/reply")
    async def pilot_reply(request: Request):
        body = await read_json(request, 512)
        mid, answer = body.get("id"), body.get("text")
        if set(body) != {"id", "text"} or not isinstance(mid, str) or answer != "7264":
            raise HTTPException(400, "仅允许本次数字验收。")
        async with gateway.change_lock:
            if gateway.poll_state == "expired":
                raise HTTPException(409, "微信授权已过期。")
            try:
                account, context, client_id = pilot.reserve_reply(mid, answer)
            except StateError:
                raise HTTPException(409, "此消息不可重复回复。") from None
            success = False
            try:
                await gateway.ilink.send(account, account["user_id"], context, answer, client_id)
                success = True
            except ILinkError as exc:
                if isinstance(exc, SessionExpired):
                    gateway.poll_state = "expired"
                raise HTTPException(502, "请核对手机回信，不可重发。") from None
            finally:
                pilot.finish_reply(mid, success)
        return {"accepted": True}

    @app.post("/api/cloud/decision")
    async def cloud_decision(request: Request):
        if not gateway.cloud:
            raise HTTPException(403, "未开启云端直连。")
        body = await read_json(request, 1024)
        mid, approve = body.get("id"), body.get("approve")
        if (
            set(body) != {"id", "approve"}
            or type(approve) is not bool
            or not isinstance(mid, str)
            or not re.fullmatch(r"cloud_[A-Za-z0-9_-]{27}", mid)
        ):
            raise HTTPException(400, "无效的审核请求。")
        try:
            gateway.cloud.decide(mid, approve)
            gateway.wake([mid] if approve else ())
        except StateError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"ok": True}

    @app.post("/api/simulate")
    async def run_simulation(request: Request):
        text = (await read_json(request, 16384)).get("text")
        if not isinstance(text, str) or len(text) > 4000:
            raise HTTPException(400, "请使用不超过 4000 个字符的模拟文本。")
        if natural and text.strip() and not text.lstrip().startswith(("/", "／")):
            text = "/codex " + text.strip()
        return await simulate(text, routes)

    @app.post("/api/remove")
    async def remove(request: Request):
        agent = (await read_json(request)).get("agent")
        if agent not in gateway.event_routes:
            raise HTTPException(400, "Agent 不存在。")
        async with gateway.change_lock:
            db.remove(agent)
        return {"ok": True}

    @app.post("/api/disconnect")
    async def disconnect(request: Request):
        await read_json(request)
        async with gateway.change_lock:
            gateway.revoke_media()
            gateway.generation += 1
            oauth.revoke_all()
            db.forget()
            gateway.poll_state = "offline"
            gateway.last_poll = gateway.last_event = 0
            # No yield before removing the old owner, cursor and pending jobs.
            await pairing.reset()
        return {"ok": True}

    @app.post("/api/qr/probe")
    async def probe(request: Request):
        """Exercise the actual provider without polling any login or sharing QR content."""
        await read_json(request, 1024)
        if pairing.active or qr_lock.locked() or db.get("account"):
            raise HTTPException(409, "正在扫码或微信已连接，不重复获取。")
        async with qr_lock:
            try:
                data = await gateway.ilink.qr()
                qr_image(data["url"])
            except ILinkError:
                raise HTTPException(502, "微信取码接口未返回可用数据。") from None
            return {"qr_available": True, "bound": False}

    @app.post("/api/qr")
    async def start_qr(request: Request):
        body = await read_json(request, 1024)
        first = body.get("pair_first") is True
        reconnect = body.get("reconnect") is True
        if qr_lock.locked():
            raise HTTPException(409, "正在等待微信，稍后重试。")
        async with qr_lock:
            gen = gateway.generation
            if reconnect and not (production and gateway.poll_state == "expired" and db.get("account")):
                raise HTTPException(409, "当前无法续绑，请刷新连接状态。")
            if not reconnect and db.get("account"):
                raise HTTPException(409, "请先断开现有微信连接。")
            if device and (await device.status())["state"] != "signed_in":
                raise HTTPException(409, "请先完成 Codex 授权，再绑定微信。")
            if not first and not gateway.direct and not db.stats()["subscriptions"]:
                raise HTTPException(409, "请确认先绑定微信，或先订阅消息。")
            if pairing.active and body.get("replace") is not True:
                raise HTTPException(409, "当前二维码仍在等待微信确认。")
            await pairing.reset()
            try:
                value = await gateway.ilink.qr()
            except ILinkError:
                raise HTTPException(502, "无法获取二维码，请检查服务能否访问微信 iLink。") from None
            if gen != gateway.generation:
                raise HTTPException(409, "操作已取消。")
            image = qr_image(value["url"])
            pairing.start(value["code"], first, reconnect=reconnect)
            return {"image": image}

    @app.post("/api/qr/status")
    async def qr_status(request: Request):
        verification = (await read_json(request, 1024)).get("verify_code")
        if verification is not None and (
            not isinstance(verification, str) or not re.fullmatch("[0-9]{1,16}", verification)
        ):
            raise HTTPException(400, "验证码格式不正确。")
        if qr_lock.locked():
            raise HTTPException(409, "已有扫码请求。")
        async with qr_lock:
            try:
                return {"status": await pairing.status(verification)}
            except StateError as exc:
                raise HTTPException(409, str(exc)) from None

    @app.post("/mcp")
    async def mcp(request: Request):
        if request.headers.get("origin", origin) not in {origin, "https://chatgpt.com"}:
            return Response(status_code=403)
        if not oauth.authorized(request):
            return Response(status_code=401, headers=oauth.challenge())
        obj = await read_json(request)
        rid, method, params = obj.get("id"), obj.get("method"), obj.get("params", {})
        envelope = {"jsonrpc": "2.0", "id": rid if type(rid) in (str, int) else None}
        try:
            if obj.get("jsonrpc") != "2.0" or not isinstance(method, str) or not isinstance(params, dict):
                raise RPCError(-32600, "Invalid Request")
            if "id" not in obj and method.startswith("notifications/"):
                return Response(status_code=202)
            if envelope["id"] is None:
                raise RPCError(-32600, "Missing request id")
            envelope["result"] = await gateway.dispatch(method, params)
        except RPCError as exc:
            envelope["error"] = exc.error
        return JSONResponse(envelope)

    return app
