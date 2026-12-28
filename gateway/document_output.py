"""Validation for generated files in the restricted result worker. No rendering or file I/O."""

import csv
import io
import json
import re
import zipfile
from contextlib import closing

from .policy import looks_sensitive, normalize_text

_IMAGES = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "gif": "GIF", "webp": "WEBP"}
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]")
_ACTIVE = re.compile(
    r"<\s*(?:!doctype|html|script|iframe|embed|object|svg|form|img|link|style|meta)\b"
    r"|(?:javascript|vbscript|file|data)\s*:(?://|text/|application/|image/)"
    r"|(?:javascript|vbscript)\s*:|!\[[^\]\n]*\]\s*[(\[]",
    re.IGNORECASE,
)
# Reject object streams because they can hide action dictionaries from the name scan.
# A PDF name is case-sensitive and only ends at a delimiter or whitespace. Broad
# word boundaries can turn random bytes in compressed images into matches.
_PDF_ACTIVE = re.compile(
    rb"/(?:ObjStm|Encrypt|AA|OpenAction|AcroForm|XFA|JS|JavaScript|Launch|RichMedia|Movie|Sound|"
    rb"3D|FileAttachment|Filespec|EmbeddedFiles?|URI|GoTo[RE]|SubmitForm|ImportData|Rendition)"
    rb"(?=[\x00\t\n\f\r ()<>\[\]{}/%])"
)


def _require(ok):
    if not ok:
        raise ValueError("Unsupported generated document")


def _check_text(text):
    _require(not _CONTROLS.search(text))
    # Bound memory during NFKC normalization. Overlap catches fields spanning chunks.
    for start in range(0, len(text), 32768):
        piece = text[start : start + 32768 + 256]
        _require(not looks_sensitive(piece) and not _ACTIVE.search(piece))


def _csv(text):
    columns = None
    count = 0
    for row in csv.reader(io.StringIO(text, newline=""), strict=True):
        if not row:
            continue
        if columns is None:
            columns = len(row)
        count += len(row)
        _require(len(row) == columns and columns <= 1024 and count <= 500_000)
        for cell in row:
            value = normalize_text(cell).lstrip()
            if value.startswith(("=", "+", "-", "@")):
                _require(re.fullmatch(r"[+-][0-9]+(?:\.[0-9]+)?(?:[Ee][+-]?[0-9]+)?", value))
            _require(not looks_sensitive(value + "=x"))
    _require(count)


def _json_object(pairs):
    obj = dict(pairs)
    _require(len(pairs) == len(obj))
    return obj


def _pdf(data):
    import pypdfium2 as pdf
    from pypdfium2 import raw

    _require(re.match(rb"%PDF-[12]\.[0-9]\s", data) and data.rstrip().endswith(b"%%EOF"))
    names = re.sub(rb"#([0-9a-fA-F]{2})", lambda m: bytes([int(m[1], 16)]), data)
    _require(not _PDF_ACTIVE.search(names))
    with pdf.PdfDocument(data) as doc:
        _require(1 <= len(doc) <= 256 and raw.FPDF_GetSecurityHandlerRevision(doc) == -1)
        _require(doc.get_formtype() == 0 and doc.count_attachments() == 0)
        _require(raw.FPDFDoc_GetJavaScriptActionCount(doc) == 0)
        for value in doc.get_metadata_dict().values():
            _check_text(value)
        remaining = 2_000_000
        for n in range(len(doc)):
            with closing(doc[n]) as page:
                _require(raw.FPDFPage_GetAnnotCount(page) == 0)
                _require(all(0 < size <= 20_000 for size in page.get_size()))
                with closing(page.get_textpage()) as layer:
                    count = layer.count_chars()
                    _require(0 <= count <= min(remaining, 100_000))
                    remaining -= count
                    if count:
                        _check_text(layer.get_text_range(index=0, count=count, errors="strict"))


def _image(data, fmt):
    from PIL import Image

    if fmt == "WEBP":
        _require(int.from_bytes(data[4:8], "little") + 8 == len(data))
    else:
        _require(data.endswith({"PNG": b"\0\0\0\0IEND\xaeB`\x82", "JPEG": b"\xff\xd9", "GIF": b";"}[fmt]))
    with Image.open(io.BytesIO(data), formats=[fmt]) as image:
        _require(max(image.size) <= 16384 and image.width * image.height <= 20_000_000)
        image.verify()
    with Image.open(io.BytesIO(data), formats=[fmt]) as image:
        remaining = 80_000_000
        for number in range(301):
            try:
                image.seek(number)
            except EOFError:
                _require(number)
                return
            remaining -= image.width * image.height
            _require(number < 300 and remaining >= 0)
            image.load()
            _require(not any(image.info.get(key) for key in ("exif", "xmp", "XML:com.adobe.xmp")))
            for key, value in image.info.items():
                if isinstance(value, str):
                    _check_text(key + "=" + value)
                elif key == "comment" and isinstance(value, bytes):
                    _check_text(value.decode("utf-8"))


def validate_document(raw: bytes, ext: str) -> bool:
    """Return true only for a complete, matching file. Never return parser diagnostics."""
    try:
        _require(0 < len(raw) <= 8 << 20 and not zipfile.is_zipfile(io.BytesIO(raw)))
        if ext == "pdf":
            _pdf(raw)
        elif ext in _IMAGES:
            _image(raw, _IMAGES[ext])
        else:
            _require(ext in {"txt", "md", "csv", "json"})
            text = raw.decode("utf-8-sig")
            _require(text.strip() and not text.lstrip().startswith(("%PDF-", "#!", "{\\rtf")))
            _check_text(text)
            if ext == "md":
                # Keep markup passive in viewers that resolve links or linked images.
                _require("://" not in text and "](" not in text and not re.search(r"\]:[ \t]*\S", text))
            elif ext == "csv":
                _csv(text)
            elif ext == "json":
                obj = json.loads(text, object_pairs_hook=_json_object)
                _check_text(json.dumps(obj, ensure_ascii=False, allow_nan=False))
    except Exception:  # noqa: BLE001 - never expose reader-specific failures or data
        raise ValueError("Unsupported generated document") from None
    return True
