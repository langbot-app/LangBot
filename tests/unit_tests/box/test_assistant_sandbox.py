"""The assistant's sandbox: who may use it, when, and what happens to it."""

import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.box.errors import BoxValidationError

from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.box.binding import BoxContext
from langbot.pkg.box import assistant as module
from langbot.pkg.box.assistant import AssistantSandbox, SandboxUnavailable, Settings
from langbot.pkg.box.runner import RunnerBoxService


def context(workspace='workspace-a'):
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
        workspace=WorkspaceContext(workspace, 'member', 'owner', frozenset()),
    )


SESSION = {
    'session_id': 'assistant-backend-docker',
    'durable_workspace': 'assistant',
    'backend_name': 'docker',
    'workspace_quota_mb': 2048,
    'session_generation': 'g1',
    'image': 'image',
    'network': 'on',
}


@pytest.fixture
def box(monkeypatch):
    stored = {}

    async def read(_uow, workspace, key):
        return stored.get((workspace, key))

    async def store(_uow, workspace, key, value, **_):
        stored[workspace, key] = value

    monkeypatch.setattr(module, 'get_workspace_metadata', read)
    monkeypatch.setattr(module, 'upsert_workspace_metadata', store)

    @contextlib.asynccontextmanager
    async def uow(_):
        yield None

    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_uow=uow),
        logger=SimpleNamespace(warning=lambda *_: None),
        tool_mgr=SimpleNamespace(native_tool_loader=SimpleNamespace(invoke_tool=AsyncMock(return_value={'ok': True}))),
        artifact_service=SimpleNamespace(create=AsyncMock(side_effect=lambda *a: {'id': f'art-{a[1]}'})),
    )
    service = SimpleNamespace(
        ap=ap,
        enabled=True,
        managed_admission_required=False,
        file_transfer_mode='network',
        workspace_quota_mb=None,
        workspace_limit_caps=lambda: {'workspace_quota_mb': 10240},
        get_status=AsyncMock(
            return_value={
                'available': True,
                'backend': {'name': 'docker', 'available': True},
                'features': ['durable_workspace'],
            }
        ),
        require_workspace_sandbox=AsyncMock(side_effect=lambda c: c),
        resolve_workspace_selection=AsyncMock(return_value={'backend': 'docker', 'e2b': {}, 'limits': {}}),
        create_session=AsyncMock(return_value=dict(SESSION)),
        collect_selected_files=AsyncMock(),
        client=SimpleNamespace(
            get_sessions=AsyncMock(return_value=[dict(SESSION)]),
            delete_session=AsyncMock(),
            get_durable_workspace=AsyncMock(return_value={'awake': False, 'running': False, 'exists': False}),
        ),
        action_context=lambda c: c,
        apply_workspace_limits=lambda spec, limits: spec,
    )

    async def get_session(sid, *, action_context):
        return next(
            (
                item
                for item in await service.client.get_sessions(action_context=action_context)
                if item['session_id'] == sid
            ),
            None,
        )

    service.client.get_session = get_session
    return service


def status(box, **changes):
    box.get_status.return_value = {**box.get_status.return_value, **changes}


async def test_managed_files_report_file_ttl_and_reset_only_trusted_context(box):
    box.managed_admission_required = True
    box.assistant_public_network = False
    usage = {'size_bytes': 4096, 'quota_bytes': 4096 * 1024**2, 'workspace_disk_limit_bytes': 40960 * 1024**2}
    box.client.managed_assistant_files = AsyncMock(return_value=usage)
    status(
        box,
        backend={'name': 'opensandbox', 'available': True},
        managed_workspace_ttl_sec=3600,
        opensandbox_pause_ttl_sec=120,
    )
    sandbox = AssistantSandbox(box)
    current = context()
    result = await sandbox.reset(current)
    assert result['retention_sec'] == 3600
    assert all(result[key] == value for key, value in usage.items())
    box.client.managed_assistant_files.assert_any_await(current, reset=True)
    box.client.delete_session.assert_not_awaited()


@pytest.mark.parametrize(
    'change,state',
    [
        (lambda b: setattr(b, 'enabled', False), 'disabled'),
        (lambda b: setattr(b, 'managed_admission_required', True), 'ready'),
        (lambda b: status(b, available=False, backend=None, connector_error='gone'), 'unreachable'),
        (lambda b: status(b, available=False, backend={'name': 'nsjail'}), 'backend_unavailable'),
        (lambda b: status(b, backend={'name': 'host', 'available': True}), 'unsafe'),
        (lambda b: status(b, backend={'name': 'opensandbox', 'available': True}), 'backend_unavailable'),
        (lambda b: status(b, features=[]), 'outdated'),
        (lambda b: None, 'ready'),
    ],
)
async def test_it_says_why_it_cannot_be_used(box, change, state):
    change(box)
    sandbox = AssistantSandbox(box)
    assert (await sandbox.state(context()))['state'] == state
    if state != 'ready':
        with pytest.raises(SandboxUnavailable) as raised:
            await sandbox.call(context(), 'exec', {'command': 'ls'})
        assert raised.value.state == state
        box.create_session.assert_not_awaited()
        assert (await sandbox.describe(context()))['state'] == state
        box.client.get_durable_workspace.assert_not_awaited()


async def test_cloud_assistant_binds_workspace_byo_session_without_durable_storage(box):
    box.managed_admission_required = True
    box.assistant_session_name = AsyncMock(return_value='global')
    box.resolve_workspace_selection.return_value = {'backend': 'e2b', 'e2b': {'revision': 'workspace'}, 'limits': {}}
    item = {**SESSION, 'session_id': 'global', 'backend_name': 'e2b', 'durable_workspace': None}
    box.create_session.return_value = item
    box.client.get_sessions.return_value = [item]
    sandbox = AssistantSandbox(box)
    assert (await sandbox.describe(context()))['ephemeral'] is True
    await sandbox.call(context(), 'exec', {'command': 'pwd'})
    assert box.create_session.await_args.args[1] == {'session_id': 'global', 'preserve_existing': True}
    assert box.create_session.await_args.kwargs['selected_e2b_config'] == {'revision': 'workspace'}
    assert (
        'durable_workspace'
        not in run_context(box.ap.tool_mgr.native_tool_loader.invoke_tool.await_args.args[2]).box.binding.spec
    )
    with pytest.raises(BoxValidationError, match='Temporary'):
        await sandbox.reset(context())
    box.client.delete_session.assert_not_awaited()
    box.client.get_durable_workspace.assert_not_awaited()


async def test_commands_run_in_the_one_kept_sandbox_with_a_plain_environment(box):
    sandbox = AssistantSandbox(box)
    await sandbox.call(context(), 'exec', {'command': 'ls', 'timeout_sec': 999})
    payload = box.create_session.await_args.args[1]
    assert (payload['session_id'], payload['durable_workspace'], payload['workspace_quota_mb']) == (
        'assistant',
        'assistant',
        2048,
    )
    assert 'network' not in payload
    name, parameters, query = box.ap.tool_mgr.native_tool_loader.invoke_tool.await_args.args
    assert name == 'exec' and parameters['command'].endswith('; ls') and parameters['timeout_sec'] == 120
    assert run_context(query).box.binding.session_id == SESSION['session_id']
    assert parameters['env']['HOME'] == '/workspace/.home'
    assert 'env' not in run_context(query).box.binding.spec
    assert run_context(query).box.binding.spec['durable_workspace'] == 'assistant'
    assert run_context(query).execution_context.workspace_uuid == 'workspace-a'


async def test_managed_public_network_uses_only_the_assistant_session(box):
    box.managed_admission_required = True
    box.assistant_public_network = True
    box.assistant_session_name = AsyncMock(return_value='global')
    box.resolve_workspace_selection.return_value = {'backend': 'opensandbox', 'e2b': {}, 'limits': {}}
    item = {**SESSION, 'session_id': 'assistant', 'backend_name': 'opensandbox', 'durable_workspace': None}
    status(box, backend={'name': 'opensandbox', 'available': True})
    box.create_session.return_value = item
    box.client.get_sessions.return_value = [item, {**item, 'session_id': 'global', 'network': 'off'}]
    sandbox = AssistantSandbox(box)
    await sandbox.call(context(), 'exec', {'command': 'pwd'})
    assert box.create_session.await_args.args[1] == {
        'session_id': 'assistant',
        'preserve_existing': True,
        'network': 'on',
    }
    with pytest.raises(BoxValidationError, match='Box not found'):
        await RunnerBoxService(box).bind(context(), SimpleNamespace(), 'agent-run', 'assistant')
    await sandbox.update(context(), network=False)
    assert box.client.delete_session.await_args.args == ('assistant',)
    payload, _ = await sandbox._payload(context())
    assert payload == {'session_id': 'assistant', 'preserve_existing': True, 'network': 'off'}
    assert not (await sandbox.state(context()))['effective_network']
    assert 'retention_sec' not in await sandbox.state(context())
    status(box, backend={'name': 'opensandbox', 'available': True}, opensandbox_pause_ttl_sec=600)
    assert (await sandbox.state(context()))['retention_sec'] == 600


@pytest.mark.parametrize(('caps', 'quota'), [({}, 2048), ({'workspace_quota_mb': 512}, 512)])
async def test_the_quota_cap_is_optional(box, caps, quota):
    # The shipped config leaves `workspace_limit_caps: {}`; no cap must not be a KeyError (500).
    box.workspace_limit_caps = lambda: dict(caps)
    sandbox = AssistantSandbox(box)
    await sandbox.call(context(), 'exec', {'command': 'ls'})
    assert box.create_session.await_args.args[1]['workspace_quota_mb'] == quota
    assert (await sandbox.describe(context()))['quota_bytes'] == quota * 1024 * 1024


async def test_runners_neither_see_nor_bind_it(box):
    service = RunnerBoxService(box)
    box.client.get_sessions.return_value.append({**SESSION, 'session_id': 'runner-1', 'durable_workspace': None})
    assert [item['session_id'] for item in await service.sessions(context())] == ['runner-1']
    query = SimpleNamespace(_run_context=RunContext(box=BoxContext(backend='docker', e2b_config={}, limits={})))
    with pytest.raises(BoxValidationError, match='not found'):
        await service.bind(context(), query, 'run', SESSION['session_id'])
    with pytest.raises(BoxValidationError, match='not found'):
        await service.bind(context(), query, 'run', 'runner-1', durable='assistant')


async def test_one_conversation_at_a_time_and_workspaces_apart(box, monkeypatch):
    sandbox = AssistantSandbox(box)
    release = asyncio.Event()

    async def slow(*_):
        await release.wait()
        return {'ok': True}

    box.ap.tool_mgr.native_tool_loader.invoke_tool.side_effect = slow
    monkeypatch.setattr(module, 'WAIT_SEC', 0.05)
    first = asyncio.create_task(sandbox.call(context(), 'exec', {'command': 'a'}))
    await asyncio.sleep(0.01)
    with pytest.raises(SandboxUnavailable, match='busy'):
        await sandbox.call(context(), 'exec', {'command': 'b'})
    other = asyncio.create_task(sandbox.call(context('workspace-b'), 'exec', {'command': 'c'}))
    await asyncio.sleep(0.01)
    release.set()
    assert (await first)['ok'] and (await other)['ok']
    # A call that could not start does not keep it.
    box.create_session.side_effect = BoxValidationError('no')
    with pytest.raises(BoxValidationError):
        await sandbox.call(context(), 'exec', {'command': 'd'})
    box.create_session.side_effect = None
    assert (await sandbox.call(context(), 'exec', {'command': 'e'}))['ok']


@pytest.mark.parametrize(
    'paths',
    [
        [],
        ['/etc/passwd'],
        ['/workspace'],
        ['/workspace/../etc/passwd'],
        ['/workspace/a//b'],
        ['/workspace/a\\b'],
        ['relative'],
        ['/workspace/a', '/workspace/a'],
        [f'/workspace/{i}' for i in range(11)],
    ],
)
async def test_only_files_of_the_workspace_are_exported(box, paths):
    with pytest.raises(BoxValidationError):
        await AssistantSandbox(box).export(context(), paths)
    box.create_session.assert_not_awaited()


async def test_exports_belong_to_whoever_asked(box):
    box.collect_selected_files.return_value = [
        {'_outbox_path': '/workspace/b.txt', 'content': b'bb', 'mime_type': 'text/plain'},
        {'_outbox_path': '/workspace/a.txt', 'content': b'a'},
    ]
    caller = context()
    files = await AssistantSandbox(box).export(caller, ['/workspace/a.txt', '/workspace/b.txt'])
    assert files == [
        {'path': '/workspace/a.txt', 'artifact_id': 'art-a.txt', 'size': 1},
        {'path': '/workspace/b.txt', 'artifact_id': 'art-b.txt', 'size': 2},
    ]
    assert all(call.args[0] is caller for call in box.ap.artifact_service.create.await_args_list)


async def test_settings_are_per_workspace_and_apply_to_the_next_command(box):
    sandbox = AssistantSandbox(box)
    result = await sandbox.update(context(), network=False)
    assert (result['network'], result['enabled']) == (False, True)
    box.client.delete_session.assert_awaited_once()
    await sandbox.call(context(), 'exec', {'command': 'ls'})
    assert box.create_session.await_args.args[1]['network'] == 'off'
    assert await sandbox.settings(context('workspace-b')) == Settings()
    await sandbox.update(context(), network=False)
    box.client.delete_session.assert_awaited_once()
    await sandbox.update(context(), enabled=False)
    with pytest.raises(SandboxUnavailable, match='off'):
        await sandbox.call(context(), 'exec', {'command': 'ls'})


@pytest.mark.parametrize('tracked', [True, False], ids=['new-runtime', 'old-runtime'])
async def test_assistant_releases_once_at_turn_end(box, tracked):
    sandbox = AssistantSandbox(box)
    if tracked:
        status(box, features=['durable_workspace', 'durable_turn_release'])
    box.create_session.return_value = {**SESSION, 'durable_turn_tracked': tracked}
    box.client.finish_durable_turn = AsyncMock()
    caller = context()
    async with sandbox.turn():
        await sandbox.call(caller, 'exec', {'command': 'true'})
        await sandbox.call(caller, 'exec', {'command': 'true'})
        first, second = [call.args[1].get('durable_turn_id') for call in box.create_session.await_args_list]
        assert first == second
        assert bool(first) is tracked
        box.client.finish_durable_turn.assert_not_awaited()
    if tracked:
        box.client.finish_durable_turn.assert_awaited_once()
        assert box.client.finish_durable_turn.await_args.args[:3] == (SESSION['session_id'], 'g1', first)
    else:
        box.client.finish_durable_turn.assert_not_awaited()


async def test_opensandbox_requires_acknowledged_volume_support(box):
    box.ap.instance_config = SimpleNamespace(
        data={
            'box': {
                'backend': 'opensandbox',
                'local': {'profile': 'network_extended'},
                'workspace_storage': {'provider': 'opensandbox'},
            }
        }
    )
    status(box, backend={'name': 'opensandbox', 'available': True}, features=['durable_workspace'])
    sandbox = AssistantSandbox(box)
    assert (await sandbox.state(context()))['state'] == 'backend_unavailable'
    status(box, features=['durable_workspace', 'opensandbox_workspace', 'juicefs_workspace'])
    assert (await sandbox.state(context()))['state'] == 'backend_unavailable'
    status(box, features=['durable_workspace', 'opensandbox_workspace', 'durable_turn_release'])
    state = await sandbox.state(context())
    assert state['state'] == 'ready' and state['supports_turn_release']
    status(box, backend={'name': 'docker', 'available': True})
    assert (await sandbox.state(context()))['state'] == 'backend_unavailable'


async def test_assistant_file_binding_excludes_command_environment(box):
    from langbot_plugin.box.client import parse_file_request
    from langbot_plugin.box.file_rpc import encode_request
    from langbot_plugin.box.models import BoxSpec

    async def dispatch(name, parameters, query):
        binding = run_context(query).box.binding
        session = BoxSpec(
            session_id=binding.session_id, expected_session_generation=binding.session_generation, **binding.spec
        )
        return encode_request(session, parse_file_request({'op': name, **parameters}))

    box.ap.tool_mgr.native_tool_loader.invoke_tool.side_effect = dispatch
    wire = await AssistantSandbox(box).call(context(), 'read', {'path': '/workspace/data'})
    assert wire['operation']['op'] == 'read'
    assert 'env' not in wire['session']
