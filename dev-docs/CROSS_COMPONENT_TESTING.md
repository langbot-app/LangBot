# Cross-component acceptance

Run the paths affected by the change before recommending merge. A passing PR check covers only its selected contracts. Daily coverage is additional evidence; it does not replace acceptance of a changed backend. All commands below start at the repository root on the approved Linux development host. Follow the execution-host restrictions in the active workspace instructions; when local macOS execution is restricted, use the designated remote host and report unavailable verification instead of falling back to Mac.

## Test assets for developers and agents

Start from the affected user behavior and the whole change, not only unstaged
files. Compare the PR base's merge base to `HEAD` (`git diff --name-status <base>...HEAD`),
then include staged, unstaged and relevant untracked files
(`git status --short`). Use the actual PR base in place of `<base>`.

See [LangBot quality tools](../tools/README.md) for the repository test layout
and local commands. Use this guide to select the acceptance paths for the
product boundaries you changed.

| What changed | Existing asset to use |
| --- | --- |
| A local calculation, policy boundary or state transition | Focused pytest node(s) for rapid iteration; `make test-quick` for broader local feedback |
| Core/SDK/API/Runtime across a process boundary | Use the [required suite for the affected boundary](#choose-the-real-acceptance-path). For standalone regression runs, see [regression profiles](../tools/docs/regression.md#configured-regression-suites). |
| A visible WebUI or Debug Chat flow | From `skills/`, run `bin/lbs suite list` and `bin/lbs test plan <case-id>`. Collect UI plus backend evidence from the intended instance. [Browser QA setup](../skills/README.md) |
| A user-visible regression already supported by the regression harness | Look up the stable behavior ID and its evidence binding in [the contract catalog](../tools/contracts/regression_contracts.json) before adding a new scenario |

In the handoff, list the behavior, test command, candidate SHA or dirty state,
actual environment, verdict, and evidence file or run link. Mark missing,
skipped or environment-blocked cases separately. An unrelated passing suite, a
manual evidence label without its artifact, or a mock response alone is not
proof that a user path works. This checklist is advisory and does not add a
required PR check.

Maintain one clear owner for each assertion unless testing a different
integration boundary. Preserve differences in status, output, state and side
effects when consolidating. Before retiring a test, compare the before/after
suite on the same production SHA with known-bad controls or selected semantic
mutants; preserve distinct failures even if line coverage is unchanged. See
[the bounded mutation experiment](review/p0-mutations-20261116.md) for the
difference between detected changes, skips and inconclusive runs.

## CI tiers and evidence

[Core Smoke](../.github/workflows/core-smoke.yml) still runs on every PR and on
protected-branch pushes; a PR limited to documentation and other files the stack
never reads skips its tool tests and runtime smoke. Its `Regression tools` and `Core smoke (60s)` check
names are unchanged, as is `CLAAssistant`. The smoke uses real Core, the
installed Runtime and plugins, Runner and the configured Docker Box/file
delivery path. The required smoke also waits for the selected P0 gates below. A
green selector or coverage summary is not a substitute.

| Previous check | PR lane after #3055 | Full daily / manual lane |
| --- | --- | --- |
| Core unit and smoke | Affected 3.12 suites or three parallel shards for full coverage. Compatibility PRs also check locked installs, SDK provenance, smoke and security on 3.11, 3.13 and 3.14. Python dependency changes or missing diffs keep full runs on those versions | Every Daily runs 3.11–3.14 with coverage on 3.14. Manual full runs keep all four with coverage on 3.12 |
| Core with in-tree SDK | Retire the duplicate unit and smoke pass; assert the local SDK import in the main Core job; run SDK protocol and Runtime Artifact contracts on affected changes | Same explicit SDK provenance and both contracts |
| Fast integration, SQLAlchemy, Core Browser and Box | Scoped integration in the main Python job; keep independent broad integration, DB, browser, security, Runner and Box lanes when selected | Full integration, SQLAlchemy variants, PostgreSQL, browser startup and LocalAgent/Box |
| Dependency Contracts | Route compiled CLI/HTTP, released plugin identity and SeekDB independently by affected boundary | All three; separate environments and mandatory results |
| SQLite and PostgreSQL migrations | Select storage/schema/Core-shared or CI/dependency changes; run the original migration paths with strict JUnit evidence | Both database engines, no skipped mandatory cases |
| SDK matrix and independent checks | Preserve the SDK, packaging and shared compatibility selection | Scheduled 3.10 and 3.14, all five versions on Shanghai Sundays and manual full runs. Package, Windows and Docker Box acceptance stay independent |
| Frontend lint, i18n and browser | One install for lint, key parity, type checks, units and dev-browser scenarios; actual Core/Chromium wiring is a separate Core boundary test | Adds the production bundle; raw dev-only test fixtures cannot use that bundle |
| Official plugins | Route by consumer; Runner and KnowledgeEngine preserve separate released/candidate environments, including LocalAgent/LangRAG; keep standalone repro entries | Released/candidate checks for both groups plus misc and catalog |
| Core packaging | Tar/wheel/source/Docker exclusions on packaging changes; production-image builds on image dependency, SDK, deployment and build-configuration changes. Plugin/tool changes keep lightweight exclusions | Full production-image build, SHA, image, checksum and installed SDK metadata |
| Daily workload and recovery | Preserve targeted PR smoke and file exchange checks | Scheduled [pressure and recovery](../tools/docs/regression.md#daily-mixed-workload-contracts-and-faults) on SQLite and PostgreSQL, API, faults, n8n and persistence. Full runs include Workflow E2E, remote Runner files and uploaded Artifact recovery. Dify is required on schedule and opt-in on manual runs |

Full Core PRs partition whole files by historical runtime. API runs separately
from Agent, Box and Schedule. The third job includes every remaining file,
smoke and the tombstone restore cases. Each job collects the original suite
with the same marker filter. The primary job checks matching collections,
exactly one result per test and complete JUnit reports before combining raw
branch data for the existing line coverage gate. Daily runs each version
without shards and audits skips in the original per-version reports.

The startup matrix keeps the Runner module and its shared processes on the
browser worker. Other startup modules run on a separate worker without a web
build. Five independent receiver tests wait for real telemetry or permission
events. Full Daily, manual runs, unavailable diffs and relevant PR changes
run these in two more jobs. See `RECEIVER_INPUTS` in `tools/ci_core_tests.py`.
New tests default to PR coverage. The gate compares the original collection
and strict JUnit results across selected jobs and lists any deferred IDs.
On a PR, the browser worker also runs the [installed WebUI groups](../tools/docs/regression.md#installed-browser-acceptance)
in `browser_pr` against fresh Core processes. A [focused WebUI PR](../tools/docs/regression.md#webui-pr-selection)
runs only the affected groups and omits the worker when none apply. Full Daily runs those groups
once in `daily_browser`. The startup browser worker owns the separate Daily
public journeys and their logs.

The primary interpreter runs the Core/SDK protocol and Runtime artifact contracts.
After SDK provenance succeeds, independent selected steps still run after an earlier
test failure. Each failed step keeps the job red. Scheduled fast integration
delegates SQLite migrations to the required migration job. The full frontend run verifies
the schedule spec in its own JUnit subset. The scheduler job keeps the separate
backend E2E and runs the sustained cleanup exercise for 600 seconds.

Full persistence acceptance runs eight GC, lease, reference and replica cases
against each of PostgreSQL inline storage and PostgreSQL with MinIO. Check the
16 mandatory cases in `artifact-gc.xml` separately from the two-Core upload run.

Optional PR jobs may be deliberately unselected; selected jobs must succeed.
The Git-based selector checks the full base-to-tested-merge diff and both ends
of moves. Diff errors select all boundaries. Non-required docs, frontend, SDK and
plugin workflows also use native Actions path filters; GitHub evaluates at
most 300 paths for these filters. Shared workflows/dependencies get broader
checks; for a very large change explicitly run the full matrix. Do not change
branch protection to compensate for skipped optional jobs.

Run [Daily Endurance](../.github/workflows/daily-endurance.yml) with
`validation_scope=full` and `extended_load=true` on the actual branch/tag for
the complete interpreter matrix, migrations and longer mixed load. The PR key contexts, not
the daily run, govern ordinary merges. Confirm the tested SHA and final
`Daily regression verdict` before treating the matrix as complete. The
`workload_only` option intentionally omits the matrix; without
`require_live_dify`, a manual run is not Dify acceptance. Existing release
packaging/pin checks still apply; the full verification entry does not publish.
Download pytest JUnit, browser results, SDK provenance, image metadata and
workload verdicts from the individual jobs. A failed prerequisite, zero
migration cases, skip or xfail in a required suite is incomplete acceptance.

To compare changes, use the same event type and the same change scope, record
each workflow/job link and SHA, exclude skipped jobs from executed job count,
and report cancellations separately. Measure job queue as job creation to start,
execution as start to completion, job minutes as their summed execution, and
overall wall time as first workflow creation to last workflow completion. Do
not count PR-target housekeeping or push runs as PR runs; list those separately.
The [#3054 baseline](https://github.com/langbot-app/LangBot/actions/runs/43878251084)
was 12 PR workflows, 32 executed jobs, 69.78 job-min and 22m28s end-to-end;
a duplicate same-SHA Unit Tests push consumed another 42.95 job-min. Do not
infer the new wall time by subtracting job minutes: parallelism, serial setup
and runner queues change the critical path. The P0 prerequisite was added after
that baseline; include its selection and runtime in new ordinary-PR measurements.

## P0 pull-request acceptance

`core-smoke.yml` runs `p0-acceptance.yml` and `Core runtime smoke` in parallel.
The required `Core smoke (60s)` check waits for both to succeed.
Backend/SDK/dependency/workflow changes select all P0 paths;
test-only changes select their affected boundary. Documentation and WebUI-only
changes do not select backend acceptance. Selected jobs must succeed; a missing
environment, failed job, cancellation or skipped required case blocks the existing
required smoke status. No online branch-rule change is needed after this workflow
is merged.

- `persistence-acceptance.yml` is shared with Daily Endurance. It runs real
  Core/Plugin Runtime/Box file delivery and PG/MinIO/two-Core recovery.
- `p0_permissions` runs real Core/Runtime/SDK installation, confirmation, upgrade,
  uninstall/reinstall, in-flight revocation and HTTP/MCP key revocation. It also
  checks independent database readback across Workspaces.
- `p0_image` uses the production Dockerfile's candidate image and the published
  `rockchin/langbot:v4.11.7` baseline. It seeds old Skill versions and images,
  upgrades, removes legacy source paths, replaces the Core and Runtime containers and checks
  retained content and newly installed plugin grants. A separate empty volume
  checks generated persistence/network defaults. Containers publish loopback-only
  HTTP ports. Verification does not recreate missing data.

For Linux image acceptance, set `LANGBOT_IMAGE_CANDIDATE` and
`LANGBOT_IMAGE_PREVIOUS`, then run:

```sh
uv run --no-sync pytest tests/e2e/test_image_upgrade.py --required-suite p0_image -q -rs
LANGBOT_PERMISSION_E2E=1 uv run --no-sync pytest \
  tests/integration/api/test_plugin_permission_lifecycle.py \
  tests/integration/api/test_application_foundation.py --required-suite p0_permissions -q -rs
```

Image tests accept `LANGBOT_TEST_DOCKER_COMMAND` for the approved Docker CLI
invocation (default `docker`). Core and Runtime run on a task-owned Docker network,
following the production Compose topology. Their logs are retained under
`.qa/image-upgrade`. Permission process evidence is retained
under `.qa/permissions`. Private seed state and authentication material are not
uploaded as CI evidence. These paths do not establish real-model understanding,
non-host Box backend behavior or compatibility with every historical release.

## Shared SDK, API and Runtime changes

Standard Core `uv sync` installs the SDK from this checkout's `sdk/` through the root local source declaration. No overlay or SDK publication is needed to test coordinated changes:

```sh
uv sync --dev --frozen
uv run --no-sync pytest tests/integration/plugin --required-suite sdk_core -q -rs
```

This executes Core/SDK action routing, file envelopes and cancellation contracts. It uses real SDK handlers with local transports and explicit service doubles; it does not establish full-process file delivery. Run the affected SDK tests under `sdk/` as well.

Runner and KnowledgeEngine workflows trigger on affected Core and SDK changes; LocalAgent and LangRAG also retain standalone manual entries. They retain their released-SDK paths and then test the candidate SDK against existing official plugin consumers. Runner RPC tests check each plugin's declared requirements in its actual interpreter. Do not rewrite all plugin pins to satisfy a candidate. A plugin outside the candidate's declared support range needs an explicit compatibility decision, not a forced upgrade. Follow each workflow's isolated dependency setup when reproducing these tests.

## Choose the real acceptance path

| Changed behavior | Required developer acceptance | Environment |
| --- | --- | --- |
| File import/export, Runtime envelopes, persistent grants, reply delivery | `network_plugin` below | Full Core + Plugin Runtime + installed test Runner + Box on loopback; host is the account-free baseline |
| Artifact service, attachment reads, Runner outputs or retained history | [Artifact QA](ARTIFACT_QA.md) | Deterministic media, real TCP/Runner, LocalAgent compaction and separate opt-in accelerated soak |
| Uploaded Artifact retention, download, migration across processes or cleanup | `artifact_persistence` below | Disposable PostgreSQL + MinIO, two Core processes with separate file roots; full Daily only in CI |
| Skill publication, content aliases, media, cache or database schema | `skill_persistence` below | Disposable PostgreSQL + MinIO and two real Core processes; includes SQLite, PostgreSQL and named-S3 replicas, CAS, retained versions, migration/RLS, restart and deleted-cache recovery |
| Network Skill execution, resource reads or draft registration | `skill_network` below | Two real Core processes with independent Plugin/Box Runtimes and no shared Skill/workspace roots; run pins across publication, registration, grants, restart and cancellation |
| Box backend execution, mounts, sessions or file transfer | Relevant `sdk/tests/box` and Core Box tests; repeat network delivery on the changed supported backend | Docker/Podman, nsjail or E2B as applicable; host success does not establish another backend's behavior |

```sh
LANGBOT_NETWORK_PLUGIN_E2E=1 LANGBOT_CORE_NETWORK_BACKEND=host \
  uv run --no-sync pytest tests/e2e/test_network_file_plugin_runtime.py \
  --required-suite network_plugin -q -rs --junitxml=network-plugin.xml

# Both PostgreSQL URLs must point to task-owned disposable databases.
# The two-Core database must be fresh; the integration database needs schema/role creation.
export LANGBOT_PERSISTENCE_POSTGRES_URL='postgresql+asyncpg://postgres@127.0.0.1:5432/langbot_test'
export LANGBOT_PERSISTENCE_CORE_POSTGRES_URL='postgresql+asyncpg://postgres@127.0.0.1:5432/langbot_core'
export LANGBOT_PERSISTENCE_MINIO_ENDPOINT='http://127.0.0.1:9000'
# Supply LANGBOT_PERSISTENCE_MINIO_ACCESS_KEY and LANGBOT_PERSISTENCE_MINIO_SECRET_KEY.
export LANGBOT_PERSISTENCE_CORE_E2E=1
uv run --no-sync pytest tests/integration/skill/test_persistent_skill_replicas.py \
  tests/integration/skill/test_legacy_skill_migration.py tests/integration/storage/test_legacy_storage_migration.py \
  tests/integration/persistence/test_skill_content_postgres.py tests/e2e/test_skill_persistence_replicas.py \
  --required-suite skill_persistence -q -rs --junitxml=skill-persistence.xml

# Use another fresh task-owned database for this independent pair of Core processes.
export LANGBOT_PERSISTENCE_CORE_POSTGRES_URL='postgresql+asyncpg://postgres@127.0.0.1:5432/langbot_skill_network'
LANGBOT_SKILL_NETWORK_E2E=1 uv run --no-sync pytest tests/e2e/test_skill_network_runtime.py \
  --required-suite skill_network -q -rs --junitxml=skill-network.xml

# Use a third fresh task-owned database and the disposable MinIO configured above.
export LANGBOT_PERSISTENCE_CORE_POSTGRES_URL='postgresql+asyncpg://postgres@127.0.0.1:5432/langbot_artifact_upload'
LANGBOT_ARTIFACT_CORE_S3=1 uv run --no-sync pytest tests/e2e/test_artifact_persistence.py \
  --required-suite artifact_persistence -q -rs --junitxml=artifact-persistence.xml
```

`tests/utils/required_suites.py` enforces the selected behavior obligations and rejects missing cases, skips, xfails and xpasses. Do not use `-k`, `-m` or `--deselect` to turn partial execution into acceptance. The explicit paths above keep collection narrow; the suite still fails if a required contract is missing.

For an actual legacy-Core upgrade, also run `tests/e2e/test_skill_legacy_upgrade.py`
with `LANGBOT_UPGRADE_OLD_SOURCE`, `LANGBOT_UPGRADE_OLD_PYTHON` (using its own old
SDK), and `LANGBOT_UPGRADE_POSTGRES_URL`. Supply a second fresh database through
`LANGBOT_FRESH_POSTGRES_URL` to check generated-template defaults. This path runs
old Core HTTP writes, migration, source-volume removal, restart and a second
Core. Box is disabled here; Runtime acceptance remains the separate network suite.
The normal daily suite does not provision historical Core interpreters.

`daily-endurance.yml` calls the same reusable persistence acceptance on GitHub-hosted Linux, with the local SDK and temporary loopback PostgreSQL/MinIO services. Only scheduled and full manual Daily runs opt in to the uploaded Artifact lane; the existing P0 persistence checks and workload-only runs keep their previous scope. The mixed media and soak lanes stay in their dedicated workflows; generic strict startup tests do not pick up their opt-in cases. The other endurance/API/provider jobs retain their existing scope.

For platform sandbox metering, use the Core and SDK test roots separately.

```sh
uv run --no-sync pytest -q tests/unit_tests/box/test_cloud_sandbox_billing.py \
  tests/unit_tests/box/test_box_admission.py tests/unit_tests/agent/test_managed_box_turn.py
(cd sdk && uv run pytest -q tests/box/test_platform_usage.py tests/box/test_managed_e2b_recovery.py)
```

The SDK tests use a local provider API and a durable outbox. Check the original
price revision, distinct event IDs, no charge for paused time, and no cursor
advance on failed writes. The Core tests verify the balance gate, the credential
source, retry after a rejected batch, and concurrent flushes. The test reporter
never sends a debit to Space. Test real settlement separately in a designated
billing environment before enabling any new paid provider.

For managed OpenSandbox, provision a disposable account with network-off
enforcement, a trusted image and a persistent private Box data directory. Set
the three operator connection variables in the [Box setup](../docs/en/usage/sandbox/config.mdx#opensandbox).
Keep the self-hosted volume and workspace-profile flags unset. Use the
development environment with the OpenSandbox extra installed.

```sh
export LANGBOT_OPENSANDBOX_CLOUD=1 LANGBOT_OPENSANDBOX_EGRESS_MODE=dns+nft
export LANGBOT_TEST_OPENSANDBOX_BILLING=1
python -m pytest tests/unit_tests/box/test_cloud_sandbox_billing.py -k live_opensandbox -q
(cd sdk && python -m pytest tests/box/test_opensandbox_managed.py -q)
```

Require a rejected underfunded start, a real Runner command, a confirmed
usage event, non-overlapping windows across pause and resume, a stable
`session_generation`, cumulative active milliseconds excluding the paused
interval, a bounded paused allocation count under memory pressure, and deletion
of only the recorded sandbox on restart. Verify that no test sandbox remains.
The Core fixture uses a test reporter. The Space repository owns the opt-in
signed HTTP settlement test with isolated PostgreSQL. Unset the Cloud flag
before exercising the self-hosted backend.

For a backend change, run `sdk/tests/box/test_runtime.py` with the SDK dev
environment. Its synthetic providers exercise scoped probes, automatic
selection, mismatched storage, and the order of shutdown and volume reset.
Run the same installed Runner and file delivery suite on host and Docker
before checking an optional provider. Run the official Runner suite with
both the released and in-tree SDK without installing the optional provider.

For OpenSandbox, follow the [Box setup](../docs/en/usage/sandbox/config.mdx#opensandbox)
and run the network suite with `LANGBOT_CORE_NETWORK_BACKEND=opensandbox` and
`LANGBOT_NETWORK_PLUGIN_E2E=1` on an authorized test service. Install the extra
with `uv sync --dev --extra opensandbox --frozen`. Repeat
`tests/unit_tests/box/test_network_file_transfer.py` with the same backend.
For the SDK file smoke set `LANGBOT_FILE_TRANSFER_BACKEND=opensandbox` and run
`pytest sdk/tests/e2e/test_box_file_transfer_live.py::test_single_sandbox_file_transfer`.
For a single Docker daemon shared by Box and OpenSandbox, opt in with
`LANGBOT_OPENSANDBOX_DOCKER_VOLUMES=1`. Run the entire SDK file smoke module
for the offline wheel and reset cases, then repeat the network suite with
`LANGBOT_NETWORK_AGENT_WORKSPACES=1` to verify restart and conversation isolation.
For remote Docker snapshots unset `LANGBOT_OPENSANDBOX_DOCKER_VOLUMES` and use
`LANGBOT_OPENSANDBOX_STORAGE=snapshot`. Repeat the SDK file smoke with and
without `LANGBOT_OPENSANDBOX_PAUSE_SECONDS=60`. It checks active-owner recovery,
a local Python wheel, resumption and verified deletion. Repeat network_plugin
with `LANGBOT_TEST_EXTERNAL_BOX=1` and `LANGBOT_NETWORK_AGENT_WORKSPACES=1` to
restart an independently authenticated Box process. Core receives no provider
settings in that run. On an operator-verified dns+nft server, additionally set
`LANGBOT_OPENSANDBOX_EGRESS_MODE=dns+nft` and `LANGBOT_TEST_OPENSANDBOX_OFFLINE=1`.
These are opt-in checks on an isolated service. They do not establish production
routing, snapshot capacity, billing compatibility or cross-host TLS.
The suite exercises an installed Runner, grants, file delivery and provider
cleanup. The SDK dev suite runs provider contract tests without a live service.

For explicit model acceptance, use an isolated snapshot service with verified
`dns+nft` egress controls and an approved tool-calling model. Configure the
four live provider settings described in [Artifact QA](ARTIFACT_QA.md) and the
OpenSandbox runtime settings above. Keep credentials outside the checkout.

```sh
LANGBOT_OPENSANDBOX_STORAGE=snapshot LANGBOT_OPENSANDBOX_EGRESS_MODE=dns+nft \
  LANGBOT_LEGACY_PLUGIN_ROOT="$PWD/plugins" LANGBOT_LIVE_LOCALAGENT_OPENSANDBOX=1 \
  uv run --no-sync pytest -q tests/manual/local_agent_opensandbox.py --tb=short
```

The signed HTTP Bot sends synthetic inventory data to the installed LocalAgent.
The test checks the returned CSV against an independent sum, restarts Core and
the external Box worker, checks a second user's isolation, and reruns the saved
script in a replacement sandbox. It verifies the three terminal ledger records,
tool execution and workspace deletion. The test consumes model and sandbox
resources and runs only on explicit request. A deployment-specific provider
adapter can reuse `run_scenario` with a real model requester in place of the
standard LiteLLM profile.

For nsjail, use an already prepared host and its delegated `LANGBOT_NSJAIL_CGROUP_V1_PARENT`. For E2B, use explicitly authorized `E2B_API_KEY`, `E2B_API_URL`, `E2B_SANDBOX_URL` and optional `E2B_TEMPLATE`. Set `LANGBOT_CORE_NETWORK_BACKEND=nsjail` or `e2b` for the same network suite. Do not add credentials, change machine configuration, or expose private development machines as runners for public PR code. These backend runs remain developer acceptance until suitable dedicated infrastructure exists.

Record candidate SHA, SDK source/version, actual service/backend configuration without secrets, command and exit status, JUnit/log evidence, and unverified scope. Report environment failure separately from a product failure. Missing environment or skipped cases leave the relevant acceptance incomplete.
