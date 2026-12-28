"""Large media in incoming Office files is never read by the text-only parser."""

import asyncio
import io
import sys
import zipfile
from types import SimpleNamespace

import pytest
from test_presentation_input import xml_deck, xml_slide

from gateway import documents, media_pipeline

MIB = 1 << 20


def _deck(title, size):
    """Build a deck of an exact byte length without a second large allocation."""
    base = xml_deck(xml_slide(title))

    def with_media(length):
        data = io.BytesIO(base)
        with (
            zipfile.ZipFile(data, mode="a") as archive,
            archive.open("ppt/media/image1.jpeg", "w") as asset,
        ):
            block = bytes(MIB)
            for offset in range(0, length, MIB):
                asset.write(block[: length - offset])
        return data.getvalue()

    payload = with_media(size - len(with_media(0)))
    assert len(payload) == size
    return payload


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
@pytest.mark.parametrize("sizes", [(37, 16), (100,)])
def test_pptx_with_large_media_through_worker(sizes):
    refs = [{"kind": "file", "name": f"{size}.pptx"} for size in sizes]

    async def download(ref, limit):
        size = sizes[refs.index(ref)] * MIB
        assert size <= limit
        return _deck(ref["name"], size)

    parts, images = asyncio.run(media_pipeline.prepare(SimpleNamespace(download_media=download), refs))
    assert len(parts) == len(refs) and not images
    for ref, part in zip(refs, parts, strict=True):
        assert part["format"] == "pptx" and ref["name"] in part["content"]


def test_input_media_exception_does_not_apply_to_output_or_read_assets(monkeypatch):
    data = _deck("见正文", 12 * MIB)
    with zipfile.ZipFile(io.BytesIO(data)) as archive, pytest.raises(ValueError, match="复杂"):
        documents._check_package(archive)

    original = zipfile.ZipFile.open

    def only_xml(self, name, *args, **kwargs):
        assert name.endswith((".xml", ".rels"))
        return original(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", only_xml)
    assert "见正文" in documents.extract_document(data, ".pptx")[0]


@pytest.mark.parametrize(
    "names,mb",
    [
        (["ppt/embeddings/oleObject1.bin"], 11),
        ([f"ppt/notesSlides/notesSlide{n}.xml" for n in range(4)], 9),
    ],
)
def test_non_media_keeps_per_member_and_total_bounds(names, mb):
    data = bytes(mb * MIB)
    deck = xml_deck(xml_slide(), extra={zipfile.ZipInfo(name): data for name in names})
    with pytest.raises(ValueError, match="复杂"):
        documents.extract_document(deck, ".pptx")


def test_ignored_media_still_rejects_extreme_compression():
    deck = xml_deck(xml_slide(), extra={"ppt/media/image1.jpeg": bytes(2 * MIB)})
    with pytest.raises(ValueError, match="复杂"):
        documents.extract_document(deck, ".pptx")
