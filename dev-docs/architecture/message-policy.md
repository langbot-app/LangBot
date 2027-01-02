# Bot message policy and message lifecycle

Status: implemented on `feat/message-policy` (PR #2966). User docs: `docs/*/usage/platforms/readme.mdx` (bots), `docs/*/plugin/dev/apis/pipeline-events.mdx` (message lifecycle events).

The settings around the AI (trigger, safety, general output) and plugin enablement used to live inside each pipeline, so they did nothing for bots routed to an Agent or for bot-level commands. They now live on the bot and run through one policy runtime that Chat, Agent and command delivery all call. The pipeline is called **Chat** in user-facing text; identifiers keep `pipeline` (table names, HTTP paths, MCP tool names, SDK names, `target_type: "pipeline"`, the `messaging` processor value).

## Storage

- `bots.message_policy` (JSON) uses the old pipeline key names: `trigger` (`group-respond-rules`, `access-control`, `ignore-rules`, `message-aggregation`, `misc.combine-quote-message`), `safety` (`content-filter`, `rate-limit`), `output` (`long-text-processing`, `force-delay`, `misc.*` general items) and `plugins` (`{enable_all, plugins: [{author, name}]}`). Schema, defaults and validation: `pkg/message_policy/schema.py`.
- Each `event_bindings[]` item may carry `policy`, a partial override merged over the bot policy (`resolve_policy`). Only `message.received` uses it.
- Saving a bot: an omitted route `policy` (or `policy.plugins`) keeps the stored value; explicit `null` removes it (`retain_plugin_selection`). Old WebUI/clients therefore cannot wipe migrated overrides.
- Added switches with no old equivalent: `trigger.group-respond-rules.enabled`, `safety.rate-limit.enabled`. `neutral_policy()` (admit everything, change nothing) depends on them.
- Chat configs keep the AI-specific output (`remove-think`, activity visualization switches and hints, legacy `track-function-calls`, tool-call / runner hints, the Cloud `daily-message-quota-exceeded` hint) and lose the moved keys. Old clients posting `trigger` / `safety` / moved `output` keys to the pipeline API are accepted; the keys are dropped (`split_legacy_config`). One conversion function serves the migration, legacy import and the pipeline API.

## Runtime

Chat Runner failures follow `output.misc.exception-handling`. `show-error` returns the first line of the actual error with credentials and endpoint URLs redacted; `hide` sends no reply. Both previously sent a fixed hint. The default `show-hint` behaviour is unchanged. A hidden reply does not suppress the failure reason or execution timeline in monitoring.

- `MessagePolicyManager` (`ap.message_policy_mgr`) compiles a `MessagePolicyRuntime` per (Workspace, bot, route id) and caches it until the bot entity changes (`invalidate_bot`). Long text, content filter and rate limit build internal state at compile time, which is why a runtime is compiled instead of only rewriting `query.pipeline_config`. The rate limiter is shared by the application; its counters are keyed per session.
- `bind_query` attaches the runtime to the entry Query and overlays the effective policy onto `query.pipeline_config` under the old keys (`overlay_policy`) so legacy plugins reading those keys keep working. The route id travels in `query.variables['_message_route_id']`; when it is missing the first route of that bot pointing at the same pipeline supplies the override.
- Call sites:
  - **Chat**: the original stages (`GroupRespondRuleCheckStage`, `BanSessionCheckStage`, content filters, rate limit, long text, `ResponseBackStage`) stay in place and order and delegate to the runtime. The pipeline command stage was removed.
  - **Commands** (`RuntimeBot._try_handle_plugin_command`, `_run_workflow_command`): both go through `RuntimeBot._admit_command`, which calls `admit(skip_group_rules=...)` before execution; `send_command_reply()` for output. `skip_group_rules` comes from `command.permissions.commands_bypass_group_rules(command_settings)` (`group_bypass_respond_rules`; missing = off, new bots are created with `true`), which `bot.routes.preview` also uses. It skips only the group respond rules; access control, ignore rules, rate limit, content filter and command permissions still apply. Route traces recorded while such a command runs carry `group_rules: "bypassed_by_command"`.
  - **Agent**: `admit()` before dispatch; `ReplyStreamSession` and the `event_reply` platform tool apply the outbound side. Non-streaming: outbound filter, long text, delay, @sender, quote. Streaming: delay, @sender, quote only. Proactive `send_message` is not affected.
  - **Workflow**: `RuntimeBot._admit_normal_message` shares admission and the normal-message hook with Agent dispatch. Admission lasts until the workflow finishes. The `reply_message` node emits `NormalMessageResponded` first, as the Agent path does, so plugins can rewrite or suppress the reply, then prepares the chain under the effective route policy and delivers it. The `send_message` node targets another conversation and bypasses the reply policy.
  - **Plugin processors** (bot subscriptions) skip inbound interception; their replies use the same outbound side.
  - **Debug chat** uses `neutral_runtime()`.
- Drops are recorded with `failure_code: "message_policy"` and a reason such as `route:r1: safety.rate-limit` (`drop_reason`); monitoring shows them as ignored with the reason, and the route dry-run (`POST /api/v1/platform/bots/<uuid>/event-routes/dry-run`) previews them.
- Route filter fields have one source of truth, `RuntimeBot.route_filter_fields(event_pattern)` in `platform/botmgr.py`: the SDK event model fields of the events the pattern matches (union for `*` / `group.*`) plus the virtual fields `_augment_event_data` adds (`ROUTE_VIRTUAL_FIELDS`: `message_text`, `message_element_types`, `is_at_bot`, `chat_type`). `unknown_filter_fields` checks the first part of each filter path. `bot.create` / `bot.update` / `bot.routes.bind` reject an unknown field unless the stored route with that id has identical filters (legacy data stays writable). The dry-run builds `message_chain` from `message_text` before augmenting, evaluates with `strict_fields=True` and reports `failure_code: "unknown_filter_field"`; runtime routing is unchanged (an unknown field never matches an `eq`). `operation_docs.ROUTE_FILTER_GUIDE` documents the fields and operators; `tests/unit_tests/api/test_route_filter_docs.py` keeps it in step.

## Access control and topic sessions

`check_access` compares `group_<id>` / `person_<id>` with the launcher id. Telegram forum topics, private-chat topics, and linked channel comment threads (`topic_thread_id` in `src/langbot/pkg/platform/telegram_topics.py`) keep `{chat_id}#{message_thread_id}` as that id so replies and per-topic context stay in the thread. A reply in an ordinary supergroup also carries `message_thread_id` (the root message of the reply thread) but is not a topic or identifiable channel comment, so it stays on the group session and is not sent with `message_thread_id`.

A rule for the bare chat id matches the chat and every `#<thread>` sub-session of it when the suffix is a positive ASCII integer. A rule that includes `#<thread>` matches only that thread. Custom session ids that merely contain `#` (for example HTTP Bot `tenant#orders`) are not expanded. A policy is one mode, so both entries are the same kind of hit: whitelist allows on any match, blacklist blocks on any match. Listing a topic next to its chat does not exempt that topic from a blacklist or exclude other topics from a whitelist.

`group_*` and `person_*` are unchanged. `*_<id>` still matches that sender in any chat, and also a launcher whose id or topic base id is `<id>`. It does not treat the thread id as an identity. Lark thread launcher ids use `{group_id}_{thread_id}` and are not expanded. Rate-limit keys still use the full launcher id. The session monitor still stores per-topic ids; `sessionGroupId` returns null for a whole-group id that contains `#`.

## Message lifecycle (`message.received`)

```text
RuntimeBot._begin_message
  select route (compute only)
  QueryPool.add_query(enqueue=False)          one Query per message, registered in the pool
  message_policy_mgr.bind_query
  platform notifications (MessageReceived, observe only)
  *MessageReceived                            prevent_default ends the message
  permitted system or plugin command?  admit → *CommandSent → execute → outbound
  else             admit → Chat stage chain | Agent → outbound
```

- `*MessageReceived` fires once, at the bot entry, before group response rules, including for messages a route rule discards and for every raw message when aggregation is on. Queries that enter a pipeline directly (`pipeline.run`, adapter-enqueued queries) fire it in the pipeline fallback; `_message_received_dispatched` prevents a second dispatch.
- When aggregation is enabled inside a tenant transaction, the message joins its debounce window only after commit. A rollback releases that message's query and telemetry handoff. Earlier committed messages keep their timer. An explicit drain includes resolved admissions and leaves open transactions pending.
- Commands match "prefix + registered command name" before route rules, use the policy of the route the message would otherwise match (bot default when none), and do not aggregate. In groups the policy's group respond rules are skipped when `command_settings.group_bypass_respond_rules` is on; unregistered `/xxx` still meets them. Hooks and commands share the entry Query, so `reply()`, `get_bot_uuid()` and query variables work.
- A Command with `spec.runner` enters the effective list only for a Chat or Agent route selecting the available Runner with the same plugin owner and local name. Resolve once per command lookup in the current Workspace. Filter before name precedence so inactive components cannot shadow another plugin. Preview uses the same selected route. A route-free legacy pipeline call cannot invoke scoped handlers. Platform menu sync has no message route and omits them.
- Enabled system names and aliases take precedence over plugin names. Permission is checked against the sender (`person_<id>`), including in groups. A silent denial ends the primary route without a reply; processor subscriptions still receive the event. Notice mode replies without executing the command. `/help` uses the same winner and permission checks.
- `*NormalMessageReceived` and `NormalMessageResponded` run in the Chat stage chain as before and around Agent dispatch. `PromptPreProcessing` is Chat-only. On streaming replies `NormalMessageResponded` is a notification only.
- Platform notifications (`MessageDeleted`, `GroupMemberJoined`, ... via `_eba_event_to_plugin_event`) go to enabled plugins, observe only. Producing adapters: `dev-docs/event-based-agents/adapters/00-index.md`.

## Plugin enablement

- `message_policy.plugins` decides which plugins receive hooks and whose commands match (`enabled_plugins`). `None` means all. Order is the dispatch order.
- The Chat extension list only authorizes AI-callable tools. Exception: queries without a bot policy (debug chat, `pipeline.run`) bind the neutral policy and use the Chat's plugin list for hooks, as before.
- Command processors (`command_settings.processors`) only carry per-bot command configuration; the WebUI edits them as **Command settings** on a plugin's row in the bot's Plugins tab. An enabled plugin without a processor uses default config; a legacy processor bound with `enabled: false` still disables that plugin's commands. When plugins share a command name, the order of the effective plugin list (the same order hooks are dispatched in) decides the winner; with `enable_all` the Runtime's command list order applies. The WebUI keeps `plugins` sorted in list order when it writes a selection.
- `GET /api/v1/platform/bots/<uuid>/plugin-registrations[?route_id=&include_disabled=1]` / MCP `list_bot_plugin_registrations` return each plugin's commands, events and `event_processors` (hook → `messaging` / `agent` / `command`).

## Optional Runner session commands

For a private message, the selected Chat or Agent binding contributes the commands declared in its Runner manifest only for an explicitly configured sender. Bot plugin selection, command priority, permissions and admission still apply. Discovery and preview inspect declarations only. Help also queries the selected model's settings. Session controls are local to the matched route and never published as global platform commands.

One lookup resolves the selected Runner for both scoped Commands and session controls. Preview, help and execution apply the same priority and permission rules. Denial never promotes a lower-priority handler. The SDK rejects a plugin that declares the same session operation as a Command for the same Runner or with no Runner scope. If an older runtime supplies both, the session handler takes precedence for an eligible caller.

Ordinary Commands receive `ExecuteContext`. Session controls use `Runner.manage_session()` on the trusted binding. The SDK defines the setting keys. Help and validation intersect declared commands with the selected model's `describe` response. Provider-specific translations and readback stay in the Runner.

The host derives actor, bot, workspace and conversation from the same entry query or platform event as the next turn. It sends `RunnerContext.session_control` over the existing invocation transport with no tools and a conversation-only snapshot. The Runner validates access and returns a typed reply. The host persists a selection and its references in one transaction before replying. The ordinary turn reads that same conversation state. The host never interprets vendor thread IDs.

Opted-in bindings use exclusive admission per stable chat, workspace, bot, binding, Runner and thread in one host process. Overlapping inputs receive a busy reply. Steering remains available to other bindings. This is intended for a dedicated host and provides no distributed coordination across workers. Concurrent external clients must still be handled by each Runner.

## SDK and compatibility

- The SDK dispatches events in the order of the plugin list the host passes and skips plugins without a handler for the event; the runtime reports per-plugin event/command registrations.
- Core still pins the published `langbot-plugin`. On a runtime without the registrations action, the API returns `plugins: null` and the WebUI shows hooks as unknown; dispatch falls back to the old behavior. New plugin→host fields follow the host opt-in rule.

## Migrations

| Revision | Change | Downgrade |
| --- | --- | --- |
| `0057_bot_command_settings` | bot `command_settings` | drops column |
| `0058_platform_command_sync` | platform command menu sync state | drops columns |
| `0059_bot_message_policy` | moves trigger/safety/general output to `bots.message_policy`; existing bots get the neutral policy and each route pointing at a pipeline gets that pipeline's former settings as its override; moved keys backed up verbatim in `legacy_pipelines.message_policy_backup` | restores the backup into pipeline configs |
| `0060_bot_plugin_selection` | bot plugin selection = union of the routed pipelines' selections (any enable-all ⇒ enable-all); routes whose pipelines differed get route overrides; command-bound plugins join the selection | removes the selection |

New bots use the defaults a new pipeline had before (`default_policy()`), with all plugins enabled.

## Monitoring and upgrade checks

`message.received` ingress metadata links the selected `binding_id` to its outcome. System commands use `builtin:<name>` as `route_ref` and `builtin_command:<name>` as `handled_by`. Permission checks record `command_permission_denied`, `command_kind` and `denied_reply`; silent denial completes the ingress without forwarding the command. A hook that consumes a message is attributed to `plugin:<author>/<name>`. Policy decisions identify `policy_layer` (`bot` or `route`) and `policy_item`. In execution details, input event metadata contains `policy_events`: an output entry carries actions only (`long_text` with strategy, `delay` with ms, `at`, `quote`, `outbound_block`). Route status includes `counts_24h` with `ai`, `command`, `plugin` and `policy` counts from the ingress journal.

`GET /api/v1/platform/bots/_/upgrade-checks` requires `RESOURCE_VIEW`. `items` contain stable `id`, `code`, `params`, `actions` and `confirmed`. The possible codes are `command_prefix_changed`, `plugin_command_collision`, `command_admin_missing`, `command_plugin_enabled`, `equivalent_route_policies` and `chat_settings_moved`. `reports` records original prefixes, migrated routes and command plugin additions from workspace metadata. `POST` to `action` (`id`, `action`), `confirm` (`id`), or `confirm-all` below the same path requires `RESOURCE_MANAGE`. Each confirmation belongs to the authenticated workspace. For promotion, every message-matching route, including disabled rules, must retain its effective policy. A change to the command fallback appears as `changes_unrouted_commands`; a stale action returns 409 `policy_promotion_not_equivalent`. `uninstall_essential` queues the regular fenced `plugin.delete` task (plugin data kept) and returns its `task_id`.

## Known limitations

- `PromptPreProcessing` does not fire for Agents or Workflows. Manual workflow runs have no bot policy.
- `NormalMessageResponded` cannot rewrite streamed replies.
- Native streaming on Discord and Lark cannot render the @sender / quote of the first frame (`adapters/00-index.md`).
- The debug chat cannot preview long text, @sender and other outbound effects.
- The Cloud daily message quota is still enforced in the Chat stage chain only (unchanged from master).

### Workflow activity notices

Activity notices are configured only in Chat output settings. Standalone Agents and workflow Agent nodes do not emit them; legacy `config.activity`, `graph.activity` and `config.agent.activity` are ignored. Use explicit reply steps for workflow progress. A workflow calling a Chat uses that Chat’s own settings. Feishu/Lark streaming progress uses `reply_progress` to update the answer card instead of creating ordinary reply messages.

The existing HTTP workflow create/update/test and MCP tools carry the graph unchanged. Workspace `workflow.test` uses the same service. No new operation, permission, SDK proxy or CLI command is introduced; plugin/assistant/CLI clients retain their existing workflow exposure and can pass the graph settings through their adopted transports.
