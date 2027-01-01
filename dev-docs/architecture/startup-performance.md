# Startup performance (Cloud restarts)

LANG-901 measured a Cloud release on 2026-12-06: about 15 minutes of user-visible downtime, of which Core took 13m50s from container start to Ready. This note records what each boot now reports and the invariants behind the restart-time optimizations.

## Phase timing

`core/startup_timing.py` records every boot stage and each `BuildAppStage` step:

- `Startup phase <name> took <s> (t+<since make_app>)` for each step.
- `Startup milestone application_tasks_started` when HTTP and the bots start.
- `Startup milestone plugin_runtime_ready` when the first plugin runtime connection, including the shared reconcile, finishes. Readiness (`/healthz` with `plugin_runtime_connected`) flips at the same point.

Phases logged before `SetupLoggerStage` are buffered and flushed once the logger exists.

The shared reconcile log line splits `core_load_seconds` (Core preparing the complete desired state) from `runtime_apply_seconds` (Runtime applying it). The Runtime logs its own summary line, `Plugin installation reconcile applied ...`, which includes dependency cache hits and real installs.

When a restart is slow, read these lines first instead of guessing.

## Invariants

- **Dependency environments.** They are keyed without the Runtime SDK version. A sealed environment, marked by its ready marker, is returned without entering the lifecycle limiter, so a reconnect replay never queues behind real installs. The SDK requirement itself is still validated on every prepare.
- **Runtime reconcile.** It applies installations through a sliding window. One slow dependency build no longer holds the whole batch; real installs and launches stay bounded by `plugin.worker.max_concurrent_restarts`.
- **Core reconcile.** The first shared connection reuses the tenant reads from `startup_execution_bindings`. Each later connection validates and reads every active Workspace in a tenant transaction with four readers. Both paths preserve discovery order.
- **Model catalog marker.** The boot model-catalog pass trusts the per-Workspace marker `cloud_model_catalog.applied` in `workspace_metadata`, which is written in the same transaction as the catalog rows. Boot only rewrites Workspaces whose catalog or billing changed; the hourly full pass still reconciles every Workspace and repairs drift. If you change what `_sync_workspace` or `_model_values` writes, bump `_APPLIED_CATALOG_MARKER_VERSION`.
- **Runtime models.** Cloud starts with an empty model cache. The first provider lookup, model lookup or runtime LLM list loads all five model types in one tenant transaction. Concurrent readers share the load. Catalog changes refresh only resident Workspaces after commit and retry failed refreshes on the next pass. The previous snapshot remains readable until publication.
- **Cache capacity.** `system.model_cache.max_workspaces` defaults to 1000 in Cloud Runtime. Reads update least-recently-used order. Background refreshes preserve that order. Eviction removes the Workspace indexes and retires its requesters. Inspect `resources.models` on `/healthz` for `loaded_workspaces`, `lazy_loads_total` and `evictions_total`. Self-hosted instances still preload models without eviction.

## First shared Plugin Runtime connection

The build keeps a validated binding for every Workspace it read, including those with no plugins. Only Workspaces with installations contribute plugin rows. The snapshot retains the installation identity, revision, artifact, enablement, tombstone and execution-mode inputs. It discards configuration and permission values.

Cloud runs one Core per instance. From the start of the read through placement discovery, a temporary SQLAlchemy listener invalidates the affected binding before any Core or ORM write to `plugin_settings`. A rollback can cause an extra read. A write without a known tenant invalidates all bindings. This covers HTTP requests on that Core, including the first installation in a previously empty Workspace. Writes through a separate engine are outside this process-local mechanism.

Under the connector lock, instance discovery selects only active, unfenced Workspace IDs and their generations. Core skips absent Workspaces and rereads new, invalidated or generation-changed entries with normal tenant validation. Directory freshness is required even for an empty result and immediately before sending the full set, because an omitted installation tells the Runtime to remove it. The first attempt consumes the snapshot even if the handshake or replay fails.

## Measured per-Workspace cost

On a local PostgreSQL with RLS and 4200 Workspaces, one tenant unit of work costs 2–3 ms. That cost is almost all Python CPU, so concurrency helps only 1.2–1.5x. Startup wins therefore come from doing fewer per-Workspace passes and less per-Workspace work, not from parallelism.
