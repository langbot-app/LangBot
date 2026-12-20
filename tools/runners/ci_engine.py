"""Prepare a disposable Linux CI stack from this checkout, then run a regression suite."""

from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

import yaml

from tools.capabilities.gate import supervise
from tools.capabilities.coverage import write_report
from tools.capabilities.plugins import (
    install_plugins,
    package_marketplace,
    prepare_published_plugins,
    prepare_source_plugins,
)
from tools.base.common import api, require
from tools.runners.suite_engine import Suite, validate
from tools.capabilities.traffic import owned_box_containers

from tools.runners.ci_scenarios import (
    SUITE_BUDGETS,
    apply_thread_drift_allowance,
    mixed_scenarios,
    scenario_groups,
    skill_exec_scenarios,
    state_pgvector_config,
    suite_profile,
)
from tools.base.env import (
    HOST_RUNTIME,
    ROOT,
    OwnedProcesses,
    _core_plugin_runtime_connected,
    allocate_ports,
    host_environment,
    ledger_reference,
    ready,
    validate_database_options,
)
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories


def _remove_box_container(container: str) -> str | None:
    """Remove one run-owned Box container without hanging suite teardown."""
    try:
        result = subprocess.run(
            ['docker', 'rm', '-f', container],
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(['docker', 'kill', container], check=False, capture_output=True, timeout=5)
        except subprocess.TimeoutExpired:
            pass
        return 'timed out removing container'
    if result.returncode:
        message = (result.stderr or result.stdout or '').strip().replace('\n', ' ')
        return message[:500] or f'exit code {result.returncode}'
    return None


def _write_e2e_coverage_config(root):
    """Keep E2E coverage data inside the disposable run directory."""
    config = root / '.coveragerc'
    config.write_text(
        '[run]\n'
        'branch = True\n'
        'parallel = True\n'
        'sigterm = True\n'
        f'source = {ROOT / "src/langbot"}\n'
        f'data_file = {root / ".coverage-e2e"}\n'
    )
    return config


def _finish_e2e_coverage(root, config):
    """Combine child-process coverage and leave an explicit error artifact."""
    output = root / 'gate/e2e-coverage.json'
    errors = []
    root.joinpath('gate').mkdir(parents=True, exist_ok=True)
    coverage_env = dict(os.environ, COVERAGE_RCFILE=str(config))
    for command in (
        [sys.executable, '-m', 'coverage', 'combine', str(root)],
        [sys.executable, '-m', 'coverage', 'json', '-o', str(output)],
    ):
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=120, env=coverage_env)
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f'{command[3]} failed: {type(exc).__name__}: {exc}')
            break
        if completed.returncode:
            detail = (completed.stderr or completed.stdout or '').strip().replace('\n', ' ')
            errors.append(f'{command[3]} exited {completed.returncode}: {detail[:500]}')
            break
    if not errors and output.exists():
        try:
            coverage_files = json.loads(output.read_text()).get('files', {})
        except (OSError, ValueError) as exc:
            errors.append(f'coverage JSON could not be read: {type(exc).__name__}: {exc}')
        else:
            if not any('src/langbot/' in str(path).replace('\\', '/') for path in coverage_files):
                errors.append('e2e coverage JSON contains no src/langbot files')
    if errors:
        (root / 'gate/e2e-coverage-errors.json').write_text(json.dumps(errors, indent=2) + '\n')
        verdict = root / 'gate/gate.json'
        if verdict.exists():
            payload = json.loads(verdict.read_text())
            payload['e2e_coverage_errors'] = errors
            payload['passed'] = False
            verdict.write_text(json.dumps(payload, indent=2) + '\n')
    return errors


def merge_restart_log_anomalies(restart_dir, suite_dir):
    filename = 'expected-log-anomalies.json'
    restart_path = restart_dir / filename
    if not restart_path.is_file():
        return
    suite_path = suite_dir / filename
    rules = []
    for path in (restart_path, suite_path):
        if path.is_file():
            entries = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(entries, list):
                raise ValueError(f'{path} must contain a list')
            rules.extend(entries)
    suite_dir.mkdir(parents=True, exist_ok=True)
    suite_path.write_text(json.dumps(rules, indent=2) + '\n', encoding='utf-8')


@dataclass
class _PreparedSuite:
    profile: dict
    profile_path: Path
    core_db_path: Path
    groups: list[str]
    pids: dict[str, int]
    budget: float
    python_command: list[str]
    restart_owned: Callable


def opensandbox_environment():
    """Only use the disposable local Docker service, never a workspace or Cloud account."""
    from urllib.parse import urlsplit

    url = os.environ.get('LANGBOT_OPENSANDBOX_URL', '')
    key = Path(os.environ.get('LANGBOT_OPENSANDBOX_API_KEY_FILE', ''))
    image = os.environ.get('LANGBOT_OPENSANDBOX_IMAGE', '')
    endpoint = urlsplit(url)
    require(
        url == f'http://127.0.0.1:{endpoint.port}' and endpoint.port and key.is_absolute() and key.is_file() and image,
        'OpenSandbox endurance requires a local QA URL, key file and image',
    )
    require(os.environ.get('LANGBOT_OPENSANDBOX_EGRESS_MODE') == 'dns+nft', 'OpenSandbox needs dns+nft')
    return {
        'LANGBOT_OPENSANDBOX_URL': url,
        'LANGBOT_OPENSANDBOX_API_KEY_FILE': str(key),
        'LANGBOT_OPENSANDBOX_IMAGE': image,
        'LANGBOT_OPENSANDBOX_EGRESS_MODE': 'dns+nft',
        'LANGBOT_BOX_CONFIG': json.dumps({'backend': 'opensandbox'}),
    }


def _box_data_dir(private):
    # BoxRuntime creates private mounts under its own identity directory.
    # Legacy box.local.host_root does not control those mounts.
    return private / 'data' / 'box'


def _prepare_suite(args, ports, database_url, key, services, owned, coverage_config):
    root, private, env = owned.root, owned.private, owned.env
    host = args.box_backend == 'host'
    if args.suite == 'plugin-lifecycle':
        (root / 'plugins').mkdir()
        packages = {'version': 1, 'selection': 'local-fixtures', 'plugins': []}
    else:
        packages = (
            prepare_source_plugins(root / 'plugins', args.plugins, args.extra_plugins)
            if args.plugins is not None
            else prepare_published_plugins(root / 'plugins', args.plugin_manifest)
        )
    config_path = create_minimal_config(private, port=ports['core'], database_url=database_url)
    create_test_directories(private)
    core_db_path = private / 'data/langbot.db'
    if database_url is not None:
        # Keep the existing Suite/traffic path contract while all reads use the PG DSN.
        core_db_path.touch()
    config = yaml.safe_load(config_path.read_text())
    config.setdefault('space', {})['url'] = services.enter_context(package_marketplace(root / 'plugins', packages))
    config['api'].update(global_api_key=key, host='127.0.0.1')
    config['plugin'].update(enable=True, runtime_ws_url=f'ws://127.0.0.1:{ports["runtime"]}/control/ws')
    config['box'].update(
        enabled=True,
        backend='local' if args.box_backend == 'docker' else args.box_backend,
        runtime={'endpoint': f'ws://127.0.0.1:{ports["box"]}/control/ws'},
    )
    config['box']['local'].update(
        host_root=str(private / 'box'),
        allowed_mount_roots=[str(private / 'box')],
        image='python:3.12-alpine' if args.box_backend == 'docker' else '',
    )
    opensandbox = args.box_backend == 'opensandbox'
    if opensandbox:
        config['box']['local']['profile'] = 'offline'
        config['box']['opensandbox'] = {'allow_writable_rootfs': True}
        instance = 'qa-' + secrets.token_hex(12)
    state_pgvector_config(config, database_url, args.suite)
    sqlite_queue = os.environ.get('LANGBOT_REGRESSION_SQLITE_WRITE_QUEUE')
    sqlite_timing = os.environ.get('LANGBOT_REGRESSION_SQLITE_WRITE_TIMING')
    validate_database_options(database_url, sqlite_queue=sqlite_queue, sqlite_timing=sqlite_timing)
    if sqlite_queue is not None:
        sqlite_config = config.setdefault('database', {}).setdefault('sqlite', {})
        sqlite_config['experimental_write_queue'] = sqlite_queue == 'on'
        sqlite_config['experimental_write_timing'] = sqlite_timing == '1'
    groups = scenario_groups(args)
    if 'resources' in groups:
        # Image uploads return their shared Artifact handle with persistent storage.
        config['storage']['use'] = 'persistent'
    config_path.write_text(yaml.safe_dump(config))
    profile, profile_path = getattr(args, 'case_profile', None) or suite_profile(
        args.suite,
        secrets.token_hex(8),
        groups,
        args.api_seed,
        load_settings=args.load_settings,
        api_fixed_only=args.api_fixed_only,
        fuzz_seed=getattr(args, 'fuzz_seed', 20261201),
    )
    if host:
        profile.get('resource_limits', {}).pop('containers', None)
    if (host or opensandbox) and args.mixload_profile is None:
        # Configurable mixload binds its own oracle in prepare_profile.
        for case in profile['cases']:
            oracle = case.get('box_exec')
            if oracle and oracle.get('backend') == 'docker':
                oracle['backend'] = args.box_backend
    cli_config = private / 'lbctl.yaml'
    cli_config.write_text(
        yaml.safe_dump(
            {
                'version': 1,
                'current_context': 'smoke',
                'contexts': {
                    'smoke': {
                        'endpoint': f'http://127.0.0.1:{ports["core"]}',
                        'credential': {'type': 'env', 'name': 'LANGBOT_QA_API_KEY'},
                    }
                },
            }
        )
    )
    profile['cli'] = {'executable': str(args.lbctl.resolve()), 'config': str(cli_config)}
    profile['vars'].update(
        mock_base_url=f'http://127.0.0.1:{ports["mock"]}/v1',
        embedding_base_url=f'http://127.0.0.1:{ports["mock"]}/v1',
        box_mock_base_url=f'http://127.0.0.1:{ports["mock_box"]}/v1',
        rag_mock_base_url=f'http://127.0.0.1:{ports["mock_rag"]}/v1',
        core_base_url=f'http://127.0.0.1:{ports["core"]}',
        core_health=f'http://127.0.0.1:{ports["core"]}/healthz',
        core_db=str(core_db_path),
        mock_records=str(root / 'mock-requests.jsonl'),
    )
    profile['database_backend'] = 'postgresql' if database_url is not None else 'sqlite'
    if database_url is not None:
        profile['vars']['core_db_url'] = database_url
    if args.suite == 'endurance':
        require(
            len({profile['vars'][name] for name in ('mock_base_url', 'box_mock_base_url', 'rag_mock_base_url')}) == 3,
            'Mixed generation Providers require three distinct endpoints',
        )
    profile['plugins'] = []
    if 'smoke' in profile:
        profile['smoke']['required_plugins'] = [entry['id'] for entry in packages['plugins']]
    for resource in profile['resources']:
        if resource['kind'] == 'model' and resource.get('type') == 'embedding':
            resource['body']['name'] = 'mock-embedding'
        for document in resource.get('documents', []):
            document['file'] = str((profile_path.parent / document['file']).resolve())
    pids = {}
    mocks = {'mock': ports['mock']}
    mock_args = []
    if args.suite == 'endurance':
        mocks.update(mock_box=ports['mock_box'], mock_rag=ports['mock_rag'])
        # Fixed provider/tool latency makes overlap observable; this is not a performance baseline.
        if args.mixload_profile is not None:
            from tools.capabilities.mixload_cases import configure_mock_scenarios
            from tools.capabilities.mixload_profile import load_mixload

            scenarios = json.loads((ROOT / 'tools/fixtures/mock_llm_scenarios.json').read_text())
            workload = load_mixload(args.mixload_profile).box_workload
            scenarios = configure_mock_scenarios(
                scenarios,
                box_backend=args.box_backend,
                box_workload=workload,
            )
        else:
            scenarios = mixed_scenarios((args.load_settings or {}).get('box_command_delay_seconds', 1))
        scenario_path = private / 'mixed-scenarios.json'
        scenario_path.write_text(json.dumps(scenarios, indent=2))
        profile['vars']['mock_scenarios_file'] = str(scenario_path)
        mock_args = ['--scenarios', str(scenario_path)]
    elif args.suite in ('scenarios', 'daily') and 'resources' in groups:
        scenarios = skill_exec_scenarios()
        scenario_path = private / 'scenarios.json'
        scenario_path.write_text(json.dumps(scenarios, indent=2))
        profile['vars']['mock_scenarios_file'] = str(scenario_path)
        mock_args = ['--scenarios', str(scenario_path)]
    for name, port in mocks.items():
        # A single fault case can read the log before the first HTTP response is recorded.
        (root / (name + '-requests.jsonl')).touch()
        pids[name] = owned.start(
            name,
            [
                sys.executable,
                str(ROOT / 'tools/runners/mock_llm.py'),
                '--port',
                str(port),
                '--record',
                str(root / (name + '-requests.jsonl')),
                *mock_args,
            ],
        )
    pids['runtime'] = owned.start(
        'runtime',
        [
            sys.executable,
            *(['-c', HOST_RUNTIME] if host else ['-m', 'langbot_plugin.cli.__init__']),
            'rt',
            '--ws-control-port',
            str(ports['runtime']),
            '--ws-debug-port',
            str(ports['debug']),
        ],
    )
    pids['box'] = owned.start(
        'box',
        [
            sys.executable,
            '-m',
            'langbot_plugin.cli.__init__',
            'box',
            '--host',
            '127.0.0.1',
            '--ws-control-port',
            str(ports['box']),
            '--data-dir',
            str(_box_data_dir(private)),
            *(['--instance-id', instance] if opensandbox else []),
        ],
        extra_env=opensandbox_environment() if opensandbox else None,
    )
    python_command = [sys.executable]
    if coverage_config:
        python_command.extend(['-m', 'coverage', 'run', f'--rcfile={coverage_config}'])
    pids['core'] = owned.start(
        'core', [*python_command, str(ROOT / 'main.py'), '--standalone-runtime', '--standalone-box']
    )
    profile['observe'] = {
        'health': {
            'core': f'http://127.0.0.1:{ports["core"]}/healthz',
            'box': f'http://127.0.0.1:{ports["box"]}/readyz',
            **{name: f'http://127.0.0.1:{port}/healthz' for name, port in mocks.items()},
        },
        'pids': pids,
    }
    if opensandbox:
        profile['observe']['opensandbox_instance'] = instance
    elif not host and args.suite in ('daily', 'endurance'):
        profile['observe']['box_data_root'] = str(_box_data_dir(private) / 'workspaces')
    if host:
        profile['observe']['health']['runtime'] = f'http://127.0.0.1:{ports["runtime"]}/healthz'
    budget = SUITE_BUDGETS[args.suite]
    if args.mixload_profile is not None:
        from tools.runners.profiled_mixload import prepare_profile

        profile = prepare_profile(profile, args.mixload_profile, box_backend=args.box_backend)
        if any(case['name'] == 'memory_chat' for case in profile['cases']):
            require(
                any(entry['id'] == 'langbot-team/LongTermMemory' for entry in packages['plugins']),
                'memory_chat requires the LongTermMemory fixture (--extra-plugins KnowledgeEngine/LongTermMemory)',
            )
        budget = 120 + sum(phase['duration_seconds'] + phase.get('cooldown_seconds', 0) for phase in profile['phases'])
    if args.thread_drift_allowance is not None:
        apply_thread_drift_allowance(profile, args.thread_drift_allowance)
        validate(profile)
    for url in profile['observe']['health'].values():
        ready(url, owned.processes)
    preparation = root / 'preparation'
    preparation.mkdir()
    suite = Suite(profile, profile_path, preparation, env)
    identity = suite.call(['whoami'])
    suite.variables['workspace_uuid'] = identity['workspace_uuid']
    # Bind the CLI to the newly bootstrapped Workspace before installing plugins.
    cli_data = yaml.safe_load(cli_config.read_text())
    cli_data['contexts']['smoke']['expected_workspace_uuid'] = identity['workspace_uuid']
    cli_config.write_text(yaml.safe_dump(cli_data))
    if (
        packages['plugins']
        or {'resources', 'api', 'fuzz'} & set(groups)
        or args.restart_services
        or args.suite == 'state'
    ):
        # Account creation is restricted to this runner's newly created private database.
        credentials = {'user': 'regression@langbot.test', 'password': secrets.token_urlsafe(32)}
        suite.secrets.append(credentials['password'])
        status, response = api(suite, 'POST', '/api/v1/user/init', credentials, headers={})
        require(status == 200 and response.get('code') == 0, 'Disposable test account initialization failed')
        status, response = api(suite, 'POST', '/api/v1/user/auth', credentials, headers={})
        require(status == 200 and response.get('code') == 0, 'Disposable test account authentication failed')
        env['LANGBOT_QA_USER_TOKEN'] = response['data']['token']
        suite.env['LANGBOT_QA_USER_TOKEN'] = env['LANGBOT_QA_USER_TOKEN']
        suite.secrets.append(env['LANGBOT_QA_USER_TOKEN'])

    def install_confirmed_plugin(entry):
        author, name = entry['id'].split('/')
        headers = {'Authorization': 'Bearer ' + env['LANGBOT_QA_USER_TOKEN']}
        status, response = api(
            suite,
            'POST',
            '/api/v1/plugins/install/marketplace',
            {
                'plugin_author': author,
                'plugin_name': name,
                'plugin_version': entry['version'],
                'auto_confirm_permissions': True,
            },
            headers=headers,
        )
        require(status == 200 and response.get('code') == 0, 'Wizard plugin installation was rejected')
        task_id = response['data']['task_id']
        deadline = time.monotonic() + suite.timeout(180)
        while time.monotonic() < deadline:
            status, response = api(suite, 'GET', f'/api/v1/system/tasks/{task_id}', headers=headers)
            require(status == 200 and response.get('code') == 0, 'Plugin installation task unavailable')
            task = response['data']
            if task['runtime']['done']:
                require(not task['runtime']['exception'], f'Plugin installation/confirmation failed: {entry["id"]}')
                return
            time.sleep(0.2)
        raise TimeoutError(f'Plugin installation/confirmation timed out: {entry["id"]}')

    install_plugins(
        suite.call,
        root / 'plugins',
        packages,
        install=install_confirmed_plugin,
        readiness_timeout=suite.timeout(180),
    )

    def restart_owned(name, timeout=60):
        deadline = time.monotonic() + timeout

        def remaining():
            value = deadline - time.monotonic()
            if value <= 0:
                raise TimeoutError(f'{name} restart exceeded its deadline')
            return value

        require(name in {'core', 'runtime'}, "Only this runner's Core and Runtime can be restarted")
        process, _ = owned.services[name]
        old_pid = process.pid
        require(process.poll() is None, f'{name} exited before the planned restart')
        pids[name] = owned.restart(name, remaining())
        if name == 'runtime':
            ready(f'http://127.0.0.1:{ports["runtime"]}/healthz', owned.processes, timeout=remaining())
        ready(
            profile['observe']['health']['core'],
            owned.processes,
            timeout=remaining(),
            predicate=_core_plugin_runtime_connected,
        )
        while True:
            previous_timeout = suite.timeout
            try:
                suite.timeout = lambda maximum: min(maximum, remaining())
                listed = suite.call(['plugin', 'list'])
            except RuntimeError:
                remaining()
                time.sleep(min(0.2, remaining()))
                continue
            finally:
                suite.timeout = previous_timeout
            initialized = {
                f'{item["author"]}/{item["name"]}'
                for item in listed['plugins']
                if item.get('enabled') and item.get('status') == 'initialized'
            }
            if set(profile['smoke']['required_plugins']) <= initialized:
                break
            time.sleep(min(0.2, remaining()))
        return {'service': name, 'old_pid': old_pid, 'new_pid': pids[name], 'old_exit_code': process.returncode}

    return _PreparedSuite(profile, profile_path, core_db_path, groups, pids, budget, python_command, restart_owned)


def _execute_suite(args, root, private, env, prepared):
    profile, profile_path = prepared.profile, prepared.profile_path
    pids, budget, python_command = prepared.pids, prepared.budget, prepared.python_command
    restart_owned = prepared.restart_owned
    restart_result = None
    restart_elapsed = 0
    if args.restart_services:
        from tools.runners.restart_checks import run_restart_checks

        started = time.monotonic()
        restart_result = run_restart_checks(profile, profile_path, root / 'restart-checks', env, restart_owned)
        restart_elapsed = time.monotonic() - started
        if not restart_result['passed']:
            raise RuntimeError('Owned-service restart checks failed; inspect restart-checks/summary.json')
        if 'execution' in profile:
            profile['execution']['total_seconds'] -= restart_elapsed
            require(
                profile['execution']['total_seconds']
                > profile['execution']['drain_seconds'] + profile['execution']['cooldown_seconds'],
                'Restart checks consumed the scenario execution budget',
            )
    generated = private / f'{args.suite}.json'
    generated.write_text(json.dumps(profile, indent=2))
    if args.suite == 'state':
        from tools.runners.state import run_state_checks

        result = run_state_checks(
            profile, profile_path, root / 'gate/suite', env, restart_owned, python_command=python_command
        )
    else:
        result = supervise(
            [
                sys.executable,
                '-m',
                'tools.runners.regression_suite',
                'run',
                '--profile',
                str(generated),
                '--output',
                str(root / 'gate/suite'),
            ],
            root / 'gate',
            (args.budget_seconds or budget) - restart_elapsed,
            pids,
            env,
        )
    return result, restart_result, restart_elapsed


def _report_suite(args, root, database_url, prepared, result, restart_result, restart_elapsed):
    profile, core_db_path, groups = prepared.profile, prepared.core_db_path, prepared.groups
    host = args.box_backend == 'host'
    if args.suite == 'endurance':
        provider_records = {
            'chat': root / 'mock-requests.jsonl',
            'box': root / 'mock_box-requests.jsonl',
            'rag_chat': root / 'mock_rag-requests.jsonl',
        }
        if args.mixload_profile is not None:
            from tools.runners.profiled_mixload import verify_profiled_run

            mixed = verify_profiled_run(
                root / 'gate/suite', ledger_reference(database_url, core_db_path), provider_records, profile
            )
        else:
            from tools.cases.mixed import verify_mixed

            mixed = verify_mixed(
                root / 'gate/suite',
                ledger_reference(database_url, core_db_path),
                provider_records,
                expected_phases=profile['phases'],
                box_backend=args.box_backend,
            )
        (root / 'gate/mixed.json').write_text(json.dumps(mixed, indent=2) + '\n')
        result['mixed'] = mixed
        result['passed'] = result['passed'] and mixed['passed']

    evidence = [root / 'gate/suite']
    if restart_result is not None:
        evidence.append(root / 'restart-checks')
        result['restart_checks'] = restart_result
        result['restart_elapsed_seconds'] = restart_elapsed
    coverage = write_report(evidence, root / 'gate/suite', http_logs=[root / 'core.log'])
    result['coverage_errors'] = coverage['evidence_errors']
    result['scenario_groups'] = groups
    result['box_backend'] = args.box_backend
    result['database_backend'] = profile['database_backend']
    if host:
        result['docker_container_evidence'] = 'not_applicable_host'
    if args.suite == 'api':
        result['api_fixed_only'] = args.api_fixed_only
        result['api_seed'] = None if args.api_fixed_only else args.api_seed
        result['case_order'] = [case['name'] for case in profile['cases']]
    result['passed'] = result['passed'] and not result['coverage_errors']
    return result


def _selection_metadata(args):
    metadata = {'suite': args.suite}
    if args.suite in ('smoke', 'scenarios'):
        # Only record non-secret inputs. A PostgreSQL replay still needs the operator's own DSN.
        metadata['replay'] = {
            'lbctl': str(args.lbctl),
            'plugins': str(args.plugins) if args.plugins else None,
            'plugin_manifest': str(args.plugin_manifest) if args.plugin_manifest else None,
            'extra_plugins': args.extra_plugins,
            'scenario_groups': args.scenario_groups,
            'restart_services': args.restart_services,
            'plugin_wheelhouse': str(args.plugin_wheelhouse) if args.plugin_wheelhouse else None,
            'postgres': bool(args.database_url),
            'collect_coverage': args.collect_coverage,
        }
    if getattr(args, 'case', None) is not None:
        metadata.update(scope='single_case', selected_case=args.case)
    return metadata


@contextmanager
def _docker_slot():
    """Reserve this Linux account's shared Docker runner before checking for live Box sessions."""
    import fcntl

    directory = Path.home() / '.cache' / 'langbot'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / 'regression-docker.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                'Docker regression busy. Wait for this account’s current run or use an isolated runner.'
            ) from exc
        yield


def run(args):
    args.output.mkdir(parents=True, exist_ok=False, mode=0o700)
    with ExitStack() as stack:
        if args.box_backend == 'docker':
            stack.enter_context(_docker_slot())
        result = _run_stack(args)
    _save_verdict(args, result)
    return result


def _run_stack(args):
    host = args.box_backend == 'host'
    collect_coverage = getattr(args, 'collect_coverage', False)
    database_url = getattr(args, 'database_url', None)
    if database_url is None:
        database_url = os.environ.get('LANGBOT_REGRESSION_DATABASE_URL')
    ports = allocate_ports()
    if (
        args.box_backend == 'docker'
        and subprocess.check_output(
            ['docker', 'ps', '-a', '--filter', 'label=langbot.box=true', '--format', '{{.ID}}'], text=True, timeout=10
        ).strip()
    ):
        raise RuntimeError('CI needs a dedicated Docker daemon with no existing Box sandboxes')
    root = args.output.resolve()
    private = root / '.private'
    private.mkdir(mode=0o700)
    coverage_config = _write_e2e_coverage_config(root) if collect_coverage else None
    services = ExitStack()
    result = None
    key, runtime_token, box_token = (secrets.token_urlsafe(32) for _ in range(3))
    env = dict(
        host_environment(private, args.plugin_wheelhouse.resolve()) if host else os.environ,
        LANGBOT_QA_API_KEY=key,
        LANGBOT_DATA_ROOT=str(private / 'data'),
        PYTHONPATH=str(ROOT / 'src'),
        LITELLM_LOCAL_MODEL_COST_MAP='True',
        PYTHONUNBUFFERED='1',
        LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN=runtime_token,
        LANGBOT_BOX_CONTROL_TOKEN=box_token,
    )
    if database_url is not None:
        env['LANGBOT_REGRESSION_DATABASE_URL'] = database_url

    if args.box_backend == 'opensandbox':
        # Only the Box process should receive the service connection.
        for name in list(env):
            if name.startswith('LANGBOT_OPENSANDBOX_') or name == 'LANGBOT_BOX_CONFIG':
                del env[name]
    # Do not inherit a developer's output path into the isolated service stack.
    env.pop('LANGBOT_PERF_DIR', None)
    env.pop('LANGBOT_PERF_WORKER_DIR', None)
    if getattr(args, 'perf_trace', False):
        env['LANGBOT_PERF_DIR'] = str(root / 'perf' / 'spans')
        # Only bundled source fixtures may opt into development worker output.
        if (
            args.plugins is not None
            and args.plugins.resolve() == (ROOT / 'plugins').resolve()
            and not args.extra_plugins
        ):
            env['LANGBOT_PERF_WORKER_DIR'] = str(root / 'perf' / 'workers')
    owned = OwnedProcesses(root, private, env, stop_timeout=15 if collect_coverage else 5)

    run_error = None
    try:
        prepared = _prepare_suite(args, ports, database_url, key, services, owned, coverage_config)
        result, restart_result, restart_elapsed = _execute_suite(args, root, private, env, prepared)
        return _report_suite(args, root, database_url, prepared, result, restart_result, restart_elapsed)
    except BaseException as exc:
        run_error = exc
        raise
    finally:
        try:
            if args.restart_services:
                merge_restart_log_anomalies(root / 'restart-checks', root / 'gate/suite')
        except Exception as exc:
            if run_error is None:
                raise
            run_error.add_note(f'Failed to merge restart log anomalies: {exc}')
        finally:
            services.close()
            owned.close()
            # This is a disposable CI daemon; still delete only this run's mounted sandboxes.
            if args.box_backend == 'docker':
                cleanup_errors = []
                containers = owned_box_containers(_box_data_dir(private) / 'workspaces')
                with ThreadPoolExecutor(max_workers=min(16, max(1, len(containers)))) as pool:
                    for container, error in zip(containers, pool.map(_remove_box_container, containers)):
                        if error:
                            cleanup_errors.append(f'{container}: {error}')
                if cleanup_errors:
                    if result is not None:
                        result.update(passed=False, cleanup_errors=cleanup_errors)
                    (root / 'cleanup-errors.json').write_text(json.dumps(cleanup_errors, indent=2) + '\n')
            if collect_coverage:
                errors = _finish_e2e_coverage(root, coverage_config)
                if errors and isinstance(result, dict):
                    result['e2e_coverage_errors'] = errors
                    result['passed'] = False
            if args.suite == 'fuzz' and result is not None:
                from tools.capabilities.fuzz_oracle import finish_evidence

                finish_evidence(root, args.fuzz_seed, result)
            if getattr(args, 'perf_trace', False):
                from tools.capabilities.performance import report

                try:
                    report(root)
                except Exception as exc:
                    # Supplemental diagnostics must not replace the original gate result.
                    print(f'Performance report incomplete ({type(exc).__name__})', file=sys.stderr)


def _save_verdict(args, result):
    """Publish the final outcome after coverage and teardown, including the final artifact digest."""
    gate = args.output / 'gate'
    gate.mkdir(parents=True, exist_ok=True)
    result.update(_selection_metadata(args))
    path = gate / 'gate.json'
    payload = (json.dumps(result, indent=2) + '\n').encode()
    path.write_bytes(payload)
    manifest_path = gate / 'run-manifest.json'
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
        for artifact in manifest['artifacts']:
            if Path(artifact['path']).resolve() == path.resolve():
                artifact.update(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
                manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
                break


def run_with_failure_report(args):
    try:
        return run(args)
    except Exception as exc:
        # The directory can be claimed by another invocation after CLI validation.
        if isinstance(exc, FileExistsError) and exc.filename == str(args.output):
            raise
        verdict = args.output / 'gate' / 'gate.json'
        result = json.loads(verdict.read_text()) if verdict.exists() else {}
        result.update(passed=False, infrastructure_error=f'{type(exc).__name__}: {exc}', box_backend=args.box_backend)
        restart_summary = args.output / 'restart-checks/summary.json'
        if restart_summary.exists():
            result['restart_checks'] = json.loads(restart_summary.read_text())
        _save_verdict(args, result)
        raise
