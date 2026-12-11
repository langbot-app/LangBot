# Issue 3438 Round 2B — webhook admission and provider faults

## Webhook admission

The unified HTTP Bot adapter previously reserved a key before it knew whether
the listener could accept the message. A full listener queue returned 503.
Retrying after capacity returned produced 409, even though no listener had run.
A busy sync session could consume an unrelated message's key in the same way.

The adapter now validates the event before reserving the key and releases the
reservation on a busy session or full queue. Both capacity regression cases
failed with the inherited admission method (409 on retry) and passed with the
fix (202 for async, 200 for sync).

The property tests exercise the Quart webhook dispatcher, public bot lookup,
signature verification, EBA conversion and listener dispatch. Two workspaces
reuse the same session and keys. Valid deliveries arrive with decreasing signing
timestamps. The tests check the listener's workspace, bot, launcher and message
ID against each receipt. A gated sync listener holds the first delivery open
while duplicates and a distinct event contend for the same session.

HTTP Bot uses two separate checks. The signature accepts clock skew up to and
including 300 seconds in either direction. The optional idempotency key prevents
repeat delivery within its retention window. An unkeyed, still-current signature
has no one-time-use guarantee. These tests end at listener dispatch and sync
reply collection. Workspace binding storage and the downstream pipeline are
outside the property tests.

## Provider faults

A scoped chat 429 and embedding 503 carry the configured Retry-After seconds
on the failing attempt. Exact-byte comparison against a complete SSE stream
covers cuts inside JSON and inside a UTF-8 character. The HTTP response reader
raises IncompleteRead with the expected prefix, and the subsequent attempt
completes. This wire-format check uses the real handler with an in-memory
transport. The TCP tests require a Linux environment that permits loopback
sockets.

## Quota-warning mutation audit

Base commit `1a35b3147e5fb64ccb889db3318390d5f658dba3`, Linux, CPython
3.14.10. The existing runner generated 74 AST mutants of
`src/langbot/pkg/cloud/quota_warning.py`. We sampled 13 distinct mutants
across scheduling, claims and percentage rendering, one fresh process per
mutant. The remaining 61 were unexecuted.

| Test selection | IDs executed | Killed | Survived | Baseline / total wall time |
| --- | --- | --- | --- | --- |
| Async quota threshold and failed-claim races | M002, M003, M009, M010, M024, M026, M028 | 5 | 2 | 8.63 s / 44.25 s |
| Quota warning email rendering | M019, M020, M021, M022, M038, M039 | 3 | 3 | 6.94 s / 28.16 s |

| Survivor | Behavior and test boundary |
| --- | --- |
| M003 | Inverts the 50,000-entry settled-cache pruning condition. The race tests check deliveries with a small cache. They do not observe pruning under load. |
| M024 | Allows a zero limit past the first scheduling guard. The reservation caller only schedules warnings for positive limits. |
| M019 | Evaluates the percentage division at a zero limit. The rendering test supplies a positive limit on both calls. |
| M021, M022 | Change the fallback percentage for nonpositive limits to 99 or 101. Neither rendering example enters that branch. |

Commands below reproduce the selections on a Linux host with normal asyncio
thread wakeups.

```sh
.venv/bin/python -m tools.runners.mutation_audit \
  --target src/langbot/pkg/cloud/quota_warning.py \
  --test-cmd 'pytest -q tests/unit_tests/agent/test_async_state_machines_hypothesis.py -k "quota_race or failed_warning_claim"' \
  --only M002,M003,M009,M010,M024,M026,M028 --workers 3 --timeout 70

.venv/bin/python -m tools.runners.mutation_audit \
  --target src/langbot/pkg/cloud/quota_warning.py \
  --test-cmd 'pytest -q tests/integration/api/test_workspaces.py::test_daily_quota_warning_email_render' \
  --only M019,M020,M021,M022,M038,M039 --workers 2 --timeout 90
```

In this sandbox the first async baseline timed out at 60 seconds with SQLite's
worker idle and the event loop waiting in select. The completed audit used
`pytest -p loop_tick` with a temporary fixture scheduling a timer every 5 ms
to wake the selector. Both baseline tests passed against real SQLite. The same
fixture ran for every async mutant. The rendering audit used ordinary pytest.

## Verification

The checkout used editable in-tree `langbot-plugin` 0.7.33. The four webhook
cases, three existing HTTP Bot test modules (tenancy, Agent boundary and reply
collapse), and the two in-memory mock test classes passed together with the
selector timer: **45 passed, 252 warnings in 69.09 s**.

Running both entire requested test files with plain `.venv/bin/pytest -q`
gave **2 failed, 10 passed, 14 warnings, 21 errors in 6.33 s**. All 23
non-passing cases stopped at TCP socket creation with `PermissionError`. The
new loopback truncation test is among those unverified cases. Ruff check and
format check passed on all four changed Python files. The module graph gate
also passed.
