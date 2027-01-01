# Capture configuration through MCP

In **Config → Admin → AI Integration**, the authenticated administrator enables
MCP and chooses Capture access. The master defaults to off. Choose **Read** for
diagnostics, discovery, explanations and saved values. Choose **Read+Write**
only to authorise direct saves to the 23 reviewed editable fields. Leave
**Reload on Save** unchecked and save the configuration. No second switch,
proposal paste or administrator password is required for a direct save.

Older independent grants now provide Read access. Saving with Read selected
keeps that limit. Only an explicit Read+Write selection grants direct saves.
Existing direct grants continue. Presentation supports media summaries only.
The other five areas are unavailable. Stored choices for unsupported access
confer no authority. Any future expansion requires a new explicit grant.

## Normal direct saves

1. Read the saved revision and current values. Discuss the exact fields, values and effects
   with the user. Obtain authorisation before committing.
2. Call `prepare_change` with that revision and the agreed patch. To selectively undo a
   recorded change use `prepare_rollback` with the current revision, change revision and
   one field. Check every before and after value. Stop on a difference.
   Discuss warnings before saving. If CANNOT_COMPARE appears, the complete set
   of pending settings is unknown. Do not assume a reload is safe.
3. Pass the unmodified result as `proposal` to `commit_proposal`. Check for an error
   before reporting success. After a conflict reread and discuss the new diff.
   On timeout or `CHECK_SAVED_REVISION`, inspect history before any retry.
4. Read back the saved revision. Ordinary saves never queue a reload.
   `runtime_applied` is false. `reload_required` compares only the submitted fields
   with the last loaded revision. A null result means unknown. Check the returned
   advice again if it changed. The loaded marker cannot establish camera telemetry.
   A separate reload can apply all pending settings.

Direct access authorises the connected account to submit a valid change. The server
cannot verify a conversation or distinguish a client confirmation from an automated
call. There is no independent human approval in this mode. Choose Read if direct saves are inappropriate.
Never send credentials to an MCP client.

## Explicit Save & Reload

Pass `reload=true` to `prepare_change` or `prepare_rollback` only on request.
Review the exact diff, expected saved revision, `reload.expected_loaded_revision`,
`reload.pending` (loaded and saved values), warnings and capture impact.
The native reload restarts the workers and applies the whole saved configuration.
Frames may be missed. Capture needs Read+Write, as does every changed or pending
field. If `reload.available` is false or the scope cannot be confirmed, use Config.
Do not fall back to saving a rejected reload proposal.

After approval of that full scope, pass the unchanged proposal and copy
`proposal.reload.approval` into `commit_proposal`'s separate `reload_approval`
argument. This checksum binds the choice and values, not human identity.
The application saves first and separately queues the native MAIN reload task.
The peer account and revision are recorded without settings in the task.
Check `save_status`, `saved_revision`, `loaded_revision_marker`, `reload_task_id`
and `reload_status` (pending, failed or unknown). A saved change survives a failed
reload. Never automatically retry. A lost reply requires checking history first.
Use `read_settings` to check for the exact target loaded revision. A different
revision does not confirm this request. Check fresh images separately.

## Application boundary

The application uses a fixed local Unix stream socket. Both ends must use the same release. The application
host must own the installed code and the socket must be root-controlled, with access
limited to the dedicated restricted group. Keep the SSH key and forced stdio launcher
restricted. Keep Flask configuration, keys and write access out of that process.
The socket handler runs as the application account for one bounded request. It
authenticates the kernel peer UID against the dedicated allsky-mcp account.
The native revision uses the system service actor with `client=allsky-mcp` in the
audit note. It cannot identify a person or distinguish clients sharing that UID.
Do not share the identity across clients requiring separate attribution.

When revisions differ, the same authenticated socket can compare the saved
head with the actual loaded marker. Only the application decrypts settings.
The reply conveys a boolean or unknown. No caller-selected history is available.
The restricted client separately compares reviewed fields. The application
repeats the comparison during a commit.

Inside a SQLite immediate transaction the application checks login availability,
policy, latest revision, active camera, capabilities, allowed fields, validated
diff and rollback history. The same guarded application save as independent review
rejects unrelated changes. There is no arbitrary query, file, user, reload or
control argument. The diagnostic-only server retains its original network denial.
The restricted application launcher permits only the fixed Unix destination.
If unavailable, direct saves fail closed. Revoking the area or master switch
blocks subsequent calls, including in established sessions. A completed save
cannot be cancelled by later revocation.
