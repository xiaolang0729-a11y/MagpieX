"""No remote documents, CLI, accounts or third-party office executables."""

import io
import stat
import zipfile
from unittest.mock import patch

import pytest
from PIL import Image

from gateway.documents import extract_document


def package(files, types="<Types/>"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", types)
        for path, content in files.items():
            archive.writestr(path, content)
    return data.getvalue()


def workbook(rows, target="/xl/worksheets/sheet1.xml", more=""):
    return package(
        {
            "xl/workbook.xml": (
                '<workbook xmlns:r="rels" xmlns="spreadsheet"><sheets>'
                '<sheet name="预算" r:id="rId1"/><sheet name="private" r:id="rId2" state="veryHidden"/>'
                "</sheets></workbook>"
            ),
            "xl/_rels/workbook.xml.rels": (
                f'<Relationships><Relationship Type="rels/worksheet" Id="rId1" Target="{target}"/>'
                '<Relationship Type="rels/worksheet" Id="rId2" Target="worksheets/sheet2.xml"/>'
                "</Relationships>"
            ),
            "xl/worksheets/sheet1.xml": (
                f'<worksheet xmlns="spreadsheet">{more}<sheetData>{rows}</sheetData></worksheet>'
            ),
            "xl/worksheets/sheet2.xml": "<broken/>",
            "xl/sharedStrings.xml": (
                '<sst xmlns="spreadsheet"><si><r><t>部</t></r><r><t>门</t></r><rPh><t>SOUND</t></rPh></si></sst>'
            ),
        }
    )


def test_word_table_breaks_and_unread_parts():
    data = package(
        {
            "word/document.xml": """<w:document xmlns:w="word"><w:body>
            <w:p><w:r><w:t>季度计划</w:t><w:br/><w:t>汇总</w:t></w:r></w:p>
            <w:tbl><w:tr><w:tc><w:p><w:r><w:t>业务</w:t></w:r></w:p></w:tc>
            <w:tc><w:p><w:r><w:t>增长</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
            <w:del><w:r><w:t>DELETED</w:t></w:r></w:del>
            <w:p><w:r><w:rPr><w:vanish/></w:rPr><w:t>HIDDEN</w:t></w:r></w:p>
            </w:body></w:document>""",
            "word/comments.xml": "<comments>SECRET</comments>",
            "word/_rels/document.xml.rels": (
                '<Relationships><Relationship TargetMode="External" Target="https://example.invalid"/>'
                "</Relationships>"
            ),
        }
    )
    with patch("socket.socket.connect", side_effect=AssertionError):
        text, images = extract_document(data, ".docx")
    assert "季度计划\n汇总" in text
    assert "业务 \t增长" in text
    assert not any(word in text for word in ("DELETED", "HIDDEN", "SECRET", "example.invalid"))
    assert images == []


@pytest.mark.parametrize("target", ["/xl/worksheets/sheet1.xml", "worksheets/sheet1.xml"])
def test_workbook_visible_cells_sparse_rows_cached_and_inline_strings(target):
    data = workbook(
        """
        <row><c r="A1" t="s"><v>0</v></c><c r="C1" t="inlineStr"><is><t>营业额</t></is></c></row>
        <row><c r="C2"><f>NOT_EXECUTED</f><v>231.4</v></c><c r="D2" t="b"><v>1</v></c>
        <c r="E2"><f>NEVER_EXECUTED</f></c><c r="F2"><v>HIDDEN</v></c></row>
        <row hidden="1"><c r="D3"><v>HIDDEN</v></c></row>
        """,
        target=target,
        more='<cols><col min="6" max="6" hidden="1"/></cols>',
    )
    text, images = extract_document(data, ".xlsx")
    assert all(
        item in text for item in ("预算", "A1=部门", "C1=营业额", "C2=231.4", "D2=TRUE", "公式无缓存值")
    )
    assert not any(word in text for word in ("SOUND", "HIDDEN", "private", "EXECUTED"))
    assert not images


def test_long_spreadsheets_show_partial_preview():
    rows = '<row><c r="A1"><v>start</v></c><c r="AO1"><v>later_col</v></c></row>'
    rows += "<row/>" * 299 + '<row><c r="A301"><v>later_row</v></c></row>'
    for suffix, data in (
        (".xlsx", workbook(rows)),
        (".csv", b"start" + b"," * 40 + b"later_col\n" + b"\n" * 299 + b"later_row"),
    ):
        text, _ = extract_document(data, suffix)
        assert "start" in text and "截断" in text
        assert "later_col" not in text and "later_row" not in text


@pytest.mark.parametrize("encoding", ["utf-8-sig", "gb18030", "utf-16"])
def test_common_chinese_encodings_and_csv_quotes(encoding):
    raw = '商品,销售额\r\n"鞋,蓝色",231'
    text, _ = extract_document(raw.encode(encoding), ".csv")
    assert "商品\t销售额" in text and "鞋,蓝色\t231" in text
    assert extract_document(raw.encode(encoding), ".txt") == (raw, [])


@pytest.mark.parametrize("suffix", [".txt", ".docx"])
def test_text_preview_limit(suffix):
    body = "长文" * 9000
    data = (
        body.encode()
        if suffix == ".txt"
        else package({"word/document.xml": f"<document><body><p><t>{body}</t></p></body></document>"})
    )
    text, imgs = extract_document(data, suffix)
    assert len(text) <= 16000 and "长文" in text and "截断" in text and not imgs


def test_pdf_scanned_pages_are_tagged_as_images_with_budget_and_limits():
    buf = io.BytesIO()
    pages = [Image.new("RGB", (520, 740), color) for color in ("red", "blue", "green", "gray", "cyan")]
    pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:])
    text, images = extract_document(buf.getvalue(), ".pdf")
    assert "5 页" in text and "截断" in text and "本文件预览图 4" in text
    assert len(images) == 4 and sum(map(len, images)) <= 900 * 1024
    for data in images:
        with Image.open(io.BytesIO(data)) as img:
            assert img.format == "JPEG" and max(img.size) <= 1440
            img.verify()


def test_pdf_embedded_text_without_rendering():
    text = b"This document contains a searchable text layer."
    stream = b"BT /F1 12 Tf 50 720 Td (" + text + b") Tj ET"
    parts = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    data = b"%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(parts, start=1):
        offsets.append(len(data))
        data += b"%d 0 obj\n" % i + obj + b"\nendobj\n"
    xref = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    data += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    data += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % xref
    result, images = extract_document(data, ".pdf")
    assert text.decode() in result and not images


def test_office_rejects_symlinks_and_zip_bombs():
    symlink = zipfile.ZipInfo("word/document.xml")
    symlink.external_attr = (stat.S_IFLNK | 0o700) << 16
    for data in (
        package({symlink: "private"}),
        package({"word/document.xml": "A" * (2 << 20)}),
        package({str(i): "a" for i in range(513)}),
    ):
        with pytest.raises(ValueError, match="复杂|异常"):
            extract_document(data, ".docx")


@pytest.mark.parametrize(
    "payload,suffix",
    [
        (b"", ".txt"),
        (b"\x00private", ".csv"),
        (b"\x00private", ".txt"),
        (b"\xd0\xcf\x11\xe0private", ".txt"),
        (b"\xd0\xcf\x11\xe0private", ".doc"),
        (b"private", ".xls"),
        (b"private", ".docx"),
        (b"%PDF-1.4\nprivate", ".pdf"),
        (b"private", ".pdf"),
        (package({"../private": ""}), ".docx"),
        (package({"word/vbaProject.bin": "private"}), ".docx"),
        (package({}, '<Types><Override ContentType="macroEnabled"/></Types>'), ".xlsx"),
        (
            package({"word/document.xml": '<!DOCTYPE x [<!ENTITY a "private">]><document>&a;</document>'}),
            ".docx",
        ),
        (
            package({"word/document.xml": "<doc><body>" + "<p>" * 100 + "</p>" * 100 + "</body></doc>"}),
            ".docx",
        ),
        (workbook('<row><c t="s"><v>99</v></c></row>'), ".xlsx"),
        (workbook('<row><c r="A1"/><c r="A1"/></row>'), ".xlsx"),
        (workbook("<row/>", target="https://private.invalid/evil.xml"), ".xlsx"),
    ],
)
def test_reject_unsupported_unsafe_or_damaged_without_echo(payload, suffix):
    with pytest.raises(ValueError) as error:
        extract_document(payload, suffix)
    assert "private" not in str(error.value) and "Traceback" not in str(error.value)


def test_input_limit():
    with pytest.raises(ValueError, match="30 MiB"):
        extract_document(b"0" * (30 * 1024 * 1024 + 1), ".txt")
