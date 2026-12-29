"""Exercise release policy and API writes without publishing any real tag."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import release

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
EN = "- Review PDFs in WeChat.\n- **Upgrading** — [Refresh the gateway](SETUP.md#files)."
ZH = "- 支持在微信预览 PDF。\n- **升级步骤**　[更新网关](PRODUCTION.md#文件)。"


def checkout(root, version="0.5.0", marker="", en=EN, zh=ZH):
    (root / "gateway/static").mkdir(parents=True, exist_ok=True)
    (root / "gateway/protocol.py").write_text(f"INFO = {{'version': '{version}'}}\nraise RuntimeError")
    (root / "gateway/static/index.html").write_text(f"<footer>MagpieX v{version}<br></footer>")
    for name in ("README.md", "README.zh-CN.md"):
        (root / name).write_text(f"/tree/v{version} /archive/refs/tags/v{version}.zip")
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## v{version} · 2027-01-03\n{marker}\n"
        f"### Document previews\n\n{en}\n\n### 文档预览\n\n{zh}\n\n## v0.4.0 · 2026-12-29\nOLD"
    )
    return root


def test_current_checkout():
    # Ordinary patches and prereleases intentionally have no release candidate.
    release.candidate(ROOT)


@pytest.mark.parametrize("version", ["0.5.0", "1.0.0", "1.10.0"])
def test_bilingual_notes(tmp_path, version):
    item = release.candidate(checkout(tmp_path, version))
    assert item.tag == f"v{version}"
    assert "Document previews" in item.title
    assert "## English" in item.notes and "## 中文" in item.notes and "OLD" not in item.notes
    assert f"/blob/v{version}/SETUP.md#files" in item.notes
    assert f"/blob/v{version}/PRODUCTION.md#文件" in item.notes


@pytest.mark.parametrize("version", ["0.4.1", "0.5.0-rc.1", "1.0.0-dev", "0.5.0+build.1"])
def test_routine_patch_and_nonstable_skip(tmp_path, version):
    assert release.candidate(checkout(tmp_path, version)) is None


def test_important_patch_only(tmp_path):
    item = release.candidate(checkout(tmp_path, "0.4.2", "<!-- release: important -->"))
    assert item.tag == "v0.4.2" and "release: important" not in item.notes


@pytest.mark.parametrize(
    "en,zh",
    [
        ("", ZH),
        (EN, ""),
        (EN, EN),
        (ZH, ZH),
        ("- TBD", ZH),
        (EN, "- 更新"),
        ("- TBD\n- **Upgrading** — TBD", ZH),
        ("- PDF 预览\n- **Upgrading** — [更新 API](SETUP.md#files)", ZH),
        (EN, "- 支持新文件\n- **升级步骤** 待补充"),
    ],
)
def test_missing_localization_or_instructions_fails(tmp_path, en, zh):
    with pytest.raises(ValueError):
        release.candidate(checkout(tmp_path, en=en, zh=zh))


@pytest.mark.parametrize(
    "file", ["CHANGELOG.md", "gateway/static/index.html", "README.md", "README.zh-CN.md"]
)
def test_inconsistent_metadata_fails(tmp_path, file):
    path = checkout(tmp_path) / file
    path.write_text(path.read_text().replace("0.5.0", "0.4.1"))
    with pytest.raises(ValueError):
        release.candidate(tmp_path)


@pytest.fixture
def github(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "xiaolang0729-a11y/MagpieX")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    monkeypatch.setenv("GITHUB_SHA", SHA)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    state = {
        "head": SHA,
        "tag": None,
        "releases": [["v0.4.0", False, False]],
        "writes": [],
    }

    def fake_gh(args, *, input=None, **kwargs):
        assert args[:2] == ["gh", "api"]
        url = next(a for a in args if a.startswith("repos/"))
        assert url.startswith("repos/xiaolang0729-a11y/MagpieX/")
        path = url.split("/", 3)[-1].split("?")[0]
        if input:
            data = json.loads(input)
            state["writes"].append((path, data))
            if path == "git/tags":
                assert data["object"] == SHA and data["type"] == "commit"
                result = {"sha": "b" * 40}
            elif path == "git/refs":
                assert data == {"ref": "refs/tags/v0.5.0", "sha": "b" * 40}
                state["tag"] = SHA
                result = {"ref": data["ref"]}
            else:
                assert path == "releases" and data["tag_name"] == "v0.5.0"
                state["releases"].append(["v0.5.0", False, False])
                result = {"html_url": "https://example.org", "tag_name": data["tag_name"]}
        elif path == "releases":
            return SimpleNamespace(stdout="\n".join(map(json.dumps, state["releases"])))
        elif path == "git/ref/heads/main":
            result = {"object": {"sha": state["head"]}}
        elif path == "git/matching-refs/tags/v0.5.0":
            result = [{"ref": "refs/tags/v0.5.0-rc.1"}]
            if state["tag"]:
                result.append({"ref": "refs/tags/v0.5.0"})
        elif path == "commits/refs/tags/v0.5.0":
            result = {"sha": state["tag"]}
        else:
            pytest.fail(path)
        return SimpleNamespace(stdout=json.dumps(result))

    monkeypatch.setattr(release.subprocess, "run", fake_gh)
    return state, release.candidate(checkout(tmp_path))


def test_plan_then_publish_once(github):
    state, item = github
    assert release.run_ci(item, publish=False)
    assert not state["writes"]
    release.run_ci(item, publish=True)
    assert [path for path, _ in state["writes"]] == ["git/tags", "git/refs", "releases"]
    data = state["writes"][-1][1]
    assert data["target_commitish"] == SHA and not data["draft"] and not data["prerelease"]
    assert item.notes in data["body"] and "/compare/v0.4.0...v0.5.0" in data["body"]
    assert "/actions/runs/123" in data["body"]
    assert not release.run_ci(item, publish=True)
    assert len(state["writes"]) == 3


def test_cli_plan_only_enables_new_release(github, tmp_path, monkeypatch):
    state, _ = github
    monkeypatch.setattr(release, "ROOT", tmp_path)
    monkeypatch.setattr(sys, "argv", ["release.py", "--plan"])
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    release.main()
    assert output.read_text() == "ready=true\n"
    assert not state["writes"]
    state["releases"].append(["v0.5.0", False, False])
    output.write_text("")
    release.main()
    assert not output.read_text() and not state["writes"]


def test_api_failure_does_not_trigger_writes(github, monkeypatch):
    state, item = github

    def unavailable(args, **kwargs):
        assert "--method" not in args
        raise release.subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(release.subprocess, "run", unavailable)
    with pytest.raises(release.subprocess.CalledProcessError):
        release.run_ci(item, publish=True)
    assert not state["writes"]


@pytest.mark.parametrize(
    "tag,draft,pre", [("v0.5.0", True, False), ("v0.5.0", False, True), ("v0.10.0", False, False)]
)
def test_existing_or_older_never_overwritten(github, tag, draft, pre):
    state, item = github
    state["releases"].append([tag, draft, pre])
    assert not release.run_ci(item, publish=True)
    assert not state["writes"]


def test_stale_run_skips(github):
    state, item = github
    state["head"] = "c" * 40
    assert not release.run_ci(item, publish=True)
    assert not state["writes"]


def test_conflicting_tag_blocks_release(github):
    state, item = github
    state["tag"] = "c" * 40
    with pytest.raises(ValueError):
        release.run_ci(item, publish=True)
    assert not state["writes"]


def test_resume_after_tag_creation(github):
    state, item = github
    state["tag"] = SHA
    release.run_ci(item, publish=True)
    assert [path for path, _ in state["writes"]] == ["releases"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("GITHUB_EVENT_NAME", "pull_request"),
        ("GITHUB_EVENT_NAME", "workflow_dispatch"),
        ("GITHUB_REF", "refs/heads/topic"),
        ("GITHUB_REPOSITORY", "someone/MagpieX"),
        ("GITHUB_SHA", "main"),
    ],
)
def test_wrong_context_cannot_publish(github, monkeypatch, key, value):
    state, item = github
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        release.run_ci(item, publish=True)
    assert not state["writes"]
