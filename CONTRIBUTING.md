# Contributing to MagpieX

Try the [demo](README.md#quick-start) and use the [sample quote](examples/sample-quote.pdf) or other fictional material in examples. For a bug report, include the deployment mode, OS, version and a minimal reproduction. Remove identifiers and credentials. Follow [SECURITY.md](SECURITY.md) for private reports.

## Local checks

From a clean checkout on Linux with Python 3.12 and Node.js, run the following commands.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt ruff==0.17.8
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
.venv/bin/ruff format --check .
node --check gateway/static/ui.js
```

The tests use simulated services and disposable state. Install Docker Compose v2 to include the optional configuration checks. No real account or paired workspace is needed.

Keep changes focused. Add a regression test when fixing a bug. Do not route to a fallback account, select the latest cloud session implicitly or retry an external write of unknown status. Test that an unpaired install still works. For setup changes, update the English and Chinese instructions together.

See [validation](VALIDATION.md) for the independent Docker installation, browser checks, media prerequisites and optional endurance run.

## Releases

New stable major and minor versions (`X.Y.0`) publish automatically. For an important patch, put `<!-- release: important -->` on its own line directly below the version heading in [CHANGELOG.md](CHANGELOG.md). Ordinary patches and prereleases skip publication.

1. In the upgrade commit, match the footer in `gateway/static/index.html` to `INFO.version` in `gateway/protocol.py`. For a version that will be published, update the badges and source ZIP links in both READMEs.
2. In the same commit, add bilingual notes at the top of the changelog. Follow v0.4.0’s format with `## vX.Y.Z · YYYY-MM-DD`, then `### English title` and `### 中文标题`. Give concrete changes and their impact in each language. Include `**Upgrading**` and `**升级步骤**` bullets covering defaults and any migration or recovery steps.
3. Preview the notes offline with `python3.12 -I tools/release.py`.

Only a push to the upstream `main` branch can publish. Once `tests`, `media` and `install` pass, GitHub Actions creates an annotated tag and a bilingual GitHub Release for the tested commit. Pull requests, forks and manual checks cannot publish. Existing releases stay unchanged.

If publication fails, rerun the original push workflow or push a fix. If the tag points to a different commit, investigate before proceeding. Never force-move a release tag.

## 自动发布

新的主版本和次版本正式版（`X.Y.0`）会自动发布。重要补丁需在 [CHANGELOG.md](CHANGELOG.md) 的版本标题下单独写一行 `<!-- release: important -->`。普通补丁和预发布版本会跳过发布。

1. 在升级提交中，按 `gateway/protocol.py` 的 `INFO.version` 更新 `gateway/static/index.html` 页脚。准备发布的版本还要同步更新两份 README 的版本徽章和源码 ZIP 链接。
2. 在同一次提交中，参照 v0.4.0 的格式，在更新日志顶部写好双语说明。先写 `## vX.Y.Z · YYYY-MM-DD`，再写 `### English title` 和 `### 中文标题`。两段都要列出具体变化和用户影响，分别用 `**Upgrading**` 和 `**升级步骤**` 说明默认设置、迁移或恢复方法。
3. 运行 `python3.12 -I tools/release.py` 离线预览。

只有推送到上游仓库的 `main` 分支，且 `tests`、`media`、`install` 全部通过后，GitHub Actions 才会为通过测试的提交创建带注释的标签并发布中英文 GitHub Release。拉取请求、派生仓库和手动检查不会触发发布，已有 Release 保持不变。

发布失败时，可重跑原推送的工作流或修复后重新推送。若同名标签指向其他提交，请先核实原因，切勿强行移动标签。

## Licensing

Unless you explicitly state otherwise, contributions you intentionally submit for inclusion in MagpieX are licensed under the [Apache License, Version 2.0](LICENSE), as described in Section 5. Identify any third-party material and preserve its applicable notices.
