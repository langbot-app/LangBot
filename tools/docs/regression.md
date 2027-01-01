# Backend regression runbook

Run these commands from the repository root on the Linux test host. For the harness layout and a command by test type, see [LangBot quality tools](../README.md). For check selection and evidence requirements, see [CI tiers](../../dev-docs/CROSS_COMPONENT_TESTING.md#ci-tiers-and-evidence).

## Diagnose a slow mixed request

Enable **perf_trace** on a manual Daily Endurance run, or add `--perf-trace` to a local Endurance command.
Scheduled runs keep the previous settings. Start with the default load profile and a new output directory.

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite endurance --perf-trace \
  --lbctl "$LBCTL_BIN" --plugins plugins --output .qa/trace-run
uv run --no-sync python -m tools.runners.regression_report perf .qa/trace-run
```

The first command generates a report when services stop. The second rebuilds it from the local raw spans.
The workflow uploads the derived files in `mixed/run/perf/`. Keep raw spans on the test host.

`rpc.receive_queue` covers the interval from the first WebSocket frame arriving at the receiver
to the reader taking that frame. It excludes idle time before arrival and decoding afterwards.
It is available for traced WebSocket messages with a valid trace or Run association.
`rpc.decode` includes waiting for the decoder. For accepted requests,
`rpc.dispatch_wait` measures the time from scheduling the action to the first
turn of its task. `rpc.request_validate` then covers the request model and
inbound context checks, including any executor wait. `rpc.server` starts after
these checks. Join the receiver's spans by process, Run, direction, RPC hash
and time window. Exclude truncated calls from whole-trip breakdowns and
report timeouts and pairing coverage separately.
`rpc.encode` includes executor waits or the inline path's scheduling yield.
The nested `rpc.encode_inline` measures just the serialization of a bounded
Core reply. Match its parent to count inline replies. Do not add its time to
the enclosing encode span.
`loop.ready_sample` measures how long a callback enqueued at the start of a ledger read waits
for an event-loop turn. This is a scheduling sample. It overlaps the read and cannot be added
to SQL time or used to estimate total suspension time.

* `summary.md` and `summary.json` group measurements by phase and scenario. Failed requests and requests
  without a Run are separate, overlapping counts. Each successful, timed Run with any in-window span
  counts as matched. Check first-delta coverage, role coverage and loss markers before comparing timings.
  Each `phases[].gc` compares LocalAgent cancellation checks that overlap a Core full collection with
  those outside one. Compare **timeouts per check** and check P99 in the two groups. A long check is
  more likely to overlap a pause, so overlap alone cannot establish the cause of a timeout.
  The phase spans the first dispatch through the last response of the successful, timed Runs.
  It counts each Core `gc.pause` (`gen2` or `maintenance`) once, even across concurrent requests.
  A check counts once even across several pauses. Touching endpoints do not overlap.
  Each timeout is paired to its parent `agent.cancel_poll` within the same Run. Its check ends
  when the timeout is recorded, excluding subsequent RPC cancellation and cleanup.
  Only checks fully covered by `gc.coverage` from one Core process enter the two groups.
  With partial coverage, phase totals are unknown and the groups use only covered checks.
  Missing coverage, lost records and missing checks can leave both groups unknown (`null`).
  Check the uncovered request, check and timeout counts and the number of Runs without any observed
  checks before comparing results. GC coverage does not change HTTP outcomes or first-delta completeness.
  The Core health snapshot also exposes per-generation counts, reclaimed objects and elapsed
  time in `resources.gc.process.gen0`, `gen1` and `gen2` even without tracing. These counters include
  explicit collections. The original top-level GC counters still describe Core maintenance alone.
  The trace records a maintenance collection once, as `maintenance`. Other generation 2 collections
  include both interpreter-triggered and externally requested GC.
* `runs.jsonl` stores each operation as `[calls, covered_ms]` for each successful request with a Run.
  `first_delta_ms` measures dispatch through Core receipt of the first `message.delta`. It is null unless
  Core preparation precedes invocation and that invocation contains LocalAgent assembly followed by
  the first model delta, all within the HTTP window. The synchronous endpoint waits for the full reply.
  First-delta percentiles include only complete timelines.
  Call P95 uses individual invocations. Covered P95 uses the union of intervals for the **same** operation
  in each HTTP window containing that operation. Parent and child times overlap, as do concurrent tasks.
  Never sum those rows or subtract independent percentiles.
* `waterfall.json` contains the actual nearest-rank HTTP P95 request in each group. Offsets start at
  dispatch, after ledger setup. Negative offsets and work beyond the response are retained. An unsampled
  P95 request has an empty timeline. Compare only clocks on the same host. Fully out-of-window
  spans are excluded from latency and coverage. Terminal write counts include post-response work.
  Use the process and span IDs to follow parent links. Pair RPC hashes with direction, Run and time window.

The `perf` report command exits 1 if there are no measured runs, a successful request lacks a complete
first-delta timeline, a record is invalid, or a recorder reports lost spans. Sampling or a runner without
LocalAgent markers can therefore produce a partial report. A saved report predating this coverage check
cannot establish completeness. This diagnostic exit status leaves the original regression gate unchanged.

Use the timeline to separate Pipeline queue and slot waits, Runner preparation, message persistence,
first streamed delta, LocalAgent model and tool turns, and Box backend execution. A model turn includes
stream consumption. Background cancellation polls overlap useful work. Inspect boundary polls separately.
The client measures RPC encode, send and response waits. The server interval starts after validation and
includes response delivery. Streaming lifetime includes consumer time. Database SQL measures driver time
and scheduling. Measure database CPU separately. Scope connection time may include reconnect and ping. Commit and SQL
may overlap connection hold time. A terminal monitoring retry is a separate attempt.

### Collection boundaries

The SDK uses the existing log trace, Run and RPC sequence identifiers. It hashes identifiers before
writing them. Sequence numbers are local to a connection. The report uses an explicit Run first and
only assigns untagged spans from a trace with a single known Run. Shared connector traces may leave
unattributed frames. Local span parents follow the current task, without changing the wire protocol.
These files contain timings and operation labels. Message bodies, SQL text, arguments and exception
messages are excluded. Treat the output as private diagnostic data.

For standalone diagnostics, set `LANGBOT_PERF_DIR` to a private, unique directory before starting each
service. Leave it unset for normal operation. `LANGBOT_PERF_ROLE` accepts `core`, `runtime`, `plugin`
or `box`. Only explicitly trusted, direct development workers should have a separate
`LANGBOT_PERF_WORKER_DIR` supplied to the Runtime. The harness supplies this for bundled source fixtures.
Isolated workers keep their existing environment. Use the in-tree SDK for cross-process coverage.

By default the recorder samples every log trace. `LANGBOT_PERF_SAMPLE_EVERY=N` selects approximately
one in N traces using their hashes. Reverse RPCs with independent trace IDs can have partial coverage.
`LANGBOT_PERF_MAX_SPANS` defaults to 500,000 rows per process. A full buffer or reached limit emits an
incomplete marker. An abrupt process exit or filesystem failure can also lose data. Compare the same
revision with recording off and on to quantify overhead. Use uninstrumented runs for throughput decisions.

## Standalone diagnostics and mock models

Daily, API and persistence jobs attach `log-anomalies.md` and `log-anomalies.json` alongside the service logs. Findings are informational, not gate failures. To replay an artifact:

```bash
uv run python -m tools.runners.log_scan --input daily/{core,runtime,box,services}.log \
  --allowlist tools/log_scan_allowlist.yaml --output report
```

Pass `--baseline previous1 previous2` with directories containing earlier JSON reports from the same workload to check warning growth. Without baselines, allowlist limits still apply. For a WARN-only replay, use `--input 'data/logs/*.log.wf'` instead of the full logs to avoid double counting.

For per-line findings from a single file on a running instance, select a time
window and print JSON. This reporting mode exits successfully when it can
scan the input. Use the allowlist-based command with `--strict` for gate
exit codes.

```sh
uv run --no-sync python -m tools.runners.log_scan --input data/logs/langbot-EXAMPLE.log \
  --findings-json --since 2026-12-02T09:00:00+08:00
```

Check an existing Core instance's public `/healthz` and `/api/v1/system/info`
response contracts and per-endpoint p95 latency:

```sh
uv run --no-sync python -m tools.runners.control_plane_probe --backend-url "$LANGBOT_BACKEND_URL"
```

The JSON report includes sample errors and each endpoint's p95 budget. The
command exits nonzero on a response contract violation or a breached budget.

Run module entrypoints from the repository root:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite smoke --lbctl /path/to/lbctl --plugins plugins --output .qa/smoke
uv run --no-sync python -m tools.runners.regression_job validate --profile tools/profiles/job.json
uv run --no-sync python -m tools.runners.regression_suite validate --profile tools/profiles/groups.json
```

Compare two captured 186 golden-baseline directories without rerunning the workload:

```sh
uv run --no-sync python -m tools.runners.baseline_compare BEFORE AFTER \
  --output baseline-comparison.md
```

The command accepts either the flat layout (`gate/`,
`core-cold-startup-memory.json`, `gc-baseline-*.json`) or a standard 186
golden-baseline root / `artifacts/` layout (falling back in deterministic order
to `artifacts/mixload-pressure/gate`, `mixload-pressure/gate`,
`artifacts/core-cold-start/core-cold-startup-memory.json`,
`core-cold-start/core-cold-startup-memory.json`, and
`artifacts/gc-baseline-*.json`). It reads `gate/mixed.json`, `gate/gate.json`,
`gate/run-manifest.json`, `gate/suite/summary.json`, each phase's
`gate/suite/<phase>/summary.json`, `gate/resources.jsonl`,
`gc-baseline-*.json`, and `core-cold-startup-memory.json` (preferring
`steady_state.core`, then `first_ready.core`, before falling back to legacy flat
keys). By default, all three core sections (`mixload`, `cold`, `gc`) are
required on both `BEFORE` and `AFTER` — missing any required section returns
`INCOMPLETE` (exit code `1`). Pass `--sections` (for example `--sections gc` or
`--sections mixload,gc`) to explicitly run a partial comparison. Phase delivery
and throughput are aligned by phase name, latency by phase and case, and
resource peaks by process name. It prints and optionally writes a Markdown
summary with `PASS`, `REGRESSION`, or `INCOMPLETE`. Missing artifacts remain
`MISSING`; they are never interpreted as zero. The defaults allow 10%
delivery-rate loss, P95 growth, throughput loss, RSS growth, cold-start PSS
growth, and CPU growth, plus 15% GC scan growth. Override them with
`--delivery-drop`, `--p95-increase`, `--throughput-drop`, `--rss-increase`,
`--pss-increase`, `--cpu-increase`, or `--gc-scan-increase`. A non-`PASS`
verdict returns a nonzero exit code.

Run the deterministic OpenAI Chat Completions endpoint with Python 3.11+, without
API credentials or third-party dependencies:

```sh
python3 -m tools.runners.mock_llm --port 18080 --record /tmp/langbot-mock-requests.jsonl
```

In LangBot, create an `openai-chat-completions` Provider whose base URL is
`http://127.0.0.1:18080/v1` and whose API key is any test-only value. Use a model
from `GET /v1/models`. The loopback address works when Core and this tool run on
the same host; containers must use an address reachable from their own network.

| Model | Behavior |
| --- | --- |
| `mock-chat` | Returns `LANGBOT_CHAT_OK`, including SSE streaming |
| `mock-rag` | Requires the golden document sentinel in the model input, then returns `LANGBOT_RAG_OK` |
| `mock-embedding` | Returns deterministic normalized token-hash vectors from `/v1/embeddings` |
| `mock-box` | Calls `exec` twice to write/read `/workspace/mock-llm.txt`, then returns `LANGBOT_BOX_OK` |
| `mock-401`, `mock-429`, `mock-503` | Returns the selected HTTP failure |
| `mock-slow` | Delays the response by two seconds |
| `mock-slow-stream` | Delays each SSE chunk by 0.2 seconds |

`mock-rag` requires `aurora-parser-rag-9137` in the submitted messages. The
[golden HTML fixture](../../skills/skills/langbot-testing/fixtures/rag/parser-golden.html)
contains this marker; retrieve it into the model context without including it
in the user's question.

For `mock-box`, enable Box in the Runner and expose the native `exec` tool. Each
tool result must contain `LANGBOT_BOX_SENTINEL` before the next step is returned.
Tool-call IDs and fragmented streaming arguments use the normal OpenAI protocol.
Scenario progress comes from each request's current conversation turn, so
concurrent sessions and retries do not consume a shared script counter.
Tagged group traffic additionally requires the previous user turn and assistant
acknowledgement in the model input, and rejects another group's history. Final
responses carry a per-turn acknowledgement checked by the traffic driver.

Add fixed response/tool sequences with `--scenarios path/to/scenarios.json`, using
`fixtures/mock_llm_scenarios.json` as the example. `expect_tool_output` checks a substring
in the previous tool results; `expect_prompt` checks the submitted messages.
The server returns tool calls; it never executes
their commands. Request recordings contain prompts, tool results, responses,
status, and disconnects, but no HTTP headers. Use test data only.

For Agent and Browser QA, load the LocalAgent fixture to expose the fixture
model and runtime controls:

```sh
python3 -m tools.runners.mock_llm --e2e-fixture tools/fixtures/mock_llm/e2e_local_agent.json
```

This starts on a free port by default and prints the provider URL as JSON.
Pass `--state-file` to save the startup record. `lbs` uses `/__qa/config`
and `/__qa/reset` for fault controls and request timing evidence.

Run the focused HTTP checks on the Linux test host:

```sh
python3 -m unittest discover -s tools/tests -p test_mock_llm.py -v
```

These checks validate the mock server. A LangBot regression must additionally
verify real tool outputs and retrieved document IDs/content. Token usage is
synthetic, and this endpoint does not evaluate answer quality or embedding models.

`mock-embedding` accepts string/batch inputs, float/base64 encoding, and optional
dimensions (default 384). It tests the embedding protocol and RAG plumbing;
token hashes do not establish semantic retrieval quality.

## GC baseline

`runners/gc_baseline.py` measures GC pressure so a performance claim can be
re-run instead of trusted. It reports the GC-tracked object count, full-generation
scan cost, top tracked types and function modules, and the share of scan cost
attributable to the pre-existing heap via `gc.freeze()`. Only scalars are kept
between phases; holding references would shift the counters being measured.

```sh
uv run --no-sync python -m tools.runners.gc_baseline measure --profile load-complete --samples 5 --json > before.json
uv run --no-sync python -m tools.runners.gc_baseline compare before.json after.json
```

`--profile` loads a named module set from `profiles/gc-baseline.json`, and
`--load` appends individual modules (repeatable). Without either, the run only sees interpreter
boilerplate. Profiles differ by an order of magnitude — `bare` ~10k, `core` ~240k,
`load-complete` ~730k on Linux/3.12 — so quote the profile next to any number and
do not compare a `core` run against the ~1.04M figure in #2852.
`--saveall` additionally names unreachable-object types, but it
changes collector behavior, so its timing is reported apart; a freshly imported,
cycle-free heap legitimately reports zero there.

Compare two outputs on the same host rather than gating a single run: RSS, CPU and
machine differ per host, and `compare` warns when profile, preloaded modules, or
platform differ. This tool measures controlled offline heap scans rather than live
request-window natural GC frequency (`gc.callbacks` under real traffic), and
`gc.freeze()` is diagnostic only (not a production setting). GC pauses are also
not the only latency source — overlap with a request does not prove that request's
time came from GC.

## Normal traffic and resource collection

`runners/regression_traffic.py` executes a JSON list of normal `lbctl` cases at a selected
rate. Each case has a name, CLI arguments, and an expected response substring:

```json
[{"name":"chat","args":["pipeline","run","PIPELINE_UUID","--message","Hello"],"expect":"LANGBOT_CHAT_OK"}]
```

Prepare a Workspace-bound CLI context and its API key environment variable, then
run on the Linux test host:

```sh
python3 -m tools.runners.regression_traffic \
  --lbctl /path/to/lbctl --config /path/to/lbctl.yaml \
  --cases /path/to/cases.json --output /path/to/new-results-directory \
  --duration 600 --rps 2 --workers 4 --cooldown 30 \
  --pid core=CORE_PID --pid mock=MOCK_PID \
  --health core=http://127.0.0.1:5300/healthz \
  --health mock=http://127.0.0.1:18080/healthz
```

Add `--container CONTAINER_ID` for Docker CPU/memory/PID statistics. The executing
account must be able to inspect the selected process trees and Docker daemon.
Traffic and cloud soak share the process and endpoint probes in
`base/observations.py`. Traffic collection works without cgroup v2. PID resource totals
include descendants, so select disjoint trees.

The result directory contains `requests.jsonl`, `resources.jsonl`, `progress.json`,
and `summary.json`. The requested rate is a target: four workers bound concurrency,
and slow requests lower the achieved rate. Requests with unknown outcomes are
recorded without retry. A command fails its business check if it returns an error
or omits the expected response. Health/resource collection failures also make the
run fail. API key values are redacted from recorded CLI output.

`--max-requests 96` makes `--duration` the completion budget for all 96 requests,
including enabled per-request ledger verification. Missing, failed, or late
requests fail the run; in-flight requests are drained without retry. Cooldown
and final ledger closeout still run afterward and retain their checks.
`request_limit` records the limit; `planned_requests` and `delivery_ratio` use
this fixed count. Omit the option to retain time-based load.

Latency percentiles include the entire CLI invocation and use successful
requests only. Achieved request rate is `requests / load_elapsed_seconds`.
`health_samples` counts sampling rounds; `health_failures` counts rounds with
any failed health probe or process/container resource read.

## Fixed-arrival load and capacity exploration

Load phases can set `arrival_mode: "open-loop"` and a positive `queue_capacity`
(default 128). Arrivals follow a fixed schedule throughout `duration_seconds`,
even when responses slow down. A bounded client queue retains waiting arrivals;
workers still bound in-flight requests, and each group still executes one turn
at a time. Use `drain_all: true`, `queue_capacity: 0`, and a `sender_workers`
value up to 256 when the sender must drain every scheduled arrival after the
load window. The summary records sender workers, queue mode, and drain settings
so this mode can separate sender admission from service failures. Omit
`arrival_mode` to keep the existing paced behavior.
`max_requests` is available only in paced mode.

Every planned arrival is recorded in `arrivals.jsonl` with an `arrival_id`,
scheduled time and final outcome. The summary reconciles scheduled arrivals
against dispatched, dropped, expired and blocked arrivals. A full client queue
drops an arrival explicitly. The load deadline expires waiting arrivals and
drains only requests already dispatched. A failed group blocks its later
arrivals because their conversation history is uncertain. Every undispatched
arrival makes the run fail, including when `performance_mode` is `observe`.

`requests.jsonl` contains actual requests with their scheduling, dispatch and
completion times. Each case reports `arrival_p95_seconds` across all dispatched
outcomes, including ledger verification, alongside the existing successful
response-time percentiles. `max_arrival_p95_seconds` sets per-case thresholds
for open-loop phases. Inspect arrival counts and failures together with latency;
the percentile population excludes arrivals that never reached the service.

The client queue and the Core/Box health queues have separate observations.
Worker limits and serialized groups can constrain dispatch. Capacity results
must state those limits, the workload mix, mock delays and the host resource
envelope. A saturated run remains failed evidence of that tested configuration.
A later low-rate phase verifies whether service queues and resources recover.

Use the source-stack entrypoint with the checked-in load overrides:

```sh
uv run --no-sync python -m tools.runners.regression_ci \
  --suite endurance --plugins plugins --lbctl /path/to/lbctl \
  --load-profile tools/profiles/arrival-ramp.json --budget-seconds 900 \
  --output .qa/arrival-ramp-001

uv run --no-sync python -m tools.runners.regression_ci \
  --suite endurance --plugins plugins --lbctl /path/to/lbctl \
  --load-profile tools/profiles/arrival-soak.json --budget-seconds 1200 \
  --output .qa/arrival-soak-001
```

`--load-profile` accepts `phases`, `thresholds`, `resource_limits`,
`performance_mode` and `box_command_delay_seconds`, validated before service
creation. The Box command delay must be finite and nonnegative, and defaults to
one second per command. The existing chat/Box/RAG
resources, plugin installation, run-ledger verification and independent mixed
evidence checks remain part of the source-stack run. `--budget-seconds` bounds
execution after preparation. Both options apply to `--suite endurance`.
The ramp uses 0.8, 4 and 0.8 aggregate arrivals/second; the soak runs 15 minutes at
0.8 arrivals/second with a four-second delay in each Box command, so different
Boxes execute concurrently at that arrival rate. The workload fingerprint
includes the actual generated mock scenario file. Their latency limits are
exploratory test settings and need
calibration against measured workloads. Keep the existing Docker-daemon
prerequisites of the source-stack runner.

## Configured regression suites

[`runners/regression_suite.py`](../runners/regression_suite.py) turns a JSON profile into a repeatable
resource preparation, traffic, observation, verdict, and cleanup sequence. Start
with [`profiles/groups.json`](../profiles/groups.json) for
continuous group conversations. The earlier
[`normal.json`](../profiles/normal.json) profile retains independent CLI
requests; parallel CLI workers alone do not simulate persistent groups.

Use a dedicated QA Workspace. First provision the instance with `lbctl install`
or your source deployment, enable Docker Box, start the mock and embedding
backends, and prepare a Workspace-bound `lbctl` config. Set the profile's CLI
config path, backend URLs, and three plugin archive paths. The sample embedding
endpoint must serve `all-MiniLM-L6-v2`; the mock serves generation only. Relative
paths resolve against the profile directory, so adjust them if you move it.

Run on the Linux test host:

```sh
python3 -m tools.runners.regression_suite validate --profile tools/profiles/groups.json
python3 -m tools.runners.regression_suite run \
  --profile tools/profiles/groups.json --output .qa/regression/run-001
```

`validate` checks profile syntax and references without contacting the instance.
The output directory for `run` must be new. CLI options `--duration`, `--rps`, and
`--workers` override those values in every phase. No additional Python dependency
is needed.

A load phase may set `max_requests` to a positive integer. It uses the same
completion-budget semantics as `regression_traffic --max-requests`; otherwise
the phase keeps its time-based behavior.

The profile controls:

- `plugins`: local archives or GitHub/marketplace request files, installed with
  `lbctl plugin install ... --wait`.
- `resources`: Providers, models, knowledge bases, document ingestion, Pipelines,
  and Bots, created in dependency order. `${resource_id}` refers to a UUID
  returned by an earlier creation; `${workspace_uuid}` is the current Workspace.
  Pipeline config patches merge with actual server defaults. Independent CLI
  cases can use existing resources supplied through `vars`; group mode creates
  its own signed HTTP Bots.
- `cases`: CLI argument arrays or `http_group` settings and expected business text. Integer `weight`
  values set the mix; `2/1/1/1` means `40/20/20/20`. An optional `body` object
  becomes the case's request file. All workers share the weighted sequence.
- `phases`: each phase has a name, duration, target RPS, worker limit, and optional
  cooldown. Multiple phases provide a step load. In-flight requests drain at the
  end; the concurrency limit can reduce achieved RPS.
- `observe`: health URLs, host PIDs, PID files, and Docker container names/IDs.
  Set PIDs for disjoint process trees to avoid counting descendants twice.
  `box_data_root` discovers Box containers mounted below that deployment's data
  directory on every sample, including sandboxes created as new groups speak.
  The complete Job sets it automatically; on an existing instance, set it to
  the instance's Box data directory when sampling dynamic Docker sandboxes.
- `thresholds`: minimum achieved/target RPS ratio and maximum P95 seconds per
  case, in addition to the existing business and health/resource checks. The
  sample limits are starting acceptance settings, not established product SLOs.
- `cleanup`: `on-success` (default), `always`, or `never`. Only recorded resources
  created by this run are deleted, in reverse order. Plugins and the existing
  instance remain installed. Failed/unknown creations are not automatically
  retried; inspect the instance if a creation outcome is unknown.

Failed runs retain resources by default. After inspection, clean them with the
same profile and credentials:

```sh
python3 -m tools.runners.regression_suite cleanup \
  --profile tools/profiles/groups.json --output .qa/regression/run-001
```

Cleanup checks the Workspace against `owned.json` and records remaining items
after partial failures. Keep `owned.json` until cleanup completes. Each run also
contains `profile.json`, resolved `resources.json`, and one directory per phase
with the original request/resource records. The root `summary.json` includes
target/achieved RPS, phase results, threshold failures, and the final verdict.

The `runners/regression_suite.py` entry reuses an existing instance and backend processes.
Use the complete lifecycle Job below to own deployment, credentials and backends.
The independent `normal.json` cases use a new-session CLI entry. Group traffic
uses the signed HTTP Bot adapter instead, as described below. Real IM adapter
acceptance and resource-leak verdicts need separate scenarios. Test the suite
plumbing on Linux with:

```sh
python3 -m unittest discover -s tools/tests -p test_regression_suite.py -v
```

### Persistent group traffic

The group profile creates three HTTP Bots routed to chat, Box, and RAG Pipelines.
Their signed `/bots/<uuid>/sync` ingress produces real `GroupMessage` events and
uses Core's session manager. Four groups follow a `2/1/1` case assignment;
members take turns within each group. The same member IDs appear in different
groups to exercise group isolation. Box session selection uses the group launcher ID.

In each group phase, `groups` selects the number of stable sessions and
`members_per_group` selects the rotating member identities. `rps` remains the
aggregate target, so a group's target speaking interval is `groups / rps`
seconds. `workers` bounds total in-flight requests independently of group count.
For example, 8 groups at 4 RPS target one message every 2 seconds per group.
Both the Suite and Job accept `--groups` and `--members-per-group` overrides.
The group count must cover the full weighted case sequence (4 in the sample).

Only one request is in flight per group. A failure or unknown outcome stops that
group without retry while other groups continue. Every selected group must
complete at least two turns in total for the phase to pass. The fake model checks
that the preceding user message and assistant acknowledgement survived in actual
model input, including when a different member speaks next. Cross-group markers
fail the oracle. The normal Box/tool-output and RAG-context checks still apply.

`group-state.json` carries group IDs, turn numbers and acknowledgements across
phases; existing groups keep their conversations when later phases add groups.
It refuses changed cases or a state left in progress by interruption. Do not
clear that marker to blindly resume: inspect the run and use a fresh output
directory when the last turn's outcome is unknown. Each phase summary includes
group-level turn counts and member IDs alongside case latency and health data.

The Suite generates the HTTP Bot signing secret and passes it through
`LANGBOT_QA_GROUP_SECRET`. Resource request bodies containing credentials are
stored under `.private/`; do not share that directory. Cases specify `http_group`
with `url`, `secret_env`, and `message` instead of CLI `args`. Core needs no code
changes. The `/sync` response collapses streaming parts: this tests multi-turn
group processing, not real IM delivery or callback streaming order.
Every selected group must also receive traffic in each phase. Group latency
measures the signed HTTP request through its completed reply; independent CLI
latency includes CLI startup. Compare results within the same traffic mode.

`lbctl` v0.3 may report Bot verification failure after a successful creation
because its safe projection omits event bindings. The Suite records the returned
Bot UUID before reading the full Core Bot API with the endpoint, Workspace and
environment credential confirmed by `lbctl whoami`. It then
checks the masked signing secret and effective route with a signed warmup turn
before load. The creation is not retried.

## Complete lifecycle Job

[`runners/regression_job.py`](../runners/regression_job.py) owns the deployment as well as the suite.
Use [`profiles/job.json`](../profiles/job.json) to pin the Core
Release and select the suite and plugin input directory. The job runs this chain:

1. `lbctl install --profile all` creates a fresh deployment inside the run directory.
2. A Compose override starts our mock backend on the deployment's private network
   and injects a generated test-only API key. The Job binds its own CLI context.
3. The suite installs plugins, creates resources and ingests documents. Each case
   runs once as warmup before measured traffic starts.
4. Configured load phases run with health, process-tree and container sampling.
5. Service-log tails and raw request/resource records are retained. Successful
   Jobs stop the deployment, remove only sandboxes mounted under their own data
   root, and use `lbctl uninstall --purge-data` to reclaim the deployment.

Both generation and embedding use our mock backend, with no external model
service or real model credentials. Plugin archives, the pinned Core image,
`lbctl`, Docker and Compose v2 are Job inputs/prerequisites. This wrapper uses
PyYAML, already included in LangBot's dependencies, to verify the CLI's deployment
record and recover ownership after an interrupted install.

Run on a Linux host with Docker access and permission to inspect the selected
container processes. Use an idle dedicated Docker daemon: current Box runtime
startup cleanup can remove sandboxes from another runtime. The Job refuses to
start when existing Box sandboxes are present. The current `lbctl` installer
also reserves host port 5401 and 2280–2285, independently of its HTTP port.

Set the plugin directory and the `lbctl` executable in `job.json`, then run:

```sh
uv run --no-sync python -m tools.runners.regression_job validate --profile tools/profiles/job.json
uv run --no-sync python -m tools.runners.regression_job run \
  --profile tools/profiles/job.json --output .qa/regression/job-001
```

`--duration`, `--rps` and `--workers` override every load phase. Each output
directory must be new. Job cleanup policy is `on-success`, `always`, or `never`;
it governs the whole deployment, whereas suite cleanup governs API resources
when a suite runs on an existing deployment. `purge_data: false` preserves the
deployment data after removing containers. Failed Jobs retain their environment
by default; after inspection use:

```sh
uv run --no-sync python -m tools.runners.regression_job cleanup \
  --output .qa/regression/job-001
```

The root `summary.json` is the final Job verdict; `suite/` contains the measured
results, `mock/requests.jsonl` contains backend recordings, and `services.log`
contains up to 10,000 log lines per service. Generated credentials and deployment
inputs stay in `.private/`; share the result files, not that directory. A Job has
its own CLI locator/config and records its deployment identity before cleanup.
Changing that identity makes cleanup fail closed. Cleanup uses the saved Job
state and does not require the original profile or plugin input files.

The Job replaces the real embedding model with `mock-embedding`. This measures
LangBot/plugin/Box/RAG overhead, not real-model inference cost or retrieval
quality. Run the Job plumbing checks on Linux with:

```sh
uv run --no-sync python -m unittest discover -s tools/tests -p 'test_*.py' -v
```

## Local plugin lifecycle

Run the separate plugin lifecycle Job on a disposable Linux stack:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite plugin-lifecycle \
  --lbctl /path/to/lbctl --output .qa/plugin-lifecycle-001
```

Its three chains install a dependency-free local Page fixture, store a Unicode
marker and configure it, then exercise an update, a repeated installation and
invalid archive, or an initialization failure followed by explicitly reinstalling
a known good package and updating again. Assertions check completed task status,
the executing version, retained configuration and plugin storage, and unique
installation visibility. Cleanup verifies API removal and termination of observed
worker PIDs, including their process start times. The 600-second budget is a cap;
the Job stops when its finite cases finish.

The current HTTP installation path does not promise automatic rollback after
initialization failure. This Job verifies explicit recovery; the separate
`plugins.upgrade_recovery` coverage obligation remains unclaimed. A failed
generation must be absent or reject Page calls. If Core instead restores the old
version automatically, that version must pass its full configuration, storage and
Page oracle. It uses the
existing runner's stack preparation and local HTTP uploads, installs only the
bundled fixtures without Marketplace access, and is not included in smoke or daily
by default. Cases, task outcomes, worker identities and cleanup journals are saved
under `gate/suite/`.

## Finite core smoke

Use [`profiles/smoke.json`](../profiles/smoke.json) for a finite
functional check on an existing Core. It prepares 35 resources through `lbctl`,
ingests HTML and plain-text fixtures through LangRAG, then executes 28
cases / 43 requests. Reports group the verdicts by stage:

| Stage | Cases and independent checks |
| --- | --- |
| Configuration | Identity and plugins; provider, model, Pipeline and knowledge-base readback; document completed status and Workspace/KB ownership |
| Ingress | Missing and incorrect signatures return HTTP 401 / code 40101 without creating a group AgentRun; valid signatures are exercised by group conversations |
| Conversation | Ordinary and Unicode chat; chat, Box and RAG groups each use two interleaved groups with three turns and rotating members; model input must retain prior user/reply history without cross-group history |
| Model | Slow SSE reply; HTTP 401, 429 and 503 primary failures followed by successful fallback; recorded model/status/stream sequence must match |
| Tools | Docker write/read across rounds, two tool calls in one model response, and expected exit code 7 with separate stdout/stderr returned to the model |
| Delivery | ASCII and Unicode filenames/content delivered as one attachment with exact bytes |
| Retrieval | HTML and text parsing/ingestion, RAG model input, retrieval from two knowledge bases with distinct sentinels and KB ownership, and an empty knowledge base returning an empty list |

Cleanup is checked separately: delete journaled API resources and confirm their
UUIDs are absent from CLI list readback. Evidence goes to `cleanup-checks.json`;
cleanup failures affect the overall verdict.

Start a dedicated `runners/mock_llm.py` with the bundled scenarios and `--record` as
shown above. Copy the smoke profile and configure the CLI executable/config,
service URLs, plugin archives, `vars.mock_records` to that mock recording file,
and `vars.core_db` to the target Core's existing SQLite `langbot.db`. The suite
must read both local files. Keep fixture paths valid relative to the copied
profile. Do not share the mock with other traffic during this run: fallback
checks compare requests appended during each case.

Set `plugins: []` to reuse installed plugins; LocalAgent and LangRAG
must still be enabled and initialized. The embedding endpoint
must serve the configured model (`all-MiniLM-L6-v2` by default). Generation is
deterministic mock traffic; Core, plugins, Box, document parsing and retrieval
execute normally.

```sh
uv run --no-sync python -m tools.runners.regression_suite validate --profile /path/to/smoke.json
uv run --no-sync python -m tools.runners.regression_suite run \
  --profile /path/to/smoke.json --output .qa/smoke-001
```

A correct reply alone does not pass. Each Pipeline/group request must match one
new AgentRun in the authenticated workspace with `completed` status and a persisted
`run.completed` event. The ledger is opened read-only. This version requires
local SQLite access; remote-only Core and PostgreSQL ledgers are not supported.
The observation timeout does not extend the Runner deadline or retry requests.
Unknown outcomes fail the suite; later turns of that group are skipped while
independent cases continue. An expected tool exit code of 7 passes only when
its output is correct and the agent handles the result and completes normally.

`summary.json` contains the overall and per-stage verdicts; exit code 0 means all
checks and required cleanup passed. `cases.json` records per-request evidence,
`environment.json` records identity/capabilities/plugins, and `owned.json` tracks
created resources. Successful runs delete those API resources. Failures retain
them by default; after inspection use:

```sh
uv run --no-sync python -m tools.runners.regression_suite cleanup \
  --profile /path/to/smoke.json --output .qa/smoke-001
```

Box sessions and AgentRun records follow the reused service's normal retention
policy. Load override flags are rejected for smoke. `stage` labels cases;
`fields` compares exact response values by dotted path (including array indices),
`forbid` rejects response substrings, and `mock_requests` checks the actual
model/status/stream sequence. `box_exec` defaults to exit code 0; error-handling
cases can specify `exit_code` and `stderr` explicitly.

To use a fresh deployment, select this suite in `job.json`; the Job supplies its
SQLite/recording paths and uses mock embedding. Smoke skips load warmup and timed
phases. The dedicated Docker daemon requirement above still applies.

## PR smoke gate

`Core Smoke` runs regression-tool tests and a real Core smoke in parallel on
GitHub-hosted Linux runners. The smoke starts Core from the checked-out candidate,
uses the in-tree SDK, plugins built from the same checkout, `lbctl` built from
the selected CLI ref (default `main`), a Docker Box and mock generation/embedding.
It needs no model credentials
or access to a developer's running environment.
The SDK CLI builds LocalAgent and LangRAG into `.lbpkg` archives.
`plugins/manifest.json` records selection mode, plugin versions, archive hashes
and exact installation/readiness readback. Build logs are preserved alongside it.
The published route remains available when `--plugins` is omitted; see
[published plugin preparation and replay](published-plugins.md).

The same job also runs `--required-suite shared_provider_concurrency` as a separate
step, outside the smoke execution budget. Eight conversations each complete two
turns through real Core, SDK Runtime, LocalAgent and one shared LiteLLM requester;
only remote generation uses a loopback mock. The contract checks overlapping token
counts, conversation history and persisted run completion, rejects token-count
fallback, and always uploads its JUnit result.

Dependency installation, service startup, sandbox image download and plugin
installation are preparation. The PR job uses `--suite scenarios --scenario-groups
plugins`, including EssentialCommands and FAQManager, under a 300-second execution
guard. Its required status name remains `Core smoke (60s)` for branch-rule
compatibility. The base `--suite smoke` retains its 60-second budget for 28 cases /
37 requests (two turns per group), verdict checks and API cleanup. A missing
verdict, failed check or timeout fails the gate. The entire cold workflow,
including the separate concurrency contract, has a 15-minute timeout.

To reproduce the source-stack smoke, run the command from the
[Core Smoke workflow](../../.github/workflows/core-smoke.yml). For a separate
gate run against an existing prepared stack, use:

```sh
uv run --no-sync python -m tools.runners.regression_gate \
  --profile /path/to/smoke.json --output .qa/gate-001
```

`gate.json` records the budget, measured duration, verdict and process resource
peaks. `resources.jsonl` samples configured process trees every second (RSS,
cumulative CPU time, threads, file descriptors and procfs read/write counters)
and records a `system` snapshot with cgroup memory/CPU-throttling/IO counters,
host memory totals and CPU/memory/IO PSI when the deployment exposes them; suite artifacts contain
per-case timings and business evidence. These are diagnostics, not calibrated
performance-regression thresholds. Docker sandbox resource sampling remains in
the longer load runner. A timeout kills the local Suite/CLI process group without
retrying requests; a reused remote service can still have an in-flight run, so
inspect its retained ownership journal before cleanup. CI tears down its own
service processes and owned sandboxes afterward.

The workflow always creates its two checks on PRs and cancels superseded runs.
A focused WebUI-only PR or a PR that only changes files the stack never reads (`docs/`, `dev-docs/`, root
Markdown, `res/`, `desktop/`, `examples/`, most of `skills/`) skips `Regression tools`
and `Core runtime smoke`; `affects_smoke` in
`.github/actions/classify-test-changes/classify.py` holds the list. `Core smoke (60s)`
then passes only if both jobs were skipped by that selection, and fails on any
other skip. Pushes and manual runs never skip.
The existing required check names remain `Regression tools` and `Core smoke (60s)`.
`Daily Endurance` is independent and is not required for merging. Longer load and
soak tests use the existing Suite and Job entry points with separately calibrated
latency, throughput and resource budgets; the one-minute smoke does not replace them.

For the optional JSON-configurable transaction mix used for local smoke,
pressure and soak tests, see [Configurable mixload](mixload.md). It does
not change the stock Daily job described below.

### WebUI PR selection

Preview a proposal from the repository root. Supply **all** changed paths, including
both sides of renames. The first command prints the plan and the second suggests
commands to reproduce the selected checks.

```sh
python3 -m tools.ci_web plan --paths web/src/app/home/components/entity-basic-info/EntityTitleEditButton.tsx
python3 tools/ci_core_tests.py suggest --paths web/src/app/home/knowledge/page.tsx
```

[Frontend Tests](../../.github/workflows/frontend-tests.yml) reads the complete Git diff.
For a WebUI-only PR, [the map](../ci_web_areas.py) combines test files for every
affected area with home smoke and locale checks. Edits to individual browser
or unit test files include those files. Lint, translation checks and type
checking still cover the frontend. Inspect the job summary for the selection.
Every selected Playwright file must have one nonempty passing JUnit suite.
Frontend Tests owns the Scheduled Tasks and Workflow specs on WebUI-only PRs.
Changes to their backend inputs still trigger the independent specialist suites.

The same plan selects installed browser groups for changes to agents, bots,
pipelines, knowledge, models, workflows and schedules. Each selected group keeps the
startup check, case inventory, restart receipts and log checks. A focused PR
without installed groups needs no Core worker. The Core smoke verdict still
checks intentional skips.

Shared UI primitives, routing, configuration, missing files, unmapped WebUI
paths and mixed WebUI changes fall back to full frontend checks. Empty or
unavailable diffs, manual runs and Daily keep full coverage. When adding a
feature, list its consumers and required installed groups in the map and
extend [selection tests](../tests/test_ci_web.py). Keep shared code unmapped.

## Daily user journeys and real-clock stability

Scheduled Daily runs these checks alongside the existing pressure lanes. They add
no PR workers. A manual full Daily includes the journey and Agent Team jobs.
Select `include_long_soak` to add the separate 70-minute soak to a manual full run.
The workload-only and OpenSandbox-only modes keep their narrower scope.

| Evidence | What must happen |
| --- | --- |
| [Public journeys](../../tests/daily/test_public_journeys.py) | Chromium revokes one of two integrations against Core. Reload the active list and verify both status records through the API. Copy a pipeline with a non-default prefix, edit the copy, restore it and verify the original throughout. Compare private, shared group and per-member sessions over both synchronous and callback delivery. Match signed callbacks to accepted IDs and verify the public history of both bots. Shared history can use a group context while monitoring retains each sender. |
| [PostgreSQL](../../.github/workflows/test-migrations.yml) | Exercise media writes against ORM and released schemas, both configuration migrations and URL updates. Hold a real row lock, interrupt the refresh, verify the old URL is visible, then retry. SQLite-only writer tests remain on SQLite. |
| [Valkey](../../tests/integration/vector/test_valkey_search.py) | Exercise vector, text and hybrid queries, filters, pagination and deletion on an isolated Docker network. Only a failed GHCR pull can fall back to public ECR, using the same pinned bundle digest. Missing Search, server errors or skipped tests fail the job. |
| [External Runners](../../.github/workflows/external-runner-protocol.yml) | For Dify, Coze and n8n compare fresh and prior turns in private and shared groups, plus per-member isolation. Verify the simulated provider request and the final recipient and content. Track Core greenlet switches while collecting branch evidence. |
| [Daily journeys](../../.github/workflows/daily-journeys.yml) | Two schedulers act on a shared SQLite task. Match provider receipts to recovery, cancellation, lost acknowledgement and a safe retry. Exercise retry boundaries, cancellation, pause, exhausted attempts and an edited target. Migrate populated revision 0066 data and check the first turn and scoped state. Exercise Telegram through both adapters with a local Bot API peer. Replace a document in an installed LangRAG pipeline and check both a reversed ranking and malformed-reranker fallback against the updated answer and recorded input. |
| Historical regressions | On scheduled runs the [JUnit check](../../scripts/gates/check_regression_history.py) requires the mapped cases for 16 reports in the existing Core, browser, Runner, LocalAgent and external protocol jobs. Each case must occur once and pass. This checks execution. Separate negative controls below measure detection. |
| [Agent Team](../../.github/workflows/daily-agent-team.yml) | Check dispatch, repeat delivery, notification counts, all four combinations of task/project memory and sandbox scopes, queued revocation and subsequent restoration. The required backend is LongTermMemory. The optional PowerContext exercise needs its own service. |
| Artifact lifecycle | Use 900 real seconds of lifecycle faults with accelerated expiry on SQLite and the host fixture. Require all fault scenarios, the expected terminal state, reason and completion timestamp, a stable resource window and no retained content at final cleanup. The opt-in four-hour accelerated job remains separate. |
| [Real-clock soak](../../.github/workflows/long-soak.yml) | Run chat, Box, retrieval and media for 70 minutes on SQLite with Docker. Compare elapsed time with the requested duration and require the dispatch floor overall and for each request family. Check accepted requests, ledger closeout, service health and resource drift separately. P95 limits apply only when configured to gate. Use the direct manual workflow to select PostgreSQL or a different supported duration. |

Read each result at its boundary. Browser tests that intercept requests establish UI
behavior. The public suite uses built assets, real HTTP and a packaged echo Runner.
It checks receipt identity within a turn and observes the callback queue through history
publication and a short quiet window. A delayed duplicate outside that window remains
possible. Recovery tests use a simulated transport, two schedulers and SQLite.
Database assertions and process probes are separate evidence. The registry under
`tools/contracts` covers the regression harness only. Do not divide its passing
checks by a route or product feature count.

The scheduled send checks count attempted and accepted deliveries independently.
A connection refusal, connect timeout or explicit service-unavailable rejection
can retry under the existing policy. A read timeout, connection reset, broken
pipe or ambiguous server or gateway response must leave delivery unknown.
An adapter can supply a more specific `ScheduleDeliveryError`. No recovery
loop may turn an uncertain send into a second automatic delivery.
The receiver is a test double. This does not characterize retries inside an
adapter, proxy or third-party messaging service.

The Telegram peer and scripted embedding, reranking and answer providers check the
integration path. Live IM acceptance and real model quality require separate evidence.
Keep the existing [public evaluation](../evaluation/README.md) and opt-in
`tools.runners.regression_live` modes separate from uncredentialed replay.

For focused Linux runs, use the environment and dependency preparation from the
linked workflows. The Daily directory is excluded from recursive discovery. Pass
the explicit files below from the repository root.

```sh
# Build web and install Chromium as in run-tests.yml before the public suite.
uv run --no-sync pytest --required-suite daily_public tests/daily/test_public_journeys.py
# Point TEST_POSTGRES_URL at a disposable PostgreSQL instance.
uv run --no-sync pytest --required-suite daily_postgres \
  tests/unit_tests/persistence/test_resource_urls.py \
  tests/unit_tests/persistence/test_bot_message_policy_migration.py \
  tests/unit_tests/persistence/test_remove_think_runner_only_migration.py \
  tests/integration/persistence/test_media_reference_postgres.py tests/daily/test_postgres_refresh.py
uv run --no-sync pytest --required-suite daily_journey \
  tests/daily/test_async_recovery.py tests/daily/test_upgrade_journey.py \
  tests/daily/test_platform_delivery.py tests/daily/test_rag_quality.py \
  tests/e2e/test_knowledge_customer_journey.py
uv run --no-sync pytest --required-suite historical_escapes tests/daily/test_historical_escapes.py
```

The seven controls reproduce five issue families (#3517, #3728, #2850 on
three Runners, #2720 and #2890) in a private source copy. The same case must
pass before and after, and must fail for the expected reason under the historical
change. An outdated source anchor or collection error fails the control. Update
the anchor only after checking the original symptom. The per-control receipts
are stored under `replay/` in the Daily journey artifact.

Read `daily-verdict.json` for the candidate SHA, UTC completion time, selected
groups and outcomes. A checkout failure may leave no business verdict.
`BASELINE_ONLY` and `INCOMPLETE` do not establish a relative performance pass.
Use the per-backend comparison artifacts to investigate mixed outcomes.

### Daily semantic checks

The [Daily journeys job](../../.github/workflows/daily-journeys.yml) runs
[generated scenarios](../../tests/daily/semantic/) alongside recovery checks on
the existing worker. Each property gets up to 40 generated examples and can
also pin boundary inputs. The required suite rejects missing contracts, skips
and expected failures. Ordinary directory discovery excludes these tests.

| Area | Outcomes checked against independent expectations |
| --- | --- |
| Knowledge | Ranked sources and partial failures within the model message budget, duplicate passages after reranking and lossless continuation with two cursors |
| Retrieval | Winning metadata for repeated chunk IDs, partial rerank results and page-by-page context from the current index generation |
| Tools | Structured MCP results through the next model request, call IDs after out-of-order completions, partial failures and termination of a batch |
| [Agent handoffs](../../tests/daily/semantic/test_handoffs.py) | Submission replay and conflicts, expired claims, cancellation versus delayed results, restart from durable events |
| [Delegation histories](../../tests/daily/semantic/test_delegation_history.py) and [equivalence](../../tests/daily/semantic/test_delegation_equivalence.py) | Check request identities, card status and actual Runner invocations across lost requests, cancellations, retries and restart. Compare direct submission with reversed submission and repeated delivery after a lost reply. |
| [Plugin delegation](../../tests/daily/semantic/test_delegated_runs.py) | AgentTeam submit retries across restarts, final replies through tool events and independent outcomes for simultaneous assignments |
| [Shared inputs histories](../../tests/daily/semantic/test_shared_history.py) and [equivalence](../../tests/daily/semantic/test_shared_equivalence.py) | Check queue, schedule and user holds against stored bytes after each handoff and collection. Compare ordered delivery and surviving files under bulk and paged cleanup. |
| [Handoff files](../../tests/daily/semantic/test_artifact_handoffs.py) | Runner attachment order and bytes after submission retry, shared schedule and queue references through cancellation, and cleanup after worker loss |
| [Streams](../../tests/daily/semantic/test_streams.py) | Chunked and complete answers agree, tool rounds keep separate histories and usage snapshots, an interrupted stream stays incomplete |
| [Chat history](../../tests/daily/semantic/test_conversations.py) | Busy and repeated resets, model history and search visibility across tabs and workspaces, text retry on interleaved threads |
| [Concurrent edits](../../tests/daily/semantic/test_revisions.py) | Stale workflow and schedule changes, rollback and retry, dispatch after commit, [knowledge initialization racing with a newer save](../../tests/daily/semantic/test_knowledge_revisions.py) |
| [Model providers](../../tests/daily/semantic/test_provider_lifecycle.py) | Default model references, stale edits across model families, rollback and cache eviction after a batch deletion |
| [Model dispatch](../../tests/daily/semantic/test_model_dispatch.py) | Provider edits, model moves and rollback through Workflow requests, usage records, embeddings and reranking |
| [Model import histories](../../tests/daily/semantic/test_catalog_sequences.py) | After each create, edit, delete, rollback, retry, endpoint change or restart, compare an independent catalog with stored rows, visible IDs, workflow requests and usage attribution |
| [Index equivalence](../../tests/daily/semantic/test_index_equivalence.py) | Compare edited passages with the same final Markdown published directly, including ordered hits, citations and neighboring passages |
| [Index histories](../../tests/daily/semantic/test_index_history.py) | Track revisions, published passage IDs and Agent-visible search after lost indexing replies, retries, restarts and same-name recreation |
| [Index recovery](../../tests/daily/semantic/test_index_restart.py) | Reload after interrupted ingestion or a lost deletion reply, stale generations, and stable passage IDs across incremental edits |
| [Library lifecycle](../../tests/daily/semantic/test_library_lifecycle.py) | Retrieval settings across warm Core instances, vector rebuilds after partial failures and late results after same-name recreation |
| [Workspace search](../../tests/daily/semantic/test_search_settings.py) | Workspace provider changes between assistant rounds, connection probes with a warm or cold cache and recovery after unsuccessful responses |
| [Document search](../../tests/daily/semantic/test_knowledge_documents.py) | Markdown edits, conflicting publications, timeouts and rollback through LangRAG and SQLite FTS5, including Agent citations after renames |
| [Skill publications](../../tests/daily/semantic/test_skill_sequences.py) and [equivalence](../../tests/daily/semantic/test_skill_equivalence.py) | Check version pins in the Agent ledger across preview, deletion and reinstallation. Compare direct resource edits with whole-package publication after reopening. |
| [Skills](../../tests/daily/semantic/test_skill_history.py) | Preview and discard, historical resource bytes after rollback, ordered selection from a multi-package archive |
| [Chat upgrade histories](../../tests/daily/semantic/test_cutover_history.py) and [equivalence](../../tests/daily/semantic/test_cutover_equivalence.py) | Track revisions, activation retries, snapshot ownership and the resources used by real queries. Compare a batch upgrade with reversed, interrupted upgrades after resources reappear. |
| [Pipeline upgrades](../../tests/daily/semantic/test_pipeline_cutover.py) | Query routing, plugin bindings and session invalidation after chat upgrades, activation retry after pruning missing resources and recovery of partially migrated batches |
| [Chat routing histories](../../tests/daily/semantic/test_routing_history.py) and [equivalence](../../tests/daily/semantic/test_routing_equivalence.py) | Compare Bot bindings, the live route and the selected Chat after retirement races. Save the whole Bot or just one route and check the same messages and fallback. |
| [Bot routing](../../tests/daily/semantic/test_bot_routing.py) | Draft and saved route precedence, matching across message parts, quota previews and policy reloads |
| [Workspace Chats](../../tests/daily/semantic/test_workspace_chats.py) | Same-name Chats in separate workspaces, concurrent binding edits, live Query policies and retirement after the last bot moves |
| [Workflow data](../../tests/daily/semantic/test_data_flow.py) | Item positions, missing and typed answers, import failures, branch priority and delivered text |
| [Run recovery](../../tests/daily/semantic/test_run_lifecycle.py) | Completed tool results across event pages and which interrupted questions can be asked again |
| [Retry equivalence](../../tests/daily/semantic/test_retry_equivalence.py) | Compare a structured text retry with undo followed by a fresh turn at the transcript and Runner boundaries |
| [Retry histories](../../tests/daily/semantic/test_retry_history.py) | Check both users' transcripts and Runner requests after queue saturation, retry, undo, reset and restart |
| [Session transfer histories](../../tests/daily/semantic/test_session_history.py) and [equivalence](../../tests/daily/semantic/test_session_equivalence.py) | Check group membership, topic counts and the chat picker after late links, rollback and receipt expiry. Compare immediate and delayed links in a limited Workflow history window with repeated deliveries and traffic from a different group. |
| [Session summaries](../../tests/daily/semantic/test_session_summaries.py) | Late message links and replay deduplication, sender searches across monitoring and chat selection, history expiry and surviving summary fields |
| [Session metamorphic checks](../../tests/daily/semantic/test_session_relations.py) | Compare a conversation with its per-member partition, the live summaries with a resumed backfill, and the history before and after redelivery. A distinct message on a reused event must still add one credit. |
| [Feedback histories](../../tests/daily/semantic/test_feedback_history.py) and [equivalence](../../tests/daily/semantic/test_feedback_equivalence.py) | Track platform reactions through execution filters, paged lists, totals and exports. Compare direct links with delayed, reversed and replayed callbacks. |
| [Monitoring](../../tests/daily/semantic/test_usage_reports.py) | Usage totals versus truncated model and time series, execution filters across linked records, rating changes and exports |
| [Reporting transformations](../../tests/daily/semantic/test_reporting_relations.py) | Compare assistant exports across equivalent time zones and page boundaries, recombine usage windows and check provider totals through Chat and Workflow calls |
| [Surveys](../../tests/daily/semantic/test_surveys.py) | Per-workspace milestones across concurrent responses and restarts, stale answers, retries and closed surveys |
| Dialogs | Feedback edits and removal across conversations, export order with equal timestamps, time zones and changing page sizes |
| [Interactive Workflow histories](../../tests/daily/semantic/test_resume_history.py) and [equivalence](../../tests/daily/semantic/test_resume_equivalence.py) | Reconcile answers, cancellations and late submissions with execution steps and memory. Compare direct form submission with an equivalent numeric string after retries and concurrent edits. |
| [Interrupted workflows](../../tests/daily/semantic/test_interrupted_workflows.py) | History cleanup during waits, local and elapsed memory expiry after a delay, interleaved messages and cancellation in a shared chat |
| [One-time schedules](../../tests/daily/semantic/test_schedule_relations.py) | Express the same instant in different time zones and compare dispatch, receipts and restart behavior |
| [Scheduled workflows](../../tests/daily/semantic/test_scheduled_workflows.py) | Local intervals after midnight, pause and restore, delivery to edited targets, version pins and receipts matched to persisted executions |
| [Workflow schedule histories](../../tests/daily/semantic/test_workflow_schedule_history.py) | Match workflow edits and version restoration to scheduler identity, manual pause and resume during a save, restart and the exact set of dispatchable starts |
| [Task output histories](../../tests/daily/semantic/test_task_history.py) and [equivalence](../../tests/daily/semantic/test_task_equivalence.py) | Check Task attempts, receipt replay, retention and actual Artifact bytes. Compare a single publication with reordered batches across restart and release. |
| [Task receipts](../../tests/daily/semantic/test_task_publication.py) | Keyed redelivery on separate connections, competing run links and published file contents after restart |
| Workflows | Per-item branching, committed memory across runs and bots, rollback after an invalid write, filtered pages and dry-run effects |
| Schedules | Local clock changes and repeated times, missed intervals, remaining runs and delivery records |

The model import state machine chooses enabled actions from its reference
catalog and the last retryable change. Each generated history has at most
10 steps. Restart closes the model manager and SQLite engine and opens new
ones on the same file. The workflow calls a local recording requester.
Hypothesis reports adjacent actions as events and shrinks failing histories.
Replay the same commit and seed with the command below, or run just
`tests/daily/semantic/test_catalog_sequences.py` without the full-suite flag.

Each guided state machine runs all 40 random histories before any replay.
The planner records the shortest paths to reachable adjacent actions in
its reference state, using the same step limit as the random test. It
replays one regression first, then selects the path that covers the most
missing pairs, breaking ties by length and name. It extends that path while
a legal next action would close another gap. Each history starts with
fresh storage and checks the same business invariants at every step.

| State machine | Steps | Extra histories (maximum) | First replay |
| --- | ---: | ---: | --- |
| Delegation | 8 | 24 | Lose an acknowledgement, start a second assignment, cancel the first, reopen, redeliver and drain |
| Skills | 8 | 24 | Activate, preview, replace with a same-name install, reject stale preview, reopen and read the pinned resource |
| Index | 8 | 24 | Lose an indexing reply, restart, retry, delete and recreate a document |
| Chat upgrade | 8 | 24 | Fail publication, migrate another Chat, reload, reject stale edits, retry and edit the other Chat |
| Catalog | 10 | 32 | Roll back a model import ([#4193](https://github.com/langbot-app/LangBot/pull/4193)) |
| Shared inputs | 8 | 24 | Queue and retain a file, point the schedule elsewhere, release, restart, deliver, collect and reject a stale edit |
| Feedback | 8 | 24 | Expire a vote, rate, roll back, finish, reverse, replay, cancel and rate again |
| Tasks | 8 | 24 | Publish, fail, retry, publish again, archive, restart and recover the original receipt |
| Schedule | 8 | 24 | Pause during save, remove starts, restart, restore and resume during save |
| Session transfers | 8 | 24 | Reply in a topic, identify a member, record a message, roll back a link, clean an old receipt, link and replay |
| Retry | 8 | 24 | Answer, reject a retry at capacity and retry after release |
| Interactive Workflow | 8 | 24 | Open two tests, submit twice, cancel the sibling, reject late and invalid forms and complete the first test |
| Routing | 8 | 24 | Copy a Chat, move a Bot away and back, retire during a new binding and reload |

Set `LANGBOT_GUIDANCE_DIR` to an existing directory for local reports.
Daily uploads one `<machine>-guidance.json` for each state machine. Each
report contains the seed, commit, valid random hits, plan, completed count
and remaining pairs. Slot numbers are zero-based within a machine. The
legacy `LANGBOT_CATALOG_GUIDANCE` file still works for a catalog-only run.
On a guided failure, `plan[completed]` identifies the failing history. Only
completed histories close gaps. The job rejects a missing or inconsistent
report but permits gaps when a budget is exhausted. Coverage measures
adjacent business actions, including the first action, within the model
and step limits. It does not measure source lines or all possible values.

Daily runs two pytest processes on the same runner. Both check the entire
required contract set before they take alternating files in sorted order.
Each process runs the unchanged examples and replays for its files. The
job checks both JUnit reports against the collected IDs, writes the combined
`semantic.xml` and reports elapsed time for each batch and the whole step.
For the same file assignment locally, use a fresh output directory:

```sh
export SEMANTIC_SEED=4096 HYPOTHESIS_PROFILE=nightly
export LANGBOT_GUIDANCE_DIR="$(mktemp -d)" GITHUB_SHA="$(git rev-parse HEAD)"
export GITHUB_STEP_SUMMARY="$LANGBOT_GUIDANCE_DIR/summary.md"
uv run --no-sync python -m tools.ci_daily_semantic
uv run --no-sync python -m tests.daily.semantic.verify_guidance
```

The tests use local SQLite, a controlled clock, the checkout SDK and in-memory
providers. The seed is the GitHub run ID, so rerunning a job reuses it. Find
`semantic-seed.txt` and `semantic.xml` in the Daily user journeys artifact.
To reproduce at the same commit with Python 3.12 and the locked dependencies,
substitute the recorded seed below.

```sh
uv sync --dev --frozen
HYPOTHESIS_PROFILE=nightly uv run --no-sync pytest tests/daily/semantic \
  --required-suite daily_semantic --hypothesis-seed=4096 \
  --hypothesis-show-statistics --tb=short -q -rs
```

Inspect Hypothesis's minimized input in the failing test. Preserve a confirmed
counterexample as an explicit `@example` or a focused regression in the owning
suite. Give new properties a `contract` marker and register it under
`daily_semantic` in [required_suites.py](../../tests/utils/required_suites.py).

### Installed browser acceptance

The [PR browser worker](../../.github/workflows/run-tests.yml) reuses the startup
build for `browser_pr` or the groups selected [above](#webui-pr-selection).
The [Daily browser job](../../.github/workflows/daily-journeys.yml)
runs all groups in `daily_browser`. Each worker builds Web once.
Each feature gets a fresh SQLite workspace, Core process, installed SDK Runtime
and packaged QA Runner. Chromium uses the application's HTTP and WebSocket
interfaces. The tests do not intercept requests or replace Core. Most journeys
start from an authenticated fixture. The sign-in and invitation cases exercise
the account forms themselves.

| Feature | Runs on | What the result proves |
| --- | --- | --- |
| [Models](../../web/tests/daily/models.spec.ts) | PR, Daily | LocalAgent sends the expected previous turn after reload and Core restart. Two tabs keep distinct histories. Reset keeps the neighboring tab's context. A 503 retry sends the same prompt twice and persists one answer. |
| [Knowledge](../../web/tests/daily/knowledge.spec.ts) | PR, Daily | Create and edit local providers and models. Check the selected model on the wire, delete it and verify isolation. Upload ZIP and Word files, repair a partial batch, compare a retained original with its revised index, and check retrieval, restore, deletion and competing writes. |
| [Dispatch](../../web/tests/daily/dispatch.spec.ts) | PR, Daily | Import a workflow from a loopback Space catalogue and run its bound model. Check copy isolation, version restore and deletion. Edit tables and rows, reload and check retained values. Append a prompt while preserving the model. Compare schedules with signed deliveries and execute a graph from a second HTTP Bot. |
| [Console](../../web/tests/daily/console.spec.ts) | Daily | Redeem a desktop launch code in a clean browser. Start on the recovery page with a saved URL and retry offline and online. Check login, independent copies, draft isolation, interrupted writes and reconnection after restart. |
| [Workspace](../../web/tests/daily/workspace.spec.ts) | Daily | A revoked invitation stays closed after restart. A viewer registers in a second browser. Role changes affect the editor and an authorized edit is visible to the owner. |
| [Chat media](../../web/tests/daily/media.spec.ts) | Daily | Compare the chosen bytes to the installed Runner's digest and read history with the dialog ID observed on the WebSocket. Check tab and account isolation, attachment removal and a pending image across restart. |
| [Generated sequences](../../web/tests/daily/sequences.spec.ts) | Daily | Interleave two editors and two chat sessions. Compare drafts, names, saved configuration, exact history and replies against a separate model. Track copies across cancellation, deletion and Core restart. |
| [Surveys](../../web/tests/daily/survey.spec.ts) | Daily | A loopback Space peer rejects the first response, verifies the retry and captures feedback. Verify the first and twentieth Bot replies, then dismiss the second survey and restart. |
| [Bots](../../web/tests/daily/bot.spec.ts) | Daily | Verify delivery after changing a binding and restarting, blocking and unblocking a conversation, event deduplication, admin commands and monitoring records for concurrent chats. |
| [Extensions](../../web/tests/daily/extensions.spec.ts) | Daily | Check agent settings, selective Skill ZIP import and published files. Verify local MCP tools, resource cache, UTF-8 preview limits, binary handling, enablement, deletion and plugin grants. |
| [Plugin pages](../../web/tests/daily/pluginpages.spec.ts) | Daily | Preview an SDK-built FAQ package, install and approve it in the UI. Edit and delete entries through its iframe, restart Core, and compare search and dashboard data. |
| [Concurrent plugin editors](../../web/tests/daily/editors.spec.ts) | Daily | Have two accounts save the same plugin configuration from stale and simultaneous forms. Check the 409 response, retained draft, explicit reload and retry, and the winning value via webhook before and after restart. Clients that omit `X-LangBot-Config-Revision` retain legacy unconditional saves. |
| [Concurrent bot and pipeline editors](../../web/tests/daily/editors.spec.ts) | Daily | Verify that an old description cannot undo a rename, stale routes and runner drafts cannot change live replies, and an old skill toggle cannot restore a disabled plugin preference. Tool preferences use a separate revision from the main form. |
| [Concurrent resource editors](../../web/tests/daily/editors.spec.ts) | Daily | Two accounts edit the same model provider, knowledge base, workflow or schedule. Two tabs race on the same ID. Verify one winner, a retained draft, a reload and retry, and no extra history. Also lose an acknowledged response, pause and delete a task, recreate its name and confirm a restore against an outdated workflow. |
| [Workspace assistant](../../web/tests/daily/assistant.spec.ts) | Daily | Verify the model input after a restart or model change, switch conversations, save an approval mode, export and retract feedback, and check unsent drafts and disabled sandbox status. |
| [Idle plugin recovery](../../web/tests/daily/restore.spec.ts) | Daily | Dismiss an idle notice, restore one installation then the rest. Verify installation IDs, stored configuration, a real local delivery, FAQ data and a read-only upload preview. |
| [Sharing previews](../../web/tests/daily/sharing.spec.ts) | Daily | Search a local prompt catalogue, cancel or save changes, then verify the model input after restart. Compare sharing previews to saved workflows and unsaved drafts. No publishing endpoint is provided. |
| [Local registration](../../web/tests/daily/registration.spec.ts) | Daily | Create the first owner from the UI on an empty instance. Check password changes, recovery, and continuity of workspace identity across restart. |
| [Passkeys](../../web/tests/daily/accounts.spec.ts) and [authenticators](../../web/tests/daily/authenticator.spec.ts) | Daily | Enroll a Chromium virtual authenticator on localhost. Rename, use and delete its passkey. Check authenticator app setup, cancellation, code regeneration and guided enrollment for a second disposable member. |
| [First Space login](../../web/tests/daily/spaceinit.spec.ts) and [connected sharing](../../web/tests/daily/connected.spec.ts) | Daily | Initialize or bind an account through local consent. Check both sign-in methods after restart. Inspect the local review inbox for a prompt, Skill, workflow, MCP tool description and plugin release. |
| [Provider devices](../../web/tests/daily/devices.spec.ts) | Daily | Cancel a pending request, connect, restart, reconnect and disconnect. Check the saved provider identity and count the exchanges received by the in-memory issuer. |
| [Discovery](../../web/tests/daily/discovery.spec.ts) and [Chat migration](../../web/tests/daily/chatmigration.spec.ts) | Daily | Check model status, wizard ranking and tool selection. After migrating one legacy Chat, compare the preserved instructions and model to the request received by the local model. |
| [Repository and marketplace installs](../../web/tests/daily/catalog.spec.ts) | Daily | Inspect local release metadata, cancel a preview, select a Skill, install a specific release and check permissions and retained configuration after an upgrade. |
| [Platform settings](../../web/tests/daily/platform.spec.ts) and [command registration](../../web/tests/daily/commands.spec.ts) | Daily | Review upgrade actions, rotate a push webhook and refresh a read-only menu. Retry a rejected Telegram registration, check the selected command and locales, then verify deduplication after restart. |
| [Sandbox controls](../../web/tests/daily/sandbox.spec.ts) | Daily | Check workspace probe errors, saved limits, the session list and the assistant switch. Cancel cleanup before confirming removal of a disposable sleeping directory. |

The [browser route contracts](../../tests/daily/browser_routes.json) list
the successful requests required for selected features. Use the Core method
and route template, including parameter names. The receipt check requires a
2xx browser response in that feature. Requests from fixture setup or a
different group cannot satisfy the contract. Keep the UI and persisted-state
assertions alongside these observations when a route changes.

These Daily groups use installed Core and Runtime with local service fixtures.
The Space receiver is on loopback. Isolated test processes supply in-memory
GitHub, device, Telegram and MCP protocol responses. The MCP client still
initializes and lists tools. The Box fixture exercises SDK control messages
and local files with simulated compute and provider probes. No live account,
public submission, external model or cloud sandbox is needed. Keep enrollment
data, raw traffic, logs and browser diagnostics on the worker. Upload only the
sanitized case and coverage files listed in the workflow.

The [daily message quota tests](../../web/tests/e2e/workspace-quota-contract.spec.ts)
use simulated workspace responses in the frontend suite. They check the warning
threshold, UTC reset and absence of polling for a local workspace. A cloud
projection is required to exercise the request from the installed UI, so these
checks do not contribute to installed browser coverage.

The model editor also uses a private HTTP provider for embedding, rerank, ASR
and TTS probes. The fixture checks the model names and request counts, including
a rejected probe and its correction. The ASR and TTS checks cover request
handling only. Knowledge checks which revisions reach the embedding endpoint
during index creation, removal of a vector index, file retention, rename, image
bytes and deletion. A disposable SQLite fixture recreates legacy passages
without originals and checks page boundaries and file switching.
Dispatch compares an interrupted schedule with its workflow
execution and opens older runs through both pagination and a bookmarked URL.

Console checks registration redirects, password recovery navigation, OAuth
cancellation and missing parameters, plus wizard draft recovery. Workspace checks
invitation correction, member removal, time-zone inheritance, retention changes,
operation log settings and alerts with every delivery channel disabled. A local
renderer records health checks to distinguish the saved address from a draft.
The execution environment check refreshes the disabled Box state without
provisioning a sandbox.
Bots verifies context reset with the next model request, monitoring history,
neighboring conversations and push notifications received on loopback.
Extensions also tests draft and saved MCP connections and agent deletion.
FAQ data survives a restart. Reinstalling the plugin requires fresh approval and
creates a new installation with its own entries.

Daily also exercises Chat copy and deletion, independent drafts, Skill selection
and wizard delivery through an installed HTTP Bot. Console first cancels a
wizard exit, then skips setup in the browser. It also resumes a saved draft.
Extensions checks Agent creation,
execution details, command routing, log refresh and local sharing previews
without publishing. A packaged Webhook plugin verifies saved settings,
attachment removal and delivery filters against actual loopback requests.

Use `python tools/ci_core_tests.py suggest --paths <file>` to find focused
replays. [WebUI PR selection](#webui-pr-selection) controls CI independently.
When adding
Daily-only coverage, register the group in the Daily manifest and required
contracts. Keep the PR group list explicit so adding a group does not silently
increase the work for unrelated PRs.

The separate [startup check](../../web/tests/e2e/runner-real-runtime.spec.ts)
saves, copies and executes a pipeline on PR and Daily. The [public browser check](../../web/tests/daily/public-journeys.spec.ts)
verifies API key revocation on Daily. Count each Playwright title once, even when
a pytest wrapper or a focused workflow runs it again.

Run only on a disposable Linux checkout with development dependencies,
Chromium and a built Web application. Use a fresh output directory for each
run. The browser job shows the exact setup and log checks.

```sh
out=$(mktemp -d)
export LANGBOT_BROWSER_RESULTS="$out/results"
export LANGBOT_LEGACY_PLUGIN_ROOT="$PWD/plugins"
uv run --no-sync pytest tests/daily/test_browser_journeys.py --required-suite daily_browser \
  --basetemp="$out/work" --junitxml="$out/journeys.xml" --tb=short -q
python tools/verify_junit.py "$out/journeys.xml"
uv run --no-sync python -m scripts.gates.check_browser_journeys "$out/results" --coverage "$out/browser-coverage.json"
uv run --no-sync python -m tools.runners.log_scan \
  --input "$out/work/test_browser_*/core/*.log" "$out/work/test_browser_*/core/previous-*/*.log" \
  --expected-anomalies "$out/expected-log-anomalies.jsonl" \
  --allowlist tools/log_scan_allowlist.yaml --output "$out/log-scan"
```

For targeted diagnosis, select a feature directly, for example
`pytest 'tests/daily/test_browser_journeys.py::test_browser_roundtrip[bot]'`.
For the PR subset use `--required-suite browser_pr` and verify its results with
`uv run --no-sync python -m scripts.gates.check_browser_journeys "$out/results" --pr --coverage "$out/browser-coverage.json"`.
Keep model traffic on the loopback [mock_llm](../../tests/utils/mock_llm.py)
fixture. Add the scenario in the feature's Python setup and use
[browser_support](../../tests/daily/browser_support.py) to register its provider.
Check a browser outcome and an independent record such as the next model input,
an HTTP delivery or a fresh read after reload. Check extra requests as well as
missing ones. For a new PR feature, update `PR_BROWSER_FEATURES` in
[`required_suites.py`](../../tests/utils/required_suites.py) and its contract test.

Keep the [case manifest](../../tests/daily/browser_cases.json) aligned with
intentional test additions. A missing, duplicate, skipped or failing browser
case fails its group. A successful browser report alone cannot satisfy a
failed receiver or model assertion. Only the per-feature JSON receipts are
uploaded with the static route index. Keep raw browser reports, test data and account state private.

The disabled search probe asserts the exact 503 and application error before
recording an expected access log. The alerts exercise requires a failed QA
Runner turn and unchanged notification settings. Only these requests declare
run-local log expectations, one occurrence per fingerprint within the request
window. Other failures still block the job.

The Daily plugin recovery fixture recreates the state left by a completed
idle sweep in its own disposable SQLite database. It exercises recovery
without running the idle sweeper. The prompt catalogue, execution model
and plugin callback are local peers.

#### Replaying generated browser actions

The Daily browser job uses the GitHub run ID as the default sequence seed.
The local default is `20261229`. To replay, use the same revision and Python
3.12 environment as the original run. Read the seed and the ordered operations
from `results/sequences.json`, including the partial list on failure.

```sh
out=$(mktemp -d)
LANGBOT_BROWSER_RESULTS="$out/results" LANGBOT_BROWSER_SEED=52367933405 \
  uv run --no-sync pytest 'tests/daily/test_browser_journeys.py::test_browser_roundtrip[sequences]' \
  --basetemp="$out/work" -q --tb=short
```

The [generator](../../tests/daily/browser_sequences.py) preserves prerequisites
such as sending before resetting and never deleting the original chat.
The gate checks 37 ordered actions across three Playwright titles. The seed
reproduces operation order. Browser timing, generated IDs and scheduling can
vary. Keep specific failures as deterministic regression cases as well.

#### Finding untested paths

The PR and Daily summaries count main-frame visits and observed HTTP responses.
Their artifacts include `browser-coverage.json` and the per-feature receipts under
`results/`. Compare runs with the same suite and source route inventory.

1. Look at `unvisited_pages`, `unobserved_routes` and `non_2xx_only`. Check whether
   the UI actually calls an endpoint. Some routes are service-only.
2. Follow `pages` and `http` back to the feature and test title. A redirect, a
   background read or a 2xx response alone does not verify a business outcome.
   Check the assertion and choose a missing action, failure or recovery path.
3. Add that case to the group and manifest. Check its result independently and
   compare the new receipt with the previous one. The percentage has no threshold.
   Missing or malformed evidence fails the group.

The observer uses static page paths in `web/src/router.tsx` except the root
redirect and the shared [HTTP inventory](../capabilities/coverage.py) under
`/api/v1/`. It records only template names, status codes and unmatched counts.
Fixture requests, API readbacks, WebSockets and external sites are excluded.
The standalone Runner and public checks are outside this index. The separate
[business contract report](#business-behavior-coverage) requires named assertions
and does not credit browser traffic as a passed contract.

A restart replaces Core, retaining its data directory and the separate
Runtime. Each replacement must produce a new PID and a fresh Runner reply.
Every normal restart requires exit code zero within its existing grace period.
Only the console's explicit crash exercise expects a forced termination.
It holds Core down until a save has failed. These cases leave the host and
Runtime running. They do not establish whole-host recovery, paid model quality,
or live messaging-platform compatibility.

## Daily mixed workload, contracts, and faults

The `Daily Endurance` workflow runs at 19:23 UTC (03:23 Asia/Shanghai). The
mixed, contracts, and faults lanes each start their own Core/Runtime/Box
deployment. Manual dispatch can select an individual lane or all three.
[Daily Endurance workflow](../../.github/workflows/daily-endurance.yml)

The mixed mode uses the existing `endurance` profile and harness:

- Three signed HTTP Bots route chat, Box-tool and RAG traffic to separate Pipelines.
  LocalAgent and LangRAG are built from this checkout and installed
  once. Three independent loopback generation servers back distinct Providers;
  embedding uses its own Provider and the main mock endpoint, and is not counted
  as an additional generation backend.
- The first phase runs 8 groups, 3 rotating members per group, 2 target RPS and
  8 workers for 180 seconds, followed by 30 seconds of cooldown. The second keeps
  those conversations and expands to 16 groups, 4 target RPS and 12 workers for
  300 seconds, followed by 60 seconds of cooldown. The `2/1/1` chat/Box/RAG mix
  creates at least two Box groups in each phase. Groups are serial internally
  and concurrent across groups; workers bound in-flight requests rather than
  generating an unbounded client backlog.
- Box reuse remains scoped to each group, not to the whole Pipeline. Every exec
  reports its real hostname. Acceptance checks observed Provider request tokens,
  group history, source Bots, distinct reused Box identities and overlapping
  persisted Box tool-event windows. Configured group/worker counts alone cannot
  establish concurrent execution. Event windows include transport and scheduling,
  and are not CPU timings.

Manual dispatch keeps the two phases above by default (570 seconds with a
900-second execution guard). Scheduled runs and manual `extended_load=true`
use [nightly-pressure.json](../profiles/nightly-pressure.json) on both databases.
The initial phases stay comparable to previous runs. All four phases share
the same deployment and conversation state within each database lane.

| Phase | Duration | Target RPS | Workers | Groups | Cooldown |
| --- | ---: | ---: | ---: | ---: | ---: |
| mixed-normal | 180 s | 2 | 8 | 8 | 30 s |
| mixed-expanded | 300 s | 4 | 12 | 16 | 60 s |
| mixed-pressure | 900 s | 6 | 20 | 24 | 90 s |
| mixed-recovery | 180 s | 2 | 8 | 8 | 120 s |

The four phases schedule 7,320 requests per database over 31 minutes including
cooldown. Each mixed suite has a 2,400-second guard after preparation. The
SQLite and PostgreSQL jobs run in parallel with independent 60-minute limits.
The extra Box groups stop receiving traffic after pressure. Their 300-second
idle timeout can expire during recovery. The 120-second final cooldown leaves
time for the 30-second reaper cycle and cleanup before the final 30-second
zero-queue check. The original eight groups continue to receive recovery turns.
The verifier checks the set of groups at each expansion and contraction and
requires continuous turn numbers in the original groups after pressure.
It reconciles each phase with its requested load settings, elapsed time and
receipt count. Missing phase evidence fails acceptance. Compare normal and recovery throughput,
peak HTTP concurrency, schedule lag, per-case P95 and CPU per successful request.
Always report the dispatched share of planned requests alongside successful RPS.

Edit the existing `groups.json`/`endurance.json` profiles for prepared-stack
load settings. The generic Suite also accepts
`--groups`, `--members-per-group`, `--rps`, `--workers` and `--duration` overrides.

`gate/mixed.json` records the independent mixed-workload verdict and observed
counts. Each phase retains requests, group membership, HTTP overlap,
AgentRun reconciliation, live container/session counts and sampled queue
load/cooldown observations. Missing metrics remain `unknown` and leave mixed acceptance incomplete. Each
phase must observe all four queue metrics and a zero queue throughout its final
cooldown window. Every generation Provider must overlap another Provider in
recorded service time; this does not require a three-way intersection. A sampled
live Box session or container does not by itself prove busy execution. Business, health,
resource and mixed-evidence failures still fail the job. Throughput/P95 remain
observations on hosted runners; no performance threshold is calibrated or changed.

The Daily mixed table compares phases side by side. Unsent requests never reached
the server. Successful RPS includes drain time and each case P95 covers successes.
Average Core CPU uses the change in process-tree CPU seconds between the first
and last load samples divided by their elapsed time. Estimated CPU per success
divides the same change by all phase successes, including CPU spent on failed
requests and background work. Missing samples, counter rollback or a changed
Core PID or start time yield `n/a`. Legacy samples cannot rule out a restart
with a higher counter. Compare like workloads on comparable runners.

The contracts and faults lanes each run `--suite scenarios` once under a
300-second execution guard. Each runs the base cases and the groups for its lane:

| Group | Behavior retained by the finite contract pass |
|---|---|
| `faults` | Cancel/timeout cleanup, model retry side effects, partial stream failure, exhausted fallback, Box path rejection |
| `resources` | API-key revocation, direct Agent execution, document deletion with a surviving retrieval control |
| `plugins` | EssentialCommands without model/AgentRun execution; FAQManager Page API CRUD and search freshness |
| `lifecycle` | Signed HTTP callback 5xx retry identity and subsequent delivery |

The contracts lane defaults to `resources lifecycle plugins` and installs
EssentialCommands and FAQManager. Manual dispatch can override those selections
with `scenario_groups` and `extra_plugins`. The faults lane selects `faults`
and checks owned Core and Runtime restarts by default through `restart_services`.
The contracts lane collects source coverage. Each lane uses one Workspace.
API contracts, live Dify/n8n, Skill persistence, and upgrade and migration checks
have their own workflow inputs and evidence.

Run the three lanes on a disposable Linux host with an idle Docker daemon.
Omit the load profile and budget flags for the shorter manual mixed run.

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite endurance \
  --load-profile tools/profiles/nightly-pressure.json --budget-seconds 2400 \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/mixed-001

uv run --no-sync python -m tools.runners.regression_ci --suite scenarios \
  --scenario-groups resources lifecycle plugins --collect-coverage \
  --lbctl /path/to/lbctl --plugins plugins \
  --extra-plugins misc/EssentialCommands misc/FAQManager --output .qa/contracts-001

uv run --no-sync python -m tools.runners.regression_ci --suite scenarios \
  --scenario-groups faults --restart-services \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/faults-001
```

The older `--suite daily` repeated-scenario entry remains available for explicit
reproduction, but the schedule no longer selects it. `smoke` and `scenarios`
retain their 60- and 300-second guards. Source mode installs the selected checkout's
plugins; omitting `--plugins` retains the published package route. Missing or
incompatible packages fail preparation. All runs preserve ownership-scoped cleanup
and stop only the processes and sandboxes belonging to that run. GitHub retains
mode, verdicts, phase records, mock requests and service logs for 30 days,
including failures; `.private/` credentials are not uploaded.

## Durable state lifecycle job

Run the finite state job on the same disposable Linux stack:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite state \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/state-001
```

The dependent chain creates a Pipeline, model bindings, HTTP Bot and isolated
knowledge base. It verifies conversation history and exact document content
through Runtime and Core restarts, changes the Pipeline model and replaces one
document while retaining a control document, then repeats the readback after
another Core restart. Deleting all documents must leave both file listings and
retrieval empty; normal Suite cleanup checks the owned configuration resources.

The business chain has a 270-second budget and a 30-second cleanup reserve;
plugin installation and initial service startup are outside this budget.
`gate/suite/cases.json` retains assertions, process replacement receipts, exact
HTTP statuses and retrieved content. Authenticated monitoring requests read back
each exact completed run and its conversation ID, and verify selected historical
runs after subsequent process replacements. A missing phase or failed assertion fails
the job. The job is opt-in and does not change Smoke or the daily schedule. It
checks graceful process restart durability, not abrupt power loss or migrations.

## Shared PR and Daily API contract jobs

The PR API job runs one fixed-order pass of all seven chains on related Core
changes. Daily runs the same chains in fixed order, then in shuffled order
(14 case rows), using the GitHub run ID as the shuffle seed. Requests within
each chain keep their create/read/update/delete order. The seed replays chain
ordering; resource names and credentials are unique to each run.

To run the PR profile or replay Daily on a disposable Linux/Docker host:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite api --api-fixed-only \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/api-pr-001
uv run --no-sync python -m tools.runners.regression_ci --suite api --api-seed 20261028 \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/api-daily-001
```

Both use a 600-second execution guard after preparation, and a 15-minute CI
job timeout including preparation. GitHub Actions preserves their separate
`pr-api-<run_id>-<attempt>` and `daily-api-<run_id>-<attempt>` artifacts for 30 days.

The chains cover Provider and LLM/embedding/rerank model CRUD, Pipeline extension
validation, API key permissions/revocation, Skill files and revision conflicts,
and disabled MCP configuration. Checks require matching HTTP/business status,
read back stored state, and reject unexpected mutation after invalid requests.
Resources carry unique ownership markers and are deleted in `finally`; API keys
are revoked. Cleanup errors remain failures. MCP fixtures stay disabled and use
loopback addresses. This job does not exercise external MCP servers, real model
inference, concurrent API mutations, or cross-Workspace isolation.

Inspect `gate/gate.json` for the verdict, seed and exact case order;
`gate/suite/cases.json` for contract IDs, rounds, HTTP steps, named assertions and cleanup; and
`gate/suite/coverage.json` for observed route templates and behavior contracts.
An HTTP route hit includes rejected requests and is not proof of all behavior
behind that route. Invalid MCP modes must return HTTP 400 and leave the original
configuration unchanged. Any failed contract or cleanup makes the job fail.

## Read a saved regression report

Pass the directory that contains `gate/`. The command reads the existing evidence and
writes Markdown to stdout. A failed or incomplete run exits with status 1.

```sh
python -m tools.runners.regression_report api-fixed .qa/api
python -m tools.runners.regression_report api-daily /path/to/unpacked-daily-api-artifact
python -m tools.runners.regression_report daily /path/to/unpacked-daily-artifact/daily
python -m tools.runners.regression_report core-smoke .qa/core-smoke
```

For Daily, keep `daily-workload.txt` beside the run directory when unpacking the artifact.
CI also supplies the tested SHA and runner step outcome. Use `--help` for those optional inputs.

## Concurrent isolation job

Run this finite job on a disposable Linux/Docker host:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite isolation \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/isolation-001
```

It uses two concurrent requests in one Workspace. Three scenarios cover two
sessions on one Pipeline, two sessions on different Pipelines/models, and
cancelling an active Box tool while a neighboring conversation completes.
The first two scenarios each make two turns per session, checking request tokens,
previous-turn history, Bot identity, model routing and exact terminal results.
The cancellation scenario reuses the delayed-side-effect check and requires the
Box to become idle. Read-only ledger intervals must overlap; serialized execution
cannot pass as a concurrency test. Every accepted request must match exactly one
terminal run, and mock records must contain exactly the owned model calls.

HTTP Bot `/sync` collects cumulative stream snapshots, so each text component
must be a monotonic prefix of that request's expected reply and the last must be
complete. The job cannot count final delivery frames on this lossy endpoint.
The 300-second guard bounds execution after preparation; there are no throughput
or latency thresholds. `gate/suite/cases.json` retains per-request evidence and
`gate/gate.json` the overall verdict. The job is explicit and does not change
default daily or PR smoke cases. It does not test cross-Workspace isolation or
high concurrency.

## CLI compatibility check

Run on the same disposable Linux host:

```sh
uv run --no-sync python -m tools.runners.regression_ci --suite cli \
  --lbctl /path/to/lbctl --plugins plugins --output .qa/cli-001
```

The finite job checks
Workspace identity, capability discovery, Pipeline create/read/update/delete,
and invalid credentials. It uses the supplied CLI binary and records its version;
select the latest stable release when validating the evolving CLI.

Assertions allow additional output fields and changes to human-readable wording.
Workspace identity, created resource identity, actual backend state, cleanup and
nonzero exit on authentication failure remain required. HTTP readback provides
an independent oracle, so an exit code of zero alone cannot pass a mutation.
The suite is opt-in and adds no daily schedule or PR gate.

## Sustained regression and baseline comparison

[`profiles/endurance.json`](../profiles/endurance.json) runs
the two-phase 8-to-16-group chat/Box/RAG ramp described above, with cooldown
after each phase. Configure its
CLI context, plugin inputs, model endpoints, Core SQLite path and Core/Runtime/Box
PID files as for smoke. Set `plugins: []` to reuse initialized plugins. Configure
`observe.box_data_root` to the target deployment's Box mount root; the caller must
have Docker inspection access. Do not start another Box runtime on a shared daemon.
The generic Suite and release Job run the profile's business and resource checks.
The independent wire/Provider/Box concurrency and cooldown verdict is supplied by
`regression_ci --suite endurance`.

```sh
uv run --no-sync python -m tools.runners.regression_suite validate \
  --profile /path/to/endurance.json
uv run --no-sync python -m tools.runners.regression_suite run \
  --profile /path/to/endurance.json --output .qa/endurance-baseline
# --duration overrides each phase; edit phase durations separately to preserve the ramp.
```

This profile checks more than reply text:

- Each Runner request is reconciled to one completed AgentRun with a persisted
  completion event; Box additionally verifies two real Docker exec results.
  After drain and cooldown, the complete set of runs for the phase's conversations
  must match the verified set. Delayed extra, missing and nonterminal runs fail.
- At least 90% of target successful throughput must be delivered, with per-case
  P95 limits. Reports retain planned/actual counts, scheduling delay and request
  drain time. The load is bounded by workers and serial group sessions; it is
  not an open arrival-rate capacity benchmark.
- Process RSS, FD, thread and process-count medians from the final 30 seconds of cooldown are compared
  with a stable window after the first minute. Docker memory, PIDs and container
  counts are checked separately because sandbox processes are not children of
  the Box service. If a discovered container disappears before stats collection,
  the sampler refreshes the set and retries once, retaining the first error and
  membership change. When several streams end together, every error line
  must be EOF, stdout must be empty and at least that many containers must
  have disappeared. Retry failures, missing samples and budget overruns still
  fail the run. Docker CI discovers mounts under
  the Box data directory's `workspaces/` subtree. A phase with verified Box
  commands must observe running containers.

The supplied limits are initial QA budgets, not product SLOs or proof of a leak.
Fixed groups prevent deliberate session growth from being mistaken for leakage;
Core and plugin caches can still retain memory legitimately. Inspect failures
before changing a budget. Process-tree CPU remains a raw diagnostic: child exits
can reduce the cumulative sum, so it is not used as a CPU regression verdict.

`requests.jsonl` separates dispatch/response latency from ledger setup and result
verification. Resource samples go to `resources.jsonl`; `summary.json` contains
throughput, latency, recovery and ledger closeout results. Failed runs retain
resources and evidence. The normal Suite cleanup command removes only owned API
resources after inspection.

To compare two successful runs from the same reserved test host:

```sh
uv run --no-sync python -m tools.runners.regression_analysis \
  --baseline .qa/endurance-baseline --candidate .qa/endurance-candidate \
  --output .qa/comparison.json
```

The comparison rejects failed runs, missing dependency evidence, different enabled
plugin versions, fixtures, expanded case/resource inputs, phase geometry, budgets,
or observer-host identity. Both runs must use identical load/analysis/smoke oracle
files and mock scenarios; their hashes are recorded in the contract. Target URL
hosts, ports and credentials may differ; URL schemes and
paths, model names and actual stimulus variables remain part of the contract.
Both runs must use the same hardware allocation, model backend and background
load; the contract does not establish those external conditions automatically.
The default comparison allows at most 20% P95 growth and 10% successful-throughput
loss, requires 30 requests per case in both runs, and rejects invalid metrics or
incomplete ledger closeout. Set tolerances from repeated controls on your host.

Only an unpinned scheduled Daily can automatically start a new series.
Eligible changes are revisions of the same oracle files, versions of the
same plugins, or an explicitly reviewed [workload migration](agent-regressions.md#review-a-workload-migration).
Both runs must pass all per-phase evidence checks, including positive
dispatch throughput in the second half of sustained load. The report
records `BASELINE_ONLY` with `passed: false` and no relative metrics. A
successful gate supplies the next scheduled reference. Unknown changes
or missing evidence remain `INCOMPLETE`. Manual and pinned comparisons
stay strict. Comparable pairs still enforce the regression thresholds.
When the reference predates OpenSandbox, the current OpenSandbox jobs must
still pass before this Daily can become a reference.

Keep this longer test outside the one-minute merge gate while its budgets and
repeatability are being evaluated. The same profile can be selected by the
release-deployment Job, which supplies its ledger path and process IDs; that
fresh-deployment path still needs separate end-to-end validation.

## Business behavior coverage

`contracts/regression_contracts.json` declares behavior obligations independently of how
many requests a workload repeats. It includes explicit unimplemented risks
(cancellation, restart recovery, credential revocation, Workspace isolation,
PostgreSQL parity, real adapters and embeddings). This is coverage of the
registered scope, not a percentage of all product behavior or API endpoints.

Runners record named assertions as they execute. A green legacy request without
assertion evidence is **incomplete**. An evaluated failing assertion counts as
covered and failed; a timeout before an assertion does not count. A contract with
multiple required assertions passes only when all are observed. Repeated
observations cannot hide an incomplete or failed turn. History contracts require
a subsequent turn, not merely the initial reply. Database/Box-event inspections
are reported separately as gray-box evidence.

Reports distinguish `passed`, `failed`, `incomplete`, `skipped`, `not_run` (a test
exists but did not execute) and `missing_test`. Coverage and pass rate have separate
denominators. The catalog fingerprint identifies the registered denominator.
New case names with no contract appear as unclassified, and malformed evidence
is reported as an error instead of silently accepted.

The source route inventory discovers current static RouterGroup HTTP declarations
and flags routes without a linked behavior contract. Links describe test intent;
they are not observed HTTP hits or proof that every method behavior is tested.
Dynamic routes, WebSockets and platform-dispatched routes are outside this static
inventory. Full source locations and any unresolved declarations are retained
in `coverage.json`; new declarations appear without editing the case list.

```sh
python -m tools.runners.regression_coverage --run .qa/smoke/suite \
  --run .qa/endurance/suite --output .qa/behavior-coverage
```

`coverage.json` and `coverage.md` are written by the Suite. CI consumers can
publish these files as artifacts. Uncovered contracts do not add a merge gate. A missing or corrupt evidence
file is a reporting failure; the report remains available for inspection.

Pass `--http-log /path/to/core.log` to include observed methods, declared route
templates and status counts from Hypercorn access records. Query strings and
resource identifiers are not retained in this report. Unmatched requests are
counted by method/status; webhook sub-paths are not separate declared routes.
Missing logs or logs without recognizable access records are evidence errors.
HTTP hits remain separate from assertion coverage.

`scenarios.expanded_profile()` builds 46 finite cases from the smoke
fixtures (86 requests with two groups and three turns). It adds signed ingress
rejection, API authentication, group reset/history isolation, tool recovery and
empty retrieval cases. Save its returned profile alongside the existing fixture
paths, bind `cli.config` to the target Workspace, and run it through
`runners/regression_suite.py`. Its three `mock-daily-*` models require the matching
expanded mock scenario fixtures. The profile exercises one authenticated
Workspace; OSS does not support creating a second Workspace. Multiple resources
or group IDs do not establish cross-Workspace isolation.

## Repeating finite scenarios within one budget

Add this to a finite smoke/scenario profile to run its ordered cases repeatedly:

```json
"execution": {
  "total_seconds": 1800,
  "drain_seconds": 120,
  "cooldown_seconds": 60
}
```

Run it with `python -m tools.runners.regression_suite run --profile ... --output ...`
entry point. Installation and plugin readiness precede the shared clock; the clock
starts immediately before creating scenario resources. It covers preparation,
case execution, owned-resource cleanup and final quiet sampling. The existing
cleanup policy still applies; use `cleanup: "always"` in disposable deployments
that must clean up after a failed run. Keep an outer process/environment supervisor
as the hard wall-clock backstop: socket timeouts bound individual I/O waits, and
local process termination cannot cancel work already accepted by the server.

Every configured case and group turn is required in the first pass. A shortfall
is `INCOMPLETE` and returns nonzero. Further cycles are optional: admission stops
before the drain/cleanup reserve, including between cases and turns. An unfinished
optional cycle does not fail the run by itself. Each attempted failure/unknown
remains recorded; unknown results stop subsequent cycles after independent cases
in the current cycle finish. Side-effecting requests are never retried. Known
conversation AgentRuns are reconciled again at closeout for unexpected/unfinished
runs. Outcomes without a session identity remain unknown.

`cases.json` retains every attempted row and its cycle number; `cycles.json`
records completion and status per cycle. `execution.json` records stage times.
`resources.jsonl` uses the existing load/cooldown format plus the specific stage;
existing `resource_limits` apply, including failure for missing recovery evidence.
The final summary distinguishes `FAIL` and `INCOMPLETE`; both return nonzero.
The CLI and deployment Job share the same resource cleanup, quiet sampling, final
ledger reconciliation, coverage report and verdict. The Job preserves this
sequence after partial resource preparation; its environment teardown follows
the suite result and its own cleanup policy.
Sampling starts before scenario resource creation, so choose the existing warmup
window to cover the measured preparation and initial case warmup.

Repeated cases create fresh group/conversation identities. The summary records
observed session/run counts and the owned API resource count. History, Box reuse
keys and idle expiry retain their product semantics, so repeated sessions can
intentionally grow stored test data and live sandboxes. Resource budget failures
remain failures; use an explicitly bounded profile when measuring steady reuse.
Cleanup uses only `owned.json` and checks the authenticated Workspace. It does not
delete arbitrary history, files, or containers; the deployment owner handles its
outer teardown. The final quiet period lasts the configured cooldown, bounded by the remaining
total budget. An early abort does not wait out the unused execution budget. Cleanup or drain exceeding its reserved endpoint is a failure.

Finite scenarios record successful request rate and full-step P95 as observations
(the step includes its verification). Load profiles can set
`performance_mode: "observe"` to record throughput and latency while disabling
only configured RPS/P95 thresholds. Business assertions, unresolved results,
health failures, and process/container resource limits still determine success.
The default load mode remains `gate` for existing benchmark users.
