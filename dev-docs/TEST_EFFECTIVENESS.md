# Checking that a regression test can detect a fault

The pilot covers LocalAgent, LangRAG, scheduled conversations (including external Runners) and message adapters. The [catalog](../tools/contracts/business_invariants.json) maps each user-visible promise to a component, source paths, representative tests and nearby cases to check. A link is a starting point. It makes no claim that a test covers every case.

## When changing one of these paths

1. Run `python3 tools/ci_core_tests.py suggest --base origin/master` with the actual PR base. Use `--paths <files...>` before editing. Inspect `invariants` alongside the existing suites. Include both sides of a move.
2. Pick the relevant promise and one way the same symptom could arise elsewhere. State the expected result independently of the implementation. Run the smallest realistic case that reaches the consumer. For a fix, keep evidence from the original, the fix and a neighboring case. Add a deterministic regression to the owning suite. Retain the seed and smallest failing input for generated cases.
3. Use the [cross-component guide](CROSS_COMPONENT_TESTING.md) for the affected boundaries. Paths in the catalog are repository-relative. Run plugin tests from the owning package using its test environment. Daily and E2E cases have their own prerequisites. Record anything unverified.
4. In the PR, name the rule, the observed output or state, the neighboring case and the test that fails when the fault returns. Update the catalog when a path, promise or test moves. The observation job can help with this evidence and is advisory.

| Start with | Also try | Read the result at |
|---|---|---|
| LA-01, tool ID arrives late | Split arguments, reverse completion order, change streaming mode | The next model request, including each call and its matching result |
| LA-01 and LA-03, final stream snapshot | Blank role or tool type, accumulated reasoning | Compare the streamed role with the completion, and tool types with the next model request |
| RAG-02 and RAG-03, QA indexing | Malformed first array, plain Q/A text, default and explicit counts | Check the requested number in the model prompt and the final parsed pairs |
| RAG-04, duplicated ranks | Drop an index or add numbers inside reasoning | Ordered, unique source passages and the remaining retrieval order |
| SCH-03, delivery already attempted | Change target, send progress, fail the tool, reverse completions | Recipient, ordered sends, persisted run and transcript |
| MSG-01, empty tool list | Omit the list, send a real tool turn, finish with a file only | Final payloads, edit and send counts, preview and stream cleanup |

## Reviewing overlapping tests

Start with the failure a caller could observe. Two tests that execute the same lines may protect different outcomes. For example, a successful command for an admin says nothing about the same sender in another workspace.

1. Identify the competing checks and their distinct inputs, assertions and environments. For a duplicate assertion implied by a stronger one, point to the surviving check. Keep a fast unit test when it isolates a rule that is hard to diagnose through a longer journey.
2. When the overlap is uncertain, run the focused suite before and after the proposed deletion. Replay the same historical defect or small, plausible fault in isolated copies of each revision. Verify the changed code was loaded, the expected behavior failed, and the restored suite passes. Keep a regression or move its assertion if only the old suite detects the fault.
3. For suspected refactor friction, try a behavior-preserving change such as expressing the same filter with different SQL. Check that the replacement still passes. A setup error, timeout or skip is inconclusive.
4. Check the usual selector still runs the surviving case. Record the cases compared, missed faults, false alarms and any change in runtime or required services. A small sample supports a decision about those cases only.

Prefer extending an existing real service path with distinguishable data. For a command lookup, put two principals or scopes in a disposable database and check the returned privileges. For a UI change, interact with the rendered controls. Use a controlled external provider for faults, and inspect requests only where the protocol or side effect is itself the contract.

## Replaying known faults

From a Linux checkout with the in-tree SDK, run `uv sync --dev --frozen`. Use a new output directory per execution. These examples use synthetic inputs without live platform accounts.

```bash
python3 -m tools.runners.mutation_controls --base origin/master --list
uv run --no-sync python -m tools.runners.mutation_controls --only S01,S07 --output .qa/schedule-controls
uv run --no-sync python -m tools.runners.mutation_controls --daily --workers 4 --output .qa/all-controls
uv run --no-sync python -m tools.runners.mutation_controls --explore SCH --seed example --limit 12 --output .qa/sample
```

[Fixed controls](../tools/contracts/mutation_controls.json) specify a function, a unique line, its replacement, one pytest node and an expected assertion message. Use a short stable message tied to the user-visible discrepancy. Verify that the new test passes on clean code, fails on the intended fault and passes after restoration. Check a stale anchor and an unrelated failure as negative examples. Keep the underlying regression in the normal suite.

The [workflow](../.github/workflows/test-effectiveness.yml) lists affected rules even when no fixed control applies. PRs run the affected subset of eight fast controls. Scheduled and full Daily journeys and manual observation runs exercise all twenty-two. Each runs baseline, fault and restoration in separate pytest processes in a private copy. The supervisor checks the executed node, loaded file, digest, JUnit and exit status. Only a passing baseline, the expected assertion on faulty code and a passing restoration earn `KILLED`. A failure in the supervisor still permits independent controls to run. The job reports its own findings without changing the existing merge or Daily requirements.

Open the run summary and the `mutation-evidence-*` artifact (14 days). Use `plan.json`, `results.json`, the per-control patch and each stage's `pytest.log`, `<id>-<stage>.log`, `pytest.xml` and `loaded.json`. The workflow verifies `supervisor.xml` and scans clean runtime logs. Only the fallback usage fixture permits one exact primary-provider traceback per clean stage. Fault logs intentionally contain failures. Missing stages after a timeout or setup failure remain unverified.

## What to do with a surviving change

* **Fixed fault survived.** Reproduce at the recorded revision. Check the loaded file and test first. Expand to the related suite, then exercise a concrete consumer input on both clean and faulty code. If another test detects it, repair the selection. If the behavior changes and the suite stays green, add a regression. If clean code violates the promise, check existing issues and preserve a minimal reproduction separately.
* **Stale anchor, skip, timeout, unexpected exception or failed restoration.** Keep the raw failure, correct the experiment and rerun. Exclude it from detection counts until resolved. Record cases with no observed business difference separately.
* **Exploratory result.** Daily rotates one component by UTC day and samples up to twelve other lines in the guarded functions. The seed, operator and patch are recorded. The nearest fixed test is a first probe. Review both `SURVIVED` and `TEST_FAILURE` with the same process. Repeat with the recorded component and seed. For a wider search use [mutation_audit](../tools/runners/mutation_audit.py) and the related suite. Its direct pytest mode checks imported code and JUnit, while custom commands report exit codes only. Keep exploratory findings separate from fixed detection counts.

Before proposing any required check, review at least seven completed scheduled Daily runs, all unexplained failures and overruns, and PR timing by affected component. Compare the PR critical path with and without the observation job (initial p95 budget of 120 additional seconds). Track selected, detected, survived and inconclusive counts separately. Report newly discovered gaps separately from replayed regressions. These samples cannot estimate a production defect rate. Any gate change needs a separate decision.
