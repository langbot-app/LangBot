# One-shot Box execution comparison

Issues [#3379](https://github.com/langbot-app/LangBot/issues/3379) and [#3380](https://github.com/langbot-app/LangBot/issues/3380) share a workload: a new, stateless task on an already-running Runtime. This experiment measures a private, empty Docker sandbox prepared before task arrival, a fresh Docker sandbox and a fresh nsjail sandbox. Each sandbox serves exactly one request.

## Observed results

Baseline `69552f23`, one shared eight-CPU Linux development machine, Docker 26.1.3 with the local `python:3.12-alpine` image, nsjail with an existing delegated cgroup v1 parent. Each backend was asked for 0.5 CPU, 128 MiB, 32 PIDs, no network and a read-only root. Docker ran Alpine's Python; nsjail ran the host's Python. The task computed a JSON order total, returned the order ID and wrote it to a fresh workspace. The caller checked the expected value and the receipt after every execution.

Forty trials per strategy, serial, rotating the order of each trio. The 120 instances were distinct. All outputs matched, and the probe found no remaining benchmark containers, jail directories or Docker artifact directories. In milliseconds:

| Strategy | Start P50 / P95 | First result P50 / P95 | Through stop P50 / P95 |
| --- | --- | --- | --- |
| On-demand Docker | 191 / 207 | 747 / 816 | 824 / 907 |
| Precreated Docker (hit) | 188 / 233 before request | 544 / 661 | 623 / 758 |
| On-demand nsjail | 1 / 2 | 48 / 71 | 70 / 93 |

First result includes preparing the request, executing the command and returning stdout from the SDK backend. On-demand rows include backend start time. The precreated row moves startup before the request. Each standby mounts only its own fresh empty workspace; the job data arrives at execution. Cleanup adds the backend stop time. These figures exclude Core, RPC, tenant admission, physical pool claiming and replenishment.

A single idle precreated Docker sandbox showed **120 KiB / 128 MiB** in `docker stats` before its first command. This is a container memory sample; total node cost also includes Docker processes, kernel resources and idle lifetime. The perfect-hit P95 improvement was 155 ms to first result. Pool misses, burst traffic, image pulls and idle hours require deployment data to price.

For a workflow-level check, the opt-in test runs one unchanged Workflow in a disposable self-hosted Core through the HTTP API. The workspace owner selects Docker, nsjail and Docker before three separate runs. Each run verifies the business reply, the execution environment and zero remaining sessions. This exercises explicit selection and clean teardown. The stateless Skill comparison below exercises a separate owner-authorized routing policy. Stateful runs and Cloud admission are outside this experiment.

The second integration test installs a read-only order Skill once through the authenticated upload API. Its package contains a CSV, a reference and a Python entry point. Two Core replicas share one disposable PostgreSQL database and use independent Plugin and Box Runtimes. With identical CPU, memory and PID limits, each Runner activates the pinned revision, reads the reference and executes the script using only the allowed Skill tools. Both the Docker and nsjail runs returned **103** (2 × 17 + 3 × 23). Run metadata recorded the same immutable revision, and the backend session checks identified Docker and nsjail respectively. The full test including setup and teardown passed in 69.61 s; this is a functional check.

## Reproduction

Run on a Linux execution host with the Core/SDK dependencies, Docker image available locally and working nsjail isolation. On cgroup v1, set `LANGBOT_NSJAIL_CGROUP_V1_PARENT` to an existing delegated parent. The SDK's nsjail namespace, mount and network readiness checks must pass. On cgroup v2 omit the parent.

```shell
PYTHONPATH=sdk/src python scripts/probes/box_short_task.py \
    --samples 40 --image python:3.12-alpine \
    --cgroup-v1-parent "${LANGBOT_NSJAIL_CGROUP_V1_PARENT:-}" > short-task.json

LANGBOT_TEST_WORKFLOW_BOX=1 LANGBOT_TEST_SHORT_TASK_BACKENDS=1 \
    BOX__NSJAIL__CGROUP_V1_PARENT="${LANGBOT_NSJAIL_CGROUP_V1_PARENT:-}" \
    python -m pytest -q tests/e2e/test_workflow_e2e.py tests/e2e/box_short_task_workflow.py \
    -k 'test_workflow_box_code_node_e2e or test_stateless_workflow_uses_selected_backend_before_each_run'
```

For the Skill comparison, point `LANGBOT_PERSISTENCE_CORE_POSTGRES_URL` at a fresh, disposable PostgreSQL database with the vector extension available. The two-runtime fixture uses the existing delegated cgroup v1 parent from `LANGBOT_NSJAIL_CGROUP_V1_PARENT`. The selection made by the workspace owner applies to the next run.

```shell
BOX__LOCAL__IMAGE=python:3.12-alpine LANGBOT_TEST_SHORT_TASK_BACKENDS=1 LANGBOT_CORE_NETWORK_BACKEND=nsjail \
    python -m pytest -q tests/e2e/box_short_task_skill.py
```
