# Codex Agent

> **Deprecated.** Existing configurations and sessions remain available. The SDK path for launching coding tools will receive no new features. Use [lbctl Runtime](https://langbot.app/en/deploy/lbctl) for new connections.

## Overview

Run Codex CLI as a LangBot Runner.

## Scheduled tasks

For a Host scheduler event (`schedule.triggered`), the Runner sends the task and its author as user-level turn data. The event grants no additional tools or permissions. Internal assignments ask for the deliverable only. When the scheduler allows a silent reply, the model may return `[NO_REPLY]`. Review the execution account and workspace before scheduling unattended work. Local thread management requires an authorized private chat and rejects scheduled events.

This build requires `langbot-plugin>=0.7.37,<0.8`. Use Core, the Plugin Runtime and the SDK from this checkout. The Runtime rejects incompatible packages before loading the Runner. References arrive as untrusted data in the current user turn. An external client may retain them in its conversation history. Use a separate session for participants who must not share history.

## Package information

- **Runner ID**: `plugin:langbot-team/CodexAgent/default`
- **Version**: `0.1.25`
- **Repository**: [https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/codex-agent](https://github.com/langbot-app/LangBot/tree/master/plugins/Runner/codex-agent)

## Capabilities

- **Enabled**: `streaming`, `tool calling`, `knowledge retrieval`, `steering`
- **Not declared**: `multimodal input`, `interrupt`

## Configuration

| Field | Type | Required | Default |
| --- | --- | --- | --- |
| `daemon-enabled` | `boolean` | No | false |
| `daemon-host` | `string` | No | `127.0.0.1` |
| `daemon-port` | `integer` | No | `8768` |
| `daemon-token` | `secret` | No | Empty |
| `location` | `select` | Yes | `local` |
| `workspace` | `string` | No | Empty |
| `model` | `string` | No | Empty (Codex config) |
| `reasoning-effort` | `select` | No | `inherit` |
| `session-prompt` | `text` | No | Empty |
| `advanced-settings` | `boolean` | No | false |
| `command` | `string` | No | `codex` |
| `args-json` | `string` | No | `[]` |
| `env-json` | `string` | No | `{}` |
| `ssh-target` | `string` | No | Empty |
| `ssh-port` | `integer` | No | `22` |
| `daemon-id` | `string` | No | Empty |
| `timeout` | `integer` | No | `1800` |
| `streaming` | `boolean` | No | true |
| `reuse-session` | `boolean` | No | true |
| `desktop-owners-json` | `string` | No | `""` |
| `desktop-queue` | `boolean` | No | false |
| `approval-policy` | `select` | No | `never` |
| `sandbox-mode` | `select` | No | `danger-full-access` |
| `knowledge-bases` | `knowledge-base-multi-selector` | No | `[]` |
| `langbot-assets-enabled` | `boolean` | No | true |
| `local-output-files-enabled` | `boolean` | No | false |
| `mcp-bridge-transport` | `select` | No | `auto` |
| `mcp-servers-json` | `string` | No | `[]` |

## Host permissions

- **`tools`**: `detail`, `call`
- **`knowledge_bases`**: `retrieve`
- **`history`**: `page`

## Installation and usage

1. Install the plugin from the LangBot plugin marketplace.
2. Select the Runner ID below in the Pipeline Runner selector.
3. Fill in connection settings from the table and store credentials in secret fields in the admin UI.

## Security and limitations

- The default configuration starts Codex with `approvalPolicy=never` and `sandbox=danger-full-access` and does not wait for interactive approval. Use the default only with trusted workspaces and a constrained operating-system account.
- The runner can use only LangBot resources authorized for the current run.
- Availability, model abilities, and rate limits depend on the external service.
- See the full Chinese README at the package root for advanced behavior and product-specific limitations.

## Structured interactions

The runner registers a real Codex app-server dynamic tool named
`ask_user_question` and also accepts Codex's native
`item/tool/requestUserInput` request. Both are converted to LangBot's
provider-neutral `request_interaction` call, so Lark, DingTalk, and other
delivery adapters can render the same fields and actions.

The call waits for the user's submission and returns all form values to the
app-server tool in the same AgentRun. The app-server process remains active
while the interaction is pending.

Codex app-server command-execution and file-change approval requests are also
converted to action-only confirmation cards. The previous turn is cancelled
while the user decides. Approval resumes the same thread and grants exactly one
matching retry; a different command or file change requires a new approval.


## Shared-worker candidate / daemon upgrade

Run this plugin in a dedicated worker.
It is a candidate, not a certificate or proof of vendor execution. Local,
remote-SSH and daemon modes remain available. Native children use the worker's
nsjail/cgroup policy, not the separate Box managed-process quota.

- Shared native mode defaults to **`/data/workspace`**, an installation-private
  writable directory. Explicit native paths must exist and be writable inside
  the jail; `/plugin` is read-only. Dedicated/OSS defaults are unchanged.
- Shared daemon listeners require a **different random token per installation**
  (at least 32 characters, at least 12 distinct characters; generate with
  `python -c 'import secrets; print(secrets.token_urlsafe(32))'`). Length checks
  cannot prove randomness or cross-installation uniqueness: provision unique
  secrets, do not reuse the example/config default. Loopback is shared between
  workers. Assign a unique explicit `daemon-port` per installation and configure
  TLS routing for remote clients; port conflicts fail with configuration guidance.
- Upgrade **both `daemon.py` and its entire `pkg/` directory** from this exact
  plugin version on the target. Install its `requirements.txt` in the daemon
  environment and upgrade the Plugin Runtime SDK before switching plugins.
  Both ends must support the SDK's `coding-relay-v1` protocol.
- A daemon ID cannot replace a connected socket. Jobs/events/MCP/finish belong
  to the accepted socket incarnation. Cancellation revokes run tools and waits
  for client process-group cleanup before acknowledging, or fences that daemon.
  A disconnect cancels and awaits the client's jobs before any reconnect.
- Unresolved shared jobs retain `.pending` markers under
  `/data/.coding-relay-v1/<runner-prefix>/`; worker restart does **not** clear
  them. Stop and verify all remote jobs on that target before an operator removes
  its marker and reconnects. Never rename the target to bypass a fence. An
  already dispatched MCP/SSH/upstream side effect is not rolled back by cancel.
- Remote SSH/daemon accounts are **trusted execution targets**, not independent
  tenant sandboxes. Terminating local SSH does not prove remote process-tree
  exit; use a controlled target and verify remote quiescence before reuse.
  POSIX cleanup covers descendants that remain in the launched process group;
  deliberately detached processes require target-owner cleanup.
- Install reviewed CLI/SSH binaries at jail-visible locations and provision
  installation-owned credentials. These are functional prerequisites, separate
  from certification, signing, and two-Workspace live acceptance. Do not relax
  global Box policy or use unreviewed automatic installers to satisfy them.

Codex retains authentication and resume files in the installation's own
`$HOME/.codex` (or explicitly configured `CODEX_HOME`). Per-run MCP configuration
remains separate; persisted sessions/auth intentionally remain available across
turns. Concurrent writes to the same resumed session are serialized by a
POSIX file lock in its shared sessions directory. Different accounts/session IDs
remain independent. This is continuity within an installation, not a claim that
Agent configurations sharing an external account are separate security tenants.

## Attachments

With `location=local`, attachments of the current and quoted message are written to `<workspace>/.langbot-attachments/` and Codex receives their paths. Files can be up to 100 MiB on a LangBot version with chunked attachment reads, and up to 10 MiB on older versions. They are kept for at most 7 days; above 2 GiB, older files are removed first. `remote-ssh` and `daemon` do not transfer files.

In a trusted or OS-isolated workspace with `location: local` and the default resource bridge, Codex can return files when the SDK, Host and run's reply authorization support delivery. Ask it to save `summary.xlsx` in the run's output directory and select it with `deliver_output_file`. Selected files are delivered on success. The limits are 10 MiB per file and 100 files or 50 MiB per run. Set `local-output-files-enabled: false` to disable delivery. Processes sharing an OS account retain its filesystem access. Use separate accounts or containers for mutually untrusted workspaces.

The Runner preapproves only `deliver_output_file` on its built-in MCP server in the temporary run configuration. This works with Codex's `approval-policy: never`. Operator-configured endpoints, tool policies and project overrides retain their own approval rules.

## Session prompt

`session-prompt` is added as Codex developer instructions at the start of every new Codex session, before the first user message. A resumed session keeps the prompt it started with, so a changed prompt applies to new sessions only.

## Private desktop threads

Use this only for **one trusted owner on a dedicated local installation**. Each allowed account can list and continue the local user's projects, including threads outside the configured workspace. The original thread's working directory and the local client's permissions apply. Keep the bot's private-chat allowlist enabled and never expose this mode to a shared account.

1. Use a Chat or an Agent with the local runner and a signed-in Codex CLI. The CLI must support the experimental thread list, turns, queue and settings APIs. This mode uses the installation's existing `CODEX_HOME` directly. Test against your CLI version before enabling it.
2. Enable session reuse. Leave the model empty, set reasoning effort, sandbox and approval policy to `inherit`, disable LangBot assets and leave extra MCP servers empty. Desktop mode does not inject a per-run resource bridge. Send one message at a time with aggregation disabled.
3. In advanced settings, set `desktop-owners-json` to a JSON object mapping each bot UUID to its owner's private sender ID, e.g. `{"bot-uuid":"sender-id"}`. Leave it empty to keep normal runner behavior. While enabled, the runner rejects other identities, group chats and requests with missing private-session identity.
4. Optional: enable `desktop-queue` to hand off ordinary text when another client holds the idle thread. That client handles permissions and approvals. If pickup or completion is uncertain, inspect the original thread before resending. A settings change cannot be queued.

Send each command in its own text message. With a compatible host and SDK, enable the plugin in the bot policy and use the commands shown in `/help`. The host checks command permissions and delegates `/new` (alias `/reset`) and `/model` when the corresponding built-in is active. A busy reply means the input was not applied. Retry after the current task finishes.

Older hosts without session controls parse commands inside the runner. Only there, use `/codex model` or `/codex new` to avoid a collision with a built-in. These aliases are rejected on managed turns.

| Command | Effect |
| --- | --- |
| `/sessions [words] [--page N]` | Search titles and working directories. The latest page has up to eight numbered entries valid for 30 minutes. |
| `/resume 2` or `/resume <thread ID>` | Select an existing thread for the next message. |
| `/current`, `/back`, `/new` | Inspect the selection, return to the previous thread, or start fresh with the next message. |
| `/models`, `/model [ID]` | List available models, inspect settings, or change the selected thread's model. |
| `/effort [level]`, `/fast [on\|off]` | Read or set reasoning effort and Fast mode. Fast can increase usage. |

For example, send `/sessions`, wait for the list and send `/resume 2`. After confirmation, `/effort` lists the levels for that model. If supported, send `/effort high`, then send your next task. Both use the second thread. Fast appears in help only for models offering a priority tier.

Selection belongs to the LangBot conversation. Settings belong to the selected thread across clients. A failed resume stops the request. Fast is shown as unknown when its recorded tier cannot be read. To turn the integration off, clear the owners field and start a new LangBot conversation before changing who can access the bot.
