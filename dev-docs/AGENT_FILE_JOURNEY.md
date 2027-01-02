# Agent file handoff acceptance

[Tracking issue #4266](https://github.com/langbot-app/LangBot/issues/4266) · [Host contract](architecture/event-handoff.md) · [Execution machine contract](architecture/lbctl-runtime.md)

## Third-party Runner without a sandbox

The [installed sample](../tests/e2e/utils/public_file_runner.py) uses the public SDK and Python's CSV reader. It reads the authorized inputs with `ctx.files.inputs()`, selects `summary.csv` with `ctx.files.add()` and finishes the run. The same code handles Chat, a directly bound Agent and an authorized private schedule. It has no transport or destination branches.

The [Daily suite](../tests/e2e/test_runner_public_files.py) starts Core and Plugin Runtime with SQLite and a loopback Feishu service. It installs a local Runner package without a sandbox grant. The suite needs the in-tree SDK and has no Docker, CLI or vendor dependencies. Run it from a checkout prepared with `uv sync --dev --frozen`.

```sh
export SPACE__DISABLE_TELEMETRY=true SPACE__DISABLE_MODELS_SERVICE=true SPACE__DISABLE_RELEASE_CHECK=true
export ANONYMIZED_TELEMETRY=False LITELLM_LOCAL_MODEL_COST_MAP=True
work="$(mktemp -d)"
uv run --no-sync pytest tests/e2e/test_runner_public_files.py --required-suite runner_files \
  --basetemp="$work/pytest" -q --tb=short --junitxml="$work/public.xml"
python tools/verify_junit.py "$work/public.xml"
uv run --no-sync python -m tools.runners.log_scan --input "$work"/pytest/public-files[0-9]*/*.log \
  --allowlist tools/log_scan_allowlist.yaml --output "$work/scan"
```

| Entry | Independent checks |
| --- | --- |
| Chat and direct Agent | Two concurrent groups send different files named `orders.csv`. Each source is fetched once. Each group gets one `summary.csv` with the expected bytes, reporting 34 and 212 respectively. One Run also returns text, which must arrive once. The other returns only a file. The ledger records completed runs with reply permission. |
| Cancellation in both routes | A third input cancels the run after the Runner selects the result. The ledger records cancellation. The platform sees neither that upload nor a file reply. |
| Private schedule | A manually triggered real schedule receives a bound input. The owner reads one published Artifact with total 48. A different API key with resource read access receives HTTP 404. The ledger grants publication only and the platform receives no file. |
| Private schedule with publication disabled | The same Runner reads the input, receives a permission error on selection and records a failed run. No output reference or platform reply is produced. |

The required suite rejects a missing contract, skip or expected failure. The report records synthetic Run IDs and destinations. The [file exchange workflow](../.github/workflows/remote-runner-files.yml) runs this check on matching pull requests, scheduled Daily and full manual Daily.

## Official Runner delivery

The same [Daily workflow](../.github/workflows/remote-runner-files.yml) runs the
file contracts for 12 official Runners. Tests enter through `Runner.invoke`.
Six JUnit reports must all contain successful cases with no skips.

| Sources | Checks |
| --- | --- |
| Dify and n8n | Use the current response only. Reject foreign downloads, incomplete responses and untrusted file records. Dify may privately publish only explicitly selected names. |
| Multica, DeerFlow, Langflow and WeKnora | Preserve provider origin, request identity, credential boundaries and streaming text. |
| Coze and DashScope | Require the authorized callback and a successful upstream completion. Release the gateway even when Coze cleanup fails or is cancelled. |
| TBox | Only the current successful provider image can be returned. |
| Codex, Claude Code and ACP plugins | Use run-specific local staging, explicit selection and one terminal delivery. Verify directory cleanup and private publication separately. The lbctl execution machine has its own transport tests. |

The SDK also tests a cancelled file callback independently of the upstream
request. A successful provider response must not deliver the first of two files
when the second registration lost its receipt. Retrying the same upload ID and
receiving both receipts permits one delivery. The test runs in Chat, direct
reply and publication-only modes.

The installed protocol suite exercises ten provider integrations against local
simulators. TBox and DashScope have separate provider-specific contracts.
The installed sample above checks the minimal interface independently of all
provider adapters.

## What a passing journey proves

The [remote Runner file workflow](../.github/workflows/remote-runner-files.yml) runs on relevant PRs and through Daily. It builds the selected CLI revision, verifies each JUnit report and scans the application logs. Run the two journey tests together on Linux with Python 3.12, the in-tree SDK, Docker and a paired lbctl binary. Use an isolated checkout and synthetic files.

```sh
uv sync --dev --frozen
docker pull python:3.12-alpine
export LANGBOT_TEST_LBCTL=/absolute/path/to/lbctl
export SPACE__DISABLE_TELEMETRY=true SPACE__DISABLE_MODELS_SERVICE=true SPACE__DISABLE_RELEASE_CHECK=true
export LITELLM_LOCAL_MODEL_COST_MAP=True
mkdir -p .qa/remote-files
uv run --no-sync pytest tests/e2e/test_agent_file_journey.py tests/e2e/test_runtime_turn_projection.py -q -s --tb=short \
  --junitxml=.qa/remote-files/journey.xml > .qa/agent-journey.log 2>&1
python tools/verify_junit.py .qa/remote-files/journey.xml
uv run --no-sync python -m tools.runners.log_scan --input .qa/agent-journey.log \
  --allowlist tools/log_scan_allowlist.yaml --output .qa/remote-files/journey-scan
```

- A loopback Feishu peer sends a group post containing an instruction and a workbook. The first callback must read the source exactly once (`source_reads`). After completion the peer repeats the same callback. The test waits for processing to finish and checks the ledger, knowledge lookup, execution and reply counts. The replay must produce no additional Run, execution or reply. Feishu currently fetches a small file during conversion before Core sees the duplicate. JUnit records this additional cost separately as `replay_source_reads` (one extra fetch observed, zero also allowed). The installed LocalAgent runs in Plugin Runtime. The fixture explicitly disables automatic retrieval and enables the Core lookup tool. Only the selected knowledge base receives a search. The second base contains a conflicting rate.
- The authenticated test account enables publication for both producers. The test harness makes the business decision and calls the Host bridge with the live parent's selected attachment, the user request and the observed lookup result. A standalone LocalAgent sees the knowledge and reply tools and no dispatch tool. Two concurrent submissions share the same request. Changing the instruction under that key fails. The child has no IM target. A real lbctl downloads its newly bound input and starts a deterministic ACP process. The process derives its rate from the projected rule, reads the workbook, uploads a draft and the result, checks that reply is refused and commits only the result.
- The Host checks the receipt and rejects the draft. One variant reads the published workbook directly. The Docker variant starts an independent LocalAgent Run with a new input grant, checks the workbook in a real container and exports a copy. The original parent replies using the selected child file. Each variant compares the verified bytes with the platform upload. Independent XML parsing must yield two paid orders, a base of 300 and commission of 15. The cancelled 50 is excluded. The selected database must contain exactly the expected completed Runs.
- The JUnit suite properties `direct` and `docker` contain synthetic event and Run IDs, request ID, delivery destination, counts and digests. The projection case starts at Host-resolved scheduled and private events and checks the actual ACP prompts. It exercises session reuse, reference isolation and invalid task rejection. It does not drive the scheduler clock.
- The fixture supplies scripted model requests, knowledge records, an ACP program and the external platform. Core enforces access, quotas and publication. The Workflow restart cases exercise an actual saved flow. The installed Agent Team board has its own test in `tests/e2e/test_agent_team_delegation.py`. Use the separate LangRAG, remote connector, full TCP Box, Runtime Gateway and storage tests for those boundaries. A successful protocol probe does not certify a vendor binary, a production service or a live account.

## Compatibility and cost

Workflow persistence uses additive migration `0083_workflow_delegation`. Existing bindings and workflows are not converted. Retain existing plugin bindings until the owner switches them. The file and persistence workflows pin the [paired CLI](https://github.com/langbot-app/langbot-cli/pull/99). The paired case in `test_lbctl_runtime.py` exercises `run.result.read`, both describe commands and `input_on_demand`. The setup and local trust cases still check preloading. For compatibility checks, the file workflow accepts an older CLI revision through `lbctl_ref`. Keep preloading on older peers. Dify private publication defaults to an empty filename selection. A private result reference stays inside its issuing Run and cannot be published or sent as a file.

The runtime test supplies the same 1,280,000-byte input and 1,000,000-byte unused file. The ACP peer observes the inbox at prompt arrival and after reading. JUnit properties `inputs-*` record file bytes and monotonic elapsed milliseconds for prompt arrival and the first completed turn. The on-demand case also exercises operation discovery and large-result paging. Do not attribute its end-to-end timing solely to transport.

## Cross-process recovery

Run `tests/e2e/test_workflow_agent_recovery.py` with the same paired CLI and an empty `LANGBOT_WORKFLOW_RECOVERY_LOGS` directory. Check the JUnit file with `tools/verify_junit.py` and scan that directory's logs with the same allowlist. The test installs a one-shot interruption in the first process. A fresh second process uses the same persistent store with no execution machine connected. The saved workflow runs an independent counter between dispatch and collection. Each case sends the original webhook again and asserts one execution, one child and one increment. Both preview modes must leave the child ledger and memory untouched.

| First process stops | Second process must show | Files at the platform |
| --- | --- | --- |
| After acceptance, before returning the receipt | Find the original request, finish the counter and collect | 1 |
| After publication, before send intent | Reauthorize, deliver and record the platform message ID | 1 |
| After platform acceptance, before acknowledgement | Preserve child completion, record unconfirmed delivery and fail the workflow | 1 |
| After revocation of the publication grant | Reject collection and fail the workflow | 0 |

The saved policy, workflow cursor and lease are exercised through the real HTTP surface and persistence. The order journey verifies the Agent policy and optional Docker validation separately. An external platform acknowledgement cannot be made transactional with the local database.

## PostgreSQL and MinIO

The [persistence workflow](../.github/workflows/persistence-acceptance.yml) runs the same two Agent and four Workflow cases during scheduled and full Daily runs. The lightweight file workflow keeps the SQLite checks. On Linux use the paired CLI, the Docker image above, a disposable local PostgreSQL cluster with database creation privileges and a loopback MinIO instance. Set `LANGBOT_PERSISTENCE_POSTGRES_URL` (an asyncpg URL), `LANGBOT_PERSISTENCE_MINIO_ENDPOINT`, `LANGBOT_PERSISTENCE_MINIO_ACCESS_KEY` and `LANGBOT_PERSISTENCE_MINIO_SECRET_KEY` in the test environment. Each case owns a new database and a randomly named bucket. Both are removed by fixture teardown.

```sh
export LANGBOT_JOURNEY_BACKEND=postgres-minio
export LANGBOT_WORKFLOW_RECOVERY_LOGS="$(mktemp -d)"
uv run --no-sync pytest tests/e2e/test_agent_file_journey.py tests/e2e/test_workflow_agent_recovery.py -q -s --tb=short --junitxml=.qa/remote-files/agent-storage.xml > "$LANGBOT_WORKFLOW_RECOVERY_LOGS/agent.log" 2>&1
python -m tools.verify_agent_journeys .qa/remote-files/agent-storage.xml
uv run --no-sync python -m tools.runners.log_scan --input "$LANGBOT_WORKFLOW_RECOVERY_LOGS"/*.log --allowlist tools/log_scan_allowlist.yaml --output .qa/remote-files/storage-scan
```

The test reads object locations from PostgreSQL, checks that the binary column is empty and fetches original and published bytes with an independent S3 client. Both processes must agree on the Artifact IDs, content references, sizes and digests. The revoked grant case checks that a retained publication cannot be used to send a file after authorization changes. Only sanitized receipts are published with JUnit. Do not archive test configurations, service credentials or raw payloads.

## Remaining acceptance

| Owner | Evidence still needed |
| --- | --- |
| Workflow (#3980) | Extend the process-loss matrix to other platform adapters. Non-message triggers and general recovery of arbitrary side effects are outside this contract. |
| Runtime and management (#3947, #4197, #4263) | Check saved-binding migration conflicts in the UI and exercise independently installed programs, machine approvals and revocation in the same business journey. The five launch specs use ACP fixtures. Pi needs its own reviewed specification and approval, resume and file tests. |
| Artifacts and additional inputs (#3918, #4170) | Cover corrected attachments arriving mid-turn, retained inputs and expiry across restart. Never reuse a previous Run's temporary references. |
| Model budget (#4181) | Measure input and summary tokens for actual model candidates, PDF and image workloads. Keep the LocalAgent configuration migration and context-window policy separate from the execution-machine transport. |
