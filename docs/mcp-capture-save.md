# Capture configuration through MCP

Development only. The master switch defaults to off. The seven area choices and reviewed
field catalogue still apply. Capture Read+Write allows change and rollback proposals.
A missing or false `MCP.DIRECT_SAVE` preserves independent administrator approval,
including on upgrade from the original trial. Only the authenticated administrator
can select **Allow direct saves in Capture Read+Write** and save the policy in Config.
Leave **Reload on Save** unchecked. The policy is read from the saved head at each call.

## Normal direct saves

1. Read the saved revision and current values. Discuss the exact fields, values and effects
   with the user. Obtain authorisation before committing.
2. Call `prepare_change` with that revision and the agreed patch. To selectively undo a
   recorded change use `prepare_rollback` with the current revision, change revision and
   one field. Check every before and after value. Stop on a difference.
3. Pass the unmodified result as `proposal` to `commit_proposal`. Check for an error
   before reporting success. After a conflict reread and discuss the new diff.
   On timeout or `CHECK_SAVED_REVISION`, inspect history before any retry.
4. Read back the saved revision. The tool never reloads or queues a reload.
   `runtime_applied` is false. `reload_required` compares only the submitted fields
   with the last loaded revision. It does not establish camera telemetry or account
   for other unapplied edits. A separate reload can apply all pending settings.

Direct access authorises the connected account to submit a valid change. The server
cannot verify a conversation or distinguish a client confirmation from an automated
call. There is no independent human approval in this mode. For independent review,
clear the direct option and save. Reopen Config and expand **Advanced** to review
the exact proposal and approve it with the local administrator password. This
panel is absent in direct mode. Never send credentials to an MCP client.

## Application boundary

The only new transport is a fixed local Unix stream socket. The two unit files
under `misc/` are inactive examples for separate deployment review. The application
host must own the installed code and the socket must be root-controlled, with access
limited to the dedicated restricted group. Keep the SSH key and forced stdio launcher
restricted. Keep Flask configuration, keys and write access out of that process.
The socket handler runs as the application account for one bounded request. It
authenticates the kernel peer UID against the dedicated allsky-mcp account.
The native revision uses the system service actor with `client=allsky-mcp` in the
audit note. It cannot identify a person or distinguish clients sharing that UID.
Do not share the identity across clients requiring separate attribution.

Inside a SQLite immediate transaction the application checks login availability,
policy, latest revision, active camera, capabilities, allowed fields, validated
diff and rollback history. The same guarded application save as independent review
rejects unrelated changes. There is no arbitrary query, file, user, reload or
control argument. The diagnostic-only server retains its original network denial.
The restricted application launcher permits only the fixed Unix destination.
If unavailable, direct saves fail closed. Revoking the area or master switch
blocks subsequent calls, including in established sessions. A completed save
cannot be cancelled by later revocation.
