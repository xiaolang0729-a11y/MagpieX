# Changelog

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
