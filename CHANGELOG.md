# Changelog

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
