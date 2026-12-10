# Issue 3438 Round 4A — workflow execution and scheduling

The two suites cover 13 pytest cases. They exercise the workflow walker, persisted run and table state, local calendar calculations, and competing scheduler workers using SQLite. Four defects reproduced during this work.

| Boundary | Counterexample | Fix and regression |
| --- | --- | --- |
| Workflow cancellation | Cancel a manual run while it awaits a step. Its task raises `CancelledError`, but the SQLite execution still has status `running` and no finish time. | The service records the terminal failure and finish time before propagating cancellation. A second Workspace's concurrent run independently completes or reports its conversion error. Both tasks settle and the caller can only read its own run. |
| Workflow retry budget | A history step with `retry=-1` takes zero attempts. The walker can reuse the previous step's outputs and report success. | Clamp retries to 0–3, always taking the initial attempt. The test injects a step error and checks the exact trace and error for both stop and continue. |
| Cron weekday ranges | `1-7` in the weekday field is a valid ascending range. Normalizing 7 to Sunday 0 before expanding it caused an ascending-range error. | Expand numeric ranges first, then normalize Sunday. Generated ranges ending on Sunday are compared with eight successive dates from a Python ISO-weekday oracle. |
| Cancellation under scheduler load | Two claimed runs share one execution slot. Pausing the task and cancelling the queued run in the repository still allowed its action to execute after the first run released the slot. | Register the cancellable action before it waits for the slot. The timeout still starts on admission, and the worker retains the slot through completion. The regression cancels either the executing or queued run and checks the surviving delivery ID. |

## Coverage

- [Workflow suite](../../tests/unit_tests/workflow/test_workflow_execution_hypothesis.py) generates branching graphs with joins, including 32 successive decisions. It checks the exact path, rejects cycles, self-loops and missing endpoints before any step runs, and checks malformed, unknown and single-pass literal references. The loop oracle varies requested iterations, iteration limits and step budgets around the expected trace length, including a 501-item request. The existing nested-loop test also exercises the production 1,000-step cap.
- The workflow persistence tests check cancelled and surviving execution rows through separate Workspace contexts. A second model compares each real or simulated table mutation against an in-memory row map and attempts the same operation from another Workspace.
- [Schedule suite](../../tests/unit_tests/schedule/test_schedule_state_machine_hypothesis.py) checks month-end, leap-day and UTC date crossings using local wall times in four zones. One-shot reminders expire exactly at their instant. Cron schedules advance to the next year containing that date. Generated invalid cron fields must raise a validation error.
- Two to four engines share a file-backed SQLite scheduler repository. An admission barrier holds already-dispatched entries while a generated sequence pauses or resumes the schedule, deletes it, or cancels the reminder. The test checks executor calls and persisted runs after releasing stale entries and ticking again. A separate barrier tests explicit cancellation of an already claimed run. Pause prevents future claims; a surviving claim can still finish.
- The reminder API uses [application operations](../../src/langbot/pkg/api/application/reminders.py) and [ReminderService](../../src/langbot/pkg/api/http/service/schedule_reminder.py). The proposed controller path is absent in this checkout. Live HTTP, PostgreSQL and multi-process delivery were outside these unit runs.

## Verification

Tested the working tree based on `f3493b3a057b26475a36476b8a5d7fb41286be57` on Linux with Python 3.14.10, Hypothesis 6.170.27 and in-tree `sdk/src/langbot_plugin` 0.7.33. The sandbox denies sends on asyncio's local socket pair. For pytest, the existing temporary adapter uses a nonblocking pipe for event-loop wakeups from worker threads, including aiosqlite.

```bash
export PYTHONPATH=/tmp/langbot-r3a-wakeup
.venv/bin/pytest -q tests/unit_tests/workflow/test_workflow_execution_hypothesis.py \
  tests/unit_tests/schedule/test_schedule_state_machine_hypothesis.py
.venv/bin/pytest -q tests/unit_tests/workflow tests/unit_tests/schedule \
  tests/unit_tests/persistence/test_schedule_repository.py tests/unit_tests/platform/test_workflow_routing.py \
  tests/unit_tests/telemetry/test_workflow_assistant_usage.py tests/unit_tests/telemetry/test_workflow_chain.py
```

The focused run finished with **13 passed, 1537 warnings in 29.24s**. The related run, including those cases, finished with **430 passed, 3906 warnings in 70.25s (0:01:10)**. Neither run had skips or xfails. Both `.venv/bin/ruff check` and `.venv/bin/ruff format --check` passed for all six touched Python files. The module graph gate also passed.
