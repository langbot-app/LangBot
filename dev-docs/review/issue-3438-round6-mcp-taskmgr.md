# Issue 3438 Round 6B — MCP contracts and task shutdown

## Findings

Two lifecycle regressions failed on the original checkout.

- Cancelling a workspace task before its first event-loop turn cancelled the outer task and left the supplied coroutine in `CORO_CREATED`. The shared detached-task helper now owns the supplied coroutine through cancellation, including when a transaction commit gate delays execution. The regression checks coroutine state after draining.
- `AsyncTaskManager.wait_all()` took a single snapshot. When a user task joined after the wait began, the wait could finish while that task was still releasing resources. The manager now checks for pending tasks after each batch. The regression holds the late task inside its cancellation handler and checks that releasing it lets the wait finish.

## Contracts exercised

The MCP properties POST to the real stateless `/mcp` ASGI mount in process. Each example gets a fresh SQLite database with two workspaces’ pipeline rows and hashed active and revoked keys. Tests use the production key service, ApplicationAPI authorization, tenant scopes and pipeline SQL. The fixture supplies execution bindings and stubs the bot-binding and runtime-removal hooks. SQLite exercises application-level workspace predicates. PostgreSQL RLS and network deployment are outside this run.

Malformed JSON, invalid RPC envelopes, unknown tool names, incorrect argument types and an overlength artifact ID must produce protocol or tool errors. Identifier inputs include generated UUIDs, arbitrary Unicode, the nil UUID and a string containing NUL and newline. Each response is checked for server errors and Python traceback disclosure. A reader can fetch its pipeline, a writer can delete its own pipeline, and the writer receives “Resource not found” for reads and deletes targeting the neighboring pipeline. Missing and revoked credentials receive HTTP 401. No MCP implementation change was needed for these cases.

The task state machine advances a private event loop one turn at a time. It generates user and system workers across two instances, two workspaces and two placement generations. Futures drive success or failure, and cleanup takes up to three extra turns. The model checks cancellation by ID and through workspace/generation-filtered lookup against the expected owners. After each step it compares live loop tasks with manager tracking. After application-scope cancellation and a bounded drain it checks that every coroutine closed, no live tasks remain, and the configured two-entry completion history is respected. The drain assumes cooperative cancellation.

## Verification

Linux checkout `24af1639ba41597bd99bbe7de46d50df1e118302` contains the import of upstream `5e9ecf7fd7`. Local edits were tested with Python 3.14.10, Hypothesis 6.170.27 and editable in-tree `langbot-plugin` 0.7.33.

The sandbox rejects writes to asyncio’s wakeup socket pair. A standalone aiosqlite connection stalled under the default selector. For pytest here, a temporary plugin capped each epoll wait at 5 ms so SQLite worker completions could run. On an unrestricted Linux host, use the commands below directly. In this sandbox pytest also used `PYTHONPATH=/tmp` and `-p r6b_loop_poll`.

```bash
.venv/bin/pytest -q tests/unit_tests/core/{test_taskmgr,test_taskmgr_state_machine_hypothesis,test_app_shutdown}.py \
  $(rg --files tests/unit_tests/api | rg '/test_[^/]*mcp[^/]*\.py$' | sort)
.venv/bin/pytest -q tests/unit_tests/persistence/test_tenant_uow.py -k 'detached or after_commit'
.venv/bin/pytest -q $(rg --files tests/unit_tests/{provider,schedule} | rg '/test_[^/]*mcp[^/]*\.py$' | sort)
files=(src/langbot/pkg/core/{task_boundary,taskmgr}.py
       tests/unit_tests/{api/test_mcp_contract_fuzz_hypothesis,core/test_taskmgr_state_machine_hypothesis}.py)
.venv/bin/ruff check "${files[@]}"
.venv/bin/ruff format --check "${files[@]}"
.venv/bin/python scripts/gates/check_module_graph.py
```

- The MCP API and core lifecycle selection reported 166 passed, 417 warnings in 41.47s.
- The persistence selection reported 6 passed, 125 deselected, 24 warnings in 4.58s.
- The additional provider and schedule selection reported 24 failed, 120 passed, 14 warnings in 4.08s. All 24 failures occurred in external MCP client tests while binding a local TCP listener on 127.0.0.1. Their real-network behavior remains unverified in this sandbox.
- Ruff lint, the four-file format check and the module graph gate passed.
