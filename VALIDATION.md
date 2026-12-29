# 验收记录 · Validation

## v0.4.0 · Owner mode

Run the [local checks](CONTRIBUTING.md#local-checks) with fictional inputs. The focused suite covers admission, pairing, signed retrieval and message handling.

```sh
.venv/bin/python -m pytest -q -rs tests/test_owner_admission.py tests/test_av_pair.py \
  tests/test_workspace_turn.py tests/test_wechat_turn.py tests/test_owner_flow.py
```

Compare the default mode and [owner mode](SETUP.md#owner-mode) on the same pinned test session. Include a queued message from before activation, a scheduled job, a repeated message and a message without a creation time. None should produce a new owner task. Check that unpaired installations still support ordinary text and document previews.

For a device check, use a disposable project. Send a TXT with a unique phrase and ask for the phrase without naming it. Check the user message in Codex for `【微信】` followed by the question, the tool record for a single successful retrieval and the phone for the right answer. Ask for a temporary file write and read in another turn, then request a new TXT reply. Verify the tool operations and the actual file on the phone. A successful probe alone cannot verify these steps. Disable owner mode and repeat the text test to verify the fallback.

## v0.3.0 · Document size and file returns

Use the [development environment](CONTRIBUTING.md) and synthetic inputs. These focused checks cover the document limits, PPTX structure, recovery after a missing item, file validation and signed workspace submissions. The [full workflow](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml) also checks the rest of the gateway.

```sh
.venv/bin/python -m pytest -q -rs tests/test_document_media_capacity.py tests/test_pptx_structure.py \
  tests/test_partial_attachments.py tests/test_document_inbox.py tests/test_office_result.py \
  tests/test_av_output.py tests/test_document_output.py tests/test_result_handoff.py tests/test_file_transport.py
```

For a device check, test one upload and one return separately. Use a synthetic PPTX larger than 30 MiB and within 100 MiB, with a unique phrase on an early visible slide. Ask for the phrase. In paired direct mode, request a short new MP3 in a separate turn. Check that exactly one file arrives and plays. Repeat in separate turns with WAV, MP4 and PDF. Interface acknowledgements cannot prove that a particular phone received or opened a file.

## v0.2.0 · Attachment checks

The tests use simulated WeChat messages and synthetic files. Run the following from the repository root in the [development environment](CONTRIBUTING.md). Linux media tests require the receiver tools. To check the results for a specific commit, open its [Gateway checks run](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml).

```sh
.venv/bin/python -m pytest -q -rs tests/test_partial_attachments.py tests/test_document_inbox.py \
  tests/test_file_quotes.py tests/test_forward_recovery.py tests/test_pdf_delivery.py \
  tests/test_document_capacity.py tests/test_heif_photos.py tests/test_legacy_office.py \
  tests/test_presentation_input.py tests/test_media_diagnostics.py tests/test_reply_reliability.py
```

To compare real delivery paths, make two copies of a fictional PDF. Put a different test phrase in each copy. Send one from your device's files and one from a WeChat chat. After each send, ask the assistant to repeat the phrase without giving it away. Clear any pending files with `/cancel` before the next test. Matching the right phrase helps distinguish a fresh read from a previous answer in the same session. Automated checks cannot tell which picker a phone used or guarantee that WeChat supplies download information.

## v0.1.0 · Baseline

初版验收使用独立环境和虚构资料。真实微信、付费云服务、用户的登录状态及现有网关均未参与。当前进度请查看 [GitHub Actions](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml)。

| 检查 | 已验证 | 仍需验证 |
| --- | --- | --- |
| 安装 | 在 GitHub 临时 Linux 主机构建演示版和正式版，完成本机模拟收发、管理员鉴权、来源限制、销毁并重建测试容器。保留原测试卷，核对私有配置和固定会话指纹。 | 真实账号的设备授权、扫码、登录续期和手机实收。 |
| Render | 用 [官方 JSON Schema](https://render.com/schema/render.yaml.json) 验证 `render.yaml` 的结构。模板只创建单实例和持久盘，关闭自动部署。 | 实际部署、上游可用性、账单和新用户首次接入耗时。 |
| 接入向导 | Chromium 在 320、375 和 1150 像素宽度下验证授权、待扫码、等待回执、未处理附件、配对、登录过期和退出。所有账号响应均为模拟。 | 真实手机浏览器和微信客户端的表现。 |
| 断线和重启 | 本地模拟轮询中断、重复来信、队列恢复。实际 SQLite 状态和模拟 CLI 子进程参与测试。 | 真实网络切换、跨平台投递和上游限流。 |
| 数据保护 | 核对绑定人、目标会话、管理页来源和配对校验。统一疑似凭据的识别规则，覆盖升级前的任务与可选 MCP 通道。检查源文件、提交历史、依赖声明和已知旧环境标记。 | 第三方服务、宿主机和模型权限不能由本次检查担保。详见 [SECURITY.md](SECURITY.md)。 |
| 内容演示 | 预设对话使用虚构报价单和商品示例。30 秒录屏后半段在本机 Docker 演示版操作。 | 预设对话不代表模型真实输出。语音、修图、文档和视频仍需在自己的已配对工作区验证。 |

### Automated evidence

- The first [independent Linux run](https://github.com/xiaolang0729-a11y/MagpieX/actions/runs/51975366214) passed both Docker installation checks and 1,008 tests. Nine media tests required additional receiver tools. One endurance test requires an explicit, uninterrupted run.
- The initial local Python 3.12 suite with Linux receiver tools passed 1,017 tests. A repeat install revealed that a random folder ending with an underscore can produce an invalid Docker image name. The installer now checks new directory names before prompting for a session ID. Three regression cases cover these names. After the fix, the [clean installation and test run](https://github.com/xiaolang0729-a11y/MagpieX/actions/runs/51976235436) passed 1,011 standard tests and all nine receiver tests. The clean local checkout passed the same 1,020 tests. The 72-hour exercise runs separately. The test client currently emits a deprecation warning about its HTTP transport.
- The workflow runs a separate Linux job with FFmpeg for the nine receiver tests. The interactive tour was also checked at 320, 375, 768 and 1100 pixels in both languages.
- The Python dependency review used release metadata from PyPI for the resolved development environment and the optional ASR lock. Recheck before release. This is not a full inventory of embedded native libraries or container operating-system packages. See [third-party notices](THIRD_PARTY_NOTICES.md).

## Reproduce the checks

Use the [development environment](CONTRIBUTING.md) to run the unit tests and lint checks. On a disposable Linux amd64 Docker host with enough disk space, run these separately from the repository root.

```sh
python3 start.py doctor --demo
python3 -m tools.check_install
```

The second command builds the production image, generates temporary credentials for a fictional target and checks the loopback dashboard twice. It creates and removes only its temporary Compose project and volume. It does not log in or scan a code. The Docker build downloads dependencies. A local setup behind a private CA can use the existing BuildKit `build_ca` secret mount. Keep TLS verification enabled.

For the onboarding flow, use a separate development virtual environment with Playwright and Chromium.

```sh
python -m pip install playwright==1.62.0
python -m playwright install chromium
python tools/check_dashboard.py
```

## 72-hour endurance run

Run this on an always-on Linux machine in the test environment. It takes 72 real hours. The default short suite exercises recovery without waiting three days.

```sh
MAGPIEX_SOAK=72h python -m pytest -s -q tests/test_stability.py::test_72h
```

The test drives the gateway one step at a time using synthetic iLink traffic and a local stand-in for the CLI. Each minute it adds a duplicate input, checks for a single reply and verifies the binding. A complete run requires **4,321 successful samples** and a passing exit status. A missed sample, machine suspension or interrupted process invalidates the run. This check does not exercise real provider credentials, the phone, or continuous background polling. No 72-hour pass is claimed here.

## 真机验收

请使用独立测试账号和会话。若扫码会替换正在使用的助手，请停止扫码。先查看[真机验收表](PRODUCTION.md#登录并测试)，按顺序确认数字回信、报价单、上下文、媒体和新文件，再测试重启。

如需测试[本人同权模式](PRODUCTION.md#本人同权模式)，请使用临时项目。发含独特虚构短语的 TXT，另发问题询问短语。核对原会话只加 `【微信】` 标识，工作区成功领取一次，手机回信与短语相符。分两次要求写入并读回临时文件、生成并回传一份新 TXT，核对工具记录和手机文件。关闭本人同权模式并重新创建网关，复测一条新文字，确认恢复原处理方式。

准备两份虚构 PDF，在正文中分别放一句不同的测试短语。从微信「聊天」与「手机文件」各选一份发送。每次只发一份，问「文档中的测试短语是什么？」再核对结果。用不同短语可降低误用上一次答案的风险。若上次没能取到原件，先发 `取消附件` 再测下一种方式。

也可以逐件发一份可读的 PDF 和一个不支持的文件，确认回执只列出 PDF。先用普通文字要求对比，网关应提示核对清单。发 `仅处理已收 总结这份报价单` 后，再检查回复是否只依据 PDF。测试 DOC、XLS、PPT、PPTX 时，在正文、可见单元格或幻灯片里各放一句不同的虚构文字，逐份核对结果。

用一份超过 30 MiB、最大 100 MiB 的虚构 PPTX 测试大文档接收。在靠前的可见页写一句独有的测试短语，发送后提问并核对。再在已配对的「直接处理」模式中，分别要求制作简短的 MP3、WAV、MP4 和 PDF，每次只要求一个文件。逐次核对手机实际收到的文件数量、格式、内容及播放情况。

记录版本、测试环境、耗时与是否实收即可。不要上传手机号、会话编号、二维码、登录信息、原始对话或客户资料。
