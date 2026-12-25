from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.box.workspace import BoxWorkspaceSession
from langbot.pkg.utils.python_workspace import wrap_python_command_with_env


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def test_wrap_python_command_with_env_contains_bootstrap_and_command():
    command = wrap_python_command_with_env('python script.py')

    assert '_LB_SYSTEM_PYTHON="$(command -v python3 || command -v python || true)"' in command
    assert '"$_LB_SYSTEM_PYTHON" -m venv "$_LB_VENV_DIR"' in command
    assert 'kill -0 "$_LB_LOCK_OWNER"' in command
    assert 'max_manifest_bytes = 10 * 1024 * 1024' in command
    assert 'handle.read(1024 * 1024)' in command
    assert 'digest.update(handle.read())' not in command
    assert 'export VIRTUAL_ENV="$_LB_VENV_DIR"' in command
    assert command.rstrip().endswith('python script.py')


@pytest.mark.asyncio
async def test_workspace_session_execute_for_query_uses_session_payload():
    box_service = SimpleNamespace(execute_spec_payload=AsyncMock(return_value={'ok': True}))
    workspace = BoxWorkspaceSession(
        box_service,
        _CONTEXT,
        'skill-person_123-demo',
        env={'FOO': 'bar'},
    )

    query = SimpleNamespace(query_id='q1')
    result = await workspace.execute_for_query(query, 'python run.py', workdir='/workspace', timeout_sec=30)

    assert result == {'ok': True}
    payload = box_service.execute_spec_payload.await_args.args[0]
    assert payload == {
        'session_id': 'skill-person_123-demo',
        'workdir': '/workspace',
        'env': {'FOO': 'bar'},
        'persistent': False,
        'cmd': 'python run.py',
        'timeout_sec': 30,
    }


@pytest.mark.asyncio
async def test_workspace_session_start_managed_process_sends_direct_command_and_args():
    box_service = SimpleNamespace(start_managed_process=AsyncMock(return_value={'status': 'running'}))
    workspace = BoxWorkspaceSession(
        box_service,
        _CONTEXT,
        'mcp-u1',
    )

    result = await workspace.start_managed_process(
        'npx',
        ['-y', '@modelcontextprotocol/server-filesystem', '/workspace'],
        env={'TOKEN': '1'},
    )

    assert result == {'status': 'running'}
    execution_context = box_service.start_managed_process.await_args.args[0]
    session_id = box_service.start_managed_process.await_args.args[1]
    payload = box_service.start_managed_process.await_args.args[2]
    assert execution_context == _CONTEXT
    assert session_id == 'mcp-u1'
    assert payload == {
        'command': 'npx',
        'args': ['-y', '@modelcontextprotocol/server-filesystem', '/workspace'],
        'env': {'TOKEN': '1'},
        'cwd': '/workspace',
        'process_id': 'default',
    }


@pytest.mark.asyncio
async def test_workspace_session_relay_connection_keeps_execution_context():
    box_service = SimpleNamespace(
        get_managed_process_websocket_connection=AsyncMock(
            return_value=(
                'ws://box/relay',
                {'X-LangBot-Placement-Generation': '1'},
            )
        )
    )
    workspace = BoxWorkspaceSession(
        box_service,
        _CONTEXT,
        'mcp-shared',
    )

    connection = await workspace.get_managed_process_websocket_connection('server-a')

    assert connection == (
        'ws://box/relay',
        {'X-LangBot-Placement-Generation': '1'},
    )
    box_service.get_managed_process_websocket_connection.assert_awaited_once_with(
        _CONTEXT,
        'mcp-shared',
        'server-a',
    )


def test_workspace_session_build_session_payload_keeps_generic_workspace_shape():
    workspace = BoxWorkspaceSession(
        Mock(),
        _CONTEXT,
        'workspace-1',
        env={'FOO': 'bar'},
        network='on',
        read_only_rootfs=False,
        image='python:3.11',
        cpus=1.0,
        memory_mb=512,
        pids_limit=128,
    )

    assert workspace.build_session_payload() == {
        'session_id': 'workspace-1',
        'workdir': '/workspace',
        'env': {'FOO': 'bar'},
        'persistent': False,
        'network': 'on',
        'read_only_rootfs': False,
        'image': 'python:3.11',
        'cpus': 1.0,
        'memory_mb': 512,
        'pids_limit': 128,
    }


@pytest.mark.asyncio
async def test_workspace_pins_negotiated_generation_through_relay_and_cleanup():
    client = SimpleNamespace(
        capabilities={'conditional_session_delete'},
        delete_session_generation=AsyncMock(),
        delete_session=AsyncMock(),
    )
    service = SimpleNamespace(
        supports_managed_process_generation=True,
        create_session=AsyncMock(
            return_value={'session_id': 'resolved', 'session_generation': 'g1', 'backend_name': 'docker'}
        ),
        start_managed_process=AsyncMock(),
        get_managed_process=AsyncMock(),
        stop_managed_process=AsyncMock(),
        get_managed_process_websocket_connection=AsyncMock(),
        action_context=lambda ctx: ctx,
        client=client,
    )
    handle = BoxWorkspaceSession(service, _CONTEXT, 'mcp-shared', selected_backend='docker', selected_limits={})
    await handle.create_session()
    await handle.start_managed_process('daemon', process_id='mcp')
    await handle.get_managed_process('mcp')
    await handle.get_managed_process_websocket_connection('mcp')
    # After a reconnect an acquired handle must never silently drop its fence.
    service.supports_managed_process_generation = False
    client.capabilities.clear()
    await handle.stop_managed_process('mcp')
    for method in (
        service.start_managed_process,
        service.get_managed_process,
        service.get_managed_process_websocket_connection,
        service.stop_managed_process,
    ):
        assert method.await_args.args[:2] == (_CONTEXT, 'resolved')
        assert method.await_args.kwargs == {'expected_session_generation': 'g1'}
    await handle.cleanup()
    client.delete_session_generation.assert_awaited_once_with('resolved', 'g1', action_context=_CONTEXT)
    client.delete_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_generation_required_only_after_negotiation():
    service = SimpleNamespace(
        supports_managed_process_generation=True,
        create_session=AsyncMock(return_value={'session_id': 'resolved', 'backend_name': 'docker'}),
        get_managed_process=AsyncMock(),
    )
    handle = BoxWorkspaceSession(service, _CONTEXT, 'mcp-shared', selected_backend='docker', selected_limits={})
    with pytest.raises(ValueError, match='session generation'):
        await handle.create_session()
    service.supports_managed_process_generation = False
    await handle.create_session()
    await handle.get_managed_process()
    service.get_managed_process.assert_awaited_once_with(_CONTEXT, 'resolved', 'default')


@pytest.mark.asyncio
async def test_delayed_stop_does_not_follow_a_reused_process_name():
    """Same Box and ID, different process. An old receipt must protect its successor."""
    from langbot_plugin.box.errors import BoxManagedProcessNotFoundError

    live = {'mcp': 'p1'}

    async def stop(_context, _session, key, *, expected_session_generation, expected_process_generation=None):
        assert expected_session_generation == 'g1'
        if expected_process_generation is not None and live[key] != expected_process_generation:
            raise BoxManagedProcessNotFoundError('replaced')
        del live[key]

    service = SimpleNamespace(
        supports_managed_process_generation=True,
        supports_managed_process_receipt=True,
        create_session=AsyncMock(
            return_value={'session_id': 'box', 'session_generation': 'g1', 'backend_name': 'docker'}
        ),
        start_managed_process=AsyncMock(return_value={'process_generation': 'p1'}),
        stop_managed_process=stop,
        get_managed_process_websocket_connection=AsyncMock(),
    )
    handle = BoxWorkspaceSession(service, _CONTEXT, 'box', selected_backend='docker', selected_limits={})
    await handle.create_session()
    await handle.start_managed_process('server', process_id='mcp')
    live['mcp'] = 'p2'
    try:
        await handle.stop_managed_process('mcp')
    except BoxManagedProcessNotFoundError:
        pass
    assert live == {'mcp': 'p2'}
    assert service.start_managed_process.await_args.kwargs['require_process_absent'] is True
    await handle.get_managed_process_websocket_connection('mcp')
    assert service.get_managed_process_websocket_connection.await_args.kwargs == {
        'expected_session_generation': 'g1',
        'expected_process_generation': 'p1',
    }
