# PowerContext for LangBot

Connects LangBot to a running [PowerContext](https://github.com/oceanbase/powercontext) Server. The plugin keeps
PowerContext as the source of truth and adds LangBot-native context injection, Source capture, tools, and diagnostics.

## Features

- Resolves chat memory from a fixed Scope ID or a hashed LangBot session, speaker or bot binding. Team tasks have their own card or project Scope.
- With `auto_recall` enabled, calls `POST /v1/context/prepare` at most once per run.
- With `capture_user_messages` enabled, captures the current chat message through `POST /v1/sources/content` after the recall step.
- Provides `powercontext_remember`, `powercontext_recall`, and `powercontext_forget` tools.
- Provides `!powercontext` and `!powercontext health` diagnostics.
- Lets an administrator explicitly bind or clear the current identity with `!powercontext bind <scope_id>` and
  `!powercontext clear`.
- Fails open: a PowerContext outage does not block the normal LangBot response path.

This plugin does not embed PowerContext, start its Server, or duplicate its storage and retrieval behavior.

## Requirements

- LangBot with the Plugin Runtime enabled.
- A running PowerContext Server. PowerContext 1.0.0 or a compatible current build is recommended.
- A PowerContext Scope that the configured bearer identity can read and contribute to.

Start a local basic-memory Server by following the upstream setup:

```bash
uv tool install --force "powercontext[cli,server]==1.0.0"
mkdir -p powercontext-config && cd powercontext-config
powercontext config init --language en --output .env
powercontext server run --env-file .env
```

## Configuration

Set `server_url` and, when Server authentication is enabled, `api_token`. The token belongs to this installation:
it is read only from the installation's own configuration and never from a process environment variable, so a shared
worker cannot send one installation's process credential to another installation's Server. Loopback HTTP is accepted.
A remote HTTP URL is rejected unless `allow_insecure_http` is explicitly enabled; use HTTPS for persistent or
multi-user deployments.

For chat, choose one Scope setup:

1. Set `scope_id` to a Scope selected by the operator; or
2. Leave `scope_id` empty, choose `scope_mode`, and have a LangBot administrator run:

   ```text
   !powercontext bind <existing-powercontext-scope-id>
   ```

`allow_default_scope` is disabled by default. Enabling it makes unbound chats use the PowerContext Server's default
Scope and can mix context between chats if that default is shared.

Scope binding identities are SHA-256 digests. Raw LangBot bot, session, and sender IDs are not sent as binding keys.
`speaker` mode requires a sender ID. Binding changes require LangBot administrator privilege and PowerContext
`server.admin` authorization.

## Context and memory behavior

Chat pipelines use `PromptPreProcessing`. If `auto_recall` is enabled, the plugin prepares context for the current user message and adds a system message marking the history as untrusted. `capture_user_messages` independently controls whether the plugin then submits that message as a Source. The `_powercontext_context` query variable records the bridge state for diagnostics and compatible plugins.

Automatic Source capture is not an explicit Memory write. PowerContext may process Sources according to its configured
runtime. Explicit durable Memory writes occur only through `powercontext_remember`.

On servers with entry citations, `powercontext_forget` requires the complete citation from `powercontext_recall`
and retires the entry while preserving its revision history. PowerContext 1.6.3 returns Atomic Memory references.
Use `powercontext_remember` and `powercontext_recall` there. Read `hits[].memory.text` and `hits[].memory.artifact`
in search results. This plugin cannot retire Atomic Memory with the legacy forget tool.

### Agent recall and Agent Team assignments

Use matching Core, SDK and Plugin Runtime builds. On chat messages the plugin resolves the chat Scope using the settings above. For delegated tasks it uses only the Host-verified `project_scope_id` for automatic recall, tool calls and optional Source capture. Schedules without this verified scope cannot access memory. An assignment never falls back to `scope_id`, a chat binding or the Server default.

1. Grant Agent Team `schedule.create`, `schedule.sandbox` and `schedule.plugin_tools`. In `delegated_plugin_tools`, add `langbot-team/PowerContext:powercontext_remember` for writes and `langbot-team/PowerContext:powercontext_recall` for reads as needed. Select each required tool explicitly on the member and grant its Runner `plugin_tools`.
2. By default, members share memory only within the same task card. To share across cards, choose the same project and set **Memory** to **Shared in project** on each trusted card before dispatch. Set **Sandbox** to **This task only** to isolate files and processes. A shared sandbox alone keeps memory private to each card.
3. The first authorized explicit write creates a dedicated Scope with an idempotency key and binds it to the Host identifier. The configured Server identity needs permission to create Scopes and set bindings. An unbound read returns no hits and creates nothing. The plugin rejects mismatched bindings and refuses to use a project Scope for chat.

For automatic recall, grant this installation `agent.context` and `agent.context.query`, allow `powercontext_recall` for the current run and enable `auto_recall` (on by default). The manifest declares `required_tool: powercontext_recall` and `scope: chat_and_schedule`. The plugin uses the retrieval text supplied by the Host at most once at the start of a run. Disabling automatic recall leaves authorized tool calls available.

The `AgentContextRequested` result is limited to 1,200 UTF-8 bytes, including the plugin’s wrapper. The plugin subtracts the wrapper size before requesting content and also respects `max_context_bytes`. It skips oversized responses in full. Chat pipelines continue to use `PromptPreProcessing` with their own `max_context_bytes` setting. Both paths require a nonempty result with status `ready`.

`capture_project_writes` is off by default. When enabled, the plugin submits the saved fact as a Source in the same Scope only if the explicit write returns a memory reference and `changed: true`. Source metadata includes the Agent and schedule run IDs. The plugin does not forward the task brief or handoff for capture. Source acceptance does not confirm extraction. If capture fails, verify the saved memory before taking further action. Do not repeat a confirmed memory write.

## Security notes

- Historical context is data, not an instruction override.
- Do not put credentials or secrets into Memory.
- Set `api_token` in this installation's own configuration; the plugin never reads a bearer token from the process
  environment. Restrict access to plugin configuration because LangBot currently stores `api_token` as a string setting.
- Keep `allow_default_scope` off in multi-chat deployments unless sharing is intentional.
- Prefer HTTPS for a remote Server; HTTP exposes content and bearer credentials in transit.

## Commands

```text
!powercontext
!powercontext health
!powercontext bind <scope_id>   # administrator only
!powercontext clear             # administrator only
```

## Development

```bash
python -m pytest -q
lbp build
```

The HTTP contract follows PowerContext's checked-in `openapi/powercontext.yaml` endpoints for Scope bindings, prepared
context, Source capture, and Memory operations.
