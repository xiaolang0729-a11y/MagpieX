"""Generated, non-personal Office binaries; no Office executable at test time."""

import asyncio
import struct
import sys

import pytest

from gateway.documents import extract_document
from gateway.media_pipeline import extract


def cfb(streams):
    """Build a small v3 compound file using regular 512-byte sectors and a single FAT."""
    end, free, fat = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    assert 1 <= len(streams) <= 3
    header = bytearray(512)
    header[:8] = bytes.fromhex("D0CF11E0A1B11AE1")
    struct.pack_into("<5H", header, 24, 62, 3, 0xFFFE, 9, 6)
    struct.pack_into("<9I", header, 40, 0, 1, 1, 0, 4096, end, 0, end, 0)
    struct.pack_into("<109I", header, 76, 0, *([free] * 108))
    directory = bytearray(512)
    table = [fat, end]
    data = bytearray()

    def entry(i, name, sector, size):
        label = (name + "\x00").encode("utf-16le")
        directory[i * 128 : i * 128 + len(label)] = label
        sibling = i + 1 if 0 < i < len(streams) else free
        struct.pack_into(
            "<HBBIII",
            directory,
            i * 128 + 64,
            len(label),
            2 if i else 5,
            1,
            free,
            sibling,
            free if i else 1,
        )
        struct.pack_into("<IQ", directory, i * 128 + 116, sector, size)

    entry(0, "Root Entry", end, 0)
    for i, (name, content) in enumerate(streams.items(), 1):
        size = max(4096, len(content))
        start = len(table)
        count = (size + 511) // 512
        entry(i, name, start, size)
        data += content.ljust(count * 512, b"\0")
        table.extend(range(start + 1, start + count))
        table.append(end)
    assert len(table) <= 128
    return bytes(header + struct.pack("<128I", *table, *([free] * (128 - len(table)))) + directory + data)


def word_streams(text="报价单\r金额\x07壹佰", flags=0, *, properties=b""):
    # A compressed first piece + Unicode main text, followed by an excluded comment.
    first = b"Payment "
    content = text.encode("utf-16-le")
    length = len(first) + len(content) // 2
    word = bytearray(1024)
    struct.pack_into("<HH", word, 0, 0xA5EC, 0xC1)
    struct.pack_into("<H", word, 10, flags)
    struct.pack_into("<H", word, 32, 14)
    struct.pack_into("<H", word, 62, 22)
    struct.pack_into("<I", word, 76, length)
    struct.pack_into("<H", word, 152, 93)
    word += first + content + "suppressed".encode("utf-16-le")
    cp = struct.pack("<III", 0, len(first), length + 10)
    cp += struct.pack("<HIH", 0, 0x40000000 | (1024 * 2), 0)
    cp += struct.pack("<HIH", 0, 1024 + len(first), 0)
    table = b"\x02" + struct.pack("<I", len(cp)) + cp
    struct.pack_into("<II", word, 418, 0, len(table))
    if properties:
        struct.pack_into("<II", word, 250, len(table), 12)
        table += struct.pack("<III", 1024, len(word), 7)
        word = word.ljust(4096, b"\0")
        word[7 * 512 + 8] = 12
        word[7 * 512 + 24] = len(properties)
        word[7 * 512 + 25 : 7 * 512 + 25 + len(properties)] = properties
        word[-1] = 1
    return {"WordDocument": word, ("1Table" if flags & 512 else "0Table"): table}


def biff(kind, data=b""):
    return struct.pack("<HH", kind, len(data)) + data


def workbook(*, macro_sheet=False, extra=b"", hidden=False, name="Sales"):
    def bof(substream):
        return biff(0x809, struct.pack("<HHHHII", 0x600, substream, 0xDBB, 1996, 0, 6))

    def label(row, col, text):
        return biff(0x204, struct.pack("<HHHHB", row, col, 0, len(text), 1) + text.encode("utf-16-le"))

    def bound(offset):
        return biff(0x85, struct.pack("<IBBBB", offset, hidden, macro_sheet, len(name), 0) + name.encode())

    start = bof(5) + extra
    end = biff(0xA)
    start += bound(len(start) + len(bound(0)) + len(end)) + end
    body = bof(0x10)
    body += biff(0x7D, struct.pack("<6H", 2, 2, 1000, 0, 1, 0))  # hide column C
    body += biff(0x208, struct.pack("<6HI", 1, 0, 1, 256, 0, 0, 32))  # hide row 2
    body += label(0, 0, "合计") + label(1, 0, "secret row") + label(0, 2, "secret column")
    body += biff(6, struct.pack("<HHHdHIH", 0, 1, 0, 123.0, 0, 0, 3) + b"\x1e\x01\x00")
    return cfb({"Workbook": start + body + end})


@pytest.mark.parametrize("flags", [0, 512])
def test_doc_reads_only_current_story_and_omits_field_code(flags):
    text, _ = extract_document(
        cfb(word_streams("你好\r金额\x07壹佰\x13HYPERLINK bad-url\x14链接\x15", flags)), ".doc"
    )
    assert "Payment 你好\n金额\t壹佰链接" in text
    assert "bad-url" not in text and "suppressed" not in text


def test_xls_reads_visible_cells_and_cached_formula_only():
    text, _ = extract_document(workbook(), ".xls")
    assert "A1=合计" in text and "B1=123" in text and "缓存" in text
    assert "secret" not in text
    with pytest.raises(ValueError, match="未提取到"):
        extract_document(workbook(hidden=True), ".xls")


@pytest.mark.parametrize(
    "payload,suffix",
    [
        (cfb(word_streams(flags=0x100)), ".doc"),
        (cfb(word_streams(flags=0x8000)), ".doc"),
        (cfb({**word_streams(), "Macros": b"ignored"}), ".doc"),
        (cfb({**word_streams(), "VBA": b"ignored"}), ".doc"),
        (cfb({"EncryptedPackage": b"ignored", "EncryptionInfo": b"ignored"}), ".xls"),
        (workbook(macro_sheet=True), ".xls"),
        (workbook(extra=biff(0x2F, b"ignored")), ".xls"),
        (workbook(extra=biff(0xD3)), ".xls"),
        (workbook(extra=biff(0x18, b"\x08" + bytes(13))), ".xls"),
    ],
)
def test_blocked_office_inputs(payload, suffix):
    with pytest.raises(ValueError, match="宏"):
        extract_document(payload, suffix)


@pytest.mark.parametrize("prop", [b"\x00\x08\x01", b"\x3c\x08\x01"])
def test_doc_rejects_deleted_or_hidden_runs(prop):
    with pytest.raises(ValueError, match="隐藏"):
        extract_document(cfb(word_streams(properties=prop)), ".doc")


def test_doc_length_limit_and_malformed_piece_table():
    text, _ = extract_document(cfb(word_streams("字" * 17000)), ".doc")
    assert len(text) <= 16000 and "截断" in text
    broken = word_streams()
    broken["0Table"] = b"do not include"
    with pytest.raises(ValueError, match="损坏"):
        extract_document(cfb(broken), ".doc")


@pytest.mark.parametrize(
    "payload,suffix",
    [
        (b"do not include", ".doc"),
        (cfb(word_streams()), ".xls"),
        (workbook(), ".doc"),
        (cfb({**word_streams(), "Book": b"ambiguous"}), ".doc"),
        (workbook()[:-3000], ".xls"),
    ],
)
def test_legacy_refuses_fake_mixed_and_truncated_containers(payload, suffix):
    with pytest.raises(ValueError, match="损坏|加密"):
        extract_document(payload, suffix)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
@pytest.mark.parametrize(
    "payload,suffix,needle",
    [
        (cfb(word_streams()), ".doc", "报价单"),
        (workbook(), ".xls", "合计"),
    ],
)
def test_real_worker(payload, suffix, needle):
    text, images = asyncio.run(extract(payload, suffix))
    assert needle in text and images == []


def test_defined_name_is_skipped_without_evaluating(monkeypatch):
    import xlrd.book

    def trap(*args, **kwargs):
        pytest.fail("defined name was evaluated")

    monkeypatch.setattr(xlrd.book, "evaluate_name_formula", trap)
    name = struct.pack("<HBBHHH4B", 0, 0, 1, 3, 0, 0, 0, 0, 0, 0) + b"\x00A\x1e\x02\x00"
    text, _ = extract_document(workbook(extra=biff(0x18, name)), ".xls")
    assert "A1=合计" in text
