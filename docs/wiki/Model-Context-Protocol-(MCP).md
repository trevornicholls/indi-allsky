# Local MCP diagnostics · historical fixture guide

For the restricted application connector and current Admin choices, see the [Capture save guide](../mcp-capture-save.md). The approval steps below apply only to the isolated fixture.

Phase 1 supports a local stdio client with an operator-selected SQLite snapshot and one camera. No HTTP transport, service, configuration access, jobs, logs, image bytes, prompts or resources are registered. The other upstream tool modules are unregistered and must stay outside this process.

Use only an isolated fixture for qualification. Run as an unprivileged diagnostic identity with no network, no production access and read-only access to the approved snapshot and runtime. Do not give the client a shell or control over launcher arguments. The Python guard supplements OS isolation. Do not rely on it as a sandbox.

The launcher is `misc/indi_allsky_mcp.py --database ABSOLUTE_SNAPSHOT_PATH --camera-id ID`. The development wrapper accepts `mcp run` with the same arguments. There is no fallback to the application database. Use a consistent standalone SQLite snapshot made by a trusted operator, in rollback-journal mode (no WAL sidecars). Do not copy an active database file. Qualification used Python 3.13 and MCP SDK 2.4.1.

| Tool | Inputs | Result |
|---|---|---|
| query_image_history | limit | Stored capture timestamp, stars, SQM, ADU, exposure seconds and gain |
| audit_dark_library | None | Total and active dark record counts |
| query_media_catalog | media_type, limit | Observing date, night flag, local generation success and recorded frame count |

Both lists default to 20 results and accept 1–100. Image timestamps preserve the stored clock convention. Media types are timelapse, mini_timelapse, keogram, startrails and startrails_video. Media summaries make no claim about publication or individual contributors. Unknown measurements remain null. A query exceeding its work budget fails without returning partial results.

## Phase 2 · separate offline configuration experiment

Do not register the legacy config, control or resource handlers. The diagnostic launcher has no configuration mode. The separate in-process SDK factory in `indi_allsky/mcp/config_experiment.py` takes a `FixtureWorkspace` created from synthetic data. It cannot select an application connection or exchange requests over a configured transport. It uses a private SQLite memory database with the application revision, user and state models.

1. Call `discover_settings()` to obtain the reviewed form fields, types, choices and dependencies. Missing or invalid reviewed values fail closed. Omitted fields have no MCP permissions.
2. Call `read_settings(names)`. Use the saved revision for writes. The simulated loaded revision stays at the fixture baseline. Effective running values are unknown.
3. Call `prepare_change(expected_revision, patch)` with a flat typed patch, or `prepare_rollback(expected_revision, change_revision, name)` for one unsuperseded change. Either returns a new proposal with only normalized, approved field names and before/after values. Preparation never saves.
4. The trusted test host displays `workspace.review()` separately from the client. After explicit review of that exact object, the host alone calls `workspace.approve(reviewed)`. Do not auto-approve client output. One proposal is current per workspace, for up to five minutes. A new proposal invalidates the old approval.
5. Call `commit_proposal(expected_revision, proposal_id)`. The server rechecks approval, revision and validation under the workspace lock. A successful commit appends one revision. No runtime apply, reload, Map request or publication follows. Close the workspace at the end of the exercise.

See `tests/mcp/test_config_experiment.py` for the isolated SDK harness. This simulated approval boundary assumes trusted host code and an untrusted tool caller. It is not a deployed authentication mechanism. Production integration requires a separate review of principals, concurrency, audit durability, schema versions and side effects.
