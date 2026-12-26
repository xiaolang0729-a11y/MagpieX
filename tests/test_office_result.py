"""Restricted generated Office attachments. No user accounts, live HTTP or private files."""

import asyncio
import base64
import io
import json
import os
import zipfile
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from test_cloud_flow import message
from test_direct_tasks import paired as paired_fixture
from test_direct_tasks import production as production_fixture
from test_ilink import ACCOUNT, OWNER
from test_production import ORIGIN
from test_typing import CONTEXT, RUN
from test_weixin_media import request_handler
from timed_replies import timed_body

from gateway import office_result, weixin_upload
from gateway.cloud_cli import CloudError
from gateway.ilink import ILinkError
from tools import submit_office as sender

paired = paired_fixture
production = production_fixture
BATCH = "ab" * 16
FILE = "月度报告_1.docx"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
BASE = "http://schemas.openxmlformats.org/"
DOC = BASE + "wordprocessingml/2006/main"
SHEET = BASE + "spreadsheetml/2006/main"
SLIDE = BASE + "presentationml/2006/main"


def rels(kind, target, extra=""):
    return (
        f'<Relationships xmlns="{BASE}package/2006/relationships">'
        f'<Relationship Id="rId1" Type="{R}/{kind}" Target="{target}" {extra}/></Relationships>'
    )


def package(ext="docx", *, word="<w:p><w:r><w:t>报告</w:t></w:r></w:p>", formula="SUM(A1:A8)", extra=None):
    docs = {}
    if ext == "docx":
        main, mime = "word/document.xml", "wordprocessingml.document"
        docs[main] = f'<w:document xmlns:w="{DOC}"><w:body>{word}</w:body></w:document>'
    elif ext == "xlsx":
        main, mime = "xl/workbook.xml", "spreadsheetml.sheet"
        docs[main] = (
            f'<workbook xmlns="{SHEET}" xmlns:r="{R}"><sheets>'
            '<sheet name="月报" sheetId="1" r:id="rId1"/></sheets></workbook>'
        )
        docs["xl/_rels/workbook.xml.rels"] = rels("worksheet", "worksheets/sheet1.xml")
        docs["xl/worksheets/sheet1.xml"] = (
            f'<worksheet xmlns="{SHEET}"><sheetData><row r="1"><c r="B1"><f>{formula}</f>'
            "</c></row></sheetData></worksheet>"
        )
    else:
        main, mime = "ppt/presentation.xml", "presentationml.presentation"
        docs[main] = (
            f'<p:presentation xmlns:p="{SLIDE}" xmlns:r="{R}">'
            '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'
        )
        docs["ppt/_rels/presentation.xml.rels"] = rels("slide", "slides/slide1.xml")
        docs["ppt/slides/slide1.xml"] = f'<p:sld xmlns:p="{SLIDE}"><p:cSld><p:spTree/></p:cSld></p:sld>'
    docs["_rels/.rels"] = rels("officeDocument", main)
    docs["[Content_Types].xml"] = (
        f'<Types xmlns="{BASE}package/2006/content-types">'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        f'<Override PartName="/{main}" ContentType="application/vnd.openxmlformats-officedocument.{mime}.main+xml"/>'
        "</Types>"
    )
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for key, item in (docs | (extra or {})).items():
            archive.writestr(key, item)
    return stream.getvalue()


def synthetic_sender(tmp_path, monkeypatch, thread):
    root = tmp_path / "fixture"
    root.mkdir(mode=0o700)
    target = sha256(thread.encode()).hexdigest()
    key = Ed25519PrivateKey.generate()
    for name, payload in (("target", target.encode()), ("signing.key", key.private_bytes_raw())):
        path = root / name
        path.write_bytes(payload)
        path.chmod(0o600)
    monkeypatch.setenv("CODEX_THREAD_ID", thread)
    monkeypatch.setattr(sender, "ROOT", root)
    monkeypatch.setattr(sender, "ORIGIN", ORIGIN)
    monkeypatch.setattr(sender, "BASE", tmp_path)
    return target, key.public_key()


@pytest.fixture
def pair(tmp_path, monkeypatch):
    target, public = synthetic_sender(tmp_path, monkeypatch, str(uuid4()))
    folder = tmp_path / ("bd-office-" + BATCH)
    folder.mkdir(mode=0o700)
    slot = office_result.OfficeResult(target, public.public_bytes_raw())
    gw = SimpleNamespace(
        generation=7,
        poll_state="online",
        device=SimpleNamespace(state="signed_in"),
        cloud=SimpleNamespace(target=target),
    )
    app = FastAPI()

    @app.post("/av/office")
    async def receive(request: Request):
        return await slot.receive(request, gw)

    with TestClient(app) as client:
        yield slot, gw, folder, client


def signed(batch=BATCH):
    req = sender.request(batch)
    assert req.full_url == ORIGIN + "/av/office" and req.get_method() == "POST"
    return {"content": req.data, "headers": dict(req.header_items())}


@pytest.mark.parametrize("ext", ["docx", "xlsx", "pptx"])
def test_real_worker_current_turn_only(pair, ext):
    slot, gw, folder, c = pair
    plain = package(ext)
    name = "月报_1." + ext
    (folder / name).write_bytes(plain)
    assert c.post("/av/office", **signed("probe")).status_code == 204
    args = signed()
    assert name not in str(args["headers"]) and c.post("/av/office", **args).status_code == 410
    with slot.open(gw.generation, BATCH):
        assert c.post("/av/office", content=args["content"]).status_code == 403
        assert c.post("/av/office?x=bad", **args).status_code == 403
        assert c.post("/av/office", **args).status_code == 204
        assert slot.office == (name, plain)
        assert c.post("/av/office", **signed()).status_code == 410
    assert slot.current is None and slot.office is None


@pytest.mark.parametrize(
    "bad", ["tamper", "other-thread", "expired", "disconnect", "revoked", "oversize", "unsigned"]
)
def test_reject_mismatched_results_without_decoding(pair, bad, monkeypatch):
    slot, gw, folder, c = pair
    (folder / FILE).write_bytes(package())
    check = AsyncMock(side_effect=AssertionError("unexpected validation"))
    monkeypatch.setattr(office_result, "validated", check)
    with slot.open(gw.generation, BATCH):
        args = signed()
        if bad == "tamper":
            args["content"] = args["content"].replace("月度".encode(), "季度".encode())
        elif bad == "other-thread":
            slot.target = "0" * 64
        elif bad == "expired":
            slot.current.deadline = 0
        elif bad == "disconnect":
            gw.generation += 1
        elif bad == "revoked":
            gw.device.state = "signed_out"
        elif bad == "oversize":
            args["headers"]["Content-length"] = "9999999"
        else:
            args["headers"].clear()
        assert c.post("/av/office", **args).status_code in {400, 403, 410}
        check.assert_not_awaited()
        assert slot.office is None


def test_cannot_revoke_then_reuse_result(pair, monkeypatch):
    slot, gw, folder, c = pair
    (folder / FILE).write_bytes(package())

    async def revoke(name, body):
        gw.generation += 1
        return True

    monkeypatch.setattr(office_result, "validated", revoke)
    with slot.open(gw.generation, BATCH):
        assert c.post("/av/office", **signed()).status_code == 410
        assert slot.office is None


@pytest.mark.parametrize(
    "bad", ["filename", "link", "folder", "multiple", "old", "hardlink", "size", "permission", "fifo"]
)
def test_sender_never_follows_untrusted_paths(pair, bad):
    _, _, folder, _ = pair
    file = folder / FILE
    file.write_bytes(package())
    other = folder.parent / "other"
    if bad == "link":
        file.rename(other)
        file.symlink_to(other)
    elif bad == "folder":
        folder.rename(other)
        folder.symlink_to(other)
    elif bad == "filename":
        file.rename(folder / "other.exe.docx")
    elif bad == "hardlink":
        other.hardlink_to(file)
    elif bad == "old":
        os.utime(file, (1, 1))
    elif bad == "multiple":
        (folder / "other.xlsx").touch()
    elif bad == "size":
        with file.open("wb") as stream:
            stream.truncate(sender.LIMIT + 1)
    elif bad == "permission":
        folder.chmod(0o755)
    else:
        file.unlink()
        os.mkfifo(file)
    with pytest.raises((ValueError, OSError)):
        signed()
    with pytest.raises(ValueError):
        sender.read_office("../other")


@pytest.mark.parametrize(
    "bad",
    [
        {"word": "<w:instrText>DDEAUTO</w:instrText>"},
        {"word": "<w:altChunk/>"},
        {"word": "<w:p><w:t>pass</w:t><w:t>word: unsafe-value</w:t></w:p>"},
        {
            "extra": {
                "word/_rels/document.xml.rels": rels(
                    "image", "https://invalid.example/", 'TargetMode="External"'
                )
            }
        },
        {"extra": {"word/styles.xml": "<!DOCTYPE x><x/>"}},
        {"extra": {"word/document.xml": "<bad/>"}},
        {"extra": {"word/../bad.xml": "<test/>"}},
        {"extra": {"word/embeddings/data.bin": b"bad"}},
        {"extra": {"word/vbaProject.bin": b"bad"}},
        {"extra": {"word/media/repeat.xml": "A" * 1_500_000}},
        {"extra": {"_rels/.rels": rels("officeDocument", "word/missing.xml")}},
        {"extra": {"word/upper.XML": "<test/>", "word/upper.xml": "<test/>"}},
    ],
)
def test_reject_invalid_or_active_word(bad):
    assert not asyncio.run(office_result.validated(FILE, package(**bad)))


@pytest.mark.parametrize(
    "formula",
    [
        'WEBSERVICE("abc")',
        "'[Other.xls]Data'!B1",
        "cmd|bad!A1",
        'HYPERLINK("demo")',
        "INDIRECT(A1)",
    ],
)
def test_reject_external_or_untrusted_excel_formula(formula):
    assert not asyncio.run(office_result.validated("test.xlsx", package("xlsx", formula=formula)))


def test_reject_extension_mismatch_and_failed_slot_is_consumed(pair):
    slot, gw, folder, c = pair
    (folder / FILE).write_bytes(package("xlsx"))
    with slot.open(gw.generation, BATCH):
        assert c.post("/av/office", **signed()).status_code == 422
        assert slot.office is None
        (folder / FILE).write_bytes(package())
        assert c.post("/av/office", **signed()).status_code == 410


def test_owner_file_wire_uses_plaintext_length_and_exact_filename():
    doc = package()

    async def send(api):
        await api.send_office(ACCOUNT, OWNER, CONTEXT, FILE, doc, "fixture", run_id=RUN)

    _, (init, upload, sendmsg) = request_handler(
        send,
        {"upload_param": "fixture"},
        httpx.Response(200, headers={"x-encrypted-param": "ticket"}),
        {"ret": 0},
    )
    fields = json.loads(init.content)
    assert fields["media_type"] == 3 and fields["to_user_id"] == OWNER and fields["rawsize"] == len(doc)
    assert fields["filesize"] == len(upload.content) and upload.content != doc
    assert upload.url.host == "novac2c.cdn.weixin.qq.com"
    assert {"authorization", "cookie"}.isdisjoint(upload.headers)
    msg = json.loads(sendmsg.content)["msg"]
    assert msg["to_user_id"] == OWNER and msg["context_token"] == CONTEXT and msg["run_id"] == RUN
    assert msg["item_list"] == [
        {
            "type": 4,
            "file_item": {
                "file_name": FILE,
                "len": str(len(doc)),
                "media": {
                    "encrypt_query_param": "ticket",
                    "aes_key": base64.b64encode(fields["aeskey"].encode()).decode(),
                    "encrypt_type": 1,
                },
            },
        }
    ]


def test_misrouted_or_unsafe_names_never_begin_upload():
    async def run(api):
        for name in [
            "other.xlsm",
            "abc.abc.xlsx",
            "../file.xlsx",
            "a\u202eb.docx",
            "CON.docx",
            "a" * 49 + ".docx",
        ]:
            assert not weixin_upload.office_name(name)
            with pytest.raises(ILinkError):
                await api.send_office(ACCOUNT, OWNER, CONTEXT, name, package(), "fixture", run_id=RUN)
        with pytest.raises(ILinkError):
            await api.send_office(
                ACCOUNT, "other@im.wechat", CONTEXT, FILE, package(), "fixture", run_id=RUN
            )

    request_handler(run)


@pytest.mark.parametrize("outcome", ["ok", "no_text", "send_error", "unknown", "revoke", "unsafe", "dual"])
def test_paired_owner_turn_result_is_private_and_never_replayed(paired, tmp_path, monkeypatch, outcome):
    client, gw, wx = paired
    target, public = synthetic_sender(tmp_path, monkeypatch, gw.cloud.runner.thread_id)
    assert target == gw.cloud.target
    monkeypatch.setattr(gw.office_result, "public", public)
    wx.messages = [message(1, "请制作一份月报 Word")]
    assert client.portal.call(gw.poll_once)
    gw.ilink.send_image = AsyncMock()
    gw.ilink.send_office = AsyncMock(
        side_effect=ILinkError("synthetic") if outcome == "send_error" else None
    )
    doc = package()
    posted = []

    async def run(text, *, task_batch, **kwargs):
        assert text == "请制作一份月报 Word"
        folder = tmp_path / ("bd-office-" + task_batch)
        folder.mkdir(mode=0o700)
        (folder / FILE).write_bytes(doc)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url=ORIGIN) as c:
            forged = signed(task_batch)
            stamp = forged["headers"]["X-bd-office"]
            forged["headers"]["X-bd-office"] = stamp[:-1] + ("1" if stamp.endswith("0") else "0")
            assert (await c.post("/av/office", **forged)).status_code == 403
            request = signed(task_batch)
            assert (await c.post("/av/office", **request)).status_code == 204
            assert (await c.post("/av/office", **signed(task_batch))).status_code == 410
            posted.append(request)
        if outcome == "unknown":
            raise CloudError()
        if outcome == "unsafe":
            return "Bearer synthetic-private"
        if outcome == "dual":
            gw.image_result.current.jpeg = b"\xff\xd8\xffsynthetic\xff\xd9"
        if outcome == "revoke":
            gw.generation += 1
            gw.revoke_media()
            gw.store.forget()
        return "" if outcome == "no_text" else "月报已生成。"

    gw.cloud.runner.run = run
    assert client.portal.call(gw.cloud_once)
    assert not wx.sent and gw.office_result.current is None and gw.image_result.current is None
    assert len(posted) == 1
    if outcome in {"ok", "no_text", "send_error"}:
        stored = gw.store.db.execute("SELECT data FROM cloud_jobs WHERE state='ready'").fetchone()[0]
        assert b"result_file" not in stored and FILE.encode() not in stored and doc not in stored
        assert client.portal.call(gw.cloud_once)
        gw.ilink.send_office.assert_awaited_once()
        call = gw.ilink.send_office.await_args
        assert call.args[1:5] == (gw.store.get("account")["user_id"], "secret-context-1", FILE, doc)
        assert call.kwargs["run_id"]
        assert len(wx.sent) == 1 and wx.sent[0][0] == "secret-context-1"
        body = timed_body(wx.sent[0][1])
        if outcome == "send_error":
            assert "文件送达未确认" in body and "月报已生成。" in body
            assert gw.cloud.status()["last_error"] == "file_send"
        else:
            assert body == ("文件已生成。" if outcome == "no_text" else "月报已生成。")
    else:
        gw.ilink.send_office.assert_not_awaited()
    gw.ilink.send_image.assert_not_awaited()
    assert not client.portal.call(gw.cloud_once)
    assert not gw.store.db.execute("SELECT 1 FROM cloud_jobs WHERE data IS NOT NULL").fetchone()


def test_accept_empty_pptxgenjs_placeholders_only():
    assert asyncio.run(
        office_result.validated("demo.pptx", package("pptx", extra={"ppt/embeddings/": b""}))
    )
    for key in ("ppt/embeddings/", "ppt/embeddings/item.xml"):
        assert not asyncio.run(
            office_result.validated("demo.pptx", package("pptx", extra={key: "<object/>"}))
        )


def test_reject_sensitive_excel_shared_string_split_across_runs():
    shared = f'<sst xmlns="{SHEET}"><si><r><t>pass</t></r><r><t>word: synthetic</t></r></si></sst>'
    assert not asyncio.run(
        office_result.validated("demo.xlsx", package("xlsx", extra={"xl/sharedStrings.xml": shared}))
    )
