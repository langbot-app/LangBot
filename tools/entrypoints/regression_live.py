#!/usr/bin/env python3
"""Run secret-gated opt-in live LLM/Embedding and real platform adapter verification."""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time

import yaml

from tools.entrypoints.regression_ci import ROOT, ready
from tools.entrypoints.regression_coverage import write_report
from tools.entrypoints.regression_suite import Suite
from tools.regression.regression_live_cases import (
    LIVE_MODES,
    live_profile,
    redact_payload,
    redact_text,
    run_live_real_adapter,
    run_live_semantic_embedding,
    validate_live_adapter_config,
    validate_live_embedding_config,
)
from tools.regression.regression_local_cases import api, require
from tools.regression.regression_plugins import install_plugins, package_marketplace, prepare_source_plugins

sys.path.insert(0, str(ROOT))
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories  # noqa: E402


def resolve_selected_modes(mode: str) -> tuple[str, ...]:
    if mode == 'all':
        return LIVE_MODES
    if mode in LIVE_MODES:
        return (mode,)
    raise ValueError(f'Unsupported live verification mode: {mode!r}')


def validate_live_environment(mode: str, env: dict[str, str]):
    selected = resolve_selected_modes(mode)
    embedding_config = validate_live_embedding_config(env) if 'real_embedding' in selected else None
    adapter_config = validate_live_adapter_config(env) if 'real_adapter' in selected else None
    return selected, embedding_config, adapter_config


def _allocate_live_ports() -> dict[str, int]:
    with ExitStack() as reservations:
        ports = {}
        for name in ('core', 'runtime', 'debug'):
            listener = reservations.enter_context(socket.socket())
            listener.bind(('127.0.0.1', 0))
            ports[name] = listener.getsockname()[1]
        return ports


def _secret_values(embedding_config, adapter_config, extra: list[str]) -> list[str]:
    values = list(extra)
    if embedding_config is not None:
        values.append(embedding_config.api_key)
    if adapter_config is not None:
        values.extend([adapter_config.llm_api_key, adapter_config.access_token])
    return [value for value in values if value]


def run(args, env: dict[str, str] | None = None) -> dict:
    source_env = dict(os.environ if env is None else env)
    selected, embedding_config, adapter_config = validate_live_environment(args.mode, source_env)
    profile = live_profile(selected, embedding_config=embedding_config, adapter_config=adapter_config)

    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False, mode=0o700)
    private = root / '.private'
    private.mkdir(mode=0o700)
    suite_dir = root / 'suite'
    suite_dir.mkdir(mode=0o700)

    ports = _allocate_live_ports()
    api_key = secrets.token_urlsafe(32)
    runtime_token = secrets.token_urlsafe(32)
    all_secrets = _secret_values(embedding_config, adapter_config, [api_key, runtime_token])

    child_env = dict(
        source_env,
        LANGBOT_QA_API_KEY=api_key,
        LANGBOT_DATA_ROOT=str(private / 'data'),
        PYTHONPATH=str(ROOT / 'src'),
        LITELLM_LOCAL_MODEL_COST_MAP='True',
        PYTHONUNBUFFERED='1',
        LANGBOT_PLUGIN_RUNTIME_CONTROL_TOKEN=runtime_token,
        SPACE__DISABLE_TELEMETRY='true',
        ANONYMIZED_TELEMETRY='False',
    )

    processes, logs = [], []
    services = ExitStack()

    def start(name: str, command: list[str]) -> int:
        log = (root / f'{name}.log').open('a', encoding='utf-8')
        logs.append(log)
        process = subprocess.Popen(
            command, cwd=private, env=child_env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True
        )
        processes.append(process)
        return process.pid

    try:
        packages = prepare_source_plugins(root / 'plugins', args.plugins.resolve())
        config_path = create_minimal_config(private, port=ports['core'])
        create_test_directories(private)
        core_db_path = private / 'data/langbot.db'

        config = yaml.safe_load(config_path.read_text(encoding='utf-8'))
        config.setdefault('space', {})['url'] = services.enter_context(package_marketplace(root / 'plugins', packages))
        config['api'].update(global_api_key=api_key, host='127.0.0.1')
        config['plugin'].update(enable=True, runtime_ws_url=f'ws://127.0.0.1:{ports["runtime"]}/control/ws')
        config['box']['enabled'] = False
        config_path.write_text(yaml.safe_dump(config), encoding='utf-8')

        cli_config = private / 'lbctl.yaml'
        cli_config.write_text(
            yaml.safe_dump(
                {
                    'version': 1,
                    'current_context': 'live',
                    'contexts': {
                        'live': {
                            'endpoint': f'http://127.0.0.1:{ports["core"]}',
                            'credential': {'type': 'env', 'name': 'LANGBOT_QA_API_KEY'},
                        }
                    },
                }
            ),
            encoding='utf-8',
        )

        # Intentionally NO mock_llm process is started in the opt-in live runner.
        start(
            'runtime',
            [
                sys.executable,
                '-m',
                'langbot_plugin.cli.__init__',
                'rt',
                '--ws-control-port',
                str(ports['runtime']),
                '--ws-debug-port',
                str(ports['debug']),
            ],
        )
        start('core', [sys.executable, str(ROOT / 'main.py'), '--standalone-runtime'])

        ready(
            f'http://127.0.0.1:{ports["core"]}/healthz',
            processes,
            predicate=lambda snap: snap.get('body.resources.runtimes.plugin_runtime_connected') == 1.0,
        )

        profile['cli'] = {'executable': str(args.lbctl.resolve()), 'config': str(cli_config)}
        profile['vars'] = {
            'core_base_url': f'http://127.0.0.1:{ports["core"]}',
            'core_db': str(core_db_path),
        }
        profile['smoke']['ledger_db'] = str(core_db_path)
        profile['smoke']['required_plugins'] = [entry['id'] for entry in packages['plugins']]

        suite = Suite(profile, ROOT / 'tools/profiles/live.json', suite_dir, child_env)
        for secret in all_secrets:
            if secret not in suite.secrets:
                suite.secrets.append(secret)

        identity = suite.call(['whoami'])
        suite.variables['workspace_uuid'] = identity['workspace_uuid']
        cli_data = yaml.safe_load(cli_config.read_text(encoding='utf-8'))
        cli_data['contexts']['live']['expected_workspace_uuid'] = identity['workspace_uuid']
        cli_config.write_text(yaml.safe_dump(cli_data), encoding='utf-8')

        credentials = {'user': 'live-regression@langbot.test', 'password': secrets.token_urlsafe(32)}
        suite.secrets.append(credentials['password'])
        all_secrets.append(credentials['password'])
        status, response = api(suite, 'POST', '/api/v1/user/init', credentials, headers={})
        require(status == 200 and response.get('code') == 0, 'Disposable live test account initialization failed')
        status, response = api(suite, 'POST', '/api/v1/user/auth', credentials, headers={})
        require(status == 200 and response.get('code') == 0, 'Disposable live test account authentication failed')
        user_token = response['data']['token']
        child_env['LANGBOT_QA_USER_TOKEN'] = user_token
        suite.env['LANGBOT_QA_USER_TOKEN'] = user_token
        suite.secrets.append(user_token)
        all_secrets.append(user_token)

        def install_confirmed_plugin(entry):
            author, name = entry['id'].split('/')
            headers = {'Authorization': 'Bearer ' + user_token}
            st, resp = api(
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
            require(st == 200 and resp.get('code') == 0, f'Live plugin installation rejected: {entry["id"]}')
            task_id = resp['data']['task_id']
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline:
                st, resp = api(suite, 'GET', f'/api/v1/system/tasks/{task_id}', headers=headers)
                require(st == 200 and resp.get('code') == 0, 'Plugin installation task unavailable')
                task = resp['data']
                if task['runtime']['done']:
                    require(not task['runtime']['exception'], f'Plugin installation failed: {entry["id"]}')
                    return
                time.sleep(0.2)
            raise TimeoutError(f'Plugin installation timed out: {entry["id"]}')

        install_plugins(
            suite.call,
            root / 'plugins',
            packages,
            install=install_confirmed_plugin,
            readiness_timeout=180,
        )

        public_profile = redact_payload(profile, suite.secrets)
        suite.write('profile.json', public_profile)

        rows = []
        errors = []
        started = time.monotonic()
        for case in profile['cases']:
            row = {
                'case': case['name'],
                'stage': case['stage'],
                'live_mode': case['live_mode'],
                'status': 'failed',
                'assertions': {},
            }
            before = time.monotonic()
            try:
                if case['live_mode'] == 'real_embedding':
                    row['output'] = run_live_semantic_embedding(suite, embedding_config, row)
                elif case['live_mode'] == 'real_adapter':
                    row['output'] = run_live_real_adapter(suite, adapter_config, row)
                else:
                    raise ValueError(f'Unsupported live case mode: {case["live_mode"]}')
                row['status'] = 'passed'
            except Exception as exc:
                message = redact_text(f'{type(exc).__name__}: {exc}', suite.secrets)
                row['error'] = message
                errors.append(f'{case["name"]}: {message}')
            row['seconds'] = round(time.monotonic() - before, 3)
            for cleanup_error in row.get('cleanup_errors', []):
                errors.append(f'{case["name"]}: cleanup failed: {redact_text(str(cleanup_error), suite.secrets)}')
            rows.append(redact_payload(row, suite.secrets))
            suite.write('cases.json', rows)

        coverage = write_report([suite_dir], suite_dir, http_logs=[root / 'core.log'])
        errors.extend(coverage['evidence_errors'])
        summary = {
            'passed': not errors and all(row['status'] == 'passed' for row in rows),
            'mode': args.mode,
            'modes': list(selected),
            'mock_llm_used': False,
            'elapsed_seconds': round(time.monotonic() - started, 3),
            'cases': len(rows),
            'errors': [redact_text(err, suite.secrets) for err in errors],
            'coverage_errors': coverage['evidence_errors'],
        }
        suite.write('summary.json', summary)
        return summary
    finally:
        services.close()
        for process in reversed(processes):
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
        for log in logs:
            log.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=(*LIVE_MODES, 'all'), required=True)
    parser.add_argument('--lbctl', type=Path, required=True)
    parser.add_argument('--plugins', type=Path, default=ROOT / 'plugins')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        # Fail closed BEFORE creating any output directory or starting any service.
        validate_live_environment(args.mode, dict(os.environ))
    except ValueError as exc:
        print(f'Live verification configuration error: {exc}', file=sys.stderr)
        return 2
    try:
        summary = run(args)
    except Exception as exc:
        secrets_in_env = [
            value
            for key, value in os.environ.items()
            if value and any(marker in key.upper() for marker in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'))
        ]
        print(f'Live verification failed: {redact_text(str(exc), secrets_in_env)}', file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
