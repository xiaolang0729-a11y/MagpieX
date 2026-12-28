"""One owner-authorized, write-only, ephemeral document slot on the paired gateway."""

import asyncio
import re
import secrets
from types import SimpleNamespace

from starlette.requests import ClientDisconnect

from . import attachments as limits
from . import file_references
from . import store as storage
from .ilink import ILinkError
from .media_pipeline import MediaError

REQUEST = "补传文件"
NOT_READY = "文件尚未补传，暂时无法读取。"
CARD_ONLY = "网关只识别到文件卡片，缺少下载信息，暂时无法读取原件。"
STATUS_QUESTION = re.compile(
    r"^(?:看看|请问|你|这样|现在|这个文件|这份文档|文件|附件|还|能否|可以|能不能|能|是否|有没有|已经)*"
    r"(?:收到|读到|读取|打开|看[到见])(?:了|到|吗|没|没有|这个文件|这份文档|文件|附件|原件|内容|[?？。！!])*$"
)
LOST = "补传文件已失效，未转交。请在微信发「补传文件」再试。"
OCCUPIED = "已有附件待处理。请先提问或发「取消附件」，再发「补传文件」。"
MAX_ATTEMPTS = 5


class DocumentInbox:
    """All mutations happen synchronously on the gateway event loop, except reading the body.

    Only an opaque reference is persisted. Original bytes stay in RAM and the code
    is added to the private reply only at delivery. Only the usual offline preview
    enters the model prompt after the owner asks a question.
    """

    def __init__(self, origin, cloud):
        self.origin = origin
        self.cloud = cloud
        self.store = cloud.store
        self.timer = None
        self.reading = False
        self.clear()
        pending = self.store.get(limits.KEY)
        if pending and any("upload" in ref for ref in pending["refs"]):
            # Recover all-or-nothing. Never send just the remaining attachments.
            self.lost_until = pending["until"]
            with self.store.db:
                limits.clear(self.store)

    def clear(self):
        if self.timer:
            self.timer.cancel()
        self.timer = self.slot = self.binding = self.code = self.content = None
        self.deadline = self.attempts = 0
        self.claimed = self.used_code = None
        self.offer_source = self.card = self.group = None
        self.card_until = 0
        self.lost_until = 0

    def _arm(self, seconds):
        if self.timer:
            self.timer.cancel()
        self.deadline = storage.now() + seconds
        self.timer = asyncio.get_running_loop().call_later(seconds, self.clear)

    def _bound(self):
        account = self.store.get("account")
        if not account or self.store.get("wechat_expired") or not self.cloud.direct_tasks:
            return False
        return self.binding == limits.binding_for(self.cloud.target, account)

    def _active(self):
        return bool(self.slot and self.deadline > storage.now() and self._bound())

    def _partial(self):
        pending = self.store.get(limits.KEY)
        if (
            pending
            and pending["binding"] == self.binding
            and pending["until"] > storage.now()
            and pending.get("issues")
            and len(pending["refs"]) < limits.MAX_FILES
            and not any("upload" in ref for ref in pending["refs"])
        ):
            return pending
        return None

    def _matches_batch(self):
        if self.group:
            pending = self._partial()
            return bool(pending and pending.get("group") == self.group)
        return not limits.snapshot(self.store)["count"]

    def card_completion(self, source, msg):
        """A card is replaceable only by its own single, validated, caption-free file."""
        refs = msg.get("attachments", [])
        if not (
            self.card
            and self.offer_source == source
            and self.card_until > storage.now()
            and not self.reading
            and self.content is None
            and self._bound()
            and not msg.get("text")
            and len(refs) == 1
            and limits.is_recoverable(refs[0])
            and self._matches_batch()
        ):
            return None
        return file_references.merge_delivery(self.card, msg.get("document_identity"))

    def different_card(self, msg):
        """A mismatch can block an incomplete comparison, never select a file."""
        if (
            not self.card
            or self.group
            or self.card_until <= storage.now()
            or not self._bound()
            or not msg.get("attachments")
            or msg.get("quoted_file")
            or msg.get("card_completed")
        ):
            return False
        delivery = msg.get("document_identity") or {}
        return any(ref["kind"] != "file" for ref in msg["attachments"]) or any(
            self.card.get(k) and delivery.get(k) and self.card[k] != delivery[k]
            for k in ("name", "size", "content_hint")
        )

    def remember_card(self, account, source, msg):
        """Match a late file without minting a document upload code or retaining its name."""
        card = msg.get("document_identity")
        if (
            not (card and card["name"] and card["size"])
            or self.reading
            or self.claimed
            or self.content is not None
        ):
            return
        self.binding = limits.binding_for(self.cloud.target, account)
        partial = self._partial()
        if not partial and limits.snapshot(self.store)["count"]:
            return
        self.group = (partial or {}).get("group")
        self.offer_source, self.card = source, card
        self.card_until = storage.now() + limits.LIFETIME
        self._arm(limits.LIFETIME)

    def request(self, account, source, msg):
        if self.reading or self.claimed or self.content is not None:
            return None
        binding = limits.binding_for(self.cloud.target, account)
        pending = self.store.get(limits.KEY)
        if (
            pending
            and pending["until"] > storage.now()
            and (
                pending["binding"] != binding
                or not pending.get("issues")
                or len(pending["refs"]) >= limits.MAX_FILES
                or any("upload" in ref for ref in pending["refs"])
            )
        ):
            return None
        self.clear()
        self.binding = binding
        self.group = (self._partial() or {}).get("group")
        self.slot = secrets.token_hex(16)
        self.offer_source = source
        card = msg.get("document_identity")
        if msg.get("missing_reference") and card and card["name"] and card["size"]:
            self.card = card
            self.card_until = storage.now() + limits.LIFETIME
        return self.slot

    def notice(self, slot, text):
        # Mint only when delivering a trusted local notice to the bound owner.
        if self.slot != slot or not self._bound() or not self._matches_batch():
            return text + "\n需要新入口时请发「补传文件」。"
        self.code = f"{secrets.randbelow(10**10):010d}"
        self._arm(limits.LIFETIME)
        return (
            f"{text}\n{self.origin}/attach\n补传码 {self.code}（5 分钟内有效，限用一次，请勿转发）"
            "\n在页面选择已保存的原件，上传后回这里提问。"
        )

    def local_command(self, msg, text):
        if (self.code and self.code in text) or (self.used_code and self.used_code in text):
            return "补传码只在补传页填写，请勿在聊天中发送。"
        if msg.get("attachments") or msg.get("media_error") or msg.get("voice_transcript"):
            return None
        if text == REQUEST:
            return f"可补传一份不超过 {limits.MAX_DOCUMENT_BYTES >> 20} MiB 的文档。"
        lost = self.lost_until > storage.now()
        if self.group:
            # Attachment controls and partial-batch instructions belong to associate().
            return None
        if lost or ((self.slot or self.card) and not self.claimed and self.content is None):
            if text in limits.CANCEL or text == "取消":
                photo = self.card and not self.slot
                self.clear()
                return "已取消等待图片。" if photo else "已取消补传。"
            if (
                self.card
                and not self.slot
                and (
                    STATUS_QUESTION.fullmatch("".join(text.split()))
                    or re.match(
                        r"^(?:请|帮我|麻烦)*(?:分析|处理|看看|描述|优化|读取|识别).{0,8}(?:图|照片)", text
                    )
                )
            ):
                return "只收到图片文件卡片，尚未取得原图。可从微信「＋」→「照片」发送。"
            if file_references.FILE_QUESTION.match(text) or (
                self.card and STATUS_QUESTION.fullmatch("".join(text.split()))
            ):
                if lost:
                    return LOST
                return CARD_ONLY if self.card else NOT_READY
        return None

    def sync(self, refs, msg, mid):
        if msg.get("attachments"):
            self.lost_until = 0
        if self.claimed:
            if not self.store.db.execute(
                "SELECT 1 FROM cloud_jobs WHERE id=? AND state IN ('queued','running')", (self.claimed,)
            ).fetchone():
                self.clear()
            return
        if self.group and self.content is None and not self._matches_batch():
            self.clear()
        if self.card and not self.slot and (msg.get("attachments") or msg.get("media_error")):
            self.clear()
        if not self.slot:
            return
        if any(ref.get("upload") == self.slot for ref in refs):
            self.claimed = mid
            self._arm(storage.CLOUD_WAIT_LIMIT)
        elif self.content is not None:
            pending = self.store.get(limits.KEY)
            if not pending or not any(ref.get("upload") == self.slot for ref in pending["refs"]):
                self.clear()
            elif pending["until"] > self.deadline:
                self._arm(pending["until"] - storage.now())
        elif msg.get("attachments") or msg.get("media_error"):
            self.clear()

    def retain(self, until):
        """One failed sibling leaves the existing in-memory upload available for the same group."""
        self.claimed = None
        self._arm(max(0, until - storage.now()))

    def release(self, refs):
        if self.claimed and any(ref.get("upload") == self.slot for ref in refs):
            self.clear()

    def reader(self, fallback):
        async def download_media(ref, limit):
            if "upload" not in ref:
                return await fallback.download_media(ref, limit)
            if not self._active() or not self.claimed or ref["upload"] != self.slot or self.content is None:
                raise MediaError(LOST)
            if len(self.content) > limit:
                raise ILinkError("Media unavailable")
            return self.content

        return SimpleNamespace(download_media=download_media)

    async def receive(self, request):
        headers = request.headers
        if headers.getlist("origin") != [self.origin] or request.url.query:
            return 403
        codes = headers.getlist("x-magpiex-code")
        if (
            not self.code
            or not self._active()
            or len(codes) != 1
            or not re.fullmatch("[0-9]{10}", codes[0])
        ):
            return 403
        if not secrets.compare_digest(codes[0], self.code):
            self.attempts += 1
            if self.attempts >= MAX_ATTEMPTS:
                self.clear()
            return 403
        if self.reading or not self._matches_batch():
            return 409
        formats = headers.getlist("x-magpiex-format")
        if (
            len(formats) != 1
            or "." + formats[0] not in limits.DOCS
            or headers.getlist("content-type") != ["application/octet-stream"]
            or "content-encoding" in headers
        ):
            return 415
        sizes = headers.getlist("content-length")
        if (
            len(sizes) != 1
            or not re.fullmatch(r"[1-9][0-9]{0,8}", sizes[0])
            or int(sizes[0]) > limits.MAX_DOCUMENT_BYTES
        ):
            return 413

        # Reserve before the first await. No second writer, including during revocation.
        if self.cloud.media_lock.locked():
            return 429
        self.reading = True
        self.used_code, self.code = self.code, None
        slot = self.slot
        length = int(sizes[0])
        try:
            async with self.cloud.media_lock, asyncio.timeout(min(270, self.deadline - storage.now())):
                content = bytearray(length)
                received = 0
                async for part in request.stream():
                    if slot != self.slot:
                        return 403
                    end = received + len(part)
                    if end > length:
                        return 413
                    memoryview(content)[received:end] = part
                    received = end
            if received != length:
                return 413
            if slot != self.slot or not self._active():
                return 403
            if not self._matches_batch():
                return 409
            ref = {"kind": "file", "name": "upload." + formats[0], "upload": slot}
            with self.store.db:
                limits.expire(self.store)
                batch = self._partial() if self.group else {}
                if batch is None:
                    return 409
                if batch:
                    limits.clear(self.store)
                batch.update(
                    source="upload-" + slot,
                    binding=self.binding,
                    until=storage.now() + limits.LIFETIME,
                    refs=[*batch.get("refs", []), ref],
                    sent_ms=storage.now() * 1000,
                )
                self.store.put(limits.KEY, batch)
            self.content = content
            self._arm(limits.LIFETIME)
            return 200
        except (TimeoutError, ClientDisconnect):
            return 408
        finally:
            self.reading = False
            if slot == self.slot and self.content is None:
                self.clear()
