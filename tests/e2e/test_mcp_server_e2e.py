"""Black-box MCP tests against a real LangBot process."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
from pathlib import Path

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from langbot.pkg.api.authz import Permission


pytestmark = pytest.mark.e2e


@pytest.fixture(scope='module')
def mcp_e2e_tmpdir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp('langbot_mcp_server')


@pytest.fixture(scope='module')
def mcp_e2e_port(unused_tcp_port_factory: pytest.FuncFixture) -> int:
    return unused_tcp_port_factory()


@pytest.fixture(scope='module')
def mcp_langbot_process(mcp_e2e_tmpdir: Path, mcp_e2e_port: int):
    from tests.e2e.utils.config_factory import create_minimal_config, create_test_directories
    from tests.e2e.utils.process_manager import LangBotProcess, find_project_root

    create_minimal_config(mcp_e2e_tmpdir, port=mcp_e2e_port)
    create_test_directories(mcp_e2e_tmpdir)
    process = LangBotProcess(
        project_root=find_project_root(),
        work_dir=mcp_e2e_tmpdir,
        port=mcp_e2e_port,
        timeout=180,
        collect_coverage=False,
    )
    try:
        assert process.start(), process.get_logs()
        yield process
    finally:
        process.stop()


@pytest.fixture(scope='module')
def mcp_http_client(mcp_langbot_process, mcp_e2e_port: int):
    with httpx.Client(
        base_url=f'http://127.0.0.1:{mcp_e2e_port}',
        timeout=20.0,
        trust_env=False,
    ) as client:
        yield client


@pytest.fixture(scope='module')
def mcp_credentials(mcp_http_client: httpx.Client) -> dict[str, str]:
    credentials = {'user': 'mcp-server-e2e@example.com', 'password': 'mcp-server-e2e-password'}
    state = mcp_http_client.get('/api/v1/user/init')
    assert state.status_code == 200, state.text
    if not state.json()['data']['initialized']:
        initialized = mcp_http_client.post('/api/v1/user/init', json=credentials)
        assert initialized.status_code == 200, initialized.text
        assert initialized.json()['code'] == 0

    authenticated = mcp_http_client.post('/api/v1/user/auth', json=credentials)
    assert authenticated.status_code == 200, authenticated.text
    token = authenticated.json()['data']['token']
    account_headers = {'Authorization': f'Bearer {token}'}
    bootstrap = mcp_http_client.get('/api/v1/workspaces/bootstrap', headers=account_headers)
    assert bootstrap.status_code == 200, bootstrap.text
    workspace_uuid = bootstrap.json()['data']['workspaces'][0]['workspace']['uuid']
    owner_headers = {**account_headers, 'X-Workspace-Id': workspace_uuid}

    owner_key_response = mcp_http_client.post(
        '/api/v1/apikeys', headers=owner_headers, json={'name': 'mcp-server-e2e-owner'}
    )
    assert owner_key_response.status_code == 200, owner_key_response.text
    owner_key = owner_key_response.json()['data']['key']['key']

    readonly_key_response = mcp_http_client.post(
        '/api/v1/apikeys',
        headers=owner_headers,
        json={
            'name': 'mcp-server-e2e-readonly',
            'scopes': [Permission.WORKSPACE_VIEW.value, Permission.RESOURCE_VIEW.value],
        },
    )
    assert readonly_key_response.status_code == 200, readonly_key_response.text
    readonly_key = readonly_key_response.json()['data']['key']['key']
    return {
        'workspace_uuid': workspace_uuid,
        'owner_key': owner_key,
        'readonly_key': readonly_key,
        'owner_authorization': owner_headers['Authorization'],
        'owner_workspace_header': workspace_uuid,
    }


@asynccontextmanager
async def mcp_session(port: int, api_key: str):
    url = f'http://127.0.0.1:{port}/mcp'
    async with streamablehttp_client(url, headers={'X-API-Key': api_key}, timeout=30) as (
        read_stream,
        write_stream,
        _,
    ):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            yield session


def tool_json(result) -> object:
    assert not result.isError, result
    if result.content:
        text = next(item.text for item in result.content if hasattr(item, 'text'))
        return json.loads(text)
    return result.structuredContent


async def assert_mcp_rejected(port: int, api_key: str) -> None:
    with pytest.raises(Exception) as error:
        async with mcp_session(port, api_key):
            pass
    assert any(status in repr(error.value) for status in ('401', '403'))


@pytest.mark.asyncio
async def test_mcp_server_real_http_contract(mcp_e2e_port, mcp_http_client, mcp_credentials):
    """Exercise authentication, schema exposure, operations, and API-key isolation."""

    await assert_mcp_rejected(mcp_e2e_port, '')
    await assert_mcp_rejected(mcp_e2e_port, 'lbk_invalid-mcp-server-e2e-key')

    async with mcp_session(mcp_e2e_port, mcp_credentials['owner_key']) as owner_session:
        listed = await owner_session.list_tools()
        tool_names = {tool.name for tool in listed.tools}
        expected_tools = {
            'get_system_info',
            'list_bots',
            'list_pipelines',
            'list_llm_models',
            'list_asr_models',
            'list_tts_models',
            'list_plugin_commands',
            'create_pipeline',
            'delete_pipeline',
        }
        assert expected_tools <= tool_names
        assert 'list_plugins' in tool_names or 'list_skills' in tool_names
        for tool in listed.tools:
            assert 'include_secret' not in tool.inputSchema.get('properties', {})

        system_info = tool_json(await owner_session.call_tool('get_system_info'))
        assert isinstance(system_info, dict)
        assert isinstance(system_info.get('version'), str)
        assert isinstance(tool_json(await owner_session.call_tool('list_pipelines')), list)
        assert isinstance(tool_json(await owner_session.call_tool('list_bots')), list)
        assert isinstance(tool_json(await owner_session.call_tool('list_llm_models')), list)

        created = tool_json(
            await owner_session.call_tool('create_pipeline', {'pipeline_data': {'name': 'MCP server E2E'}})
        )
        pipeline_uuid = created if isinstance(created, str) else created['uuid']
        pipeline = tool_json(await owner_session.call_tool('get_pipeline', {'pipeline_uuid': pipeline_uuid}))
        assert pipeline['uuid'] == pipeline_uuid
        http_pipeline = mcp_http_client.get(
            f'/api/v1/pipelines/{pipeline_uuid}',
            headers={
                'Authorization': mcp_credentials['owner_authorization'],
                'X-Workspace-Id': mcp_credentials['owner_workspace_header'],
            },
        )
        assert http_pipeline.status_code == 200, http_pipeline.text
        deleted = await owner_session.call_tool('delete_pipeline', {'pipeline_uuid': pipeline_uuid})
        assert not deleted.isError, deleted
        assert (
            mcp_http_client.get(
                f'/api/v1/pipelines/{pipeline_uuid}',
                headers={
                    'Authorization': mcp_credentials['owner_authorization'],
                    'X-Workspace-Id': mcp_credentials['owner_workspace_header'],
                },
            ).status_code
            == 404
        )

    async with mcp_session(mcp_e2e_port, mcp_credentials['readonly_key']) as readonly_session:
        assert isinstance(tool_json(await readonly_session.call_tool('get_system_info')), dict)
        assert isinstance(tool_json(await readonly_session.call_tool('list_pipelines')), list)
        denied = await readonly_session.call_tool(
            'create_pipeline', {'pipeline_data': {'name': 'should-not-be-created'}}
        )
        assert denied.isError
