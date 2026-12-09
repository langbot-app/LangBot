# Issue #3438 Phase 2 async state machines

The tests exercise the working tree based on `b28156e` (upstream `edf73dee3b`) with file-backed SQLite. Each Hypothesis example has a fresh database, event loop, and virtual clock. The race tests use asyncio events or barriers at the real write, lock, or delivery boundaries.

- **Execution leases.** Runner claims provide exclusive, token-fenced ownership per run. Host liveness scopes are keyed by Host and Workspace, so several Hosts can legitimately register in the same Workspace. The tests exercise both contracts.
- **Run ledger.** Terminal attempts reject ordinary transitions back to running or queued. External queue retry explicitly opens a fresh attempt on the same run ID and retains history. Host recovery creates another run and updates the source's recovery pointer. Cancel ACK replay preserves the original ACK and sequence.
- **Daily message quota.** A fixed entitlement and virtual UTC midnight drive real reservations, pipeline admission, and durable warning claims. The tests substitute the final delivery call and exercise it with both success and a transient failure.

## Recovery created before Host scope registration

| | Behavior |
| --- | --- |
| Expected | A committed running recovery attempt can be found and marked failed by lease maintenance after its Host stops renewing. The source retains its terminal outcome. |
| Before the fix | The recovery attempt stays `running` after its lease expires. The Workspace has no matching Host scope, so a surviving Host's maintenance tick skips it. |

Create and finalize a Host run, advance one lease period, and let maintenance retire its idle scope. Call `create_recovery_run` on that terminal source and stop before the background orchestrator starts. Advance one more lease period and run maintenance as a different Host.

`create_recovery_run` previously attached a lease directly to the child. The recovery dispatcher commits the child before it schedules the worker that reaches normal journal initialization. The fix reads the source Workspace and awaits scope registration before starting the recovery write transaction, matching `create_run`. The transaction still checks the source status and recovery pointer before creating a child, preserving concurrent retry protection. A registration failure prevents the child commit. [Recovery registration](../../src/langbot/pkg/agent/runner/run_ledger_store.py#L670-L683), [normal registration](../../src/langbot/pkg/agent/runner/run_ledger_store.py#L157-L164), [recovery dispatch](../../src/langbot/pkg/agent/runner/run_recovery.py#L183-L201), [expired scope scan](../../src/langbot/pkg/utils/execution_lease.py#L486-L496).

## Concurrent warning claim suppresses delivery retry

| | Behavior |
| --- | --- |
| Expected | After the first send fails and clears its database claim, the next accepted reservation can retry the warning. |
| Before the fix | The warning attempts delivery once, at 8/10. Usage reaches 10/10 with zero successful deliveries. |

Use a daily limit of 10. Reserve the eighth message and pause its warning task inside delivery, after it has committed the claim. Reserve the ninth message and let its warning task lose the claim. Return `failed` from the first delivery, wait for it to clear the database claim, and reserve the tenth message.

The losing task previously added the Workspace and day to the process-local settled cache. The fix returns on claim loss without populating that cache. Only the winning task settles after successful delivery or a permanent outcome such as missing recipients. A failed delivery clears its database claim so a later accepted reservation can retry. The database compare-and-set still permits one successful delivery under concurrent reservations. [Schedule guard](../../src/langbot/pkg/cloud/quota_warning.py#L130-L137), [claim and delivery handling](../../src/langbot/pkg/cloud/quota_warning.py#L140-L150), [reservation hook](../../src/langbot/pkg/cloud/message_quota.py#L38-L50).

## Verification

Both regression cases now assert passing behavior, with their strict expected-failure markers removed. The deterministic quota race verifies one successful delivery at the warning boundary, and the transient-delivery race verifies a successful retry at 10/10. The recovery case verifies that a different Host reaps the expired child while retaining the source outcome.

Verification runs on Linux with Python 3.14.10, Hypothesis 6.170.27, pytest 9.0.3, the in-tree SDK, and real file-backed SQLite. The sandbox rejects the socket send used by asyncio's thread wakeup. A temporary `sitecustomize.py` outside the checkout substitutes `os.write` on the existing wakeup descriptor. It is loaded through `PYTHONPATH=/tmp/langbot-3438-asyncio-wakeup`.

The initial six-file run returned **90 passed, 2 failed, 3655 warnings in 72.92s**. Both failures were `ModuleNotFoundError: No module named 'pkg'` in the existing LocalAgent consumer test, parametrized with `leased=False` and `leased=True`. This checkout has no `plugins/` tree. Adding `/home/youhuanghe.yhh/workspace/langbot-master-live/plugins/Runner/LocalAgent` to `PYTHONPATH` made both cases pass, **2 passed, 14 warnings in 5.84s**. That dependency is a sibling source snapshot with no Git metadata available for version verification.

The complete six-file rerun with that dependency available returned **92 passed, 3520 warnings in 67.43s**, exit code 0. All 10 state-machine and deterministic race tests passed, with zero skips or expected failures.

```sh
export PYTHONPATH=/tmp/langbot-3438-asyncio-wakeup:/home/youhuanghe.yhh/workspace/langbot-master-live/plugins/Runner/LocalAgent
.venv/bin/pytest tests/unit_tests/agent/test_async_state_machines_hypothesis.py tests/unit_tests/test_execution_lease.py tests/unit_tests/test_execution_lease_scopes.py tests/unit_tests/agent/test_run_recovery.py tests/unit_tests/test_workspace_alerts.py tests/unit_tests/test_workspace_subscription_limits.py -q
.venv/bin/ruff check src/langbot/pkg/agent/runner/run_ledger_store.py src/langbot/pkg/cloud/quota_warning.py tests/unit_tests/agent/test_async_state_machines_hypothesis.py
.venv/bin/ruff format --check src/langbot/pkg/agent/runner/run_ledger_store.py src/langbot/pkg/cloud/quota_warning.py tests/unit_tests/agent/test_async_state_machines_hypothesis.py
```

Ruff lint reports `All checks passed!` and formatting reports `3 files already formatted`. The module graph gate also passes with `.venv/bin/python scripts/gates/check_module_graph.py`.
