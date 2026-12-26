# Security

Treat the host as a computer signed into your Codex account. Run it only on hardware or a service you trust. The gateway is designed for one person and one existing session.

- Keep the dashboard on loopback, or serve it over HTTPS at your own verified domain. Never forward a QR code, device code, credential or signing key.
- Protect the private configuration, the entire persistent volume and the paired workspace. Losing the data key can make a backup unusable. Suspending the gateway does not revoke Codex access.
- Files and forwarded messages may contain untrusted instructions. Keep approvals enabled in Codex and in the services it can access. Model instructions and keyword matching alone cannot enforce tool permissions.
- If you suspect a compromised deployment, stop the listener, revoke affected logins through the account providers and inspect access before restoring.

## Reporting a problem

Use GitHub's **Report a vulnerability** under the repository's Security tab if available. If it is unavailable, ask the maintainers for a private reporting channel without posting details of the vulnerability. Never share live credentials, session identifiers, QR codes, chat content or database files in a report.

For a reproduction, use fictional accounts, an isolated volume and the minimum synthetic example. Include the version, platform, expected behavior and observed behavior.
