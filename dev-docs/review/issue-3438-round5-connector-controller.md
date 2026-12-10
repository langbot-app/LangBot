# Issue 3438 Round 5B — connector and pipeline concurrency

Two races reproduced on the original implementation. Both involved work that outlived its owner.

| Boundary | Reproduction and observed failure | Fix |
| --- | --- | --- |
| Core Plugin Runtime handler | An inbound action suspended after the reader dispatched it. Closing the peer let the reader exit while the action was still waiting. | Enable the in-tree SDK handler's connection-owned action cancellation. Disconnect now cancels and joins accepted actions before returning from the reader. |
| Message aggregator | Two sessions had pending debounce timers. Cancelling a drain during the first enqueue left the second buffer in the map with a finished timer. That session needed another arrival or an explicit flush to deliver its message. | Cancel each timer when claiming its batch. The drain snapshots buffer identities, so a timer can deliver a batch while the drain waits on another session. The drain joins that timer and leaves a replacement batch at the same key for its own debounce period. |

## What the tests exercise

- **Connector.** Two to four transport generations use the real Core handshake, reconnect loop and SDK action reader over in-memory JSON frames. Three callers wait behind each handshake while repeated reconnect requests contend for the same recovery task. Hypothesis varies reply order and which call remains in flight at disconnect. Every response carries its caller's token and generation. The tests inject expired, duplicate and unknown IDs, and deliver a late response to a retired handler while its ID is active on the replacement. They check caller outcomes, empty waiter maps, one disconnect notification per generation and the loop's task set after close. A separate inbound-action test gates the action body and checks that it has exited when the reader finishes.
- **Controller and QueryPool.** Generated schedules fill a real pool with work for three sessions. A gated pipeline records each entry while the test chooses an active worker to complete, cancel or fail. The expected occupancy comes from outstanding work per session and the two configured caps. The test compares all started IDs with admitted IDs and checks semaphore capacities, pool indexes and tasks after drain. Pipeline execution, Workspace binding validation and steering are isolated so the test can control worker lifetimes.
- **MessageAggregator.** Generated bursts exercise timer replacement, forced flush at the batch limit and drain of partial batches. A per-session input ledger predicts exact batch contents and order. Two controlled expiry schedules cover cancellation of the drain and a timer delivering while the drain waits, including a new batch arriving under the same key.

These are in-process tests. The connector tests use the in-tree SDK with inline JSON codec execution. Live Runtime subprocesses, network transports and real plugin workloads were outside the run.

## Verification

Linux working tree based on `db3bd0d35609157c738ca3aab87748dc23322a5f`, Python 3.14.10, in-tree `sdk/src/langbot_plugin` 0.7.33, Hypothesis 6.170.27. The focused tests ran directly. The sandbox denied sends on asyncio's local socket pair, which stalled an existing test awaiting a thread completion. The broader runs loaded a temporary pytest plugin from `/tmp` that capped selector waits at 1 ms. The application, test expectations and asynchronous worker threads ran normally under that adjustment.

```bash
.venv/bin/pytest -q tests/unit_tests/plugin/test_connector_lifecycle_hypothesis.py \
    tests/unit_tests/pipeline/test_controller_aggregator_hypothesis.py
PYTHONPATH=/tmp .venv/bin/pytest -p r5_asyncio_poll -q \
    tests/unit_tests/plugin/test_connector_*.py tests/unit_tests/pipeline/
PYTHONPATH=/tmp .venv/bin/pytest -p r5_asyncio_poll -q tests/unit_tests/plugin/test_handler*.py

files=(src/langbot/pkg/{pipeline/aggregator,plugin/handler}.py
       tests/unit_tests/{plugin/test_connector_lifecycle_hypothesis,pipeline/test_controller_aggregator_hypothesis}.py)
.venv/bin/ruff check "${files[@]}"
.venv/bin/ruff format --check "${files[@]}"
```

| Check | Result |
| --- | --- |
| New modules | 6 passed, 14 warnings in 1.85s |
| Connector glob and complete pipeline unit suite, including new tests | 1201 passed, 147 warnings in 61.57s (0:01:01) |
| Handler unit tests | 192 passed, 19 warnings in 5.33s |
| Ruff lint and format | Both passed on all four Python files |
