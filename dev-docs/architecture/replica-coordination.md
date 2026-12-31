# Same-Database Multi-Replica Core Coordination

This document specifies the Phase 1 multi-Core horizontal scaling contract for running multiple LangBot Core processes against the **same PostgreSQL database**, **same `system.instance_id`**, and **same Workspace** (Issue #3710).

## Configuration and Fail-Closed Prerequisites

Multi-replica coordination is opt-in and defaults to `false` so existing single-replica OSS and Cloud deployments incur zero additional database round-trips.

```yaml
replica:
  enabled: true
  lease_ttl_seconds: 30
  renew_interval_seconds: 10
  session_wait_poll_seconds: 0.25
```

Environment overrides: `REPLICA__ENABLED`, `REPLICA__LEASE_TTL_SECONDS`, `REPLICA__RENEW_INTERVAL_SECONDS`, `REPLICA__SESSION_WAIT_POLL_SECONDS`.

When `replica.enabled` is `true`, `LoadConfigStage` fails closed before persisting configuration or starting producers unless:

- `database.use == 'postgresql'`;
- `system.instance_id` is explicitly configured and non-empty (so replicas never diverge into separate Workspaces);
- `lease_ttl_seconds >= 15`, `1 <= renew_interval_seconds <= lease_ttl_seconds / 3`, and `0 < session_wait_poll_seconds <= 5`.

## Schema and Primitives

Alembic migration `0080_replica_coordination` adds three global (non-RLS) tables following the repository's UTC-naive `DateTime` contract:

- `replica_leases(resource_kind, resource_key, owner_id, fencing_token, acquired_at, expires_at, metadata_json)`
- `replica_idempotency_keys(namespace, idempotency_key, owner_id, created_at, expires_at)`
- `replica_fencing_counters(name, value)`

All SQL and dialect-specific clauses remain inside `src/langbot/pkg/persistence/replica_coordination.py`. Active same-owner acquisition refreshes `expires_at` while preserving its `fencing_token`; new leases and expired-lease takeovers allocate the next generation from the durable `replica_fencing_counters` row, so generations stay strictly monotonic across release, expiry, and expired-row pruning (including same-owner reacquisition). Renewal and release both validate `(owner_id, fencing_token)` so a stale grant cannot renew, release, or drop a newer generation owned by anyone; local holder entries are removed only for the matching generation. Because leases never pin a pooled database connection across an LLM turn, they remain compatible with PgBouncer transaction pooling.

In `OSS_COMPAT` mode on PostgreSQL, `PersistenceManager.initialize()` acquires `_RELEASE_MIGRATION_ADVISORY_LOCK_ID` via `pg_try_advisory_lock` with a bounded 30-second wait so concurrently booting replicas serialize schema creation and Alembic upgrades.

## Runtime Guarantees

1. **Cross-Replica Session Mutual Exclusion and Lease-Loss Fencing**
   - Pipeline queries (`Controller`) and direct Agent turns (`RuntimeBot`) acquire `session_turn` leases keyed by a deterministic SHA-256 hash of `(workspace_uuid, bot_uuid, session_scope, thread_id)`.
   - Re-entrant acquisition within the owning asyncio task (`_HELD_LEASES` `ContextVar` checked against the owning task) prevents deadlock when a Pipeline delegates to an Agent, while independent child tasks created with `asyncio.create_task()` still see the lease as busy.
   - When another replica holds a session lease, queued turns wait with bounded polling without occupying global pipeline semaphore slots or blocking other sessions.
   - Active turns renew their lease every `renew_interval_seconds`. If renewal detects lease loss, the owning task is cancelled immediately to prevent split-brain replies or interleaved transcripts.
   - Private Runner `session_operation` commands acquire the same canonical `session_turn` lease key with `fail_fast=True`, so they contend with active turns on peer replicas and preserve `SessionBusy` semantics.
   - Each coordinator tracks active local holders so concurrent asyncio tasks on the same Core cannot both pass the same-owner refresh path or prematurely release a still-held lease.

2. **Cross-Replica `/stop` Cancellation**
   - `AgentRun.authorization_json` records `trigger_actor`.
   - `AgentRunOrchestrator.cancel_active_from_event()` falls back to `RunLedgerStore.find_active_runs_for_conversation()` when no active run matches in the local `SessionRegistry`, honoring actor ownership (`_stop_command_denied` on mismatch) and writing durable `cancel_requested_at`.
   - In multi-replica mode, the owning Core runs a 1-second cancel poller alongside the active Runner stream so remote cancellations interrupt blocked tool/LLM waits and finalize the run through the standard `run.cancelled` ledger path.

3. **Stateful Bot Leases, Failover, and Multi-Replica HTTP Ingress**
   - Stateless webhook adapters (`http_bot`, `web_page_bot`, `officialaccount`, `wecom`, `wecomcs`, `line`, `whatsapp`, plus webhook-configured `lark`/`qqofficial`/`wecombot`/`slack`/`zalo`) run on every replica behind a load balancer.
   - Stateful long-connection and polling adapters (and any unknown adapter, fail-closed) are supervised under `stateful_bot` leases (`{workspace_uuid}:{bot_uuid}`). Standby replicas acquire the lease and start the bot automatically when the active owner shuts down or expires.
   - Startup skips deleting `bot_log_images` when `replica.enabled` is `true`.
   - `PlatformManager.resolve_public_bot()` loads peer-created enabled bots on demand so a bot created on one replica is immediately reachable via `/bots/<bot_uuid>` on every replica.
   - `HttpBotAdapter` backs `Idempotency-Key` deduplication with `replica_idempotency_keys` (releasing reservations on pre-execution 409/503 responses) and guards `/sync` per-session concurrency with `session_sync` leases.

4. **Workflow Schedule Single-Fire and Maintenance Leadership**
   - `WorkflowScheduler` atomically claims `(workspace_uuid, workflow_uuid, trigger_index, slot)` via `workflow_slot` leases before firing.
   - `resource_maintenance_loop` acquires a `maintenance` lease per pass and prunes expired lease/idempotency records under that leader pass.
   - `Application.shutdown()` cancels renewal tasks and calls `release_all_leases()` before closing the database engine so surviving replicas take over immediately.

## Scope Boundaries and Follow-Ups

- Consistent with `tests/e2e/test_skill_network_runtime.py`, each Core replica runs its own Plugin Runtime and Box Runtime process. Single shared Plugin Runtime multi-control-plane routing, distributed fixed-window rate limiters, and cross-replica WebUI OAuth/SSE affinity remain Phase 2 / M1 follow-ups.

## Verification

- Unit and SQLite-backed multi-replica coordination suite:
  ```bash
  uv run pytest tests/unit_tests/persistence/test_replica_coordination.py -q
  ```
- Disposable PostgreSQL coordination and migration contract suite:
  ```bash
  TEST_POSTGRES_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/langbot_test \
    uv run pytest tests/integration/persistence/test_replica_coordination_postgres.py -q
  ```
- Opt-in two-Core PostgreSQL E2E acceptance (fresh disposable database):
  ```bash
  LANGBOT_MULTI_REPLICA_E2E=1 \
  LANGBOT_PERSISTENCE_CORE_POSTGRES_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/langbot_multi_replica \
    uv run pytest tests/e2e/test_multi_replica_core.py -q
  ```
