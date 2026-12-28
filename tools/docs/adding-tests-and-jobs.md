# Developer & Agent Guide: Using QA Tools and Wiring CI Jobs

When developing a feature in LangBot, **the feature PR owns its tests and CI job wiring**. Do not leave end-to-end tests, change-selection routing, or CI jobs for QA to backfill later, and do not write throwaway mock LLM servers or ad-hoc log greppers when standalone tools already exist.

## 1. Standalone Tools for Local Dev & Self-Test

Run from the repository root with the project Python environment (`.venv` / `uv run`):

| Need | Standalone command | Notes |
| --- | --- | --- |
| Zero-token OpenAI-compatible mock LLM (supports streaming, tool calls, faults) | `python -m tools.runners.mock_llm --port 18080 --record /tmp/mock.jsonl` | Point Provider base URL at `http://127.0.0.1:18080/v1`, model `mock-chat` (or load `--e2e-fixture tools/fixtures/mock_llm/e2e_local_agent.json`). |
| Scan backend logs for errors / tracebacks / 5xx | `python -m tools.runners.log_scan --input /path/to/core.log --findings-json` | Pure stdlib in `--findings-json` mode (zero PyYAML needed). Add `--allowlist tools/log_scan_allowlist.yaml --strict` for gate checks. |
| Probe live `/healthz` and `/api/v1/system/info` latency & contract | `python -m tools.runners.control_plane_probe --backend-url "$LANGBOT_BACKEND_URL"` | Depends only on `tools/base/`. |
| Inspect `RunLedger` read-only from SQLite/PostgreSQL | `tools.base.ledger.connect_readonly` + `high_water_mark` | Never mutates the Core database. |
| Audit whether your tests actually catch bugs in a critical module | `python -m tools.runners.mutation_audit --target <file.py> --test-cmd "pytest -q <test.py> -x" --output .qa/mutation` | Isolated overlay per mutant; never modifies your working tree. Use `--only M005 --repeat 2` to re-verify specific gaps. |
| Browser / WebUI verification | `(cd skills && ./bin/lbs suite plan browser-smoke)` | Reuses `mock_llm` and `log_scan` automatically. |

## 2. Wiring a New Feature or Subsystem into Tests & CI Jobs

Start with the [focused test map](../../tests/README.md#find-a-focused-test-for-a-change) and `python3 tools/ci_core_tests.py suggest --base origin/master` to find affected checks.

| What your PR changes | Required tests | Required CI / harness wiring |
| --- | --- | --- |
| Pure business logic or helper | `tests/unit_tests/<domain>/` | Already covered by `run-tests.yml` (no workflow edit needed). |
| Persistence, storage, API, or migration | `tests/integration/<domain>/` (+ migration check if schema changed) | Check `tools/ci_core_tests.py` & `.github/actions/classify-test-changes/classify.py` so your new path triggers the right integration/migration lane. |
| New cross-component subsystem (e.g., `workflow`, `scheduled tasks`, `box`, `runner`, new runtime bridge) | Real-process E2E test under `tests/e2e/test_<feature>_e2e.py` reusing `tools/base/fake_llm.py`, `tools/base/env.py`, and `tests/e2e/utils/config_factory.py` | 1. Register your package/test paths in `tools/ci_core_tests.py` and `.github/actions/classify-test-changes/classify.py`.<br>2. Add a dedicated workflow `.github/workflows/<feature>-e2e.yml` or job in `run-tests.yml` following the 4 CI invariants below.<br>3. Add matching selection assertions in `tools/tests/test_ci_selection.py`. |
| New public APIs, long-running flows, or load-sensitive paths | Domain case under `tools/cases/<domain>.py` + contract entry in `tools/contracts/regression_contracts.json` | Wire into `tools/runners/ci_scenarios.py` / `tools/profiles/*.json` (validated by `tools/profiles/profile.schema.json`) and, if daily-only, `.github/workflows/daily-endurance.yml`. |
| WebUI flow crossing Core or Debug Chat | [Installed browser acceptance](regression.md#installed-browser-acceptance) under `web/tests/daily/` | Add the exact Playwright title to `tests/daily/browser_cases.json` and run its feature group. Use `browser_pr` to verify PR coverage. |
| Agent-driven WebUI scenarios | Case/suite under `skills/skills/langbot-testing/` | Run `(cd skills && ./bin/lbs index && ./bin/lbs validate)`. |

### Four Repo CI Invariants for Any New Workflow / Job

Every workflow touching Core/Runtime is checked automatically by `tools/tests/test_ci_{workflows,telemetry,selection}.py`:

1. **Disable telemetry**: set `SPACE__DISABLE_TELEMETRY: 'true'` and `ANONYMIZED_TELEMETRY: 'False'` on service jobs.
   For Compose jobs in `docker/`, set `COMPOSE_FILE: docker-compose.yaml:compose.ci.yaml` and check the rendered Core environment before startup as in `test-dev-image.yaml`. Runner variables alone do not reach the container.
2. **Verify JUnit reports**: pass `--junitxml=<path>` to `pytest` and validate with `python tools/verify_junit.py <path>` (rejects empty/skipped-only runs).
3. **Scan service logs**: run `uv run --no-sync python -m tools.runners.log_scan --input <logs> --allowlist tools/log_scan_allowlist.yaml` so silent tracebacks/5xx fail the job.
4. **Keep `tools/` layers clean**: if your E2E test imports a file under `tools/`, add it to `E2E_TOOL_PATHS` in `.github/actions/classify-test-changes/classify.py`, and keep `tools/base -> capabilities -> cases -> runners` strictly downward.

## 3. Pre-PR Self-Check Commands

```sh
# 1. Affected product tests
uv run pytest tests/unit_tests/<domain> -q
uv run pytest tests/integration/<domain> -q

# 2. If you touched tools/, workflows, or change-selection
uv run pytest tools/tests/test_ci_selection.py tools/tests/test_ci_workflows.py tools/tests/test_ci_telemetry.py -q
uv run pytest tools/tests -q

# 3. Static architecture & lint gates
python scripts/gates/check_module_graph.py
python scripts/gates/check_storage_boundaries.py --strict-baseline
python scripts/gates/check_tools_boundaries.py
uv run ruff check src/langbot/ tests/ tools/ --output-format=concise
uv run ruff format src tools --check

# 4. If you touched skills/
(cd skills && npm run check)
```
