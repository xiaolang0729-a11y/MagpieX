"""Check diagnostic outcomes without capturing, storing or replaying genuine file content."""

import asyncio
import logging
import sys
import time
from types import SimpleNamespace

import pytest
from test_file_ingress import BODY, CARD, FINAL, FULL, HASH, ITEM_ID, NAME, PART
from test_presentation_input import xml_deck, xml_slide
from test_weixin_media import ENCRYPTED, PARAM, packet, poll

from gateway import file_references, media_pipeline
from gateway.media_limits import PPTX_ERRORS


@pytest.fixture(autouse=True)
def trace_level(caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error.magpiex_media")


def profiles(caplog):
    return [r.getMessage() for r in caplog.records if "stage=file_profile " in r.getMessage()]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux seccomp worker")
def test_pptx_diagnostics_only_log_the_bounded_failure_category(caplog):
    refs = [{"kind": "file", "name": f"private-name-{i}.pptx"} for i in range(2)]

    async def download(ref, limit):
        extra = {"ppt/media/private-asset.jpeg": bytes(2 << 20)} if ref == refs[1] else None
        return xml_deck(xml_slide("private-slide"), extra=extra)

    with pytest.raises(media_pipeline.MediaError) as error:
        asyncio.run(media_pipeline.prepare(SimpleNamespace(download_media=download), refs))
    assert error.value.failed_index == 1
    assert str(error.value) == PPTX_ERRORS["pptx_ratio"]
    assert "stage=parse reason=rejected format=.pptx index=2 detail=pptx_ratio" in caplog.text
    assert "private-" not in caplog.text and str(error.value) not in caplog.text


def test_ordinary_and_forwarded_shapes_are_comparable_and_private(caplog):
    private = "sensitive-value"
    received = poll(
        packet(
            {**CARD, "file_item": {**BODY, "len": 86_016}},
            **{"sensitive-field": {"full_url": private}},
        ),
        packet(
            {
                **CARD,
                "file_item": {
                    **BODY,
                    "len": "14134804",
                    "media": {**ENCRYPTED, "full_url": "https://example.invalid/" + private},
                },
            },
            message_id=2,
        ),
    )
    assert received[0]["missing_reference"] and len(received[1]["attachments"]) == 1
    missing, ready = profiles(caplog)
    assert "via=direct family=pdf size=le100k scope=single locator=absent has_key=0" in missing
    assert "outer_hint=1 item_hint=0 body_hint=0" in missing
    assert "family=pdf size=le20m scope=single locator=both has_key=1" in ready
    assert "outer_hint=0 item_hint=0 body_hint=0" in ready
    for value in (
        private,
        "sensitive-field",
        "example.invalid",
        PARAM,
        ENCRYPTED["aes_key"],
        HASH,
        ITEM_ID,
        NAME,
        "86016",
        "14134804",
        "reply-token",
    ):
        assert value not in caplog.text


@pytest.mark.parametrize(
    "size,label",
    [
        (100 << 10, "le100k"),
        (102401, "le1m"),
        ("5242880", "le5m"),
        (10 << 20, "le10m"),
        ((10 << 20) + 1, "le20m"),
        (30 << 20, "le30m"),
        ((30 << 20) + 1, "le100m"),
        (100 << 20, "le100m"),
        ((100 << 20) + 1, "gt100m"),
        (0, "unknown"),
        (True, "unknown"),
        (["private"], "unknown"),
        ("9" * 6000, "unknown"),
    ],
)
def test_coarse_size_does_not_require_valid_download_metadata(caplog, size, label):
    (msg,) = poll(packet({**CARD, "file_item": {**BODY, "len": size}}))
    assert not msg.get("attachments")
    assert f"size={label} " in profiles(caplog)[0]


@pytest.mark.parametrize(
    "extension,family",
    [
        ("DOC", "doc"),
        ("xLs", "xls"),
        ("ppt", "ppt"),
        ("PPTX", "pptx"),
        ("HEIC", "photo"),
        ("private", "other"),
    ],
)
def test_known_file_families_only_never_log_arbitrary_extensions(extension, family, caplog):
    item = {**FULL, "file_item": {**FULL["file_item"], "file_name": "sensitive." + extension}}
    poll(packet(item))
    assert f"family={family} " in profiles(caplog)[0]
    assert "sensitive" not in caplog.text and "private" not in caplog.text


def test_quote_and_alternate_location_never_used_for_implicit_download(caplog):
    doc = {
        **CARD,
        "media": ENCRYPTED,
        "file_item": {**BODY, "alternate-secret": ENCRYPTED, "media": {"aes_key": "private"}},
    }
    quote = {"type": 1, "text_item": {"text": "读取附件"}, "ref_msg": {"message_item": doc}}
    (result,) = poll(packet(quote))
    assert "attachments" not in result
    (profile,) = profiles(caplog)
    assert "via=quote" in profile and "locator=empty has_key=1" in profile
    assert "item_hint=1 body_hint=1" in profile
    assert all(s not in caplog.text for s in ("alternate-secret", "private", NAME, PARAM))


def test_profile_precedes_completion_or_rejection_and_limits_log_volume(caplog):
    poll(packet(PART, FINAL))
    partial, complete = profiles(caplog)
    assert "scope=multiple" in partial and "item_complete=no" in partial
    assert "item_complete=yes" in complete and "locator=parameter" in complete
    caplog.clear()
    assert not poll(packet(*([FULL] * 64), message_state=1))
    rows = profiles(caplog)
    assert len(rows) == 4
    assert all("scope=overflow" in r and "pending_message=1" in r for r in rows)


def test_repeated_card_and_matching_completion_are_poll_local(caplog):
    conflict = {**FULL, "file_item": {**FULL["file_item"], "len": "19"}}
    poll(packet(PART), packet(CARD), packet(FULL), packet(FULL), packet(CARD), packet(conflict))
    for flag in ("repeat_incomplete", "repeat_ready", "completion", "regression", "conflict"):
        assert f"relation={flag}" in caplog.text
    caplog.clear()
    poll(packet(CARD))
    poll(packet(FULL))
    assert "stage=repeat" not in caplog.text
    seen = {}
    for mid in range(1, 500):
        file_references.report_ingress(
            [], "ready", batch=seen, identity=file_references.single_document(FULL, mid)
        )
    assert len(seen) <= 128


@pytest.mark.parametrize(
    "params",
    [
        {"from_user_id": "other@im.wechat"},
        {"to_user_id": "other@im.bot"},
        {"is_group": True},
        {"context_token": ""},
        {"create_time_ms": int(time.time() * 1000) - 700_000},
        {"delete_time_ms": 1},
        {"message_id": 0},
    ],
)
def test_unauthorized_stale_or_disabled_files_are_silent(params, caplog):
    assert not poll(packet(FULL, **params))
    assert not poll(packet(FULL), media=False)
    assert not profiles(caplog)
