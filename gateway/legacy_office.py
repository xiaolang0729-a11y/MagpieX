"""In-memory Word 97–2003, Excel and shared PowerPoint compound-file checks.

Invoked only from the isolated media worker. Never extract OLE attachments,
execute Office, evaluate expressions, refresh links or dump raw stream text.
"""

import io
import struct
from contextlib import contextmanager

from .documents import (
    _BAD_PACKAGE,
    _TOO_COMPLEX,
    _UNSAFE,
    MAX_CHARS,
    MAX_COLS,
    MAX_ROWS,
    MAX_SHEETS,
    _Rejected,
)
from .media_limits import MAX_DOCUMENT_BYTES

_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_FORMATS = {".doc": {"worddocument"}, ".xls": {"workbook", "book"}, ".ppt": {"powerpoint document"}}
_BLOCKED = {
    "encryptedpackage",
    "encryptioninfo",
    "\x06dataspaces",
    "macros",
    "vba",
    "_vba_project",
    "_vba_project_cur",
    "projectwm",
    "project",
    "wordbasic",
    "objectpool",
    "mbd",
}


@contextmanager
def open_legacy(payload, suffix):
    """Validate the container and the unique top-level format before selecting streams."""
    import olefile

    if not payload.startswith(_OLE) or not 512 <= len(payload) <= MAX_DOCUMENT_BYTES:
        raise _Rejected(_BAD_PACKAGE)
    with olefile.OleFileIO(io.BytesIO(payload), raise_defects=olefile.DEFECT_INCORRECT) as ole:
        if len(ole.direntries) > 2048:
            raise _Rejected(_TOO_COMPLEX)
        roots = set()
        for path in ole.listdir(streams=True, storages=True):
            if len(path) > 16:
                raise _Rejected(_TOO_COMPLEX)
            if any(name.casefold() in _BLOCKED for name in path):
                raise _Rejected(_UNSAFE)
            if len(path) == 1:
                roots.add(path[0].casefold())
        possible = roots & set.union(*_FORMATS.values())
        if len(possible) != 1 or not possible <= _FORMATS[suffix]:
            raise _Rejected(_BAD_PACKAGE)
        yield ole


def read_stream(ole, name):
    size = ole.get_size(name)
    if not 0 < size <= MAX_DOCUMENT_BYTES:
        raise _Rejected(_TOO_COMPLEX)
    with ole.openstream(name) as stream:
        result = stream.read()
    if len(result) != size:
        raise _Rejected(_BAD_PACKAGE)
    return result


def _u32(data, offset):
    return struct.unpack_from("<I", data, offset)[0]


def _fib_range(word, table, index):
    # [MS-DOC] FibRgFcLcb97 starts at offset 154 in the Word 97+ FIB.
    offset, length = struct.unpack_from("<II", word, 154 + 8 * index)
    if not length:
        return b""
    if length > 2 << 20:
        raise _Rejected(_TOO_COMPLEX)
    if offset + length > len(table):
        raise _Rejected(_BAD_PACKAGE)
    return table[offset : offset + length]


def _check_char_props(data):
    # Decline explicit revision deletions and hidden runs instead of exposing
    # them as ordinary body text. This does not resolve inherited Word styles.
    # spra (the top three bits) determines each sprm operand length.
    offset = 0
    while offset < len(data):
        sprm = struct.unpack_from("<H", data, offset)[0]
        offset += 2
        width = (1, 1, 2, 4, 2, 2, None, 3)[sprm >> 13]
        if width is None:
            width = 1 + data[offset]
        if offset + width > len(data):
            raise _Rejected(_BAD_PACKAGE)
        if sprm in (0x0800, 0x083C) and data[offset] not in (0, 128):
            raise _Rejected("文档含修订或隐藏文字，请确认可见内容后导出为 PDF。")
        offset += width


def _check_runs(word, table):
    # PlcfBteChpx indexes the 512-byte character formatting pages.
    runs = _fib_range(word, table, 12)
    if not runs:
        return
    count, extra = divmod(len(runs) - 4, 8)
    if extra or count <= 0:
        raise _Rejected(_BAD_PACKAGE)
    if count > 2048:
        raise _Rejected(_TOO_COMPLEX)
    for i in range(count):
        offset = _u32(runs, 4 * (count + 1 + i)) * 512
        page = word[offset : offset + 512]
        if len(page) != 512 or page[511] > 101:
            raise _Rejected(_BAD_PACKAGE)
        first = 4 * (page[511] + 1)
        for pointer in page[first : first + page[511]]:
            if pointer:
                start = pointer * 2
                stop = start + 1 + page[start]
                if stop > 511:
                    raise _Rejected(_BAD_PACKAGE)
                _check_char_props(page[start + 1 : stop])


def _pieces(clx):
    # Skip counted property records. Never scan unused sectors for strings.
    offset = 0
    while offset < len(clx) and clx[offset] == 1:
        size = struct.unpack_from("<H", clx, offset + 1)[0]
        offset += 3
        _check_char_props(clx[offset : offset + size])
        offset += size
    if offset >= len(clx) or clx[offset] != 2:
        raise _Rejected(_BAD_PACKAGE)
    size = _u32(clx, offset + 1)
    records = clx[offset + 5 :]
    count, extra = divmod(size - 4, 12)
    if size != len(records) or extra or count < 1 or _u32(records, 0):
        raise _Rejected(_BAD_PACKAGE)
    if count > 32768:
        raise _Rejected(_TOO_COMPLEX)
    previous = 0
    for pos in range(count):
        stop = _u32(records, (pos + 1) * 4)
        descriptor = _u32(records, (count + 1) * 4 + pos * 8 + 2)
        compressed = bool(descriptor & 0x40000000)
        raw = descriptor & 0x3FFFFFFF
        if stop < previous or descriptor & 0x80000000 or (compressed and raw % 2):
            raise _Rejected(_BAD_PACKAGE)
        yield previous, stop, raw // 2 if compressed else raw, compressed
        previous = stop


def _body_text(text):
    # Omit field instructions (including hyperlink targets), keep displayed results.
    fields = []
    hidden = 0
    for ch in text:
        if ch == "\x13":
            fields.append(True)
            hidden += 1
        elif ch == "\x14" and fields and fields[-1]:
            fields[-1] = False
            hidden -= 1
        elif ch == "\x15" and fields:
            hidden -= fields.pop()
        elif not hidden:
            if ch in "\r\n\v\f":
                yield "\n"
            elif ch in "\t\x07":
                yield "\t"
            elif ch >= " ":
                yield ch


def _doc(ole, out):
    word = read_stream(ole, "WordDocument")
    magic, version = struct.unpack_from("<HH", word)
    flags = struct.unpack_from("<H", word, 10)[0]
    if magic != 0xA5EC or not 0xC1 <= version <= 0x112:
        raise _Rejected(_BAD_PACKAGE)
    if flags & 0x8100 or _u32(word, 88):  # fEncrypted, fObfuscated, ccpMcr
        raise _Rejected(_UNSAFE)
    if struct.unpack_from("<H", word, 32)[0] != 14 or struct.unpack_from("<H", word, 62)[0] != 22:
        raise _Rejected(_BAD_PACKAGE)
    table = read_stream(ole, "1Table" if flags & 0x200 else "0Table")
    _check_runs(word, table)
    # Only the current main story. Footnotes, comments and headers follow ccpText.
    length = _u32(word, 76)
    if length > len(word):
        raise _Rejected(_BAD_PACKAGE)
    budget = min(length, 4 * MAX_CHARS)
    chunks = []
    used = 0
    for start, end, offset, compressed in _pieces(_fib_range(word, table, 33)):
        if start >= length:
            break
        width = 1 if compressed else 2
        if offset < 512 or offset + (min(end, length) - start) * width > len(word):
            raise _Rejected(_BAD_PACKAGE)
        if start < budget:
            raw = word[offset : offset + (min(end, budget) - start) * width]
            chunks.append(raw.decode("cp1252" if compressed else "utf-16le", errors="replace"))
        used = min(end, length)
    if used != length:
        raise _Rejected(_BAD_PACKAGE)
    out.truncated |= budget < length
    out.add("DOC 主文档文字，未读取图片、批注和页眉页脚，不还原排版或样式。\n", heading=True)
    out.add("".join(_body_text("".join(chunks))))


def _safe_biff(data):
    # BIFF5/8 workbook only. Check the entire sequence before xlrd loads
    # individual sheets, as macro sheets may be hidden or skipped by readers.
    if struct.unpack_from("<H", data)[0] != 0x0809 or _u32(data, 4) not in (0x00050500, 0x00050600):
        raise _Rejected(_BAD_PACKAGE)
    offset = 0
    cleaned = None
    while offset + 4 <= len(data):
        kind, size = struct.unpack_from("<HH", data, offset)
        offset += 4
        if kind == size == 0:  # trailing padding
            if any(memoryview(data)[offset:]):
                raise _Rejected(_BAD_PACKAGE)
            break
        if offset + size > len(data):
            raise _Rejected(_BAD_PACKAGE)
        if kind == 0x18:  # NAME
            if size < 14 or data[offset] & 0x0E:  # function, VBA or macro
                raise _Rejected(_UNSAFE)
            # xlrd normally evaluates defined names even when retrieving only cached
            # cell values. Mask this record in a private copy, keeping all offsets.
            if cleaned is None:
                cleaned = bytearray(data)
            cleaned[offset - 4 : offset - 2] = b"\xff\xff"
        if kind in (0x2F, 0xD3):  # FILEPASS, OBPROJ
            raise _Rejected(_UNSAFE)
        if kind == 0x85 and (size < 6 or data[offset + 5] not in (0, 2)):  # BOUNDSHEET
            raise _Rejected(_UNSAFE)
        if kind == 0x809 and struct.unpack_from("<H", data, offset + 2)[0] in (0x06, 0x40):
            raise _Rejected(_UNSAFE)
        offset += size
    return bytes(cleaned) if cleaned is not None else data


def _xls(ole, out):
    import xlrd

    data = read_stream(ole, "Workbook" if ole.exists("Workbook") else "Book")
    data = _safe_biff(data)
    with xlrd.open_workbook(
        file_contents=data,
        on_demand=True,
        formatting_info=True,
        ragged_rows=True,
        logfile=io.StringIO(),
        use_mmap=False,
    ) as book:
        out.add("XLS 可见单元格原始值。日期可能是序列号，公式仅取缓存，可能过时。\n", heading=True)
        for i in range(book.nsheets):
            if i >= MAX_SHEETS or out.full:
                out.truncated = True
                break
            sheet = book.sheet_by_index(i)
            if not sheet.visibility:
                _xls_sheet(sheet, out)
            book.unload_sheet(i)


def _xls_sheet(sheet, out):
    import xlrd

    out.add(f"\n工作表 {sheet.name[:100]}\n", heading=True)
    out.truncated |= sheet.nrows > MAX_ROWS or sheet.ncols > MAX_COLS
    for row in range(min(sheet.nrows, MAX_ROWS)):
        if out.full:
            out.truncated = True
            break
        if getattr(sheet.rowinfo_map.get(row), "hidden", sheet.default_row_hidden):
            continue
        cells = []
        for col in range(min(sheet.row_len(row), MAX_COLS)):
            if getattr(sheet.colinfo_map.get(col), "hidden", False):
                continue
            cell = sheet.cell(row, col)
            if cell.ctype in (xlrd.XL_CELL_BLANK, xlrd.XL_CELL_EMPTY):
                continue
            value = str(cell.value)
            if cell.ctype == xlrd.XL_CELL_BOOLEAN:
                value = "TRUE" if cell.value else "FALSE"
            elif cell.ctype == xlrd.XL_CELL_ERROR:
                value = "[错误值]"
            if value:
                out.truncated |= len(value) > 1024
                cells.append(f"{xlrd.cellname(row, col)}={value[:1024]}")
        if cells:
            out.add("\t".join(cells) + "\n")


def extract_legacy(payload, suffix, out):
    with open_legacy(payload, suffix) as ole:
        if suffix == ".doc":
            _doc(ole, out)
        elif suffix == ".xls":
            _xls(ole, out)
        else:
            raise _Rejected(_BAD_PACKAGE)
