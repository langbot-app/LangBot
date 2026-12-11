# Box instance identity

Startup cleanup removes only sandbox containers labeled with the current Box
instance ID. Containers owned by other instances, including unlabeled legacy
containers, are retained. Docker and Podman filter by both `langbot.box=true`
and `langbot.box.instance_id`; nsjail requires both a matching session prefix
and an exact `instance_id` in the session's `meta.json`.

Identity precedence is `lbp box --instance-id`, `LANGBOT_BOX_INSTANCE_ID`, then
`instance_id` in `LANGBOT_BOX_CONFIG`. IDs contain 1–128 ASCII letters, digits,
dots, colons, underscores or hyphens and start with a letter or digit. NsJail metadata
checks prevent overlapping prefixes from confusing two owners.

Without explicit configuration, Box generates `instance-id` in its data
directory once and reuses it after restarts. Choose the directory with
`--data-dir` or `LANGBOT_BOX_DATA_DIR`; the default is `data/box` relative to the
working directory. Give each deployment its own persistent directory. Preserve
it across container recreation; do not copy it when cloning an instance. If
persistence fails, Box uses a random ID, warns, and skips startup cleanup.

An OS file lock is held for the runtime lifetime. A second runtime using the
same ID and data directory is rejected before cleanup. Failure to create the
lock directory/file disables cleanup. Locks are released on shutdown or process
exit. Explicitly reusing an ID with different data directories or on different
hosts is not detected: operators sharing a Docker daemon must assign distinct
IDs and must not run two owners of one ID concurrently.

Core-managed subprocesses receive Core's stable instance UUID. Standalone and
sidecar runtimes establish their identity before accepting RPC connections;
INIT does not change ownership or trigger cleanup and rejects a different
`instance_id`. Configure their ID at launch
or use a persistent data directory. Box identity is separate from the trusted
Core identity used for authorization.

Cleanup logs list selected containers/directories. Other Docker owners are
excluded by the daemon-side filter; nsjail logs skipped directories at DEBUG.
No automatic unlabeled cleanup is provided. Old runtimes retain their old
cleanup behavior until upgraded, so upgrade all runtimes sharing a daemon
before relying on isolation from their startup cleanup.

## Managed E2B recovery

A managed E2B Runtime records each disposable sandbox in its locked data directory
before contacting the provider. After a crash, it checks the unique creation marker
and the provider ID before deleting the old sandbox, including a paused one.
If the create reply was lost, it can recover the ID from a single matching marker.
The cleanup worker retries temporary failures and holds the workspace slot until
cleanup is confirmed. This process leaves durable assistant workspaces and
untagged sandboxes created by earlier releases alone.

Mount persistent storage at `LANGBOT_BOX_DATA_DIR` for each Runtime that must
recover across Pod replacement. An `emptyDir` survives a container restart in
the same Pod and disappears when the Pod is removed. A managed E2B create
requires the Runtime to hold its identity lock and write the recovery journal.

The journal stores the original provider API endpoint and credential encrypted
with a key derived from `LANGBOT_BOX_CONTROL_TOKEN`. This lets a fresh process
clean up a workspace-owned sandbox before Core sends a new grant. With no control
token, a private local key lives in the recovery directory. Protect the entire
volume as a secret. Drain managed sessions and pending cleanup before rotating
the token or retiring provider credentials. Restore the previous token if an
older receipt cannot be decrypted.

## Managed Agent turn release

For managed E2B, Core registers each Agent run that acquires or binds the
workspace Box. A run releases its hold after temporary file cleanup or while
waiting for user input. The Runtime pauses the Box once the last hold and
outstanding operations finish. A new hold within the grace period cancels the
pause. Listing sessions, checking storage or receiving an approval does not
wake a paused Box.

Configure `box.managed_turn_idle_sec` in Core. The default is 2 seconds.
Use 0 to pause immediately or -1 to keep the previous TTL policy. A Core or
Runtime without turn support retains the previous behavior. This setting
does not enable Box, change the selected backend or alter assistant workspaces.

A confirmed pause frees one active slot. The workspace keeps its original Box
ID and generation. Reuse requires a valid grant and available capacity.
If resume fails, the Runtime keeps the reservation and retries the same Box on
the next request. Revocation, grant expiry, idle expiry and restart cleanup
still delete managed sessions. Turn release does not provide durable storage.
Providers differ in whether they preserve memory and background processes.
Validate that behavior before enabling workloads that depend on them.
