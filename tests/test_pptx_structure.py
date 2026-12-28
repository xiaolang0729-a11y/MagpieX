"""Exercise input-only PPTX limits with synthetic decks, no customer files."""

import asyncio
import io
import sys
import zipfile

import pytest
from test_documents import package
from test_presentation_input import xml_deck, xml_slide

from gateway import documents, media_pipeline
from gateway.media_limits import PPTX_ERRORS, PPTX_MAX_PARTS

MIB = 1 << 20


def _media(n):
    return {f"ppt/media/image{i}.jpeg": b"" for i in range(n)}


def many_parts_deck(title="产品") -> bytes:
    # 24 pages with separate relationship files and 24 media parts per page.
    # The text-only worker must follow presentation order and ignore the media.
    pages = [xml_slide(f"{title}{n}") for n in range(1, 25)]
    extras = {}
    for n in range(1, 25):
        images = range((n - 1) * 24, n * 24)
        links = "".join(
            f'<Relationship Id="rId{i}" Type="rels/image" Target="../media/image{i}.jpeg"/>' for i in images
        )
        extras[f"ppt/slides/_rels/slide{n}.xml.rels"] = f"<Relationships>{links}</Relationships>"
    base = xml_deck(*pages, extra=extras)

    def make_deck(size):
        data = io.BytesIO(base)
        block = bytes(size // 576)
        with zipfile.ZipFile(data, mode="a") as archive:
            for i in range(576):
                archive.writestr(f"ppt/media/image{i}.jpeg", block if i else block + bytes(size % 576))
        return data.getvalue()

    payload = make_deck(37 * MIB - len(make_deck(0)))
    assert len(payload) == 37 * MIB
    return payload


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_37_mib_deck_with_many_parts_through_worker():
    text, images = asyncio.run(media_pipeline.extract(many_parts_deck(), ".pptx"))
    assert text.index("第 1 页\n产品1计划") < text.index("第 24 页\n产品24计划")
    assert not images


def test_expanded_part_count_only_applies_to_explicit_pptx_input():
    data = xml_deck(xml_slide(), extra=_media(PPTX_MAX_PARTS - 4))
    assert "项目" in documents.extract_document(data, ".pptx")[0]
    with pytest.raises(ValueError, match="复杂"):
        documents.detect_office(data)
    with zipfile.ZipFile(io.BytesIO(data)) as archive, pytest.raises(ValueError, match="复杂"):
        documents._check_package(archive)
    for suffix, root in ((".docx", "word/document.xml"), (".xlsx", "xl/workbook.xml")):
        with pytest.raises(ValueError, match="复杂"):
            documents.extract_document(package({root: "<body/>", **_media(511)}), suffix)


def test_declared_and_actual_part_counts_are_bounded():
    data = xml_deck(xml_slide(), extra=_media(PPTX_MAX_PARTS - 3))
    # Underreporting the number in EOCD must not skip the actual member check.
    for payload in (data, data[:-14] + bytes(4) + data[-10:]):
        with pytest.raises(ValueError, match=PPTX_ERRORS["pptx_entries"]):
            documents.extract_document(payload, ".pptx")


def test_large_index_and_zip64_locator_rejected_before_unpacking():
    data = xml_deck(xml_slide())
    oversized = data[:-10] + (MIB + 1).to_bytes(4, "little") + data[-6:]
    zip64 = data[:-22] + b"PK\x06\x07" + bytes(16) + data[-22:]
    for payload in (oversized, zip64):
        with pytest.raises(ValueError, match=PPTX_ERRORS["pptx_directory"]):
            documents.extract_document(payload, ".pptx")


def test_only_referenced_preview_slides_spend_xml_budget():
    slide = xml_slide().encode()
    # 36 slides exceed 32 MiB expanded, but the preview of 32 fits.
    deck = xml_deck(*[slide.ljust(960 * 1024)] * 36)
    text, _ = documents.extract_document(deck, ".pptx")
    assert "第 32 页" in text and "截断" in text
    # The manifest, presentation and relationships also spend this budget.
    with pytest.raises(ValueError, match=PPTX_ERRORS["pptx_text_budget"]):
        documents.extract_document(xml_deck(*[slide.ljust(MIB)] * 32), ".pptx")


def test_truncated_deck_without_text_gets_specific_advice():
    empty = "<sld><cSld><spTree/></cSld></sld>"
    with pytest.raises(ValueError, match=PPTX_ERRORS["pptx_no_text"]):
        documents.extract_document(xml_deck(*[empty] * 32, xml_slide()), ".pptx")


@pytest.mark.parametrize(
    "part,content,reason",
    [
        ("ppt/media/image9999.jpeg", lambda: bytes(2 * MIB), "pptx_ratio"),
        (zipfile.ZipInfo("ppt/embeddings/ole.bin"), lambda: bytes(10 * MIB + 1), "pptx_member"),
        (zipfile.ZipInfo("ppt/presentation.xml"), lambda: bytes(6 * MIB + 1), "pptx_xml_bytes"),
        ("ppt/presentation.xml", lambda: "<x>" * 65 + "</x>" * 65, "pptx_xml_shape"),
        ("ppt/presentation.xml", lambda: "<x>" + "<a/>" * 80000 + "</x>", "pptx_xml_shape"),
    ],
)
def test_many_parts_do_not_bypass_member_and_xml_limits(part, content, reason):
    data = package({**_media(512), part: content()})
    with pytest.raises(ValueError, match=PPTX_ERRORS[reason]):
        documents.extract_document(data, ".pptx")


def test_media_and_unopened_parts_still_count_towards_total_expanded_size():
    block = bytes(MIB)
    data = xml_deck(xml_slide(), extra={name: block for name in _media(133)})
    with pytest.raises(ValueError, match=PPTX_ERRORS["pptx_total"]):
        documents.extract_document(data, ".pptx")


def test_many_parts_do_not_bypass_safety_checks():
    for name in ("ppt/vbaProject.bin", "ppt/../media/image.png", "ppt/media/IMAGE1.JPEG"):
        with pytest.raises(ValueError, match="含宏"):
            documents.extract_document(xml_deck(xml_slide(), extra={**_media(512), name: b"bad"}), ".pptx")
    with pytest.raises(ValueError, match="含宏"):
        data = package(_media(512), types='<Types><Override ContentType="macroEnabled"/></Types>')
        documents.extract_document(data, ".pptx")
