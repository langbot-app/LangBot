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
