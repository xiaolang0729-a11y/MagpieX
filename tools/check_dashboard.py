"""Check the production onboarding wizard with synthetic replies and no server.

Optional developer check from the repository root:
    python -m pip install playwright
    python -m playwright install chromium  # skip when chromium is on PATH
    python tools/check_dashboard.py

The page has no account or delivery access. All browser requests are intercepted.
"""

import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.sync_api import expect, sync_playwright

STATIC = Path(__file__).resolve().parents[1] / "gateway" / "static"


def check(browser, width):
    page = browser.new_page(
        service_workers="block", viewport={"width": width, "height": 910}, locale="zh-CN"
    )
    page.set_default_timeout(8000)
    errs = []
    page.on("pageerror", lambda e: errs.append(str(e)))
    page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
    st = {
        "counts": {},
        "subscriptions": {},
        "bound": False,
        "agents": ["codex"],
        "poll": "offline",
        "last_poll": 0,
        "last_event": 0,
        "mode": "live",
        "mcp_url": "",
        "pairing": {"status": "idle"},
    }
    cloud = st["cloud"] = {
        "mode": "auto",
        "agent": "codex",
        "target": "abc123ef",
        "counts": {},
        "pending": [],
        "natural": True,
        "production": True,
        "login_state": "signed_out",
        "media": {"count": 0},
        "progress": "当前没有运行中的任务。",
        "last_reply": 0,
        "last_error": None,
    }
    visits = []

    def route(r):
        p = urlparse(r.request.url)
        key = (r.request.method, p.path)
        visits.append(key)
        if p.hostname != "localhost":
            errs.append("External URL")
            r.abort()
            return
        if p.path in ("/", "/ui.css", "/ui.js"):
            r.fulfill(
                path=str(STATIC / (p.path[1:] or "index.html")),
                headers={"Content-Security-Policy": "default-src 'self'; img-src 'self' data:"},
            )
        elif p.path == "/health":
            r.fulfill(json={"ok": True, "mode": "live"})
        elif key == ("GET", "/api/status"):
            r.fulfill(json=st)
        elif key == ("GET", "/api/cloud/login"):
            r.fulfill(json={"state": cloud["login_state"]})
        elif key == ("POST", "/api/cloud/login"):
            cloud["login_state"] = "pending"
            r.fulfill(
                json={
                    "url": "https://auth.openai.com/codex/device",
                    "code": "TEST-0000",
                    "expires": int(time.time()) + 100,
                }
            )
        elif key == ("POST", "/api/qr"):
            st["pairing"] = {"status": "wait", "expires": int(time.time()) + 100}
            r.fulfill(
                json={
                    "image": "data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciLz4="
                }
            )
        else:
            errs.append("Unexpected request " + str(key))
            r.abort()

    page.route("**/*", route)
    page.add_init_script(
        "Object.defineProperty(navigator, 'clipboard', "
        "{value:{writeText: async t => { window.testText=t }}})"
    )
    page.goto("http://localhost:3000/")

    def el(name):
        return page.locator("#" + name)

    def check_layout():
        assert page.evaluate("document.documentElement.scrollWidth") <= width
        assert not errs, errs

    el("key").fill("mock-only")
    el("login").locator("button").click()
    expect(el("device-step")).to_have_attribute("aria-current", "step")
    expect(el("cloud-test")).not_to_be_visible()
    expect(el("bind")).to_be_disabled()
    expect(el("device-help")).to_be_visible()
    expect(el("capabilities")).to_contain_text("基础模式")
    check_layout()
    el("connect-device").click()
    el("confirm-ok").click()
    expect(el("device-entry")).to_be_visible()
    expect(el("device-link")).to_have_attribute("href", "https://auth.openai.com/codex/device")
    cloud["login_state"] = "signed_in"
    el("refresh").click()
    expect(el("qr-step")).to_have_attribute("aria-current", "step")
    expect(el("device-code")).to_be_empty()
    expect(el("device-help")).not_to_be_visible()
    expect(el("qr-help")).to_be_visible()
    check_layout()
    el("bind").click()
    expect(el("qr")).to_be_visible()
    expect(el("scan-deadline")).to_be_visible()
    st.update(bound=True, poll="waiting", pairing={"status": "confirmed"})
    el("refresh").click()
    expect(el("qr")).not_to_be_visible()
    expect(el("qr-hint")).to_contain_text("正在检查")
    expect(el("qr-step")).not_to_have_class("done")
    expect(el("cloud-test")).not_to_be_visible()
    st.update(poll="online", last_poll=int(time.time()))
    el("refresh").click()
    expect(el("verify-step")).to_have_attribute("aria-current", "step")
    expect(el("cloud-test")).to_be_visible()
    check_layout()
    cloud["media"]["count"] = 1
    el("refresh").click()
    expect(el("cloud-test")).not_to_be_visible()
    expect(el("reply-check")).to_contain_text("取消附件")
    cloud["media"]["count"] = 0
    cloud.update(last_reply=int(time.time()) - 3600, counts={"replied": 1})
    el("refresh").click()
    expect(el("reply-check")).to_contain_text("以手机实收为准")
    el("copy-test").click()
    assert page.evaluate("window.testText") == "只回复 5831"
    expect(el("reply-check")).to_contain_text("自动检查")
    cloud["counts"]["running"] = 1
    el("refresh").click()
    expect(el("reply-check")).to_contain_text("排队或处理")
    cloud.update(last_reply=int(time.time()), counts={"replied": 2})
    expect(el("reply-check")).to_contain_text("已接受新回信", timeout=10000)
    expect(el("verify-step")).to_have_class("done")
    cloud.update(av_paired=True, direct_tasks=True, operations={"active": 0})
    el("refresh").click()
    expect(el("capabilities")).to_contain_text("已配置工作区配对")
    expect(el("reply-check")).to_contain_text("已接受新回信")
    check_layout()
    expect(el("cloud-mode")).to_have_text("直接处理")
    cloud.update(owner_turns=True)
    el("refresh").click()
    expect(el("cloud-mode")).to_have_text("本人同权")
    expect(el("cloud-policy")).to_contain_text("提交或部署")
    check_layout()
    cloud.update(owner_turns=False, last_error="send")
    el("refresh").click()
    expect(el("verify-step")).not_to_have_class("done")
    expect(el("reply-check")).to_contain_text("异常")
    st.update(poll="expired")
    el("refresh").click()
    expect(el("qr-step")).to_have_attribute("aria-current", "step")
    expect(el("bind")).to_have_text("原账号续绑")
    expect(el("cloud-test")).not_to_be_visible()
    st.update(poll="online")
    cloud.pop("media")
    cloud.update(av_paired=False, direct_tasks=False, natural=False)
    el("refresh").click()
    expect(el("test-command")).to_have_text("/codex 只回复 5831")
    el("logout").click()
    expect(el("dashboard")).not_to_be_visible()
    expect(el("key")).to_have_value("")
    expect(el("reply-check")).to_be_empty()
    assert not errs, errs
    assert [key for key in visits if key[0] == "POST"] == [
        ("POST", "/api/cloud/login"),
        ("POST", "/api/qr"),
    ]
    print(
        "PASS",
        width,
        "px: simulated device, binding, receipt refresh, pending files, paired, expired, logout",
        flush=True,
    )
    page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=shutil.which("chromium") or shutil.which("chromium-browser")
        )
        try:
            for width in (375, 320, 1150):
                check(browser, width)
        finally:
            browser.close()
