# Mutation Testing Pilot: `tools/capabilities/gate.py`

Side-channel test-quality pilot (T14) auditing whether `tools/tests/test_regression_gate.py` catches real behavioral regressions in `tools/capabilities/gate.py` (`supervise()`).

## Scope & Method

- **Target module**: `tools/capabilities/gate.py` (140 lines)
- **Test command**: `.venv/bin/pytest -c pytest.ini -o pythonpath= tools/tests/test_regression_gate.py -q --tb=line -x`
- **Execution environment**: `ob-186` (`obrde.dev-ym11`), Python 3.14.10, `pytest 9.0.3`, isolated per-mutant directory overlays, 6 concurrent workers, 15s per-mutant timeout.
- **AST operators applied**: comparison flips (`==`/`!=`/`<`/`<=`/`>`/`>=`/`in`/`not in`/`is`/`is not`), boolean operators (`and`/`or`), arithmetic (`+`/`-`), boolean literals (`True`/`False`), integer boundary offsets (`±1`), and `if` condition negation.
- **Product code changes**: None (pure test additions in `tools/tests/test_regression_gate.py`).

## Summary

| Metric | Before | After (+6 tests) |
|---|---:|---:|
| Unique AST mutants generated | 62 | 62 |
| Baseline (`tools/tests/test_regression_gate.py`) | 11 passed | 17 passed (2/2 independent runs) |
| Killed | 35 (56.5%) | 49 (79.0%) |
| Survived (`VERIFIED_GAP` → killed 2/2) | 14 | 0 |
| Survived (`NO_NEW_TEST_JUSTIFIED`) | 12 | 12 |
| Timeout (`15s` cap, reported separately) | 1 (`M032`) | 1 (`M032`) |
| Wall time | 52.1s (full 62) | 54.5s (27 × 2 independent runs) |

## Verified Behavioral Gaps (`VERIFIED_GAP`, all killed 2/2)

| Behavioral gap | Mutants killed (2/2) | Contract / invariant basis | Added test |
|---|---|---|---|
| Nested private (`0o700`) output creation & fail-closed refusal on existing directory | `M014`, `M015`, `M017` | `supervise()` must never mix stale evidence from a pre-existing output dir and creates private (`0o700`) directories | `test_gate_creates_private_nested_output_and_refuses_existing_directory` |
| Relative `elapsed_seconds` in resource samples & `0` peaks when PID sampling fails | `M046`, `M057`, `M058` | Sample timestamps are relative to run start (`0 <= elapsed <= total`), and failed PID snapshots default peaks to `0` | `test_gate_samples_record_relative_elapsed_and_zero_peaks_on_missing_pid` |
| `0` resource peaks when process exits before any sample is recorded | `M053`, `M054` | Empty sample stream must still report `0` for `rss_bytes`, `threads`, and `open_fds` | `test_gate_records_zero_resource_peaks_when_process_exits_without_samples` |
| Non-`SIGKILL`/`SIGTERM`/`SIGINT` signal classification including `-1` (`SIGHUP`) | `M050`, `M055` | Negative return codes outside special-cased signals classify as `signal_<signum>` | `test_gate_classifies_sighup_as_signal_1` |
| Corrupt `actions.jsonl` tolerance during trace indexing (`allow_corrupt=True`) | `M030` | Mid-write truncated lines in `actions.jsonl` must be counted as `corrupt_lines` rather than crashing gate finalization | `test_gate_indexes_corrupt_actions_file_without_failing` |
| Custom-named `*.inflight.jsonl` discovery with and without recovered actions | `M005`, `M028`, `M029` | First discovery loop must register non-`actions.jsonl` files both when actions are recovered and when an already-flushed `.jsonl` accompanies an empty `.inflight.jsonl` | `test_gate_registers_custom_named_inflight_journals_with_and_without_recovery` |

## Remaining Mutants (`NO_NEW_TEST_JUSTIFIED` & `TIMEOUT`)

| Mutants | Line | Status | Rationale |
|---|---:|---|---|
| `M032` | L28 | `TIMEOUT` (2/2, 15.0s) | `budget - (now - started)` → `budget + (now - started)` makes remaining budget grow monotonically, causing the timeout test to hang until the 15s harness cap. Recorded separately as `TIMEOUT`, not counted as an assertion kill. |
| `M012` | L108 | `SURVIVED` (`NO_NEW_TEST_JUSTIFIED`) | `rglob("*.inflight.jsonl")` yields distinct paths, so `actions_path not in seen_action_paths` is always `True` on first visit; mutating `and` → `or` is behaviorally equivalent unless two inflight files map to the same stem. |
| `M023`, `M033` | L69, L29 | `SURVIVED` (`NO_NEW_TEST_JUSTIFIED`) | Exact floating-point equality (`<=` vs `<`) on `time.monotonic()` is unreachable in real wall-clock runs without brittle clock mocking. |
| `M035`, `M043`, `M047`, `M059`–`M062` | L29, L53, L55 | `SURVIVED` (`NO_NEW_TEST_JUSTIFIED`) | Internal polling cadence / `process.wait` timeout clamping (`0..1s`); fixing exact sleep intervals would over-specify an unpromised implementation detail. |
| `M048`, `M049` | L88 | `SURVIVED` (`NO_NEW_TEST_JUSTIFIED`) | JSON indentation width (`indent=2` → `1`/`3`) is pretty-print formatting, not a semantic contract. |

## Recommendation

- **Keep mutation testing out of PR-blocking CI**: even a single 140-line module takes ~52s across 6 workers, and equivalent/cadence mutants require human/agent triage.
- **Use on demand / scheduled audits** for high-leverage gate, permission, and ledger modules where silent false-passes are costly (e.g., `tools/base/log_scan.py`, `tools/base/ledger.py`, `tools/base/cleanup.py`, and core persistence/auth invariants).
