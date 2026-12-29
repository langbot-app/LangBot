# Sandbox

> LangBot Box Runtime gives the built-in Agent command and file tools with a choice of sandboxed or trusted-host backends.

Box Runtime gives the built-in Agent one execution interface for running commands, reading and writing files, and hosting long-lived processes. Everyday Agent use cases (data processing, file operations, running user code, hosting stdio MCP) all rely on it. Docker, nsjail, and E2B provide sandbox isolation; the explicitly selected Host backend is for trusted local development and provides no isolation.
Once Box is enabled, the built-in Agent automatically gains six tools — no need to wire each one into the Chat.

## Built-in Tools
| Tool | Purpose |
|------|---------|
| `exec` | Run shell commands inside the sandbox |
| `read` | Read workspace files |
| `write` | Create or overwrite files |
| `edit` | Replace a unique string in a UTF-8 file. If UTF-8 decoding fails, the tool returns an error and leaves the file unchanged. |
| `glob` | Find files by glob pattern |
| `grep` | Search file contents by regex |
All six tools execute inside the Box session against `/workspace`. With Host selected, commands run directly on the Box Runtime host.
Sending an attachment does not start a sandbox. LocalAgent can answer directly or use `langbot_read_input_attachment` without opening a Box. A sandbox command can use the supplied full paths on its first call. Core copies only the inputs referenced by the command and creates the run’s output directory on first use. Delivering generated files still requires an explicit `export_box_files` call.
These tools target the built-in Agent. When using external runners such as Dify, n8n, Langflow, or Coze, use that platform's own tool mechanism.

## Sandbox Scope
The Chat's AI configuration lets you choose how the sandbox is shared across messages. The default "per chat" works for most cases.
| Scope | Template | Shared across |
|-------|----------|---------------|
| Global | `{global}` | All users share one sandbox |
| Per chat (default) | `{launcher_type}_{launcher_id}` | Same group or DM shares one |
| Per user | `{launcher_type}_{launcher_id}_{sender_id}` | Each member in a group is isolated |
| Per conversation | `{launcher_type}_{launcher_id}_{conversation_id}` | Isolated by conversation |
| Per message | `{query_id}` | Fully stateless |
Commands within the same scope share filesystem state. Choose "per message" for a separate workspace. Scope controls session reuse; it is not a security boundary. Host has no host-level isolation even when different scopes are used.

### Pass files between workflow steps
Turn on **Share this run’s sandbox** in workflow settings. For example, a LocalAgent can write `/workspace/data.csv`, a Python step can process the file, and a second Agent can read the result. Calls and handoffs to child workflows inherit the sandbox. Each Agent still needs permission for the tools it uses.
Sharing is off by default. When enabled, the workflow allocates a sandbox on first use and releases it at the end. Running again in the same chat starts fresh. If the caller supplies a shared sandbox, the workflow uses it and leaves its lifetime to the caller. If the sandbox expires during execution, the run reports an error. Restart from saved outputs.

### Scheduled and collaborative tasks
With the default setting, an isolated Agent schedule without a chat target can reuse its sandbox across runs of that schedule. Different schedules have separate defaults. Custom templates still apply. Avoid chat-specific variables when there is no chat target.
To pass files between two background Agent schedules, enter the same **Shared sandbox group**, such as `reports`. Only schedules created by the same member in the same Workspace share that group. When creating a targetless Agent schedule or a message workflow schedule with `input_text` via the API, set `action_spec.sandbox_group`. Use 1–128 ASCII letters, digits or `._:-`. Only group tasks you trust together and save important outputs elsewhere.
When an authorized plugin requests an isolated scope for collaboration, that scope takes precedence over the ordinary LocalAgent template. Only tasks with the same scope in the same plugin installation and Workspace can share files and processes this way. Deployments restricted to a global sandbox cannot provide this isolation. Save deliverables before the sandbox expires.

## Lifecycle
| Condition | Behavior |
|-----------|----------|
| Idle for more than 5 minutes | Cleaned up automatically |
| Box-managed processes running (e.g. stdio MCP) | Kept alive until those processes exit |
| `persistent: true` configured | Never cleaned up automatically |
These lifecycle rules also apply to Host. Cleanup terminates the session's managed process trees and removes the Box-owned private session workspace directory. Runtime shutdown and explicit session deletion also perform cleanup.

## Quick Start
Trusted local development on Linux / macOS can select Host without installing Docker:
1. **Edit `config.yaml`**:
   ```yaml
   box:
     enabled: true
     backend: 'host'
   ```
2. **Start LangBot**: Box Runtime is enabled automatically
3. **In the Chat**, select the built-in Agent plus a model that supports function calling
The Agent will then automatically receive the six tools. See Sandbox Configuration for details.
Host executes commands directly with the LangBot / Box Runtime user's permissions and must only process trusted input. To execute untrusted code, set `backend` to `local` (auto-pick Docker / Nsjail), `docker`, `nsjail`, or `e2b`.

## Disabling Box
Set `box.enabled: false`. Everything that depends on the sandbox (built-in tools, Skill create/edit/activate, stdio MCP) is disabled together; MCP servers in http/sse mode are unaffected.

## Next Steps
- Sandbox Configuration — backends, security profiles, mounts, environment variables
- Runtimes & Extensions Compared — how the sandbox, Skills, MCP, and plugins divide responsibilities

## Keep files across private Agent messages
On self-hosted Docker, nsjail or OpenSandbox with persistence, enable this option in Core's `config.yaml`. It is off by default. It applies when a bot routes a private message to an Agent that uses Box through an installed Runner. Group chats and other runs keep their existing behavior.
```yaml
box:
  agent_workspaces:
    enabled: true
    max_directories: 32
    retention_days: 30
```
Box allocates a directory on first use. The next turn can read files in `/workspace` even after the idle sandbox has been released. Each directory belongs to a Workspace, bot, Agent binding, Runner installation, sender and conversation. When a private message includes a platform thread ID, each thread gets its own directory. Messages without a thread ID use the main directory for that chat. Rebinding the Agent or reinstalling the Runner can select a new directory. The Runner cannot select another directory through `reuse_key`.
Each Workspace allows 32 directories by default (1–1024). At the limit, new allocations fail. While enabled, hourly maintenance removes sleeping directories after 30 days of inactivity by default. Set `retention_days: 0` to disable expiry. Cleanup skips directories whose backend or storage provider no longer matches. With the default `local` storage, persist the Box data directory across container replacements. JuiceFS requires automatic mounting as described below.

## Assistant sandbox
The Workspace assistant has a sandbox of its own to run code, work with files and write and build plugins. The box icon at the top of the assistant panel shows its state, size and settings.
- There is one per Workspace, shared by every member who can use the assistant: **members see each other's files**. Plugins, Agents and workflows do not see it.
- Files in `/workspace` and installed packages are kept, also across restarts. After the last assistant turn using the sandbox finishes, the Box Runtime releases its active slot when no command, transfer, or managed process is running. The next turn reopens the workspace. The 10-minute idle timeout remains in effect if early release is unavailable.
- When a Workspace has not used its assistant sandbox for 30 days, the hourly maintenance deletes its files. Set the number of days with `box.assistant_sandbox_retention_days`; `0` keeps them.
- Network access is on by default; an administrator can turn it off in the panel. A command may take 120 seconds, and one runs at a time.
- The limit is 2 GB unless the disk quota under **Settings → Models & services → Execution → Workspace limits** sets another. When it is full, ask the assistant to tidy up, or have an administrator **empty the sandbox**, which cannot be undone.
- Files the assistant exports can be downloaded below its answer. A plugin it built is previewed first and installed when you confirm.
- Do not put passwords or keys into it.
Self-hosted deployments need Docker, nsjail, E2B or OpenSandbox with persistence with `box.file_transfer_mode: network` and `box.workspace_mode: private`, the defaults. The assistant excludes the unisolated `host` backend. For platform-managed deployments, see the OpenSandbox checkpoint requirements below. The panel explains why a sandbox is unavailable.
With local storage, Docker and nsjail keep files under `workspaces/.langbot-durable-workspaces` in the Box Runtime data directory. Include it in backups and keep it on a persistent volume in container deployments. E2B keeps files in the paused sandbox.
If Docker startup fails and Box cannot confirm container removal, Box keeps an `<owner>.docker-start` file in that directory and blocks reuse of the affected workspace. This applies to the assistant and private Agent chats. The current Box Runtime retries the check. Once it confirms the container never started or has stopped, it removes the marker and releases the slot, keeping the workspace files. If the workspace remains blocked, stop Box Runtime and check the recorded container name and workspace owner. Once you confirm that the container is gone and all other writers have stopped, remove only that workspace's `.docker-start` file and restart Box Runtime. Keep the file if you cannot confirm this.

### Use JuiceFS for the assistant workspace
Consider JuiceFS when a large workspace moves between hosts and the first task reads only a few files. The assistant keeps using `/workspace`. This option applies to self-hosted Linux Docker and nsjail. It leaves ordinary Agent scratch space, attachment import and Artifact publication unchanged. Managed Cloud, E2B and Host do not support it.
The following steps cover manual mounts for the assistant (`LANGBOT_BOX_JUICEFS_AUTO=0`, the default). For automatic mounts, skip manual directory, marker and quota creation.
1. Upgrade Core, the SDK and Box Runtime together. From the target row in Core's `workspaces` table, set `INSTANCE_UUID` to `instance_uuid` and `WORKSPACE_UUID` to `uuid`. In the SDK environment, use the Core instance UUID and workspace UUID to compute the owner. The Box Runtime instance ID is a separate identity.
```sh
owner=$(python - "$INSTANCE_UUID" "$WORKSPACE_UUID" <<'PY'
import sys
from langbot_plugin.box.juicefs_workspace import durable_owner
from langbot_plugin.entities.io.context import ActionContext
ctx = ActionContext(instance_uuid=sys.argv[1], workspace_uuid=sys.argv[2])
print(durable_owner(ctx, "assistant"))
PY
)
```
2. On Box Runtime, set `LANGBOT_BOX_JUICEFS_ROOT` to a private absolute path without commas or colons. Give each Runtime its own locked Box data directory. Provision a dedicated JuiceFS mount, credentials and cache per owner. Mount at `$LANGBOT_BOX_JUICEFS_ROOT/$owner`. The operator manages mount and unmount. Only `files/` is visible in the sandbox. On a verified empty mount, create `.langbot-owner` at the mount root containing the owner computed above. Never overwrite an existing marker.All nodes serving the same owner must use the same volume and subdirectory with separate client caches. For example, set a native quota on a dedicated, existing subdirectory with `juicefs quota set "$META_URL" --path "/$owner" --capacity 64M --inodes 4000` and mount with `--subdir "/$owner"`. Keep credentials in the mount service.
3. Run Box as the mount user so it can read JuiceFS `.config`. Mount with `--attr-cache=0s --entry-cache=0s --dir-entry-cache=0s`. Keep negative, readdir and open caches, fast statfs and writeback disabled. Docker must see the same mount path and its image must include `stat`. Set native capacity and inode limits for the mount root and its `files/` subtree at or below the workspace disk limit and `box.limits.max_workspace_entries`. Usage counts JuiceFS blocks and inodes.
4. To migrate, restore any needed checkpoint in `local` mode first. Stop writes, make an independent backup, verify it and copy the data into `files/` on the new mount. Verify both copies before resetting the old sandbox in local mode. Reset deletes the old directory and snapshot. Even an empty local directory or a restored but retained checkpoint blocks the switch. Leave management markers in place.
5. Select the provider in Core and restart both services. Omit the option or select `local` to use local directories. The environment override is `BOX__WORKSPACE_STORAGE__PROVIDER=juicefs`.
```yaml
box:
  workspace_storage:
    provider: juicefs
```
**Operation and recovery**. Allow one writer at a time. Keep `box.assistant_workspace_checkpoints` off. If mount, owner or quota verification fails, Box rejects access without falling back to local storage. Verify the setup by writing a test file and reading it in the next assistant turn. Reset and retention cleanup delete the remote working files.
An interrupted session can leave `.langbot-active`. Before removing this marker and retrying, verify the mount and owner, confirm the old Runtime, container and all writers have stopped, and back up the files. Preserve the owner and placement markers.

### Automatic JuiceFS mounts
Only trusted deployment administrators should configure this mode. Upgrade Core, the SDK and Box Runtime together. Set `box.workspace_storage.provider` to `juicefs` in Core and disable assistant checkpoints. This mode serves the assistant and private Agent chats with file retention enabled.
The Docker daemon also needs access to `files/` on each automatic mount. If the Box user can read the directory but Docker reports `stat ... permission denied` during the bind mount, check the daemon's access to the FUSE mount.
1. On each Box node, keep the root of the same dedicated volume mounted without `--subdir`. Apply the cache and writeback restrictions above. The Box account needs access to that admin mount, permission to create directories and set quotas, and permission to mount and unmount FUSE. Provide `/dev/fuse`, `fusermount3` and the JuiceFS client.
2. Create a private local directory owned by the Box account with mode `0700`. Use separate, non-nested absolute paths without symlinks for this directory and the admin mount. Adapt the following settings to your deployment in the Box Runtime service environment only.
```sh
LANGBOT_BOX_JUICEFS_AUTO=1
LANGBOT_BOX_JUICEFS_ADMIN=/srv/juicefs/admin
LANGBOT_BOX_JUICEFS_ROOT=/srv/box/mounts
LANGBOT_BOX_JUICEFS_META_URL=postgres://box@db.example.org/juicefs
LANGBOT_BOX_JUICEFS_BIN=/usr/local/bin/juicefs
```
Point the metadata URL at the same volume. If required, inject the password through the protected `META_PASSWORD` environment variable. Keep passwords out of URLs and keep the admin mount and credentials out of the sandbox. Restart Core and Box. Write a file in one turn and read it back in the next.
On first use, Box creates a directory, ownership markers and native quotas, then mounts the directory. Only `files/` enters the sandbox. Box unmounts it on safe session release. Checking a sleeping workspace does not mount it. Reset and expiry remove the files but preserve owner, automatic management and placement generation markers and the quotas. After changing limits, have an administrator reconcile existing byte and inode quotas with Box. Both must match exactly. Box does not adopt manual directories, migrate data or provide automatic failover.

### Restore an assistant workspace on another Runtime
On a self-hosted POSIX Docker or nsjail Runtime, enable `box.assistant_workspace_checkpoints: true`. Hourly maintenance saves recently used workspaces after their sessions have gone idle. A workspace administrator can also call `POST /api/v1/assistant/sandbox/checkpoint` while the workspace is asleep. The tenant's private ContentStore keeps the latest successful manifest and changed files. A hard shutdown can lose edits made after that checkpoint.
On a new placement generation, the first assistant tool call restores a missing workspace. To transfer ownership manually within the same generation, call `POST /api/v1/assistant/sandbox/restore`. A destination with different local files rejects the restore. After takeover, the previous Runtime cannot publish a newer version. Reset and retention cleanup clear the saved contents as well. Checkpoints stay private to the workspace.
The workspace quota covers the entire snapshot, with at most 16,384 entries. Each file plus the manifest must fit in one RPC transfer (20 MiB by default). Directories, empty directories, file permissions and safe relative links to existing files or directories inside the tree are supported. Hard links, external symlinks, special files and unreadable inputs cause the checkpoint to fail while preserving the local tree and previous revision. Restored files are owned by the destination Runtime user.

### Manage file versions of an assistant project
Each complete version counts against the workspace quota, including unloaded files. The retention limit counts recent versions and branch tips. There is no separate aggregate byte cap for history. Identical files share storage. Allow space for multiple copies of changed content and for manifests. Listing or reading history requires a signed-in account with `workspace.update`. When `list` returns `atomic_checkout` as `false`, `switch`, `rollback` and `load` are unavailable.
After enabling checkpoints and saving once, a workspace administrator can send JSON to `POST /api/v1/assistant/sandbox/versions` using a signed-in session. Start with `{"action":"list"}`. Read version IDs from `branches` and pass the latest `revision` as `expected_revision` on **every change**. Refresh the list on conflict. Checkout changes files only. It never runs earlier commands, resends messages or undoes external actions.
| action | Other fields and effect |
| --- | --- |
| `retain` | Set `keep` to 1–16 recent versions. The default is 1. Branch tips are retained in addition. |
| `fork`, `drop` | Fork a `version` under a new `branch`. Unchanged files are shared. Up to eight branches include `main`. Drop an inactive `branch` other than `main`. Reducing retention or dropping a branch reclaims content after its last reference disappears. |
| `files`, `read` | List a `version` in pages of 100 entries. Pass `next_offset` as the next `offset`. Add a relative `path` to read just that regular file, up to 1 MiB, as `content_base64`. Both actions are read-only. |
| `switch`, `rollback` | Switch to a named `branch`. Further checkpoints advance that branch alone. Roll back the current branch to a retained `version`. Both actions load the whole tree. |
| `load` | Select up to 128 top-level files or directories in `roots`. An empty array loads the full project. On a fresh Runtime, use this before first access to take over just the selected roots. |
`switch`, `rollback` and `load` require self-hosted Linux Docker or nsjail, local storage and a Runtime and filesystem supporting atomic directory exchange. Save pending edits and let the workspace sleep. A partial load includes existing `.home`, `inbox` and `outbox`. Select the targets of any included symlinks too. Saving preserves unloaded files. Move a new file out of the way if it collides with a hidden root. Reset or retention expiry clears all branches and history.
After an interrupted checkout, check `checkout` in the list. Retry the pending action with the same arguments. Use `cancel` with the original revision only when the local tree still matches the original version. If the previous Runtime is lost, explicitly restore the last committed files on an empty Runtime at a higher placement generation using `/sandbox/restore`.

### Managed OpenSandbox checkpoints
Platform-managed OpenSandbox requires a dedicated ext4 pool, enabled assistant checkpoints, `managed_workspace_checkpoints` and `managed_turn_release`. The last turn releases compute. Saving and explicit restore require confirmed writer shutdown. The same RPC file size limits apply. In-place replacement is unavailable. Expiry and capacity eviction can discard unsaved edits.
`GET /api/v1/assistant/sandbox` reports the slot capacity as `quota_bytes` and the maximum total file size per checkpoint as `checkpoint_quota_bytes`. The checkpoint limit is the smallest of the slot capacity, `box.admission.workspace_quota_mb` and any `box.workspace_limit_caps.workspace_quota_mb` cap. A project can fit in the slot and still exceed the checkpoint limit. If that happens, the previous checkpoint stays available. Reduce the total size and save again before the lease expires.
Mount the file pool as configured. Box Runtime needs permission to read and restore private guest files. Run as UID 65534 or as root with permission to set ownership to `65534:65534` using `chown`.
If saving a managed workspace fails, `checkpoint_status` becomes `unsaved`. Losing the original file lease changes it to `recovery_required` and blocks automatic opening. An administrator can explicitly restore the last successful version or reset the workspace after confirming that its files can be discarded.

### Access project files without starting compute
A signed-in account with `workspace.update` can send `{"action":"list"}` to `POST /api/v1/assistant/sandbox/versions`. Use the returned `actions`. Include the current `expected_revision` on each mutation. After an uncertain response, refresh and check the content before proceeding. In-session tools continue to work on the running directory.
- `diff` compares `version` with the active tip and accepts `offset` for paging. `search` takes `version`, a relative `path` and literal `text` and returns up to 100 matching UTF-8 line numbers.
- `write` takes `path` and `content_base64`. `edit` takes `path`, unique `text` and `replacement`. Select an existing parent directory outside reserved input and output paths.
- A local snapshot requires a sleeping, fully loaded project and atomic checkout for writes. Each file must fit 1 MiB and the RPC page and workspace budgets. When `checkout` reports a pending write, verify its path and digest and complete it only with the same bytes. Managed pools cannot edit in place.

### Optional LayerFS project storage
Use matching Core, SDK and Docker or nsjail Box Runtime on self-hosted Linux with FUSE and a persistent local disk. Set `LANGBOT_BOX_LAYERFS_BIN` to an absolute path to a trusted LayerFS 2.0.1 executable on Box. Under `box` set `workspace_storage.provider: layerfs` and `assistant_workspace_checkpoints: true` on both ends. Cloud retains its managed pool.
The default `LANGBOT_BOX_LAYERFS_VIEW=mount` needs backend access to the private mount. Choose `staged` for an isolated copy. Each mount copies the full tree and verifies changes after confirmed shutdown before committing. This costs extra storage and scans and is limited to 16,384 entries. Use it for small projects. Startup never silently changes modes.
Each owner has a local SQLite Store on Box. Shutdown commits the entire tree. Keep credentials elsewhere. Use `list` to inspect the current version. Portable checkpoint and restore operations are unavailable. Backups and cross-host copies are manual. Direct reads and writes accept UTF-8 text up to 32 KiB after JSON escaping. Use `merge` with a source `branch` to merge into the active branch. Conflicts stop the merge. To recover an earlier version use `fork` then `switch`. The list shows up to 16 recent active commits plus branch tips. Deleted branch names may remain reserved. Back up independently and budget disk for history. Expiry and reset delete all project history. Export and verify a backup before changing providers.

## Workspace sandbox settings
Select Docker, E2B, OpenSandbox or nsjail in **Settings → Models & services → Execution** and confirm before saving. Changes apply to new tasks. Running tasks and stdio MCP connections retain their backend, E2B credentials, template and limits. This feature requires matching Core, SDK and Box Runtime versions; the older SDK can still start Core but cannot use these settings.
Connection checks and saving create no sandbox. Test run creates, executes in and deletes a temporary E2B sandbox, consuming capacity and potentially incurring charges. Disk usage is checked around commands rather than continuously enforced. Settings are available to members and API keys and are excluded from plugin and Runner Workspace tools. Administrative MCP clients can call them explicitly; HTTP and MCP share the Application API.
In network mode, E2B supports a workspace disk limit. LangBot checks it before and after commands. If the Box exceeds the limit after a command, LangBot removes the Box and its working files may be lost.
