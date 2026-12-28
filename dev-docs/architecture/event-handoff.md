# Reliable Agent event handoff

An accepted event has one durable Agent Run. Its caller owns the business operation (a workflow step, for example). The Host owns authorization, admission, execution and the result receipt. There is no second task table or general event broker.

## Host entry points

- `AgentService.submit_event(caller, agent_uuid, request_id, payload)` takes a trusted request context, a stable caller-generated key, and only `text` plus optional `artifact_ids`.
- `workflow.agents.submit_agent(ap, runtime, caller, occurrence_id=..., processor_id=..., text=..., artifact_ids=...)` uses a live workflow execution and its original caller. It derives a stable key from the workflow, execution and step occurrence. Give each loop iteration a distinct occurrence ID. A retry of that step uses the original ID. Simulated workflows cannot submit.
- Both call `ap.agent_run_orchestrator.handoffs`. Use `await handoffs.receipt(caller, request_id)` to reconcile an unknown response or a missed notification. Use `await handoffs.cancel(caller, request_id)` to request cancellation. A running invocation may finish before cancellation takes effect. Always check its recorded outcome.

These are opt-in Host interfaces. They do not register new public HTTP or plugin operations. Existing streaming chat, synchronous workflow calls, scheduled actions and plugin-specific assignment policies keep their own behavior. A producer must durably record its request or occurrence ID before the RPC. A scheduled event ID or an attachment ID alone cannot authorize execution.

## Admission and execution

1. The Host requires a current account or named API key in the Workspace with resource read, resource management and runtime permissions. The caller cannot select a Runner directly, impersonate an actor or inject tools. The Host resolves the saved Agent and its binding. The instruction is limited to 20,000 characters. Normal file limits, independent read budgets and Agent concurrency checks still apply.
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
