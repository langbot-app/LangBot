"""Select CI boundaries from the full Git diff, never the Actions 300-file paths list."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys


LANES = (
    'core',
    'core_full',
    'compatibility',
    'sdk',
    'persistence',
    'permissions',
    'box',
    'frontend',
    'docs',
    'plugins',
    'packaging',
    'production_image',
    'workflows',
    'compiled_cli',
    'plugin_identity',
    'seekdb',
)

ALL = set(LANES)
CORE_BOUNDARIES = {
    'core',
    'core_full',
    'sdk',
    'permissions',
    'persistence',
    'box',
    'frontend',
    'compiled_cli',
    'plugin_identity',
    'seekdb',
}


def under(path, *prefixes):
    return any(path.startswith(prefix) for prefix in prefixes)


CI_TOOL_PATHS = {
    'tools/ci_web.py',
    'tools/ci_web_areas.py',
    'tools/ci_core_shards.py',
    'tools/ci_core_tests.py',
    'tools/ci_startup.py',
    'tools/verify_junit.py',
    'tools/check_ci_telemetry.py',
    'tools/tests/test_p0_acceptance.py',
}
# Tools modules imported directly by tests/e2e/*.py (keep full E2E and LocalAgent active).
E2E_TOOL_PATHS = {
    'tools/runners/mock_llm.py',
    'tools/base/env.py',
    'tools/base/fake_llm.py',
    'tools/base/http_bot.py',
    'tools/cases/lifecycle.py',
    'tools/runners/restart_checks.py',
    'tools/base/service_logs.py',
}
REGRESSION_TOOL_PREFIXES = (
    'tools/runners/',
    'tools/base/',
    'tools/capabilities/',
    'tools/cases/',
    'tools/profiles/',
    'tools/contracts/',
    'tools/fixtures/',
    'tools/tests/',
)
# Workflows that only sync, notify, build or publish. No PR test suite executes
# them, so editing one cannot change the result of a Core, SDK or plugin check.
STANDALONE_WORKFLOWS = {
    '.github/workflows/build-desktop.yaml',
    '.github/workflows/build-dev-image.yaml',
    '.github/workflows/build-docker-image.yml',
    '.github/workflows/build-fnos-fpk.yaml',
    '.github/workflows/build-release-artifacts.yaml',
    '.github/workflows/changelog-sync.yml',
    '.github/workflows/cla.yml',
    '.github/workflows/context7-refresh.yml',
    '.github/workflows/platform-adapter-review-notice.yml',
    '.github/workflows/publish-to-pypi.yml',
    '.github/workflows/sdk-publish.yml',
    '.github/workflows/sync-blog-articles.yml',
    '.github/workflows/sync-github-wiki.yml',
    '.github/workflows/sync-landing-submodule.yml',
    '.github/workflows/test-dev-image.yaml',
}
# Repository metadata and editor/bot configuration that no test, build or image reads.
UNTESTED_ROOT_FILES = {
    '.mcp.json',
    '.pre-commit-config.yaml',
    'codecov.yml',
    'context7.json',
    '.github/dependabot.yml',
    '.github/pull_request_template.md',
}
# README images and announcement data (res/), the desktop launcher (built and
# checked by build-desktop.yaml on its own paths) and agent skills with the lbs
# harness (skills/). Core, SDK and plugin suites do not read them; the one
# skills/ fixture used by tools/profiles runs in Core Smoke on every PR.
UNTESTED_PREFIXES = ('res/', 'desktop/', 'skills/')
# Core Smoke starts Core, the Runtime, plugins and a Box from the checkout. These
# locations are not read by that stack or by the regression-tool tests.
SMOKE_UNAFFECTED_PREFIXES = ('docs/', 'dev-docs/', 'res/', 'desktop/', 'examples/', '.github/ISSUE_TEMPLATE/')
SMOKE_SKILL_FIXTURES = 'skills/skills/langbot-testing/fixtures/'


def affects_smoke(paths):
    """Return whether any path can change the result of Core Smoke."""
    if not paths:
        return True
    if all(path.startswith('web/') for path in paths):
        from tools.ci_web import select_web

        # Core Smoke does not consume the UI sources or leaf tests in a
        # focused plan. Keep shared fixtures, harness and fallback runs.
        if select_web(paths)['mode'] == 'focused':
            return False
    for path in paths:
        if path in UNTESTED_ROOT_FILES or under(path, *SMOKE_UNAFFECTED_PREFIXES):
            continue
        if '/' not in path and (path.endswith('.md') or path in {'LICENSE', 'CLAUDE.md'}):
            continue
        if under(path, 'skills/') and not under(path, SMOKE_SKILL_FIXTURES):
            continue
        return True
    return False


def _is_ci_tool(path):
    return path in CI_TOOL_PATHS or (path.startswith('tools/tests/test_ci_') and path.endswith('.py'))


def _is_valid_sha(value):
    return bool(re.fullmatch('[0-9a-f]{40}', value)) and value != '0' * 40


def classify(paths):
    lanes = set()
    for path in paths:
        if under(path, 'sdk/', 'docker/', 'packaging/') or path in {
            'Dockerfile',
            '.dockerignore',
            'pyproject.toml',
            'uv.lock',
            'scripts/build/stamp_build_revision.py',
            'scripts/build/check_core_artifacts.py',
            '.github/workflows/core-packaging.yml',
            '.github/actions/classify-test-changes/action.yml',
            '.github/actions/classify-test-changes/classify.py',
            'web/package.json',
            'web/pnpm-lock.yaml',
        }:
            lanes.add('production_image')
        # The lightweight tools job lacks the Runtime dependencies for Box simulations.
        if under(
            path,
            'tools/capabilities/box/',
            'tools/cases/box/',
            'tools/base/deterministic_clock.py',
            'tools/base/deterministic_scheduler.py',
            'tools/runners/box_dst.py',
            'tools/tests/test_box_dst.py',
            'tests/manual/sqlite_write_admission.py',
        ):
            lanes.add('box')
        if path in STANDALONE_WORKFLOWS:
            lanes.add('workflows')
        elif path in UNTESTED_ROOT_FILES or under(path, *UNTESTED_PREFIXES):
            continue
        elif under(path, '.github/workflows/', '.github/actions/') or _is_ci_tool(path):
            lanes |= ALL - {'production_image'}
        elif path == 'scripts/probes/cloud_runtime_soak.py':
            # This standalone probe has an explicit Core test target in tools/ci_core_tests.py.
            lanes |= {'core', 'packaging'}
        elif under(path, 'tools/'):
            if path in {'tools/capabilities/browser_coverage.py', 'tools/capabilities/coverage.py'}:
                lanes.add('frontend')
            if path in E2E_TOOL_PATHS:
                # Imported by tests/e2e/test_*.py; keep full E2E and LocalAgent lanes active.
                lanes |= {'core', 'box', 'packaging'}
            elif path == 'tools/runners/opensandbox_ci.py':
                lanes |= {'core', 'sdk', 'box', 'packaging'}
            elif path.endswith('.md'):
                lanes.add('packaging')
            elif under(path, *REGRESSION_TOOL_PREFIXES):
                # Core Smoke already runs tools/tests and regression_ci on every PR;
                # keep PR API contracts (via core) and packaging exclusion checks.
                lanes |= {'core', 'packaging'}
            else:
                lanes |= ALL - {'production_image'}
        elif path in {'pyproject.toml', 'uv.lock', 'pytest.ini', 'run_tests.sh', 'Makefile'}:
            lanes |= ALL - {'docs', 'workflows'}
        elif under(path, 'renderer/', 'src/langbot/pkg/render/'):
            lanes |= {'core', 'permissions', 'plugin_identity'}
        elif under(path, 'sdk/'):
            lanes |= CORE_BOUNDARIES | {'compatibility', 'plugins', 'packaging'}
        elif under(path, 'plugins/'):
            lanes |= {'plugins', 'packaging'}
            if under(path, 'plugins/KnowledgeEngine/LangRAG/'):
                lanes.add('frontend')
            if under(path, 'plugins/misc/AgentTeam/'):
                # The startup suite installs the board and delegates through the real Runtime.
                lanes |= {'core', 'permissions'}
            if under(path, 'plugins/Runner/', 'plugins/scripts/') or path == 'plugins/catalog.json':
                lanes |= {'core', 'sdk', 'permissions', 'box', 'plugin_identity'}
        elif under(path, 'web/'):
            lanes.add('frontend')
            if path == 'web/src/app/home/components/workspace-settings/ExecutionEnvironmentPanel.tsx':
                lanes |= {'core', 'sdk', 'box'}
            if path in {'web/package.json', 'web/package-lock.json', 'web/pnpm-lock.yaml'}:
                lanes.add('packaging')
        elif under(path, 'docs/'):
            lanes.add('docs')
        elif under(path, 'dev-docs/', '.github/ISSUE_TEMPLATE/') or (
            '/' not in path and (path.endswith('.md') or path in {'LICENSE', 'CLAUDE.md'})
        ):
            continue
        elif path == '.gitignore':
            # Build backends use it to choose packaged files; it changes no runtime behavior.
            lanes.add('packaging')
        elif under(path, 'examples/'):
            # Standalone integration samples. Only the browser suite loads one of
            # them, as a sandboxed plugin asset.
            if under(path, 'examples/plugin-page-ui/'):
                lanes.add('frontend')
        elif under(path, 'docker/', 'packaging/') or path in {
            'Dockerfile',
            'Dockerfile.acceptance',
            '.dockerignore',
            '.gitattributes',
            'MANIFEST.in',
            'scripts/build/check_core_artifacts.py',
            'scripts/build/check_sdk_release_pin.py',
            'scripts/build/stamp_build_revision.py',
        }:
            lanes |= {'compatibility', 'packaging', 'core_full', 'core', 'sdk', 'box', 'persistence'}
        elif path == 'scripts/build/sign_runtime_harnesses.py':
            lanes |= {'core', 'permissions', 'persistence', 'frontend', 'box'}
        elif under(path, 'src/langbot/', 'tests/'):
            lanes.add('core')
            if under(path, 'tests/daily/browser_', 'tests/daily/test_browser_journeys.py', 'src/langbot/pkg/provider/'):
                lanes.add('frontend')

            # Runtime discovery feeds the WebUI and run grants use the persistent ledger.
            # The paired lbctl binary is opt-in, independent of the released CLI checks.
            if under(
                path,
                'src/langbot/pkg/agent/runner/runtime_',
                'src/langbot/pkg/entity/runtime_harness.py',
                'src/langbot/pkg/api/application/runtime_operations.py',
                'src/langbot/pkg/api/http/controller/runtime_assets.py',
                'src/langbot/pkg/api/http/controller/groups/runtimes.py',
                'src/langbot/pkg/api/http/service/runtime_device.py',
                'src/langbot/pkg/api/http/service/runtime_pairing.py',
                'src/langbot/pkg/agent/runner/runtime_access.py',
                'src/langbot/pkg/entity/persistence/execution_runtime.py',
                'src/langbot/pkg/persistence/alembic/versions/0082_runtime_pairing.py',
                'tests/unit_tests/agent/test_runtime_operations.py',
                'tests/integration/api/test_runtime_gateway.py',
                'tests/e2e/test_lbctl_runtime.py',
                'tests/e2e/test_lbctl_knowledge.py',
                'tests/e2e/test_runtime_file_delivery.py',
                'tests/e2e/test_agent_file_journey.py',
                'tests/e2e/test_workflow_agent_recovery.py',
                'tests/e2e/utils/workflow_acp_peer.py',
                'tests/e2e/utils/workflow_recovery_crash.py',
                'tests/e2e/utils/journey_storage.py',
                'tools/verify_agent_journeys.py',
                'src/langbot/pkg/workflow/delegation',
                'src/langbot/pkg/workflow/checkpoint.py',
                'src/langbot/pkg/persistence/alembic/versions/0083_workflow_delegation.py',
                'src/langbot/pkg/api/application/workflow_operations.py',
                'tests/e2e/test_runtime_turn_projection.py',
                'tests/e2e/utils/commission_acp_peer.py',
                'src/langbot/pkg/agent/runner/file_handoff.py',
                'tests/e2e/utils/file_acp_peer.py',
                'tests/e2e/utils/codex_order_app_server.py',
                'tests/unit_tests/agent/test_harness_release.py',
            ):
                lanes |= {'permissions', 'persistence', 'frontend', 'box'}
            if path in {
                'src/langbot/pkg/command/runner_sessions.py',
                'src/langbot/pkg/agent/runner/session_controls.py',
                'tests/e2e/test_runner_public_files.py',
                'tests/e2e/utils/public_file_runner.py',
            }:
                lanes |= {'sdk', 'plugins', 'plugin_identity'}
            if under(
                path,
                'src/langbot/pkg/core/',
                'src/langbot/pkg/config/',
                'src/langbot/templates/',
                'tests/conftest.py',
                'tests/utils/',
                'tests/smoke/',
            ):
                lanes |= CORE_BOUNDARIES
            if under(
                path,
                'src/langbot/pkg/api/',
                'src/langbot/pkg/workspace/',
                'src/langbot/pkg/entity/',
                'tests/unit_tests/api/',
                'tests/unit_tests/workspace/',
            ):
                lanes |= {'permissions', 'persistence', 'sdk', 'compiled_cli', 'frontend'}
            if under(
                path,
                'src/langbot/pkg/persistence/',
                'src/langbot/pkg/rag/',
                'src/langbot/pkg/agent/runner/run_journal.py',
                'src/langbot/pkg/agent/runner/run_ledger_store.py',
                'src/langbot/pkg/agent/runner/orchestrator.py',
                'src/langbot/pkg/agent/runner/handoff.py',
                'src/langbot/pkg/agent/assignment.py',
                'src/langbot/pkg/agent/delegation.py',
                'src/langbot/pkg/agent/runner/run_inputs.py',
                'src/langbot/pkg/utils/execution_lease.py',
                'src/langbot/pkg/workspace/service.py',
                'tests/unit_tests/agent/test_handoff_',
                'tests/integration/storage/test_event_',
                'tests/integration/storage/test_eba_artifacts.py',
                'src/langbot/pkg/agent/runner/dashboard_inputs.py',
                'src/langbot/pkg/agent/schedule_executor.py',
                'src/langbot/pkg/schedule/schemas.py',
                'tests/integration/storage/test_task_',
                'src/langbot/pkg/agent/runner/input_spool.py',
                'src/langbot/pkg/agent/runner/errors.py',
                'src/langbot/pkg/agent/runner/output_files.py',
                'src/langbot/pkg/agent/runner/platform_tools.py',
                'src/langbot/pkg/plugin/handler.py',
                'src/langbot/pkg/plugin/dashboard_media.py',
                'src/langbot/pkg/plugin/input_attachment_actions.py',
                'src/langbot/pkg/plugin/output_file_actions.py',
                'src/langbot/pkg/agent/runner/run_context.py',
                'src/langbot/pkg/platform/adapters/websocket/',
                'src/langbot/pkg/box/agent_retention.py',
                'src/langbot/pkg/box/checkpoint',
                'src/langbot/pkg/box/assistant.py',
                'src/langbot/pkg/box/workspace_service.py',
                'tests/unit_tests/box/test_workspace_providers.py',
                'tests/unit_tests/box/test_workspace_checkpoints.py',
                'tests/unit_tests/box/test_managed_workspace_checkpoint.py',
                'tests/unit_tests/box/test_agent_retention.py',
                'src/langbot/pkg/storage/',
                'src/langbot/pkg/entity/persistence/',
                'tests/integration/persistence/',
                'tests/unit_tests/persistence/',
                'tests/unit_tests/storage/',
            ):
                lanes |= {'persistence', 'permissions'}
            if under(
                path,
                'src/langbot/pkg/box/',
                'src/langbot/pkg/skill/',
                'src/langbot/pkg/plugin/',
                'src/langbot/pkg/pipeline/',
                'src/langbot/pkg/agent/',
                'src/langbot/pkg/api/http/service/schedule.py',
                'src/langbot/pkg/api/application/assistant_operations.py',
                'src/langbot/pkg/api/http/controller/groups/assistant.py',
                'src/langbot/pkg/schedule/schemas.py',
                'tests/integration/storage/test_task_',
                'src/langbot/pkg/workflow/',
                'src/langbot/pkg/api/http/service/workflow.py',
                'src/langbot/pkg/api/http/service/workflow_run.py',
                'src/langbot/pkg/storage/',
                'tests/unit_tests/box/',
                'tests/unit_tests/plugin/',
                'tests/unit_tests/pipeline/',
                'tests/unit_tests/agent/',
                'tests/unit_tests/workflow/',
                'tests/integration/box/',
                'tests/e2e/',
            ):
                lanes |= {'box', 'sdk', 'permissions'}
            if under(
                path,
                'src/langbot/pkg/rag/',
                'src/langbot/pkg/vector/',
                'tests/unit_tests/rag/',
                'tests/unit_tests/vector/',
            ):
                lanes |= {'seekdb', 'sdk'}
            if under(
                path,
                'src/langbot/pkg/command/',
                'src/langbot/pkg/plugin/',
                'src/langbot/pkg/platform/',
                'src/langbot/pkg/pipeline/',
                'src/langbot/pkg/entity/',
                'tests/unit_tests/command/',
                'tests/unit_tests/plugin/',
                'tests/unit_tests/platform/',
            ):
                lanes |= {'plugin_identity', 'plugins'}
            if under(path, 'tests/integration/', 'tests/e2e/', 'src/langbot/web/'):
                lanes |= {'box', 'persistence', 'permissions', 'sdk', 'frontend'}
        elif under(path, 'scripts/') or path == 'main.py':
            lanes |= CORE_BOUNDARIES | {'packaging', 'plugins'}
        else:
            # A new top-level source/config location must not silently bypass CI.
            lanes |= ALL
    return lanes


def resolve_diff_base(base, event='', pr_head=''):
    if not _is_valid_sha(base):
        raise ValueError('No valid base commit')
    if event == 'pull_request' and _is_valid_sha(pr_head):
        # On pull_request runs, actions/checkout checks out GitHub's synthetic
        # 2-parent merge commit (p1 = current target base tip, p2 = PR head).
        # github.event.pull_request.base.sha can lag behind p1 when the target
        # branch advances; diffing p1..HEAD isolates the PR's actual changes
        # without dragging in unrelated commits already on the target branch.
        parents = subprocess.check_output(['git', 'rev-list', '--parents', '-n', '1', 'HEAD'], text=True).split()[1:]
        if len(parents) == 2 and parents[1] == pr_head:
            is_ancestor = subprocess.run(
                ['git', 'merge-base', '--is-ancestor', base, parents[0]],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if is_ancestor.returncode == 0:
                return parents[0]
    return base


def diff(base, event='', pr_head=''):
    effective_base = resolve_diff_base(base, event=event, pr_head=pr_head)
    # HEAD is the synthetic PR merge commit. Do not hide the source side of renames.
    data = subprocess.check_output(['git', 'diff', '--name-only', '--no-renames', '-z', effective_base, 'HEAD', '--'])
    return [path.decode('utf-8') for path in data.split(b'\0') if path]


def main():
    event = os.environ['EVENT_NAME']
    paths = []
    # Only a complete pull-request diff may skip the smoke; pushes and manual runs always keep it.
    smoke = True
    if event in {'pull_request', 'push'}:
        try:
            paths = diff(os.environ.get('BASE_SHA', ''), event=event, pr_head=os.environ.get('PR_HEAD_SHA', ''))
        except (subprocess.CalledProcessError, ValueError) as exc:
            print(f'Change detection unavailable ({exc}); selecting all CI lanes.')
            lanes = ALL
        else:
            lanes = classify(paths) if paths else ALL
            smoke = event != 'pull_request' or affects_smoke(paths)
    else:
        lanes = ALL
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
        print('changed_paths=' + json.dumps(paths, ensure_ascii=True), file=output)
        for lane in LANES:
            print(f'{lane}={str(lane in lanes).lower()}', file=output)
        print(f'smoke={str(smoke).lower()}', file=output)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a', encoding='utf-8') as output:
            print('### Regression selection\n', file=output)
            print(f'Compared {len(paths)} paths. Selected: {", ".join(sorted(lanes)) or "none"}.', file=output)
            print(f'Not selected: {", ".join(sorted(ALL - lanes)) or "none"}.', file=output)
            print(f'Core Smoke: {"run" if smoke else "not affected by these paths"}.', file=output)


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    main()
