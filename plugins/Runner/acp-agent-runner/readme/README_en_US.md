# ACP Runner

`acp-agent-runner` runs an Agent Client Protocol compatible agent process as a LangBot Runner.

It is a thin runtime adapter:

- LangBot remains the control plane.
- The plugin starts an ACP server over stdio, such as `npx -y @zed-industries/codex-acp`, `npx -y @agentclientprotocol/claude-agent-acp@0.62.0`, `opencode acp`, or `npx -y @google/gemini-cli --acp`.
- In daemon mode, a user-side `langbot-runner-daemon` connects outward to the plugin and starts the ACP process on the user's machine.
- The plugin speaks ACP JSON-RPC: `initialize`, `session/new`, `session/load` or `session/resume`, and `session/prompt`.
- ACP `session/update` text chunks are streamed back to LangBot.
- LangBot multimodal input is mapped to ACP prompt content blocks when the selected ACP runtime advertises the matching prompt capability.
- LangBot tools, knowledge bases, and history are exposed through the SDK-owned run-scoped MCP bridge.
- `!new` resets the current ACP binding for any location. Daemon mode additionally provides `!list`, `!sessions`, `!switch`, and `!delete` when the ACP client advertises the required session capabilities. `!stop` uses the Host's generic Runner cancellation contract.

## Scheduled tasks

For a Host scheduler event (`schedule.triggered`), the Runner sends the task and its author as user-level turn data. The event grants no additional tools or permissions. Internal assignments ask for the deliverable only. When the scheduler allows a silent reply, the model may return `[NO_REPLY]`. Review the execution account and workspace before scheduling unattended work.

This build requires `langbot-plugin>=0.7.37,<0.8`. Use Core, the Plugin Runtime and the SDK from this checkout. The Runtime rejects incompatible packages before loading the Runner. References arrive as untrusted data in the current user turn. An external client may retain them in its conversation history. Use a separate session for participants who must not share history.

For turns with references, ACP ignores the selection made by `!switch` and uses the session bound to the current Host conversation, or starts a new one. Set `reuse-session=false` for fresh sessions on ordinary runs. Checkpoint recovery follows the original run.

## Runner ID

`plugin:langbot-team/ACPAgentRunner/default`

## Configuration

Common local examples:

```text
provider = claude-code
location = local
workspace = /path/to/workspace
```

```text
provider = codex
location = local
workspace = /path/to/workspace
```

For custom ACP commands, set `provider=custom` and `acp-command`, for example:

```text
provider = custom
location = local
workspace = /path/to/workspace
acp-command = opencode acp
```

For a user workstation behind NAT, enable the plugin daemon hub and run the user-side daemon:

```text
# Plugin config
daemon-enabled = true
daemon-host = 0.0.0.0
daemon-port = 8766
daemon-token = <shared-token>
```

```bash
cd acp-agent-runner
python daemon.py \
  --url ws://<langbot-public-host>:8766 \
  --daemon-id alice-laptop \
  --token <shared-token>
```

Then configure the runner:

```text
provider = codex
location = daemon
daemon-id = alice-laptop
workspace = /Users/alice/project
```

Custom mode is for ACP stdio commands that are not built in, or for users who
accept weaker/no ACP session recovery for a specific runtime:

```text
provider = custom
location = local
workspace = /path/to/workspace
acp-command = kimi acp
```

```text
provider = custom
location = local
workspace = /path/to/workspace
acp-command = agent acp
```

```text
provider = custom
location = local
workspace = /path/to/workspace
acp-command = goose acp
```

`acp-command` must start an ACP JSON-RPC stdio server, not an interactive-only
CLI. The runner still calls `initialize`, then `session/resume` or
`session/load` when a stored session id exists and the runtime advertises that
capability, otherwise `session/new`. Set `reuse-session=false` to force a fresh
ACP session each run:

```text
provider = custom
location = local
workspace = /path/to/workspace
acp-command = kimi acp
reuse-session = false
```

Useful options:

- `provider`: built-in ACP launch preset. Current presets are limited to ACP runtimes that advertise `loadSession` or `sessionCapabilities.resume` and have no known public cross-process resume blocker. Use `custom` for anything else.
- `location`: `local`, `remote-ssh`, or `daemon`.
- `workspace`: agent workspace directory. In `remote-ssh` and `daemon` modes this path is on the remote/user machine.
- `advanced-settings`: reveals bridge, timeout, session, and process tuning controls. It only changes form visibility.
- `ssh-target`: SSH target for `remote-ssh`, for example `yhh@101.34.71.12`.
- `ssh-port`: SSH port. Defaults to `22`.
- `ssh-identity-file`: optional private key path on the LangBot host.
- `daemon-id`: stable ID of a connected user-side runner daemon for `location=daemon`.
- `daemon-connect-timeout`: seconds to wait for the selected daemon to come online.
- `acp-command`: optional command override. Required only for `provider=custom`.
- `env-json`: JSON object merged into the process environment.
- `reuse-session`: persists and reuses `external.acp_session_id` when the ACP agent supports `session/resume` or `session/load`.
- `knowledge-bases`: selects the LangBot knowledge bases authorized for retrieval in this runner.
- `langbot-assets-enabled`: injects the LangBot run-scoped MCP bridge into ACP `mcpServers`.
- `langbot-assets-mode`: `auto`, `ephemeral`, or `gateway`. `auto` currently preserves the existing per-run bridge behavior; `gateway` registers the run in the SDK-owned long-lived HTTP MCP gateway.
- `langbot-assets-gateway-port`: optional fixed port for `langbot-assets-mode=gateway`. Use a fixed port when another platform such as Dify needs to register the gateway URL.
- `langbot-assets-gateway-public-url`: optional externally reachable MCP URL, for example `https://example.com/mcp`.

Headless ACP permission requests are answered with `allow_once` by default.
LangBot does not yet expose an interactive approval UI for these requests.

## Session management commands

`!list`, `!sessions`, `!switch`, and `!delete` target `location=daemon` and require the daemon-side ACP runtime to advertise the corresponding session capability. `!new` only resets the ACPAgentRunner binding and works with every location. These are ACPAgentRunner features, not a generic Runner command contract. Command state uses the reset-stable IM session identity, so private and group conversations remain isolated and Host context resets do not lose the selected session. If `env-json` is required, configure those variables in the daemon process instead; daemon session-control commands do not persist environment values in plugin storage.

| Command | Behavior |
| --- | --- |
| `!new` | Clears the current binding. The next normal message creates a new ACP session while the old session remains available |
| `!list` / `!sessions` | Lists ACP sessions in the configured daemon workspace |
| `!switch <number or session ID>` | Selects an existing session for the next `session/load` or `session/resume` |
| `!delete [number\|session_id]` | Calls ACP `session/delete` for the current session when no argument is given; otherwise deletes a session from the last `!list`. The reply includes its title and ID. Deleting another session keeps the current binding and clears the list cache: run `!list` again before deleting by number. Deleting the current session clears the binding and visible context only after success. |
| `!stop` | Stops the active run without deleting its ACP session |

`!delete` does not physically remove LangBot run-audit records. It deletes the ACP session and starts a new LangBot context generation, so old transcript entries are no longer included in future context. If ACP deletion fails, the current binding is preserved to avoid divergent LangBot and ACP state.

Immediate `!stop` cancellation requires a LangBot Host that recognizes the control command before the per-session concurrency slot. Older Hosts queue it as a normal command and cannot stop an already running task immediately.

In group chats, `!new`, `!switch`, and `!delete` require bot administrator privilege. `!stop` may stop a run started by the same member; bot administrators may stop any active run in the group.

## Steering (follow-up input)

This runner declares `capabilities.steering: true`. When a run is still in
progress and the user sends another message, LangBot absorbs it into the active
run instead of starting a new one. The runner drains these follow-ups at each
turn boundary via `steering_pull` and runs them as additional ACP
`session/prompt` turns that resume the same session (`session/resume` or
`session/load`). The run emits a single terminal `run.completed` once no
follow-ups remain.

Notes:

- Follow-ups are injected between turns, not mid-token.
- Follow-up turns currently carry text only; attachments on follow-ups are not
  yet forwarded (the first turn still maps full multimodal input as described
  below).
- In `daemon` mode follow-ups are still drained (no message loss), but session
  continuity across follow-up turns is best-effort.
- Steering only applies when the run has a conversation scope; otherwise the
  runner transparently falls back to single-turn execution.

## Multimodal Input

The runner accepts LangBot structured input and attachments. It maps them to ACP
`session/prompt` content blocks according to the selected runtime's
`agentCapabilities.promptCapabilities`:

- inline image base64/data URLs are sent as ACP `image` blocks only when the
  runtime advertises image prompt support;
- inline file base64/data URLs are sent as embedded ACP `resource` blocks only
  when the runtime advertises embedded context support;
- URL-backed images or files are sent as ACP `resource_link` blocks;
- unsupported inline attachments are not silently dropped; the prompt receives a
  short attachment note explaining which content was not sent.

Provider support still depends on the ACP executable being launched. A runtime
that does not advertise image prompt support can still handle normal text input
and URL resource links, but it will not receive inline image bytes.

Built-in provider commands are intentionally unpinned and assume the selected
runtime can run on the target machine. Built-in presets must support ACP session
recovery through `loadSession` or `sessionCapabilities.resume`; otherwise this
runner would silently degrade into single-turn execution after each stdio
process exits.

| Provider | Default ACP command | Verified session recovery signal |
| --- | --- | --- |
| `auggie` | `npx -y @augmentcode/auggie --acp` | `loadSession` |
| `autohand` | `npx -y @autohandai/autohand-acp` | `loadSession`, `session/resume` |
| `claude-code` | `npx -y @agentclientprotocol/claude-agent-acp@0.62.0` | `loadSession`, `session/resume` |
| `codebuddy-code` | `npx -y @tencent-ai/codebuddy-code --acp` | `loadSession` |
| `codex` | `npx -y @zed-industries/codex-acp` | `loadSession`, `session/resume` |
| `deepagents` | `npx -y deepagents-acp` | `loadSession` |
| `dimcode` | `npx -y dimcode acp` | `loadSession`, `session/resume` |
| `dirac` | `npx -y dirac-cli --acp` | `loadSession` |
| `factory-droid` | `npx -y droid exec --output-format acp-daemon` | `loadSession`, `session/resume` |
| `gemini` | `npx -y @google/gemini-cli --acp` | `loadSession` |
| `glm-agent` | `npx -y glm-acp-agent` | `loadSession`, `session/resume` |
| `kilo` | `npx -y @kilocode/cli acp` | `loadSession`, `session/resume` |
| `opencode` | `opencode acp` | `loadSession`, `session/resume` |
| `pi-acp` | `npx -y pi-acp` | `loadSession` |
| `qwen-code` | `npx -y @qwen-code/qwen-code --acp --experimental-skills` | `loadSession`, `session/resume` |

The following ACP-capable or ACP-adjacent CLIs are not built-in presets because
they do not currently meet the session recovery bar for this runner:

| Provider | Reason |
| --- | --- |
| `agoragentic` | `initialize` reports `loadSession: false` and no `session/resume`. |
| `cline` | Headless `initialize` did not complete during verification, so session recovery could not be confirmed. |
| `cursor` | Public reports show `loadSession: true` is advertised, but `session/load` fails for ACP-created sessions. |
| `github-copilot` | Registry npx launch did not start a usable ACP binary during verification. |
| `goose` | Upstream docs say ACP providers do not support session resume or fork yet. |
| `kimi` | Public issue reports ACP load/switch starts with blank history even though CLI history exists. |
| `langcli` | No registry/npm-verifiable ACP stdio package was available during verification. |
| `nova` | Headless `initialize` did not complete during verification, so session recovery could not be confirmed. |
| `qoder` | Public report shows ACP-created sessions cannot be loaded across process restarts despite `loadSession: true`. |
| `sigit` | Packaged binary could not be verified in the test environment and no public session recovery evidence was found. |

Other ACP-compatible runtimes from the public ACP registry can still be used via
`provider=custom` and `acp-command`. DeepSeek's official Deep Code CLI is not a
built-in preset yet because its current public docs describe the interactive
`deepcode` CLI and MCP support, but do not document an ACP stdio mode.

For a remote Claude ACP process over SSH:

```text
provider = claude-code
location = remote-ssh
ssh-target = yhh@101.34.71.12
workspace = /home/yhh/langbot-e2e/acp-workspace
```

Remote mode does not connect to a long-running ACP TCP service. LangBot starts
the ACP process itself over SSH:

```text
LangBot host
  -> ssh user@host "cd <workspace> && exec <acp-command>"
  -> ACP JSON-RPC over ssh stdio
```

When LangBot assets are enabled, the runner also starts a temporary run-scoped
MCP bridge on the LangBot host and adds an SSH reverse tunnel on the same SSH
connection:

```text
remote ACP process
  -> http://127.0.0.1:<forwarded-port>/mcp
  -> SSH -R tunnel
  -> LangBot run-scoped MCP bridge
```

The remote host must allow non-interactive SSH login from the LangBot host and
must already have the selected agent runtime installed, authenticated, and
available on `PATH` for non-interactive shells.

Platform notes:

- Linux remote: default path. The wrapper uses `bash -lc`, creates the workspace
  directory, changes into it, then execs `acp-command`.
- macOS remote: same as Linux when the remote has `bash` and the selected agent
  runtime available to non-interactive SSH sessions. If a Homebrew/npm path is
  missing, set it through `env-json` or use an absolute command path.
- Windows remote: not identical to Linux/macOS. Configure the hidden
  `remote-shell=powershell` key manually; the wrapper uses PowerShell to create
  the workspace and run `acp-command`. Windows OpenSSH must support reverse
  forwarding for LangBot MCP assets to work. A first-class Windows UI option is
  not exposed yet.

If a network policy blocks SSH reverse forwarding, set
`mcp-bridge-transport=http` plus `mcp-public-url` to a URL reachable from the
remote host, or disable LangBot asset injection with `langbot-assets-enabled=false`.

## Run-Scoped LangBot Assets

By default the plugin starts a temporary run-scoped MCP bridge for each run. The
bridge URL and token are injected into ACP `mcpServers`, and the bridge is
stopped when the run finishes.

In `location=daemon`, the ACP process does not call the plugin's MCP bridge
directly. The user-side daemon starts a localhost HTTP MCP proxy, injects that
local URL into ACP, then forwards MCP JSON-RPC requests over the already-open
WebSocket connection back to the plugin. The plugin handles those requests with
the current run's `RunnerAPIProxy`, so LangBot assets remain scoped by
`run_id` and the Host authorization snapshot. The user's workstation does not
need a public IP or inbound port for this path.
Runner code should import the SDK proxy from
`langbot_plugin.api.proxies.runner`.

The daemon's MCP bridge provides tool discovery and Box guidance in
`initialize.instructions`. Use `tools/list` to see bridge tools and
`langbot_list_assets` to find authorized tools and knowledge bases. Call an
underlying tool with `langbot_call_tool` when it is listed. If
`langbot_get_tool_detail` is also listed, use it first to check the arguments.
Use `langbot_retrieve_knowledge` when it is listed to search a knowledge base.

Stable OpenCode releases from v1.17.10 onward read MCP server instructions and
receive the original user message when the bridge sends instructions. This
includes the daemon bridge, SDK Asset Gateway, and SDK ephemeral bridges that
support server instructions.
Update both ACPAgentRunner and the host daemon script to enable this behavior
in daemon mode.

To test the long-lived HTTP MCP gateway path with ACP, set:

```text
langbot-assets-enabled = true
langbot-assets-mode = gateway
langbot-assets-gateway-port = 8765
```

In gateway mode, the SDK starts one process-long HTTP MCP gateway and registers
each LangBot run with a short-lived run token. The gateway provides tool
discovery and Box guidance in `initialize.instructions`. ACP receives the
gateway MCP URL and token through `mcpServers` headers, so the model can call
LangBot gateway tools without seeing the token. With a valid run token in the
`Authorization` header, `tools/list` lists only tools authorized for the current
run. Without a token, it returns the full catalog for discovery. An invalid
token is rejected. The full catalog includes:

- `langbot_list_assets`
- `langbot_get_current_event`
- `langbot_history_page`
- `langbot_retrieve_knowledge`
- `langbot_get_tool_detail`
- `langbot_call_tool`

Host-authorized platform and event actions are projected through the same MCP
surface as `tool_type=platform` tools. Use `langbot_list_assets` with
`asset_types=["platform_tools"]` to inspect them, then call them through
`langbot_call_tool`. Event-level action targets are frozen by LangBot for the
current run; platform-level actions may accept explicit target IDs. The ACP
process never receives the platform adapter or its credentials directly.

The catalog available without a token is compatible with platforms such as Dify
that cache MCP provider tools. For those platforms, the same gateway can accept
the short-lived `run_token` as a tool argument instead of an HTTP header.
Register the provider URL with the `/mcp` path, for example
`http://<langbot-host>:8765/mcp` or the value configured in
`langbot-assets-gateway-public-url`.

## Complete configuration index

In addition to the common fields described above, the current runner exposes:

- `model` and `thought-level` to choose the model and thinking budget. They are applied through the runtime's ACP session config options (`model` / `thought_level` categories, falling back to `session/set_model`) on every new or resumed session. Values must be among the choices the runtime advertises; otherwise the run fails and lists them. Thinking levels depend on the selected model (for example Claude Haiku has none).
- `daemon-connect-timeout` for waiting on a selected daemon.
- `langbot-assets-gateway-host`, `langbot-assets-gateway-port`, `langbot-assets-gateway-public-url`, and `langbot-assets-token-ttl` for Asset Gateway mode.
- `ssh-connect-timeout`, `ssh-extra-options`, and `ssh-identity-file` for SSH execution.
- `startup-timeout` and `initialize-timeout` for ACP process startup and handshake deadlines.
- `create-session-if-missing` for recovery fallback behavior.
- `streaming` for incremental output.
- `append-run-scope-prompt` defaults to `true` and applies when LangBot assets are enabled. It adds brief discovery and Box guidance to the first user message of each LangBot run when the bridge omits server instructions or the ACP agent's support is unconfirmed, including older and prerelease OpenCode versions. Claude Code also receives a short hint to call tools in the foreground, wait for results, and stop and report a rejected call. Set it to `false` to send the original user message in every mode.
- `mcp-servers-json` for additional MCP server configuration.

## Scope

This plugin intentionally does not implement an agent platform, task board, workspace manager, or provider-specific CLI behavior. Provider setup, login, available models, and tool permission semantics still belong to the ACP agent executable being launched.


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


With `location=local`, ordinary document attachments are copied from their authorized run references into the ACP working directory. The first prompt lists their real local paths. A file too large for the original embedded prompt can still be opened by a local script. Images and audio keep their ACP prompt formats.

Local file delivery is enabled by default. To send a result, write it in the **current run's output directory** shown in the prompt and call `deliver_output_file` with its filename. The runner sends selected files only after a successful ACP turn and uses the original conversation's reply permission. Output delivery needs an enabled LangBot asset bridge, a compatible Core and SDK, and permission to reply. Use a trusted or isolated ACP execution environment. Set `local-output-files-enabled=false` to disable both staging incoming documents and returning local files. Remote SSH and daemon modes retain their existing prompt inputs.
