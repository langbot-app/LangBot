# Issue 3438 Round 7B — LocalAgent lifecycle tests

The 21 new cases found two bugs in the tool loop. Both regressions pass with the in-tree SDK on Linux. The full SDK runtime and dependency-admission checks still need a CI run.

## Fixes

- At the tool-iteration limit, the loop passed each normalized `ToolCallRequest` back through the raw provider decoder. The decoder generated a new ID, so the skipped tool result no longer matched the assistant's request. The limit path now uses the normalized request ID directly. The batch tests compare every result ID and its content in original request order, including duplicate IDs.
- A long string result containing a lone surrogate reached strict UTF-8 byte counting and turned a successful call into a tool error. A short string could carry the same invalid character into SDK serialization. The executor replaces surrogate code points with U+FFFD in model-facing string results and completion events before building previews. Valid Unicode and empty strings retain their contents.

## What the cases exercise

| Boundary | Inputs and observations |
| --- | --- |
| Tool batches | Two seeded batch sequences in serial and parallel, with both model modes. Each mixes malformed JSON, non-object JSON, an unknown name, duplicate IDs, and empty, Unicode, surrogate and 64 KiB outputs. The tests track outstanding executions by ID and name, compare Host dispatch to the authorized valid calls, and check source-ordered history. With a tool-only model and a limit of N batches, the model runs N+1 times and the last batch has zero dispatches. LocalAgent has no separate model-turn cap. |
| Provider streams | Three seeds split and interleave two calls' JSON arguments across chunks. The next model turn must receive both reconstructed tool results. EOF and a provider exception after a visible partial chunk each produce one failure, close the provider and discard the pending call. |
| Run controls | Events hold an active provider or both parallel tools open before the test changes the Host cancellation status or shortens the Host deadline. Each run must produce the specified terminal failure, close every started operation, and make no later model call. |
| Steering | Inputs arrive while a tool is blocked and while the final steering pull is blocked. The three model inputs show exactly when each message becomes visible and that neither is appended twice. |
| Box staging | A queued sandbox tool resumes after cancellation during attachment import. A successful retry installs the sandbox path. An expired source preserves the original file content and surfaces the import diagnostic. Both cases leave the plugin scratch directory empty. Host import is a fixture, so physical cleanup on a real Box backend remains outside this check. |
| Token fallback | A negative Host count activates estimation. Forty seeded text histories exercise empty inputs, orphan tool messages, control characters, lone surrogates and irregular provider metadata. Estimates cover the text length, repeat exactly and require only one Host call. |

## Reproduction and results

Tested working tree based on `666d2631e3431d190508ca719afbee6d9a542c54`. Core used Python 3.14.10, editable `sdk/src` (`langbot-plugin 0.7.33`), pytest 9.0.3 and pytest-asyncio 1.3.0. LocalAgent declares pytest, pytest-asyncio and Ruff as dev dependencies. The new module uses the standard library for input generation and synchronization.

Run from `plugins/Runner/LocalAgent/` with `export PYTHONPATH="$PWD"` and `bin="$(git rev-parse --show-toplevel)/.venv/bin"`.

| Command | Observed result |
| --- | --- |
| `"$bin/pytest" -q tests/test_localagent_state_machine_and_fuzz.py --tb=short` | 21 passed, 7 warnings in 2.85s |
| `"$bin/pytest" -q --ignore=tests/test_sdk_runtime.py --ignore=tests/test_shared_release.py --ignore=tests/test_shared_runtime.py` | 393 passed, 7 warnings in 7.78s |
| `"$bin/pytest" -q --ignore=tests/test_shared_release.py --tb=line` | 395 passed, 10 warnings, 38 errors in 9.36s. All 38 errors occurred at fixture setup when the sandbox denied a loopback bind. |
| `"$bin/pytest" -q` | Interrupted during SDK dependency admission. The isolated rerun of `tests/test_shared_release.py` also exceeded a 25-second process timeout. |
| `"$bin/ruff" check .` and `"$bin/ruff" format --check .` | Both passed across the plugin, with 39 files already formatted. |

A separate `uv sync --locked --extra dev` could not reach PyPI to install the locked SDK (0.7.23). Published-SDK compatibility remains unverified here.
