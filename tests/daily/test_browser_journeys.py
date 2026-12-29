"""Drive the built UI against a new Core, SQLite store and Runtime per feature."""

from collections import Counter
from contextlib import nullcontext, suppress
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import time
from xml.etree import ElementTree

import httpx
import pytest
import yaml

from tests.daily import (
    browser_assistant,
    browser_bot,
    browser_catalog,
    browser_commands,
    browser_connected,
    browser_devices,
    browser_discovery,
    browser_dispatch,
    browser_extensions,
    browser_knowledge,
    browser_migration,
    browser_models,
    browser_platform,
    browser_pluginpages,
    browser_restore,
    browser_sandbox,
    browser_sequences,
    browser_sharing,
    browser_survey,
)
from tests.daily.browser_support import prepare_console
from tests.e2e.test_external_runners_protocol_e2e import api
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root
from tests.e2e.utils.runner_runtime import (
    QA_RUNNER_ID,
    create_boundary_pipeline,
    ensure_qa_plugin,
    free_port,
    init_and_auth,
    runtime_ports,
    start_plugin_runtime,
    wait_for_runner,
    write_runner_config,
)
from tests.utils.required_suites import PR_BROWSER_FEATURES
from tools.capabilities.browser_coverage import browser_inventory, checked_observation, require_browser_titles

pytestmark = pytest.mark.daily_browser
CASES = json.loads(Path(__file__).with_name('browser_cases.json').read_text())
PREPARE = {
    'assistant': browser_assistant.prepare,
    'bot': browser_bot.prepare,
    'catalog': browser_catalog.prepare,
    'chatmigration': browser_platform.prepare_chat,
    'commands': browser_commands.prepare,
    'connected': browser_connected.prepare,
    'console': prepare_console,
    'devices': browser_devices.prepare,
    'discovery': browser_discovery.prepare,
    'dismissal': browser_migration.prepare_dismissal,
    'dispatch': browser_dispatch.prepare,
    'extensions': browser_extensions.prepare,
    'knowledge': browser_knowledge.prepare,
    'migration': browser_migration.prepare,
    'models': browser_models.prepare,
    'platform': browser_platform.prepare,
    'pluginpages': browser_pluginpages.prepare,
    'editors': browser_pluginpages.prepare_editors,
    'restore': browser_restore.prepare,
    'sharing': browser_sharing.prepare,
}
CATALOGUES = {
    'catalog': browser_catalog.space,
    'connected': browser_connected.space,
    'discovery': browser_discovery.space,
    'dispatch': browser_dispatch.space,
    'extensions': browser_pluginpages.space,
    'pluginpages': browser_pluginpages.space,
    'restore': browser_pluginpages.space,
    'sharing': browser_sharing.space,
    'spaceinit': browser_connected.initial_space,
    'survey': browser_survey.space,
}


class PeerCore(LangBotProcess):
    """Run a dedicated external peer in this disposable Core only."""

    def _plain_command(self):
        return [
            sys.executable,
            str(Path(__file__).with_name('peer_core.py')),
            self.env_overrides['BROWSER_PEER'],
            *self.cli_args,
        ]


def _restart(core, client, token, command, restarts, *, timeout):
    """The browser can request only a restart of its own test backend."""
    process = core.process
    assert core.is_running()
    crash = command.name == 'crash'
    previous = core.work_dir / f'previous-{len(restarts)}'
    receipt = {'mode': command.name, 'termination': 'failed', 'runner_reply': False}
    restarts.append(receipt)
    try:
        if crash:
            core.stop(timeout=timeout, abrupt=True)
            assert process.returncode == -signal.SIGKILL
        else:
            core.stop_cleanly(timeout=timeout)
        receipt['termination'] = 'crash' if crash else 'stopped'
    finally:
        receipt['exit_code'] = process.returncode

    previous.mkdir()
    for name in ('langbot.stdout.log', 'langbot.stderr.log'):
        (core.work_dir / name).rename(previous / name)

    if crash:
        # The UI must finish its failed write before a new server can start.
        (command.parent / 'stopped').touch()
        deadline = time.monotonic() + 30
        while not (command.parent / 'resume').exists():
            assert time.monotonic() < deadline, 'Browser did not acknowledge the outage'
            time.sleep(0.1)

    assert core.start(), 'Core did not restart'
    assert process.pid != core.process.pid
    assert QA_RUNNER_ID in wait_for_runner(client, token, timeout=45), 'Runner did not register'
    # Metadata can survive a broken Runtime connection. A fresh debug call
    # must go through the installed Runner in the new Core generation.
    message = f'ready after {command.name}'
    agent = api(
        client.post(
            '/api/v1/agents',
            json={
                'name': message,
                'kind': 'agent',
                'supported_event_patterns': ['message.*'],
                'config': {'runner': {'id': QA_RUNNER_ID}, 'runner_config': {QA_RUNNER_ID: {}}},
            },
            timeout=10,
        )
    )['uuid']
    reply = api(
        client.post(
            f'/api/v1/agents/{agent}/debug',
            json={'event_type': 'message.received', 'text': message, 'conversation_id': f'recovery-{agent}'},
            timeout=20,
        )
    )
    assert reply['final_text'] == 'e2e echo: ' + message
    receipt['runner_reply'] = True
    command.unlink()


def _run_browser(suite, client, token, pipeline_id, core, tmp_path, extra, evidence, web_port):
    report = tmp_path / 'browser.xml'
    if suite == 'sequences':
        seed = int(os.getenv('LANGBOT_BROWSER_SEED', os.getenv('GITHUB_RUN_ID', '20261229')))
        operations = browser_sequences.plan(seed)
        evidence['seed'] = seed
        extra = {**extra, 'LANGBOT_BROWSER_PLAN': json.dumps(operations)}
        print(f'Replay browser sequences with LANGBOT_BROWSER_SEED={seed}')
    (tmp_path / 'inventory.json').write_text(json.dumps(browser_inventory()))
    commands = [tmp_path / name for name in ('restart', 'crash')]
    browser = subprocess.Popen(
        [
            'node',
            'node_modules/@playwright/test/cli.js',
            'test',
            '--config=playwright.runner-runtime.config.ts',
            '--reporter=junit',
        ],
        cwd=find_project_root() / 'web',
        env={
            **os.environ,
            **extra,
            'LANGBOT_DAILY_PUBLIC': '1',
            'LANGBOT_BROWSER_SUITE': suite,
            'LANGBOT_BROWSER_OBSERVATIONS': str(tmp_path),
            'LANGBOT_RUNNER_API_URL': str(client.base_url).rstrip('/'),
            'LANGBOT_RUNNER_PIPELINE_ID': pipeline_id,
            'LANGBOT_RUNNER_WEB_PORT': str(web_port),
            'LANGBOT_RUNNER_TOKEN': token,
            'LANGBOT_RUNNER_BROWSER_OUTPUT': str(tmp_path / 'output'),
            'LANGBOT_RESTART_DIR': str(tmp_path),
            'PLAYWRIGHT_JUNIT_OUTPUT_NAME': str(report),
        },
        start_new_session=True,
    )
    deadline = time.monotonic() + 720
    try:
        while browser.poll() is None:
            for command in commands:
                if command.exists():
                    if not token:
                        # Initial setup belongs to the UI in first-run journeys.
                        # Verify that the newly created owner can sign in before
                        # installing the same restart probe as the other suites.
                        login = {'user': extra['LANGBOT_FIRST_USER'], 'password': extra['LANGBOT_FIRST_PASSWORD']}
                        token = api(client.post('/api/v1/user/auth', json=login))['token']
                        client.headers['Authorization'] = f'Bearer {token}'
                        ensure_qa_plugin(client, token, core.work_dir / 'agent-runner-qa.zip')
                    _restart(
                        core, client, token, command, evidence['restarts'], timeout=75 if suite == 'workspace' else 20
                    )
            assert time.monotonic() < deadline, f'{suite} exceeded the browser budget'
            time.sleep(0.2)
    finally:
        with suppress(ProcessLookupError):
            os.killpg(browser.pid, signal.SIGTERM)
        try:
            browser.wait(timeout=10)
        except subprocess.TimeoutExpired:
            os.killpg(browser.pid, signal.SIGKILL)
            browser.wait(timeout=10)
        if suite == 'sequences':
            # Export only known synthetic operations, never browser text or user data.
            expected = browser_sequences.expected_steps(operations)
            progress = tmp_path / 'steps.txt'
            actual = progress.read_text().splitlines() if progress.exists() else []
            evidence['steps'] = [item for item in actual if item in expected]
    cases = ElementTree.parse(report).findall('.//testcase')
    # Failed runs upload receipts too. Only manifest titles can leave the worker.
    require_browser_titles((case.attrib['name'] for case in cases), CASES[suite])
    failures = []
    for case in cases:
        name = case.attrib['name']
        status = 'passed'
        for tag in ('failure', 'error', 'skipped'):
            error = case.find(tag)
            if error is not None:
                status = tag
                failures.append(name)
        evidence['cases'].append({'name': name, 'status': status, 'seconds': float(case.attrib['time'])})
    assert not failures, f'Browser cases failed or skipped: {failures}. Private diagnostics: {report}'
    assert browser.returncode == 0
    if suite == 'sequences':
        assert actual == expected, 'Missing, reordered or duplicated browser steps'
    observed = [json.loads(line) for line in (tmp_path / 'cases.jsonl').read_text().splitlines()]
    require_browser_titles((item['name'] for item in observed), CASES[suite])
    by_name = {item['name']: item for item in observed}
    for case in evidence['cases']:
        case.update(checked_observation(by_name[case['name']], browser_inventory()))
    expected = ['restart', 'crash'] if suite == 'console' else ['restart']
    assert Counter(r['mode'] for r in evidence['restarts']) == Counter(expected)


def _configure(suite, config_path, web_port):
    """Return browser-only inputs for a disposable first user, if needed."""
    bootstrap = {}
    if suite in {'registration', 'spaceinit'}:
        bootstrap = {
            'LANGBOT_FIRST_USER': 'owner@langbot.test',
            'LANGBOT_FIRST_PASSWORD': secrets.token_hex(12) + 'Q7',
        }
    config = yaml.safe_load(config_path.read_text())
    if suite in {'registration', 'accounts', 'spaceinit', 'connected'}:
        host = 'localhost' if suite == 'accounts' else '127.0.0.1'
        config['api']['webui_url'] = f'http://{host}:{web_port}'
        if suite == 'registration':
            bootstrap['LANGBOT_TEST_RECOVERY'] = secrets.token_hex(24)
            config['system']['recovery_key'] = bootstrap['LANGBOT_TEST_RECOVERY']
    elif suite == 'restore':
        # Show the idle policy without running an actual eviction sweep.
        config['plugin']['tombstone'] = {'enabled': True, 'dry_run': True, 'idle_days': 3}
    elif suite == 'catalog':
        config['plugin']['github_mirror'] = {'enabled': False, 'mirrors': []}
    else:
        return bootstrap
    config_path.write_text(yaml.safe_dump(config, allow_unicode=True))
    return bootstrap


def _feature(name):
    marks = [pytest.mark.contract(f'browser_{name}')]
    if name in PR_BROWSER_FEATURES:
        marks.append(pytest.mark.browser_pr)
    return pytest.param(name, marks=marks)


@pytest.mark.parametrize('suite', [_feature(name) for name in CASES])
def test_browser_roundtrip(suite, tmp_path, mock_llm, monkeypatch):
    # Keep focused developer runs on the same local services as CI. Suites
    # can supply their own loopback Space catalogue in the Core overrides below.
    monkeypatch.delenv('LANGBOT_REGRESSION_DATABASE_URL', raising=False)
    for key in ('SPACE__URL', 'CLOUD_SERVICE_URL'):
        monkeypatch.setenv(key, 'http://127.0.0.1:9')
    for key in ('SPACE__DISABLE_RELEASE_CHECK', 'SPACE__DISABLE_MODELS_SERVICE', 'LITELLM_LOCAL_MODEL_COST_MAP'):
        monkeypatch.setenv(key, 'True')
    monkeypatch.setenv('ANONYMIZED_TELEMETRY', 'False')
    # Pytest truncates path names. Keep the feature name even if Chromium exits early.
    (tmp_path / 'feature').write_text(suite)
    work = tmp_path / 'core'
    work.mkdir()
    ports = runtime_ports()
    port = free_port()
    while port in ports:
        port = free_port()
    web_port = free_port()
    while web_port in (*ports, port):
        web_port = free_port()
    config_path = write_runner_config(work, port, ports)
    bootstrap = _configure(suite, config_path, web_port)
    space = CATALOGUES[suite]() if suite in CATALOGUES else nullcontext({})
    if suite == 'sandbox':
        space = browser_sandbox.runtime(config_path)
    evidence = {'passed': False, 'restarts': [], 'cases': []}
    try:
        with (
            space as env,
            start_plugin_runtime(work, ports),
            httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=90, trust_env=False) as client,
        ):
            process_type = LangBotProcess
            if suite in {'catalog', 'devices', 'commands', 'connected'}:
                env = {**env, 'BROWSER_PEER': suite}
                process_type = PeerCore
            core = process_type(
                project_root=find_project_root(),
                work_dir=work,
                port=port,
                timeout=120,
                collect_coverage=False,
                cli_args=['--standalone-runtime'],
                env_overrides={**env, 'LANGBOT_DATA_ROOT': str(work / 'data')},
                telemetry_port=int(env['SPACE__URL'].rsplit(':', 1)[1]) if suite == 'survey' else None,
                model_catalog_port=int(env['SPACE__URL'].rsplit(':', 1)[1]) if suite == 'discovery' else None,
            )
            with core.require_clean_exit(timeout=20):
                assert core.start(), 'Core startup failed'
                token = pipeline_id = ''
                if 'LANGBOT_FIRST_USER' not in bootstrap:
                    token = init_and_auth(client)
                    client.headers['Authorization'] = f'Bearer {token}'
                    if suite != 'console':
                        api(client.post('/api/v1/system/wizard/completed', json={'status': 'skipped'}))
                    ensure_qa_plugin(client, token, work / 'agent-runner-qa.zip')
                    pipeline_id = create_boundary_pipeline(client, token)
                setup = (
                    PREPARE[suite](client, token, pipeline_id, tmp_path, mock_llm)
                    if suite in PREPARE
                    else nullcontext({})
                )
                with setup as extra:
                    _run_browser(
                        suite, client, token, pipeline_id, core, tmp_path, {**bootstrap, **extra}, evidence, web_port
                    )
        for directory in (work, *work.glob('previous-*')):
            for component in ('langbot', 'plugin-runtime') if directory == work else ('langbot',):
                logs = [directory / f'{component}.{stream}.log' for stream in ('stdout', 'stderr')]
                assert all(f.is_file() for f in logs) and any(f.stat().st_size for f in logs), logs
        # The receiver's postconditions must pass even if all UI assertions passed.
        evidence['passed'] = True
    finally:
        if path := os.getenv('LANGBOT_BROWSER_RESULTS'):
            root = Path(path)
            root.mkdir(parents=True, exist_ok=True)
            (root / (suite + '.json')).write_text(json.dumps(evidence, indent=2))
