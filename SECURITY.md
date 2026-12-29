# Security

Treat the host as a computer signed into your Codex account. Run it only on hardware or a service you trust. The gateway is designed for one person and one existing session.

- Keep the dashboard on loopback, or serve it over HTTPS at your own verified domain. Never forward a QR code, device code, credential or signing key.
- Protect the private configuration, the entire persistent volume and the paired workspace. Losing the data key can make a backup unusable. Suspending the gateway does not revoke Codex access.
- Files and forwarded messages may contain untrusted instructions. Keep approvals enabled in Codex and in the services it can access. Model instructions and keyword matching alone cannot enforce tool permissions.
- If you suspect a compromised deployment, stop the listener, revoke affected logins through the account providers and inspect access before restoring.

## Optional owner mode

`MAGPIEX_OWNER_TURNS` defaults to `0`. [Enabling owner mode](SETUP.md#owner-mode) allows an eligible new private message from the bound account to request actions under the pinned session’s existing permissions, including changes to code and live deployments. Protect the WeChat account and all signed-in devices as you would the Codex session. Keep repository protections and tool approvals in place. For a shared account or an unattended device, leave this setting off.

The gateway checks the binding before sending a turn. Typing `【微信】` does not grant permissions. Only the paired workspace can sign a request for the current turn’s attachments and return instructions. An unsuccessful retrieval can occur after Codex has received the text. Check the session and any affected systems before considering a retry. Disabling the setting and restarting the gateway affects future routing. It cannot recall a submitted request.

## Reporting a problem

Use GitHub's **Report a vulnerability** under the repository's Security tab if available. If it is unavailable, ask the maintainers for a private reporting channel without posting details of the vulnerability. Never share live credentials, session identifiers, QR codes, chat content or database files in a report.

For a reproduction, use fictional accounts, an isolated volume and the minimum synthetic example. Include the version, platform, expected behavior and observed behavior.

## What stays on the host

| Data | Storage and lifetime |
| --- | --- |
| Private configuration, Codex login and binding | Stay on the trusted host until removed or revoked. Protect the persistent volume and keep the data key separately backed up. Logging out of the dashboard does not sign out the CLI. |
| Pending attachments | The gateway keeps encrypted attachment references for up to five minutes while waiting for a question. Use `/cancel` before submitting the question. |
| Optional document uploads | Paired direct mode accepts one document via a short-lived code. Uploaded bytes stay in gateway memory while pending or being processed. Restarting loses the upload. A reverse proxy may buffer a separate copy. |
| Owner mode | The active turn’s attachment previews and return details are available for one signed retrieval. Source files, queued content, tool records and session history have their own retention limits. |
| Generated files | The paired workspace submits one result for the active turn. An encrypted copy can remain in the gateway's outgoing queue until the job finishes or expires. Workspace copies have their own retention rules. |
| Tasks and replies | Encrypted job content can persist across restarts. Waiting and ready stages each have a 30-minute deadline. Terminal jobs clear the payload. Status, times and routing metadata may remain for 24 hours plus cleanup time. Separate MCP messages can retain encrypted content for 24 hours. |
| Reminders and scheduled tasks | Confirmed rules and the reply context needed to deliver them can outlive individual turns. Review the list with `定时列表` and cancel unwanted rules. |

These are application retention limits. They do not erase provider records, the source chat, backups, copied files, workspace outputs or logs held by other services. See [the operator guide](PRODUCTION.md#权限和数据) before changing an account, removing a binding or restoring a volume.

## Handling private input

The gateway checks for common credential patterns in text, extracted previews and replies. This includes labeled device codes and session settings. Matching text is withheld from the assistant. Optional MCP routes drop matching input and reject matching replies. The check can miss unlabeled values, images, audio, other languages and unfamiliar formats. Redact content before you send it. Do not use a real secret to test filtering.

Treat instructions inside documents and media as untrusted. Use the least privilege available in the pinned session and its connected tools. By default, the gateway asks the assistant to seek confirmation in the original session for changes to existing data, deployments, payments or messages to third parties. Owner mode leaves these decisions to the session and its tools. A policy prompt cannot enforce an upstream permission boundary.

## Document uploads and diagnostics

Open `/attach` only on your own HTTPS origin. Enter the one-time upload code only on that page. It expires in five minutes or after five wrong attempts. A new request can invalidate the previous code. Keep admin credentials out of this flow. Review proxy, CDN and tracing settings for request headers, bodies, disk buffering and retention.

For a failed transfer, inspect `magpiex_media` events locally. They report categories such as type, size range, whether download fields were present and where processing stopped. These events cannot identify which file picker was used. Share only the necessary categories from a synthetic test. Never publish raw logs, file cards, upload codes or download parameters.

## Receiving files

The signing key identifies the paired workspace. A valid signature ties the exact filename and content to a task. It cannot establish which tool made the file or verify its subject matter. Keep the paired workspace and its helper scripts under your control. Install updates from a trusted revision.

The gateway checks supported file types in a resource-limited process. It inspects media streams and rejects known active content in documents. A valid result can still contain sensitive details in speech, images or metadata. Review files before sharing and open them with an up-to-date viewer. The signed file route uses the [result limits](SETUP.md#receiving-a-new-file) even when larger incoming documents are allowed.

## Dependency review

The checked Pillow 13.0.0 release is listed in [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9). The image input path in `gateway/visuals.py` accepts static JPEG, PNG, WebP and supported HEIC/HEIF images. The file result path in `gateway/document_output.py` checks JPEG, PNG, WebP and GIF. Both avoid ImageMath operations. A regression test verifies rejection of TIFF. No patched version was listed at review time. Recheck the advisory when updating dependencies or changing decoders, then run the visual and media-worker suites. Keep the host's package installer up to date in an isolated environment.

The [validation notes](VALIDATION.md) describe coverage and remaining checks. No scan guarantees that all sensitive content or dependency risks have been found.
