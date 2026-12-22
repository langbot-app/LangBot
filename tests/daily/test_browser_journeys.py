"""Drive the built UI against a new Core, SQLite store and Runtime per feature."""

from collections import Counter
from contextlib import nullcontext, suppress
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from xml.etree import ElementTree

import httpx
import pytest

from tests.daily import browser_dispatch, browser_extensions, browser_knowledge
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

pytestmark = pytest.mark.daily_browser
CASES = json.loads(Path(__file__).with_name('browser_cases.json').read_text())
PREPARE = {
    'dispatch': browser_dispatch.prepare,
    'knowledge': browser_knowledge.prepare,
    'extensions': browser_extensions.prepare,
}


def _restart(core, client, token, command, restarts, *, require_clean):
    """The browser can request only a restart of its own test backend."""
    process = core.process
    assert core.is_running()
    crash = command.name == 'crash'
    # Exercise clean exit in addition to bounded recovery with live pages.
    core.stop(timeout=75 if require_clean else 20, abrupt=crash)
    assert process.poll() in (0, -signal.SIGTERM, -signal.SIGKILL), 'Unexpected Core termination'
    if require_clean:
        assert process.returncode == 0, 'The clean restart scenario requires normal Core exit'
    if crash:
        assert process.returncode == -signal.SIGKILL
    previous = core.work_dir / f'previous-{len(restarts)}'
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
    termination = 'crash' if crash else 'forced' if process.returncode == -signal.SIGKILL else 'stopped'
    restarts.append(
        {'mode': command.name, 'exit_code': process.returncode, 'termination': termination, 'runner_reply': True}
    )
    command.unlink()


def _run_browser(suite, client, token, pipeline_id, core, tmp_path, extra, evidence):
    report = tmp_path / 'browser.xml'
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
            'LANGBOT_RUNNER_API_URL': str(client.base_url).rstrip('/'),
            'LANGBOT_RUNNER_PIPELINE_ID': pipeline_id,
            'LANGBOT_RUNNER_WEB_PORT': str(free_port()),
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
                    _restart(core, client, token, command, evidence['restarts'], require_clean=suite == 'workspace')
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
    cases = ElementTree.parse(report).findall('.//testcase')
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
    assert cases and Counter(c.attrib['name'] for c in cases) == Counter(CASES[suite])
    expected = ['restart', 'crash'] if suite == 'console' else ['restart']
    assert Counter(r['mode'] for r in evidence['restarts']) == Counter(expected)


@pytest.mark.parametrize('suite', [pytest.param(name, marks=pytest.mark.contract(f'browser_{name}')) for name in CASES])
def test_browser_roundtrip(suite, tmp_path, mock_llm):
    # Pytest truncates path names. Keep the feature name even if Chromium exits early.
    (tmp_path / 'feature').write_text(suite)
    work = tmp_path / 'core'
    work.mkdir()
    ports = runtime_ports()
    port = free_port()
    while port in ports:
        port = free_port()
    write_runner_config(work, port, ports)
    space = browser_dispatch.space() if suite == 'dispatch' else nullcontext({})
    evidence = {'passed': False, 'restarts': [], 'cases': []}
    try:
        with (
            space as env,
            start_plugin_runtime(work, ports),
            httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=90, trust_env=False) as client,
        ):
            core = LangBotProcess(
                project_root=find_project_root(),
                work_dir=work,
                port=port,
                timeout=120,
                collect_coverage=False,
                cli_args=['--standalone-runtime'],
                env_overrides=env,
            )
            try:
                assert core.start(), 'Core startup failed'
                token = init_and_auth(client)
                client.headers['Authorization'] = f'Bearer {token}'
                api(client.post('/api/v1/system/wizard/completed', json={'status': 'skipped'}))
                ensure_qa_plugin(client, token, work / 'agent-runner-qa.zip')
                pipeline_id = create_boundary_pipeline(client, token)
                setup = (
                    PREPARE[suite](client, token, pipeline_id, tmp_path, mock_llm)
                    if suite in PREPARE
                    else nullcontext({})
                )
                with setup as extra:
                    _run_browser(suite, client, token, pipeline_id, core, tmp_path, extra, evidence)
                assert core.is_running()
            finally:
                if core.is_running():
                    core.stop(timeout=20)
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
