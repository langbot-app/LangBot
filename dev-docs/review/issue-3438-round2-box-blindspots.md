# Issue #3438 Round 2A — Box lifecycle and Pipeline recovery

## Raw execution left a Box session behind

A workspace handle can execute a command before calling `create_session()`. With the Docker backend selected, a handle named `raw` executed in `raw-backend-docker`. Its subsequent `cleanup()` requested deletion of `raw`, raised `BoxSessionNotFoundError`, and left the actual session, its directory, and its reservation alive. Both the successful-command and backend-exception cases reproduced this failure.

Core now gives the handle the resolved session ID immediately before dispatching the execution RPC. Cleanup can therefore address the allocated session even when execution raises before returning a result. The regression exercises both outcomes with a one-slot Runtime and checks the reservation table and workspace directory after deletion.

## Startup with an unknown outcome

The strict xfail in `test_unconfirmed_start_can_release_workspace_immediately` records a different lifecycle decision. If backend startup raises after the Runtime has allocated a private directory, the missing receipt leaves the Runtime unable to establish whether a backend consumer still uses it. The Runtime retains the directory and reservation as a fence. Immediate reclamation would require evidence that the consumer has stopped. This case remains open.

## Test boundaries

- The state machine uses the in-tree Box Runtime, the existing in-process client and a file-backed test backend. It compares three workspaces against a model with two global slots and one slot per workspace. It checks repeated creation, file contents under shared inbox/outbox names, scoped session listings, deletion, and shutdown.
- Event-gated tests cancel grant installation, interrupt backend startup, and overlap a competing allocation with execution or retirement. File tests check failed atomic replacement and cleanup after cancellation, a reported execution timeout, or an execution exception.
- Pipeline tests exercise command detection and dispatch with overlapping prefixes, mixed message components, cached settings, and streamed command results. Recovery tests build the real Pipeline query and binding, check rejection before a child is created, and run a resumed delivery against the stored quoted-message target. They cover the 1,000-event inclusive limit and rejection beyond the count and byte limits.
- Verification used Linux, Python 3.14.10, and the checkout's SDK 0.7.33 on base `1a35b31`. The sandbox blocks asyncio's socket-pair wakeup, so pytest used a temporary epoll polling limit for executor callbacks. Live Docker, nsjail, E2B, and HTTP-to-Runner delivery were outside this unit run.

The requested four-module pytest run finished with **39 passed, 1 xfailed, 98 warnings in 25.56s**. Ruff lint and format checks passed for both production modules and both test modules.

The expanded run including Box service, command, and recovery regressions finished with **2 failed, 180 passed, 1 xfailed, 122 warnings in 113.57s**. Both failures were parameterizations of `test_actual_localagent_and_sdk_do_not_replay_processed_followup`. They failed importing `pkg.agent_core.langbot` because this checkout lacks `plugins/Runner/LocalAgent`.
