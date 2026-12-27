"""Small synthetic PowerPoint decks. No file access, network or Office at runtime."""

import asyncio
import sys
from struct import pack
from unittest.mock import patch

import pytest
from test_documents import package
from test_legacy_office import cfb

from gateway.documents import extract_document
from gateway.media_pipeline import extract


def xml_deck(*slides, extra=None, target="slides/slide1.xml"):
    ids = []
    links = []
    files = dict(extra or {})
    for n, content in enumerate(reversed(slides), 1):
        ids.insert(0, f'<sldId id="{255 + n}" r:id="rId{n}"/>')
        path = f"slides/slide{n}.xml"
        files["ppt/" + path] = content
        dest = target if n == 1 else "/ppt/" + path
        links.append(f'<Relationship Id="rId{n}" Type="rels/slide" Target="{dest}"/>')
    files["ppt/presentation.xml"] = (
        f'<presentation xmlns:r="rels"><sldIdLst>{"".join(ids)}</sldIdLst></presentation>'
    )
    files["ppt/_rels/presentation.xml.rels"] = f"<Relationships>{''.join(links)}</Relationships>"
    return package(files)


def xml_slide(title="项目", show="1"):
    return f"""<sld xmlns="p" xmlns:a="a" show="{show}"><cSld><spTree><grpSp>
       <sp><txBody><a:p><a:r><a:t>{title}</a:t></a:r><a:r><a:t>计划</a:t></a:r>
       <a:br/><a:fld><a:t>2026</a:t></a:fld></a:p></txBody></sp>
       <sp><nvSpPr><cNvPr hidden="true"/></nvSpPr>
       <txBody><a:p><a:r><a:t>SECRET</a:t></a:r></a:p></txBody></sp></grpSp>
       <graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr><a:tc><a:txBody>
       <a:p><a:r><a:t>合计</a:t></a:r></a:p></a:txBody></a:tc></a:tr>
       </a:tbl></a:graphicData></a:graphic></graphicFrame>
       </spTree></cSld></sld>"""


def test_pptx_order_tables_and_hidden_data():
    data = xml_deck(
        xml_slide(),
        xml_slide("SECRET", "0"),
        xml_slide("投资"),
        extra={"ppt/notesSlides/notesSlide1.xml": "SECRET", "ppt/slides/slide4.xml": xml_slide("SECRET")},
    )
    with patch("socket.socket.connect", side_effect=AssertionError):
        text, images = extract_document(data, ".pptx")
    assert text.index("第 1 页\n项目计划\n2026") < text.index("第 3 页\n投资计划")
    assert text.count("合计") == 2
    assert "SECRET" not in text and "第 2 页" not in text and not images


def test_pptx_truncation():
    text, _ = extract_document(xml_deck(*[xml_slide(str(n)) for n in range(33)]), ".pptx")
    assert "第 32 页" in text and "第 33 页" not in text and "截断" in text


def record(kind, body, instance=0, version=0):
    return pack("<HHI", instance << 4 | version, kind, len(body)) + body


def binary_deck(*, macro=False, encrypted=False, cycle=False, malformed=False, updated=False):
    # Document, hidden slide and one visible slide in reverse physical order.
    outline = record(1011, pack("<5I", 3, 0, 0, 256, 0)) + record(4008, b"Outline")
    outline += record(1011, pack("<5I", 2, 0, 0, 257, 0)) + record(4008, b"SECRET")
    vba = record(1023, record(1024, pack("<3I", 0, macro, 2)), 1, 15)
    doc = record(2000, vba, version=15) + record(4080, outline, version=15)
    doc += record(4080, record(4008, b"SECRET"), 2, 15)
    doc = record(1000, doc, version=15)
    hidden = record(1006, record(1017, bytes(10) + b"\x04" + bytes(5)), version=15)
    run = record(4000, "中文标题".encode("utf-16le"))
    if malformed:
        run = run[:-1]
    drawing = record(0xF004, record(0xF00D, run), version=15)
    slide = record(1006, record(1036, drawing, version=15), version=15)
    data = doc + hidden + slide
    directory = len(data)
    data += record(6002, pack("<4I", 3 << 20 | 1, 0, len(doc), len(doc + hidden)))
    offset = len(data)
    data += record(4085, pack("<7I", 0, 0, offset if cycle else 0, directory, 1, 4, 1))
    if updated:
        # Incremental save replaces slide 3 without writing the document or slide 2 again.
        previous = offset
        replacement = len(data)
        drawing = record(0xF004, record(0xF00D, record(4008, b"UPDATED")), version=15)
        data += record(1006, record(1036, drawing, version=15), version=15)
        directory = len(data)
        data += record(6002, pack("<2I", 1 << 20 | 3, replacement))
        offset = len(data)
        data += record(4085, pack("<7I", 0, 0, previous, directory, 1, 4, 1))
    token = 0xF3D1C4DF if encrypted else 0xE391C05F
    cu = record(4086, pack("<3I", 20, token, offset) + bytes(12))
    return cfb({"PowerPoint Document": data, "Current User": cu})


def test_binary_active_slide_outline_and_drawing_only():
    text, images = extract_document(binary_deck(), ".ppt")
    assert "中文标题" in text and "Outline" in text
    assert "SECRET" not in text and "第 2 页" not in text and not images


def test_binary_incremental_save_does_not_disclose_old_revision():
    text, _ = extract_document(binary_deck(updated=True), ".ppt")
    assert "UPDATED" in text and "Outline" in text
    assert "中文标题" not in text and "SECRET" not in text


@pytest.mark.parametrize(
    "data,kind",
    [
        (xml_deck(xml_slide(), target="https://private.invalid/file.xml"), ".pptx"),
        (xml_deck(xml_slide(), target="../private.xml"), ".pptx"),
        (xml_deck(xml_slide(), extra={"ppt/vbaProject.bin": "private"}), ".pptx"),
        (xml_deck(xml_slide("private", show="false")), ".pptx"),
        (binary_deck(encrypted=True), ".ppt"),
        (binary_deck(macro=True), ".ppt"),
        (binary_deck(cycle=True), ".ppt"),
        (binary_deck(malformed=True), ".ppt"),
        (binary_deck(), ".pptx"),
        (xml_deck(xml_slide()), ".ppt"),
    ],
)
def test_reject_unsupported_deck(data, kind):
    with pytest.raises(ValueError) as exc:
        extract_document(data, kind)
    assert "private" not in str(exc.value) and "SECRET" not in str(exc.value)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux media worker")
@pytest.mark.parametrize(
    "data,kind,expected",
    [
        (xml_deck(xml_slide()), ".pptx", "项目计划"),
        (xml_deck(xml_slide()), "detect", "项目计划"),
        (binary_deck(), ".ppt", "中文标题"),
    ],
)
def test_worker(data, kind, expected):
    text, images = asyncio.run(extract(data, kind))
    assert expected in text and "SECRET" not in text and not images
