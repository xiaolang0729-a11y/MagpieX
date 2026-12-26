"""Download only accepted, owner-scoped messages. Decode each in a limited, offline subprocess."""

import asyncio
import base64
import json
import os
import signal
import sys
import wave
from contextlib import aclosing, suppress
from io import BytesIO
from pathlib import Path

from . import attachments as limits
from .ilink import ILinkError
from .native_voice import MAX_PCM, PCM_RATES, RATE
from .policy import looks_sensitive

WORKER = Path(__file__).resolve().with_name("media_worker.py")
INVALID = "附件无法安全解析，请缩小文件或改发截图。"
OVERSIZE = "这组附件内容太多，请拆分后分次提问。"
UNAVAILABLE = "微信附件下载失败或已过期，请把附件和问题重新发一次。每个文件上限 10 MiB，合计上限 20 MiB。"
SECRET = "附件可能包含凭据，未转交 Codex。请先移除敏感信息。"
BAD_VOICE = "无法识别这条微信语音。请重发 60 秒内的语音，或转成文字后发送。"


class MediaError(Exception):
    """Always a safe, fixed explanation for the owner."""


async def _worker(payload, kind, *, preview="full", pcm_rate=0):
    if not payload or len(payload) > limits.MAX_FILE_BYTES:
        raise MediaError(INVALID)
    if kind not in limits.DOCS | limits.AUDIO and kind not in ("image", "video", "voice"):
        raise MediaError(limits.UNSUPPORTED)
    if type(pcm_rate) is not int or (pcm_rate and pcm_rate not in PCM_RATES):
        raise MediaError(BAD_VOICE)
    if preview != "full" and (kind != "video" or preview not in ("paired", "poster")):
        raise MediaError(INVALID)
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-B",
            str(WORKER),
            kind,
            *([preview] if preview != "full" else []),
            cwd="/",
            env={"LANG": "C.UTF-8", "PATH": os.defpath, "HOME": "/nonexistent"},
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
                    proc.stdin.write(payload)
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
    if kind == "voice":
        raise MediaError(limits.UNSUPPORTED)
    output = await _worker(payload, kind, preview=preview)
    try:
        result = json.loads(output)
        if not isinstance(result, dict):
            raise MediaError(INVALID)
        error = result.get("error")
        if error:
            if not isinstance(error, str) or len(error) > 130 or not error.isprintable():
                raise MediaError(INVALID)
            raise MediaError(error)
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
        return body, images
    except (ValueError, TypeError, KeyError, OSError, RecursionError):
        raise MediaError(INVALID) from None


async def _downloads(ilink, refs):
    """At most two authorized requests and only one offline decoder at a time."""
    remaining = limits.MAX_BATCH_BYTES
    pending = []

    def start(index):
        limit = min(limits.MAX_FILE_BYTES, remaining)
        pending.append(asyncio.create_task(ilink.download_media(refs[index], limit)))

    try:
        start(0)
        # Reserve both full allowances up front. The third file cannot start
        # until the sizes of the first two are known, even if the CDN is slow.
        if len(refs) > 1 and remaining >= 2 * limits.MAX_FILE_BYTES:
            start(1)
        for index in range(len(refs)):
            payload = await pending.pop(0)
            remaining -= len(payload)
            if remaining < 0:
                raise MediaError(OVERSIZE)
            if not pending and index + 1 < len(refs):
                if not remaining:
                    raise MediaError(OVERSIZE)
                start(index + 1)
            yield index, payload
            del payload
    except ILinkError:
        raise MediaError(UNAVAILABLE) from None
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
            if native:
                text, payload = await _voice(payload, refs[index])
                kind, pictures = ".wav", []
            else:
                text, pictures = await extract(
                    payload, kind, preview=preview if kind == "video" else "full"
                )
            if kind in limits.AUDIO and originals is None:
                raise MediaError("当前会话未配对音视频接收器，无法读取音频。")
            if originals is not None and (kind == "video" or kind in limits.AUDIO):
                staged.append((len(parts) + 1, kind.lstrip("."), payload))
                if sum(len(item[2]) for item in staged) > limits.MAX_BATCH_BYTES:
                    raise MediaError(OVERSIZE)
            del payload
            if looks_sensitive(text):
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
    return parts, images
