"""Download only accepted, owner-scoped messages. Decode each in a limited, offline subprocess."""

import asyncio
import base64
import json
import logging
import os
import signal
import sys
import wave
from contextlib import aclosing, suppress
from io import BytesIO
from pathlib import Path

from . import attachments as limits
from .ilink import ILinkError
from .media_limits import PPTX_ERRORS
from .native_voice import MAX_PCM, PCM_RATES, RATE
from .policy import looks_sensitive

WORKER = Path(__file__).resolve().with_name("media_worker.py")
_DIAG = logging.getLogger("uvicorn.error.magpiex_media")
_PPTX_DETAILS = {message: code for code, message in PPTX_ERRORS.items()}
INVALID = "附件无法安全解析，请缩小文件或改发截图。"
OVERSIZE = "这组附件内容太多，请拆分后分次提问。"
UNAVAILABLE = (
    "微信附件下载失败，请重发附件和问题。文档可先下载原件到「文件」App，再从微信「＋」→「文件」发送。"
    f"含文档时整组上限 {limits.MAX_DOCUMENT_BYTES >> 20} MiB。图片、音视频单件 10 MiB，合计 20 MiB。"
)
SECRET = "附件可能包含凭据，未转交 Codex。请先移除敏感信息。"
BAD_VOICE = "无法识别这条微信语音。请重发 60 秒内的语音，或转成文字后发送。"


class MediaError(Exception):
    """Always a safe, fixed explanation for the owner."""

    failed_index = None


async def _worker(payload, kind, *, preview="full", pcm_rate=0):
    limit = limits.MAX_DOCUMENT_BYTES if kind in limits.DOCS else limits.MAX_FILE_BYTES
    if not payload or len(payload) > limit:
        raise MediaError(INVALID)
    if kind not in limits.DOCS | limits.AUDIO and kind not in ("image", "video", "voice", "detect"):
        raise MediaError(limits.UNSUPPORTED)
    if type(pcm_rate) is not int or (pcm_rate and pcm_rate not in PCM_RATES):
        raise MediaError(BAD_VOICE)
    if preview != "full" and (kind != "video" or preview not in ("paired", "poster")):
        raise MediaError(INVALID)
    env = {"LANG": "C.UTF-8", "PATH": os.defpath, "HOME": "/nonexistent"}
    if kind in ("image", "detect"):
        # glibc can otherwise reserve extra heaps for codec threads, exhausting
        # the child's 300 MiB address-space budget even with spare physical RAM.
        env["MALLOC_ARENA_MAX"] = "1"
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            str(WORKER),
            kind,
            *([preview] if preview != "full" else []),
            cwd="/",
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            async with asyncio.timeout(23):
                # Backpressure on oversized parser output. Never trust decoder bytes on stderr.
                async def write():
                    if kind == "voice":
                        proc.stdin.write(pcm_rate.to_bytes(4, "little"))
                    # A single large write queues a second copy of the full file.
                    view = memoryview(payload)
                    for offset in range(0, len(view), 65536):
                        proc.stdin.write(view[offset : offset + 65536])
                        await proc.stdin.drain()
                    proc.stdin.close()

                writer = asyncio.create_task(write())
                output = bytearray()
                while block := await proc.stdout.read(65536):
                    output.extend(block)
                    if len(output) > (MAX_PCM if kind == "voice" else 1500 * 1024):
                        raise MediaError(INVALID)
                await writer
                if await proc.wait():
                    raise MediaError(INVALID)
        finally:
            if proc.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.communicate()
            if not writer.done():
                writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)
        return output
    except (ValueError, TypeError, OSError):
        raise MediaError(INVALID) from None


async def _voice(payload, ref):
    # The worker may supply only bounded mono 16-bit PCM. Build a fresh WAV
    # header here rather than passing through a user-provided container or tags.
    try:
        pcm = await _worker(payload, "voice", pcm_rate=ref.get("pcm_rate", 0))
    except MediaError:
        raise MediaError(BAD_VOICE) from None
    if not pcm or len(pcm) % 2 or len(pcm) > MAX_PCM:
        raise MediaError(BAD_VOICE)
    output = BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, RATE, 0, "NONE", ""))
        wav.writeframes(pcm)
    return f"微信原生语音约 {len(pcm) / (2 * RATE):.2f} 秒，已转为单声道 WAV，尚未听写。", output.getvalue()


async def extract(payload, kind, *, preview="full"):
    _, text, images = await _extract_as(payload, kind, preview=preview)
    return text, images


async def _extract_as(payload, kind, *, preview="full"):
    if kind == "voice":
        raise MediaError(limits.UNSUPPORTED)
    output = await _worker(payload, kind, preview=preview)
    try:
        result = json.loads(output)
        if not isinstance(result, dict):
            raise MediaError(INVALID)
        error = result.get("error")
        if error:
            reason = result.get("image_error")
            if kind in ("image", "detect") and reason in (
                "heif_limit",
                "heif_brand",
                "heif_sequence",
                "heif_memory",
                "heif_decode",
            ):
                _DIAG.warning("magpiex_media stage=parse reason=%s", reason)
            if not isinstance(error, str) or len(error) > 130 or not error.isprintable():
                raise MediaError(INVALID)
            raise MediaError(error)
        if kind == "detect":
            kind = result.get("kind")
            if kind not in ("image", ".pdf", ".docx", ".xlsx", ".pptx"):
                raise MediaError(INVALID)
        body = result["text"]
        if not isinstance(body, str) or len(body) > 16000 or not isinstance(result["images"], list):
            raise MediaError(INVALID)
        body.encode()
        images = [base64.b64decode(v, validate=True) for v in result["images"]]
        if not body and not images or len(images) > 5 or sum(map(len, images)) > 900 * 1024:
            raise MediaError(INVALID)
        if kind == "video" and (not images or (preview == "poster" and len(images) != 1)):
            raise MediaError(INVALID)
        if any(not (pic.startswith(b"\xff\xd8") and pic.endswith(b"\xff\xd9")) for pic in images):
            raise MediaError(INVALID)
        return kind, body, images
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        raise MediaError(INVALID) from None


async def _downloads(ilink, refs):
    """At most two authorized requests and only one offline decoder at a time."""
    documents = any(limits.format_for(ref) in limits.DOCS for ref in refs)
    remaining = limits.MAX_DOCUMENT_BYTES if documents else limits.MAX_BATCH_BYTES
    pending = []

    def start(index):
        if not remaining:
            raise MediaError(OVERSIZE)
        limit = min(limits.file_limit(refs[index]), remaining)
        pending.append(asyncio.create_task(ilink.download_media(refs[index], limit)))

    try:
        # Only batches without documents can reserve two full allowances up front.
        # For documents release each input after decoding before fetching the next.
        if not documents and len(refs) > 1 and remaining >= 2 * limits.MAX_FILE_BYTES:
            start(0)
            start(1)
        for index, ref in enumerate(refs):
            if not pending:
                start(index)
            try:
                payload = await pending.pop(0)
            except ILinkError:
                _DIAG.warning("magpiex_media stage=download reason=unavailable index=%d", index + 1)
                failure = MediaError(UNAVAILABLE)
                failure.failed_index = index
                raise failure from None
            except MediaError as exc:
                exc.failed_index = index
                raise
            if len(payload) > min(remaining, limits.file_limit(ref)):
                raise MediaError(OVERSIZE)
            remaining -= len(payload)
            if not documents and not pending and index + 1 < len(refs):
                start(index + 1)
            source = "upload" if "upload" in ref else "wechat"
            _DIAG.info("magpiex_media stage=download reason=received source=%s", source)
            yield index, payload
            del payload
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def prepare(ilink, refs, *, originals=None):
    if not 1 <= len(refs) <= limits.MAX_FILES:
        raise MediaError(limits.TOO_MANY)
    kinds = []
    for index, ref in enumerate(refs):
        kind = limits.format_for(ref)
        if not kind or (kind == "voice" and (originals is None or index != len(refs) - 1)):
            raise MediaError(limits.NO_SPEECH if ref.get("kind") == "voice" else limits.UNSUPPORTED)
        kinds.append(kind)
    parts = []
    images = []
    staged = []
    # With a paired receiver the original is available to the video tool. Don't
    # decode five high-res previews just to throw them away in larger batches.
    preview = "full"
    if originals is not None:
        preview = (
            "poster"
            if sum(kind not in limits.AUDIO and kind != "voice" for kind in kinds) == 3
            else "paired"
        )
    async with aclosing(_downloads(ilink, refs)) as downloads:
        async for index, payload in downloads:
            kind = kinds[index]
            native = kind == "voice"
            try:
                if native:
                    text, payload = await _voice(payload, refs[index])
                    kind, pictures = ".wav", []
                elif kind == "detect":
                    kind, text, pictures = await _extract_as(payload, kind)
                else:
                    text, pictures = await extract(
                        payload, kind, preview=preview if kind == "video" else "full"
                    )
            except MediaError as exc:
                exc.failed_index = index
                # Never log decoder messages, filenames or untrusted package attributes.
                detail = _PPTX_DETAILS.get(str(exc)) if kinds[index] == ".pptx" else None
                _DIAG.warning(
                    "magpiex_media stage=parse reason=rejected format=%s index=%d%s",
                    kinds[index],
                    index + 1,
                    f" detail={detail}" if detail else "",
                )
                raise
            _DIAG.info(
                "magpiex_media stage=parse reason=decoded format=%s detected=%d",
                kind,
                kinds[index] == "detect",
            )
            if kind in limits.AUDIO and originals is None:
                raise MediaError("当前会话未配对音视频接收器，无法读取音频。")
            if originals is not None and (kind == "video" or kind in limits.AUDIO):
                staged.append((len(parts) + 1, kind.lstrip("."), payload))
                if sum(len(item[2]) for item in staged) > limits.MAX_BATCH_BYTES:
                    raise MediaError(OVERSIZE)
            del payload
            if looks_sensitive(text):
                _DIAG.warning("magpiex_media stage=batch reason=blocked")
                raise MediaError(SECRET)
            parts.append(
                {
                    "number": len(parts) + 1,
                    "format": kind.lstrip("."),
                    **({"native_voice": True} if native else {}),
                    "content": text,
                    "image_numbers": list(range(len(images) + 1, len(images) + len(pictures) + 1)),
                }
            )
            images.extend(pictures)
            if (
                len(images) > limits.MAX_JPEGS
                or sum(map(len, images)) > limits.MAX_IMAGE_BYTES
                or sum(len(p["content"]) for p in parts) > limits.MAX_CHARS
            ):
                raise MediaError(OVERSIZE)
    if originals is not None:
        originals.extend(staged)
    _DIAG.info("magpiex_media stage=batch reason=prepared count=%d", len(parts))
    return parts, images
