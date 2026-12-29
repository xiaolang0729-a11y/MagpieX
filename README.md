[![MagpieX — Bring your AI to where you communicate. Send a quote in WeChat and get the cost of whole cartons back in the same chat.](assets/showcase.png)](assets/walkthrough.mp4)

[![Apache 2.0](https://img.shields.io/badge/license-Apache--2.0-0c433b)](LICENSE)
[![Version v0.4.0](https://img.shields.io/badge/version-v0.4.0-b57b23)](https://github.com/xiaolang0729-a11y/MagpieX/tree/v0.4.0)
[![Gateway checks](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml/badge.svg?branch=main)](https://github.com/xiaolang0729-a11y/MagpieX/actions/workflows/checks.yml)

**MagpieX is a self-hosted bridge between WeChat and Codex.** Forward a photo, video or document to your assistant in WeChat. Get answers in the same private chat and continue your existing Codex cloud session without switching apps.

[中文快速上手](README.zh-CN.md) · [Example](#a-quote-arrives-in-wechat) · [Setup](#quick-start) · [Privacy](#privacy-and-approvals) · [Developers](#for-developers)

[30-second walkthrough](assets/walkthrough.mp4) · [Setup guide](SETUP.md) · [Validation notes](VALIDATION.md)

To explore without Docker or an account, [download the source ZIP](https://github.com/xiaolang0729-a11y/MagpieX/archive/refs/tags/v0.4.0.zip), extract it, then open [examples/tour.html](examples/tour.html) in a browser. Switch between English and Chinese. The silent walkthrough starts with three scripted examples and then shows a real local gateway returning simulated receipts. All data is fictional.

<details>
<summary>See a photo comparison and a video review</summary>

![Illustrated chat comparing two photos of product labels](assets/photo.png)
![Illustrated chat identifying a requested change in a sample video](assets/video.png)

The video example needs a paired workspace with audio and video tools. Basic previews use silent frames.

</details>

## A quote arrives in WeChat

A supplier sends you a PDF. You need 100 notebooks. At five dollars each, will $500 cover the order?

Forward the [sample quote](./examples/sample-quote.pdf) to your assistant as a single PDF. Wait for the attachment receipt, then ask your question.

> **You** · I need 100 notebooks. What's the smallest order that covers it, and how much will it cost?
>
> **MagpieX** · The supplier only sells full cartons of 48. You'll need **3 cartons, or 144 notebooks**. That comes to **$720 before freight**. You'll have 44 extras.
>
> **You** · Draft a one-line reply asking for exactly 100.
>
> **MagpieX** · Could you split the last carton and quote 100 notebooks in total, with shipping listed separately?

The draft comes back to you. You decide what to send to the supplier.

## What you can send

In a connected private chat, use everyday language. The `/codex` prefix is optional in natural language mode.

| Send | Ask |
| --- | --- |
| Two photos, including still HEIC/HEIF files | “Which one shows the stitching more clearly?” |
| A PDF, DOC, DOCX or TXT file | “Which delivery dates are firm, and which are estimates?” |
| An XLS, XLSX or CSV file | “Which line items went over budget?” |
| A PPT or PPTX deck | “What decisions do the slides ask us to make?” |
| A short MP4 or MOV | “Which parts of the label can you read in the preview frames?” |

Send up to **3 separate attachments** and ask within **5 minutes** of the last one. The receipt lists the items by type and order. The gateway downloads them when you ask. Use `/status` to check progress or `/cancel` to discard pending attachments. Ordinary replies include elapsed time and have a 1,500-character limit.

- **Size limits.** A document or a batch containing a document can be up to 100 MiB. Photos, video and audio are limited to 10 MiB each. A batch without documents is limited to 20 MiB.
- **Preview limits.** Still HEIC/HEIF photos can be up to 24.5 megapixels. The gateway checks up to 32 PDF pages or slides. Slide previews contain text only. Spreadsheet formulas use saved results, which can be stale. Basic video previews use silent frames.

### If a file is missing

WeChat sometimes sends a file card without the download information. Try quoting that file with a typed question. This asks about just that file. The gateway needs more than a filename and size to retrieve the original. Only paired direct mode supports the upload fallback. Send `补传文件` to upload one document to your gateway over HTTPS. Enter the one-time code only on your own upload page, then return to the chat.

If the receipt lists only part of a batch, check the list before proceeding. You can resend the missing item, or send `仅处理已收 Summarize each file` to use only the listed items. Keep the space after the Chinese command and replace the English question with your own. You can also send `继续处理` on its own and ask your question in the next message. Check and confirm the list even after a replacement arrives.

### With a paired workspace

Full video and audio analysis requires a separately paired Codex workspace and available media tools. Video clips and MP3, M4A or WAV audio can be up to 60 seconds. Paired direct mode adds voice questions, reminders and scheduled briefings. Send `定时帮助` for scheduling instructions (UTC+8).

**Ask for one new file per task.** For example, “Turn those slides into a one-page PDF” or “Make a 10-second original MP3 jingle.” With the right tools, the assistant can return one generated image or one file to your private chat. Audio and video files can be up to **20 MiB**. Documents, text, data and converted images can be up to **8 MiB**. See [all 25 file extensions and upgrade steps](SETUP.md#receiving-a-new-file).

**Pairing is specific to a gateway address and cloud session.** Fresh installations start with read-only questions and previews. To enable the features above, configure your own HTTPS endpoint and pair your workspace as described in the [pairing guide](SETUP.md#optional-workspace-pairing). Verify voice input, file delivery and reminders on your own phone.

**Optional development tasks.** With [owner mode](SETUP.md#owner-mode) enabled, send “Run the project tests and fix the failing case.” In the pinned session, the message shows only `【微信】` and your request, with any attached images. The workspace retrieves document previews and file return instructions separately. This mode is off by default.

## Quick start

### Try it without an account

Download and extract the source, then open a terminal in the project folder. With Docker running and Compose v2 installed, run one command.

```sh
docker compose -f compose.demo.yaml up --build
```

Open [the local demo](http://127.0.0.1:3001/) and click **模拟发送** (simulate) under **路由模拟**. The prefilled `/codex hello` returns a simulated receipt. Press Ctrl+C to stop.

<details>
<summary>See the demo on a phone-sized screen</summary>

<img src="./assets/demo.png" width="320" alt="MagpieX routing simulator showing the local reply to /codex hello">

</details>

The demo needs no account, configuration file or cloud subscription. It tests message routing only. Connect your own account to process the sample PDF.

### Connect your WeChat and Codex

You need access to **WeChat ClawBot** and an **existing Codex cloud session** that supports CLI access. Keep the full session UUID private. Choose one host.

| Host | First step |
| --- | --- |
| Your own Linux amd64 machine | With Python 3.12, Docker and Compose v2.20+, run `python3 start.py connect` and enter your session UUID when prompted. |
| Render | Create a Blueprint from your own copy of [render.yaml](render.yaml). Check the service and persistent disk charges before deploying. |

**Render** · Review the paid service and 1 GB persistent disk before approving. Automatic deployment is off. Private repositories require Render to have access. To deploy your own fork, select it in the Render Blueprint wizard instead.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/xiaolang0729-a11y/MagpieX)

**Local Docker** · Run `python3 start.py doctor` for a read-only check. If port 3000 is busy, use `python3 start.py connect --port 3100` on first setup. The installer remembers the port. In the target workspace’s private terminal, look for `CODEX_THREAD_ID`. Keep it out of chat.

**Complete the setup wizard**

1. Open [the local dashboard](http://127.0.0.1:3000/) or your own Render HTTPS URL. Use `ADMIN_KEY` from your private `.env` or Render environment. Check the session fingerprint.
2. Authorize Codex first. Then scan the WeChat QR code on your dashboard. Keep only one listener running per binding.
3. Send `只回复 5831` (“Reply only with 5831”) to your assistant. Verify the message in Codex and the reply on your phone. Try the sample quote above.

After you copy the test command, the dashboard checks for a new reply for up to two minutes. Verify the number on your phone and in the target session.

<details>
<summary>See the mobile setup wizard with simulated data</summary>

<img src="assets/connect.png" width="340" alt="Dashboard steps for authorization, pairing WeChat and checking delivery">

</details>

Keep your host online and back up its volume and data key. To stop the local service without removing data, run `python3 start.py connect --stop`. Read the [English setup and recovery guide](SETUP.md) or the [full Chinese manual](PRODUCTION.md). The dashboard is in Chinese.

## Privacy and approvals

MagpieX is an independent project. WeChat and Codex access depends on the account, region and upstream services.

- **One owner, one private chat.** Forward individual items deliberately. The gateway skips group chats and other senders. You can quote one document or a photo sent as a file. Combined chat forwards are unsupported.
- **Know where the data goes.** The gateway encrypts selected stored fields, including WeChat credentials and queued content. The host retains your Codex login. Submitted material reaches Codex and any tools used for the task. Redact sensitive information first.
- **Keep tool approvals enabled.** By default the assistant is asked to confirm changes in Codex. In owner mode, eligible new messages from your bound account can request code changes, GitHub pushes and deployments with the same permissions and approvals as the original session. Anyone who controls that account could issue these requests. The gateway cannot enforce every cloud tool call. Numbered approvals in WeChat cover only schedules and queued tasks.

## For developers

The gateway receives private messages through WeChat iLink. It prepares attachments, queues work for one session and uses the Codex CLI to resume that session one turn at a time. Replies return through iLink. Available skills and plugins depend on the session's permissions.

```mermaid
flowchart LR
  W["Private WeChat chat"] <-->|iLink| G["Self-hosted MagpieX"]
  G <-->|Codex CLI| C["Pinned cloud session"]
  G <-->|Persistent volume| S[("SQLite")]
  G <-->|Optional pairing · HTTPS| A["Media workspace"]
```

| Area | Start here |
| --- | --- |
| Message intake and routing | `gateway/ilink.py`, `gateway/protocol.py` |
| Attachment handling | `gateway/attachments.py`, `gateway/file_references.py`, `gateway/documents.py` |
| Session and queue | `gateway/cloud_cli.py`, `gateway/cloud_queue.py` |
| File types and validation | `gateway/result_formats.py`, `gateway/office_worker.py` |
| Progress and delivery | `gateway/feedback.py`, `gateway/weixin_upload.py` |

Run the tests from the repository root with Python 3.12. Tests use simulated connections.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

For alternative setups, see [manual review mode](CLOUD.md) and [MCP events](MCP.md). Neither is required for the standard setup.

## Roadmap

The main integration is **WeChat ↔ Codex**. Our first priority is simpler setup and recovery for that pair. Longer term, we want to make it easier to connect other messaging apps and AI agents.

## Contributing

Help improve setup, reproduce media edge cases or add tests for interrupted connections. Start with the [contributing guide](CONTRIBUTING.md). Please follow the [security policy](SECURITY.md) for sensitive reports.

## License

MagpieX is licensed under the [Apache License, Version 2.0](LICENSE) (SPDX `Apache-2.0`). Third-party materials retain their own licenses. See [third-party notices](THIRD_PARTY_NOTICES.md).
