# Plugin-handled message monitoring

Status: implemented (LANG-320). Owner code: `pkg/pipeline/monitoring_helper.py`, `pkg/plugin/handler.py`.

## Problem

An EventListener can take a message over with `prevent_default()` and answer through
`ctx.reply`, `self.plugin.send_message` and `self.plugin.invoke_llm`. Before this change the
user message was recorded with the pipeline Runner as `runner_name` although no run happened,
plugin replies and send failures were not recorded, and plugin-level LLM calls crashed the
monitoring writer (`'Query' object has no attribute 'launcher_type'`).

## Contract

`monitoring_messages.handled_by` (migration `0045_monitoring_handled_by`, nullable, indexed):

| Value | Meaning |
| --- | --- |
| `runner:<runner_id>` | The pipeline handed the message to its Runner. |
| `plugin:<author>/<name>` | That plugin prevented the default processing. |
| `plugin:unknown` | A plugin prevented it, but the Runtime could not say which. |
| `filtered:<StageName>` | A pipeline rule stage dropped the message (LANG-342), see below. |
| `NULL` | Legacy rows, or messages that stopped without a recorded reason. |

Rule-stage drops (`FILTER_STAGES` in `monitoring_helper.py`): `BanSessionCheckStage` (access
control), `GroupRespondRuleCheckStage` (group respond rules), `PreContentFilterStage` (ignore
rules, sensitive words), `PostContentFilterStage` (output filter) and `RequireRateLimitOccupancy`
(rate limit). When one of them returns `INTERRUPT`, `RuntimePipeline._execute_from_stage` logs the
stage and, unless a handler is already recorded, marks `filtered:<StageName>`. `finish_query()`
writes it and clears `runner_name`. The WebUI shows it as a "stopped by pipeline · <rule>" badge
on execution rows and details.

Writers:

- `mark_handled_by()` / `mark_plugin_handled()` keep the value in the Query variable
  `_monitoring_handled_by`. `MonitoringHelper.finish_query()` writes it to the user message.
  For plugin handlers it also clears `runner_name`.
- `REPLY_MESSAGE` records each `ctx.reply` as an `assistant` row whose parent is the user message.
  A failure records the row as `error` plus a `PluginReplyError`, then re-raises unchanged.
- `SEND_MESSAGE` records an `assistant` row in session `<target_type>_<target_id>`. A failure
  records `PluginSendError`. With a resolvable origin the row is linked to the triggering message.
- Plugin-level `INVOKE_LLM` / `INVOKE_LLM_STREAM` run on a Host-built Query labelled with the
  plugin (`_monitoring_plugin`). With a resolvable origin, `attribute_to_origin()` copies only the
  monitoring identity (bot, pipeline, session, message id) and never pipeline config or resources.
  `details.plugin` names the caller.

Monitoring writes never change delivery: recording errors are logged and swallowed.

## Attribution sources and compatibility

- **Who prevented default**: the Plugin Runtime adds a `prevent_default` entry to
  `response_sources` for the first plugin that sets the flag. Older Runtimes do not, so a
  single emitted plugin is attributed and anything else is `plugin:unknown`. Reply-source
  attribution ignores the new kind.
- **Origin of plugin actions**: Execution inputs are `extra='forbid'`, so a new payload field
  must never reach a Host that does not declare it. The Host opts in per event by adding
  `origin_attribution: true` to the emitted EventContext (`PluginRuntimeConnector.emit_event`).
  Only then does the SDK worker relay `origin_query_uuid` on plugin-level `invoke_llm`,
  `invoke_llm_stream` and `send_message`, and only while the handler runs.
  `ExecutionModelInput` / `ExecutionSendInput` accept the optional field. The Host resolves it
  with `_resolve_query`, i.e. only live Queries in the caller's own Workspace generation.
  It is used for attribution only, never for authorization.

## Webhook deliveries, proactive sends and command replies (LANG-902)

Owner code: `pkg/plugin/connector.py` (`_record_webhook_delivery`), `pkg/plugin/webhook_ingress.py`,
`pkg/message_policy/runtime.py` (`send_command_reply`), `MonitoringHelper.record_command_reply`.

- **Webhook deliveries.** Every public request that resolves to an installation of the Workspace
  (including disabled plugins, timeouts and handler failures) becomes one `event_log` row:
  `event_type='plugin.webhook.received'`, `source='plugin_webhook'`, `event_id='webhook:<uuid>'`,
  `subject_id='<author>/<name>'`. `metadata_json` holds `status` (`completed` when the caller got
  < 400, else `failed`), `handled_by='plugin:<author>/<name>'`, `webhook_name`, `method`, `path`,
  `response_status` (what LangBot returned), `error_code`, `reason`, `duration_ms`, byte counts and a
  one-route `routes` entry with `target_type='plugin'`, so the existing event branch lists it with
  `handling='plugin'`. `input_json` is `webhook_request_preview()`: allowlisted headers only (no
  header containing auth/token/secret/signature/key/cookie), query parameter names with masked
  values, and text bodies truncated to 4 KB. Unknown installations, `413` and `429` are not stored
  (a flood must not become writes); they get a warning log throttled to one per minute per key.
  The SDK runtime adds `error_detail` (`<Exception>: <message>`, 500 chars) to
  `webhook_handler_failed`; Core keeps it in `reason` and never returns it to the caller. Older
  runtimes omit it and older Cores ignore it.
- **Sends during a webhook.** The SDK sends no webhook identity with `send_message`. While a
  delivery runs, `WebhookDeliveryTracker` holds its id per installation; a send without an origin
  Query is parented (`parent_message_id`) to the delivery only when exactly one is in flight for
  that installation. Concurrent or background sends stay unattributed.
- **Proactive sends.** A plugin `assistant` row with no parent is listed as its own execution
  (`proactive_send: true`); the pipeline branch otherwise still excludes assistant rows.
- **Command replies.** `send_command_reply` records each reply (system, plugin, workflow commands,
  permission notices, `CommandSent` interceptions) as an `assistant` row with `handled_by`
  `command:<name>` (or the intercepting plugin), `parent_message_id` = the ingress `event_id` from
  the trace and, for command processors, the command `run_id`. The event detail's deliveries include
  rows parented to the event, and such rows no longer hide their event from the list.
- **Logs.** One `Plugin webhook delivery=...` line per delivery (info, warning when failed) and one
  `Plugin send plugin=... target=... origin=... result=...` line per plugin `send_message`; neither
  contains bodies or header values.
- **Read API.** Workspace operation `plugin.webhooks.deliveries` (read, exposure `assistant`, HTTP
  `GET /api/v1/plugins/<author>/<name>/webhooks/deliveries`, MCP `list_plugin_webhook_deliveries`)
  returns recent deliveries with their sends and 24-hour per-webhook totals. Not exposed to plugins.
