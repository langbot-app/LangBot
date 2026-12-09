# Issue 3438 Round 3A — SQLite and PostgreSQL differential persistence

The four Hypothesis properties replay each generated trace against SQLite and, when `TEST_POSTGRES_URL` is set, PostgreSQL. Each replay starts with empty application tables, fresh Host caches, and the same virtual UTC clock. Both databases must satisfy the Python expectations, then produce equal observations. The suite creates its own PostgreSQL schema and drops it on teardown.

| Property | What the model checks |
| --- | --- |
| Run ledger | Interleaved events and cancellation requests for two Workspaces, consecutive per-run sequences, one audit event for a replayed ACK, terminal status, and one active recovery child across repeated requests. Event pages must match slices of the modeled history. Workspace run pages must return exactly the child and its source in descending order. Run IDs identify equivalent pages across backend-local numeric cursors. |
| Runner claims | Each Workspace has one queued run. The model tracks owner, attempt number and expiry, including exact-expiry takeover, renewal, release and expired-claim cleanup. Each backend uses its own issued tokens. A previous token cannot release a later claim held by the same owner. Both runs are checked after every operation. |
| Host liveness | Two Workspaces have runs owned by the same Host. Renewing one and reconciling the other at the original expiry leaves the renewed run active, interrupts the expired run, and preserves both scope registrations. |
| Daily message quota | A counter per Workspace and UTC date predicts reservation acceptance, cap rejection, remaining quota, reads and midnight reset. Persisted counts and one warning claim and delivery per threshold crossing are checked. The delivery sink and entitlement are test doubles. |

## CI selection

`.github/workflows/run-tests.yml` runs `uv run --no-sync pytest --required-suite postgres -q --tb=short -rs --durations=10 --junitxml=postgres-contract-results.xml` against the disposable pgvector PostgreSQL 16 service. The job exports `TEST_POSTGRES_URL` for `langbot_test`. The separate `LANGBOT_ADMISSION_TEST_URL` belongs to the admission fixture.

The workflow selects the `postgres` pytest marker. The new module carries that marker, and `tests/utils/required_suites.py` requires its four named contracts. A required PostgreSQL run fails setup if the URL is absent. The existing classifier includes `tests/integration/persistence/` in the persistence flag that selects this job. Ordinary fast integration runs include the module through its path and lack of a `slow` marker. No workflow YAML change was needed.

## Local evidence

- Base commit `a222577f93bcbdeb73829298eb256faa603f9157` plus the Round 3A working-tree changes. Linux, Python 3.14.10, in-tree SDK 0.7.33, in-memory SQLite 3.54.1.
- `.venv/bin/pytest tests/integration/persistence/test_differential_sqlite_postgres.py -v` completed with **4 passed, 325 warnings in 6.68s**. The sandbox denied asyncio's socket-pair wakeup for the aiosqlite worker. The completed run used a local-only anonymous-pipe wakeup through `PYTHONPATH`.
- Required-suite collection across PostgreSQL-marked integration files selected all four new properties. Ruff check and format check passed on both changed Python files.
- SQLite matched the model. Live PostgreSQL execution and its 15-second runtime target remain unverified here. The environment had no `TEST_POSTGRES_URL`, local server binary, or accessible Docker socket. No dialect bug was established and no production code changed.
