# Issue 3438, Round 5A — operation traces and workspace alerts

## Bugs reproduced and fixed

| Regression | Evidence before the fix | Change |
| --- | --- | --- |
| A trace disappeared when JSON metadata contained a lone Unicode surrogate. | The service accepted the record, but the writer logged a UTF-8 encoding failure and the workspace page contained zero of two expected rows. | The writer replaces unpaired surrogates with U+FFFD in payload text, resource IDs and deduplication material before hashing and insertion. Both recording entry points use this writer. |
| A recovery delivered to another alert worker left a bot-offline incident firing. | Worker A opened an incident. Worker B processed the recovery with empty local caches. SQLite still contained one firing row. | Recovery looks up the firing incident by workspace and fingerprint even on a worker that has never seen it. The conditional update counts only a successful resolution. |
| A second outage immediately after cross-worker recovery was lost. | After fixing recovery, worker A processed another failure inside the 30-second touch interval. The database still held only the resolved incident. | When the threshold permits opening, the worker checks that its cached incident still fires before suppressing a touch. It can open a new incident if the old one has resolved. |

## What the suites exercise

The trace suite creates a fresh SQLite file per example and sends two batches of concurrent producers through the service's queue and single writer. It reads the first page, appends another action in both workspaces, then completes the original filtered traversal and reads both full histories. Submitted resource IDs supply the membership oracle. Each page must have the expected size and total, strictly descending unique IDs and valid hashes. Adjacent rows across page boundaries must link to their own workspace predecessor. The suite checks redaction in raw SQLite text and decoded records, generated metadata, an 8,192-character value, bounded diffs and unreadable stored JSON.

The service exposes an offset cursor. The mid-traversal append keeps the filtered result set fixed. Offset pagination over a result set that gains new matching rows has no snapshot guarantee. Writer concurrency here covers producers sharing the production writer in one process.

The alerts state machine drives the public failure and recovery producers for two workers, two workspaces and two bot IDs. After every step it compares its expected firing set and incident history with the database, workspace-scoped incident lists and heartbeat usage counters. The bot-offline rule opens on one signal, so every transition has an exact oracle. SQL-boundary barriers force both workers to attempt the same insert or resolution. Events pause failure or recovery after the incident lookup to exercise both overlap orders. SQLite executes every statement and enforces the partial unique index.

## Local verification

Linux working tree based on `db3bd0d35609157c738ca3aab87748dc23322a5f`, Python 3.14.10, pytest 9.0.3, Hypothesis 6.170.27 and in-tree SDK 0.7.33. Each fixture uses SQLAlchemy with aiosqlite and a temporary database file. The sandbox denies sends on the asyncio socket pair, so pytest used the existing local pipe adapter for worker-thread wakeups. PostgreSQL RLS, cross-process trace writers and external notification delivery were outside this run.

```bash
PYTHONPATH=/tmp/langbot-r3a-wakeup .venv/bin/pytest -q \
  tests/unit_tests/test_operation_trace_*.py tests/unit_tests/test_workspace_alerts.py \
  tests/unit_tests/alerts/test_alerts_state_machine_hypothesis.py

files=(src/langbot/pkg/{operation_trace,alerts}/service.py
       tests/unit_tests/test_operation_trace_hypothesis.py
       tests/unit_tests/alerts/test_alerts_state_machine_hypothesis.py)
.venv/bin/ruff check "${files[@]}"
.venv/bin/ruff format --check "${files[@]}"
```

Pytest reported **71 passed, 4 warnings in 17.59s**. Ruff reported **All checks passed!** and **4 files already formatted**.
