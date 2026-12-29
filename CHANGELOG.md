# Changelog

## v0.4.0 · 2026-12-29

### Optional owner mode

- Request code changes, tests, GitHub pushes and deployments from your own bound WeChat chat with the same permissions and tool approvals as the pinned Codex session. The gateway can wait up to 30 minutes for these tasks.
- Eligible new messages show `【微信】` followed by your request in Codex. Images still appear alongside it. The paired workspace separately retrieves the current turn’s attachment information and file return instructions.
- **Upgrading** — Owner mode is off by default. [Refresh your paired workspace, load the skill and test with a phone](SETUP.md#owner-mode) before using it for a live project. Earlier queued messages and scheduled jobs keep their existing restrictions. To return to standard direct mode, set `MAGPIEX_OWNER_TURNS=0` and recreate the gateway.

### 可选的本人同权模式

- 可在绑定的本人微信私聊中要求修改代码、运行测试、推送 GitHub 或部署服务。沿用固定 Codex 会话的权限和工具审批，网关对这些任务最多等待 30 分钟。
- 符合条件的新消息在原会话中只显示 `【微信】` 和实际请求，附图照常显示。配对工作区另行领取当次附件信息和文件回传说明。
- **升级步骤**　此模式默认关闭。请先[更新配对工作区、加载技能并用手机验证](PRODUCTION.md#本人同权模式)，再用于实际项目。旧队列和定时任务保留原有限制。将 `MAGPIEX_OWNER_TURNS` 设为 `0` 并重新创建网关，可恢复普通直接处理模式。

## v0.3.0 · 2026-12-28

### Larger documents and new file replies

- Ask for a new MP3, WAV, MP4, PDF or another supported file in paired direct mode. Each task can return one generated image or one new file to your own WeChat chat. Across 25 file extensions, the limit is 20 MiB for audio and video, 8 MiB for documents, text, data and converted images. Creation depends on the tools in your session.
- Send a document up to 100 MiB in WeChat or through the optional upload page. A group containing a document shares the 100 MiB limit. Input limits for photos, audio and video stay the same.
- Preview text from larger PPTX decks with up to 4,096 internal files. Previews still cover visible slides within the first 32. If a file fails, follow the specific recovery tip and check the current list before continuing.
- **Upgrading** — Keep the existing configuration and volume. Rebuild the gateway, update your reverse proxy and rerun the pairing installer in the original workspace with the original HTTPS address. This refreshes the file sender and format rules while keeping your key. [Formats and setup](https://github.com/xiaolang0729-a11y/MagpieX/blob/v0.3.0/SETUP.md#optional-workspace-pairing)

### 大文档与多格式文件回传

- 在已配对的「直接处理」模式中，可以要求助手制作 MP3、WAV、MP4、PDF 等文件。每次任务可向本人微信私聊回传一张新图或一份新文件。共支持 25 种文件扩展名，音视频每份最多 20 MiB，文档、文本、数据和转换后的图片每份最多 8 MiB。可制作的内容取决于会话工具。
- 微信发来的单份文档和网页补传的文档最多 100 MiB。含文档时，整组附件合计最多 100 MiB。图片、音频和视频的接收上限保持不变。
- 支持内部文件多达 4096 个的 PPTX，仍只提取前 32 页范围内可见幻灯片的文字。部分附件失败时，可根据提示补发并核对最新清单。
- **升级步骤**　保留原配置和数据卷，重建网关并更新反向代理。用原 HTTPS 地址在原工作区再次运行配对安装器，复用原密钥并更新提交程序与格式表。[文件格式](https://github.com/xiaolang0729-a11y/MagpieX/blob/v0.3.0/PRODUCTION.md#文件回传格式) · [升级指南](https://github.com/xiaolang0729-a11y/MagpieX/blob/v0.3.0/PRODUCTION.md#工作区配对与恢复)

## v0.2.0 · 2026-12-27

### Working with files in WeChat

- Check the type and order of pending attachments before asking. If one file fails, the gateway can keep the others for your review. In paired direct mode, this can also work after a download or preview fails. [Review the list or resend an item](README.md#if-a-file-is-missing).
- Quote a single document or a photo sent as a file. The gateway can match a later complete delivery to the original card. In paired direct mode, request a one-time upload for one document on your own HTTPS gateway.
- Read text from DOC, XLS, PPT and PPTX files. Preview still HEIC/HEIF photos up to 24.5 megapixels. The document limit is now 30 MiB, including the other files in the same batch.
- Retry temporary download errors and distinguish missing download information from unsupported formats. File diagnostics record categories and size ranges without recording filenames or download links.

### Reliability and upgrades

- Treat ambiguous send acknowledgements as uncertain and avoid automatic duplicate replies. Check recent expirations with `/status`.
- Require confirmation before a new schedule's first run. Keep local reminders available when Codex needs a new login.
- Rebuild the gateway with the updated media dependencies. Keep the existing data volume, configuration and pairing. Use [the validation guide](VALIDATION.md) to check your own setup.

A file card alone may lack the information needed to download the original. Verify forwarded files with your own WeChat client.

## v0.1.0 · 2026-12-26

First release. Connect one private WeChat chat to one existing Codex cloud session.

### Included

- Guide Codex sign-in, WeChat pairing and first-reply checks in the dashboard. Add a read-only setup check and an optional loopback port for new installations.
- Use the same private-text checks across cloud jobs and optional MCP subscriptions, including queued messages from older versions.
- Add a bilingual offline tour, a recorded walkthrough and an [English setup guide](SETUP.md).
- Exercise clean container installs, screen sizes, receiver tools and recovery. Document [test coverage and limits](VALIDATION.md).
- License MagpieX under the [Apache License, Version 2.0](LICENSE).
- Route a private WeChat conversation to one existing Codex cloud session. Follow-ups stay in that session.
- Try the local simulator without accounts or configuration. The live installer generates a private configuration and displays the session fingerprint.
- Use your own deployment address, session and workspace verification settings. A fresh installation has no default paired workspace.
- Inspect images and documents. Add optional audio, video, voice, file returns and scheduling with a paired workspace.
- Deploy a single persistent instance with Docker Compose or a Render Blueprint.

### Validation limits

The automated checks use simulated accounts. A separate real-device installation and an uninterrupted 72-hour run were not verified at release. See [Security](SECURITY.md) for privacy limits and the Pillow advisory before connecting sensitive workflows.
