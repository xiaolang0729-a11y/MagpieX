"""Preview a bilingual MagpieX release locally. CI alone uses --plan / --publish."""

import argparse
import ast
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "xiaolang0729-a11y/MagpieX"
WEB = f"https://github.com/{REPO}"
STABLE = re.compile(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}")
IMPORTANT = "<!-- release: important -->"


@dataclass(frozen=True)
class Release:
    tag: str
    title: str
    notes: str


def read_tag(root):
    # Inspect only the version literal, without loading the gateway in a write-enabled job.
    tree = ast.parse((root / "gateway/protocol.py").read_text(encoding="utf-8"))
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "INFO" for target in stmt.targets
        ):
            return "v" + ast.literal_eval(stmt.value)["version"]
    raise ValueError("Missing gateway INFO.version")


def localized(text, language):
    # Don't mistake links, settings or product acronyms for localized prose.
    prose = re.sub(r"`[^`]*`|\]\([^)]+\)|https?://\S+", " ", text)
    if re.search(r"\b(?:TBD|TODO|FIXME)\b|待补充|待填写|待翻译", prose, re.IGNORECASE):
        return False
    if language == "中文":
        return len(re.findall(r"[\u4e00-\u9fff]", prose)) >= 2
    return bool(re.search(r"[A-Za-z][a-z]+", prose))


def section(text, language, upgrade):
    heading, _, body = text.strip().partition("\n")
    changes, marker, steps = body.partition(f"\n- **{upgrade}**")
    if not marker or not all(localized(part, language) for part in (heading, changes, steps)):
        raise ValueError(f"Include a {language} title, changes and a **{upgrade}** bullet")
    return f"## {language}\n\n### {text.strip()}"


def candidate(root):
    tag = read_tag(root)
    if not STABLE.fullmatch(tag):
        return None
    log = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    entries = re.split(r"^## ", log, maxsplit=2, flags=re.MULTILINE)
    if len(entries) < 2:
        raise ValueError("Missing changelog version heading")
    top = entries[1]
    header, _, content = top.partition("\n")
    important = content.strip().split("\n", 1)[0] == IMPORTANT
    if not tag.endswith(".0") and not (important and header.startswith(tag + " ")):
        return None
    version, _, stamp = header.partition(" · ")
    if version != tag or date.fromisoformat(stamp).isoformat() != stamp:
        raise ValueError(f"Start CHANGELOG.md with ## {tag} · YYYY-MM-DD")
    if f"MagpieX {tag}<" not in (root / "gateway/static/index.html").read_text(encoding="utf-8"):
        raise ValueError(f"Update dashboard footer to {tag}")
    for filename in ("README.md", "README.zh-CN.md"):
        readme = (root / filename).read_text(encoding="utf-8")
        if f"/tree/{tag}" not in readme or f"/archive/refs/tags/{tag}.zip" not in readme:
            raise ValueError(f"Update {filename} badge and ZIP to {tag}")
    sections = re.split(r"^### ", content, flags=re.MULTILINE)
    if len(sections) != 3:
        raise ValueError("Expected ### English title and ### 中文标题")
    intro, english, chinese = sections
    if intro.strip() not in ("", IMPORTANT):
        raise ValueError("Unexpected content before release notes")
    en = section(english, "English", "Upgrading")
    zh = section(chinese, "中文", "升级步骤")
    notes = re.sub(r"\]\((?:\./)?(?=[\w/-]+\.md\b)", f"]({WEB}/blob/{tag}/", f"{en}\n\n{zh}")
    return Release(tag, f"MagpieX {tag} · {english.splitlines()[0]}", notes)


def gh(path, *options, data=None):
    args = ["gh", "api", f"repos/{REPO}/{path}", *options]
    if data is not None:
        args.extend(["--method", "POST", "--input", "-"])
    return subprocess.run(
        args,
        text=True,
        input=json.dumps(data) if data is not None else None,
        stdout=subprocess.PIPE,
        check=True,
    ).stdout


def previous_release(tag):
    rows = gh("releases?per_page=100", "--paginate", "--jq", ".[] | [.tag_name,.draft,.prerelease] | @json")
    versions = {}
    for row in rows.splitlines():
        name, draft, prerelease = json.loads(row)
        if name == tag:
            return None  # Never edit or promote existing releases, including drafts.
        if not draft and not prerelease and STABLE.fullmatch(name):
            versions[tuple(map(int, name[1:].split(".")))] = name
    latest = max(versions, default=None)
    if latest is None:
        raise ValueError("Expected an existing stable MagpieX release")
    return versions[latest] if latest < tuple(map(int, tag[1:].split("."))) else None


def ensure_tag(item, sha):
    ref = f"refs/tags/{item.tag}"
    matches = json.loads(gh(f"git/matching-refs/tags/{item.tag}"))
    if not any(entry["ref"] == ref for entry in matches):
        tag = json.loads(
            gh(
                "git/tags",
                data={
                    "tag": item.tag,
                    "message": item.title,
                    "object": sha,
                    "type": "commit",
                },
            )
        )
        gh("git/refs", data={"ref": ref, "sha": tag["sha"]})
    # Resolve annotated and lightweight tags, including after an interrupted run.
    if json.loads(gh(f"commits/{ref}"))["sha"] != sha:
        raise ValueError(f"{item.tag} does not point to the tested commit")


def run_ci(item, *, publish):
    sha = os.environ["GITHUB_SHA"]
    if (
        os.environ["GITHUB_REPOSITORY"] != REPO
        or os.environ["GITHUB_EVENT_NAME"] != "push"
        or os.environ["GITHUB_REF"] != "refs/heads/main"
        or not re.fullmatch("[0-9a-f]{40}", sha)
    ):
        raise ValueError("Only upstream main pushes may release")
    previous = previous_release(item.tag)
    if not previous:
        print(f"Skipping {item.tag}: existing release or newer stable version")
        return False
    if json.loads(gh("git/ref/heads/main"))["object"]["sha"] != sha:
        print("Skipping superseded main push")
        return False
    if not publish:
        return True

    checks = f"{WEB}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
    body = (
        f"{item.notes}\n\n---\n\n[Full changelog · 完整变更]({WEB}/compare/{previous}...{item.tag})"
        f" · [Checks · 测试记录]({checks})\n"
    )
    ensure_tag(item, sha)
    gh(
        "releases",
        data={
            "tag_name": item.tag,
            "target_commitish": sha,
            "name": item.title,
            "body": body,
            "draft": False,
            "prerelease": False,
            "make_latest": "true",
        },
    )
    print(f"Published {WEB}/releases/tag/{item.tag}")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--plan", action="store_true")
    modes.add_argument("--publish", action="store_true")
    args = parser.parse_args()
    item = candidate(ROOT)
    if not item:
        print("No stable major, minor or important patch to publish")
    elif args.plan or args.publish:
        if run_ci(item, publish=args.publish) and args.plan:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print("ready=true", file=output)
    else:
        print(f"# {item.title}\n\n{item.notes}")


if __name__ == "__main__":
    main()
