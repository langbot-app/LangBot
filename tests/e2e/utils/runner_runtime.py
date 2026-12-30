"""Shared Core and SDK Runtime process fixtures, plugin installation and Runner discovery.

Each test module gets its own processes and database. Each test gets its own HTTP client.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import httpx
import pytest

from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root
from tests.e2e.utils.qa_runner_plugin import write_qa_runner_plugin
from tools.base.env import stop_owned_process


QA_RUNNER_ID = 'plugin:e2e/agent-runner-qa/default'


@pytest.fixture(scope='module')
def runner_e2e_port():
    """Port for the Runner plugin-runtime E2E process."""
    return free_port()


@pytest.fixture(scope='module')
def runner_e2e_tmpdir():
    """Create temporary directory for Runner E2E testing."""
    root = find_project_root() / '.qa' / 'lang54'
    root.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix='runner-runtime-', dir=root))
    yield tmpdir
    if not os.environ.get('LANGBOT_KEEP_RUNNER_E2E'):
        shutil.rmtree(tmpdir, ignore_errors=True)


def free_port() -> int:
    """Reserve a currently-free localhost TCP port for this E2E process."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope='module')
def runner_runtime_ports():
    return runtime_ports()


def runtime_ports():
    """Control/debug ports for the standalone plugin runtime."""
    control_port = free_port()
    debug_port = free_port()
    while debug_port == control_port:
        debug_port = free_port()
    return control_port, debug_port


@pytest.fixture(scope='module')
def runner_e2e_config_path(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports):
    return write_runner_config(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports)


def write_runner_config(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports):
    """Create a plugin-enabled config and deterministic Runner fixture."""
    config_path = create_minimal_config(runner_e2e_tmpdir, port=runner_e2e_port)
    create_test_directories(runner_e2e_tmpdir)

    import yaml

    with open(config_path, encoding='utf-8') as f:
        config = yaml.safe_load(f)
    config['api']['global_api_key'] = 'e2e-agent-runner-key'
    runtime_control_port, _runtime_debug_port = runner_runtime_ports
    config['plugin']['enable'] = True
    config['plugin']['runtime_ws_url'] = f'ws://127.0.0.1:{runtime_control_port}/control/ws'
    config['plugin']['enable_marketplace'] = False
    config['box']['enabled'] = False
    config['system']['jwt']['secret'] = 'e2e-agent-runner-secret-key'
    adapters = find_project_root() / 'src' / 'langbot' / 'pkg' / 'platform' / 'sources'
    config['system']['disabled_adapters'] = [
        yaml.safe_load(path.read_text(encoding='utf-8'))['metadata']['name']
        for path in sorted(adapters.glob('*.yaml'))
        if path.stem not in {'websocket', 'http_bot', 'lark'}
    ]
    with open(config_path, 'w', encoding='utf-8') as f:
        yaml.safe_dump(config, f, default_flow_style=False)

    plugin_source = runner_e2e_tmpdir / 'agent-runner-qa-package'
    write_qa_runner_plugin(plugin_source)
    shutil.make_archive(
        str(runner_e2e_tmpdir / 'agent-runner-qa'),
        'zip',
        root_dir=plugin_source,
    )
    return config_path


@pytest.fixture(scope='module')
def runner_runtime_process(runner_e2e_tmpdir, runner_runtime_ports):
    with start_plugin_runtime(runner_e2e_tmpdir, runner_runtime_ports) as proc:
        yield proc


@contextmanager
def require_clean_runtime_exit(proc: subprocess.Popen):
    """Let Runtime mark expected EOF and stop its workers before cleaning up its private process group."""

    def stop():
        was_running = proc.poll() is None
        graceful = stop_owned_process(proc, timeout=15, group_grace=5)
        # On Windows Popen.terminate() uses TerminateProcess with exit code 1.
        expected = (0, 1) if os.name == 'nt' else (0,)
        if not was_running or not graceful or proc.returncode not in expected:
            raise RuntimeError(
                f'Plugin Runtime did not exit cleanly: {proc.returncode} (was_running={was_running}, graceful={graceful})'
            )

    try:
        yield proc
    except BaseException as error:
        try:
            stop()
        except Exception as cleanup_error:
            error.add_note(f'Plugin Runtime cleanup also failed: {cleanup_error}')
        raise
    else:
        stop()


@contextmanager
def start_plugin_runtime(runner_e2e_tmpdir, runner_runtime_ports, *, log_prefix='plugin-runtime'):
    """Start the real SDK plugin runtime over WebSocket."""
    control_port, debug_port = runner_runtime_ports
    with (
        (runner_e2e_tmpdir / f'{log_prefix}.stdout.log').open('wb') as stdout,
        (runner_e2e_tmpdir / f'{log_prefix}.stderr.log').open('wb') as stderr,
    ):
        proc = subprocess.Popen(
            [
                sys.executable,
                '-m',
                'langbot_plugin.cli.__init__',
                'rt',
                '--ws-control-port',
                str(control_port),
                '--ws-debug-port',
                str(debug_port),
            ],
            cwd=runner_e2e_tmpdir,
            stdout=stdout,
            stderr=stderr,
            start_new_session=True,
        )
        with require_clean_runtime_exit(proc):
            yield proc


@pytest.fixture(scope='module')
def runner_langbot_process(
    runner_e2e_config_path,
    runner_e2e_port,
    runner_e2e_tmpdir,
    runner_runtime_process,
):
    """Start real LangBot with plugin runtime enabled."""
    project_root = find_project_root()
    proc = LangBotProcess(
        project_root=project_root,
        work_dir=runner_e2e_tmpdir,
        port=runner_e2e_port,
        timeout=360,
        debug=False,
        collect_coverage=False,
        cli_args=['--standalone-runtime'],
    )

    success = proc.start()
    if not success:
        stdout, stderr = proc.get_logs()
        pytest.fail(f'LangBot failed to start with Runner plugin runtime:\nstdout: {stdout}\nstderr: {stderr}')

    yield proc

    proc.stop()


@pytest.fixture
def runner_client(runner_e2e_port, runner_langbot_process):
    """HTTP client for the Runner E2E backend."""
    with httpx.Client(
        base_url=f'http://127.0.0.1:{runner_e2e_port}',
        timeout=90.0,
        trust_env=False,
    ) as client:
        yield client


def init_and_auth(client: httpx.Client) -> str:
    """Initialize the test admin user and return a bearer token."""
    credentials = {'user': 'admin@langbot.test', 'password': 'admin'}
    init_resp = client.post('/api/v1/user/init', json=credentials)
    assert init_resp.status_code == 200
    assert init_resp.json()['code'] in [0, 1]

    auth_resp = client.post('/api/v1/user/auth', json=credentials)
    assert auth_resp.status_code == 200
    payload = auth_resp.json()
    assert payload['code'] == 0
    return payload['data']['token']


def install_plugin(client: httpx.Client, token: str, package_path: Path, runner_id=QA_RUNNER_ID) -> None:
    """Install a local test package and confirm its permissions. Discovery is a separate step."""
    headers = {'Authorization': f'Bearer {token}'}
    with package_path.open('rb') as package_file:
        response = client.post(
            '/api/v1/plugins/install/local',
            headers=headers,
            files={'file': ('agent-runner-qa.zip', package_file, 'application/zip')},
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['code'] == 0, payload
    task_id = payload['data']['task_id']

    deadline = time.time() + 90
    while time.time() < deadline:
        task_response = client.get(f'/api/v1/system/tasks/{task_id}', headers=headers)
        assert task_response.status_code == 200, task_response.text
        task_payload = task_response.json()
        assert task_payload['code'] == 0, task_payload
        task = task_payload['data']
        if task['runtime']['done']:
            assert task['runtime']['exception'] is None, task
            metadata = task['task_context']['metadata']
            if metadata.get('pending_permission_confirmation'):
                # A fresh installation stays disabled until an account confirms it.
                _confirm_qa_plugin_permissions(client, token, runner_id)
                return
            assert metadata['progress_percent'] == 100
            return
        time.sleep(1)
    raise AssertionError(f'Plugin installation task {task_id} did not complete')


def _confirm_qa_plugin_permissions(client: httpx.Client, token: str, runner_id=QA_RUNNER_ID) -> None:
    """Explicitly select all declared permissions, including opt-in catalog operations, for the QA installation."""
    author, name = runner_id.removeprefix('plugin:').split('/')[:2]
    path = f'/api/v1/plugins/{author}/{name}/permissions'
    headers = {'Authorization': f'Bearer {token}'}
    response = client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    state = response.json()['data']
    grants = {
        category: [item['id'] for item in state['permissions'] if item['category'] == category]
        for category in ('workspace_operations', 'capabilities')
    }
    response = client.put(path, headers=headers, json={**grants, 'confirm': True})
    assert response.status_code == 200, response.text
    assert response.json()['code'] == 0, response.text


def wait_for_runner(client: httpx.Client, token: str, timeout: float = 60, runner_id=QA_RUNNER_ID) -> set[str]:
    """Return the latest Runner options, waiting for the requested Runner when needed."""
    deadline = time.time() + timeout
    option_names: set[str] = set()
    while time.time() < deadline:
        response = client.get(
            '/api/v1/pipelines/_/metadata',
            headers={'Authorization': f'Bearer {token}'},
        )
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['code'] == 0, data
        metadata_groups = data['data']['configs']
        ai_metadata = next(group for group in metadata_groups if group.get('name') == 'ai')
        runner_stage = next(stage for stage in ai_metadata['stages'] if stage['name'] == 'runner')
        runner_select = next(item for item in runner_stage['config'] if item['name'] == 'id')
        # Metadata can precede Runtime reconnection after a Core restart.
        option_names = {option['name'] for option in runner_select.get('options', [])}
        if runner_id in option_names:
            break
        time.sleep(1)
    return option_names


def ensure_qa_plugin(client: httpx.Client, token: str, package_path: Path) -> None:
    if QA_RUNNER_ID in wait_for_runner(client, token, timeout=2):
        return
    install_plugin(client, token, package_path)
    # Confirmed installations start asynchronously; callers need the Runner.
    assert QA_RUNNER_ID in wait_for_runner(client, token)


@pytest.fixture
def qa_runner(runner_client, runner_e2e_tmpdir):
    """Return a client and admin token after the packaged QA Runner is visible to Core."""
    token = init_and_auth(runner_client)
    ensure_qa_plugin(runner_client, token, runner_e2e_tmpdir / 'agent-runner-qa.zip')
    return runner_client, token


def create_boundary_pipeline(client, token):
    headers = {'Authorization': f'Bearer {token}'}
    created = client.post(
        '/api/v1/pipelines', headers=headers, json={'name': 'Runner boundary QA', 'description': ''}
    ).json()
    assert created['code'] == 0, created
    pipeline_id = created['data']['uuid']
    config = client.get(f'/api/v1/pipelines/{pipeline_id}', headers=headers).json()['data']['pipeline']['config']
    config['ai']['runner'] = {'id': QA_RUNNER_ID, 'expire-time': 0}
    config['ai']['runner_config'] = {QA_RUNNER_ID: {'prefix': 'e2e echo', 'hidden': {'keep': [None, False, '  raw  ']}}}
    saved = client.put(f'/api/v1/pipelines/{pipeline_id}', headers=headers, json={'config': config}).json()
    assert saved['code'] == 0, saved
    return pipeline_id
