"""Opt-in TCP HTTP → installed Runner → Box → HTTP file delivery acceptance.

Run on Linux with LANGBOT_NETWORK_PLUGIN_E2E=1 and an in-tree SDK installed.
LANGBOT_CORE_NETWORK_BACKEND selects host (default), docker, nsjail, opensandbox or e2b. The latter
uses E2B_API_KEY/API_URL/SANDBOX_URL/TEMPLATE; nsjail uses the existing delegated
LANGBOT_NSJAIL_CGROUP_V1_PARENT. No test client or dispatcher replacement is used.
Set LANGBOT_NETWORK_AGENT_WORKSPACES=1 with docker or opensandbox to also check private Agent
directory isolation across a full Core and Box restart.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import contextlib
import sqlite3
import secrets
import socket
import sys
import subprocess
import tempfile
import textwrap
import threading
import time
import uuid

import httpx
import pytest
import yaml

from langbot.pkg.platform.sources import http_bot_signing as signing
from tests.e2e.utils.qa_runner_plugin import write_qa_runner_plugin
from tests.e2e.utils.runner_runtime import (
    QA_RUNNER_ID,
    ensure_qa_plugin,
    free_port,
    init_and_auth,
    wait_for_runner,
)
from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
from tests.e2e.utils.process_manager import LangBotProcess, find_project_root

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.network_plugin,
    pytest.mark.contract('registered_runner_file_delivery'),
    pytest.mark.skipif(os.environ.get('LANGBOT_NETWORK_PLUGIN_E2E') != '1', reason='explicit full-process acceptance'),
]

_SECRET = 'network-plugin-e2e-only-secret'
_PERMISSIONS = '/api/v1/plugins/e2e/agent-runner-qa/permissions'


@pytest.fixture(scope='module')
def network_process_env():
    with pytest.MonkeyPatch.context() as patch:
        for name in ('LANGBOT_BOX_CONFIG', 'LANGBOT_BOX_INSTANCE_ID', 'LANGBOT_BOX_DATA_DIR'):
            patch.delenv(name, raising=False)
        yield patch


@pytest.fixture(scope='module')
def runner_e2e_tmpdir(network_process_env):
    # A root-mapped jail cannot traverse another UID's private checkout ancestors.
    root = (
        Path(tempfile.gettempdir())
        if os.environ.get('LANGBOT_CORE_NETWORK_BACKEND') == 'nsjail'
        else find_project_root() / '.qa' / 'network-plugin'
    )
    root.mkdir(parents=True, exist_ok=True)
    directory = Path(tempfile.mkdtemp(prefix='full-chain-', dir=root))
    network_process_env.setenv('LANGBOT_PLUGIN_FILE_STORAGE_DIR', str(directory / 'rpc-transfers'))
    yield directory
    if not os.environ.get('LANGBOT_KEEP_RUNNER_E2E'):
        # A Docker guest can leave an empty, private snapshot parent behind.
        # Its owner is root, but the containing durable directory belongs to the test.
        # rmdir also verifies transient snapshots did not survive run cleanup.
        if os.environ.get('LANGBOT_NETWORK_AGENT_WORKSPACES') == '1':
            box_root = directory / (
                'external-box/state' if os.getenv('LANGBOT_TEST_EXTERNAL_BOX') == '1' else 'data/box'
            )
            durable = box_root / 'workspaces/.langbot-durable-workspaces'
            if os.environ.get('LANGBOT_CORE_NETWORK_BACKEND') == 'opensandbox':
                from langbot_plugin.box.opensandbox_workspace import OpenSandboxWorkspace

                for receipt in durable.glob('*.opensandbox'):
                    generation = json.loads(receipt.read_text())['generation']
                    volume = OpenSandboxWorkspace(receipt.with_suffix(''), generation)
                    if volume.snapshots:
                        import logging
                        from langbot_plugin.box.opensandbox_backend import OpenSandboxBackend

                        backend = OpenSandboxBackend(logging.getLogger(__name__))
                        asyncio.run(backend.delete_remote_workspace(volume.snapshots))
                    else:
                        volume.delete()
            for snapshots in durable.glob('*/.langbot-snapshots'):
                snapshots.rmdir()
        # Runtime seals dependency directories; all processes using this owned tree have stopped.
        for root, _dirs, _files in os.walk(directory):
            os.chmod(root, 0o700)
        shutil.rmtree(directory)


def _write_file_runner(plugin_root):
    write_qa_runner_plugin(plugin_root)
    manifest_path = plugin_root / 'manifest.yaml'
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest['spec']['components'] = {'Runner': {'fromDirs': [{'path': 'components/runner/'}]}}
    manifest['spec']['permissions'] = {'capabilities': ['sandbox', 'bot.message.send']}
    manifest_path.write_text(yaml.safe_dump(manifest), encoding='utf-8')
    runner_manifest = plugin_root / 'components/runner/default.yaml'
    definition = yaml.safe_load(runner_manifest.read_text())
    definition['spec']['config'] = [
        {'name': name, 'type': 'string', 'label': {'en_US': name}, 'default': '', 'required': False}
        for name in ('reuse_key', 'image')
    ]
    definition['spec']['capabilities']['multimodal_input'] = True
    runner_manifest.write_text(yaml.safe_dump(definition), encoding='utf-8')
    (plugin_root / 'components/runner/default.py').write_text(
        textwrap.dedent("""\
        import hashlib
        import json
        import shlex
        from langbot_plugin.api.definition.components.runner.runner import Runner
        from langbot_plugin.api.entities.builtin.provider.message import Message
        from langbot_plugin.api.entities.builtin.runner.result import RunnerResult
        from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

        class DefaultRunner(Runner):
            async def run(self, ctx):
                task = ctx.get_scheduled_task()
                if task is not None:
                    (attachment,) = ctx.input.attachments
                    assert attachment.ref and attachment.source == 'artifact' and attachment.name == 'scheduled.bin'
                    assert not (attachment.content or attachment.url or attachment.path)
                    raw = await ctx.read_input_attachment(attachment.ref)
                    assert raw.ref == attachment.ref and raw.size == attachment.size
                    digest = hashlib.sha256(raw.data).hexdigest()
                    key = (await ctx.api.get_box_status()).required_reuse_key
                    assert key and key.startswith('scheduled-')
                    try:
                        await ctx.open_box(ctx.config['reuse_key'])
                    except Exception as error:
                        assert 'own sandbox scope' in str(error), error
                    else:
                        raise AssertionError('File task unexpectedly reused the ordinary chat Box')
                    if task.instruction == 'Reverse bytes with Box':
                        await ctx.open_box(key, {'image': ctx.config['image']} if ctx.config['image'] else {})
                        (imported,) = await ctx.import_box_attachments([attachment.ref])
                        assert imported.id == attachment.ref and imported.size == raw.size
                        check = await ctx.call_tool('exec', {
                            'command': 'sha256sum ' + shlex.quote(imported.path), 'timeout_sec': 10,
                        })
                        assert check['ok'] and check['stdout'].split()[0] == digest, check
                    output = await ctx.register_run_output(
                        'reversed.bin', raw.data[::-1], mime_type='application/octet-stream', upload_id='reversed'
                    )
                    await ctx.register_run_output('private.txt', b'draft', mime_type='text/plain', upload_id='draft')
                    await ctx.commit_run_files([output.id])
                    summary = Message(role='assistant', content='scheduled-summary-' + digest[:16])
                    yield RunnerResult.message_completed(ctx.run_id, summary)
                    yield RunnerResult.run_completed(ctx.run_id)
                    return

                # Attachment rendering appends references after the leading command.
                request, _ = json.JSONDecoder().raw_decode(ctx.input.to_text().lstrip())
                report = {'run_id': ctx.run_id, 'operation': request['operation']}
                try:
                    if request['operation'] == 'persisted':
                        old = request['run_id']
                        record = await self.plugin.plugin_runtime_handler.call_action(
                            PluginToRuntimeAction.RUN_GET,
                            {'run_id': old, 'target_run_id': old}, 15)
                        report['persisted_run'] = record['run_id']
                        report['persisted_status'] = record['status']
                        try:
                            await self.plugin.plugin_runtime_handler.call_action(
                                PluginToRuntimeAction.READ_RUN_FILE,
                                {'run_id': old, 'file_id': request['file_id']}, 15)
                        except Exception as error:
                            report['closed_run_read_denied'] = str(error)
                    elif request['operation'] == 'large-input':
                        attachment = ctx.input.attachments[0]
                        digest = hashlib.sha256()
                        offset = 0
                        while True:
                            part = await ctx.api.read_input_attachment_chunk(attachment.ref, offset, 1024 * 1024)
                            assert 0 < len(part.data) <= 1024 * 1024
                            digest.update(part.data)
                            offset += len(part.data)
                            if part.is_last:
                                break
                        report.update(size=offset, sha256=digest.hexdigest())
                    elif request['operation'] == 'foreign-ledger':
                        try:
                            await ctx.run_get(request['run_id'])
                        except Exception as error:
                            report['denied'] = str(error)
                    else:
                        status = await ctx.api.get_box_status()
                        box = await ctx.open_box(
                            status.required_reuse_key or ctx.config['reuse_key'],
                            {'image': ctx.config['image']} if ctx.config['image'] else {},
                        )
                        report['box_id'] = box.box_id
                        if request['operation'] in ('workspace-write', 'workspace-read'):
                            marker = '/workspace/turn-marker'
                            command = (
                                'printf %s ' + shlex.quote(ctx.run_id) + ' > ' + marker
                                if request['operation'] == 'workspace-write'
                                else 'if test -f ' + marker + '; then cat ' + marker + '; else echo absent; fi'
                            )
                            result = await ctx.call_tool('exec', {'command': command, 'timeout_sec': 10})
                            assert result['ok'], result
                            report['marker'] = result['stdout'].strip()
                        elif request['operation'] == 'foreign-file':
                            try:
                                await ctx.reply_files([request['file_id']])
                            except Exception as error:
                                report['denied'] = str(error)
                            try:
                                await ctx.read_run_file(request['file_id'])
                            except Exception as error:
                                report['read_denied'] = str(error)
                            try:
                                await ctx.commit_run_files([request['file_id']])
                            except Exception as error:
                                report['commit_denied'] = str(error)
                        elif request['operation'] == 'revoked':
                            report['unexpected_sandbox_access'] = True
                        elif request['operation'] == 'exceed-quota':
                            result = await ctx.call_tool('exec', {
                                'command': 'truncate -s 9M /workspace/over-quota',
                                'timeout_sec': 10})
                            report['quota_result'] = result
                        else:
                            # Exercise both first-reader orders through the installed Runner.
                            attachment = ctx.input.attachments[0]
                            whole = await ctx.read_input_attachment(attachment) if request.get('commit') else None
                            imported = await ctx.import_box_attachments()
                            if not request.get('commit'):
                                whole = await ctx.read_input_attachment(attachment)
                            assert whole is not None
                            chunk = await ctx.api.read_input_attachment_chunk(attachment.ref, offset=17, length=65536)
                            assert chunk.data == whole.data[17:17 + 65536]
                            report['runner_sha256'] = hashlib.sha256(whole.data).hexdigest()
                            assert len(imported) == 1, imported
                            source = imported[0]
                            output = '/tmp/network-plugin-' + ctx.run_id + '.bin'
                            text_output = '/tmp/network-plugin-' + ctx.run_id + '.txt'
                            probe = 'Run output 甲乙😀丁'
                            command = ('sha256sum ' + shlex.quote(source.path) +
                                       ' && cp ' + shlex.quote(source.path) + ' ' + shlex.quote(output) +
                                       ' && printf %s ' + shlex.quote(probe) + ' > ' + shlex.quote(text_output))
                            result = await ctx.call_tool('exec', {'command': command, 'timeout_sec': 10})
                            assert result['ok'], result
                            exported = await ctx.export_selected_box_files([output, text_output])
                            assert len(exported) == 2 and not any(item.warning for item in exported), exported
                            binary = next(item for item in exported if item.name.endswith('.bin'))
                            text_file = next(item for item in exported if item.name.endswith('.txt'))
                            first = await ctx.read_run_file(text_file.id, max_chars=4)
                            first = json.loads(first[0]['text'])
                            assert first['truncated'] and first['next_offset'] == 4, first
                            rest = await ctx.read_run_file(text_file.id, offset=first['next_offset'])
                            rest = json.loads(rest[0]['text'])
                            assert first['text'] + rest['text'] == probe and not rest['truncated'], rest
                            check = await ctx.call_tool('exec', {
                                'command': 'test ! -e ' + shlex.quote(output) +
                                           ' && test ! -e ' + shlex.quote(text_output), 'timeout_sec': 5})
                            assert check['ok'], check
                            report.update(file_id=binary.id, artifact_id=binary.artifact_id,
                                          text_artifact_id=text_file.artifact_id, size=source.size,
                                          sha256=result['stdout'].split()[0], read_text=probe)
                            await ctx.reply_files([binary.id])
                            if request.get('commit'):
                                committed = await ctx.commit_run_files([binary.id])
                                assert committed[0].id == binary.id, committed
                                assert committed[0].artifact_id == binary.artifact_id, committed
                                assert committed[0].lifecycle == 'persistent', committed
                                report['committed'] = True
                except Exception as error:
                    report['error'] = str(error)
                await ctx.reply('NETWORK_E2E ' + json.dumps(report))
                yield RunnerResult.run_completed(ctx.run_id, finish_reason='stop')
        """),
        encoding='utf-8',
    )


@pytest.fixture(scope='module')
def runner_e2e_config_path(runner_e2e_tmpdir, runner_e2e_port, runner_runtime_ports, network_process_env):
    directory = runner_e2e_tmpdir
    backend = os.environ.get('LANGBOT_CORE_NETWORK_BACKEND', 'host')
    assert backend in {'host', 'docker', 'nsjail', 'e2b', 'opensandbox'}, 'select one supported backend'
    path = create_minimal_config(directory, port=runner_e2e_port)
    create_test_directories(directory)
    config = yaml.safe_load(path.read_text())
    config['system']['jwt']['secret'] = uuid.uuid4().hex
    config['plugin'].update(
        enable=True, enable_marketplace=False, runtime_ws_url=f'ws://127.0.0.1:{runner_runtime_ports[0]}/control/ws'
    )
    config['box'].update(
        enabled=True,
        backend=backend,
        instance_id='full-network-' + uuid.uuid4().hex,
        limits={'max_sessions': 1, 'max_rpc_file_bytes': 3 * 1024 * 1024},
    )
    config['box']['local'].update(image='')
    if os.getenv('LANGBOT_TEST_EXTERNAL_BOX') == '1':
        assert backend == 'opensandbox'
        config['system']['instance_id'] = str(uuid.uuid4())
        config['box']['runtime'] = {'endpoint': f'http://127.0.0.1:{free_port()}'}
    if backend == 'opensandbox':
        config['box']['local']['profile'] = (
            'offline' if os.getenv('LANGBOT_TEST_OPENSANDBOX_OFFLINE') == '1' else 'default'
        )
        config['box']['opensandbox'] = {'allow_writable_rootfs': True}
    if os.environ.get('LANGBOT_NETWORK_AGENT_WORKSPACES') == '1':
        assert backend in {'docker', 'opensandbox'}
        if backend == 'opensandbox':
            config['box']['workspace_storage'] = {'provider': 'opensandbox'}
        config['box']['agent_workspaces'] = {'enabled': True}
    if backend == 'nsjail':
        parent = os.environ.get('LANGBOT_NSJAIL_CGROUP_V1_PARENT')
        assert parent, 'nsjail requires the existing delegated cgroup parent'
        config['box']['nsjail'] = {'cgroup_v1_parent': parent}
    elif backend == 'e2b':
        from langbot_plugin.box.models import E2BConnectionConfig

        connection = E2BConnectionConfig(
            api_key=os.environ['E2B_API_KEY'],
            api_url=os.environ['E2B_API_URL'],
            sandbox_url=os.environ['E2B_SANDBOX_URL'],
            template=os.environ.get('E2B_TEMPLATE') or 'base',
        )
        config['box']['e2b'] = connection.model_dump()
        for name in ('E2B_API_KEY', 'E2B_API_URL', 'E2B_SANDBOX_URL', 'E2B_DOMAIN', 'E2B_TEMPLATE'):
            network_process_env.delenv(name, raising=False)
    adapters = find_project_root() / 'src/langbot/pkg/platform/sources'
    config['system']['disabled_adapters'] = [
        yaml.safe_load(item.read_text())['metadata']['name']
        for item in sorted(adapters.glob('*.yaml'))
        if item.stem not in {'http_bot', 'websocket'}
    ]
    path.write_text(yaml.safe_dump(config), encoding='utf-8')
    plugin_source = directory / 'agent-runner-qa-package'
    _write_file_runner(plugin_source)
    shutil.make_archive(str(directory / 'agent-runner-qa'), 'zip', root_dir=plugin_source)
    return path


def _provider_presence(info, expected, config):
    if info['backend_name'] == 'nsjail':
        assert Path(info['backend_session_id']).exists() == expected, info['session_id']
    elif info['backend_name'] == 'opensandbox':
        from urllib.parse import urlsplit

        from opensandbox import SandboxManager
        from opensandbox.config import ConnectionConfig
        from opensandbox.exceptions.sandbox import SandboxApiException

        async def check_opensandbox():
            url = urlsplit(os.environ['LANGBOT_OPENSANDBOX_URL'])
            config = ConnectionConfig(
                domain=url.netloc,
                protocol=url.scheme,
                disable_metrics=True,
                api_key=Path(os.environ['LANGBOT_OPENSANDBOX_API_KEY_FILE']).read_text().strip(),
            )
            async with await SandboxManager.create(connection_config=config) as manager:
                try:
                    remote = await manager.get_sandbox_info(info['backend_session_id'])
                except SandboxApiException as exc:
                    assert not expected and exc.status_code == 404
                else:
                    assert (remote.status.state == 'Running') == expected

        asyncio.run(check_opensandbox())
    elif info['backend_name'] == 'e2b':
        from e2b import AsyncSandbox
        from e2b.sandbox.sandbox_api import SandboxQuery, SandboxState

        async def check():
            pager = AsyncSandbox.list(
                query=SandboxQuery(state=[SandboxState.RUNNING, SandboxState.PAUSED]),
                limit=100,
                request_timeout=5,
                **{key: value for key, value in config.items() if key != 'template'},
            )
            found = False
            for _ in range(3):
                items = await pager.next_items()
                found |= any(item.sandbox_id == info['backend_session_id'] for item in items)
                if not pager.has_next:
                    break
            assert not pager.has_next, 'Exact provider presence exceeded its bounded listing budget'
            assert found == expected, f'Exact sandbox presence differs: {info["backend_session_id"]}'

        asyncio.run(check())


@pytest.fixture(scope='module')
def runner_langbot_process(runner_e2e_config_path, runner_e2e_port, runner_e2e_tmpdir, runner_runtime_process):
    config = yaml.safe_load(runner_e2e_config_path.read_text())
    box_config = config['box']
    external = os.getenv('LANGBOT_TEST_EXTERNAL_BOX') == '1'
    overrides = {}
    if external:
        overrides = {key: '' for key in os.environ if key.startswith('LANGBOT_OPENSANDBOX_')}
        overrides['LANGBOT_BOX_CONTROL_TOKEN'] = secrets.token_urlsafe(48)

    class GracefulCore(LangBotProcess):
        token = None
        worker = None

        def start(self):
            if external:
                from urllib.parse import urlsplit

                root = runner_e2e_tmpdir / 'external-box'
                root.mkdir(exist_ok=True)
                port = urlsplit(box_config['runtime']['endpoint']).port
                env = {
                    **os.environ,
                    'LANGBOT_BOX_CONTROL_TOKEN': overrides['LANGBOT_BOX_CONTROL_TOKEN'],
                    'LANGBOT_BOX_TRUSTED_INSTANCE_UUID': config['system']['instance_id'],
                    'LANGBOT_PLUGIN_FILE_STORAGE_DIR': str(root / 'transfers'),
                    'LANGBOT_BOX_CONFIG': json.dumps({'backend': 'opensandbox'}),
                }
                with (root / 'worker.log').open('ab') as log:
                    self.worker = subprocess.Popen(
                        [
                            sys.executable,
                            '-m',
                            'langbot_plugin.cli.__init__',
                            'box',
                            '--host',
                            '127.0.0.1',
                            '--ws-control-port',
                            str(port),
                            '--instance-id',
                            box_config['instance_id'],
                            '--data-dir',
                            str(root / 'state'),
                        ],
                        cwd=root,
                        env=env,
                        stdout=log,
                        stderr=subprocess.STDOUT,
                    )
                deadline = time.monotonic() + 30
                while True:
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=1):
                            break
                    except OSError:
                        assert self.worker.poll() is None and time.monotonic() < deadline
                        time.sleep(0.1)
            return super().start()

        def stop(self):
            try:
                self.stop_core()
            finally:
                if self.worker is not None and self.worker.poll() is None:
                    self.worker.terminate()
                    try:
                        self.worker.wait(timeout=20)
                    except subprocess.TimeoutExpired:
                        self.worker.kill()
                        self.worker.wait()
                        raise

        def stop_core(self):
            leader = self.process
            if leader is None:
                return
            sessions = []
            try:
                assert leader.poll() is None, f'Core exited before shutdown checks: {leader.returncode}'
                if self.token:
                    with httpx.Client(base_url=f'http://127.0.0.1:{self.port}', trust_env=False, timeout=15) as client:
                        sessions = _data(
                            client.get('/api/v1/box/sessions', headers={'Authorization': f'Bearer {self.token}'})
                        )
                    assert len(sessions) <= box_config['limits']['max_sessions'], sessions
                    for info in sessions:
                        _provider_presence(info, True, self.e2b_config)
                assert leader.poll() is None, f'Core exited during shutdown checks: {leader.returncode}'
            finally:
                graceful = super().stop(timeout=30)
            assert graceful, 'Core did not complete graceful shutdown in 30 seconds'
            assert leader.returncode == 0, f'Core failed during shutdown: {leader.returncode}'
            for info in sessions:
                _provider_presence(info, False, self.e2b_config)
            print(json.dumps({'event': 'core_stopped', 'sessions_removed': len(sessions)}), flush=True)

    proc = GracefulCore(
        find_project_root(),
        runner_e2e_tmpdir,
        port=runner_e2e_port,
        timeout=360,
        collect_coverage=False,
        cli_args=['--standalone-runtime', '--standalone-box'] if external else ['--standalone-runtime'],
        env_overrides=overrides,
    )
    proc.e2b_config = box_config['e2b']
    try:
        assert proc.start(), proc.get_logs()
        yield proc
    finally:
        proc.stop()


@pytest.fixture
def file_source():
    content = os.urandom(2 * 1024 * 1024)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path not in ('/input.bin', '/large/input.bin'):
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            copies = 6 if self.path == '/large/input.bin' else 1
            self.send_header('Content-Length', str(len(content) * copies))
            self.end_headers()
            for _ in range(copies):
                self.wfile.write(content)

        def do_POST(self):
            self.send_error(500, 'sync delivery must not use callback')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', content, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def _data(response):
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload['code'] == 0, payload
    return payload['data']


def _turn(client, bot_id, request, *, url=None, session='file-owner'):
    components = [{'type': 'Plain', 'text': json.dumps(request)}]
    if url:
        components.append({'type': 'File', 'name': 'input.bin', 'url': url + '/input.bin'})
    body = json.dumps({'session_id': session, 'session_type': 'person', 'message': components}).encode()
    timestamp, signature = signing.sign(_SECRET, body)
    result = _data(
        client.post(
            f'/bots/{bot_id}/sync',
            content=body,
            headers={
                'Content-Type': 'application/json',
                signing.HEADER_TIMESTAMP: timestamp,
                signing.HEADER_SIGNATURE: signature,
            },
            timeout=180,
        )
    )
    reports = [
        item['text'].removeprefix('NETWORK_E2E ')
        for item in result['message']
        if item['type'] == 'Plain' and item.get('text', '').startswith('NETWORK_E2E ')
    ]
    assert len(reports) == 1, result
    report = json.loads(reports[0])
    print(json.dumps({'event': 'network_plugin_turn', **report}), flush=True)
    return report, [item for item in result['message'] if item['type'] == 'File']


def _read_installation(db_path):
    with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as db:
        row = db.execute(
            'SELECT installation_uuid, artifact_digest, runtime_revision, enabled, '
            'permission_grants, permission_snapshot, workspace_uuid FROM plugin_settings '
            'WHERE plugin_author=? AND plugin_name=?',
            ('e2e', 'agent-runner-qa'),
        ).fetchone()
    assert row and row[3] and len(row[1]) == 64, row
    assert set(json.loads(row[4])['capabilities']) == {'sandbox', 'bot.message.send'}, row
    assert set(json.loads(row[5])['capabilities']) == {'sandbox', 'bot.message.send'}, row
    return row


def _completed_snapshot(db_path, run_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as db:
            row = db.execute(
                'SELECT status, runner_id, authorization_json FROM agent_run WHERE run_id=?', (run_id,)
            ).fetchone()
        if row and row[0] == 'completed':
            assert row[1] == QA_RUNNER_ID, row
            return json.loads(row[2])
        time.sleep(0.1)
    raise AssertionError(f'Run did not persist as completed: {run_id}: {row}')


def _assert_scheduled_file_handoff(client, headers, agent_id, db_path, backend):
    from tests.e2e.test_scheduled_tasks_e2e import INTERVAL, SCHEDULES, _terminal_run

    body = os.urandom(4096)
    upload = {'file': ('scheduled.bin', body, 'application/octet-stream')}
    source = _data(client.post('/api/v1/artifacts', headers=headers, files=upload))['id']
    source_url = f'/api/v1/artifacts/{source}'
    # Avoid allocating an extra sandbox in the independent cloud backend jobs.
    check_box = backend in {'host', 'docker'}
    instruction = 'Reverse bytes with Box' if check_box else 'Reverse bytes'
    action = {'type': 'agent', 'agent_uuid': agent_id, 'prompt_template': instruction, 'artifact_ids': [source]}
    spec = {**INTERVAL, 'name': 'Isolated file task', 'action_spec': action}
    task = _data(client.post(SCHEDULES, headers=headers, json=spec))['uuid']
    path = f'{SCHEDULES}/{task}'
    assert client.delete(source_url, headers=headers).status_code == 409
    run_id = _data(client.post(path + '/trigger', headers=headers))['uuid']
    run = _terminal_run(client, headers, task, run_id)
    assert run['status'] == 'completed' and run['agent_run_id'], run
    assert _completed_snapshot(db_path, run['agent_run_id'])['available_apis']['input_attachments']
    if check_box:
        assert _data(client.get('/api/v1/box/sessions', headers=headers)) == []
    with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as db:
        assert not db.execute(
            "SELECT 1 FROM artifact_references WHERE artifact_id=? AND holder_type='run_input'", (source,)
        ).fetchone()

    # Workspace-level run visibility alone does not grant access to published outputs.
    (output,) = run['output_artifact_ids']
    output_url = f'/api/v1/artifacts/{output}'
    key_spec = {'name': 'schedule-reader', 'scopes': ['workspace.view', 'resource.view']}
    key = _data(client.post('/api/v1/apikeys', headers=headers, json=key_spec))['key']
    reader = {'X-API-Key': key['key']}
    try:
        history = _data(client.get(path + '/runs', headers=reader))['runs']
        assert len(history) == 1 and history[0]['uuid'] == run_id
        assert not history[0].get('output_artifact_ids')
        marker = 'scheduled-summary-' + hashlib.sha256(body).hexdigest()[:16]
        assert marker not in json.dumps(history)
        # The same visibility boundary applies to generic Agent history and trace details.
        trace = f'/api/v1/agents/{agent_id}/runs'
        page = _data(client.get(trace, headers=reader))
        detail = client.get(f'{trace}/{run["agent_run_id"]}/events', headers=reader)
        assert marker not in detail.text
        assert detail.status_code == 400 and 'Processor run not found' in detail.text
        assert all(item['run_id'] != run['agent_run_id'] for item in page['items'])
        assert client.get(output_url + '/content', headers=reader).status_code == 404
    finally:
        assert client.delete(f'/api/v1/apikeys/{key["id"]}', headers=headers).status_code == 200

    assert client.delete(source_url, headers=headers).status_code == 409
    _data(client.post(path + '/archive', headers=headers))
    assert _data(client.delete(source_url, headers=headers))['deleted']
    assert _data(client.delete(path, headers=headers))['deleted']
    # Only the explicitly committed asset survives independently of the task.
    result = client.get(output_url + '/content', headers=headers)
    assert result.status_code == 200 and result.content == body[::-1]
    _data(client.post(output_url + '/release', headers=headers))
    assert _data(client.delete(output_url, headers=headers))['deleted']


def test_registered_runner_persistent_grants_and_tcp_file_delivery(
    runner_client,
    runner_langbot_process,
    runner_e2e_tmpdir,
    file_source,
):
    client = runner_client
    token = init_and_auth(client)
    runner_langbot_process.token = token
    headers = {'Authorization': f'Bearer {token}'}
    ensure_qa_plugin(client, token, runner_e2e_tmpdir / 'agent-runner-qa.zip')
    db_path = runner_e2e_tmpdir / 'data/langbot.db'
    before = _read_installation(db_path)
    source_url, content, source_requests = file_source
    backend = os.environ.get('LANGBOT_CORE_NETWORK_BACKEND', 'host')
    image = runner_langbot_process.e2b_config['template'] if backend == 'e2b' else ''
    if backend == 'docker':
        image = 'python:3.12-alpine'
    if backend != 'host':
        selection = {'backend': backend, 'limits': {'timeout_sec': 10, 'idle_ttl_sec': 60, 'max_sessions': 1}}
        if backend == 'e2b':
            selection['e2b'] = runner_langbot_process.e2b_config
            selection['limits']['workspace_quota_mb'] = 8
        elif backend == 'opensandbox':
            checked = _data(
                client.post('/api/v1/workspaces/current/sandbox/test', headers=headers, json={'backend': backend})
            )
            item = next(option for option in checked['backends'] if option['name'] == backend)
            assert item['probe']['ok'] and item['probe']['duration_ms'] > 0, item
            assert not _data(client.get('/api/v1/box/sessions', headers=headers))
            selection['limits'].update(cpus=0.5, memory_mb=256, workspace_quota_mb=8)
            rejected = client.put(
                '/api/v1/workspaces/current/sandbox',
                headers=headers,
                json={'backend': backend, 'limits': {'pids_limit': 32}},
            )
            assert rejected.status_code == 400 and 'pids_limit' in rejected.text
        else:
            selection['limits'].update(cpus=0.25, memory_mb=128, pids_limit=32)
        saved = _data(client.put('/api/v1/workspaces/current/sandbox', headers=headers, json=selection))
        assert saved['effective_backend'] == backend
    agent_id = _data(
        client.post(
            '/api/v1/agents',
            headers=headers,
            json={
                'kind': 'agent',
                'name': 'Full Runtime File Runner',
                'supported_event_patterns': ['message.*'],
                'config': {
                    'runner': {'id': QA_RUNNER_ID},
                    'runner_config': {QA_RUNNER_ID: {'reuse_key': uuid.uuid4().hex, 'image': image}},
                    'allowed_tools': ['exec'],
                    'allowed_platform_tools': ['event_reply'],
                },
            },
        )
    )['uuid']
    _data(
        client.put(
            f'/api/v1/artifacts/producers/agent/{agent_id}/publication',
            headers=headers,
            json={'enabled': True},
        )
    )
    _assert_scheduled_file_handoff(client, headers, agent_id, db_path, backend)
    bot_id = _data(
        client.post(
            '/api/v1/platform/bots',
            headers=headers,
            json={
                'name': 'Full Runtime HTTP Files',
                'adapter': 'http_bot',
                'enable': True,
                'adapter_config': {
                    'inbound_secret': _SECRET,
                    'callback_url': source_url + '/unexpected-callback',
                    'signature_required': True,
                    'callback_timeout': 40,
                    'callback_max_retries': 0,
                },
                'event_bindings': [
                    {
                        'event_pattern': 'message.received',
                        'target_type': 'agent',
                        'target_uuid': agent_id,
                        'filters': [],
                        'priority': 0,
                        'enabled': True,
                    }
                ],
            },
        )
    )['uuid']

    def roundtrip(*, commit=False):
        requests_before = len(source_requests)
        report, files = _turn(client, bot_id, {'operation': 'roundtrip', 'commit': commit}, url=source_url)
        assert 'error' not in report, report
        assert source_requests[requests_before:] == ['/input.bin']
        assert report['size'] == len(content)
        assert report['sha256'] == report['runner_sha256'] == hashlib.sha256(content).hexdigest()
        assert report['read_text'] == 'Run output 甲乙😀丁'
        assert report['artifact_id'].startswith('art_') and report['text_artifact_id'].startswith('art_')
        metadata = client.get('/api/v1/artifacts/' + report['artifact_id'], headers=headers)
        assert metadata.status_code == (200 if commit else 404), metadata.text
        if commit:
            downloaded = client.get('/api/v1/artifacts/' + report['artifact_id'] + '/content', headers=headers)
            assert downloaded.status_code == 200, downloaded.text
            assert downloaded.content == content
        assert len(files) == 1, files
        assert base64.b64decode(files[0]['base64'].split(';base64,')[-1], validate=True) == content
        snapshot = _completed_snapshot(db_path, report['run_id'])
        assert snapshot['plugin_identity'] == 'e2e/agent-runner-qa'
        assert snapshot['runner_id'] == QA_RUNNER_ID
        assert snapshot['processor_id'] == agent_id and snapshot['bot_id'] == bot_id
        assert snapshot['workspace_id'] == before[6]
        assert snapshot['available_apis']['run_get']
        names = {item['tool_name'] for item in snapshot['resources']['tools']}
        assert {'exec', 'event_reply'} <= names, snapshot['resources']
        return report

    # Larger than the whole-read ceiling. A real installed Runner must see one
    # immutable HTTP download over many independently authorized chunk requests.
    large, files = _turn(client, bot_id, {'operation': 'large-input'}, url=source_url + '/large')
    assert 'error' not in large and not files, large
    assert large['size'] == 6 * len(content)
    assert large['sha256'] == hashlib.sha256(content * 6).hexdigest()

    first = roundtrip(commit=True)
    assert first['committed']
    denied, files = _turn(client, bot_id, {'operation': 'foreign-file', 'file_id': first['file_id']})
    assert denied.get('denied') and 'error' not in denied and not files, denied
    assert denied.get('read_denied') and denied.get('commit_denied'), denied
    assert denied['run_id'] != first['run_id']
    foreign, files = _turn(
        client, bot_id, {'operation': 'foreign-ledger', 'run_id': first['run_id']}, session='foreign-conversation'
    )
    assert foreign.get('denied') and not files and 'error' not in foreign, foreign

    workspace = None
    if os.environ.get('LANGBOT_NETWORK_AGENT_WORKSPACES') == '1':
        workspace, files = _turn(client, bot_id, {'operation': 'workspace-write'})
        assert not files and 'error' not in workspace, workspace
        assert workspace['box_id'].startswith('agent-') and workspace['box_id'] == first['box_id'], workspace

    runner_langbot_process.stop()
    for name in ('langbot.stdout.log', 'langbot.stderr.log'):
        shutil.copyfile(runner_e2e_tmpdir / name, runner_e2e_tmpdir / ('before-restart-' + name))
    assert runner_langbot_process.start(), runner_langbot_process.get_logs()
    assert QA_RUNNER_ID in wait_for_runner(client, token)
    assert _read_installation(db_path) == before
    if workspace:
        # Both private conversations use the very same Runner reuse key.
        other, files = _turn(client, bot_id, {'operation': 'workspace-read'}, session='foreign-conversation')
        assert not files and other.get('marker') == 'absent', other
        assert other['box_id'] != workspace['box_id']
        restored, files = _turn(client, bot_id, {'operation': 'workspace-read'})
        assert not files and restored.get('marker') == workspace['run_id'], restored
        assert restored['box_id'] == workspace['box_id']
    persisted, files = _turn(
        client, bot_id, {'operation': 'persisted', 'run_id': first['run_id'], 'file_id': first['file_id']}
    )
    assert persisted.get('persisted_run') == first['run_id'], persisted
    assert persisted.get('persisted_status') == 'completed' and not files, persisted
    assert persisted.get('closed_run_read_denied'), persisted
    with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as db:
        row = db.execute(
            'SELECT owner_type, owner_id, expires_at, deleted_at, manager_type, manager_id FROM artifacts WHERE id=?',
            (first['artifact_id'],),
        ).fetchone()
        assert row[:4] == ('run_output', first['run_id'], None, None), row
        assert row[4] == 'account' and row[5], row
        assert db.execute(
            'SELECT holder_type, holder_id FROM artifact_references WHERE artifact_id=?',
            (first['artifact_id'],),
        ).fetchone() == ('principal', f'{row[4]}:{row[5]}')
    artifact_url = '/api/v1/artifacts/' + first['artifact_id']
    downloaded = client.get(artifact_url + '/content', headers=headers)
    assert downloaded.status_code == 200 and downloaded.content == content
    assert client.delete(artifact_url, headers=headers).status_code == 409
    released = _data(client.post(artifact_url + '/release', headers=headers))
    assert released['lifecycle'] == 'temporary' and released['expires_at']
    assert _data(client.post(artifact_url + '/release', headers=headers))['expires_at'] == released['expires_at']
    _data(client.delete(artifact_url, headers=headers))
    assert client.get(artifact_url, headers=headers).status_code == 404
    roundtrip()
    assert source_requests == ['/large/input.bin', '/input.bin', '/input.bin'], source_requests

    if workspace and backend == 'opensandbox':
        assert not _data(client.get('/api/v1/box/sessions', headers=headers))
    elif backend in {'e2b', 'opensandbox'}:
        sessions = _data(client.get('/api/v1/box/sessions', headers=headers))
        assert len(sessions) == 1
        _provider_presence(sessions[0], True, runner_langbot_process.e2b_config)
        quota, files = _turn(client, bot_id, {'operation': 'exceed-quota'})
        result = quota.get('quota_result') or {}
        assert 'workspace quota exceeded' in (quota.get('error') or result.get('error', '')), quota
        assert not files and not result.get('ok'), quota
        assert quota['box_id'] == sessions[0]['session_id']
        _provider_presence(sessions[0], False, runner_langbot_process.e2b_config)

    _data(
        client.put(
            _PERMISSIONS,
            headers=headers,
            json={
                'workspace_operations': [],
                'capabilities': ['bot.message.send'],
                'confirm': False,
            },
        )
    )
    revoked, files = _turn(client, bot_id, {'operation': 'revoked'})
    assert revoked.get('error') and 'unexpected_sandbox_access' not in revoked and not files, revoked
    assert any(word in revoked['error'].lower() for word in ('permission', 'capability', 'sandbox', 'denied')), revoked
    with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as db:
        grants = db.execute(
            'SELECT permission_grants FROM plugin_settings WHERE installation_uuid=?', (before[0],)
        ).fetchone()
    assert json.loads(grants[0])['capabilities'] == ['bot.message.send']
