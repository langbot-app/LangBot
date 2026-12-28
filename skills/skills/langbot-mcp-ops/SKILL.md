---
name: langbot-mcp-ops
description: Operate a LangBot instance through its built-in MCP (Model Context Protocol) server. Use when an AI agent needs to manage LangBot — list/create/update/delete bots, agents, Chats, models, knowledge bases, MCP servers, and skills — over MCP instead of raw HTTP. Covers the /mcp endpoint, API-key auth (web-UI lbk_ keys and the config.yaml global key), the tool surface, and client configuration. Triggers on "langbot mcp", "manage langbot via mcp", "langbot /mcp", "langbot mcp server".
---

# LangBot MCP Operations

LangBot exposes an **MCP server** so AI agents can manage an instance
programmatically. It mirrors an explicit allowlist over the Application API
catalog (`pkg/api/application/`; see Unified API in the root `AGENTS.md`). Each
tool reuses its catalog `Operation` input schema, permission, tenant scope and
audit behavior. MCP-specific adapters are limited to Artifact byte conversion.

## Endpoint

### Naming, message policy and plugin enablement

The WebUI calls the pipeline processor **Chat** (zh 聊天). Tool names, HTTP paths, fields (`pipeline_uuid`, `target_type: "pipeline"`) and the `pipeline` processor kind keep their old identifiers.

`bot_data.message_policy` holds the bot-level message policy: `trigger` (group response rules, access control, ignore rules, message aggregation), `safety` (content filter, rate limit), `output` (long text, forced delay, `at-sender`, `quote-origin`, exception handling and hint texts) and `plugins`. It applies to `message.received` on every route: Chat, Agent and plugin commands. Each `event_bindings[]` item may carry a `policy` override with the same shape. On `update_bot`, an omitted `policy` keeps the stored override; send `"policy": null` to remove it. HTTP `GET /api/v1/platform/bots/_/message-policy/metadata` (no MCP tool) returns the form schema plus `default` (new bots) and `neutral` (admit everything, change nothing) values. Chat configs no longer hold `trigger`/`safety` or the general `output` items; old clients that send them are accepted and the keys are ignored.

`message_policy.plugins` enables plugins on the bot, for example `{"enable_all":false,"plugins":[{"author":"example","name":"assistant"}]}`. Enabling a plugin enables both its commands and its EventListener hooks (`*MessageReceived`, `*NormalMessageReceived`, `*CommandSent`, `NormalMessageResponded`, `PromptPreProcessing`, platform notifications such as `MessageDeleted`). Hooks are dispatched in list order. Use `event_bindings[].policy.plugins` for a route override; send `"plugins": null` inside a route policy to clear it. A Chat's own plugin extension list only authorizes AI-callable tools. `list_bot_plugin_registrations` and `GET /api/v1/platform/bots/<uuid>/plugin-registrations` optionally take `route_id`; by default they list only plugins enabled there, and `include_disabled` (HTTP `?include_disabled=1`) lists every installed plugin. Each plugin's `event_processors` maps hook names to `messaging` (Chat), `agent` or `command`; `plugins: null` means the Runtime cannot report registrations. `PromptPreProcessing` applies only to Chats, and `NormalMessageResponded` only observes streamed replies.

Route diagnostics (`list_bot_event_route_statuses`, HTTP `POST /api/v1/platform/bots/<uuid>/event-routes/dry-run`) report policy drops with `failure_code: "message_policy"` and a reason such as `route:r1: safety.rate-limit`.

Route filters (`event_bindings[].filters`) are `{field, operator, value}` items. Operators: `eq`, `neq`, `contains`, `not_contains`, `starts_with`, `regex`. A field is a top-level key of the event; dotted paths such as `sender.id` are allowed. For `message.received` use `message_text` (plain text of the message — there is no `text` field), `message_element_types` (`Plain`, `At`, `Image`, ...), `is_at_bot` (bool), `chat_type` (`group` or `person`), `chat_id`, `sender`, `group` or `message_chain`. `create_bot`/`update_bot` reject a filter on a field the route's events do not have and list the available ones; a stored route whose filters are unchanged is still accepted. The dry-run builds the message from `event_data.message_text` like a real one and reports `failure_code: "unknown_filter_field"` for an unknown field instead of matching it.

```
http://<langbot-host>:5300/mcp
```

Transport: **streamable HTTP** (stateless, JSON responses). Same host/port as
the web UI and HTTP API.

## Authentication

Reuses the same API keys as the HTTP API. Send either header:

```
X-API-Key: <api-key>
# or
Authorization: Bearer <api-key>
```

Two kinds of key are accepted:

1. **Web-UI key** — created in the web UI (sidebar → API Keys), prefixed `lbk_`.
   The secret is shown once; only its SHA-256 hash is stored. Each key is bound
   to one Workspace and has explicit scopes, status, optional expiry, and
   last-used metadata. The key determines the Workspace; callers cannot switch
   it with `X-Workspace-Id`.
2. **Global API key** — set in `data/config.yaml` under `api.global_api_key`.
   Requires no login session and no DB record; does not need the `lbk_` prefix.
   It is accepted only by a community instance with exactly one local
   Workspace and is disabled for SaaS multi-Workspace operation. Leave empty to
   disable. See the `langbot-deploy` skill for config details.

Invalid, revoked, or expired keys get `401 Unauthorized`. A valid key whose
scopes do not authorize a tool gets `403 Forbidden`.

To inspect key identity and permissions, call `GET /api/v1/system/context` with the API key.

## Client configuration

```json
{
  "mcpServers": {
    "langbot": {
      "url": "http://<langbot-host>:5300/mcp",
      "headers": { "X-API-Key": "<api-key>" }
    }
  }
}
```

## Plugin permissions

Plugin authorization management uses `get_plugin_permissions(author, plugin_name)`
and `revoke_plugin_permissions(author, plugin_name, workspace_operations,
capabilities)`. Revocation replaces grants with a subset; it requires
`resource.manage`. API-key MCP clients cannot confirm/add grants. After installing
or upgrading a plugin, direct a member to WebUI to review pending permissions.
The marketplace HTTP install option `auto_confirm_permissions` is used by the
setup wizard and remains member-only; setting it with an API key cannot grant
permissions. Migration with plugin installation enabled uses the same checks.
Chat extensions accept `allowed_platform_tools` as model preferences, not
installation grants. See `docs/en/plugin/dev/permissions.mdx` for HTTP contracts.


## Workspace execution environment

Use `get_workspace_sandbox(refresh=true)` to detect selectable environments and supported limit controls. `check_workspace_sandbox(e2b)` performs read-only validation and never creates a sandbox. If the E2B service does not expose template queries, it reports the template as unverified; saving is still allowed. `set_workspace_sandbox(backend, e2b, limits)` requires `workspace.update`, applies only to new tasks, and never creates a sandbox. Limits may include `timeout_sec`, `idle_ttl_sec`, `max_sessions`, `cpus`, `memory_mb`, `pids_limit`, and `workspace_quota_mb`; only supported values within deployment ceilings are accepted. Empty limits inherit defaults. Existing tasks retain their Box and limit snapshot. Disk quotas are checked before/after commands, not continuous filesystem quotas.

`test_workspace_sandbox(e2b)` is a separate, explicit operation that creates, executes in, and deletes a temporary E2B sandbox without saving. It consumes a provider slot and may incur charges. Users supply their provider's template name or ID. Stored API keys are never returned; a blank key retains the prior key only if service URLs are unchanged. Do not modify an E2B service to enable template queries.

## Tool surface

## Scheduled tasks

Scheduled-task tools operate only in the Workspace selected by the MCP API key.
Use `list_schedules` before mutating a task and pass its `schedule_uuid` to
`get_schedule`, `update_schedule`, `pause_schedule`, `resume_schedule`,
`archive_schedule`, `delete_schedule` or `trigger_schedule`. `preview_schedule`
calculates future occurrences without persistence. `list_schedule_runs` returns
bounded run history and `cancel_schedule_run` requests cancellation of one run.

`create_schedule` and `update_schedule` accept an `action_spec` whose `type` is
`agent`, `workflow`, `bot_message`, `plugin_handler` or `box_script`. Box scripts
always execute through the configured Box runtime. They are denied when Box is
disabled, and script output delivery is controlled by `output_policy` with
`mode: "bot_target"` and conditions `always`, `on_failure` or `on_non_empty`.
The MCP surface intentionally exposes workspace-level `schedule.*` operations
only. Plugin-owned `schedule.self.*` operations remain private to plugins.

`create_bot` requires `bot_data.name` and `bot_data.adapter` as non-empty strings,
and `bot_data.adapter_config` as an object with the adapter's settings.
For `update_pipeline`, fetch the current Chat before editing: `config`
preserves omitted top-level sections and replaces each supplied section in full,
without deep merging. Supplied sections must be objects. The merged configuration
is validated before persistence; secret placeholders retain existing values.

Workflows are message-event processors alongside Agents, Chats (Pipelines),
plugin processors and command processors. Use `list_workflows` and `get_workflow` to inspect the current
Workspace. `create_workflow(workflow_data)` and `update_workflow(workflow_uuid, workflow_data)`
require `resource.manage`; both return the saved definition and validation `issues`.
A supplied `graph` replaces the entire graph. `test_workflow(workflow_uuid, text, session_type, graph?)` requires
`runtime.operate` and returns the execution ID, status, replies and steps. An
unsaved `graph` also requires `resource.manage` and does not change the saved workflow.
Manual runs do not send messages to a bot; nodes requiring an explicit bot fail.
`session_type` is `person` or `group`. `list_workflow_runs(workflow_uuid, status?)` and
`get_workflow_run(workflow_uuid, execution_uuid)` read saved runs with every step's inputs, outputs and error;
runs of every trigger (message, command, event, schedule, webhook, called by another processor) also appear in
`get_monitoring_executions` with `source: workflow`. `copy_workflow` makes a copy without secrets;
`delete_workflow` is refused while a bot routes to the workflow.
Every save that changes the graph, name or timezone keeps a version (last 50): `list_workflow_versions`,
`get_workflow_version(workflow_uuid, version)` and `restore_workflow_version` (the restored state is saved as
the newest version, so it can be undone).
A graph has one `start` node per trigger, and the start's `config` is the trigger: `{type: message}` (needs a bot route),
`{type: command, name, aliases, args: [{name, required}], admin_only, bots: "all" | [bot_uuid]}`,
`{type: schedule, cron | every (minutes), bot_uuid, targets: [{type: person|group, id}]}` evaluated in
`workflow_data.timezone`, `{type: event, events: [one event or pattern]}` (needs a bot route) and
`{type: webhook, bot_uuid}` (the secret is generated on save and kept when you send it back redacted; POST JSON to
`/api/v1/workflows/hooks/<bot_uuid>/<workflow_uuid>/<secret>`). Each start leads into its own flow; flows and
branches may share later steps but never form a loop, and a slot leads to one step. Reference a step as
`{{ step_id.key }}`, or `{{ trigger.key }}` in steps several starts lead to.
A lone reference keeps its type in conditions: use `is_true`/`is_false` for booleans, `gt`/`gte`/`lt`/`lte` for numbers.
`{type: set, config: {items: [{key, type: text|number|boolean, value}]}}` names a value read as `{{ memory.run.<key> }}`;
use one key in several branches to feed one later step. `transform` converts one value (`mode: map|default|replace|…`).
`{type: agent, config: {agent: {runner: {id}, runner_config: {<id>: {...}}, allowed_tools: []}, input, deliver: collect|reply, use_history, fields?}}`
runs an Agent; `call` (`target_type: agent|chat|workflow|event_processor`, `target_uuid`, `deliver`) uses an existing processor;
`tool` (`tool`, `source`, `source_id`, `params`) uses a plugin or MCP tool. `graph.settings: [{key, type, value}]` are read as
`{{ settings.<key> }}`; secrets come back as `***` and are kept when sent back. `{type: ask, config: {text, mode: choice|form, options: [{id, label}], fields, timeout}}` asks
the user and branches by option id, or `else` without an answer. `{type: operation, config: {operation, params}}` uses
an operation listed by `get_workflow_options`; adding a workspace operation needs a member (API keys cannot grant it). Any step may set `on_error: continue`.
`{type: loop, config: {items, limit}}` runs the steps after branch `each` once per item (a list, lines of text, a JSON
list or a number of times; at most 500) and reads it as `{{ loop_id.item }}`/`index`; when that path ends the next item
starts, after the last one the flow goes on at branch `else`, where `{{ loop_id.results }}` holds what the last step of
every pass produced. A run takes at most 1000 steps. `{type: delay, config: {amount, unit: seconds|minutes|hours}}` waits
up to 24 hours (the bot keeps handling other messages; a restart drops the waiting run).
`{type: table, config: {table, action: insert|find|update|delete|count, values, filters: [{column, op, value}], row_id,
order_by, descending, limit}}` reads and writes a Workspace data table; `update`/`delete` need `row_id` or a filter.
Manage tables with `list_workflow_data_tables`, `get_workflow_data_table`, `create_workflow_data_table(name, columns:
[{key, label, type: text|number|boolean|date}])`, `update_workflow_data_table`, `delete_workflow_data_table` and rows with
`list_workflow_data_table_rows(table_uuid, filters?, order_by?)`, `add_workflow_data_table_row`,
`update_workflow_data_table_rows` and `delete_workflow_data_table_rows`. Limits: 100 tables, 50 columns, 10,000 rows.
Test runs simulate tools and non-GET requests unless `simulate: false`; they read data tables for real but never
write them, and do not wait at `delay`. `workflow.triggers` is derived from the
starts; do not set it. Test a command by sending `/name args`. A command start needs no bot route: commands are matched
before routes. For group members to send it without @, enable the bot's `command_settings.group_bypass_respond_rules`.

Slack quick setup: create a disabled `slack-omni` bot draft first, then use
`start_slack_setup` with the user's App Configuration access/refresh tokens.
Choose `socket_mode=true` with a browser-reachable OAuth `redirect_url`, or
provide the public HTTPS `webhook_url` ending in `/bots/<bot_uuid>`.
Poll `get_slack_setup_status` for the Slack installation authorization URL;
the user must authorize installation. On success, apply the returned `config`
using the normal bot update flow. Socket Mode also requires a separately
generated `app_token` (`xapp-`, scope `connections:write`). Never log tokens.
`cancel_slack_setup` removes the temporary session without deleting the Slack
application. Sessions expire after 15 minutes and are bound to the initiating
Workspace, principal, and placement generation. Restarting a failed setup can
create another Slack application; inspect the returned `app_id` first.

The tools wrap the LangBot service layer. Current tools (v1):

`create_pipeline` and HTTP `POST /api/v1/pipelines` preserve a supplied `config`
and `extensions_preferences`; omit `config` to use installed Runner defaults.
Selecting `ai.runner.id` never grants extension access: an empty `plugins` list
with `enable_all_plugins=false` denies its AI-callable tools, while allowing its selected Runner. Commands and Chat event hooks use the bot's plugin selection instead.

| Tool | Purpose |
| --- | --- |
| `get_system_info` | Version, edition, instance id |
| `list_bots` / `get_bot` / `create_bot` / `update_bot` / `delete_bot` | Manage messaging-platform bots (secrets redacted on read); supports `message_policy` and `command_settings` |
| `list_plugin_commands` | List commands provided by installed plugins in the current Workspace |
| `list_bot_event_route_statuses` | Inspect bot event-route runtime status |
| `list_plugin_webhooks` | List the public URLs of an installed plugin's Webhook components (`author`, `plugin_name`) for configuring external systems |
| `list_plugin_webhook_deliveries` | Recent requests an installed plugin's webhooks received (`author`, `plugin_name`, optional `webhook_name`, `status`): returned status, error, duration, credential-free request preview, messages the plugin sent, 24 h totals |
| `list_bot_plugin_registrations` | Inspect bot or route plugin commands and Chat event hooks |
| `list_message_upgrade_checks` | List message-policy upgrade checks and migration reports |
| `sync_bot_platform_commands` | Synchronize the running bot’s platform command menu |
| `list_processors` / `get_processor` / `create_processor` / `update_processor` / `delete_processor` | Manage the peer Agent, Chat, Event processor and Command processor types |
| `get_processor_metadata` | Discover installed event-capable Runner components and command-providing plugins, schemas and supported event patterns. |
| `list_processor_runs` / `get_processor_run_events` | Read one Agent, Event processor or Command processor run history and logs; paginate with `before_id` / `after_sequence`. |
| `debug_agent` | Execute a synthetic Agent event (`processor_uuid`, `payload`); requires `runtime.operate`. Returns final text and up to 1000 execution events (thinking, text, tool arguments/results). Platform tools use Mock; other configured tools execute normally. Optional `payload.mock`: `errors`/`results` keyed by platform tool name, `unsupported_apis` lists unavailable platform APIs. |
| `list_pipelines` / `get_pipeline` / `create_pipeline` / `update_pipeline` / `delete_pipeline` | Manage Chats |
| `list_llm_models` / `get_llm_model` / `list_embedding_models` / `list_asr_models` / `list_tts_models` / `list_model_providers` | Inspect models & providers |
| `list_knowledge_bases` / `get_knowledge_base` / `retrieve_knowledge_base` | RAG knowledge bases (incl. semantic search) |
| `list_knowledge_files` / `get_knowledge_document` / `create_knowledge_document` / `edit_knowledge_document` | Find, read and update LangRAG Markdown documents |
| `list_knowledge_document_versions` / `get_knowledge_document_version` | Inspect document history |
| `list_mcp_servers` | External MCP servers LangBot connects to (as a client) |
| `list_skills` / `get_skill` | Installed skills |
| `list_workflows` / `get_workflow` / `get_workflow_options` / `create_workflow` / `update_workflow` / `copy_workflow` / `delete_workflow` | Manage workflows; `get_workflow_options` lists step types, platform actions and operations a graph may use |
| `test_workflow` | Test a saved or unsaved graph; requires `runtime.operate`; simulated by default |
| `list_workflow_runs` / `get_workflow_run` | Saved runs of a workflow with per-step inputs, outputs and errors |
| `list_workflow_versions` / `get_workflow_version` / `restore_workflow_version` | Version history (last 50 saves) and restore |
| `list_workflow_data_tables` / `get_workflow_data_table` / `create_workflow_data_table` / `update_workflow_data_table` / `delete_workflow_data_table` | Workspace data tables used by the workflow `table` step |
| `list_workflow_data_table_rows` / `add_workflow_data_table_row` / `update_workflow_data_table_rows` / `delete_workflow_data_table_rows` | Read and change rows; updates and deletes need `row_id` or filters |
| `list_schedules` / `get_schedule` / `preview_schedule` | Inspect schedules and preview upcoming occurrences |
| `create_schedule` / `update_schedule` / `pause_schedule` / `resume_schedule` | Create and operate scheduled tasks |
| `archive_schedule` / `delete_schedule` / `trigger_schedule` | Archive, delete or run a scheduled task immediately |
| `list_schedule_runs` / `cancel_schedule_run` | Inspect and cancel scheduled task runs |
| `list_knowledge_engines` / `get_knowledge_creation_schema` / `get_knowledge_retrieval_schema` | Discover RAG configuration |
| `get_pipeline_extensions` / `update_pipeline_extensions` | Read or completely replace extension bindings; all lists and switches required |
| `run_pipeline` | One fresh-session turn; requires `runtime.operate`, executes configured models/tools, never auto-retry an unknown outcome |
| `get_monitoring_*` tools | Bounded Workspace records and existing message/session details, each following its ApplicationAPI operation schema |
| `get_monitoring_session_candidates` | Find configuration targets by `q` (launcher ID, user ID or sender name), `bot_ids` or `types`. Results group member/topic sessions by bot and launcher; `total` counts matches before pagination. |
| `get_sandbox_status` / `list_sandbox_sessions` / `list_sandbox_errors` | Read status (`resource.view`), sessions/errors (`audit.view`); managed sandbox admission still applies |

Mutating tools (`create_*`, `update_*`) take a JSON object matching the same
shape as the corresponding HTTP API request body. Discover resources with the
`list_*` / `get_*` tools before mutating; identifiers are UUIDs. Reads require
`resource.view`; mutations require `resource.manage`. All service calls inherit
the immutable Workspace context authenticated at the MCP transport boundary.
Pass `is_default: true` to `create_pipeline` only when the Workspace does not
already have a default Chat.

## How to use

Chat plugin extension switches authorize only the AI-callable Tool
components; EventListener hooks and Commands are enabled on the bot through
`message_policy.plugins`. Select the Runner independently in AI settings. An empty extension
allowlist does not prevent saving, copying or running that Runner. Never enable
all plugins or add its plugin to the allowlist as a Runner workaround: that also
authorizes its other components. The Runner plugin must still be installed and
enabled in the authenticated Workspace, with an available Plugin Runtime.

1. Get an API key (web UI key, or set `api.global_api_key` in config.yaml).
2. Point your MCP client at `http://<host>:5300/mcp` with the key header.
3. Call `get_system_info` to confirm connectivity.
4. Use `list_*` tools to discover, then `get_*` / `create_*` / `update_*` /
   `delete_*` as needed.

## ChatGPT / Codex subscription providers

`list_model_providers` can return the `openai-codex` requester. Its OAuth
credentials are server-only and are not provider API keys. Never ask a user
to paste ChatGPT access tokens, refresh tokens, or a Codex auth cache into an
MCP tool or model configuration.

A human connects or disconnects the subscription through **Models → provider
settings** in the LangBot web UI. The provider-scoped `/codex/*` authentication
routes deliberately require a browser-user session and are not exposed as MCP
tools or authorized by a LangBot API key. Once connected, models are managed
and selected through the normal provider/model workflow. A disconnected
provider must be reauthorized; do not silently replace it with API-key billing.

See [ChatGPT / Codex subscription](../../../dev-docs/CODEX_SUBSCRIPTION.md) for setup,
usage limits, and the personal-account versus shared-service boundary.

## Provider deletion

The curated MCP surface currently lists providers but has no provider-deletion
tool. In the web UI, **Edit Provider → Delete** asks for confirmation before
removing that provider and all its LLM, embedding, and rerank models. This is
irreversible; never interpret a request to edit a provider as authorization to
delete it.

The equivalent HTTP operation is
`DELETE /api/v1/provider/providers/{uuid}?cascade=true`, requiring
`resource.manage` in the authenticated Workspace. Omitting `cascade` preserves
the existing refusal to delete providers that still have models. Cloud-managed
providers remain protected. Cascade deletion removes stored Codex authorization
state as well; it is not the same operation as disconnecting an account.

## Implementation & maintenance (for LangBot developers)

- Server: `src/langbot/pkg/api/mcp/server.py` and
  `src/langbot/pkg/api/mcp/declarative.py` (FastMCP). The declarative exposure
  table calls `ApplicationAPI.execute`; only Artifact byte conversion remains a
  protocol adapter.
- Mount: `src/langbot/pkg/api/mcp/mount.py` — an ASGI dispatcher fronting Quart,
  authenticating `/mcp` requests, running the streamable-HTTP session manager.
- Smoke test: `tests/manual/mcp_smoke.py`.

> When you add, remove, or change an ApplicationAPI operation that should be
> agent-accessible, update the explicit MCP exposure table and this skill. The
> MCP tool surface and the API must stay aligned (see `AGENTS.md`).

## Pitfalls

- `/mcp` is the **server** LangBot exposes. The `/api/v1/mcp` routes are the
  **client** side (managing external MCP servers LangBot connects to). Don't
  confuse them.
- A `401` means the key is wrong, missing, revoked, expired, or (for the global
  key) `api.global_api_key` is empty or the instance is not an OSS singleton.
- A `403` means the key is valid but lacks the permission required by the tool.
- The global key is plaintext in config.yaml — only enable it on trusted/internal
  deployments and serve over HTTPS.

## Chat activity notices

Chat (pipeline) `output.misc` accepts `activity-enabled` and `activity-show-source`
(both default false), plus `activity-knowledge` and `activity-tool` (both default true).
Category switches only control notices, not execution. Enabled pipelines
send sequential notices before every Host retrieval/tool execution, including
repeated calls. `knowledge-retrieval-hint` supports `{name}`; `tool-call-hint`
retains `{tools}`. Blank text inherits Workspace language. While enabled, activity
notices replace legacy `track-function-calls` output to avoid duplicates. The UI
exposes the master switch and three conditional sub-switches; existing custom text remains supported.
Every tool call is shown, including AgenticRAG's `query_knowledge`. Its actual
Host retrieval emits a separate knowledge notice; listing emits only the tool notice.
Default notices start with 🛠️ for tools and 🔍 for knowledge retrieval. Source
display includes plugin, MCP, native, skill and platform origins. An explicit false
activity-enabled disables notices; old configurations without that key retain
legacy track-function-calls behavior. External Agent operations
that do not use Host APIs are not observable. Activity notices are available only on Chats. Standalone Agents and workflow Agent
steps do not send them; legacy `config.activity`, `graph.activity` and
`config.agent.activity` are ignored. Use explicit reply steps for workflow progress.
Debug execution traces remain available. With Feishu/Lark streaming enabled,
notices update the same card and the final answer replaces its progress content.

## Default message routes

`create_bot` without non-empty `event_bindings` adds two explicit message routes:
private chat (`chat_type eq person`) and group chat (`chat_type eq group` plus
`is_at_bot eq true`). Both use the Workspace's default Chat, or the first
available Chat. If none exists, first-bot setup creates one with the full
default config. Creating a Chat via `create_agent(kind="pipeline")` also uses
that full default config. Configure an authorized model before testing replies.

Explicit routes on create are preserved; `update_bot` never automatically
replaces manual routes, including an intentionally empty list. The WebUI message
template uses the same private/group conditions and preserves existing routes
when applied repeatedly. Unmentioned group messages do not enter the Chat.
An existing broad route can still match first; inspect route order and diagnostics
before changing a member's configuration.

## Event processors

Create a processor with `kind: "event_processor"` and basic information. Without
a component it supports no events. Discover installed components with
`get_processor_metadata`, then use `update_processor` with `component_ref` and
optional `parameters`. API callers may also supply these when creating an instance.
Bind an instance by updating the bot's `plugin_processors` array with
`{"processor_uuid": "<instance UUID>", "enabled": true}`. This replaces the full
subscription list; preserve bindings you want to keep. Do not add plugin processors
to `event_bindings`, which remains exclusive Agent/Chat routing.
Each enabled subscription independently receives the installed Runner's declared
events. Slow or failed subscribers do not prevent other subscribers or the primary
route from executing. Installation alone never activates a handler. Reusing an
instance shares its configuration and runtime state. Use a separate instance for
independent settings. Optional plugin behavior belongs in the Runner config schema.
`debug_agent` accepts the complete typed event in `payload.data` for this kind.
EventListener plugins are message lifecycle hooks on the bot and are enabled through `message_policy.plugins`; they fire for Chat, Agent and command routes alike (see above).

## Command processors

Read and update `command_settings` on the bot. `enabled` controls command matching; `prefixes` is an ordered list such as `["/", "!"]`. `builtin` maps system command names to `{enabled, permission}`. An enabled system command takes precedence over a plugin command of the same name. `plugin_permissions` maps `author/plugin/command` to `everyone` or `admins`. `denied_reply` is `silent` or `notice`. Grant bot administrator status in session monitoring, not in `command_settings`. `group_bypass_respond_rules` (bool) lets group members send a registered system, plugin or workflow command without @ or a wake-up prefix: such a message skips the group respond rules (@, prefix, regexp, random) only; access control, ignore rules, rate limit, content filter and command permissions still apply, and unregistered `/xxx` or ordinary messages are unaffected. New bots are created with `true`; a bot without the key behaves as `false`, and `update_bot` keeps the stored value when the key is omitted. Never put a command name or keyword into `message_policy.trigger.group-respond-rules.prefix` to let commands through: a matched prefix is removed from the message, so a workflow condition on the text breaks. After changing it, confirm with the dry-run that an unmentioned group `/help` is matched. Inspect available system commands with `GET /api/v1/platform/bots/_/builtin-commands`.

Telegram and Discord expose `spec.command_registration` in adapter metadata.
Set `command_settings.platform_commands` to `{"enabled": true, "selected": ["draw"]}`
alongside the bot prefixes and processor bindings. This replaces all platform commands,
including manually configured commands; disabling registration clears previously managed lists.
Save first, then call `sync_bot_platform_commands(bot_uuid)` (HTTP:
`POST /api/v1/bots/{uuid}/platform-commands/sync`, `resource.manage`). The bot must be running.
Read `platform_command_sync` and `platform_command_registration` from `get_bot` for
sync time, errors and per-command filtering reasons. Unchanged command lists skip
platform writes. Synchronization also runs on startup and plugin installation changes.
Telegram menu commands need `/` among the bot prefixes; Discord interactions bypass
prefix matching and reply through interaction followups. Only `message.received` is handled.

A command processor (`kind: "command_processor"`) is one configuration instance of a
plugin's Command components. Create it with `component_ref: "plugin:<author>/<name>"`
from `command_processors` in `get_processor_metadata`, plus optional `parameters`
keyed by command name; each command's values are validated against its manifest
`spec.config`. Plugins without `spec.config` get an empty configuration and work
unchanged. Create several instances of one plugin for different settings and bind
one per bot through `command_settings.processors` (`[{"processor_uuid", "enabled"}]`,
priority order). Bot-level commands only react to `message.received`; a message whose
first word after a bot prefix equals a registered command name is handled by that
command and skips plugin processors and the Chat or Agent. Only plugins enabled in
`message_policy.plugins` match; an enabled plugin without a command processor uses its
default command config, and a processor binding with `enabled: false` turns that
plugin's commands off. Commands use the policy of the route the message would otherwise
match (bot default when none), fire `*MessageReceived` and then `*CommandSent`, and can
call `context.reply()` because the entry Query is registered.

Every command execution, from a bot or from debugging, is recorded as a run of its
command processor: `list_processor_runs` lists them and `get_processor_run_events`
returns one `command.output` event per command reply (`text`, `image_url`,
`file_url` or `error`). To debug, call `debug_agent` with `payload.text` set to a
command line without the bot prefix, such as `"draw a cat"`; it runs once with admin
privilege, never replies on a platform, and returns `outputs`, `status` and `run_id`.

`list_processor_runs` includes `created_at_ms`, `started_at_ms`, and
`finished_at_ms`: Host lifecycle times in epoch milliseconds. Use the start and finish times for elapsed processing time; select a run and call `get_processor_run_events` for its
logs and action results. These times are not internal plugin profiling data.

## Unified execution monitoring

Message record reads can renew temporary OneBot image URLs through the connected
bot without downloading images. Persisted payloads reference a shared URL catalog;
renewal overwrites its current URL so existing references read the new address. Explicitly identified
NapCat connections reuse rkeys until their returned TTL expires (appid 1406 uses
type 10; appid 1407 uses type 20). Other OneBot implementations use standard
`get_msg` at most once per URL per 30 minutes when original message and image identities
are available. Disconnected peers, missing origins, or unsupported APIs leave the
stored URL unchanged; returned URLs are not permanent archival links.

Use `get_inflight_executions` for a bounded current-workspace snapshot of active
and recently started executions, including `progress_event`. Progress is a
reported stage, not an estimated completion percentage. The UI uses the shared
`GET /api/v1/monitoring/in-flight/stream` SSE feed instead of polling per viewer.

Use `get_monitoring_executions` for the execution list and
its legacy `pipeline_ids` parameter to filter any processor kind (Agent,
Chat or event processor); the summary uses the same processor scope. Use
`get_monitoring_execution_detail` with `source=auto` to resolve a run,
message or event identifier outside the current list page. The detail exposes
`inputs`, `outputs` (generated content), `deliveries` (recorded platform sends),
`events`, `llm_calls`, `tool_calls`, `errors`, `related`, and `conversation` in
`pages`. Follow each section's `has_more` and `next_offset` independently.
Start with `section=overview` to load only inputs, outputs, deliveries and errors.
Request `conversation`, `related`, calls and events separately when needed;
omitting `section` retains the complete trace response for existing consumers.
Conversation history supplies context; historical messages without explicit
links must not be asserted to belong to the selected execution. Events without
a processor run use `source=event`. All lookups remain Workspace-scoped.

Monitoring record filters, except for `kind="sessions"`, accept `mode` (`all`, `real`, `debug`) and
`execution_statuses` (normalized execution statuses). These select the owning
execution, not the individual model/tool call outcome. Calls without a recorded
execution link are excluded when an execution filter is active.

Session lists support `bot_ids`, `pipeline_ids`, `start_time`, `end_time`,
`user_query`, `launcher_id`, `is_active`, and pagination. For execution status or real/debug
filters, use `get_monitoring_executions`; HTTP `/monitoring/sessions` rejects
them. In HTTP `/monitoring/data`, `sessions` and `totalCount.sessions` use only
bot/Chat/time filters; execution filters apply to the other records.

### Workspace message language

`get_workspace_message_language` reads the current Workspace's backend language
(`workspace.view`). `set_workspace_message_language(language)` requires
`workspace.update`; supported values are `en_US`, `zh_Hans`, `zh_Hant`, `ja_JP`,
`es_ES`, `ru_RU`, `th_TH`, `vi_VN`. HTTP equivalents are GET/PUT
`/api/v1/workspaces/current/language` (PUT body: `{"language":"ja_JP"}`).
The API key's Workspace remains authoritative. The setting controls new backend
messages and default bot notices, independently of personal UI language.
Message policy `output.misc` hint fields (and the Chat AI-specific hints) override defaults; empty values inherit this
setting. Existing custom text and historical logs are not rewritten.

### Workspace default LLM model

`get_starred_model` reads the Workspace-wide favorite. `set_starred_model`
requires `provider_secret.manage` and replaces the single starred model; pass
`null` to clear it. The model must belong to the current Workspace.
`get_default_model` resolves the favorite first, then the Space wizard chat
recommendation only when LangBot Models is enabled and the Workspace owner is
bound to a LangBot Account. It returns a nullable `uuid`.
New processor LLM selector defaults use this preference; existing configurations
are not rewritten. Embedding and rerank models are not eligible.

### Reset a bot session context

Use `reset_session_context(bot_id, session_id)` only when a user asks to start a session afresh. It requires `resource.manage`, preserves monitoring records, and refuses sessions with active tasks. It clears conversation runner state and excludes earlier transcript entries from subsequent model context. Files and long-term memory are not removed.

## Cloud plan platform restrictions

Bot creation and enabling use the same Workspace entitlement policy as HTTP. A disabled platform is rejected even through MCP or plugin calls; do not retry using an Omni or legacy alias to bypass the restriction. The Workspace-scoped HTTP adapter catalog omits disabled platforms.

## LLM request diagnostics

`get_monitoring_records(kind="llm_calls")` includes nullable `details` on each call.
Read `details.timing`, `details.usage`, and `details.error` to distinguish provider
latency, retry waits, cached/reasoning tokens, and failures. Timing values are
milliseconds since invocation start; `first_event_ms` includes reasoning/control
frames, while `first_content_ms` measures the first upstream content delta.
`first_visible_chunk_ms` may contain displayed reasoning, not just answer text.
Old records have no details. Do not equate total duration with provider TTFT.
See `dev-docs/LLM_REQUEST_POLICY.md` for policy precedence and gateway header behavior.

`get_llm_model` also exposes optional `reasoning_capabilities.budget_tokens`
min/max bounds. Numeric thinking budgets use `reasoning_config.budget_tokens`
with level `enabled`; do not combine budgets with effort levels or native thinking
arguments. Existing Runner reasoning overrides take precedence. Prompt caching
is opt-in through model/call `extra_args.prompt_caching`; use provider-specific
modes documented in `dev-docs/LLM_REQUEST_POLICY.md`. Cache keys are routing hints,
not evidence of hits; read the actual usage counters. `preparation_ms` measures
request construction and `preparation_cache_hits` counts retry preparation reuse.
`transport_setup_ms` measures managed pool acquisition, including first-use TLS
initialization; it is not network TTFT. See `dev-docs/LLM_LATENCY_BENCHMARK.md` for
controlled request-layer measurements and their scope.


## Caller-owned Artifacts

`create_artifact(filename, content_base64, mime_type, ttl_seconds)` uploads at most
10 MiB and returns an opaque ID and metadata. Use `get_artifact(artifact_id)` to
inspect it. Prefer `read_artifact_content(artifact_id, mode, offset, max_chars,
page_start, page_end)` for model consumption: it returns bounded text or native
MCP image/PDF content. Continue using the returned text/page offsets when a result
is truncated. PDF text excludes visual content; `native` needs a supporting model,
and `pages` currently reports unsupported. `read_artifact(artifact_id, max_bytes)`
returns base64 for raw file transfer. Use authenticated HTTP downloads for users.
See [Artifact API](../../../docs/en/develop/artifacts.mdx) for limits and modes.

Reads require `resource.view`; writes require `resource.manage`. The authenticated
account or API key must own the asset in the current Workspace. An ID is not an
access grant. Plugin/run references are not accepted by this account API, and
Account-owned files do not become accessible through plugin grants or default
model tools. The installation-owned plugin operation boundary is described below.
Runner attachment tools use their existing run-scoped grant and
Host-only input references; an account upload can be passed to Agent debug with
`artifact_ids` after ownership validation. The management assistant does not
accept attachments in this phase.

Temporary files expire after 24 hours by default (`ttl_seconds`: 1 to 604800).
`retain_artifact` adds a persistent pin without broadening access.
`release_artifact` removes the caller pin and restores a 24-hour grace period;
repeating release does not extend it. `delete_artifact` refuses pinned files;
release first when deletion is authorized. Expired references cannot be revived.
Never treat a denied reference as permission to use a storage key or run handle.

Run outputs use a separate ExecutionAPI path: `langbot_export_box_files` registers
temporary Artifacts and `langbot_read_run_file` reads an exported UUID handle as
bounded structured content. Runner code explicitly calls `ctx.commit_run_files`
under the producer policy below; export, read and reply do not commit, and commit
is not a default model tool. The authorized recipient can use the account
Artifact APIs with `artifact_id` after the run ends or Core restarts. Another
account, key or run gains no access. The `file_id` remains local to its live run.
Commit retries preserve a recipient's later release.
Finalization attempts bounded expiry cleanup of uncommitted outputs; crashes,
cleanup failures and timeouts fall back to their original 24-hour expiry.
Use the [Runner API](../../../docs/en/plugin/dev/apis/agent-run.mdx#box-and-attachments)
for batch acceptance, warning and delivery semantics. No run-file HTTP endpoint
is provided.


### Publish producer outputs to the current caller

Use `set_artifact_publication(producer_type, producer_id, enabled=true)` only
when asked to retain that producer's generated files for the authenticated caller.
`producer_type` is `agent`, `pipeline` or `event_processor`. The server chooses
this named account or API key as recipient; never pass a recipient ID in config
or tool arguments. Existing policies can only be changed by their recipient.
`get_artifact_publication` reads the caller-owned policy;
`disable_artifact_publication` revokes future commits, including frozen old run
grants. Creating or copying a producer does not authorize publication. Agent debug
and IM runs follow the same explicit policy. These operations are unavailable to
plugins and default model tools.

Setting or disabling a policy requires both `resource.view` and `resource.manage`.
The recipient needs the `artifact_id` returned by commit for subsequent management;
there is no listing tool. Runner implementations must include it in their result.

## Fixed-version Skill resources

Use `create_skill_resource_artifact(skill_name, revision, path, ttl_seconds=86400)`
to register one immutable database-backed Skill package file without Box or an
upload. Both `resource.view` and `resource.manage` are required. Then use the
existing Artifact metadata, raw-read or structured-read tools. IDs remain private
to the creator; retain does not share access, and release/GC does not delete the
Skill package. Filesystem-only sources are unsupported. See
`docs/en/develop/artifacts.mdx` and `dev-docs/architecture/artifacts.md` for bounds
and run-consumer authorization. Do not claim that byte transfer proves a model
understands an image or PDF.

## LangRAG document edits

Use `list_knowledge_bases` and `list_knowledge_files(kb_uuid)` to identify a completed file.
Use its `uuid` as `file_id`. For a new document, check for a matching file before calling
`create_knowledge_document(kb_uuid, name, markdown)`.

Read `get_knowledge_document(kb_uuid, file_id)` immediately before editing. Show the proposed
wording and obtain authorization. Pass the returned `version` as `expected_version` to
`edit_knowledge_document(kb_uuid, file_id, expected_version, old_text, new_text)`. Copy a unique
passage exactly, including any whitespace. If the version changed or the match is ambiguous,
read again and revise the proposal. Verify the returned version. A truncated preview or a search
hit cannot establish the entire document. Legacy knowledge bases do not support these edits.

For comparisons use `list_knowledge_document_versions(kb_uuid, file_id)` and
`get_knowledge_document_version(kb_uuid, file_id, version)`. Historical text is read-only.

## Artifact knowledge-file imports

`add_knowledge_file_artifact(kb_uuid, artifact_id, convert_to_markdown=True)` indexes
an authorized account-owned Artifact and returns the existing ingestion task ID.
Use `convert_to_markdown=false` for a PDF or DOCX in an editable LangRAG base
to keep its original and index it without creating an editable copy at import.
The call creates a knowledge-file reference without reuploading bytes. Skill
sources and run-owned files are not accepted by this path. Deleting the knowledge
file/base releases its own holder only; another holder still protects the bytes.
MCP retains account/API-key authorization and does not impersonate a plugin.

Plugins have separate installation-owned access through explicitly granted
Workspace `artifact.create/get/read/read_content/retain/release/delete` operations.
Do not use account MCP tools as a fallback for a denied plugin call. Publication
and Skill-source operations remain account-only; `artifact.*` is not a valid
plugin wildcard because it includes those excluded operations. See the localized
Workspace API documentation for the 256 KiB RPC envelope and compatibility rules.

Use `list_message_upgrade_checks` to inspect pending message-policy upgrades and
`list_bot_event_route_statuses` for per-route 24-hour counts. Upgrade actions
and acknowledgments are administrator decisions: under `/api/v1/platform/bots/_/upgrade-checks`, GET lists items and reports; POST `action` with `{id,action}`, `confirm` with `{id}`, or `confirm-all` without a body. MCP exposes only the read operation. In execution monitoring, filter `handling` by `ai`, `command`, `plugin` or `policy`; inspect `policy_layer`, `policy_item`, `command_kind`, `command_name`, `command_denied` and `hook`. Reply formatting actions appear in input event `metadata.policy_events`.

### Workflow progress

Activity notices are available only on Chats (`output.misc`). Workflow Agent nodes do not emit activity notices. Legacy `graph.activity` and `node.config.agent.activity` fields are ignored. Use explicit reply steps when the workflow should report progress; inspect execution records for internal tool and knowledge-search details. When a workflow calls a Chat, that Chat uses its own activity settings.
