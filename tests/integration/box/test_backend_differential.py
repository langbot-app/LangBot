"""Compare Box backends with one independent oracle for each shared operation."""

from __future__ import annotations

import ast
from contextlib import AsyncExitStack
import logging
import os
from pathlib import Path
import shlex
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

import pytest

from langbot_plugin.box.backend import DockerBackend
from langbot_plugin.box.e2b_backend import E2BSandboxBackend
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.host_backend import HostProcessBackend
from langbot_plugin.box.models import BoxExecutionStatus, BoxSpec, E2BConnectionConfig
from langbot_plugin.box.nsjail_backend import NsjailBackend
from langbot_plugin.box.runtime import BoxRuntime
from langbot_plugin.box.tenancy import namespace_session_id
from langbot_plugin.entities.io.context import ActionContext
from sdk.tests.helpers.fake_e2b import FakeE2B

_LOG = logging.getLogger(__name__)
_CTX = ActionContext(instance_uuid='differential', workspace_uuid='test', placement_generation=1)
_SID = namespace_session_id(_CTX, 'matrix')
_IMAGE = 'python:3.12-alpine'
_LOCAL = ('host', 'docker', 'nsjail') if os.environ.get('LANGBOT_TEST_NSJAIL') == '1' else ('host', 'docker')
_INPUTS = {'binary': bytes(range(256)) + b'\0\xff', 'text': '你好，Box\n第二行\n'.encode()}
_INBOX = '/workspace/inbox/run'


class _OfflineDocker(DockerBackend):
    """Apply the no-pull policy at the CLI boundary, including on a cache miss."""

    async def _run_command(self, args, *positional, **kwargs):
        if args[:2] == [self.command, 'run']:
            args = [*args[:2], '--pull=never', *args[2:]]
        return await super()._run_command(args, *positional, **kwargs)

    async def containers(self):
        result = await self._run_command(
            ['docker', 'ps', '-aq', '--filter', f'label=langbot.box.instance_id={self.instance_id}'],
            timeout_sec=10,
            check=True,
        )
        return result.stdout.split()


class _Guest:
    """Fake only envd file staging. The E2B SDK still talks HTTP to FakeE2B."""

    def __init__(self):
        self.data = {}
        self.files = self.commands = self

    async def write(self, path, content, **kwargs):
        self.data[path] = content

    async def read(self, path, **kwargs):
        async def chunks():
            yield self.data[path][:1]
            yield self.data[path][1:]

        return chunks()

    async def run(self, command, **kwargs):
        argv = shlex.split(command)
        if argv[:2] == ['python3', '-c']:
            # Model the two file copies in the generated staging script without
            # executing guest code or changing privileges in the test process.
            statements = ast.parse(argv[2]).body
            (source,) = (
                node.value
                for node in statements
                if isinstance(node, ast.Assign)
                and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Name)
                and node.value.func.id == 'read_workspace_file'
            )
            target = statements[-1].value
            assert target.func.id == 'write_workspace_file'

            def path(call):
                return '/'.join(ast.literal_eval(arg) for arg in call.args[:2])

            self.data[path(target)] = self.data[path(source)]
        elif argv[:3] == ['rm', '-rf', '--']:
            self.data.pop(argv[3] + '/payload', None)
        else:
            assert argv[:3] == ['mkdir', '-m', '0700']
        return SimpleNamespace(exit_code=0)


@pytest.fixture
async def box(request, tmp_path, monkeypatch):
    monkeypatch.delenv('LANGBOT_BOX_CONFIG', raising=False)
    async with AsyncExitStack() as stack:
        root = Path(stack.enter_context(TemporaryDirectory(dir=tmp_path)))
        provider = None
        if request.param == 'host':
            backend = HostProcessBackend(_LOG)
        elif request.param == 'docker':
            backend = _OfflineDocker(_LOG)
        elif request.param == 'nsjail':
            backend = NsjailBackend(_LOG, base_dir=str(root))
            if not await backend.is_available() or not await backend.probe_available():
                pytest.skip(f'nsjail unavailable: {backend.unavailable_reason()}')
        else:
            assert request.param == 'fake_e2b'
            monkeypatch.delenv('E2B_DEBUG', raising=False)
            monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
            provider = FakeE2B()
            options = await stack.enter_async_context(provider.serve())
            backend = E2BSandboxBackend(_LOG, connection_config=E2BConnectionConfig(**options))
            guest = _Guest()
            connect = backend._connect_session

            async def connect_guest(session, **kwargs):
                sandbox = await connect(session, **kwargs)
                assert sandbox.sandbox_id == session.backend_session_id
                return guest

            monkeypatch.setattr(backend, '_connect_session', connect_guest)

        instance = uuid4().hex
        runtime = BoxRuntime(_LOG, backends=[backend], instance_id=instance, data_dir=root)
        runtime.init({'backend': backend.name, 'limits': {'max_sessions': 1}})
        spec = BoxSpec(session_id=_SID, backend=backend.name, image=_IMAGE)
        try:
            await runtime.initialize()
            session = await runtime.create_session(spec, _CTX)
            assert session['backend_name'] == backend.name
            bound = spec.model_copy(update={'expected_session_generation': session['session_generation']})
            yield runtime, bound
            if provider is not None:
                # Verify delete_session itself, before shutdown can mask a leak.
                (row,) = provider.rows.values()
                assert row.state == 'stopped'
                assert ('DELETE', f'/sandboxes/{row.sandbox_id}') in provider.calls
                assert not any(path.startswith('/tmp/') for path in guest.data)
            elif isinstance(backend, _OfflineDocker):
                assert await backend.containers() == []
        finally:
            try:
                await runtime.shutdown()
            finally:
                if isinstance(backend, _OfflineDocker):
                    leftovers = await backend.containers()
                    if leftovers:
                        await backend.cleanup_orphaned_containers(instance)
                        assert await backend.containers() == []
                        pytest.fail(f'Runtime left Docker containers behind: {leftovers}')


async def _expect(runtime, bound, cmd, stdout='', stderr='', code=0, **options):
    result = await runtime.execute(bound.model_copy(update={'cmd': cmd, **options}), _CTX)
    assert result.backend_name == bound.backend
    assert (result.status, result.exit_code, result.stdout, result.stderr) == (
        BoxExecutionStatus.COMPLETED,
        code,
        stdout,
        stderr,
    )


@pytest.mark.parametrize('box', (*_LOCAL, 'fake_e2b'), indirect=True)
async def test_files_and_lifecycle(box):
    runtime, bound = box
    generation = {'expected_session_generation': bound.expected_session_generation}
    for name, data in _INPUTS.items():
        await runtime.upload_file(_SID, f'{_INBOX}/{name}', data, _CTX, **generation)
    for name, data in _INPUTS.items():
        assert await runtime.download_file(_SID, f'{_INBOX}/{name}', _CTX, **generation) == data

    for path in ('/etc/passwd', '/workspace/../../escape', '/workspace/bad\x00name'):
        with pytest.raises(BoxValidationError):
            await runtime.download_file(_SID, path, _CTX, **generation)
        with pytest.raises(BoxValidationError):
            await runtime.upload_file(_SID, path, b'rejected', _CTX, **generation)

    if bound.backend != 'e2b':
        await _expect(runtime, bound, 'echo hello', 'hello')
        await _expect(
            runtime,
            bound,
            'echo one; echo err >&2; echo two; echo end >&2; exit 42',
            'one\ntwo',
            'err\nend',
            42,
        )
        await _expect(
            runtime,
            bound,
            'echo "$BOX_VALUE"; echo "${PWD##*/}"; mkdir -p /workspace/outbox/run && '
            'cat text binary > /workspace/outbox/run/combined',
            'with spaces\nrun',
            workdir=_INBOX,
            env={'BOX_VALUE': 'with spaces'},
        )
        output = await runtime.download_file(_SID, '/workspace/outbox/run/combined', _CTX, **generation)
        assert output == _INPUTS['text'] + _INPUTS['binary']

    await runtime.delete_session(_SID)
    assert runtime.get_sessions() == []
    assert (await runtime.get_capacity(_CTX))['remaining'] == 1
    with pytest.raises(BoxSessionNotFoundError):
        await runtime.download_file(_SID, f'{_INBOX}/text', _CTX, **generation)


@pytest.mark.parametrize('box', _LOCAL, indirect=True)
async def test_timeout_retires_generation_and_releases_slot(box):
    runtime, bound = box
    result = await runtime.execute(bound.model_copy(update={'cmd': 'sleep 10', 'timeout_sec': 1}), _CTX)
    assert result.status == BoxExecutionStatus.TIMED_OUT
    # BoxSessionRetiredByTimeoutError is a subclass of BoxSessionNotFoundError.
    with pytest.raises(BoxSessionNotFoundError):
        await runtime.execute(bound.model_copy(update={'cmd': 'echo stale'}), _CTX)
    assert runtime.get_sessions() == []
    assert await runtime.get_capacity(_CTX) == {'limit': 1, 'used': 0, 'remaining': 1}
    fresh = await runtime.create_session(bound.model_copy(update={'expected_session_generation': None}), _CTX)
    assert fresh['session_generation'] != bound.expected_session_generation
    replacement = bound.model_copy(update={'expected_session_generation': fresh['session_generation']})
    await _expect(runtime, replacement, 'echo fresh', 'fresh')
    await runtime.delete_session(_SID)
    assert runtime.get_sessions() == []
