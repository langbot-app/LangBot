# Reliable Agent event handoff

An accepted event has one durable Agent Run. Its caller owns the business operation (a workflow step, for example). The Host owns authorization, admission, execution and the result receipt. There is no second task table or general event broker.

## Host entry points

- `AgentService.submit_event(caller, agent_uuid, request_id, payload)` takes a trusted request context, a stable caller-generated key, and only `text` plus optional `artifact_ids`.
- `workflow.agents.submit_agent(ap, runtime, caller, occurrence_id=..., processor_id=..., text=..., artifact_ids=...)` uses a live workflow execution and its original caller. It derives a stable key from the workflow, execution and step occurrence. Give each loop iteration a distinct occurrence ID. A retry of that step uses the original ID. Simulated workflows cannot submit.
- Both call `ap.agent_run_orchestrator.handoffs`. Use `await handoffs.receipt(caller, request_id)` to reconcile an unknown response or a missed notification. Use `await handoffs.cancel(caller, request_id)` to request cancellation. A running invocation may finish before cancellation takes effect. Always check its recorded outcome.

These are opt-in Host interfaces. They do not register new public HTTP or plugin operations. Existing streaming chat, synchronous workflow calls, scheduled actions and plugin-specific assignment policies keep their own behavior. A producer must durably record its request or occurrence ID before the RPC. A scheduled event ID or an attachment ID alone cannot authorize execution.

## From a conversation to a private file assignment

A trusted Host extension can bridge a live conversation to one saved Agent. It must approve the destination, the instruction, the selected attachment references and the lifetime before calling this API. The manager is an independently authenticated account or named API key. A message sender, a model or a Runner cannot nominate that identity. Both saved processors must have enabled publication to that same manager. A live parent needs input, reply and publication grants in the same Workspace and placement. A target without a reply destination cannot recursively submit another file handoff.

1. Create `step = ap.agent_run_orchestrator.handoffs.from_run(caller, query, occurrence_id)` in the parent. Record `step.request_id` with the business step before sending. Each concurrent task enters its own Workspace persistence scope.
2. Call `await step.publish_and_submit(agent_id, text, refs, ttl_seconds=300)`. Existing assets are checked as the manager. The Host materializes only selected IM snapshots, consumes the normal Run read and output budgets and **publishes** these inputs to the manager. Publication is a separate durable action. If queue admission later fails, a published input remains under the manager's retention policy. Never use this operation for files that may not be retained.
3. The normal EBA ledger holds the assets and rechecks the binding at claim. It also checks the destination grant revision at Run start and the live policy at commit. The child receives independent input references. It can register drafts and explicitly publish selected outputs. It cannot send to the parent chat. After activation, the ledger retains a parent identifier and request fingerprints without the original instruction and file list.
4. Use `await handoffs.receipt(caller, step.request_id)` to reconcile a lost response. Retrying the same occurrence with different instructions, file order, target or lifetime conflicts. After completion, pass a selection from `output_artifact_ids` to `await step.collect(ids)`. This checks the parent and reauthorizes the artifacts. It returns temporary parent file IDs. The conversation owner can then validate and explicitly deliver them.
5. If the parent has ended, receipt lookup still works for the authorized manager. Start a fresh, authorized Run with the published assets for further processing. The expired parent cannot collect files or send another reply. A workflow that needs unattended continuation must persist its own occurrence and delivery outcome.

The caller decides when to dispatch and which resources belong to a task. The [Workflow nodes](workflow-system.md) use the Host submission and receipt interfaces for explicitly configured steps. Agent Team uses the installation operations below for its own board and member policies. Neither interface grants a standalone Agent the ability to choose a delegate. The [file journey test](../AGENT_FILE_JOURNEY.md) exercises the live Run bridge with a test Host caller. It does not add an Agent setting or change the Agent Team plugin.

## Installed callers

An installed plugin uses the Workspace catalog and its installation proxy. The three `agent.delegation` operations have plugin-only principals and no model, assistant, workflow, HTTP, MCP or CLI exposure. Neither the public catalog wildcard nor a domain wildcard selects them. The Host-only methods above still reject plugin callers. The Workspace adapter checks the current installation binding and placement. A Runner cannot use a run-bound proxy to submit or read these assignments.

The admission and claim paths both resolve the saved Agent and its authorized tools. They retain the isolated `schedule.triggered` Runner contract, including callback identity and memory lookup, without creating a schedule. Both task and occurrence fields identify the private Run. A change to the resolved binding rejects queued work. The requested lifetime includes time in the queue and defaults to 300 seconds. The installation UUID scopes the request key and result independently of the initiating Page or chat. Receipt reads check current grants and return only the last completed assistant message (up to 20,000 characters), status, timing and authorized output IDs. No raw trace or runtime diagnostics are returned.

File-free assignments can reuse the installation's existing sandbox scope. Selecting inputs or requesting file publication forces a per-Run directory. Only these private file runs receive a publication grant for the submitting installation. A Runner explicitly commits selected outputs. Drafts expire, ordinary Agent publication settings do not redirect these outputs, and uninstall cleanup covers the installation's published pins. See the [plugin API](../../docs/en/plugin/dev/apis/workspace.mdx) for the required permissions.

The public input schema accepts an Agent ID, instruction and optional resource requests. Only the Host constructs the internal Runner event. No caller-supplied event, bot target, actor or Runner ID crosses that boundary. Quick installation retains previously approved delegation operations but cannot grant new ones. The installed permission probe exercises this path without a scheduler grant, sandbox grant or business plugin.

## Admission and execution

1. The account and workflow entry points require a current account or named API key in the Workspace with resource read, resource management and runtime permissions. The caller cannot select a Runner directly, impersonate an actor or inject tools. The Host resolves the saved Agent and its binding. Host instructions are limited to 20,000 characters. Plugin assignments follow the isolated assignment limit of 100,000. Normal file limits, independent read budgets and Agent concurrency checks still apply.
2. A stable run ID uses the Workspace, principal kind and identity, and request ID. A separate full fingerprint covers the key, target, source, instruction, ordered file selection and lifetime. The unique run ID and queue holds commit together. An identical retry returns the original receipt. Reusing the key for a different request raises a conflict. An intentional new execution needs a new key. Deduplication lasts for the lifetime of the ledger record.
3. Local notification wakes the Host. Startup and periodic reconciliation find persisted requests even after a missed signal. A claim may be taken over once its lease expires. Before execution the Host resolves current permissions and rejects a changed binding. A conditional transition on the original row consumes the claim token and activates the Host lease. A stale claimant cannot enter Runner execution or finalize the winner.
4. The Host supplies an AgentEventEnvelope, AgentBinding and a private input grant. RunInputs rechecks authorization before transferring the queue holds to the live Run. No parent working directory or temporary ref crosses this boundary. An authorized, committed parent output may outlive its parent. Each private workspace is cleaned up against its original generation.
5. Expiry, rejection and cancellation of pending work release its holds. After activation the ordinary run ledger owns the outcome. A lost running Host is subject to the existing execution lease reaper. A request with uncertain side effects is never automatically replayed. An external service still needs its own idempotency when it accepts mutations.
6. Receipts contain status, run ID and identifiers of live outputs explicitly published to the caller as manager. A terminal event does not confirm receipt by a caller. Reading the receipt cannot publish a draft, rerun the Agent or deliver a second message.

## Worker and storage boundaries

The Host coalesces local notifications by Workspace and checks for missed signals on startup and every 60 seconds. For each active Workspace ID, one short tenant-scoped read checks for queued work or an expired claim. The Host serializes these probes to bound idle connection use, then resolves placement only on a hit. Placement and lease checks still guard writes. Remote requests may wait for the next scan and available capacity.

Up to four dispatches can be active per Host, with at most two per Workspace. A worker claims only when it has a slot and returns the Workspace to the tail before consuming the stream. The per-Agent concurrency policy still applies. Host shutdown cancels and joins the workers. A caller must check the ledger before retrying work with external effects.

Artifact references distinguish a queued input from a long-lived selection and a live run input. Only the exact queued hold can transfer to its Run. A terminal or rejected dispatch cannot release another selection. The reserved dispatch identifier separates private runs from public lookup and control. It does not determine file lifetime.

A direct Run with a held input selection uses the same private trace policy as a queued handoff. Only the Host marks these runs. Generic Agent history, monitoring, plugin control and recovery exclude them. The business receipt still exposes the actual status and authorized publications. A private trace alone cannot claim a queue entry or change lease semantics.

For a handoff, event append, direct completion and deferred completion must respect the live owner and terminal state. A persisted terminal event can be recovered after lease loss. Late writes cannot undo cancellation or interruption. Ordinary runs retain their existing same-owner correction rule.

## Checks

Run the handoff ledger and worker tests and the storage integration tests for event handoff, event sources and EBA artifacts. Cross-backend fixtures require the same disposable PostgreSQL and MinIO settings as the [storage acceptance suite](../CROSS_COMPONENT_TESTING.md). Also run ordinary Runner streaming, scheduled conversation and private Box regressions when changing execution or delivery.
