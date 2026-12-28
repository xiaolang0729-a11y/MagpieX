"""Bounded attachment previews for a disposable, resource-limited worker.

Only data supplied in memory is parsed. Never run Office, execute formulas, open
embedded files, resolve external relationships or enable PDF forms/JavaScript.
"""

import codecs
import csv
import io
import math
import re
import stat
import zipfile
from contextlib import closing

from defusedxml import ElementTree

from .media_limits import MAX_DOCUMENT_BYTES, PPTX_ERRORS, PPTX_MAX_PARTS

MAX_CHARS = 16_000
MAX_PAGES = 32
MAX_IMAGES = 4
JPEG_BYTES = (900 * 1024) // MAX_IMAGES
MAX_ROWS = 300
MAX_COLS = 40
MAX_SHEETS = 8
MIB = 1024 * 1024
_OFFICE_BUDGET = 32 * MIB
_OFFICE_MAX_PARTS = 512
_SLIDE_XML = re.compile(r"ppt/slides/[^/]+\.xml")
_IGNORED_MEDIA = re.compile(
    r"(?:ppt|word|xl)/media/[^/]+\."
    r"(?:jpe?g|png|gif|bmp|tiff?|webp|emf|wmf|svg|heic|heif|mp[34]|m4[av]|wav|avi|mov|wmv)"
)
_TRUNCATED = "\n【内容已截断，未完整读取，请缩小文件范围后重发。】"
_BAD_PACKAGE = "文档损坏、加密或格式不符，请另存为普通文件后重发。"
_TOO_COMPLEX = "文档过大或结构过于复杂，请拆分后重发。"
_UNSAFE = "不支持加密、含宏或结构异常的文档。"
_EMPTY = "未提取到可读正文，请改发截图或纯文本。"


class _Rejected(ValueError):
    """Only constant, non-sensitive messages are safe to expose to the sender."""


class _PptxInput(zipfile.ZipFile):
    """Only explicit PPTX input can use a larger directory and lazy slide budget."""

    xml_remaining = _OFFICE_BUDGET


def _complexity(pptx_input, reason):
    return _Rejected(PPTX_ERRORS[reason] if pptx_input else _TOO_COMPLEX)


class _Preview:
    def __init__(self):
        self.text = io.StringIO()
        self.images = []
        self.truncated = False
        self.has_content = False

    def add(self, text, *, heading=False):
        remaining = MAX_CHARS - self.text.tell()
        self.truncated |= len(text) > remaining
        if remaining:
            self.text.write(text[:remaining])
            if not heading and text.strip():
                self.has_content = True

    @property
    def full(self):
        return self.text.tell() >= MAX_CHARS

    def finish(self):
        if not self.has_content and not self.images:
            raise _Rejected(_TOO_COMPLEX if self.truncated else _EMPTY)
        text = self.text.getvalue().strip()
        if self.truncated:
            text = text[: MAX_CHARS - len(_TRUNCATED)] + _TRUNCATED
        return text, self.images


def _jpeg(page):
    width, height = page.get_size()
    if not all(math.isfinite(v) and 0 < v <= 100_000 for v in (width, height)):
        raise _Rejected(_TOO_COMPLEX)
    scale = min(3, 1440 / max(width, height))
    with closing(page.render(scale=scale, may_draw_forms=False)) as bitmap:
        image = bitmap.to_pil().convert("RGB")
    for edge, quality in ((1440, 82), (1200, 68), (940, 56), (680, 46), (480, 40)):
        image.thumbnail((edge, edge))
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=quality)
        if buf.tell() <= JPEG_BYTES:
            return buf.getvalue()
    raise _Rejected(_TOO_COMPLEX)


def _pdf(payload, out):
    import pypdfium2 as pdf
    from pypdfium2 import raw

    if not payload.startswith(b"%PDF-"):
        raise _Rejected(_BAD_PACKAGE)
    with pdf.PdfDocument(payload) as doc:
        if raw.FPDF_GetSecurityHandlerRevision(doc) >= 0:
            raise _Rejected(_UNSAFE)
        out.add(f"PDF 共 {len(doc)} 页，提取文字并附少字页预览。\n", heading=True)
        out.truncated = len(doc) > MAX_PAGES
        for index in range(min(len(doc), MAX_PAGES)):
            if out.full:
                out.truncated = True
                break
            with closing(doc[index]) as page:
                with closing(page.get_textpage()) as layer:
                    if layer.count_chars() > 100_000:
                        raise _Rejected(_TOO_COMPLEX)
                    text = layer.get_text_bounded(errors="replace").replace("\x00", "").strip()
                out.add(f"\n第 {index + 1} 页\n", heading=True)
                if text:
                    out.add(text.replace("\r\n", "\n") + "\n")
                if len(text) < 32 or text.count("\ufffd") > len(text) // 10:
                    if len(out.images) < MAX_IMAGES:
                        out.images.append(_jpeg(page))
                        out.add(f"[本文件预览图 {len(out.images)}]\n", heading=True)
                    else:
                        out.truncated = True


def _check_package(archive, *, text_only=False):
    files = archive.infolist()
    deck = text_only and isinstance(archive, _PptxInput)
    # Keep the combined expanded size bounded, even for parts we never open.
    budget = _OFFICE_BUDGET
    allowance = MAX_DOCUMENT_BYTES if text_only else 0
    if len(files) > (PPTX_MAX_PARTS if deck else _OFFICE_MAX_PARTS):
        raise _complexity(deck, "pptx_entries")
    if sum(f.file_size for f in files) > budget + allowance:
        raise _complexity(deck, "pptx_total")
    names = set()
    for info in files:
        name = info.filename.casefold()
        if (
            name in names
            or len(name) > 256
            or info.orig_filename != info.filename
            or name.startswith("/")
            or "\\" in name
            or ":" in name
            or any(part in (".", "..") for part in name.split("/"))
            or "vbaproject" in name
            or "/macrosheets/" in name
            or stat.S_ISLNK(info.external_attr >> 16)
            or info.flag_bits & 1
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        ):
            raise _Rejected(_UNSAFE)
        if info.file_size > max(MIB, 200 * info.compress_size):
            raise _complexity(deck, "pptx_ratio")
        if not (text_only and _IGNORED_MEDIA.fullmatch(name)):
            if info.file_size > 10 * MIB:
                raise _complexity(deck, "pptx_member")
            # Only presentation order determines which slides are read. Charge
            # those in _xml instead of charging every slide beyond the preview.
            # Notes, embeddings and other parts retain the original total cap.
            if not (deck and _SLIDE_XML.fullmatch(name)):
                budget -= info.file_size
                if budget < 0:
                    raise _complexity(deck, "pptx_total")
        names.add(name)


def _xml(archive, path):
    size = archive.getinfo(path).file_size
    deck = isinstance(archive, _PptxInput)
    if size > 6 * MIB:
        raise _complexity(deck, "pptx_xml_bytes")
    if deck:
        archive.xml_remaining -= size
        if archive.xml_remaining < 0:
            raise _complexity(deck, "pptx_text_budget")
    with archive.open(path) as stream:
        events = ElementTree.iterparse(stream, ("start", "end"), forbid_dtd=True)
        depth = count = 0
        for event, _ in events:
            if event == "start":
                depth += 1
                count += 1
                if depth > 64 or count > 80_000:
                    raise _complexity(deck, "pptx_xml_shape")
            else:
                depth -= 1
    return events.root


def _office(payload, suffix, out):
    if not payload.startswith(b"PK\x03\x04"):
        raise _Rejected(_BAD_PACKAGE)
    # Reject oversized central directories (including ZIP64) before ZipFile
    # allocates one Python object for every entry in an untrusted container.
    end = payload.rfind(b"PK\x05\x06", -65557)
    if end < 0 or end + 22 > len(payload):
        raise _Rejected(_BAD_PACKAGE)
    deck = suffix == ".pptx"
    if int.from_bytes(payload[end + 12 : end + 16], "little") > MIB or (
        payload[end - 20 : end - 16] == b"PK\x06\x07"
    ):
        raise _complexity(deck, "pptx_directory")
    if int.from_bytes(payload[end + 10 : end + 12], "little") > (
        PPTX_MAX_PARTS if deck else _OFFICE_MAX_PARTS
    ):
        raise _complexity(deck, "pptx_entries")
    archive_type = _PptxInput if deck else zipfile.ZipFile
    with archive_type(io.BytesIO(payload)) as archive:
        _check_package(archive, text_only=True)
        types = _xml(archive, "[Content_Types].xml")
        if any(
            re.search(r"macroenabled|vbaproject|macrosheet", part.get("ContentType", ""), re.IGNORECASE)
            for part in types
        ):
            raise _Rejected(_UNSAFE)
        roots = {"word/document.xml": ".docx", "xl/workbook.xml": ".xlsx", "ppt/presentation.xml": ".pptx"}
        matches = roots.keys() & set(archive.namelist())
        if len(matches) != 1:
            raise _Rejected(_BAD_PACKAGE)
        actual = roots[matches.pop()]
        if suffix not in ("detect", actual):
            raise _Rejected(_BAD_PACKAGE)
        suffix = actual
        if suffix == ".docx":
            _word(archive, out)
        elif suffix == ".pptx":
            from .presentation_input import pptx

            pptx(archive, out)
            if deck and out.truncated and not out.has_content:
                raise _Rejected(PPTX_ERRORS["pptx_no_text"])
        else:
            _workbook(archive, out)
        return suffix


def detect_office(payload):
    """Read an extensionless Office file only inside the sandbox, with the usual ZIP/XML limits."""
    out = _Preview()
    try:
        kind = _office(payload, "detect", out)
        return kind, out.finish()
    except _Rejected:
        raise
    except Exception:  # noqa: BLE001 - never return raw XML/ZIP diagnostics.
        raise ValueError(_BAD_PACKAGE) from None


def _word(archive, out):
    doc = _xml(archive, "word/document.xml")
    body = doc.find("{*}body")
    if body is None:
        raise _Rejected(_BAD_PACKAGE)
    out.add("Word 正文和表格，不含图片、批注和页眉页脚。\n", heading=True)
    ns = body.tag.removesuffix("body")

    def visit(node, in_cell=False):
        if out.full:
            out.truncated = True
            return
        tag = node.tag.removeprefix(ns)
        if tag in ("del", "moveFrom", "drawing", "pict", "object", "altChunk"):
            return
        if tag == "r" and node.find(f"{ns}rPr/{ns}vanish") is not None:
            return
        if tag == "t":
            out.add(node.text or "")
        elif tag in ("br", "cr", "tab"):
            out.add("\t" if tag == "tab" else "\n")
        else:
            for child in node:
                visit(child, tag == "tc")
            if tag == "p" and in_cell:
                out.add(" ")
            elif tag in ("p", "tr"):
                out.add("\n")
            elif tag == "tc":
                out.add("\t")

    visit(body)


def _rich_text(node):
    return "".join(part.text or "" for part in node.findall("{*}t") + node.findall("{*}r/{*}t"))


def _cell_value(cell, shared):
    kind = cell.get("t", "n")
    raw = cell.findtext("{*}v", "")
    if not raw and cell.find("{*}f") is not None:
        return "[公式无缓存值]"
    if kind == "s":
        if not raw.isdecimal() or int(raw) >= len(shared):
            raise _Rejected(_BAD_PACKAGE)
        return shared[int(raw)]
    if kind == "inlineStr":
        inline = cell.find("{*}is")
        return _rich_text(inline) if inline is not None else ""
    if kind == "b":
        return {"1": "TRUE", "0": "FALSE"}.get(raw, raw)
    return raw


def _column(address, default):
    if not address:
        return default
    match = re.fullmatch("([A-Z]{1,3})[1-9][0-9]{0,6}", address)
    if not match:
        raise _Rejected(_BAD_PACKAGE)
    n = 0
    for char in match[1]:
        n = 26 * n + ord(char) - ord("A") + 1
    return n


def _sheet(sheet, shared, out):
    hidden = set()
    for col in sheet.iterfind("{*}cols/{*}col"):
        if col.get("hidden") in ("true", "1"):
            lo, hi = int(col.get("min")), int(col.get("max"))
            hidden.update(range(max(1, lo), min(MAX_COLS, hi) + 1))
    for pos, row in enumerate(sheet.iterfind("{*}sheetData/{*}row"), start=1):
        if pos > MAX_ROWS or out.full:
            out.truncated = True
            break
        if row.get("hidden") in ("true", "1"):
            continue
        cells = []
        column = 0
        for cell in row.iterfind("{*}c"):
            next_column = _column(cell.get("r"), column + 1)
            if next_column <= column:
                raise _Rejected(_BAD_PACKAGE)
            column = next_column
            if column > MAX_COLS:
                out.truncated = True
                break
            if column in hidden:
                continue
            value = _cell_value(cell, shared)
            if value:
                address = cell.get("r") or f"R{pos}C{column}"
                if len(value) > 1024:
                    out.truncated = True
                cells.append(f"{address}={value[:1024]}")
        if cells:
            out.add("\t".join(cells) + "\n")


def _workbook(archive, out):
    workbook = _xml(archive, "xl/workbook.xml")
    links = _xml(archive, "xl/_rels/workbook.xml.rels")
    sheets = {}
    for rel in links:
        if not rel.get("Type", "").endswith("/worksheet"):
            continue
        if rel.get("TargetMode", "Internal") != "Internal":
            raise _Rejected(_UNSAFE)
        target = rel.get("Target", "").removeprefix("/xl/")
        if not re.fullmatch(r"worksheets/[^/]+\.xml", target):
            raise _Rejected(_UNSAFE)
        sheets[rel.get("Id")] = "xl/" + target
    shared = []
    if "xl/sharedStrings.xml" in archive.namelist():
        strings = _xml(archive, "xl/sharedStrings.xml")
        shared = [_rich_text(node) for node in strings.iterfind("{*}si")]
    out.add("Excel 可见单元格原始值。日期可能是序列号，公式仅取缓存，可能过时。\n", heading=True)
    seen = set()
    for sheet in workbook.iterfind("{*}sheets/{*}sheet"):
        if sheet.get("state", "visible") != "visible":
            continue
        if len(seen) >= MAX_SHEETS or out.full:
            out.truncated = True
            break
        link = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
        if link not in sheets:
            out.truncated = True
            continue
        path = sheets[link]
        if path in seen:
            raise _Rejected(_BAD_PACKAGE)
        seen.add(path)
        out.add(f"\n工作表 {sheet.get('name', '')[:100]}\n", heading=True)
        _sheet(_xml(archive, path), shared, out)


def _plain(payload, suffix, out):
    if payload.startswith((b"PK\x03\x04", b"%PDF-", b"\xd0\xcf\x11\xe0")):
        raise _Rejected(_BAD_PACKAGE)
    sample = payload[: 256 * 1024]
    out.truncated = len(payload) > len(sample)
    encodings = ("utf-16",) if sample.startswith((b"\xff\xfe", b"\xfe\xff")) else ("utf-8-sig", "gb18030")
    for encoding in encodings:
        try:
            text = codecs.getincrementaldecoder(encoding)().decode(sample, final=not out.truncated)
            break
        except UnicodeDecodeError:
            pass
    else:
        raise _Rejected("文本编码无法识别，请另存为 UTF-8。")
    if re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f]", text):
        raise _Rejected(_BAD_PACKAGE)
    if suffix == ".txt":
        out.add(text)
        return
    header = text.split("\n", 1)[0]
    separator = max(",\t;", key=header.count)
    rows = csv.reader(io.StringIO(text, newline=""), delimiter=separator)
    for pos, row in enumerate(rows, start=1):
        if pos > MAX_ROWS or out.full:
            out.truncated = True
            break
        if len(row) > MAX_COLS:
            out.truncated = True
        if any(row):
            out.add(f"{pos}\t" + "\t".join(row[:MAX_COLS]) + "\n")


def extract_document(payload: bytes, suffix: str) -> tuple[str, list[bytes]]:
    """Return untrusted preview text and JPEG previews. Errors never include document text."""
    if not isinstance(payload, bytes) or not payload:
        raise _Rejected(_EMPTY)
    if len(payload) > MAX_DOCUMENT_BYTES:
        raise _Rejected(f"文档超过 {MAX_DOCUMENT_BYTES // MIB} MiB，请拆分后重发。")
    out = _Preview()
    try:
        if suffix == ".pdf":
            _pdf(payload, out)
        elif suffix in (".docx", ".xlsx", ".pptx"):
            _office(payload, suffix, out)
        elif suffix in (".doc", ".xls"):
            from .legacy_office import extract_legacy

            extract_legacy(payload, suffix, out)
        elif suffix == ".ppt":
            from .presentation_input import ppt

            ppt(payload, out)
        elif suffix in (".txt", ".csv"):
            _plain(payload, suffix, out)
        else:
            raise _Rejected("暂支持 PDF、DOC/DOCX、XLS/XLSX、PPT/PPTX、CSV 和 TXT，请转换格式后重发。")
        return out.finish()
    except _Rejected:
        raise
    except Exception:  # noqa: BLE001 - treat all parser exceptions as untrusted.
        # Native/ZIP/XML/CSV diagnostics may contain file contents or internal paths.
        raise ValueError(_BAD_PACKAGE) from None
