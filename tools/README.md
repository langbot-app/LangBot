# LangBot quality tools

Use these tools to run a backend regression, inspect evidence from an existing run, or evaluate a model-backed Pipeline. Run the commands from the repository root with the project's Python environment active.

For one behavior, start with the [focused pytest examples](../tests/README.md#find-a-focused-test-for-a-change). The `mock_llm` fixture uses the same HTTP server and scenario format as `tools.runners.mock_llm`. Use the CLI when the client runs outside pytest.

For LocalAgent, LangRAG, scheduled conversations or message adapters, use `python3 -m tools.runners.mutation_controls --base origin/master --list` to see the affected business rules and fixed faults. The [test effectiveness guide](../dev-docs/TEST_EFFECTIVENESS.md) covers reproduction, nearby cases and evidence review.

## Where code and tests live

The harness has three reusable layers. Dependencies point from cases to capabilities to base. [Runners](runners/) call those layers to execute suites or expose individual tools.

| Layer | Purpose |
| --- | --- |
| [`tools/base`](base/) | Shared HTTP, environment, log, mock model, and read-only ledger helpers |
| [`tools/capabilities`](capabilities/) | Workload generation, measurements, oracles, and evidence reports |
| [`tools/cases`](cases/) | Product-specific stimuli and expected outcomes |

[Profiles](profiles/), [fixtures](fixtures/), and [contracts](contracts/) supply inputs and define the behavior covered by the harness. [`tools/evaluation`](evaluation/README.md) owns public-dataset evaluation. [`scripts/gates`](../scripts/gates/) holds static repository checks. Product tests live in [`tests/`](../tests/README.md). For Agent and browser QA, use [`lbs` in `skills/`](../skills/README.md).

## Run a standalone tool

See [Agent regression checks](docs/agent-regressions.md) for deterministic LocalAgent replay, delivery faults, concurrent cancellation, and the Daily Endurance comparison.

Start a deterministic OpenAI-compatible test backend. In LangBot, point the Provider at `http://127.0.0.1:18080/v1` if Core runs on the same host, or use a host address reachable from Core's container. Use a test-only API key and select `mock-chat` for a basic generation check. [Mock models and fault injection](docs/mock-backends.md)

```sh
python -m tools.runners.mock_llm --port 18080 --record /tmp/langbot-mock-requests.jsonl
```

Scan a saved log with the allowlist, or check the public health and system-info endpoints against their latency budgets. Add `--strict` to make the log scan fail on findings outside the allowlist.

```sh
python -m tools.runners.log_scan --input /path/to/core.log \
  --allowlist tools/log_scan_allowlist.yaml --output .qa/log-scan
python -m tools.runners.control_plane_probe --backend-url "$LANGBOT_BACKEND_URL"
python -m tools.runners.mutation_audit --target tools/capabilities/gate.py \
  --test-cmd "pytest -q tools/tests/test_regression_gate.py -x" --output .qa/mutation-gate
```

Use the base helpers from Python. This validates a SQLite queue option and reads the highest ledger row ID from an existing Core database. The connection opens read-only.

```sh
python - <<'PY'
from contextlib import closing
from pathlib import Path

from tools.base.env import ledger_reference, validate_database_options
from tools.base.ledger import connect_readonly, high_water_mark

validate_database_options(database_url=None, sqlite_queue='on')
database = ledger_reference(None, Path('/path/to/core.db'))
with closing(connect_readonly(database)) as connection:
    print(high_water_mark(connection))
PY
```

## Run one regression case

On Linux, list the enabled cases, contract IDs and resource dependencies before preparing services. Use `--suite smoke` for the basic cases or `--suite scenarios` for expanded coverage. Only the execution command needs Docker, an installed `lbctl` and plugin dependencies.

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite smoke --list-cases
uv run --no-sync python -m tools.runners.regression_ci --suite smoke --case fallback429 \
  --plugins plugins --lbctl /path/to/lbctl --output .qa/fallback429
uv run --no-sync python -m tools.runners.regression_report diagnose .qa/fallback429
```

For disconnections, use `--suite scenarios --scenario-groups faults` on both list and run with `--case model.stream_disconnect` on the run. For a non-selectable case, follow its `reason` and run the group. Shared group turns, retrieval controls and cleanup stay enabled. A single-case report cannot pass a full suite gate.

The diagnostic command reads local evidence, prints JSON and exits nonzero on failure, missing evidence or a blocked environment. Check `first_failure`, `errors`, `evidence` and `reproduce`. Review the command and use a fresh output directory. Supply the same disposable PostgreSQL database through `LANGBOT_REGRESSION_DATABASE_URL` if applicable. Replay uses the current checkout and installed dependencies.

Independent pytest modules can run concurrently. Full-stack Docker regressions reserve one slot per Linux account on the machine and retain the dedicated-daemon check. If busy, queue the job or use a separate runner. Never remove another run's containers.

## Choose a workload

Use a disposable Linux environment with project dependencies installed for source-stack runs. Replace placeholder paths with your local inputs and give each run a new output directory. Source-stack runs use the supplied `lbctl`, local plugin sources, and Docker by default. [Source-stack setup and evidence](docs/regression.md#pr-smoke-gate)

Prepare a question plan, Pipeline profile, and API key before running evaluation. The VDB launcher requires a local plugin wheelhouse and an output directory outside the checkout. [Evaluation setup](evaluation/README.md) · [VDB setup](docs/vdb-benchmark-public.md#setup-and-run)

| Test type | Example command |
| --- | --- |
| Functional smoke | `python -m tools.runners.regression_ci --suite smoke --lbctl /path/to/lbctl --plugins plugins --output .qa/smoke` |
| Integration across Core, Runtime, and Box | `python -m tools.runners.regression_ci --suite isolation --lbctl /path/to/lbctl --plugins plugins --output .qa/isolation` |
| Load / mixload | `python -m tools.runners.regression_ci --suite endurance --mixload-profile tools/profiles/mixload-smoke.json --lbctl /path/to/lbctl --plugins plugins --output .qa/mixload` |
| Seeded fuzz | `python -m tools.runners.regression_ci --suite fuzz --fuzz-seed 20261201 --lbctl /path/to/lbctl --plugins plugins --output .qa/fuzz` |
| Soak | `python -m tools.runners.regression_ci --suite endurance --load-profile tools/profiles/arrival-soak.json --budget-seconds 1200 --lbctl /path/to/lbctl --plugins plugins --output .qa/soak` |
| Public-dataset evaluation | `python -m tools.evaluation.pipeline --plan /path/to/plan.json --profile /path/to/profile.json --output .qa/evaluation --api-key-env LANGBOT_API_KEY` |
| Vector database benchmark | `python -m tools.runners.vdb_benchmark_local --suite scifact --profile tools/profiles/vdb-public-scifact-smoke.json --plugin-wheelhouse /path/to/wheels --output /tmp/langbot-scifact` |
| On-demand mutation audit | `python -m tools.runners.mutation_audit --target <module.py> --test-cmd "pytest -q <test.py> -x" --output .qa/mutation` |

The [cross-component acceptance guide](../dev-docs/CROSS_COMPONENT_TESTING.md) maps product changes to required suites and explains CI tiers.

## Check changes to the tools

Run the tool suite with either pytest or the unittest discovery command used by CI, then run the boundary gate.

```sh
pytest tools/tests
python -m unittest discover -s tools/tests -p 'test_*.py'  # same suite
python scripts/gates/check_tools_boundaries.py
```

Some tool tests start local HTTP servers and require loopback sockets. Plain `pytest` discovers the product tests under `tests/`.

## Guides

- [Developer & Agent guide: using QA tools and wiring CI jobs](docs/adding-tests-and-jobs.md)

- [Regression suite profiles, diagnostics, and CI workload runbooks](docs/regression.md)
- [Configurable mixload](docs/mixload.md)
- [Mock backends and fault injection](docs/mock-backends.md)
- [Published plugin preparation and replay](docs/published-plugins.md)
- [Public VDB retrieval benchmark](docs/vdb-benchmark-public.md)
- [VDB upload and RAG memory benchmark](docs/vdb-benchmark-memory.md)
- [Public-dataset evaluation workflow](evaluation/README.md)
- [Mutation testing pilot (`gate.py`)](docs/mutation-pilot-gate.md)
