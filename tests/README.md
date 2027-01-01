# LangBot Test Suite

This directory contains the LangBot backend test suite, including unit tests,
integration tests, startup E2E tests, and container-backed Box runtime tests.

## Find a focused test for a change

`python3 tools/ci_core_tests.py suggest --base origin/master` inspects the
branch diff, staged, unstaged and untracked files. Pass the actual PR base.
For a proposed change use `--paths src/langbot/pkg/platform/botmgr.py`
instead of `--base`. The command returns JSON recommendations with reasons.
It reads local refs and never executes the suggested checks.
For the four pilot areas, see the [business rules and fault replays](../dev-docs/TEST_EFFECTIVENESS.md) in the `invariants` recommendations.

From the repository root on Linux, run `uv sync --dev --frozen` once. Pick a
pytest node below and run `uv run --no-sync pytest -q -rs <node>`. For one
parameter variant, list IDs with `uv run --no-sync pytest --collect-only -qq <node>`,
then quote the full ID including brackets.

| Change | Pytest node | What to verify |
| --- | --- | --- |
| Scripted HTTP models | `tests/unit_tests/provider/test_mock_llm_fault_amplification.py::test_mock_llm_recovery_is_isolated_per_server` | Two servers using the same scenario each fail once, recover, and record only their own requests. |
| HTTP retry budget | `tests/unit_tests/provider/test_mock_llm_fault_amplification.py::test_http_faults_have_one_shared_retry_budget` | Wire attempt counts and 429/503 recovery match the shared budget for both streaming and ordinary replies. |
| Interrupted stream | `tests/unit_tests/provider/test_mock_llm_fault_amplification.py::test_partial_progress_never_restarts_retry_budget` | After partial output, a stall or disconnect raises an error with one HTTP attempt and no final chunk. |
| LocalAgent timeout renewal | `tests/e2e/test_local_runner_fake_provider.py::test_progress_renews_local_agent_tool_loop` | The run outlasts its original timeout, completes both tool calls and records the extended deadline in SQLite. |
| Tool results | `tests/e2e/test_local_runner_fake_provider.py::test_local_runner_executes_authorized_tool_loop_through_host_action` | The next model request includes the tool result. Tool events precede message and run completion. |
| RAG context | `tests/e2e/test_local_runner_fake_provider.py::test_local_runner_retrieves_authorized_rag_context_through_host_action` | The fake knowledge base receives the expected query and the retrieved text reaches the model. |
| Customer support | `tests/e2e/test_knowledge_customer_journey.py` | Revise a returns policy and verify the evidence reaching the scripted model through automatic, on-demand and disabled lookup. Uses LocalAgent and LangRAG with no vector store. |
| Shared provider concurrency | `tests/e2e/test_local_runner_fake_provider.py::test_local_runner_shared_provider_counts_and_group_history` | Token counts overlap, eight conversations retain their own history across two turns, and all 16 runs complete. |
| Scheduled external replies | `tests/e2e/test_external_runners_protocol_e2e.py::test_scheduled_conversation --required-suite external_runner_protocol` | Dify, Coze and n8n receive a group task or continue a private chat. Match the outbound instruction, user, persisted Run and one signed callback. Requires the wheelhouse below. |
| Adapter delivery | `tests/unit_tests/platform/test_line_eba_adapter.py tests/unit_tests/platform/test_openclaw_weixin_client.py tests/unit_tests/platform/test_telegram_eba_adapter.py` | LINE acknowledges before a listener finishes and pushes to the intended user. Weixin retries the endpoint returned on the wire. Telegram keeps ordinary replies in their group and forum replies in their topic. |
| Signed HTTP Bot | `tests/e2e/test_runner_plugin_runtime.py::test_http_bot_plugin_lifecycle` | Check routing, plugin enablement and the reply from the installed QA Runner. |
| LocalAgent commands | `tests/e2e/test_local_agent_commands.py::test_session_model_and_retry` | Check the selected model and exactly one extra request on retry. |
| Embedding and memory | `tests/e2e/test_longterm_memory_processor.py::test_local_agent_memory_tools_without_pipeline` | Verify memory after restarting Core using deterministic HTTP embeddings. |
| Workflow command | `tests/e2e/test_workflow_e2e.py::test_workflow_command_and_webhook_triggers` | Check the actual OneBot reply and the workflow execution. |
| Docker Box | `tests/integration/box/test_outbox_export.py::test_root_owned_output_exports_from_reused_box_without_cross_run_leaks` | Check the exact bytes, ownership and cleanup of files across two runs. |
| SQLite migration | `tests/integration/persistence/test_migrations.py::test_populated_historical_data_upgrade_downgrade_upgrade` | Row counts and updated plugin settings survive an upgrade, downgrade and second upgrade. |

### Add a scenario

- **HTTP** — [`backend = mock_llm(scenarios)`](utils/mock_llm.py) starts a loopback server per call. Use `mock_llm()` for the built-in faults or pass a [model-to-scenario mapping](../tools/docs/mock-backends.md). The URL in `backend.base_url` includes `/v1`. Check `backend.records(expected=n)` after the response. It waits for at least `n` records and returns all rows so extra attempts stay visible.
- **LocalAgent** — In a synchronous test under `tests/e2e/`, call [`local_agent.run(probe)`](e2e/utils/local_agent.py) with an async `probe(ap)`. Use `await inject_llm_model(ap)` for scripted responses or `await inject_mock_llm(ap, backend)` for real LiteLLM HTTP.
- **Tools** — Use `tools = inject_fake_tools(ap, monkeypatch)` to retain Host schema conversion. Check `tools.calls` and the next model input as in the [tool loop and renewal tests](e2e/test_local_runner_fake_provider.py).
- **Retrieval** — `kb = inject_knowledge_base(ap, *texts)` returns ordered chunks, or no hits when called without texts. Check `kb.retrieve_calls` and `model_input_texts(model)`. Keep the expected evidence out of the question.
- **HTTP Bot** — Under `tests/e2e/`, request [`qa_runner`](e2e/utils/runner_runtime.py) directly and unpack `client, token = qa_runner`. The fixture installs the QA plugin. Use [`send_bot_text`](e2e/utils/http_bot.py) for signed replies or async receipts. For your own plugin, request `runner_client` and use `init_and_auth`, `install_plugin` and `wait_for_runner`.
- **Box** — Use [`async with docker_box(app, tmp_path) as box`](utils/box.py) for real container execution. Use `make_app(logger)` and `make_query()` for a lightweight Host and a query with an existing run binding. The SDK Runtime runs in process. For a separate Runtime and TCP file transfer use the [network plugin contract](e2e/test_network_file_plugin_runtime.py).
- **State** — Each probe boots a fresh Core. Runtime and SQLite data persist within a module. Give independent conversations distinct IDs. Use `with local_agent.ledger() as db:` to read persisted events.

These examples use no vendor credentials. The Box example needs Docker, the
`python:3.12-alpine` image and a non-root Linux user. LocalAgent needs a source
checkout with `plugins/`, loopback and access to plugin wheels. For offline runs,
`LANGBOT_PLUGIN_PYPI_INDEX_URL` can point to a local package index.

A skip leaves the behavior unverified. For broader acceptance, choose the
[cross-component suite](../dev-docs/CROSS_COMPONENT_TESTING.md) or use the
[regression tools](../tools/README.md) for workloads and fault injection.

### Daily-only regressions

See [Daily user journeys](../tools/docs/regression.md#daily-user-journeys-and-real-clock-stability)
for the explicit selectors, installed Agent Team tests, failure controls,
evidence and the long real-clock soak. Heavy cross-component replays run outside PR checks.

### External Runner inputs and scheduled delivery

In `plugins/Runner/`, run `python -m pytest tests/test_external_schedule.py tests/test_input_attachment_refs.py::test_host_image_upload` with the Runner test environment. The Runner workflow exercises these contracts with the in-tree SDK on affected PRs and also checks the released SDK outside PRs. The image tests distinguish an older Host's inline payload from a newer Host's original attachment read by reference.

For the installed-plugin checks, follow [External Runner protocols](../.github/workflows/external-runner-protocol.yml) to prefetch the wheelhouse. Set `LANGBOT_PLUGIN_WHEELHOUSE` to its absolute path and `LANGBOT_EXTERNAL_RUNNER_PROTOCOL_E2E=1`. Run the scheduled target above from the repository root. It starts Core, Runtime and loopback protocol simulators. Daily runs the full protocol file once, requires all 15 scheduled conversations (three Runners across five session scenarios) and records coverage. Use the manual scheduled-only input for a focused replay. A missing, skipped or failed scheduled case fails the selected job.

## Quality Gate Layers

LangBot uses a layered quality gate system for developers and CI:

| Layer | Command | What it runs | When to use |
|-------|---------|--------------|-------------|
| **Quick** | `make test-quick` or `bash scripts/test-quick.sh` | Ruff lint + Unit tests + Smoke tests | Before every commit |
| **Fast Integration** | `make test-integration-fast` or `bash scripts/test-integration-fast.sh` | SQLite/API/Pipeline integration (no external services) | Before PR, weekly |
| **Backend E2E** | `uv run --python 3.12 pytest tests/e2e -q --tb=short` | Starts a real LangBot process with minimal config | Before release, CI |
| **Box Integration** | `uv run --python 3.12 pytest tests/integration/box -q --tb=short` | Real Box sandbox/runtime integration | Before Box/runtime changes, CI |
| **Frontend E2E** | `cd web && pnpm test:e2e` | Playwright smoke tests with mocked backend and Space APIs | Before web changes, CI |
| **Installed WebUI** | `uv run --no-sync pytest tests/daily/test_browser_journeys.py --required-suite browser_pr` | Chromium, Core, SQLite, installed plugins and loopback models | PR browser worker, after building Web |
| **Local coverage** | `make test-coverage` or `bash scripts/test-coverage.sh` | Unit, smoke and fast integration with an 18% floor | Investigate a coverage change |
| **Full Local** | `make test-all-local` | Quick + Integration + Coverage | Before major changes |

**Note**: PostgreSQL migration tests and slow tests are NOT in local default
gates. They run in separate CI workflows. See [installed browser acceptance](../tools/docs/regression.md#installed-browser-acceptance)
for the feature matrix, test dependencies and receipt checks.

### Developer Workflow

```bash
# Daily: Quick self-test
bash scripts/test-quick.sh

# Before PR: Full local gate
make test-all-local

# Or run each layer separately:
bash scripts/test-quick.sh           # ~2 min
bash scripts/test-integration-fast.sh # ~3 min
bash scripts/test-coverage.sh         # ~8 min
uv run --python 3.12 pytest tests/e2e -q --tb=short
uv run --python 3.12 pytest tests/integration/box -q --tb=short
cd web && pnpm test:e2e
```

### Coverage Baseline

Use the report from the revision under review. The floor guards against broad
regressions. Investigate uncovered paths where a plausible failure could change a
result, permission, side effect or recovery action. A line hit cannot tell you
whether an assertion would catch that failure.

### Source quality reports

The primary full unit + smoke run records line and branch coverage and
enforces the 18% **line** threshold on Python 3.14 for scheduled runs and
3.12 for PRs and manual runs. Coverage Gate only checks the prerequisite
job results; it does not rerun tests. The `source-quality-reports` artifact contains
coverage JSON/XML and Ruff C901 complexity JSON/Markdown, including changes
against the PR base. Complexity is reported without a pass/fail threshold.

To generate the same reports locally:

```bash
uv run pytest tests/unit_tests/ tests/smoke/ --cov=langbot --cov-branch --cov-report=json
uv run python scripts/test-complexity.py --coverage-json coverage.json --base-ref origin/master
```

The complexity scope includes all `src/langbot/**/*.py`, including vendored
libraries. Nested function ranges overlap; missing coverage is reported as
unknown. Measurements must use coverage from the same checkout.

## Important Note

Due to circular import dependencies in the pipeline module structure, the test files use **lazy imports** via `importlib.import_module()` instead of direct imports. This ensures tests can run without triggering circular import errors.

## Structure

```
tests/
├── __init__.py
├── factories/                    # Shared test factories
│   ├── __init__.py              # Factory exports
│   ├── app.py                   # FakeApp factory
│   ├── message.py               # Message/query factories
│   ├── provider.py              # FakeProvider factory
│   └── platform.py              # FakePlatform factory
├── integration/                  # Integration tests (real resources)
│   ├── __init__.py
│   ├── api/                     # HTTP API tests
│   │   ├── __init__.py
│   │   └── test_smoke.py        # API smoke tests
│   ├── box/                     # Box runtime and MCP process tests
│   ├── pipeline/                # Pipeline stage-chain tests
│   │   ├── __init__.py
│   │   └── test_full_flow.py    # Full flow integration
│   └── persistence/             # Database/persistence tests
│       ├── __init__.py
│       └── test_migrations.py   # Alembic migration tests
├── e2e/                          # Real LangBot startup E2E tests
│   ├── conftest.py
│   ├── test_startup.py
│   └── utils/
├── smoke/                        # Smoke tests (quick validation)
│   └── test_fake_message_flow.py
├── unit_tests/                   # Unit tests
│   ├── box/                      # Box module tests
│   ├── config/                   # Configuration tests
│   ├── pipeline/                 # Pipeline stage tests
│   │   └── conftest.py          # Shared fixtures and test infrastructure
│   ├── platform/                 # Platform adapter tests
│   ├── plugin/                   # Plugin system tests
│   │   └── test_handler_actions.py # Action handler tests
│   ├── provider/                 # Provider tests
│   │   ├── test_session_manager.py # SessionManager tests
│   │   └── test_tool_manager.py    # ToolManager tests
│   ├── rag/                      # RAG tests
│   │   └── test_file_storage.py   # File/ZIP storage tests
│   ├── storage/                  # Storage tests
│   │   └── test_s3storage.py      # S3StorageProvider tests
│   ├── vector/                   # Vector tests
│   │   └── test_vdb_filter_conversion.py # VDB filter tests
│   └── telemetry/                # Telemetry tests (rewritten)
├── utils/                        # Test utilities
│   ├── __init__.py
│   └── import_isolation.py      # sys.modules isolation for circular imports
└── README.md                     # This file
```

## Test Factories

The `tests/factories/` package provides reusable test factories:

```python
from tests.factories import (
    FakeApp,          # Mock application
    FakeProvider,     # Fake LLM provider
    FakePlatform,     # Fake platform adapter
    text_query,       # Create text query
    group_text_query, # Create group query
    command_query,    # Create command query
)

# Create fake app
app = FakeApp()

# Create query with text
query = text_query("hello world")

# Create fake provider that returns specific response
provider = FakeProvider().returns("test response")

# Create fake platform for outbound capture
platform = FakePlatform()
await platform.reply_message(query.message_event, reply_chain)
outbound = platform.get_outbound_messages()
```

See `tests/factories/__init__.py` for all available factories.

## Test Architecture

### Choosing the test boundary

- For a pure rule, use a focused unit test with independent expected values.
- For behavior spanning components, start at a public entry point and exercise
  the real collaborators. Use isolated data and check the response and relevant
  side effects. Keep the real database dialect when the behavior depends on it.
- Use a browser for interactions such as editing, navigation or reconnecting.
  Cover additional business combinations at the service boundary when possible.
- Reuse [factories](factories/) for inputs and controlled providers for external
  services. Avoid teaching a mock the answer that the test should verify.
- Before adding another case, identify what failure it alone would catch.
  [Compare overlapping tests](../dev-docs/TEST_EFFECTIVENESS.md#reviewing-overlapping-tests)
  before removing a regression or moving it between suites.

See [provisioned dependency contracts](../dev-docs/DEPENDENCY_CONTRACT_TESTS.md) for
the real compiled CLI, pinned official plugin identity helpers, and embedded
SeekDB CI jobs, including local prerequisites and verification boundaries.

## Running Tests

### Quick self-test for developers

For local branch validation without real provider keys:

```bash
make test-quick
```

or

```bash
bash scripts/test-quick.sh
```

This runs:
1. Ruff lint check
2. Unit tests
3. Smoke tests

Suitable for quick validation before committing.

### Using the test runner script
```bash
bash run_tests.sh
```

This script automatically:
- Activates the virtual environment
- Installs test dependencies if needed
- Runs tests with coverage
- Generates HTML coverage report

### Manual test execution

#### Run all unit tests
```bash
uv run pytest tests/unit_tests/ --cov=langbot --cov-report=xml --cov-report=term
```

#### Run specific test module
```bash
uv run pytest tests/unit_tests/pipeline/ -v
```

#### Run specific test file
```bash
uv run pytest tests/unit_tests/pipeline/test_bansess.py -v
```

#### Run with coverage
```bash
uv run pytest tests/unit_tests/pipeline/ --cov=langbot --cov-report=html
```

#### Run specific test
```bash
uv run pytest tests/unit_tests/pipeline/test_bansess.py::test_bansess_whitelist_allow -v
```

### Using markers

```bash
# Run only unit tests
uv run pytest tests/unit_tests/ -m unit

# Run only integration tests
uv run pytest tests/integration/ -m integration

# Run integration tests excluding slow ones
uv run pytest tests/integration/ -m "not slow" -q

# Skip slow tests
uv run pytest tests/unit_tests/ -m "not slow"
```

### Running integration tests

Integration tests validate real system behavior with actual database/network resources.

```bash
# Run all integration tests (excluding slow ones)
uv run pytest tests/integration/ -m "not slow" -q

# Run SQLite migration integration tests
uv run pytest tests/integration/persistence/test_migrations.py -q --tb=short

# Run API smoke integration tests
uv run pytest tests/integration/api/test_smoke.py -q

# Run pipeline full-flow integration tests
uv run pytest tests/integration/pipeline/test_full_flow.py -q

# Run with verbose output
uv run pytest tests/integration/ -v
```

Note: Integration tests use:
- Temporary databases (tmp_path) for persistence tests
- Fake app/services for API tests (no real provider/platform)
- Fake runner/provider for pipeline tests (no real LLM API)
- Do not require external services

### Running migration tests locally

SQLite migration tests can be run locally without any external dependencies:

```bash
# SQLite migration tests (uses tmp_path, no external DB needed)
uv run pytest tests/integration/persistence/test_migrations.py -q --tb=short
```

PostgreSQL migration tests require an external PostgreSQL database:

```bash
# PostgreSQL migration tests (requires PostgreSQL service)
# Tests are marked as slow and skipped if TEST_POSTGRES_URL is not set
TEST_POSTGRES_URL=postgresql+asyncpg://user:pass@localhost:5432/test_db \
    uv run pytest tests/integration/persistence/test_migrations_postgres.py -q --tb=short

# Or skip by default (no PostgreSQL available)
uv run pytest tests/integration/persistence/test_migrations_postgres.py -q --tb=short
# Output: SKIPPED (TEST_POSTGRES_URL not set)
```

Note: PostgreSQL tests are **not** included in fast integration gate because they:
- Require external PostgreSQL service
- Are marked with `@pytest.mark.slow`
- Need `TEST_POSTGRES_URL` environment variable

A separate **PostgreSQL Contract Tests** job provisions a disposable database for
pipeline admission, RAG recovery, migration convergence, and timestamp/lease contracts.
See [the PostgreSQL contract guide](../dev-docs/POSTGRES_CONTRACT_TESTS.md) for scope,
local commands, and remaining optional prerequisites.

CI workflow `.github/workflows/test-migrations.yml` runs:
- SQLite tests in `test-migrations-sqlite` job (fast, no external services)
- PostgreSQL tests in `test-migrations-postgres` job (uses PostgreSQL service container)

### Running pipeline integration tests locally

Pipeline full-flow integration tests validate real stage interactions:

```bash
# Run pipeline integration tests (uses fake runner, no real LLM API)
uv run pytest tests/integration/pipeline/test_full_flow.py -q --tb=short

# Run with coverage for pipeline modules
uv run pytest tests/integration/pipeline \
    --cov=langbot.pkg.pipeline.preproc.preproc \
    --cov=langbot.pkg.pipeline.process.process \
    --cov=langbot.pkg.pipeline.respback.respback \
    --cov-report=term -q
```

These tests:
- Use `FakeRunner` class to simulate LLM responses without real API calls
- Import real `PreProcessor`, `MessageProcessor`, `SendResponseBackStage` stages
- Validate stage chain: PreProcessor → Processor → SendResponseBackStage
- Test prevent_default, exception handling, and full message flow
- Do not require real LLM provider keys

### Running backend E2E startup tests

Backend E2E tests start a real LangBot process with a generated minimal
`data/config.yaml`, SQLite database, local storage, and embedded Chroma path.
They do not require provider keys or external services.

```bash
uv run --python 3.12 pytest tests/e2e -q --tb=short
```

These tests verify startup orchestration, migrations, API route registration,
and the minimal no-LLM startup path. The E2E process manager disables ambient
proxy variables for subprocess startup and uses direct localhost HTTP clients,
so local proxy settings should not affect the health checks.

### Running Box integration tests

Box integration tests exercise the real sandbox runtime path, including command
execution, session persistence, managed process WebSocket attachment, and
cleanup behavior.

```bash
uv run --python 3.12 pytest tests/integration/box -q --tb=short
```

These tests require a working Docker or Podman runtime. In CI, the dedicated
Box integration job checks Docker availability before running the tests.

### Running frontend E2E tests

The default Playwright project starts Vite and uses fixtures in `web/tests/e2e`.

```bash
cd web
pnpm test:e2e
```

For changes that cross the WebUI and Core boundary, run the installed browser
tests from the repository root on Linux. These start an isolated Core and Plugin
Runtime per feature. The local model checks the messages it actually receives.

```bash
uv sync --dev --frozen
(cd web && pnpm install --frozen-lockfile && pnpm exec playwright install chromium && pnpm build)
uv run --no-sync pytest tests/daily/test_browser_journeys.py --required-suite browser_pr -q
```

Use `daily_browser` for the full [feature manifest](daily/browser_cases.json).
The separate Runner startup and public API key checks have their own fixtures.

### Known Issues

Some tests may encounter circular import errors. This is a known issue with the current module structure. The test infrastructure is designed to work around this using lazy imports, but if you encounter issues:

1. Make sure you're running from the project root directory
2. Ensure dependencies are installed: `uv sync --dev`
3. Try running a simple test first to verify the test infrastructure works

## CI/CD Integration

Tests are automatically run on:
- Pull request opened
- Pull request marked ready for review
- Push to PR branch
- Push to master/develop branches

Core requires Python 3.11.5 or later within Python 3. Most Core PRs run affected
tests on 3.12. Broad PRs split the full 3.12 run into three parallel jobs.
Compatibility PRs also run smoke and security on 3.11, 3.13 and 3.14. Python
dependency changes and unavailable diffs keep full cross-version testing.
Daily and manual full runs test all four versions. The standalone SDK tests
3.10 and 3.14 daily, adding intermediate versions on Shanghai Sundays,
manual full runs and compatibility PRs.
See the [acceptance matrix](../dev-docs/CROSS_COMPONENT_TESTING.md).
Startup E2E and Box integration run on Python 3.12. Broad PRs run browser and
backend startup tests in parallel. The five real-clock telemetry and permission
scenarios run on related changes, on missing diffs and on every full Daily or
manual run. Frontend PRs run the Runner startup check and the installed
model, knowledge and dispatch groups on the same browser worker.
Frontend Playwright smoke tests run in `.github/workflows/frontend-tests.yml`.

## Adding New Tests

### 1. For a new pipeline stage

Create a new test file `test_<stage_name>.py`:

```python
"""
<StageName> stage unit tests
"""

import pytest
from langbot.pkg.pipeline.<module>.<stage> import <StageClass>
from langbot.pkg.pipeline import entities as pipeline_entities


@pytest.mark.asyncio
async def test_stage_basic_flow(mock_app, sample_query):
    """Test basic flow"""
    stage = <StageClass>(mock_app)
    await stage.initialize({})

    result = await stage.process(sample_query, '<StageName>')

    assert result.result_type == pipeline_entities.ResultType.CONTINUE
```

### 2. For additional fixtures

Add new fixtures to the appropriate `conftest.py`:

```python
@pytest.fixture
def my_custom_fixture():
    """Description of fixture"""
    return create_test_data()
```

### 3. For test data

Use the helper functions in `conftest.py`:

```python
from tests.unit_tests.pipeline.conftest import create_stage_result, assert_result_continue

result = create_stage_result(
    result_type=pipeline_entities.ResultType.CONTINUE,
    query=sample_query
)

assert_result_continue(result)
```

## Best Practices

1. **Test naming**: Use descriptive names that explain what's being tested
2. **Arrange-Act-Assert**: Structure tests clearly with setup, execution, and verification
3. **One behavior per test**: Keep related assertions together when they explain the same outcome
4. **Refactor tolerance**: Assert observable results, including protocol details only when callers depend on them
5. **Use fixtures**: Reuse common test data through fixtures
6. **Document tests**: Add docstrings explaining what each test validates

## Troubleshooting

### Import errors
Make sure you've installed the package in development mode:
```bash
uv sync --dev
```

### Async test failures
Ensure you're using `@pytest.mark.asyncio` decorator for async tests.

### Mock not working
Check that you're mocking at the right level and using `AsyncMock` for async functions.

## Manual Box benchmarks

### Compare assistant Box residency

Run the manual HTTP/Docker benchmark on a fixed Linux host. It needs Docker access, a local `python:3.12-alpine` image, and two checkouts with their matching in-tree SDKs installed. Set `baseline` and `candidate` to their absolute paths, and `evidence` to a new output directory. Each policy starts five isolated loopback Cores with SQLite databases, real assistants and Docker containers, and deterministic OpenAI-compatible model replies.

```bash
harness="$candidate/tests/e2e/benchmark_assistant_box_lifecycle.py"
mkdir -p "$evidence"
pids=()
for policy in ttl early; do
    checkout="$candidate"
    if [[ "$policy" == ttl ]]; then checkout="$baseline"; fi
    (
        cd "$checkout"
        PYTHONPATH="$checkout" uv run --frozen --group dev python "$harness" \
            --policy "$policy" --output "$evidence/$policy"
    ) &
    pids+=("$!")
done
result=0
for pid in "${pids[@]}"; do wait "$pid" || result=1; done
exit "$result"
```

Compare each policy's `summary.json`. Short bursts include the first cold turn and seven more turns 250 ms apart. After the last response, each replica waits 635 wall-clock seconds so that the baseline's 600-second TTL and reaper cadence can elapse. The next turn reads back the same file. A final pair of overlapping conversations verifies that the first finisher leaves the shared Box available to its peer.

Latency covers the HTTP turn request through the correct final response. Docker start/die timestamps determine container-seconds clipped to each phase. The long-wait phase includes the time between the last short response and the resumed response. Its denominator is five resumed turns; its nearest-rank P95 is the maximum. Normalized seconds per 1,000 turns describe this request pattern and do not measure provider billing. Per-replica measurements and Docker events are saved alongside the summary.

### Check the E2B provider's pause and resume behavior

Set `E2B_API_KEY`, `E2B_API_URL`, `E2B_SANDBOX_URL` and, if needed, `E2B_TEMPLATE` for a test account. The following check uses one tagged sandbox, two concurrent assistant turns and the authenticated Box RPC. It checks the provider's running and paused states, reads back the same 128 bytes from the same sandbox after resume, and checks cleanup. The Box integration CI also exercises the E2B Python SDK against a local HTTP test server.

```bash
LANGBOT_FILE_TRANSFER_BACKEND=e2b uv run --frozen pytest -qs \
  sdk/tests/e2e/test_box_file_transfer_live.py::test_durable_turn_sleeps_and_reopens_files
```
