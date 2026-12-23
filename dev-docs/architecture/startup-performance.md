# Startup performance (Cloud restarts)

LANG-901 measured a Cloud release on 2026-12-06: about 15 minutes of user-visible downtime, of which Core took 13m50s from container start to Ready. This note records what each boot now reports and the invariants behind the restart-time optimizations.

## Phase timing

`core/startup_timing.py` records every boot stage and each `BuildAppStage` step:

- `Startup phase <name> took <s> (t+<since make_app>)` for each step.
- `Startup milestone application_tasks_started` when HTTP and the bots start.
- `Startup milestone plugin_runtime_ready` when the first plugin runtime connection, including the shared reconcile, finishes. Readiness (`/healthz` with `plugin_runtime_connected`) flips at the same point.

Phases logged before `SetupLoggerStage` are buffered and flushed once the logger exists.

The shared reconcile log line splits `core_load_seconds` (Core reading every Workspace) from `runtime_apply_seconds` (Runtime applying the desired state). The Runtime logs its own summary line, `Plugin installation reconcile applied ...`, which includes dependency cache hits and real installs.

When a restart is slow, read these lines first instead of guessing.

## Invariants

- **Dependency environments.** They are keyed without the Runtime SDK version. A sealed environment, marked by its ready marker, is returned without entering the lifecycle limiter, so a reconnect replay never queues behind real installs. The SDK requirement itself is still validated on every prepare.
- **Runtime reconcile.** It applies installations through a sliding window. One slow dependency build no longer holds the whole batch; real installs and launches stay bounded by `plugin.worker.max_concurrent_restarts`.
- **Core reconcile.** Each Workspace is validated and read in one tenant transaction, with a small fixed concurrency. Result order is preserved.
- **Model catalog marker.** The boot model-catalog pass trusts the per-Workspace marker `cloud_model_catalog.applied` in `workspace_metadata`, which is written in the same transaction as the catalog rows. Boot only rewrites Workspaces whose catalog or billing changed; the hourly full pass still reconciles every Workspace and repairs drift. If you change what `_sync_workspace` or `_model_values` writes, bump `_APPLIED_CATALOG_MARKER_VERSION`.
- **Runtime models.** Cloud starts with an empty model cache. The first provider lookup, model lookup or runtime LLM list loads all five model types in one tenant transaction. Concurrent readers share the load. Catalog changes refresh only resident Workspaces after commit and retry failed refreshes on the next pass. The previous snapshot remains readable until publication.
- **Cache capacity.** `system.model_cache.max_workspaces` defaults to 1000 in Cloud Runtime. Reads update least-recently-used order. Background refreshes preserve that order. Eviction removes the Workspace indexes and retires its requesters. Inspect `resources.models` on `/healthz` for `loaded_workspaces`, `lazy_loads_total` and `evictions_total`. Self-hosted instances still preload models without eviction.

## Measured per-Workspace cost

On a local PostgreSQL with RLS and 4200 Workspaces, one tenant unit of work costs 2–3 ms. That cost is almost all Python CPU, so concurrency helps only 1.2–1.5x. Startup wins therefore come from doing fewer per-Workspace passes and less per-Workspace work, not from parallelism.
