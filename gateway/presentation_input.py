"""Read slide text only. Ignore notes, masters, attachments and all external content."""

import re
from struct import unpack_from

from .documents import _BAD_PACKAGE, _TOO_COMPLEX, _UNSAFE, MAX_CHARS, MAX_PAGES, _Rejected, _xml


def _heading(out, kind):
    out.add(f"{kind} 幻灯片文字，跳过隐藏页，不含图片、图表、备注和母版，排版可能有差异。\n", heading=True)


def _shapes(tree, out):
    """Follow normal shape/group text and table cells, never alternative representations."""
    for child in tree:
        if out.full:
            out.truncated = True
            return
        tag = child.tag.rsplit("}", 1)[-1]
        if tag not in ("sp", "grpSp", "graphicFrame", "cxnSp"):
            continue
        props = child.find("*/{*}cNvPr")
        if props is not None and props.get("hidden", "0") not in ("false", "0", "off"):
            continue
        if tag == "grpSp":
            _shapes(child, out)
            continue
        path = "{*}txBody"
        if tag == "graphicFrame":
            path = "{*}graphic/{*}graphicData/{*}tbl/{*}tr/{*}tc/" + path
        for paragraph in child.iterfind(path + "/{*}p"):
            for run in paragraph:
                part = run.tag.rsplit("}", 1)[-1]
                if part in ("r", "fld"):
                    out.add(run.findtext("{*}t", ""))
                elif part == "br":
                    out.add("\n")
            out.add("\n")


def pptx(archive, out):
    """Use presentation order, not archive order. The ZIP itself is checked by documents._office."""
    deck = _xml(archive, "ppt/presentation.xml")
    links = _xml(archive, "ppt/_rels/presentation.xml.rels")
    paths = {}
    for rel in links:
        if not rel.get("Type", "").endswith("/slide"):
            continue
        target = rel.get("Target", "").removeprefix("/ppt/")
        key = rel.get("Id")
        if (
            rel.get("TargetMode", "Internal") != "Internal"
            or not re.fullmatch(r"slides/[^/]+\.xml", target)
            or not key
            or key in paths
        ):
            raise _Rejected(_UNSAFE)
        paths[key] = "ppt/" + target
    _heading(out, "PPTX")
    seen = set()
    for n, item in enumerate(deck.iterfind("{*}sldIdLst/{*}sldId"), 1):
        if n > MAX_PAGES or out.full:
            out.truncated = True
            break
        link = next((v for k, v in item.attrib.items() if k.endswith("}id")), None)
        if link not in paths or paths[link] in seen:
            raise _Rejected(_BAD_PACKAGE)
        seen.add(paths[link])
        slide = _xml(archive, paths[link])
        if slide.get("show", "1") not in ("1", "true", "on"):
            continue
        tree = slide.find("{*}cSld/{*}spTree")
        if tree is None:
            raise _Rejected(_BAD_PACKAGE)
        out.add(f"\n第 {n} 页\n", heading=True)
        _shapes(tree, out)


# [MS-PPT] record headers consist of version/instance, type, and payload byte count.
# Slices are memoryviews into one bounded stream. No scanning strings in unreferenced bytes.
def _record(data, offset, expected=None):
    flags, kind, size = unpack_from("<HHI", data, offset)
    end = offset + 8 + size
    if end > len(data) or (expected is not None and kind != expected):
        raise _Rejected(_BAD_PACKAGE)
    return kind, flags >> 4, data[offset + 8 : end]


def _records(data):
    pos = 0
    count = 0
    while pos < len(data):
        count += 1
        if count > 80_000:
            raise _Rejected(_TOO_COMPLEX)
        kind, index, body = _record(data, pos)
        pos += len(body) + 8
        yield kind, index, body


def _directory(data, user):
    """Resolve UserEditAtom chains newest first so incremental saves override old slide revisions."""
    _, _, current = _record(user, 0, 4086)
    token, edit = unpack_from("<II", current, 4)
    if token != 0xE391C05F:
        raise _Rejected(_UNSAFE)
    offsets = {}
    doc_id = None
    entries = 0
    for _ in range(256):
        _, _, info = _record(data, edit, 4085)
        if len(info) != 28:  # The extra encryption session field denotes a protected presentation.
            raise _Rejected(_UNSAFE)
        previous, directory, ident = unpack_from("<III", info, 8)
        if doc_id is None:
            doc_id = ident
        kind, _, table = _record(data, directory)
        if kind not in (6001, 6002) or previous >= edit or directory >= edit:
            raise _Rejected(_BAD_PACKAGE)
        pos = 0
        while pos < len(table):
            header = unpack_from("<I", table, pos)[0]
            pos += 4
            count, first = header >> 20, header & 0xFFFFF
            entries += count
            if entries > 65536:
                raise _Rejected(_TOO_COMPLEX)
            if not count or first == 0 or pos + 4 * count > len(table):
                raise _Rejected(_BAD_PACKAGE)
            for pid in range(first, first + count):
                offsets.setdefault(pid, unpack_from("<I", table, pos)[0])
                pos += 4
        if not previous or kind == 6001:
            return offsets, _record(data, offsets[doc_id], 1000)[2]
        edit = previous
    raise _Rejected(_TOO_COMPLEX)


def _outline(document):
    # VBA in binary PowerPoint may be compressed in the document stream itself,
    # even if the CFB directory has no VBA storage.
    outline = None
    for kind, index, body in _records(document):
        if kind == 2000:  # DocInfoList
            for tag, _, info in _records(body):
                if tag == 1023:  # VBAInfo
                    _, _, vba = _record(info, 0, 1024)
                    if len(vba) != 12 or len(info) != 20 or unpack_from("<I", vba, 4)[0]:
                        raise _Rejected(_UNSAFE)
        if kind == 4080 and index == 0:  # SlideListWithText: instance 1 = masters, 2 = notes.
            if outline is not None:
                raise _Rejected(_BAD_PACKAGE)
            outline = body
    if outline is None:
        raise _Rejected(_BAD_PACKAGE)
    return outline


def _drawing_text(data, depth=0):
    if depth > 24:
        raise _Rejected(_TOO_COMPLEX)
    for kind, _, body in _records(data):
        if kind in (0xF002, 0xF003, 0xF004):  # OfficeArt drawing / group / shape containers.
            yield from _drawing_text(body, depth + 1)
        elif kind == 0xF00D:  # OfficeArtClientTextbox
            yield from _records(body)


def _add_text(kind, body, out):
    if kind not in (4000, 4008):
        return
    # TextBytesAtom stores one low byte per Unicode character.
    width = 2 if kind == 4000 else 1
    if len(body) % width:
        raise _Rejected(_BAD_PACKAGE)
    if len(body) > MAX_CHARS * width:
        out.truncated = True
        body = body[: MAX_CHARS * width]
    value = body.tobytes().decode("utf-16-le" if width == 2 else "latin-1", errors="replace")
    out.add(value.replace("\x00", "").replace("\r", "\n").replace("\v", "\n") + "\n")


def ppt(payload, out):
    """Follow the active slide list only. Ignore all nested OLE objects and image data."""
    from .legacy_office import open_legacy, read_stream

    with open_legacy(payload, ".ppt") as ole:
        user = memoryview(read_stream(ole, "Current User"))
        data = memoryview(read_stream(ole, "PowerPoint Document"))
    offsets, document = _directory(data, user)
    _heading(out, "PPT")
    seen = set()
    visible = False
    for kind, _, body in _records(_outline(document)):
        if out.full:
            out.truncated = True
            break
        if kind != 1011:  # Text in the outline belongs to the preceding SlidePersistAtom.
            if visible:
                _add_text(kind, body, out)
            continue
        if len(seen) >= MAX_PAGES:
            out.truncated = True
            break
        if len(body) != 20:
            raise _Rejected(_BAD_PACKAGE)
        offset = offsets[unpack_from("<I", body)[0]]
        if offset in seen:
            raise _Rejected(_BAD_PACKAGE)
        seen.add(offset)
        _, _, slide = _record(data, offset, 1006)
        # SSSlideInfoAtom.fHidden is bit 2 of the flags at byte 10.
        visible = not any(t == 1017 and b[10] & 4 for t, _, b in _records(slide))
        if visible:
            out.add(f"\n第 {len(seen)} 页\n", heading=True)
            for tag, _, part in _records(slide):
                if tag == 1036:  # PPDrawing
                    for atom, _, value in _drawing_text(part):
                        _add_text(atom, value, out)
                        if out.full:
                            out.truncated = True
                            break
