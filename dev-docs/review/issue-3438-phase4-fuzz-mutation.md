# Issue #3438 Phase 4: HTTP fuzzing, SQLite skew and boundary mutations

Candidate: `b28156ec6f122322635f12532428f6475aff4166` plus the Phase 4 files and the user controller fix.
Linux, Python 3.14.10, pytest 9.0.3, Hypothesis 6.170.27; offline `.venv`.
SDK: `langbot-plugin` 0.7.33, imported from the checkout's `sdk/src/langbot_plugin`.
No sockets, providers or remote services were used.

## Results

| Check | Result |
| --- | --- |
| Focused HTTP and SQLite pytest run | **29 passed, 14 warnings in 8.74s** (27 HTTP, 2 SQLite) |
| Bootstrap repros before applying xfail | **3 failed**, each returning 500 rather than 400 |
| Existing reset-password, passkey edition gate and user/MCP boundary tests | **70 passed, 35 warnings in 3.56s** |
| Fresh OSS Workspace journey (account creation and login with real SQLite) | **1 passed, 72 warnings in 22.37s** |
| Vector mutation baseline | **21 passed** |
| AST mutation audit | **5 generated, 5 executed, 5 killed, 0 survived**, no timeouts/errors |
| Ruff check and format check (three new Python files) | Passed |

Ruff lint and format checks also passed on both Python files touched by the fix.

## HTTP coverage and limits

The tests mount production User, Pipelines, Bots, KnowledgeBase, LLMModels and
Workspaces router groups with production `BoundedJSONRequest` on a Quart app.
They use `app.test_client()` and exercise route decorators, JSON decoding,
permission checks, error mapping and Workspace ID guards. Hypothesis runs 20
bounded, deterministic examples per property/endpoint, plus explicit edge cases.
The client is cached per event loop to keep mounting overhead out of each example;
service call observations are cleared before every request.

Inputs include truncated JSON, non-UTF8 bytes, non-object JSON (including null),
wrong Content-Type, 64 KiB strings, generated Unicode/control characters,
arbitrary authorization values, malformed tokens, generated UUIDs and encoded
traversal paths. Additional properties cover malformed language field types and
attempts to replace a trusted Workspace ID through the resource path.

Assertions require clean 4xx responses, no protected sentinel, no traceback or
internal source/stack paths, and no protected service calls. Valid-token detail
requests for all five resource families are positive controls: they must return
200, expose the sentinel and call the expected service. These prevent missing
routes or an always-denying fixture from making isolation tests pass vacuously.

Identity resolution, membership discovery and resource services are explicit small
stand-ins, following the existing controller unit-test pattern. This is HTTP
boundary evidence, **not** JWT cryptographic validation, real membership/RLS
acceptance, or service/schema fuzzing with complete application startup. A denied
Workspace selector is rejected by the directory stand-in; the separate Workspace
resource-path property exercises the production current-Workspace guard.

## Initial account bootstrap fix

On an uninitialized instance, `POST /api/v1/user/init` previously returned HTTP
500 for `{}` (missing key) and for `null` or `[]` (invalid indexing). The
controller now requires an object with nonempty string `user` and `password`
fields before calling `create_user`. Invalid input returns HTTP 400 with code
`-1` and message `Invalid request parameters`. The service retains email
validation and the controller maps its validation error to the same response.

All three original request bodies now pass their clean-400 assertions with the
strict xfail marker removed.

## SQLite skew probe

Real SQLAlchemy/aiosqlite transactions run through `write_slot` and
`run_write_transaction` with production write queuing enabled, against temporary
file-backed databases. The main probe uses a four-connection pool, 16 then 64
simultaneous producers, all in one Workspace; 15 of each 16 target the hot session.
Each transaction inserts a unique receipt and atomically increments its counter.

An owned admission slot holds each burst until all producers queue. The probe
checks the waiter count and zero checked-out connections at that point, bounded
live asyncio tasks, drained waiters and no extra pending tasks after completion.
It verifies receipt IDs 0 through 79 exactly and counters **hot=75, cold=5**.
Unhandled lock/retry/timeout errors fail the test. Per-write latency must remain
under eight seconds; a fourfold burst must complete within `max(2 seconds,
12 * small-burst duration)`. This is a generous regression guard, not a throughput
benchmark or an asymptotic complexity claim.

A separate 32-waiter cancellation burst must drain admission and allow the next
real transaction to complete. No lost writes, unhandled lock errors or coroutine
leaks were observed. Multi-engine/process contention and PostgreSQL are untested.

## Targeted mutation audit

The original Phase 4 script walked AST nodes and generated one change at a time:
comparison boundaries (`==`/`!=`, `<`/`<=`, `>`/`>=`, and membership), `and`/`or`,
removal of `not`, and boolean constants. Each candidate runs in a disposable
symlink overlay with a private target module on PYTHONPATH. The original target
is never rewritten. Baseline failure aborts; pytest failures, survivors, tool
errors and timeouts are reported separately. Logs, JSON, elapsed times and diffs
are retained in the requested output directory. Commands use argv, not a shell.

For this target there are no equality/order comparisons, `and`, or boolean
constants to mutate; the five available sites were all executed once, each in an
independent pytest process. Total baseline plus mutant subprocess time was about
16 seconds. No surviving weak-assertion mutants were found in this operator set.

| ID | Original line | Mutation | Result / witness |
| --- | --- | --- | --- |
| M001 | 33 | `if not raw` → `if raw` | Killed: None handling and nonempty filter assertions |
| M002 | 35 | Remove `not` from dict type guard | Killed: valid implicit/explicit filters raise |
| M003 | 67 | `field_aliases or {}` → `field_aliases and {}` | Killed: alias mapping and None-alias cases |
| M004 | 71 | `resolved in supported_fields` → `not in` | Killed: keep/drop field assertions |
| M005 | 42 | `op not in SUPPORTED_OPS` → `in` | Killed: supported/unsupported operator tests |

This is a bounded mutation audit, not proof that all high-risk boundary mutations
or all vector behavior are covered. No test changes were needed in the existing
vector suite.

For new audits, use the repository’s [mutation runner](../../tools/runners/mutation_audit.py). It writes `mutation-report.json` and `mutation-report.md`. The table above records the original Phase 4 run.

## Reproduction and sandbox adaptation

The unadapted requested pytest command stalled in this restricted environment.
A standalone delayed `asyncio.to_thread` operation also stalled during loop
completion/shutdown; limiting selector blocking resolved both that reproducer and
the actual HTTP/SQLite tests. Thread-to-loop socket wakeups are the suspected
sandbox interaction, not a confirmed LangBot defect.

For verification only, `/tmp/issue-3438-phase4-env/sitecustomize.py` contained:

```python
import selectors

class PollingSelector(selectors.DefaultSelector):
    def select(self, timeout=None):
        return super().select(0.001 if timeout is None else min(timeout, 0.001))

selectors.DefaultSelector = PollingSelector
```

This adapter changes event-loop polling, not request handling, database drivers,
production admission or assertions. It is outside the checkout. The passing result
is conditional on this adapter; unadapted execution here is not a pass. Normal
Linux environments with working thread wakeups should run without it.

```bash
PYTHONPATH=/tmp/issue-3438-phase4-env .venv/bin/pytest tests/unit_tests/api/test_api_contract_fuzz_hypothesis.py tests/unit_tests/persistence/test_skewed_load_guard.py -q
PYTHONPATH=/tmp/issue-3438-phase4-env .venv/bin/pytest tests/unit_tests/api/test_user_reset_password.py tests/unit_tests/api/test_passkey_edition_gate.py tests/unit_tests/api/test_user_mcp_boundaries.py -q
PYTHONPATH=/tmp/issue-3438-phase4-env .venv/bin/pytest tests/integration/api/test_fresh_oss_workspace_journey.py -q
.venv/bin/python -m tools.runners.mutation_audit --target src/langbot/pkg/vector/filter_utils.py --test-cmd '.venv/bin/pytest tests/unit_tests/vector/test_filter_utils.py -q' --output /tmp/issue-3438-phase4-mutation
.venv/bin/ruff check src/langbot/pkg/api/http/controller/groups/user.py tests/unit_tests/api/test_api_contract_fuzz_hypothesis.py tests/unit_tests/persistence/test_skewed_load_guard.py
.venv/bin/ruff format --check src/langbot/pkg/api/http/controller/groups/user.py tests/unit_tests/api/test_api_contract_fuzz_hypothesis.py tests/unit_tests/persistence/test_skewed_load_guard.py
```

Local evidence: `/tmp/issue-3438-phase4-pytest.log` and
`/tmp/issue-3438-phase4-mutation/{report.json,baseline.log,M00*.log,M00*.diff}`.
The audit used the standard selector and did not need the adapter. Full Core,
Runtime/plugin transport, database tenancy and external backends were not run;
no merge-readiness claim is made for those boundaries.
