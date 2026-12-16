# Agent regression checks

Use these checks before changing the runner, dispatch, permissions or event storage. The test suites use synthetic inputs and local services. They leave model-provider accounts out of the comparison.

## Replay a fixed conversation

Run the same [behavior test](../../plugins/Runner/LocalAgent/tests/test_behavior_replay.py) and its host fixture in both LocalAgent directories with the same Python and SDK. Use two separate checkouts. Copy the test module into an older disposable checkout if it predates this test. Check that both versions support the fixture before interpreting a difference.

```sh
(cd "$BASE/plugins/Runner/LocalAgent" && "$PYTHON" -m tests.test_behavior_replay --record "$RESULTS/base.json")
(cd "$CANDIDATE/plugins/Runner/LocalAgent" && "$PYTHON" -m tests.test_behavior_replay --record "$RESULTS/new.json" --compare "$RESULTS/base.json")
```

Each run checks independent expectations for streaming and non-streaming history compaction, ordered tool calls, follow-up acknowledgement, an empty follow-up and cancellation before delivery. The record captures model inputs, tool arguments, output events and usage. A historical expectation failure remains a failure even when comparing two identical recordings. This fixture exercises the plugin interface. An in-process runner from before the plugin migration needs a separate adapter and does not support every scenario.

## Check delivery and revocation

Run from the repository root in the indicated environment.

```sh
(cd sdk && uv run python -m pytest tests/runtime/io/test_rpc_delivery.py)
uv run python -m pytest tests/integration/plugin/test_artifact_live_bridge.py -k concurrent_revocation
```

The SDK tests inject faults between two real handlers on an in-memory link. An outstanding request loses its connection both when a write was dropped and when only the reply was dropped. The caller cannot infer the outcome from the disconnect. An independent ledger read after reconnect distinguishes the two cases and checks that reconnect did not repeat the write. The test covers in-flight deduplication. An application retry with a new request ID has separate semantics.

The Core test pauses four admitted writes at the artifact service, revokes the installation grant on a second replica sharing SQLite and checks records, bytes and cleanup. It also exercises another installation and the same plugin in another Workspace. The gate precedes the service's final permission check. It cannot roll back a write already committed.

Runner and SDK CI also run three fixed mutations, each in a temporary copy. Run them manually with the corresponding project's test interpreter.

```sh
(cd plugins/Runner/LocalAgent && uv run --extra dev python ../../../scripts/gates/check_agent_mutations.py delivery steering)
(cd sdk && uv run python ../scripts/gates/check_agent_mutations.py duplicate)
```

Both selected modes must pass, fail by assertion when the fault is present, and pass after restoration. A missing anchor, skip, timeout, import error or surviving mutant fails the check. Update the anchor and demonstrate the same failure when refactoring the guarded condition. Use [mutation audit](mutation-pilot-gate.md) for broader exploratory runs.

## Cancel an active tool

The standard `isolation` suite cancels one debug stream while another conversation is active. For a local Docker daemon and PostgreSQL test database, use this additional load profile in a private QA environment.

```sh
LANGBOT_QA_CANCEL_PRESSURE=1 python -m tools.runners.regression_ci \
  --suite isolation --database-url "$TEST_POSTGRES_URL" \
  --lbctl "$LBCTL_BIN" --plugins plugins --output .qa/isolation-pressure
```

Before closing the stream, the test observes a running tool and 19 active neighboring Runs. It checks their persisted time intervals again at the close timestamp and verifies each reply, model request and terminal state. The original container ID and exec ID must show an unsuccessful exit before the delayed marker command could finish. The ordinary suite also checks the replacement and the marker after the deadline. A missing Docker event or insufficient overlap fails the experiment. This test assumes the harness and Docker daemon share a clock. It cannot detect arbitrary external side effects.

In `gate/suite/cases.json`, `close_to_terminal_ms` measures the stored terminal timestamp. `cancel_observed_ms` includes polling and independent verification. `old_box.close_to_box_stop_ms` measures the original container's lifetime after close. This is one real cancellation. Cancellation poll counts in mixed load do not measure time to stop an active tool.

## Compare Daily Endurance runs

Each mixed request must reconcile across HTTP, the mock model, the owning Run and its ordered event stream. The successful turn has exactly one completed message and one terminal event. The scripted Box turn also requires two ordered, paired commands. Post-terminal host audit records are allowed. A disconnected debug stream can instead be finalized by the host with a cancelled status.

```sh
python -m tools.runners.endurance_baseline "$BASE_RUN" "$NEW_RUN" \
  --backend postgresql --profile tools/profiles/nightly-pressure.json --output comparison.json
```

Specify `sqlite` for the SQLite lane. Each input is a run root containing `gate/` and `plugins/` or a downloaded lane artifact. Compare identical untraced profiles. For a short local run, supply the actual profile JSON to both the load generator and the comparator.

Scheduled and extended untraced Daily jobs compare each phase to the latest eligible earlier scheduled Daily on the default branch. A successful run qualifies. If the run failed elsewhere, both mixed jobs and the combined coverage and performance job must have succeeded. Runs predating that gate require the original coverage dashboard job instead. A failed or incomplete comparison cannot advance the rolling reference.

The workflow selects artifacts per database, including partial reruns. Hosted comparisons ignore ephemeral host names and require the same architecture and CPU count. Missing evidence, a failed business gate, a changed workload, or fewer than 30 successes per scenario and phase makes the verdict `INCOMPLETE` and fails the job.

| Metric | Regression threshold |
| --- | --- |
| Sent / planned, successful RPS including drain | More than 10% lower |
| Dispatch rate in the second half of a sustained phase of at least 900 seconds | More than 10% lower |
| Per-scenario HTTP P95 | More than 20% higher |
| Core, Runtime and Box peak RSS and cooldown tail median RSS | More than 10% higher |
| Core GC milliseconds per successful request in a sustained phase | More than 15% higher |

The report warns about unmet target RPS even when the relative comparison passes. It reports short-phase GC changes separately because one collection can cross a phase boundary. A legacy baseline without any process GC counters produces a warning. A missing candidate counter or a counter reset invalidates the comparison.

A rolling comparison can miss gradual degradation. To freeze a reference or change the workload, set the repository variable `DAILY_PERFORMANCE_BASELINE_RUN_ID` to an earlier completed scheduled Daily from the default branch with passing mixed evidence on both databases. This overrides rolling selection. The run must remain in the latest 50 completed scheduled runs with unexpired artifacts. Clear the pin after a successful comparison to return to the rolling baseline.

### Docker Box RSS comparison during the observation period

Scheduled and extended untraced mixed runs on SQLite and PostgreSQL record two measurements in parallel. The existing three-second process-tree peak and cooldown checks still decide the job and baseline eligibility. A failed peak check still blocks promotion. Core, Runtime, container checks and load generation are unchanged.

The second measurement reads only the Box process tree from Linux procfs once per second. Each phase stores `box-rss.jsonl` beside `resources.jsonl`. To collect it locally, set `LANGBOT_QA_BOX_RSS_SHADOW=true` on the Docker Endurance run. Compare the two artifacts with the same command above. The job summary and the `box_rss_shadow` section of each database report show what the proposed rule would have decided.

- During load, including drain, compare the largest mean of 30 consecutive one-second samples. Move the window forward one sample at a time. Reuse the existing median over the final 30 seconds of cooldown.
- A rise above 10% in either sustained or cooldown RSS gives `REGRESSION`. If only a raw peak rises above 10% at either cadence, the result is `WARN`. Inspect the recorded peak time, process count and root RSS to distinguish a larger Box process from overlapping CLI children.
- `NO_BASELINE` means the reference lacks one-second evidence. Keep the candidate measurements for the next comparison. Missing candidate data, gaps, invalid timestamps, a changed process identity or an incompatible primary comparison give `INCOMPLETE`. Never substitute the old three-second samples.

The mixed job's observation table shows current peaks and the highest 30 s mean even when a plugin or workload change prevents comparison. The additional verdict is advisory. Review disagreements on both databases before switching gates. Use the explicit pin to hold a known reference while investigating a shadow-only change.
