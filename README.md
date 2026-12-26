<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/magpiex-on-ivory.svg">
    <img src="./assets/magpiex.svg" width="226" alt="MagpieX — Your AI, One Message Away.">
  </picture>
</p>

<h1 align="center">Bring your AI to where you communicate.</h1>

**MagpieX is a self-hosted bridge between WeChat and Codex.** Forward a photo, video or document to your assistant in WeChat. Get answers in the same private chat and continue your existing Codex cloud session without switching apps.

[中文快速上手](README.zh-CN.md) · [Example](#a-quote-arrives-in-wechat) · [Setup](#quick-start) · [Privacy](#privacy-and-approvals) · [Developers](#for-developers)

## A quote arrives in WeChat

A supplier sends you a PDF. You need 100 notebooks. At five dollars each, will $500 cover the order?

Forward the [sample quote](./examples/sample-quote.pdf) to your assistant as a single PDF. Here's an example conversation.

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
| Two photos | “Which one shows the stitching more clearly?” |
| A PDF or DOCX | “Which delivery dates are firm, and which are estimates?” |
| An XLSX or CSV file | “Which line items went over budget?” |
| A short MP4 or MOV | “Which parts of the label can you read in the preview frames?” |

Send up to **3 separate attachments** (10 MiB each, 20 MiB total), then ask within **5 minutes**. Use `/cancel` to discard pending attachments or `/status` to check progress. Ordinary replies include elapsed time and have a 1,500-character limit.

Document previews can be partial. PDF extraction covers up to 32 pages. Spreadsheets use saved values, which can be stale. Video previews use sampled frames without sound.

### With a paired workspace

Full video and audio analysis requires a separately paired Codex workspace and available media tools. Clips can be up to 60 seconds. Paired direct mode adds voice questions, reminders and scheduled briefings. Send `定时帮助` for scheduling instructions (UTC+8). A task can return one new image or one Word, Excel or PowerPoint file (up to 8 MiB for documents).

**Pairing is specific to a gateway address and cloud session.** Fresh installations start with read-only questions and previews. To enable the features above, configure your own HTTPS endpoint and pair your workspace as described in the [pairing guide](PRODUCTION.md#工作区配对与恢复). Verify voice input, file delivery and reminders on your own phone.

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

1. Open [the local dashboard](http://127.0.0.1:3000/) or your own Render HTTPS URL. Use `ADMIN_KEY` from your private `.env` or Render environment. Check the session fingerprint.
2. Authorize Codex first. Then scan the WeChat QR code on your dashboard. Keep only one listener running per binding.
3. Send `只回复 5831` (“Reply only with 5831”) to your assistant. Verify the message in Codex and the reply on your phone. Try the sample quote above.

Keep your host online and back up its volume and data key. To stop the local service without removing data, run `python3 start.py connect --stop`. See the [setup and recovery guide](PRODUCTION.md) for details. The dashboard and detailed operator guides are in Chinese.

## Privacy and approvals

MagpieX is an independent project. WeChat and Codex access depends on the account, region and upstream services.

- **One owner, one private chat.** Forward individual items deliberately. The gateway skips group chats, other senders and quoted replies. Combined forwards are unsupported.
- **Know where the data goes.** The gateway encrypts selected stored fields, including WeChat credentials and queued content. The host retains your Codex login. Submitted material reaches Codex and any tools used for the task. Redact sensitive information first.
- **Keep tool approvals enabled.** The assistant is instructed to ask in the original Codex session before changing existing data, deploying, paying or contacting others. The gateway cannot enforce every cloud tool call. Numbered approvals in WeChat cover only schedules and queued tasks.

## For developers

The gateway receives private messages through WeChat iLink. It prepares attachments, queues work for one session and uses the Codex CLI to resume that session one turn at a time. Replies return through iLink. Available skills and plugins depend on the session's permissions.

| Area | Start here |
| --- | --- |
| Message intake and routing | `gateway/ilink.py`, `gateway/protocol.py` |
| Attachment handling | `gateway/attachments.py`, `gateway/documents.py` |
| Session and queue | `gateway/cloud_cli.py`, `gateway/cloud_queue.py` |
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
