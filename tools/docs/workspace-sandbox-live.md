# Live workspace sandbox checks

Run from the repository root in the project Python environment on Linux.
The [test module](../../tests/integration/api/test_workspace_sandbox_live.py)
uses the workspace API, the Box RPC client and real backends. With both opt-ins
unset, all 13 cases skip.

## Daily Docker check

Use a local Docker daemon with bind mounts and CPU, memory and PID limits
enabled. Preload `python:3.12-alpine` or set `LANGBOT_WORKSPACE_TEST_IMAGE` to
its local mirror tag.

```sh
unset LANGBOT_LIVE_WORKSPACE_BACKENDS
LANGBOT_DAILY_DOCKER_LIMITS=1 python -m pytest -q \
  'tests/integration/api/test_workspace_sandbox_live.py::test_live_workspace_limits_snapshot_capacity_timeout_and_kernel[docker]'
```

Expect one pass. This checks Docker's actual container settings, capacity
after a policy change, the original task's limits, new session timeout and idle
cleanup. No E2B credentials or nsjail setup are needed. The controller and
command synchronize through a marker in the test's own temporary mount.
File RPCs would queue behind the running command on the same session lock.

## Dedicated three-backend run

Reserve an isolated test environment and run serially. In addition to Docker,
provide the following.

- Install nsjail and set `LANGBOT_NSJAIL_CGROUP_V1_PARENT` to an empty,
  delegated cgroup v1 parent for CPU, memory (including memsw) and PID limits.
- Inject `E2B_API_URL`, `E2B_SANDBOX_URL` and `E2B_API_KEY` from the test
  environment. Verify both endpoints belong to the intended self-hosted
  provider before running. Use a dedicated test tenant with a `base` template,
  room for 16 concurrent sandboxes and support for disabling internet access.
  The save/check case expects template inspection to be unsupported and
  explicit validation to execute in a temporary sandbox.
- Record the installed E2B version and confirm the provider implements its
  creation, listing, detail, connection and deletion routes. Never enable
  internet access to work around a failed offline validation.

```sh
unset LANGBOT_DAILY_DOCKER_LIMITS
LANGBOT_LIVE_WORKSPACE_BACKENDS=1 python -m pytest -q -rs \
  tests/integration/api/test_workspace_sandbox_live.py
```

Expect 13 passes. Seven cases switch backends or refresh E2B while an old
task runs, three check isolation at 2, 8 and 16 concurrent sandboxes, one
separates saving settings from explicit validation, and two verify Docker
and nsjail limits. A skipped case leaves that behavior unverified.

Compare the tenant's sandbox list, test containers and cgroup children
before and after each run. Stop if resources remain and identify the owner
before cleanup. Keep raw logs and test reports private.
