"""Select changed Core suites and verify their CI evidence."""

import argparse
import json
import os
import re
from pathlib import Path, PurePosixPath
import runpy
import shlex
import subprocess
import sys

if __package__:
    from .ci_web import command as web_command, select_web
else:
    from ci_web import command as web_command, select_web


ROOT = Path(__file__).resolve().parents[1]
UNIT_AREAS = {
    'agent': ('agent', 'pipeline', 'provider'),
    'alerts': ('api', 'cloud', 'core', 'telemetry', 'workspace'),
    'api': ('api', 'plugin', 'workspace'),
    'box': ('box', 'agent', 'plugin'),
    'cloud': ('cloud', 'core', 'workspace'),
    'command': (
        'command',
        'pipeline',
        'agent/test_orchestrator_integration.py',
        # Scoped commands share admission, help, route previews and platform menu generation.
        'platform/test_bot_command_routing.py',
        'platform/test_platform_command_registration.py',
        'platform/test_group_command_bypass.py',
        'api/service/test_bot_group_commands_and_route_filters.py',
    ),
    'discover': ('discover', 'plugin'),
    'message_policy': ('message_policy', 'agent', 'api', 'core', 'persistence', 'pipeline', 'platform', 'telemetry'),
    'notification': ('api', 'cloud', 'core', 'workspace'),
    'operation_trace': (
        'test_operation_trace_incremental.py',
        'test_operation_trace_integrity.py',
        'test_operation_trace_tenant_scope.py',
    ),
    'pipeline': ('pipeline', 'agent', 'plugin', 'provider'),
    'platform': (
        'platform',
        'pipeline',
        # Route filter fields and command admission are shared with BotService previews and operation docs.
        'api/service/test_bot_group_commands_and_route_filters.py',
        'api/test_route_filter_docs.py',
    ),
    'plugin': ('plugin', 'agent', 'api', 'box', 'core', 'discover', 'pipeline', 'platform', 'rag'),
    'provider': ('provider', 'agent', 'pipeline'),
    'rag': ('rag', 'plugin', 'vector'),
    'schedule': ('schedule', 'persistence', 'api', 'plugin', 'box'),
    'skill': ('agent', 'api', 'box', 'core', 'plugin', 'provider', 'skill', 'storage'),
    'storage': ('storage', 'agent', 'api', 'box', 'core', 'persistence', 'plugin', 'provider', 'rag'),
    'survey': ('survey', 'api'),
    'telemetry': ('telemetry', 'api'),
    'vector': ('vector', 'rag'),
    'workflow': ('workflow', 'platform', 'schedule', 'api'),
    'workspace': (
        'workspace',
        'api',
        'cloud',
        'core',
        'persistence',
        'pipeline',
        'platform',
        'plugin',
        'provider',
        'rag',
        'telemetry',
        'utils',
        'vector',
    ),
}
INTEGRATION_AREAS = {
    'agent': ('api', 'pipeline', 'plugin'),
    'alerts': ('api',),
    'api': ('api', 'plugin'),
    'box': ('api', 'plugin', 'skill'),
    'cloud': ('api',),
    'command': ('pipeline',),
    'discover': ('plugin',),
    'message_policy': ('api', 'persistence', 'pipeline'),
    'notification': ('api',),
    'operation_trace': ('api',),
    'pipeline': ('pipeline', 'api', 'plugin'),
    'platform': ('pipeline', 'platform'),
    'plugin': ('api', 'persistence', 'pipeline', 'plugin', 'storage'),
    'provider': ('pipeline', 'plugin'),
    'rag': ('plugin', 'vector', 'persistence'),
    'schedule': ('api', 'plugin'),
    'skill': ('api', 'plugin', 'skill'),
    'storage': ('api', 'persistence', 'plugin', 'skill', 'storage'),
    'survey': ('api',),
    'telemetry': ('api',),
    'vector': ('vector', 'persistence'),
    'workflow': ('persistence', 'api'),
    'workspace': ('api', 'persistence', 'pipeline', 'plugin', 'skill', 'storage', 'vector'),
}
TEST_ROOTS = ('tests/unit_tests', 'tests/integration', 'tests/smoke', 'tests/e2e')
FULL = (['tests/unit_tests', 'tests/smoke'], ['tests/integration'])
PYTHON_INPUTS = {'pyproject.toml', 'uv.lock', 'sdk/pyproject.toml', 'sdk/uv.lock', '.python-version', 'pytest.ini'}
# A receiver observes the real heartbeat window and command/permission delivery.
# Include these paths on broad PRs even if the change also touches unrelated files.
RECEIVER_INPUTS = (
    'src/langbot/pkg/telemetry/',
    'src/langbot/pkg/command/',
    'src/langbot/pkg/message_policy/',
    'src/langbot/pkg/agent/',
    'src/langbot/pkg/core/',
    'src/langbot/pkg/pipeline/',
    'src/langbot/pkg/plugin/',
    'src/langbot/pkg/platform/adapters/http_bot/',
    'src/langbot/pkg/api/application/plugin_permissions.py',
    'src/langbot/pkg/api/http/controller/groups/agents.py',
    'src/langbot/pkg/api/http/controller/groups/monitoring.py',
    'src/langbot/pkg/api/http/controller/groups/platform/bots.py',
    'src/langbot/pkg/api/http/service/monitoring',
    'src/langbot/pkg/api/http/service/bot',
    'sdk/src/langbot_plugin/runtime/',
    'tests/e2e/test_message_policy_telemetry.py',
    'tests/e2e/conftest.py',
    'tests/e2e/utils/',
    'tests/conftest.py',
    'tools/base/http_bot.py',
    'tools/ci_startup.py',
    '.github/workflows/run-tests.yml',
)
RUNTIME_OPERATION_TEST = 'tests/unit_tests/agent/test_runtime_operations.py'
RUNTIME_GATEWAY_TEST = 'tests/integration/api/test_runtime_gateway.py'
RUNTIME_E2E_TEST = 'tests/e2e/test_lbctl_runtime.py'
HARNESS_RELEASE_TEST = 'tests/unit_tests/agent/test_harness_release.py'
RUNTIME_KNOWLEDGE_TEST = 'tests/e2e/test_lbctl_knowledge.py'
RUNTIME_FILE_TEST = 'tests/e2e/test_runtime_file_delivery.py'
PUBLIC_RUNNER_FILES = 'tests/e2e/test_runner_public_files.py'
WORKFLOW_RECOVERY_TEST = 'tests/e2e/test_workflow_agent_recovery.py'
RUNTIME_TURN_TEST = 'tests/e2e/test_runtime_turn_projection.py'
RUNTIME_JOURNEY_TEST = 'tests/e2e/test_agent_file_journey.py'
LBCTL_RUNTIME_PATHS = (
    WORKFLOW_RECOVERY_TEST,
    'tests/e2e/utils/workflow_acp_peer.py',
    'tests/e2e/utils/workflow_recovery_crash.py',
    'tests/e2e/utils/journey_storage.py',
    'tools/verify_agent_journeys.py',
    'src/langbot/pkg/workflow/delegation',
    'src/langbot/pkg/workflow/checkpoint.py',
    'src/langbot/pkg/persistence/alembic/versions/0083_workflow_delegation.py',
    'src/langbot/pkg/api/application/workflow_operations.py',
    RUNTIME_TURN_TEST,
    RUNTIME_JOURNEY_TEST,
    'tests/e2e/utils/commission_acp_peer.py',
    'src/langbot/pkg/agent/runner/file_handoff.py',
    'scripts/build/sign_runtime_harnesses.py',
    'src/langbot/pkg/entity/runtime_harness.py',
    HARNESS_RELEASE_TEST,
    RUNTIME_KNOWLEDGE_TEST,
    RUNTIME_FILE_TEST,
    'tests/e2e/utils/file_acp_peer.py',
    'tests/e2e/utils/codex_order_app_server.py',
    'src/langbot/pkg/agent/runner/runtime_',
    'src/langbot/pkg/api/application/runtime_operations.py',
    'src/langbot/pkg/api/http/controller/runtime_assets.py',
    'src/langbot/pkg/api/http/controller/groups/runtimes.py',
    'src/langbot/pkg/api/http/service/runtime_device.py',
    'src/langbot/pkg/api/http/service/runtime_pairing.py',
    'src/langbot/pkg/agent/runner/runtime_access.py',
    'src/langbot/pkg/entity/persistence/execution_runtime.py',
    'src/langbot/pkg/persistence/alembic/versions/0082_runtime_pairing.py',
    'src/langbot/pkg/api/http/service/apikey.py',
    RUNTIME_OPERATION_TEST,
    RUNTIME_GATEWAY_TEST,
    RUNTIME_E2E_TEST,
)
SCHEDULED_TASK_PATHS = (
    'src/langbot/pkg/schedule/',
    'src/langbot/pkg/persistence/repositories/schedule.py',
    'src/langbot/pkg/entity/persistence/schedule.py',
    'src/langbot/pkg/persistence/alembic/versions/0063_scheduled_tasks.py',
    'src/langbot/pkg/api/http/service/schedule.py',
    'src/langbot/pkg/api/http/service/workflow.py',
    'src/langbot/pkg/api/http/controller/groups/schedules.py',
    'src/langbot/pkg/agent/schedule_',
    'src/langbot/pkg/platform/schedule_',
    'src/langbot/pkg/plugin/schedule_executor.py',
    'src/langbot/pkg/box/schedule_executor.py',
    'src/langbot/pkg/workflow/schedule_executor.py',
    'tests/unit_tests/schedule/',
    'tests/unit_tests/persistence/test_schedule_repository.py',
    'sdk/src/langbot_plugin/api/proxies/scheduled_tasks.py',
    'sdk/tests/api/test_scheduled_tasks.py',
)
SCHEDULED_RUNNER_PATHS = SCHEDULED_TASK_PATHS + (
    'src/langbot/pkg/agent/runner/',
    'src/langbot/pkg/plugin/connector.py',
    'src/langbot/pkg/platform/botmgr.py',
    'src/langbot/pkg/platform/adapters/http_bot/',
    'src/langbot/pkg/platform/sources/http_bot',
    'sdk/src/langbot_plugin/api/entities/builtin/runner/',
    'plugins/Runner/dify-agent/',
    'plugins/Runner/coze-agent/',
    'plugins/Runner/n8n-agent/',
    'plugins/Runner/tests/test_external_schedule.py',
    'tests/e2e/test_external_runners_protocol_e2e.py',
    'tests/e2e/test_scheduled_tasks_e2e.py',
    'tests/e2e/utils/external_runner_simulators.py',
    'tests/e2e/utils/runner_runtime.py',
    'tests/e2e/utils/config_factory.py',
    'tests/e2e/utils/process_manager.py',
    'tests/utils/required_suites.py',
    'tools/base/env.py',
    'tools/base/http_bot.py',
)


def select_core_tests(paths, full, root):
    if full or not paths:
        return FULL
    unit = {'tests/smoke'}
    integration = set()
    for raw in paths:
        path = PurePosixPath(raw)
        if path.is_absolute() or '..' in path.parts:
            return FULL
        name = path.as_posix()
        if name.startswith(LBCTL_RUNTIME_PATHS):
            # The control connection and its HTTP operations share one run grant.
            unit.update((RUNTIME_OPERATION_TEST, HARNESS_RELEASE_TEST))
            integration.add(RUNTIME_GATEWAY_TEST)
        if name in {'tools/base/observations.py', 'scripts/probes/cloud_runtime_soak.py'}:
            unit.add('tests/unit_tests/utils/test_cloud_runtime_soak.py')
        elif name.startswith('src/langbot/'):
            if path.suffix not in ('.pyc', '.md'):
                if len(path.parts) < 5 or path.parts[2] != 'pkg' or path.parts[3] not in UNIT_AREAS:
                    return FULL
                area = path.parts[3]
                unit.update(f'tests/unit_tests/{item}' for item in UNIT_AREAS[area])
                # The schedule telemetry contract also checks reason codes defined by executors.
                if name == 'src/langbot/pkg/schedule/engine.py' or path.match('src/langbot/pkg/*/schedule_*.py'):
                    unit.add('tests/unit_tests/telemetry/test_schedule_usage.py')
                # Legacy root-level regressions also exercise these source areas.
                unit.update(test.relative_to(root).as_posix() for test in (root / 'tests/unit_tests').glob('test_*.py'))
                integration.update(f'tests/integration/{item}' for item in INTEGRATION_AREAS.get(area, ()))
        elif name.startswith('tests/'):
            test_root = next((prefix for prefix in TEST_ROOTS if name.startswith(prefix + '/')), None)
            if path.suffix == '.md':
                continue
            # A helper, fixture, or removed test can affect more than one module.
            if (
                not test_root
                or path.suffix != '.py'
                or not path.name.startswith('test_')
                or not (root / name).is_file()
            ):
                return FULL
            if test_root == 'tests/unit_tests':
                unit.add(name)
            elif test_root == 'tests/integration' and not name.startswith('tests/integration/box/'):
                # Probe the area, not just the changed file: a slow-only file is
                # deselected in the fast lane, but may run in a service-backed lane.
                area = '/'.join(path.parts[:3])
                integration.add(area if (root / area).is_dir() else test_root)
    if any(not (root / target).exists() for target in unit | integration):
        raise ValueError('Mapped Core test target missing; update UNIT_AREAS/INTEGRATION_AREAS')

    def remove_redundant(targets):
        return sorted(item for item in targets if not any(item.startswith(parent + '/') for parent in targets))

    return remove_redundant(unit), remove_redundant(integration)


def _enabled(key):
    value = os.environ.get(key)
    if value not in ('true', 'false'):
        raise ValueError(f'Missing or invalid CI selection: {key}')
    return value == 'true'


# A unit module can also supply mandatory service-backed cases. A normal unit
# run can skip them; only the dedicated jobs enforce completion without skips.
SERVICE_TEST = re.compile(
    r'\b(?:pytestmark(?!\s*=\s*pytest\.mark\.asyncio\b)|tests\.integration|TEST_POSTGRES_URL|pytest\.importorskip|pytest\.skip|'
    r'from\s+pytest\s+import\s+mark|mark\.(?!(?:asyncio|parametrize|unit|usefixtures)\b)\w+)\b'
)


def removed_service_marker(paths, root):
    # The PR checkout includes history. Inspect deleted lines too: removing the
    # last marker must not switch off the very gate which detects its absence.
    base = os.environ.get('UNIT_DIFF_BASE')
    if base is None:  # Local planner without a PR event.
        return False
    if not re.fullmatch('[0-9a-f]{40}', base):
        return True
    delta = subprocess.run(
        ['git', 'diff', '--no-renames', '--unified=0', base, 'HEAD', '--', *paths],
        cwd=root,
        text=True,
        capture_output=True,
    )
    return delta.returncode != 0 or any(
        line.startswith('-') and SERVICE_TEST.search(line) for line in delta.stdout.splitlines()
    )


def focused_unit_targets(paths, root):
    """Only ordinary, present unit modules qualify. Moves include their deleted source."""
    selected = set(paths)
    for name in paths:
        path = PurePosixPath(name)
        if (
            len(path.parts) < 3
            or path.parts[:2] != ('tests', 'unit_tests')
            or (len(path.parts) > 3 and path.parts[2] not in {'api', 'pipeline', 'platform', 'workflow'})
            or '..' in path.parts
            or not re.fullmatch(r'test_\w+\.py', path.name)
            or not (root / path).is_file()
            or (root / path).is_symlink()
        ):
            return []

    if removed_service_marker(paths, root):
        return []
    # Tests sometimes import helpers from other test modules. Follow literal
    # module references across directories (including relative imports).
    consumers = {}
    for source in (root / 'tests').rglob('*.py'):
        if source.is_symlink():
            return []
        for stem in set(re.findall(r'\btest_\w+\b', source.read_text(encoding='utf-8'))):
            consumers.setdefault(stem, set()).add(source.relative_to(root).as_posix())
    pending = list(selected)
    while pending:
        module = pending.pop()
        if SERVICE_TEST.search((root / module).read_text(encoding='utf-8')):
            return []
        for name in consumers.get(PurePosixPath(module).stem, set()) - selected:
            if not name.startswith('tests/unit_tests/') or not PurePosixPath(name).match('test_*.py'):
                return []  # Shared helpers or integration consumers retain the normal plan.
            selected.add(name)
            pending.append(name)
    return sorted(selected)


def build_plan():
    paths = json.loads(os.environ['CHANGED_PATHS'])
    if not isinstance(paths, list) or not all(isinstance(path, str) for path in paths):
        raise ValueError('Expected an array of changed paths')
    flags = {
        key: _enabled(key.upper())
        for key in ('core', 'core_full', 'sdk', 'compatibility', 'persistence', 'permissions', 'box', 'frontend')
    }
    unit = any(
        flags[flag] for flag in ('core', 'core_full', 'sdk', 'compatibility', 'persistence', 'permissions', 'box')
    )
    targets, integration = select_core_tests(paths, flags['core_full'] or flags['compatibility'], Path.cwd())
    full_unit = unit and targets == FULL[0]
    full_e2e = any(flags[flag] for flag in ('core_full', 'sdk', 'compatibility', 'permissions', 'box'))
    full_e2e = full_e2e or any(path.startswith('tests/e2e/') for path in paths)
    heartbeat = any(
        path
        in {
            'src/langbot/pkg/telemetry/heartbeat.py',
            'src/langbot/pkg/telemetry/telemetry.py',
            'src/langbot/pkg/core/heartbeat.py',
            'src/langbot/pkg/persistence/heartbeat.py',
            'tests/integration/api/test_telemetry_heartbeat.py',
        }
        for path in paths
    )
    receiver_changed = heartbeat or any(path.startswith(RECEIVER_INPUTS) for path in paths)
    # Keep a focused browser or receiver check independent of the unit/coverage job.
    browser_groups = 'all'
    if flags['frontend'] and not unit:
        browser_groups = select_web(paths, os.environ.get('GITHUB_EVENT_NAME'))['groups']
    startup_lanes = (
        ['browser', 'startup'] if full_e2e else (['browser'] if flags['frontend'] and browser_groups else [])
    )
    sweep = os.environ.get('GITHUB_EVENT_NAME') != 'pull_request' or not paths or not PYTHON_INPUTS.isdisjoint(paths)
    if (full_e2e and sweep) or (unit and receiver_changed):
        startup_lanes.extend(['telemetry', 'permissions'])
    box = flags['box'] or flags['sdk'] or flags['compatibility']
    box = box or any(path.startswith('tests/integration/box/') for path in paths)
    scheduled_tasks = (
        flags['core_full']
        or flags['persistence']
        or flags['sdk']
        or flags['compatibility']
        or any(path.startswith(SCHEDULED_TASK_PATHS) for path in paths)
    )
    plan = {
        'test': unit,
        'unit-shards': full_unit and os.environ.get('GITHUB_EVENT_NAME') == 'pull_request',
        'sqlalchemy-compat': flags['compatibility'] or flags['persistence'],
        'integration': unit and bool(integration),
        'api-contracts': unit and os.environ.get('GITHUB_EVENT_NAME') == 'pull_request',
        'postgres-contracts': heartbeat or flags['persistence'] or flags['permissions'] or flags['compatibility'],
        'scheduled-tasks-contracts': scheduled_tasks,
        'e2e': bool(startup_lanes),
        'local-agent-contracts': full_e2e,
        'box-integration': box,
    }
    # The first interpreter owns coverage and the single-version Core/SDK checks.
    versions = ['3.12', '3.11', '3.13', '3.14'] if flags['compatibility'] else ['3.12']
    if os.environ.get('GITHUB_EVENT_NAME') == 'schedule' and os.environ.get('NIGHTLY_MATRIX') == 'true':
        # Every Daily owns the full cross-version regression moved out of PRs.
        versions = ['3.14', '3.11', '3.12', '3.13']
    runtime_contracts = full_unit or any(flags[name] for name in ('sdk', 'permissions', 'box', 'persistence'))
    pr = os.environ.get('GITHUB_EVENT_NAME') == 'pull_request' and bool(paths)
    focused = focused_unit_targets(paths, Path.cwd()) if pr and unit and not full_unit else []
    draft = pr and unit and os.environ.get('PR_DRAFT') == 'true'
    if focused:
        targets = ['tests/smoke', *focused]
    # Root modules can supply shared helpers. Expand their consumers without
    # dropping any contracts from their normal ready-for-review plan.
    if draft or (focused and all(len(PurePosixPath(p).parts) > 3 for p in paths)):
        # Job conditions and the coverage gate must consume the same selection.
        # Independent contracts and Core Smoke still use the original classifier.
        if full_unit:
            targets = ['tests/smoke'] + sorted(
                p
                for p in paths
                if p.startswith('tests/unit_tests/')
                and PurePosixPath(p).match('test_*.py')
                and (Path.cwd() / p).is_file()
            )
        plan = {job: job == 'test' for job in plan}
        full_unit = full_e2e = runtime_contracts = False
        startup_lanes = []
        versions = ['3.12']
    return {
        'collect_unit': draft
        or (pr and unit and not full_unit and any(p.startswith('tests/unit_tests/') for p in paths)),
        'selection': plan,
        'python_versions': versions,
        # Preserve full matrix fallback on missing diffs or a changed Python environment.
        'secondary_smoke': plan['unit-shards'] and bool(paths) and PYTHON_INPUTS.isdisjoint(paths),
        'full_unit': full_unit,
        'runtime_contracts': runtime_contracts,
        'full_e2e': full_e2e,
        'startup_lanes': startup_lanes,
        'browser_groups': browser_groups if 'browser' in startup_lanes else [],
        'unit_targets': targets,
        'integration_targets': integration if plan['integration'] else [],
    }


def verify_gate(needs):
    plan = needs['plan']
    if plan['result'] != 'success':
        raise ValueError(f'Core test selection did not succeed: {plan["result"]}')
    selection = json.loads(plan['outputs']['selection'])
    actual_jobs = needs.keys() - {'plan'}
    if selection.keys() != actual_jobs or any(type(value) is not bool for value in selection.values()):
        raise ValueError(f'Unaccounted Core jobs: {actual_jobs ^ selection.keys()}')
    for job, selected in selection.items():
        actual = needs[job]['result']
        expected = 'success' if selected else 'skipped'
        if actual != expected:
            raise ValueError(f'{job}: expected {expected}, got {actual}')
        print(f'{job}: {actual}')


def changed_paths(base, root=ROOT):
    """Include branch changes and local edits, even when unstaged edits undo a staged change."""
    if not base or base.startswith('-'):
        raise ValueError('Expected a Git base revision')
    diff = ('diff', '--name-only', '--no-renames', '-z')
    paths = set()
    for args in (
        (*diff, f'{base}...HEAD', '--'),
        (*diff, '--cached', '--'),
        (*diff, '--'),
        ('ls-files', '--others', '--exclude-standard', '-z'),
    ):
        data = subprocess.check_output(['git', *args], cwd=root)
        paths.update(os.fsdecode(name) for name in data.split(b'\0') if name)
    return sorted(paths)


def invariant_plan(paths=None):
    """Map a complete diff to checks. None selects the whole Daily catalog."""
    catalog = ROOT / 'tools/contracts'
    rules = json.loads((catalog / 'business_invariants.json').read_text(encoding='utf-8'))
    controls = json.loads((catalog / 'mutation_controls.json').read_text(encoding='utf-8'))
    if not rules or not controls or len({c['id'] for c in controls}) != len(controls):
        raise ValueError('Empty invariant catalog or missing/duplicate controls')
    for control in controls:
        if not re.fullmatch('[A-Z][0-9]{2}', control['id']) or type(control['pr']) is not bool:
            raise ValueError('Invalid control ID or PR flag')
        if control['invariant'] not in rules:
            raise ValueError(f'Unknown invariant for {control["id"]}')
    shared = (
        'tools/contracts/business_invariants.json',
        'tools/contracts/mutation_controls.json',
        'tools/capabilities/mutation',
        'tools/runners/mutation',
        'tools/ci_core_tests.py',
        'tools/tests/test_mutation',
        '.github/workflows/test-effectiveness.yml',
        'tests/conftest.py',
    )
    everything = paths is None or any(path.startswith(shared) for path in paths)
    if not any(c['pr'] for c in controls):
        raise ValueError('No PR controls configured')
    affected = {}
    for key, rule in rules.items():
        tests = {test.split('::')[0] for test in rule['tests']}
        linked = [c for c in controls if c['invariant'] == key]
        tests.update(c['test'].split('::')[0] for c in linked)
        if everything or any(path in tests or path.startswith(tuple(rule['paths'])) for path in paths):
            affected[key] = {**rule, 'controls': [c['id'] for c in linked]}
    selected = [c for c in controls if c['invariant'] in affected and (paths is None or c['pr'])]
    return affected, selected


def suggest(paths):
    """Suggest local checks without running them or changing the CI plan."""
    files = {PurePosixPath(path) for path in paths}
    if any(not path.parts or path.is_absolute() or '..' in path.parts for path in files):
        raise ValueError('Expected repository-relative paths without ..')
    paths = sorted(path.as_posix() for path in files)
    classify = runpy.run_path(str(ROOT / '.github/actions/classify-test-changes/classify.py'))['classify']
    lanes = classify(paths)
    commands = []
    notes = []

    def pytest(reason, *args):
        for target in args:
            if target.startswith(('tests/', 'tools/')) and not (ROOT / target.split('::')[0]).exists():
                notes.append(f'Missing test target {target}. Review its replacement before accepting the change.')
                return
        command = shlex.join(['uv', 'run', '--no-sync', 'pytest', '-q', '-rs', *args])
        if not any(item['command'] == command for item in commands):
            commands.append({'command': command, 'reason': reason})

    def touches(*prefixes):
        return any(path.startswith(prefixes) for path in paths)

    test_dirs = tuple(prefix + '/' for prefix in (*TEST_ROOTS, 'tools/tests'))
    focused = set()
    for path in files:
        if path.as_posix().startswith(test_dirs) and path.match('test_*.py'):
            target = path.as_posix()
        elif path.parts[:3] == ('src', 'langbot', 'pkg') and len(path.parts) >= 5 and path.suffix == '.py':
            target = f'tests/unit_tests/{path.parts[3]}/test_{path.stem}.py'
        else:
            continue
        if (ROOT / target).is_file():
            focused.add(target)
    services = {path for path in focused if path.startswith(('tests/e2e/', 'tests/integration/'))}
    if touches(*LBCTL_RUNTIME_PATHS):
        focused.difference_update(
            (
                RUNTIME_OPERATION_TEST,
                RUNTIME_GATEWAY_TEST,
                HARNESS_RELEASE_TEST,
                RUNTIME_E2E_TEST,
                RUNTIME_KNOWLEDGE_TEST,
                RUNTIME_FILE_TEST,
                RUNTIME_JOURNEY_TEST,
                WORKFLOW_RECOVERY_TEST,
                RUNTIME_TURN_TEST,
            )
        )
        pytest(
            'Check Workspace registration, control events, run grants and binary callbacks.',
            HARNESS_RELEASE_TEST,
            RUNTIME_OPERATION_TEST,
            RUNTIME_GATEWAY_TEST,
        )
        pytest(
            'Opt in by setting LANGBOT_TEST_LBCTL to the absolute path of a paired runtime-capable lbctl binary.',
            RUNTIME_E2E_TEST,
            RUNTIME_TURN_TEST,
        )
        pytest(
            'Use LANGBOT_TEST_LBCTL and Docker with python:3.12-alpine for the IM to EBA file handoff.',
            RUNTIME_JOURNEY_TEST,
        )
        pytest(
            'Set LANGBOT_TEST_LBCTL for real restarts. Use LANGBOT_JOURNEY_BACKEND=postgres-minio and disposable '
            'PostgreSQL/MinIO services to exercise external persistence.',
            WORKFLOW_RECOVERY_TEST,
        )
        pytest(
            'Use LANGBOT_TEST_LBCTL and a prefetched LANGBOT_PLUGIN_WHEELHOUSE for LangRAG, HTTP Bot and Feishu files.',
            RUNTIME_KNOWLEDGE_TEST,
            RUNTIME_FILE_TEST,
        )
        services.difference_update(
            (
                RUNTIME_GATEWAY_TEST,
                RUNTIME_E2E_TEST,
                RUNTIME_KNOWLEDGE_TEST,
                RUNTIME_FILE_TEST,
                RUNTIME_JOURNEY_TEST,
                WORKFLOW_RECOVERY_TEST,
                RUNTIME_TURN_TEST,
            )
        )
    if focused - services:
        pytest('Changed tests and same-name unit tests.', *sorted(focused - services))
    if touches(
        'sdk/src/langbot_plugin/assets/langbot-page-',
        'examples/plugin-page-ui/',
        'src/langbot/pkg/api/http/controller/groups/plugins.py',
        'web/src/app/home/plugin-pages/',
        'web/src/app/infra/http/BackendClient.ts',
        'web/tests/e2e/plugin-page-auth.spec.ts',
    ):
        commands.append(
            {
                'command': 'cd web && pnpm exec playwright test tests/e2e/plugin-page-auth.spec.ts',
                'reason': 'Check authenticated Page loading, the sandbox, theme changes and legacy SDK usage.',
            }
        )
    retry_tests = 'tests/unit_tests/provider/test_mock_llm_fault_amplification.py'
    if (
        touches(
            'src/langbot/pkg/provider/modelmgr/request_policy.py',
            'src/langbot/pkg/provider/modelmgr/requester.py',
            'src/langbot/pkg/provider/modelmgr/requesters/litellmchat.',
            'tests/utils/mock_llm.py',
            'tools/base/fake_llm',
            'tools/runners/mock_llm.py',
            'tools/fixtures/mock_llm',
        )
        and retry_tests not in focused
    ):
        pytest('Check real HTTP attempts and retry budgets.', retry_tests)
    if touches(
        'tests/e2e/utils/runner_runtime.py',
        'tests/e2e/utils/http_bot.py',
        'tools/base/http_bot.py',
        'tests/e2e/utils/qa_runner_plugin.py',
        'src/langbot/pkg/platform/adapters/http_bot/',
    ):
        pytest(
            'Check signed ingress, installed Runner and observable replies.',
            'tests/e2e/test_runner_plugin_runtime.py::test_http_bot_plugin_lifecycle',
        )
    if touches('plugins/KnowledgeEngine/LangRAG/'):
        commands.append(
            {
                'command': 'cd plugins/KnowledgeEngine/LangRAG && python -m unittest discover -s tests -v',
                'reason': 'Run LangRAG itself in the isolated plugin environment described in .github/workflows/plugins-knowledgeengine-shared-tests.yml.',
            }
        )
    if touches('src/langbot/pkg/rag/', 'plugins/KnowledgeEngine/LangRAG/'):
        pytest(
            'Verify text-only ingestion, publication, retrieval and cleanup on SQLite and PostgreSQL.',
            'tests/integration/persistence/test_rag_document_identity.py',
        )
    if touches('src/langbot/pkg/rag/', 'tests/e2e/utils/local_agent.py'):
        pytest(
            'Verify the Host query and context delivery with a scripted knowledge base.',
            'tests/e2e/test_local_runner_fake_provider.py::test_local_runner_retrieves_authorized_rag_context_through_host_action',
        )
    if touches('src/langbot/pkg/workflow/', 'src/langbot/pkg/entity/shared_sandbox.py', 'src/langbot/pkg/box/'):
        pytest(
            'Check workflow sandbox inheritance, step handoff, isolation and expiration on Docker.',
            'tests/unit_tests/workflow/test_shared_sandbox.py',
            'tests/integration/box/test_box_integration.py::test_workflow_agent_and_code_share_one_sandbox_generation',
        )
    if touches('src/langbot/pkg/persistence/retire_agentic_rag.py'):
        pytest('Check workspace cutover and rollback.', 'tests/integration/persistence/test_retire_agentic_rag.py')
    if touches('src/langbot/pkg/agent/runner/knowledge_'):
        pytest(
            'Verify Core lookup and independent third-party tools.',
            'tests/unit_tests/agent/test_knowledge_lookup.py',
            'tests/e2e/test_agentic_rag_compatibility.py',
        )
    if touches(
        'src/langbot/pkg/agent/runner/knowledge_',
        'src/langbot/pkg/rag/',
        'plugins/KnowledgeEngine/LangRAG/',
        'plugins/Runner/LocalAgent/',
    ):
        pytest(
            'Check revised support documents, automatic retrieval and explicit knowledge tool calls.',
            'tests/e2e/test_knowledge_customer_journey.py',
        )
    if 'box' in lanes and touches(
        'src/langbot/pkg/box/', 'sdk/src/langbot_plugin/box/', 'tools/', 'tests/utils/box.py'
    ):
        pytest('Replay Box lifecycle interleavings with Core and SDK dependencies.', 'tools/tests/test_box_dst.py')
    if touches(
        'src/langbot/pkg/agent/runner/input_',
        'src/langbot/pkg/agent/runner/dashboard_inputs.py',
        'src/langbot/pkg/plugin/input_attachment_actions.py',
        'src/langbot/pkg/agent/runner/run_context.py',
        'src/langbot/pkg/agent/runner/query_entry_adapter.py',
        'src/langbot/pkg/platform/adapters/websocket/',
        'src/langbot/pkg/plugin/dashboard_media.py',
    ):
        pytest(
            'Check shared reads, dashboard admission, cancellation and revocation.',
            'tests/integration/storage/test_run_input_snapshot.py',
            'tests/integration/storage/test_dashboard_registered_websocket.py',
            'tests/integration/storage/test_dashboard_handoff.py',
            'tests/unit_tests/box/test_shared_input_snapshot.py',
        )
    if touches(
        'src/langbot/pkg/storage/artifact_references.py',
        'src/langbot/pkg/agent/runner/handoff.py',
        'src/langbot/pkg/agent/assignment.py',
        'src/langbot/pkg/agent/delegation.py',
        'src/langbot/pkg/utils/execution_lease.py',
        'src/langbot/pkg/workspace/service.py',
        'tests/unit_tests/agent/test_handoff_',
        'src/langbot/pkg/agent/runner/run_ledger_store.py',
        'src/langbot/pkg/agent/runner/orchestrator.py',
        'src/langbot/pkg/agent/runner/run_inputs.py',
        'src/langbot/pkg/storage/artifacts.py',
        'src/langbot/pkg/workflow/agents.py',
        'src/langbot/pkg/api/http/service/agent.py',
        'tests/integration/storage/test_event_',
        'tests/integration/storage/test_eba_artifacts.py',
    ):
        pytest(
            'Check durable event admission, lease takeover, file ownership and result recovery.',
            'tests/unit_tests/agent/test_delegation.py',
            'tests/unit_tests/agent/test_handoff_ledger.py',
            'tests/unit_tests/agent/test_handoff_workers.py',
            'tests/integration/storage/test_event_handoff.py',
            'tests/integration/storage/test_event_sources.py',
            'tests/integration/storage/test_eba_artifacts.py',
        )
    if touches(
        'src/langbot/pkg/agent/assignment.py',
        'src/langbot/pkg/agent/delegation.py',
        'src/langbot/pkg/agent/runner/handoff.py',
        'src/langbot/pkg/api/application/plugin_permissions.py',
    ):
        pytest(
            'Check delegation through installed plugin identities with LANGBOT_PERMISSION_E2E=1.',
            'tests/integration/api/test_plugin_permission_lifecycle.py',
            'tests/integration/api/test_application_foundation.py',
            '--required-suite',
            'p0_permissions',
        )
    task_files = touches(
        'src/langbot/pkg/agent/runner/run_ledger_store.py',
        'src/langbot/pkg/agent/runner/run_journal.py',
        'src/langbot/pkg/agent/runner/orchestrator.py',
        'src/langbot/pkg/persistence/repositories/schedule.py',
        'src/langbot/pkg/schedule/engine.py',
        'src/langbot/pkg/schedule/spi.py',
        'src/langbot/pkg/agent/runner/run_inputs.py',
        'src/langbot/pkg/agent/schedule_executor.py',
        'src/langbot/pkg/api/http/service/schedule.py',
        'src/langbot/pkg/schedule/schemas.py',
        'src/langbot/pkg/storage/artifacts.py',
        'tests/integration/storage/test_task_',
    )
    if task_files:
        pytest(
            'Check task holds, creator revalidation and output ownership.',
            'tests/integration/storage/test_task_inputs.py',
            'tests/integration/storage/test_task_lifecycle.py',
            'tests/integration/storage/test_task_receipts.py',
        )
    if touches(
        PUBLIC_RUNNER_FILES,
        'tests/e2e/utils/public_file_runner.py',
        'tests/e2e/utils/runner_runtime.py',
        'tests/e2e/utils/qa_runner_plugin.py',
        'src/langbot/pkg/agent/runner/errors.py',
        'src/langbot/pkg/agent/runner/file_',
        'src/langbot/pkg/agent/runner/output_',
        'src/langbot/pkg/agent/runner/run_file',
        'src/langbot/pkg/agent/runner/run_context.py',
        'src/langbot/pkg/agent/runner/run_inputs.py',
        'src/langbot/pkg/agent/runner/runtime_files.py',
        'src/langbot/pkg/agent/runner/orchestrator.py',
        'src/langbot/pkg/agent/runner/platform_tools.py',
        'src/langbot/pkg/agent/schedule_executor.py',
        'src/langbot/pkg/plugin/input_attachment_actions.py',
        'src/langbot/pkg/plugin/output_file_actions.py',
        'src/langbot/pkg/plugin/handler.py',
        'src/langbot/pkg/message_policy/',
        'sdk/src/langbot_plugin/api/definition/components/runner/',
        'sdk/src/langbot_plugin/api/entities/builtin/runner/',
        'sdk/src/langbot_plugin/api/agent_tools/',
        'sdk/src/langbot_plugin/api/proxies/runner/',
        'sdk/src/langbot_plugin/api/proxies/langbot_api.py',
        'sdk/tests/api/test_runner_files.py',
    ):
        services.discard(PUBLIC_RUNNER_FILES)
        pytest(
            'Verify the installed third-party file API in chat, direct and private runs without Box.',
            PUBLIC_RUNNER_FILES,
            '--required-suite',
            'runner_files',
        )
    box_files = touches(
        'src/langbot/pkg/box/',
        'src/langbot/pkg/agent/runner/run_context.py',
        'src/langbot/pkg/agent/runner/output_files.py',
        'src/langbot/pkg/plugin/output_file_actions.py',
        'sdk/src/langbot_plugin/api/proxies/runner/outputs.py',
        'sdk/src/langbot_plugin/box/',
    )
    if box_files:
        pytest(
            'Check output retries, rollback and finalization against the run ledger.',
            'tests/integration/storage/test_register_run_output.py',
            'tests/integration/storage/test_run_output_finalization.py',
        )
        pytest(
            'Check the typed snapshot and conditional cleanup protocol with the in-tree SDK.',
            'sdk/tests/box/test_file_batches.py',
        )
    if task_files or box_files:
        pytest(
            'Set LANGBOT_NETWORK_PLUGIN_E2E=1 and select the affected LANGBOT_CORE_NETWORK_BACKEND.',
            'tests/e2e/test_network_file_plugin_runtime.py',
            '--required-suite',
            'network_plugin',
        )
    if touches('src/langbot/pkg/box/', 'sdk/src/langbot_plugin/box/', 'tests/utils/box.py'):
        pytest(
            'Check Docker file ownership, explicit delivery and cleanup on a reused Box.',
            'tests/integration/box/test_outbox_export.py',
        )
    if touches(
        'src/langbot/pkg/box/assistant.py',
        'src/langbot/pkg/box/workspace_service.py',
        'src/langbot/pkg/box/checkpoint',
        'src/langbot/pkg/api/application/assistant_operations.py',
        'src/langbot/pkg/api/http/controller/groups/assistant.py',
        'sdk/src/langbot_plugin/box/durable_workspaces.py',
        'sdk/src/langbot_plugin/box/workspace_',
        'sdk/src/langbot_plugin/box/managed_files.py',
        'tests/unit_tests/box/test_workspace_checkpoints.py',
        'tests/unit_tests/box/test_workspace_providers.py',
        'tests/unit_tests/box/test_managed_workspace_checkpoint.py',
        'sdk/tests/box/test_managed_workspace_checkpoint.py',
        'sdk/tests/box/test_workspace_checkout.py',
        'sdk/tests/box/test_workspace_operations.py',
    ):
        notes.append(
            'For checkpoint tests on Linux, prepare Core with uv sync --dev --frozen --extra opensandbox '
            'and the SDK with (cd sdk && uv sync --dev --frozen). Docker cases need python:3.12-alpine '
            'and LANGBOT_TEST_WORKSPACE_CHECKPOINT=1. Managed pool fixtures use local test directories.'
        )
        pytest(
            'Verify administrator file checkout, branch retention, sparse handoff and managed pool recovery.',
            'tests/unit_tests/box/test_workspace_checkpoints.py',
            'tests/unit_tests/box/test_workspace_providers.py',
            'tests/unit_tests/box/test_managed_workspace_checkpoint.py',
        )
        commands.append(
            {
                'command': 'cd sdk && uv run --no-sync pytest -q -rs tests/box/test_managed_workspace_checkpoint.py '
                'tests/box/test_workspace_checkout.py tests/box/test_workspace_operations.py',
                'reason': 'Exercise managed pools and guarded local checkout with SDK development dependencies.',
            }
        )
    if touches(
        'tools/runners/opensandbox_ci.py',
        '.github/workflows/opensandbox-mixload.yml',
        'sdk/src/langbot_plugin/box/opensandbox',
        'sdk/tests/box/test_opensandbox',
    ):
        notes.append('Run Daily Endurance with validation_scope=opensandbox_only for SQLite and PostgreSQL mixload.')
        notes.append(
            'Run sdk/tests/box/test_opensandbox*.py with SDK dev dependencies. '
            'On a configured Linux Box, repeat network_plugin with LANGBOT_CORE_NETWORK_BACKEND=opensandbox. '
            'For Docker volumes on the same daemon, also test with LANGBOT_OPENSANDBOX_DOCKER_VOLUMES=1 '
            'and LANGBOT_NETWORK_AGENT_WORKSPACES=1. For API-only snapshots unset the Docker volume flag and '
            'set LANGBOT_OPENSANDBOX_STORAGE=snapshot and LANGBOT_TEST_EXTERNAL_BOX=1.'
        )
    if touches('src/langbot/pkg/box/agent_', 'sdk/src/langbot_plugin/box/juicefs_'):
        notes.append(
            'For private Agent restart and isolation, run network_plugin on Docker with '
            'LANGBOT_NETWORK_AGENT_WORKSPACES=1. Check real mounts in Box cold workspace recovery.'
        )
    if touches('src/langbot/pkg/render/', 'src/langbot/pkg/api/application/render_operations.py', 'renderer/'):
        pytest('Check rendering, fallback and migration.', 'tests/unit_tests/render')
        pytest(
            'Run against a local renderer with LANGBOT_TEST_RENDER_URL set.',
            'tests/e2e/test_workflow_e2e.py::test_renderer_onebot_image',
            'tests/e2e/test_render_plugin.py',
        )
    if touches('src/langbot/pkg/platform/botmgr.py', 'src/langbot/pkg/workflow/'):
        pytest(
            'BotMgr routes OneBot commands into workflows. The general E2E job excludes this file.',
            'tests/e2e/test_workflow_e2e.py::test_workflow_command_and_webhook_triggers',
        )
    if touches('src/langbot/pkg/provider/', 'tests/e2e/utils/local_agent.py', 'plugins/Runner/LocalAgent/'):
        pytest(
            'Verify concurrent LocalAgent turns through the installed plugin and shared provider.',
            'tests/e2e/test_local_runner_fake_provider.py',
            '--required-suite',
            'shared_provider_concurrency',
        )
    if touches(
        'plugins/misc/AgentTeam/',
        'src/langbot/pkg/agent/delegation.py',
        'src/langbot/pkg/agent/runner/handoff.py',
        'src/langbot/pkg/agent/schedule_executor.py',
        'src/langbot/pkg/api/http/service/agent.py',
        'src/langbot/pkg/api/application/plugin_permissions.py',
        'tests/manual/agent_team_',
    ):
        pytest(
            'Check direct delegation from the installed board, private results and schedule isolation.',
            'tests/e2e/test_agent_team_delegation.py',
        )
        pytest(
            'Run installed review, feedback, tool revocation and sandbox journeys with LANGBOT_PERMISSION_E2E=1 '
            'and the python:3.12-alpine Docker image cached.',
            'tests/manual/agent_team_board.py',
            'tests/manual/agent_team_memory.py',
            '--required-suite',
            'agent_team_journey',
        )
    if touches(*SCHEDULED_RUNNER_PATHS):
        pytest(
            'Check installed scheduled Runners. Set LANGBOT_EXTERNAL_RUNNER_PROTOCOL_E2E=1 and '
            'LANGBOT_PLUGIN_WHEELHOUSE as in external-runner-protocol.yml.',
            'tests/e2e/test_external_runners_protocol_e2e.py::test_scheduled_conversation',
            '--required-suite',
            'external_runner_protocol',
        )
    for path in sorted(services):
        pytest('Changed service test. Check its prerequisites and opt-in settings first.', path)
    if touches('tools/', '.github/actions/', '.github/workflows/') and 'core' in lanes:
        pytest('Check regression tools and CI wiring.', 'tools/tests')
    if 'core' in lanes:
        unit, integration = select_core_tests(paths, bool({'core_full', 'compatibility'} & lanes), ROOT)
        if unit == FULL[0]:
            notes.append('Shared inputs, removed tests or unmapped code select full Core unit and fast integration.')
        pytest('Broader Core unit and smoke targets from CI.', *unit)
        if integration:
            pytest(
                'Run fast integration checks, excluding dedicated Runtime and Box jobs.',
                *integration,
                '-m',
                'not slow and not sdk_core',
                '--ignore=tests/integration/box',
                '--ignore=tests/integration/skill/test_runtime_artifact_cache.py',
            )
    if 'sdk' in lanes:
        pytest('Core and in-tree SDK protocol contracts.', 'tests/integration/plugin', '--required-suite', 'sdk_core')
    if touches('src/langbot/pkg/agent/', 'tests/e2e/utils/local_agent.py', 'plugins/Runner/LocalAgent/'):
        pytest('LocalAgent tool, ledger, RAG and Box contracts require Docker.', '--required-suite', 'local_agent')
    if 'persistence' in lanes:
        notes.append('Check migrations on SQLite and a disposable PostgreSQL database. See test-migrations.yml.')
    # Daily exercises paths outside the three installed PR groups. Make those
    # groups directly replayable when their UI, fixture or plugin changes.
    groups = 'src/langbot/pkg/api/http/controller/groups/'
    account_panel = 'web/src/app/home/components/account-settings-dialog/AccountSettingsPanel.tsx'
    login = 'web/src/app/login/'
    password = 'web/src/app/home/components/password-change-dialog/'
    space_login = (
        'web/src/app/auth/space/',
        'web/tests/daily/space-login.ts',
        'tests/daily/browser_connected.py',
        groups + 'user.py',
    )
    peer = 'tests/daily/peer_core.py'
    daily_browser = {
        'editors': (
            'web/src/app/home/knowledge/page.tsx',
            'web/src/app/home/components/models-dialog/component/provider-form/ProviderForm.tsx',
            'web/src/app/home/knowledge/components/kb-form/KBForm.tsx',
            'web/src/app/home/workflows/WorkflowDetailContent.tsx',
            'web/src/app/home/schedules/ScheduleEditor.tsx',
            'web/src/app/home/workflows/history/VersionsDialog.tsx',
            'src/langbot/pkg/api/http/controller/groups/provider/providers.py',
            'src/langbot/pkg/api/http/controller/groups/knowledge/base.py',
            'src/langbot/pkg/api/http/controller/groups/workflows/workflows.py',
            'src/langbot/pkg/api/http/controller/groups/schedules.py',
            'src/langbot/pkg/api/http/service/provider.py',
            'src/langbot/pkg/api/http/service/knowledge.py',
            'src/langbot/pkg/api/http/service/workflow.py',
            'src/langbot/pkg/api/http/service/schedule.py',
            'src/langbot/pkg/persistence/repositories/schedule.py',
            'web/tests/daily/http-bot.ts',
            'web/src/app/home/components/entity-basic-info/EntityBasicInfoDialog.tsx',
            'web/src/app/home/bots/BotDetailContent.tsx',
            'web/src/app/home/bots/components/bot-form/BotForm.tsx',
            'web/src/app/home/pipelines/PipelineDetailContent.tsx',
            'web/src/app/home/pipelines/components/pipeline-form/PipelineFormComponent.tsx',
            'web/src/app/home/pipelines/components/pipeline-extensions/PipelineExtension.tsx',
            groups + 'platform/bots.py',
            groups + 'pipelines/pipelines.py',
            'src/langbot/pkg/api/http/service/bot.py',
            'src/langbot/pkg/api/http/service/pipeline.py',
            'src/langbot/pkg/api/http/service/config_revision.py',
            'web/src/app/home/plugins/components/plugin-installed/plugin-form/',
            'web/src/app/infra/http/BackendClient.ts',
            'src/langbot/pkg/plugin/connector.py',
            groups + 'plugins.py',
            'tests/daily/browser_pluginpages.py',
        ),
        'accounts': (account_panel, login, groups + 'user.py'),
        'authenticator': (
            account_panel,
            login,
            'web/src/app/home/components/account-settings-dialog/Totp',
            groups + 'user.py',
        ),
        'registration': (password, 'web/src/app/register/', 'web/src/app/reset-password/', groups + 'user.py'),
        'spaceinit': (*space_login, login, password),
        'connected': (
            *space_login,
            account_panel,
            peer,
            'tests/daily/mcp_peer.py',
            'web/src/app/home/components/space-share/Share',
            'web/src/app/home/workflows/market/ShareWorkflowDialog.tsx',
            'web/src/app/home/plugins/components/plugin-installed/PluginSpaceUploadDialog.tsx',
            'src/langbot/pkg/api/http/service/space_share.py',
            groups + 'space_share.py',
        ),
        'devices': (
            peer,
            'tests/daily/device_peer.py',
            'web/src/app/home/components/models-dialog/component/provider-form/useCodexLogin.ts',
            groups + 'provider/providers.py',
        ),
        'catalog': (
            peer,
            'tests/daily/catalog_peer.py',
            'web/src/app/home/add-extension/',
            'web/src/app/home/agents/runner-marketplace.ts',
            'web/src/app/home/components/home-sidebar/HomeSidebar.tsx',
            groups + 'plugins.py',
            groups + 'skills.py',
        ),
        'chatmigration': (
            'tests/daily/browser_platform.py',
            'web/src/app/home/pipelines/PipelineMigration.tsx',
            groups + 'pipelines/migration.py',
        ),
        'platform': (
            'web/src/app/home/bots/components/bot-menu/WxoaMenuEditor.tsx',
            'web/src/app/home/bots/components/bot-session/SessionPushWebhooks.tsx',
            'web/src/app/home/components/upgrade-checks/',
            groups + 'platform/bots.py',
        ),
        'commands': (
            peer,
            'tests/daily/commands_peer.py',
            'web/src/app/home/bots/components/bot-form/PlatformCommandRegistration.tsx',
            'src/langbot/pkg/platform/command_registration.py',
            groups + 'platform/commands.py',
        ),
        'discovery': (
            'web/src/app/wizard/',
            'web/src/app/home/components/model-availability/',
            'web/src/app/home/components/dynamic-form/ToolResourceSelectors.tsx',
            groups + 'resources/tools.py',
            groups + 'system.py',
        ),
        'sandbox': (
            'web/src/app/home/components/assistant/AssistantSandbox.tsx',
            'web/src/app/home/components/workspace-settings/ExecutionEnvironmentPanel.tsx',
            'web/src/app/home/monitoring/components/overview-cards/SystemStatusCards.tsx',
            groups + 'box.py',
            groups + 'workspaces.py',
        ),
        'sharing': (
            'web/src/app/home/components/space-share/PromptLibrary',
            'web/src/app/home/components/space-share/SharePromptDialog.tsx',
            'web/src/app/home/components/space-share/ShareToSpaceDialog.tsx',
            'web/src/app/home/workflows/market/ShareWorkflowDialog.tsx',
            'src/langbot/pkg/api/http/service/space_share.py',
            groups + 'space_share.py',
        ),
        'restore': (
            'web/src/app/home/plugins/components/plugin-tombstone/',
            'web/src/app/home/plugins/components/plugin-installed/PluginSpaceUploadDialog.tsx',
            'src/langbot/pkg/plugin/tombstone.py',
            'tests/daily/browser_pluginpages.py',
            groups + 'plugins.py',
            'plugins/misc/FAQManager/',
        ),
        'sequences': ('web/src/app/home/pipelines/',),
        'survey': (
            'web/src/app/home/components/survey/',
            'web/src/app/home/components/home-sidebar/FeedbackPopover.tsx',
            'src/langbot/pkg/survey/',
            groups + 'survey.py',
            'web/tests/daily/http-bot.ts',
        ),
        'assistant': (
            'web/src/app/home/components/assistant/',
            groups + 'assistant.py',
            'src/langbot/pkg/api/http/service/assistant',
        ),
        'bot': (
            'web/tests/daily/http-bot.ts',
            'web/src/app/home/bots/',
            'web/src/app/home/monitoring/',
            groups + 'session_push.py',
            'src/langbot/pkg/api/http/service/session_push.py',
        ),
        'console': (
            'web/src/app/home/components/home-sidebar/FeedbackPopover.tsx',
            'web/src/app/home/pipelines/components/pipeline-form/',
            'web/src/app/login/',
            'web/src/app/auth/',
            'web/src/app/wizard/',
            'web/src/app/reset-password/',
            'web/src/app/register/',
        ),
        'workspace': (
            'web/src/app/workspaces/',
            'web/src/app/invitations/',
            'web/src/app/home/components/workspace-',
            'web/src/app/home/components/alerts/',
            'web/src/app/home/components/settings-dialog/',
            groups + 'alerts.py',
        ),
        'media': ('web/src/app/home/pipelines/components/debug-dialog/',),
        'extensions': (
            'web/src/app/home/components/space-share/ShareSkillDialog.tsx',
            'web/src/app/home/components/space-share/ShareMCPDialog.tsx',
            'web/src/app/home/components/space-share/ShareToSpaceDialog.tsx',
            'web/src/app/home/mcp/',
            'web/src/app/home/skills/',
            'web/src/app/home/agents/',
            'web/src/app/home/add-extension/',
        ),
        'pluginpages': (
            'web/src/app/home/plugin-pages/',
            'web/src/app/home/plugins/',
            'web/src/app/home/add-extension/',
            groups + 'plugins.py',
            'plugins/misc/FAQManager/',
        ),
    }
    for name, prefixes in daily_browser.items():
        if touches(*prefixes, f'web/tests/daily/{name}.spec.ts', f'tests/daily/browser_{name}.py'):
            pytest(
                'Check the affected Daily journey with the built WebUI, Chromium and local services.',
                f'tests/daily/test_browser_journeys.py::test_browser_roundtrip[{name}]',
            )
    web = select_web(paths)
    if web['mode'] == 'focused':
        for kind in ('unit', 'browser'):
            commands.append(
                {
                    'command': 'cd web && ' + shlex.join(web_command(web, kind)),
                    'reason': 'Replay the frontend checks selected from the complete PR diff.',
                }
            )
        if web['groups']:
            pytest(
                'Check the affected installed browser journeys with the built WebUI.',
                *(f'tests/daily/test_browser_journeys.py::test_browser_roundtrip[{name}]' for name in web['groups']),
            )
    elif 'frontend' in lanes or touches(
        'src/langbot/pkg/workflow/', 'src/langbot/pkg/rag/', 'plugins/Runner/LocalAgent/'
    ):
        pytest(
            'Exercise the built UI with Core, installed plugins and loopback models. '
            'Build web and install Chromium first (tools/docs/regression.md, Installed browser acceptance).',
            'tests/daily/test_browser_journeys.py',
            '--required-suite',
            'browser_pr',
        )
        notes.append('Also check focused UI behavior with web/tests/e2e or skills/bin/lbs.')
    if commands:
        notes.append('Suggestions only. Skips are unverified. See dev-docs/CROSS_COMPONENT_TESTING.md for setup.')
    elif paths:
        notes.append('No Core pytest command mapped. Check the affected component separately.')
    else:
        notes.append('No changes found.')
    affected, selected = invariant_plan(paths)
    if selected:
        ids = ','.join(c['id'] for c in selected)
        commands.append(
            {
                'command': f'uv run --no-sync python -m tools.runners.mutation_controls --only {ids} --output .qa/controls-$(date +%s)',
                'reason': 'Observe affected known-bad controls. Inspect the target failing assertions and restored results.',
            }
        )
    return {
        'paths': paths,
        'lanes': sorted(lanes),
        'commands': commands,
        'notes': notes,
        'invariants': affected,
        'web': web,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('plan', help='Select Core jobs in CI')
    commands.add_parser('gate', help='Verify selected Core jobs in CI')
    local = commands.add_parser(
        'suggest',
        help='Suggest local tests for a change as JSON',
        description='Print suggested checks for the repository root. Does not run tests or fetch Git refs.',
    )
    source = local.add_mutually_exclusive_group(required=True)
    source.add_argument('--base', help='Compare from the merge base with HEAD, including local and untracked files')
    source.add_argument('--paths', nargs='+', help='Explicit repository-relative files, including both sides of moves')
    args = parser.parse_args()
    if args.command == 'suggest':
        try:
            print(json.dumps(suggest(args.paths or changed_paths(args.base)), indent=2))
        except (ValueError, subprocess.CalledProcessError) as exc:
            local.error(str(exc))
    elif args.command == 'plan':
        data = build_plan()
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
            for key, value in data.items():
                print(f'{key}={json.dumps(value, separators=(",", ":"))}', file=out)
        print(json.dumps(data, indent=2))
    else:
        verify_gate(json.loads(os.environ['NEEDS_JSON']))


if __name__ == '__main__':
    try:
        main()
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(exc, file=sys.stderr)
        sys.exit(1)
