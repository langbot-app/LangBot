# Workflow processors

A bot route with `target_type: workflow` sends an event to a workspace-owned graph. The graph holds one `start` step per trigger; each start leads into its own flow. Every slot (a step, or one branch of a branching step) leads to at most one step, steps may have several predecessors, and cycles are rejected. A terminal step needs no outgoing edge. Stable node IDs are template names; display names can change without breaking references. `position` on a node is its place on the canvas and has no effect on execution.

## Execution

The catalog at `GET /api/v1/workflows/_/node-types` describes each step’s configuration, outputs and branches. The executor (`workflow/flow.py`) starts at the start that fired, follows one path and records rendered inputs, outputs, branch, timings and errors per step. Jinja expressions can reference outputs of any upstream step, `trigger` (the start that fired, for steps shared by several flows), scoped memory and time. A reference to a step that some path skips is a `ref_maybe_empty` warning and renders empty there. Only errors on steps the fired start can reach block a run; steps no start reaches are drafts and only warn. The workflow timezone defaults to UTC. Memory scopes are `run`, `user`, `group` and `workflow`.

Message routing admits the entry query once. A handoff to Chat, Agent or another workflow reuses that admission; replacement text must pass inbound content filtering. Target replies use their normal outbound hooks and policy. Nested handoffs are bounded at eight levels. Explicit sends target the selected conversation rather than replying to the originating message.

## Private Agent dispatch and recovery

`dispatch_agent` and `agent_receipt` are Workflow-only Execution API operations. A saved message graph opts in explicitly. The ordinary synchronous `call` and `agent` steps keep their semantics. The [user guide](../../docs/en/usage/workflows.mdx) covers setup.

- The authenticated saver must be an independent account or named API key with dispatch authority. Core stores a private approval over the graph, Agent configuration, resolved binding and publication revision. Graph input cannot set the owner. Saving a draft without valid selectors clears the grant. Approval, placement, runtime access and the selected bot, sender and chat are checked against live resources. Test runs simulate both operations.
- The triggering event identifies one execution per Workspace, workflow, bot, conversation, thread, sender, message and platform timestamp. The execution plus the step sequence determines the request ID, so a loop iteration is a new occurrence. A second admission of the same native message does not create a second workflow. This deduplication lasts as long as the execution record. The platform adapter can still read inline media again after restart.
- Only selected top-level file components are materialized. Core uses temporary manager-owned Artifacts, a maximum of 10 MiB per file and separate 50 MiB input and delivery budgets per workflow. The EBA queue acquires its normal input holds. The child has no platform delivery target. Only published results can be selected for a file reply through the original bot and outbound policy.
- Migration `0084_merge_workflow_runtime` joins `0083_workflow_delegation` and `0083_merge_runtime_models` without additional DDL. The original Workflow revision still follows `0082_runtime_pairing` so an existing Workflow database also runs the missing model migration. Upgrade to the single head before resuming work. Before downgrading past the pairing revision, finish active executions and revoke paired credentials. A downgrade drops continuation and approval data. Reapplying the schema cannot recover them.
- Migration `0083_workflow_delegation` adds nullable private approval and continuation fields and a lease index. Existing rows do not acquire authority. Ordinary workflows keep their current execution path. For graphs using dispatch, completed steps and the next cursor are written together. The cursor includes run memory, loop frames, upstream values, selected asset IDs and the request ID. It excludes settings, raw platform payloads and file contents. Oversized cursors (over 1 MiB), secret-setting interpolation into a retained value and inline image content fail closed. The public execution serializer omits the cursor and lease.
- A 15-second renewable lease and conditional writes prevent a former owner from finishing after takeover. Only a process running the original bot probes for abandoned executions. It rechecks the saved revision and message route, binds the current outbound policy without replaying inbound hooks and resumes at the saved step. A request with a lost acknowledgement is reconciled by its durable key. An interrupted operation with unknown effects is never executed again automatically. A pending dispatch with no accepted request needs the same instruction and an unexpired deadline.
- The send intent is durable before the platform call. The completed child and the delivery outcome are independent. A recorded success preserves the platform message ID when available. An interruption between send and acknowledgement gives `delivery=unconfirmed` and a failed workflow for operator reconciliation. The platform might already have accepted the file. The process does not resend. The cursor and lease are cleared on termination.

This is a continuation for directly routed message assignments. It does not restore an arbitrary expired Agent conversation, open Box process, in-memory delay or user interaction. See the [restart matrix](../AGENT_FILE_JOURNEY.md).

## Triggers

A start's `config` is its trigger. On save, `derive_triggers` writes `workflow.triggers` from the usable starts and adds each one's `start` id; unfinished starts (`trigger_invalid`) and starts that repeat an event or command (`duplicate_start`) are reported and do not fire. `start_for_event` picks the most specific start for an event. `triggers` in a create or update request is accepted only as shorthand for a graph whose single start has no trigger yet; `upgrade_graph` then, and for graphs stored before, makes one start per trigger (and per event) leading to the original first step, rewriting references to the shared start as `trigger`. Triggers:

- `message` and `event`: a bot route points `message.received` or platform events at the workflow. An event trigger lists concrete events or patterns (`group.*`, `*`), never `message.received`; `accepts_event` matches the delivered event and `accepts_route` checks that a (possibly wildcard) route overlaps the triggers when the bot is saved. `GET /api/v1/workflows` returns each workflow's `event_patterns` so the route picker offers only compatible workflows. The typed event is `start.event` (with `start.event_type`); friend and feedback events, which have no chat, reply to the person.
- `command`: `RuntimeBot._try_handle_workflow_command` runs after system and plugin commands fail to match, so they win name clashes. It reuses the bot command prefix, `admin_only` uses the bot's admin list, and admission goes through the message policy of the route the message would otherwise match. Arguments are split by spaces with the last one taking the rest (`parse_command_args`) and exposed as `start.args`. `/help` lists workflow commands the sender may run.
- `schedule`: `WorkflowScheduler` wakes every minute and only considers workflows whose schedule names a bot that this process runs. A Workspace's bots run in exactly one process, so a schedule fires once per minute slot without an extra lock. Cron (five fields) or `every` minutes are evaluated in the workflow timezone. Each target gets its own run; `reply` sends to that target. Missed slots while the process is down are not replayed.
- `webhook`: `POST /api/v1/workflows/hooks/<bot_uuid>/<workflow_uuid>/<secret>` (no auth, JSON object ≤256 KiB). The bot must be running in this process; the secret is generated on save and compared in constant time. The body is `start.payload`.

Schedules and webhooks run through `RuntimeBot.run_triggered_workflow` inside `_run_event_delivery`, which opens the tenant scope required on Cloud.

## Platform and event actions

The `platform` step shares the Agent platform tool catalog (`agent/runner/platform_tools.py`, returned as `platform_tools` by the node-types endpoint) and runs it through `execute_platform_tool`. Each run carries a session shaped like an Agent run: bot routes freeze the event targets with `RuntimeBot._workflow_platform_context`; schedules and webhooks carry only their target, so event-scoped tools (`event_*`) fail there. Event tools bind the triggering message, member, group or request (`event_respond_friend_request` uses the real `request_id`); platform tools take explicit IDs and may run on another bot. Messages leave only through `reply`/`send`, so `event_reply`, `platform_send_message` and `request_interaction` are rejected. Standard APIs outside the catalog (`edit_message`, `forward_message`, request handling by ID, `upload_file`, `get_file_url`) and adapter `call_platform_api` actions call the adapter directly after checking `get_supported_apis()`.

## Unified API

Steps reach LangBot only through the Unified API (`pkg/api/application`). `workflow_operations.bind` gives a run `runtime.api`, which invokes `ExecutionAPI` with a `WorkflowExecutionContext`; every call checks the placement and enters the tenant scope. `workflow_operations.py` lists what workflows may invoke: ids shared with plugins use the same implementations (`capabilities.py`, also behind the plugin actions), and scope `workflow` marks the ones only workflows have (`invoke_tts`, `invoke_asr`, `run_code`, `http_request`, `state_update`, `conversation_messages`, `run_agent`, `run_processor`). These are not part of the plugin catalog or the SDK snapshot.

The `operation` step invokes any Workspace operation with exposure `all`, as a `workflow` processor principal limited to the operations in the saved graph. Adding one needs its permission (`WorkflowService.check_grants`), also for test runs of a draft and for Agents inside steps. Changes are simulated in test runs.

Workflow management itself is `workflow.*` in the Workspace catalog (definitions, runs, versions and data tables); HTTP, `/operations`, plugins and Agents share those handlers, and MCP exposes all of them through `api/mcp/declarative.py` (data-table tools are named `*_workflow_data_table*` so MCP usage counts under `mcp:workflow`). `lbctl` maps them to `workflow …` commands.

New step capabilities belong in this catalog, not in a step.

## Agents, processors and tools

`workflow/agents.py` runs Agents through the Agent run orchestrator. An `agent` step holds an Agent config (`runner`, `runner_config`, `allowed_tools`, `allowed_platform_tools`) and has no Agent of its own, so its binding carries no `processor_id`. `deliver: reply` enables the orchestrator's reply (streaming, files) only for a received message on a real bot; otherwise the answer is collected and, for `reply`, sent through the workflow's reply path. While collecting, `event_reply` and `request_interaction` are withheld so only the flow decides what goes out. `fields` ask for a JSON object, read by `workflow/structured.py`.

`call` uses an existing Agent the same way, and reaches chats, workflows and plugin processors through `runtime.call`. A chat runs as its own admitted query; `workflow/delivery.py` notes its answers and withholds them when collecting. `tool` resolves one tool in the Host catalog by name, source and source id, coerces parameters to its schema and executes it through the tool manager. Capabilities that plugins or MCP servers can offer do not get a step of their own.

Any step except starts and conditions may set `on_error: continue` and gets an `error` output; `flow.RETRYABLE` steps may set `retry`. Runs of one person in one chat are serialized per workflow (`WorkflowService.execute_workflow`), except nested and test runs.

For synchronous `agent` and `call` steps targeting an Agent, Runner cancellation fails the step without retrying. The result observer captures `run.cancelled` before message normalization drops it. Once the stream closes, the workflow discards pending text and raises the same `RunnerExecutionError` with code `cancelled` that normalization raises for a cancellation-coded `run.failed`. The usual `on_error` policy applies. Live messages already delivered are unaffected.

## Event actions

`platform` steps run event actions through `execute_platform_tool`, bound to the event like an Agent run. `check_event_action` rejects an action its event does not offer or has no target for, and validation reports `event_action_mismatch` when no start of the flow offers it. Replies to other events than messages are `event_reply`, so adapters' `reply_to_event` applies. `ask` is `request_interaction`: it uses `InteractionManager` with processor type `workflow`. In a test run actions return the simulated result in the same shape as a real one.

While `ask` waits, `runtime.pause` gives back the per-user queue and `runtime.idle` ends the processing indicator and calls `platform/event_waiting.release`, which lets an adapter that delivers one event at a time go on. The wait does not count towards the time of the run.

## Settings and secrets

`graph.settings` holds typed values read as `settings.<key>`. Values of type `secret` are masked in every API response (`public_graph`), kept when a masked graph is saved (`keep_secrets`), dropped from copies and exports, and replaced in run records and errors (`hide`).

## Listening along

`bots.plugin_processors` entries with `kind: workflow` run a workflow next to the primary route. Listeners skip message admission, show no typing indicator and do not write message records.

## Loops, delays and data tables

`loop` has the fixed branches `each` and `else`. `flow.execute_flow` keeps a stack of open loops: when the path of an item ends (no next step), the walker starts the next item at `each`, and after the last one continues at `else` with `results` holding the outputs of the last step of every pass. Nested loops work through the stack; a `handoff` ends the run even inside a loop. A run takes at most `flow.MAX_STEPS` (1000) steps, counting every pass. `steps.loop_items` turns lists, lines, JSON lists, objects and counts into items (at most 500).

`delay` pauses the run budget like `ask` (`flow.WAITING`) and, like `ask`, enters `runtime.idle`/`runtime.pause` while it sleeps, so the bot and the conversation take other messages. It lasts at most 24 hours and lives in memory: a process that stops drops the waiting run. Test runs (`runtime.simulate`) return without waiting.

Data tables are Workspace rows in `workflow_tables` / `workflow_table_rows` (migration 0065, RLS). `api/http/service/workflow_tables.py` validates typed columns (text, number, boolean, date) and filters in Python over at most 10,000 rows per table; 100 tables and 50 columns per Workspace/table. The `table` step reaches it only through the Execution API operation `data_table` (scope `workflow`); simulated runs read for real and check, but never perform, writes.

## Version history

`WorkflowService.update_workflow` keeps the definition (`name`, `graph`, `timezone`) in `workflow_versions` before and after every change of those fields; an unchanged definition adds no version, and the oldest beyond 50 are deleted. `restore_version` writes an old version back through the normal update path (grants are checked again), so the restore is itself a new version with note `restore:<n>`. Version reads mask secrets like the workflow itself.

## Records and observability

- **Run records.** Every run writes `workflow_executions` (status `running` → `completed`/`failed`, trigger, bot, session, error) and its steps; times are naive UTC like the rest of monitoring. Test runs have trigger `test` and are the debug rows of monitoring. Runs still `running` 25 hours after they started (longer than any wait) are marked failed by the hourly `workflow_runs` maintenance, because their process stopped.
- **Monitoring.** `MonitoringService.get_executions` lists runs as source `workflow` (`target_kind: workflow`, `trigger`, `status_reason`), counts them in `summary.by_source.workflow`, status groups and duration percentiles, and filters them by the processor filter (`pipeline_ids`). Workflow routes also write the received message and every reply to `monitoring_messages` (`handled_by: workflow:<uuid>`, `status: error` when the run failed) for sessions and the `history` step; those rows are excluded from the Chat execution list so a run is listed once. The WebUI opens a workflow row in the workflow's run history (`/home/workflows?id=…&tab=logs&run=…`).
- **In flight.** `WorkflowService` notifies `inflight_hub` when a run starts and ends; running rows, including runs waiting at `ask` or `delay` and scheduled or webhook runs, appear in the in-flight bar.
- **Model calls.** The `invoke_llm` operation records each model call of an `llm` step through `monitoring_service.record_llm_call` (processor = the workflow), using `request_policy.llm_call_observer`; Agent steps are recorded by the Agent orchestrator as usual. Test runs are not recorded.
- **Logs.** Each finished run logs one line `workflow_run run_id=… workflow=… trigger=… outcome=… steps=… duration_ms=…` (warning with the error when it failed); bot routes additionally write route traces.
- **Telemetry.** Heartbeats carry `workflow_count` and `workflow_table_count` per Workspace. Usage counters (`telemetry/usage.py`) are `workflow.run{trigger, outcome}` and `workflow.step{step, outcome}` (test runs excluded); `kb.retrieve` has origin `workflow`, and MCP usage groups include `mcp:workflow` and `mcp:schedule`. Execution chains get a `runner` node with mode `workflow` for every run; runs without a platform event (schedule, webhook, test) open their own chain, and test runs are marked `debug`. LangBot Space must accept these fields: see `docs/usage-telemetry.md` in langbot-space.

The `history` step reads the message records as text. Run records and expired memory follow the monitoring retention.

## Values

`workflow/values.py` holds the plain-language rules. A template that is one reference keeps its native type in conditions, `set`, `remember`, `transform` and code inputs (`flow.NATIVE`); everywhere else it renders to text. Booleans read as yes/no in the Workspace message language, except in steps read by programs (`flow.MACHINE`). Conditions compare by meaning: `is_true`/`is_false` accept booleans and their words, numbers compare numerically, lists by item.

`set` (Constant) writes typed values into `memory.run`, so branches that set the same name share one variable; `ref_maybe_empty` warns only when some path sets none of them. `transform` (Convert) applies one operation to one value. The editor derives kinds, fixed choices and the comparisons on offer in `web/src/app/home/workflows/lib/types.ts`.

## Media

`tts` stores synthesized audio in the media cache and returns a `/api/v1/files/media/<file>` reference. `asr` reads such a reference. `reply`/`send` embed cached media as base64 because adapters cannot fetch relative LangBot URLs; other image or voice URLs must pass the outbound SSRF check.

## Building with the Workspace assistant

The assistant reads `workflow_guide`, drafts with `check_workflow` and writes with `save_workflow` (always confirmed). `workflow/guide.py` is the text it reads: a new step type needs an entry in `guide.STEPS`, a new trigger kind one in the overview. `api/http/service/workflow_builder.py` merges a partial draft into the stored graph (steps not mentioned are kept, `remove` drops steps), checks it, simulates each start with `flow`'s `sample` hook, and builds the preview shown for confirmation. New workflows are saved disabled.

`api/graph_secrets.py` masks secrets in a graph before a model sees it and restores them when the graph comes back; a mask that cannot be restored is an error rather than a saved value. Generic redaction (`api/secrets.py`) uses it for any value shaped like a graph.

The editor and the assistant talk through `web/src/app/home/components/assistant-bridge.ts`: `askAssistant` prefills a request, and a saved workflow is announced so that an open editor reloads unless it has unsaved edits. A run pauses after 40 model rounds; 16 runs at a time per instance, 4 per Workspace.

### Where the assistant is

`app-shell/AppShell.tsx` makes the application one surface (`data-slot="app-surface"`) on an outer layer. The outer layer holds the bar at the bottom (`data-slot="app-bar"`: work in progress at the start, the assistant button at the end) and the assistant, which lies beside the surface from 1024 px and over it below. The surface shrinks, so nothing of a page is covered; what is fixed to a page must be `absolute` in the surface, not `fixed` to the window. When the assistant leaves less than 1100 px the sidebar is collapsed until there is room again, without changing the stored preference.

A page that is a canvas takes the whole surface (`layout.tsx`): its controls are rendered into the top bar through `PageHeaderContext`, so there is one bar above it. Starts and tools float over the canvas and are hidden when a pane leaves it too low.

### Assistant runs

A run belongs to the process that started it, not to a request. Persistence scopes belong to one task, so any child task (heartbeat, shielded save) opens its own. A run touches `updated_at` every 15 seconds; a `running` conversation without a local run and untouched for 60 seconds is settled as `interrupted`. Stopping cancels the task, and if it does not end within 10 seconds settles the conversation with a new revision, so the run can no longer save.

`POST .../steer` queues a message that is added before the next model call; it replaces a pending confirmation or choice. `_finish` refuses to end a turn while messages wait, and afterwards `steer` answers `stale_turn`, on which the client sends a normal message.

`open_page` takes a page name and id, never a path; `assistant_pages.resolve` checks that it exists in the Workspace. Tabs report every two seconds to `POST .../view` while they are visible and their panel shows the conversation. One tab is chosen (focused, else the one that asked, else the latest), gets the request with its next report and answers whether it opened; a request that timed out is never carried out later. The client declines while `useUnsavedChanges` reports edits; new editors should call it.

### Page context and live drafts

A message and a steer may carry `page`: a page name, an id, the selected step and whether there are unsaved edits. `assistant_pages.describe` resolves it in the Workspace of the caller and stores one line with the user message (`page`, not part of its text); `model_context` puts it in front of that message only, so earlier messages keep the page they were sent from and the prompt prefix stays the same.

`assistant_draft.LiveDraft` scans the arguments of `check_workflow` and `save_workflow` once as they stream. Each finished step is parsed on its own and versioned; `changes(since)` returns only what a reader does not know, plus plain values of the step being written. The stream sends at most five of these per second, and unread ones are merged (`Frames`); polling readers get the whole draft. Reading never blocks the model, and broken JSON shows nothing until the call is complete.

`start_workflow` creates an empty, disabled workflow without confirmation (one left empty earlier in the conversation is used again), begins a live draft for it and opens it, so a new workflow is watched like a change.

`check_workflow` names each draft (`d1`, ...). Passing `draft` to a later check or save means "that draft, with these differences"; `expand_draft` writes the whole draft into the call before it is reviewed, so what is confirmed is complete.

While the assistant works on the workflow that is open (`useDraftWorking`), `AssistantOverlay` lies over the editor and takes every click, the editor and the actions in the top bar are `inert`, and panes stay closed. Stopping dismisses the draft here first, so the canvas is free even when the stop does not get through. `FlowCanvas` shows the whole workflow when a draft is ready to be confirmed, when it was saved (`fitKey`), and when a preview ends.

In the browser `workflow-draft.ts` holds the draft outside React state, so only an editor of that workflow renders. `lib/draft.ts` lays it over the saved graph; the editor swaps its context for a read-only one around the canvas, and edits, undo and saving continue underneath. After saving the draft stays until the saved graph has been rendered.

### Web, repositories and plugin packages

`web.search`, `web.fetch` and `web.repository.files` (`application/web_operations.py`) are Workspace operations with exposure `all`; there is no HTTP route and no MCP tool, because an MCP client brings its own web access. `utils/web_page.py` is the only reader: it checks the address a connection is made to, not only the name, follows at most five redirects by hand and reads at most 2 MB of text.

`web.search` calls the model `langbot-web-search` of the LangBot Models provider of the Workspace, so accounts, credits, refunds and logs are those of model calls. Search is offered as a feature of the product; never add an endpoint that returns a vendor's results to callers outside of LangBot.

A model that has read private data must not be able to send it out in an address. `assistant_web.py` therefore allows only addresses the user wrote, search results, links of pages read in this conversation and files of a GitHub repository the user named; `assistant.py` applies it to the tools and to `workspace_call` alike.

`plugin.install.artifact` installs a package the caller owns as an Artifact (exposure `assistant`, always confirmed); `plugin.install.artifact.preview` reads it. Raw bytes never pass through a model.

### The sandbox of the assistant

`box/assistant.py` (`ap.box_service.assistant`) gives the assistant one sandbox per Workspace. There is no execution API of its own: each call opens a Core-managed run identity, binds it with `RunnerBoxService.bind(..., durable='assistant')` and uses the native tools and file exchange of Runners. `state()` is the single place that decides whether it may be used; its codes are explained by `AssistantSandbox.tsx`, and `sandbox_note` tells the model. The tools are offered only while the state is `ready`. `assistant.sandbox.get/update/reset` manage it (exposure `none`).

What keeps the files is a durable workspace of Box (`BoxSpec.durable_workspace`): the Runtime allocates a directory by Workspace and name instead of by session, keeps it when the session goes, and deletes it only with `box_delete_durable_workspace`. E2B pauses the sandbox instead of killing it and finds it again by its metadata. `RunnerBoxService.sessions()` and `bind()` leave sessions with a durable workspace out, so plugins, Agents and workflows cannot reach it. The Runtime measures and empties a directory from inside its container where files belong to another user.

## Editing and testing

Create or update a graph through `/api/v1/workflows`. The detail and update responses include `workflow` and `issues`; invalid definitions may be edited but cannot execute. `POST /<uuid>/test` takes `text`, `session_type` and optionally an unsaved `graph` and `triggers`, an `event` (`{type, data}`) to simulate a platform event, a `start` id and, for a webhook start, a `payload`. Test runs use a WebUI debug session like Agent debugging, so every platform and event action is mocked and never reaches a bot. A text starting with `/` that names one of the workflow's commands is parsed into `start.args`. A saved test requires `runtime.operate`; a draft additionally requires `resource.manage`. Tests capture replies rather than replying to a platform user. The response includes the execution UUID, status, error, handoff, replies and ordered steps. Inspect recorded runs with `GET /<uuid>/executions` and `GET /<uuid>/executions/<execution_uuid>`.

## Isolated scheduled message input

A workflow schedule with input_text runs the saved graph at its message start in an isolated schedule session. It has no bot, targets, custom start or reply sender. Optional expected_updated_at pins the revision reported by workflow.list. Runs are recorded as schedule executions. The engine uses the same validated graph snapshot and the same operation grants as other real workflows. The bounded JSON result_summary includes workflow_uuid, execution_uuid, up to 4,000 reply characters, a truncation flag and the first 32 node labels, types and statuses. No step payloads are copied. Failure after an ambiguous action is never automatically replayed. Schedules without input_text retain their original result format. This extends the existing schedule action payload without adding Workspace operations or changing the SDK protocol.
