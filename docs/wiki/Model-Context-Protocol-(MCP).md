# Local MCP diagnostics · experimental

Phase 1 supports a local stdio client with an operator-selected SQLite snapshot and one camera. No HTTP transport, service, configuration access, jobs, logs, image bytes, prompts or resources are registered. The other upstream tool modules are unregistered and must stay outside this process.

Use only an isolated fixture for qualification. Run as an unprivileged diagnostic identity with no network, no production access and read-only access to the approved snapshot and runtime. Do not give the client a shell or control over launcher arguments. The Python guard supplements OS isolation. Do not rely on it as a sandbox.

The launcher is `misc/indi_allsky_mcp.py --database ABSOLUTE_SNAPSHOT_PATH --camera-id ID`. The development wrapper accepts `mcp run` with the same arguments. There is no fallback to the application database. Use a consistent standalone SQLite snapshot made by a trusted operator, in rollback-journal mode (no WAL sidecars). Do not copy an active database file. Qualification used Python 3.13 and MCP SDK 2.4.1.

| Tool | Inputs | Result |
|---|---|---|
| query_image_history | limit | Stored capture timestamp, stars, SQM, ADU, exposure seconds and gain |
| audit_dark_library | None | Total and active dark record counts |
| query_media_catalog | media_type, limit | Observing date, night flag, local generation success and recorded frame count |

Both lists default to 20 results and accept 1–100. Image timestamps preserve the stored clock convention. Media types are timelapse, mini_timelapse, keogram, startrails and startrails_video. Media summaries make no claim about publication or individual contributors. Unknown measurements remain null. A query exceeding its work budget fails without returning partial results.

Future configuration management requires separate review and authorization. Do not register the legacy config, control or resource handlers.
