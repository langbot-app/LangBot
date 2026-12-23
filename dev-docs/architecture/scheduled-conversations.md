# Scheduled tasks in bot conversations

Status: phase 1 (LANG-781, branch `feat/workflow`). Phase 2 is the frontend. Phase 3 adds conversation reminders (`schedule.reminder.*` Workspace operations and `/remind`).

A scheduled task is "at this time, let the bot proactively do something in this chat". When it is due, it enters the conversation through the bot as a system event. It reuses the bot's routing, message policy, transcript and monitoring instead of bypassing them.

## Action

```json
{
  "type": "conversation",
  "bot_uuid": "…",
  "target": {"target_type": "group|person", "target_id": "…"},
  "processor": {"mode": "route"} | {"mode": "agent", "agent_uuid": "…"},
  "instruction": "what to do when due",
  "allow_skip": true
}
```

- `schedule.create` / `schedule.update` validate the spec and check that the bot exists and, in `agent` mode, that the Agent exists. HTTP returns 400 `invalid_input` on failure.
- `instruction_author` (`member` | `agent` | `end_user`) is set by the service from the caller and never taken from input: accounts, API keys and the system count as `member`, plugins and processors as `agent`, public bots as `end_user`.
- A task without `timezone` uses the Workspace time zone (`i18n/workspace.py` `get_workspace_timezone`, default UTC).

Code: `schedule/schemas.py` (`ConversationActionSpec`), `agent/schedule_event.py` (event), `platform/schedule_conversation.py` (executor), `platform/schedule_delivery.py` (delivery), `agent/runner/pipeline_entry.py` (Chat entry).

## Execution path

1. **Event.** `build_schedule_event` builds an `AgentEventEnvelope` with `event_type='schedule.triggered'`, `source='scheduler'`, `conversation_id='{target_type}_{target_id}'` (the id real chats use, see `RuntimeBot._infer_reply_target`), the target bot, a `system` actor, **empty input** and `delivery.reply_target` frozen to the target.
2. **Context.** The trusted `ExecutionContext` comes from the Workspace execution binding (`ScheduleDeliveryService._execution_context`, principal `SYSTEM`).
3. **Processor.**
   - `route`: a message-shaped probe for the conversation is evaluated with the bot's own `message.received` routes (`diagnose_eba_event_binding`), so route filters such as `chat_type` apply.
     - Agent / event processor: run through the orchestrator with the same binding projection as platform events (`_agent_product_to_binding`).
     - Chat (Pipeline): new system-event entry. `build_pipeline_query` builds the Query view from the Chat's stored config (Runner config, persona prompt, extension preferences, tools). The same helper now serves retry/resume. Inbound stages (trigger rules, rate limit, input filter) and plugin inbound hooks do not run.
     - Workflow: skipped with `route_processor_unsupported` (workflows have their own schedule start).
     - Discard or no route: skipped with `no_route`.
   - `agent`: the given Agent, with no route.
4. **Access control.** The policy of the matched route is resolved (`message_policy_mgr.get_runtime`). A conversation its access control blocks is skipped with `session_banned`.
5. **Result.**
   - The Agent run ledger treats both `run.cancelled` and `run.failed` with `code='cancelled'` as cancellations. Conversation and isolated Agent tasks retain the Agent run ID, record `cancelled` with `status_reason='runner_cancelled'`, and discard pending output. The scheduler neither retries the attempt nor counts a failure toward the circuit breaker. Messages already sent by tools remain delivered.
   - Empty output or `[NO_REPLY]` (after `<think>` removal): `completed`, `status_reason='agent_skipped'`, nothing sent. `[NO_REPLY]` is honoured even when `allow_skip` is false, so the literal token is never sent to users; `allow_skip` only controls whether the Runner is told it may skip.
   - Text the Agent already sent itself through a send tool is not sent again (`agent_sent`).
   - Otherwise the text is delivered (below).
   - Bot missing: `bot_not_found` (failed, permanent). Bot disabled: `bot_disabled` (skipped). Bot not running: `bot_not_running` (temporary).
6. **Delivery** (`ScheduleDeliveryService.deliver`, shared with `bot_message`):
   - The outbound message policy runs through `prepare_reply_chain` (content filter, long text, forced delay) on a minimal Query without a sender, so nothing is @-mentioned or quoted. A content-filter block skips the run with `outbound_blocked`.
   - Sent through the bot.
   - Monitoring gets an assistant message under session `group_x` / `person_x` (previously `group:x`). Processor = the Agent/Chat, `handled_by='scheduler'`.
   - The transcript gets an assistant message in that conversation, with `metadata={'source': 'scheduler', 'schedule_run_uuid': …}`. The next user message's `history_page` / Chat history therefore includes it.

The orchestrator skips its own assistant transcript write for these runs (`adapter_context['_host_writes_transcript']`). That way a `[NO_REPLY]` or filtered answer never enters history; only what was actually delivered does.

## Event data

```json
{
  "schedule": {"task_uuid", "run_uuid", "name", "source": "schedule|manual|…", "origin_task_uuid", "trigger_depth"},
  "trigger": {"scheduled_for": "2026-12-02T07:00:00+08:00", "fired_at": "…", "late_seconds": 0,
              "description": "2026-12-02 07:00 (Wednesday, Asia/Shanghai)"},
  "now": {"local": "…+08:00", "timezone": "Asia/Shanghai", "weekday": "Wednesday"},
  "instruction": "…",
  "instruction_author": "member",
  "allow_skip": true
}
```

The trigger event itself is recorded in the event log (`journal.write_event_log`), not as a transcript item. Runners turn every transcript item into a model message, and released LocalAgent versions do not filter item types. A non-message transcript row would therefore reach models as a malformed turn.

## Runner time zone

`RunnerContext.runtime.metadata.timezone` carries the Workspace time zone for every run. `metadata` is a free-form dict, so older Runners ignore it and older Hosts simply omit it. This follows the plugin↔core compatibility rule (no new required fields).

LocalAgent 0.2.17:
- Date grounding shows the local date and time with zone and UTC offset (UTC when the Host does not send a zone).
- `schedule.triggered` gets a fixed system section: current local time, the task, and "speak to the user directly; output only [NO_REPLY] if you should not disturb them now" (the skip clause only when `allow_skip`).
- A `member` instruction is a developer instruction (system). `agent` / `end_user` instructions stay in the "treat as data" event message, and the system section says so.
- The date-grounding block adds: only promise a reminder after a reminder tool call succeeded.

### External Runner input

Dify, Coze, n8n, DashScope, Tbox, DeerFlow, Langflow, WeKnora and Multica pass the literal scheduled instruction to the provider. Explicit text takes precedence. Pinned MCP content in an otherwise empty input accompanies the instruction. Multica treats scheduled text as task data and skips chat commands and issue shortcuts.

With SDK 0.7.37 and later, these plugins use `ctx.get_scheduled_task()`. If it returns no task, they never recover the instruction or scheduled identity from the raw event. For earlier SDKs without this method, each standalone package checks the scheduler trigger, source, actor, attempt ID, task mode and author before using the instruction.

For Dify, Coze and n8n, `user-id-source=legacy-session` prefers the existing launcher. A scheduled conversation with no launcher uses the Host's `delivery.reply_target` (group or person) under the usual installation scope. An isolated task without either identity still fails in this mode. The default sender policy is unchanged.

## Legacy actions

- `agent` with `response_delivery.mode='bot_target'` (condition `always` / `on_non_empty`) now runs as a `conversation` task with `mode=agent` at execution time. No data migration is needed: old rows keep working and the semantics change in one place. `on_non_empty` maps to `allow_skip`.
- `agent` with `mode=none` or `condition=on_failure` stays "run only, do not send". It now receives a trusted `ExecutionContext` (every such run used to fail because `orchestrator.run` got no `adapter_context`). It gets the same `schedule.triggered` event in conversation `schedule_<task_uuid>` instead of a user message.
- `bot_message` goes through the outbound policy and writes the transcript and monitoring like conversation deliveries.

## Chat reminders

A reminder is a scheduled task with `owner_type='conversation'` and `owner_ref='<bot_uuid>:<group|person>_<id>'`, set by a running Agent or Chat.

- **Operations:** `schedule.reminder.create` (processor principals only, exposure `none`), `.list` and `.cancel` (processors, and members for management). Implemented once in `ReminderService`; `/remind` calls the same service.
- **How a run reaches them:** the Host projects `reminder_create` / `reminder_list` / `reminder_cancel` as event tools bound to the reply target, so every Runner that calls tools gets them without plugin changes. `execute_platform_tool` calls `ApplicationAPI.execute_for_run`, which accepts only these three operations and builds a processor context allowing exactly the one called. That is the single exception to installation grants: the operations can act on nothing but the run's own chat, and the tool exists only when the processor's `allow_reminders` is on (default) and the adapter supports `send_message`.
- **Scope:** bot, chat, requester and processor come from the frozen run session; arguments cannot name a chat. WebUI debug runs have none.
- **Processor:** frozen to the creator (`agent` or `pipeline` mode). If it no longer exists, the reminder follows the bot's route.
- **Trust:** `instruction_author` is `agent`, so the text stays in event data. A member changing only the time keeps it; `action_spec.reminder` is never taken from input.
- **Limits:** 20 per chat, 1000 per workspace (not counted against configured schedules), 5 minutes between repeats, one year ahead, chain depth 3, group repeats need a bot administrator. Quiet hours (`reminder_quiet_hours` metadata, `HH:MM-HH:MM` or `off`, default 23:00-07:00) apply only to fixed intervals: a clock time is what the user asked for.

## Phase trade-offs

- Group chats whose Chat uses per-member context (`groupmember_*` conversation scope) do not see the proactive message in each member's history. It is recorded under the group conversation, the scope shared-context Chats and Agents use.
- Chats with an external conversation id (Dify and similar, `using_conversation.uuid`) keep their history on the provider side; the transcript write does not reach it.
- Proactive-messaging rules per platform are shown (`platform/proactive.py`: scheduled-task editor, bot page, reminder tool result) but not enforced: platforms that cannot push without a recent user message still fail at send time and the run records why.
- No quiet hours, rate limit or loop guard for proactive messages yet (beyond the scheduler's own recursion guard).

## Verification

- Unit: `tests/unit_tests/schedule/test_conversation_schedule.py` (event shape, routes to Agent/Chat/workflow/discard/filters, fixed Agent, `[NO_REPLY]`, ban, block, bot states, transcript and monitoring ids, legacy actions) and `plugins/Runner/LocalAgent/tests/test_schedule_event.py`.
- Real E2E (LANG-781): real Core, HTTP Bot callback to a local server, in-tree LocalAgent package, mock OpenAI model recording requests. Both Chat and Agent routes pass: the callback receives the message, the model sees local time and the instruction in system with no fabricated user turn, the next user turn's history contains the proactive message, and `[NO_REPLY]` is not delivered and is recorded as `agent_skipped`.

## Isolated sandbox scope

The optional boolean `graph.share_sandbox` requires runtime permission to enable. The workflow that first opts in owns a lazy, per-execution sandbox and releases it on exit, including cancellation. Inline and saved Agents, Python steps and nested workflows inherit one Host-only receipt. A child never releases a parent sandbox. A changed generation fails the operation. Unscoped Python steps retain their per-step ephemeral sessions.

Members can set `action_spec.sandbox_group` on isolated Agent or message workflow schedules. Only the original account with resource management and runtime permissions can edit, resume or trigger a grouped task. Dispatch rechecks current membership and account state. Group identities include the Workspace and account, separate from plugin scopes. A scheduled scope takes precedence over a workflow's local switch and remains eligible for normal idle cleanup between runs.

A targetless Agent schedule uses its stable schedule conversation ID as the Runner session ID. Custom Runner templates still apply. Bot deliveries keep the usual chat identity.

A plugin may request `sandbox_scope` for an isolated Agent or an isolated message workflow. The scheduler stamps the installation separately from the action. Execution requires current `schedule.create` and `schedule.sandbox` grants. The Host hashes the Workspace UUID, installation UUID and label into a separate Box namespace and passes it through the private adapter context. No model input, conversation data or public variable sets this identity. Workflow Agent calls inherit it through their runtime.

Direct assignments intersect the requested built-in sandbox tools with the Agent selection, resolved catalog and Runner grants. The scheduling capability provides no direct Box commands. The Runner must honor the required reuse key and acquire before binding. The acquisition receipt pins the actual backend-specific session and generation. Ordinary Runner lists and bindings exclude scheduled Boxes, and global-only deployments reject isolated acquisition. Scopes do not preserve files across cleanup.

## Delegated plugin tools

Only a direct isolated Agent action with `sandbox_scope` and no bot delivery may request another plugin's tools. The creating installation needs `schedule.create`, `schedule.sandbox` and an explicit `schedule.plugin_tools` grant. Its `delegated_plugin_tools` configuration lists up to 25 exact `author/plugin:tool` choices. A different enabled installation in the same Workspace must declare the name in `spec.permissions.scheduled_tools`. Workflow nodes do not inherit this delegation.

At submission, include each name in `requested_tools` and pin its owner in `requested_tool_sources`. At execution, Core rechecks the creator, current choices, target declaration, resolved catalog, explicit Agent `allowed_tools` and Runner `plugin_tools` grant. A queued job cannot change owners or substitute a same-named callback. Built-in sandbox tools remain separate.

## Scheduled turn input

Core validates the scheduler envelope and freezes the task and transient references. Text Runners call `ctx.get_turn_input()` once. Structured Runners use `ctx.get_scheduled_task()` for the task and `GET_PROMPT` for the effective prompt and references. Use Core, the Plugin Runtime and SDK from this checkout. LocalAgent, Codex, Claude Code and ACP require `langbot-plugin>=0.7.37,<0.8`. The Runtime checks this range before loading them.

An isolated member task uses its saved instruction for retrieval. An eligible plugin assignment uses the explicit `action_spec.retrieval_query`, never text extracted from the formatted prompt. This field grants no authority. Query-aware providers need both context grants, a matching scope and their own callable tool. Scheduled context contains no personal chat identity.
