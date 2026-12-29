# Connect WeChat to one Codex cloud session

Start with a private text reply. Once that works, try the sample quote. Set up media pairing only if you need the extra features.

[中文操作手册](PRODUCTION.md) · [Examples](README.md#what-you-can-send) · [Privacy](SECURITY.md) · [Validation](VALIDATION.md)

## Choose your path

| Goal | Need | First step |
| --- | --- | --- |
| See how a conversation works | A browser | Extract the source archive and open [the offline tour](examples/tour.html) locally. |
| Test local message routing | Docker and Compose | Run `docker compose -f compose.demo.yaml up --build` and open [the simulator](http://127.0.0.1:3001/). |
| Connect your phone | Eligible accounts and a trusted host | Use [Docker](#local-docker) or [Render](#render). |

The tour contains scripted conversations. In the simulator, click **模拟发送** to send a message through an in-memory route. You should see a simulated receipt for `hello`. It cannot pair accounts or analyse files. Press Ctrl+C to stop the foreground demo.

## Before connecting a phone

1. Check WeChat → Me → Settings → Plugins → WeChat ClawBot. Availability depends on the account and region. Stop if scanning would replace a bot you still use. Only one listener may run per binding.
2. Choose a Codex cloud session your account can resume through the CLI. Find the full hyphenated UUID in a client that shows it or inspect `CODEX_THREAD_ID` privately in the target workspace. A ChatGPT URL, title or eight-character fingerprint will not work. If unavailable, try the demo.
3. Use an always-on host you trust with your Codex login. Check data processing policies and account usage costs. Anyone who controls the host or its backups may be able to use this account. Keep identifiers, keys, QR codes and device codes out of screenshots, chats, logs and support tickets.

## Local Docker

Use Linux amd64, Python 3.12 and a local Docker engine with Compose 2.20 or newer. Extract the source into a new folder named `MagpieX` with no existing `.env`. Compose uses the folder name to identify the project and volume. Run these commands one at a time.

```sh
python3 start.py doctor
python3 start.py connect
```

The check reads Docker settings, checks private file permissions and probes the local port without opening your configuration file. It cannot check online accounts. To check the simulator use `python3 start.py doctor --demo`.

If port 3000 is occupied, check an alternative with `python3 start.py doctor --port 3100` and install with `python3 start.py connect --port 3100` on the first run. The new port is saved in the private configuration. For later checks, specify the port explicitly. To restart, use `python3 start.py connect`. The installer will refuse to change the port of an existing installation.

Enter the session UUID at the hidden prompt. The first build downloads the CLI and media dependencies. Wait for the local health check. Open the printed loopback address on the same machine. For a remote host, use trusted SSH local port forwarding. Keep the dashboard off public HTTP. Open the local `.env` privately and use only the value of `ADMIN_KEY` to sign in.

## Render

[Deploy to Render](https://render.com/deploy?repo=https://github.com/xiaolang0729-a11y/MagpieX) opens a review page for the original repository. For a fork, create a Blueprint from that repository's `main` branch and [render.yaml](render.yaml). The Render GitHub App needs access to the selected private repository.

1. Review the paid web service, 1 GB persistent disk, region and [pricing](https://render.com/pricing) before confirming. Keep one instance with the disk mounted at `/var/data`. Automatic deployment is off.
2. Enter the target UUID as `CODEX_CLOUD_THREAD_ID`. Keep the generated `ADMIN_KEY` and `DATA_KEY` in a password manager. After the build, open the service's own HTTPS address and sign in using the admin key from the private Environment page.
3. For a custom domain, set `PUBLIC_URL` to its exact HTTPS origin. Changing domains requires checking your pairing again. Never enter credentials on a site you do not control.

## First reply

Check the target fingerprint against the one printed by the installer. On Render, verify the session you set in Environment. The fingerprint is the first eight hex digits of SHA-256 of the lowercase UUID.

| Dashboard label | Action and success signal |
| --- | --- |
| 连接 Codex | Click **开始授权**. Enter only the code you just requested at [OpenAI device login](https://auth.openai.com/codex/device). Use the account that owns the session. Wait for **已登录**. |
| 扫码绑定个人微信 | Click **获取二维码** and scan the code from your own dashboard. Confirm on WeChat. Wait for **已上线**. |
| 测试微信收发 | When the session is idle, copy the test command and send `只回复 5831` as a separate text in your own ClawBot private chat. Check the new turn and the number on the phone. |

Copying the test command starts a two-minute check for a new accepted reply. Another task can produce that signal. The dashboard cannot confirm what reached your device. Forward the [sample PDF](examples/sample-quote.pdf) as one file and ask how much it costs to order at least 100 notebooks. Expect three cartons, 144 notebooks and $720 before freight. Then ask a follow-up.

## Reading a forwarded file

Send up to three separate attachments. Check the numbered receipt, then ask within five minutes. The receipt confirms registration. Download and decoding happen after your question.

- **Missing download information** — A file card can display a name and size while the original is unavailable. Try quoting that one document or photo file with a text question. This works if WeChat supplies the download information or the quote uniquely identifies a pending file in the same chat. Quoting selects only that file. Otherwise send a saved original from your phone.
- **Incomplete group** — Send `/status` and check the current list. Resend a missing item if space remains. To proceed with the list, send `仅处理已收 Summarize each file` with a space before your question. Alternatively send `继续处理` and then ask again. Use `/cancel` to discard pending files.
- **Size and content** — A document and any group containing one must each fit within 100 MiB. Other files are limited to 10 MiB each, with a 20 MiB total for groups without documents. Use native document formats. Older DOC, XLS and PPT files require the original extension. Presentation previews cover text on visible slides within the first 32 slides. For charts or layout, include a screenshot.

A deck explicitly labeled `.pptx` can contain up to 4,096 internal files. The preview uses up to 32 MiB of XML for indexes and slides it reads. Skipped media and unread slides do not count against that budget. The whole archive still has size, compression and structural checks. If a slide is too complex, simplify that slide, split the deck or export a PDF. After a failed item drops out, the remaining attachments may change numbers. Use the latest receipt and resend the missing original before asking for a comparison.

## Optional workspace pairing

Basic image and document previews work without pairing. To use video sound, receive new works or enable owner mode, prepare your own HTTPS origin without a port, path or trailing slash. For Docker, use a trusted reverse proxy and set `PUBLIC_URL` to that origin. Avoid logging headers or request bodies. For the document fallback, allow up to 100 MiB on `POST /attach`. Preserve `Origin` and `Content-Length`, and check whether the proxy buffers uploads to disk.

1. In the target Codex workspace, use the same source revision. It needs Linux, writable `/workspace` and `/dev/shm`, a platform-provided `CODEX_THREAD_ID`, system Python 3 with cryptography 40+, FFmpeg 7+, ffprobe and prlimit. Check which media tools are available in the session.
2. In that workspace's private terminal, run the following after replacing the example origin.

```sh
/usr/bin/python3 -I -B tools/pair_av.py --origin https://gateway.example.org
```

3. Keep the signing key in the workspace. Save the printed verification setting privately as `MAGPIEX_AV_PAIR` in the gateway environment. Docker users can append the full assignment once to the private `.env`. In Render enter the value only. Restart the gateway with the same persistent disk.
4. In the target workspace, check the connection and signatures without transferring attachments.

```sh
/usr/bin/python3 -I -B /workspace/.magpiex-av/receive.py --probe
/usr/bin/python3 -I -B /workspace/.magpiex-av/submit_image.py probe
/usr/bin/python3 -I -B /workspace/.magpiex-av/submit_office.py probe
```

Look for **直接处理** in the dashboard. Verify file delivery on your phone with non-sensitive samples. Voice without a transcript can require [additional offline speech setup](PRODUCTION.md#可选的语音听写). A workspace reset requires re-pairing and updating the gateway setting. Use an independent workspace if changing the target session or domain.

**Upgrading an existing pair.** Let active tasks finish and rebuild the gateway with the same private configuration and volume. In the original workspace run step 2 again from the updated source using the original HTTPS address. This preserves the signing key and updates the receiver, file sender and format rules. Keep the existing gateway setting and run the probes in step 4. Test a new file on your phone.

**Self-hosted reverse proxies.** Update and reload the proxy rules on existing installations. If you use the bundled Caddy setup, apply the current [Caddyfile](Caddyfile). For custom proxies, allow a 100 MiB document on `POST /attach`, 20 MiB plus up to 150 bytes for the filename and separator on `POST /av/office`, and 10 MiB on `POST /av/result`. Keep tighter limits on unrelated routes.

### Owner mode

**Off by default.** Turn this on only if you trust every device signed in to the bound WeChat account to issue requests with the pinned Codex session’s permissions. A message can ask Codex to edit source files, push a commit or deploy a service. Repository, platform and tool approvals still apply. Keep them enabled.

1. Complete [workspace pairing](#optional-workspace-pairing) first. For an upgrade, rerun the installer with the original HTTPS origin in the same workspace. Verify **直接处理** on the dashboard. Owner mode requires a production gateway, `CODEX_CLOUD_NATURAL=1`, `CODEX_CLOUD_MODE=auto` and a matching `MAGPIEX_AV_PAIR`.
2. Load the [MagpieX WeChat skill](examples/skills/magpiex-wechat/SKILL.md) in the pinned session. Copy its entire `magpiex-wechat` folder into the paired project's `.agents/skills/` directory or ask the session to read the skill from the checkout. The installer refreshes the helper scripts. Check separately that the session can use the skill when a message starts with `【微信】`.
3. Allow an empty `POST /av/turn` through your HTTPS proxy. Preserve `Content-Length: 0` and the `X-MagpieX-Turn` header. Keep headers and bodies out of logs. Let pending tasks finish. Set `MAGPIEX_OWNER_TURNS=1` in the private Docker `.env` or Render environment and recreate the gateway with the same volume. Look for **本人同权** on the dashboard.
4. In the paired workspace, run the signed check below. An `OK` response confirms connectivity and pairing. Use a fresh message from your own phone to verify skill activation and delivery.

```sh
/usr/bin/python3 -I -B /workspace/.magpiex-av/wechat_turn.py --probe
```

**Check the full path.** Send a small TXT file with a unique fictional phrase. After the receipt, ask “What phrase is in the file?” without including the answer. The user message in Codex should show just `【微信】` and your question. Verify the skill retrieved the attachment and the correct phrase arrived on your phone. In a separate turn, ask Codex to write a test word to a new temporary file and read it back. Check the tool record before trying changes to a real project.

The gateway handles routing prefixes and local controls first. Images and preview images remain visible. A native voice question without a transcript shows only `【微信】`. The paired workspace retrieves attachment details and return instructions once for that turn. These details may appear in tool records. Earlier queued tasks, messages without a valid creation time and scheduled jobs retain their existing restrictions. The gateway waits up to 30 minutes for an owner turn. The workspace has up to 10 minutes to claim details and return a new file or image, and up to 5 minutes to retrieve original audio or video. Access ends when the turn closes.

**Recovery.** If retrieval fails, check the original session before resending anything. Codex may already have acted on the text. Set `MAGPIEX_OWNER_TURNS=0` and recreate the gateway to restore standard direct mode. This does not cancel a submitted operation.

### Receiving a new file

In paired direct mode, request one new file and name the desired format, for example “Create a one-page PDF of this plan.” Each turn can return one generated image or one newly made or converted file. The available tools in your session determine what you can create. A file arrives as a WeChat attachment with its filename and extension. If the phone cannot preview it, save it and use a compatible viewer or player.

| Result | Extensions | Maximum | Export guidance |
| --- | --- | --- | --- |
| Audio | mp3, wav, m4a, aac, flac, ogg, opus | 20 MiB | Up to 10 minutes, one mono or stereo track at 8–96 kHz. Try MP3 without cover art |
| Video | mp4, mov, webm, mkv, avi | 20 MiB | Up to 5 minutes, 1920 × 1080 in either orientation, one video track and at most one audio track. Try MP4 with H.264 and AAC |
| Office | docx, xlsx, pptx | 8 MiB | Use simple local formulas. Omit macros, external links and embedded objects |
| PDF | pdf | 8 MiB | Up to 256 pages. Omit encryption, forms, annotations, attachments and scripts |
| Text and data | txt, md, csv, json | 8 MiB | Use UTF-8. Omit Markdown links and images. Use consistent CSV column counts without formulas and unique JSON keys |
| Converted images | jpg, jpeg, png, webp, gif | 8 MiB | Strip EXIF and XMP. Up to 20 megapixels per frame, 300 frames and 80 megapixels in total |

The workspace submits only the new file for the current task. The gateway verifies the signature and checks the file in an isolated process. It decodes audio, checks the first video frame and inspects subsequent packets. Some codecs, media layouts and active content are rejected. Re-export in a supported format if needed. For an uncertain delivery, check your phone and the original session before trying again. The gateway avoids automatically resending an unconfirmed attachment.

### Optional document upload

Once paired for direct processing, send `补传文件` in the same private chat. Open only your own HTTPS gateway's `/attach` page and enter the single-use code there. Never share it or enter an admin key. The code expires in five minutes. Upload one supported document and ask within five minutes of completion. To add it to an incomplete group, leave a free slot and check `/status` before confirming. The gateway holds uploaded bytes in memory. Restarting invalidates the code and any pending upload.

## Troubleshooting and recovery

| Symptom | What to check |
| --- | --- |
| Device login unavailable | Use ChatGPT's web security settings to enable device-code login if your account allows it. Return to the initiating page. Start again after expiry. |
| Scan succeeded but no reply | Confirm there is only one listener, wait for the online state and check the target session. Send a plain private text with no quotes or combined forwards. Check pending files before sending a test. |
| Owner message still shows extra instructions | Verify **本人同权**, pairing and the message creation time. Test a new message from the bound account after activation. |
| Task seems slow | Send `/status`. Wait for the target session to be free. Confirm any pending approvals there. Check both ends before retrying an uncertain delivery. |
| Lost connectivity | Keep the volume and key. Temporary network errors retry automatically. For expired logins, use the same account to reauthorize or rebind. |
| Cannot restart | Check the original configuration, disk, permissions and session. Stop if the volume or key is missing. Restore a matched backup before starting a new listener. |

To stop a local service, run `python3 start.py connect --stop`. Preserve the private configuration, the volume, the Compose project name and workspace. Back up the volume while stopped. Keep keys separate from the backup. Never run two restored copies of one binding. For incident response see [Security](SECURITY.md).
