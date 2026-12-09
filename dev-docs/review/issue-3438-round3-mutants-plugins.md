# Issue 3438 Round 3B — quota warnings, plugin upgrades and SQLite reclamation

All five quota-warning mutants that survived Round 2B were killed twice. The
plugin tests exposed one Marketplace failure-isolation bug. A malformed record
could prevent every later plugin in the operator's list from being checked.

## Quota warnings

The audit used the unchanged production module and three new tests. It generated
74 mutants, selected the five Round 2B survivors, and ran each in two independent
pytest processes. The original module passed all three tests. The runner
reported `KILLED=5`, with a 9.60 s baseline and 32.31 s total wall time.

| ID | Observed failure in the mutant |
| --- | --- |
| M003 | After a UTC date change, settling one workspace left 50,000 stale entries in the cache. The test also checks that an existing current-day entry survives pruning. |
| M019 | Rendering a zero limit raised `ZeroDivisionError`. |
| M021 | The zero-limit subject displayed 99%. |
| M022 | The zero-limit subject displayed 101%. |
| M024 | Scheduling with used=1 and limit=0 invoked the background warning once. |

The zero-limit cases exercise the renderer and scheduler directly. The current
reservation path only calls the scheduler for a positive limit. The M003 test
seeds a reachable process-cache state to exercise rollover in a single call.

```sh
.venv/bin/python -m tools.runners.mutation_audit \
  --target src/langbot/pkg/cloud/quota_warning.py \
  --test-cmd 'pytest -q tests/unit_tests/cloud/test_quota_warning_boundaries.py' \
  --only M003,M019,M021,M022,M024 --workers 2 --repeat 2 --timeout 90 \
  --output /tmp/3438-round3b-audit
```

## Plugin packaging and upgrades

- Generated filenames and binary payloads round-trip through the SDK packager
  in a nested ZIP. The package contains only the selected plugin directory.
  A separate case round-trips a legacy CP437 filename.
- Traversal and symbolic-link entries fail before extraction. Other cases
  cover empty and truncated ZIPs, a missing manifest and a member over the
  128 MiB budget. The size test supplies oversized directory metadata without
  allocating a large payload.
- The operator sweep test holds two workspace upgrades open concurrently, checks
  their workspace contexts and the concurrency limit, and injects persistent
  failure in one of six installations. Five upgrades complete. The next sweep
  repairs the sixth, and a third sweep makes zero upgrade calls.
- Two regression inputs reproduce the Marketplace bug. A JSON response with
  `plugin: null` raised `AttributeError`, and an invalid response encoding
  raised `UnicodeDecodeError`. The metadata reader now skips each malformed
  response and returns the compatible version of the next plugin.

## SQLite

Generated databases vary page size, discarded records and initial freelist size.
The checks cover an empty freelist, full reclamation, an idle second round,
physical size after a truncating WAL checkpoint, and exact retained rows after
reopening. Separate connections hold a reader snapshot and an uncommitted
writer during maintenance. After the writer commits, reclamation finishes and
the reader sees the update when it starts a new transaction.

An injected error after the first committed vacuum batch leaves a partially
reclaimed database. The next borrower of the single pooled connection sees its
original busy timeout. A later round clears the freelist, preserves the retained
row and passes SQLite's integrity check.

## Verification scope

Linux, CPython 3.14.10, SQLite 3.54.1, editable in-tree SDK 0.7.33, worktree
based on `a222577f93bcbdeb73829298eb256faa603f9157`. Archive success cases run
the real SDK packaging subprocess. Marketplace tests use an in-process HTTP
transport and a stateful connector double. SQLite tests use local files and
independent database connections. Production E2E coverage percentages have
not been remeasured.

The combined run passed **39 tests with 14 warnings in 19.54 s**. Two earlier
runs using a per-test wakeup timer stalled during SQLite integration teardown
and were interrupted. The completed run capped selector waits at 1 ms across
the pytest process because this sandbox denies socket-pair wakeups. All three
new modules and both existing regression modules ran in that process.

```sh
PYTHONPATH=/tmp/3438-r3b-pytest timeout 160 .venv/bin/pytest -p selector_tick \
  -o faulthandler_timeout=35 -q \
  tests/unit_tests/cloud/test_quota_warning_boundaries.py \
  tests/unit_tests/plugin/test_github_archive_and_upgrade_hypothesis.py \
  tests/unit_tests/plugin/test_marketplace_upgrade.py \
  tests/unit_tests/persistence/test_sqlite_reclamation_hypothesis.py \
  tests/integration/persistence/test_sqlite_reclamation.py
```

On a Linux host with normal asyncio wakeups, run the same five files with
`.venv/bin/pytest -q`. Both `.venv/bin/ruff check` and
`.venv/bin/ruff format --check` passed on all four changed Python files.
The module graph gate also passed under the project interpreter.
