# Issue 3438 Round 7A — SDK runtime state machines

Thirteen regression cases exercise the Plugin Runtime RPC reader and the Box session manager. The tests use three fixed seeds (7, 43, 3438), asyncio events and the existing SDK fixtures. The standalone SDK declares pytest and pytest-asyncio. Both new modules run without the Hypothesis plugin.

## Findings and fixes

| Boundary | Failure | Regression check |
| --- | --- | --- |
| RPC request admission | The reader used decoded values for dispatch and task indexing before checking their types. A second inbound request with a live sequence number could run the action twice and replace the original cancellation target. | Validate the integer sequence and string action at the reader. Keep the original task until completion. An outbound call can independently use the same number. The heartbeat authorization test now assigns its pings distinct IDs while the business lane is full. |
| Peer cancellation | Registering a cancel callback on an action without an envelope context treated an absent cancellation as a pending cancellation with context `None`. | The action reaches its wait point and the callback fires only after the peer requests cancellation. |
| Reconnection | A consumer paused at a stream yield retained its routing entry after disconnect. On resumption it could send an acknowledgement or cancellation for the old stream over the replacement connection. | Detach the old response routes at disconnect. A consumer paused at the acknowledgement boundary observes the disconnect, the replacement receives zero cleanup frames, and a new call gets its own response. |
| Box workspace capacity | Failed backend shutdown restored the fenced session but released its workspace slot. Another session could consume that slot while the first backend still owned its workspace. | Keep the reservation through failed cleanup and a cancelled retry waiter. Reuse it after backend stop and directory removal succeed. |

## State and filesystem checks

The RPC model starts 12 outbound calls, keeps an inbound action suspended, and resolves, fails or cancels each call in shuffled order. It compares the pending sequence set after each transition. Malformed JSON, missing fields, unknown IDs and late duplicate responses are interleaved with valid traffic. Disconnect checks cover pending unary calls, an indexed stream and an executing inbound action with cancel-on-close enabled.

The Box model runs 40 transitions per seed with three logical sessions competing for two slots. It compares the live model with the session registry, reservations, owned directories, backend start/stop balance and the contents of the same outbox path in each live session. A separate race queues a second execution on the first session while another session completes. Cancellation and backend timeout retire the first session and fence its queued caller. An ordinary backend exception permits reuse and subsequent explicit deletion.

File checks use real temporary directories. A recreated session rejects the old generation, an exported directory contains only the selected run's file, and invalid paths and symlink reads fail while the adjacent sentinel survives deletion. The new cases use the SDK fake execution backend and its inherited workspace file operations. The timeout case injects the backend's timed-out result.

## Verification

Linux, Python 3.14.10, pytest 9.0.3, editable in-tree SDK 0.7.33. The candidate was the working tree on `666d2631e3431d190508ca719afbee6d9a542c54`. This sandbox denied sends on asyncio's local socket pair. Direct async runs stalled. The completed runs used the existing temporary selector adapter, which caps the polling interval at 1 ms.

From the repository root, with `PYTHONPATH=/tmp/issue-3438-phase4-env` exported for this sandbox:

```sh
.venv/bin/pytest sdk/tests/test_runtime_io_state_machine.py sdk/tests/box/test_box_runtime_state_machine.py
.venv/bin/pytest -q sdk/tests/runtime/io/test_handler.py sdk/tests/runtime/io/test_stream_flow_control.py sdk/tests/runtime/io/test_heartbeat_admission.py sdk/tests/runtime/io/handlers sdk/tests/box/test_admission.py sdk/tests/box/test_runtime.py sdk/tests/box/test_network_workspace.py sdk/tests/box/test_directory_archive.py
.venv/bin/pytest tests/integration/plugin --required-suite sdk_core -q -rs
.venv/bin/pytest -q plugins/misc/HelloPlugin/tests/test_shared_runtime.py
.venv/bin/pytest -q plugins/Runner/LocalAgent/tests/test_sdk_runtime.py plugins/Runner/LocalAgent/tests/test_stream_consumption.py
(cd sdk && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 "$OLDPWD/.venv/bin/pytest" -p pytest_asyncio.plugin -p anyio.pytest_plugin -q tests/test_runtime_io_state_machine.py tests/box/test_box_runtime_state_machine.py)
```

| Run | Result |
| --- | --- |
| Both new modules | 13 passed, 1 warning in 1.80s |
| Existing SDK IO and Box selection | 525 passed, 9 warnings in 58.68s |
| Core required SDK contracts | 59 passed, 14 deselected, 134 warnings in 15.82s |
| HelloPlugin shared-runtime consumer | 3 passed, 7 warnings in 0.65s |
| LocalAgent SDK runtime and stream consumption | 2 passed, 10 warnings, 21 setup errors in 4.17s. The WebSocket server could not bind to loopback. |
| Both modules from the SDK directory with only asyncio and AnyIO plugins loaded | 13 passed, 1 warning in 1.71s |
| Ruff check and format check | Passed for all five touched Python files |

The SDK interpreter matrix, released-SDK compatibility, live Docker/nsjail/E2B and full HTTP-to-Runner-to-Box file delivery remain unverified.
