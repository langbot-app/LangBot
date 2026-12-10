"""In-process JSON-RPC contract tests for the mounted LangBot MCP server."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import sqlalchemy as sa
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.apikey import ApiKeyService
from langbot.pkg.api.mcp.mount import MCPMount
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode


@asynccontextmanager
async def mounted():
    from langbot.pkg.api.http.service.pipeline import PipelineService

    async def binding(workspace_uuid, *, expected_generation=1):
        assert workspace_uuid in ('alpha', 'beta') and expected_generation == 1
        return SimpleNamespace(instance_uuid='local', placement_generation=1, workspace_uuid=workspace_uuid)

    engine = create_async_engine('sqlite+aiosqlite://')
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={}),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
        bot_service=SimpleNamespace(require_processor_unbound=AsyncMock()),
        pipeline_mgr=SimpleNamespace(remove_pipeline=AsyncMock()),
    )
    app.persistence_mgr = PersistenceManager(app, mode=PersistenceMode.CLOUD_RUNTIME)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    app.apikey_service = ApiKeyService(app)
    app.pipeline_service = PipelineService(app)
    async with engine.begin() as connection:
        for table in (ApiKey.__table__, LegacyPipeline.__table__, WorkspaceMetadata.__table__):
            await connection.run_sync(table.create)
        for workspace in ('alpha', 'beta'):
            await connection.execute(
                sa.insert(LegacyPipeline).values(
                    uuid=f'pipeline-{workspace}',
                    workspace_uuid=workspace,
                    name=f'{workspace}-private',
                    description='',
                    for_version='v1',
                    stages=[],
                    config={},
                )
            )
        for key, workspace, scopes, status in (
            ('reader', 'alpha', ['resource.view'], 'active'),
            ('writer', 'beta', ['resource.view', 'resource.manage'], 'active'),
            ('revoked', 'beta', ['resource.manage'], 'revoked'),
        ):
            await connection.execute(
                sa.insert(ApiKey).values(
                    workspace_uuid=workspace,
                    name=key,
                    key_hash=app.apikey_service._hash_secret('lbk_' + key),
                    scopes=scopes,
                    status=status,
                )
            )

    async def unexpected_route(*args):
        pytest.fail('Request escaped MCP mount')

    try:
        mount = MCPMount(app)
        async with (
            mount.server.session_manager.run(),
            httpx.AsyncClient(
                base_url='http://test',
                transport=httpx.ASGITransport(app=mount.wrap(unexpected_route)),
                headers={'accept': 'application/json, text/event-stream', 'content-type': 'application/json'},
            ) as client,
        ):
            yield client, engine
    finally:
        await engine.dispose()


def call(tool, arguments):
    return {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': tool, 'arguments': arguments}}


async def post(client, body, key):
    headers = {'x-api-key': 'lbk_' + key} if key else {}
    response = await client.post('/mcp', content=body, headers=headers)
    assert response.status_code < 500
    assert 'Traceback (most recent call last)' not in response.text
    return response


@pytest.mark.asyncio
@given(value=st.one_of(st.none(), st.integers(), st.text(max_size=32), st.lists(st.booleans(), max_size=4)))
@scaled_settings(max_examples=12, deadline=None)
async def test_invalid_rpc_and_tool_contracts(value):
    async with mounted() as (client, _):
        for body in (b'{"jsonrpc":', json.dumps(value).encode()):
            response = await post(client, body, 'reader')
            assert response.json()['error']['code'] in (-32700, -32600, -32602)
        for request, expected in (
            (call('unknown_' + str(value), {}), 'unknown tool'),
            (call('get_pipeline', {'pipeline_uuid': {'value': value}}), 'validation error'),
            (call('get_artifact', {'artifact_id': 'a' * 65}), 'validation error'),
        ):
            response = await post(client, json.dumps(request).encode(), 'reader')
            result = response.json()['result']
            assert result['isError'] and expected in result['content'][0]['text'].lower()


@pytest.mark.asyncio
@given(identifier=st.one_of(st.uuids().map(str), st.text(max_size=40)))
@example(identifier='\x00雪\n')
@example(identifier='00000000-0000-0000-0000-000000000000')
@scaled_settings(max_examples=8, deadline=None)
async def test_workspace_pipeline_access(identifier):
    async with mounted() as (client, db):

        async def invoke(key, tool, resource):
            return await post(client, json.dumps(call(tool, {'pipeline_uuid': resource})).encode(), key)

        for key in (None, 'revoked'):
            assert (await invoke(key, 'delete_pipeline', 'pipeline-beta')).status_code == 401
        own = await invoke('reader', 'get_pipeline', 'pipeline-alpha')
        assert not own.json()['result']['isError'] and 'alpha-private' in own.text
        for tool in ('get_pipeline', 'delete_pipeline'):
            denied = await invoke('writer', tool, 'pipeline-alpha')
            assert denied.json()['result']['isError'] and 'Resource not found' in denied.text
            assert 'alpha-private' not in denied.text
        rejected = await invoke('reader', 'delete_pipeline', 'pipeline-alpha')
        assert rejected.json()['result']['isError'] and 'Missing Workspace permission: resource.manage' in rejected.text
        if identifier not in ('pipeline-alpha', 'pipeline-beta'):
            missing = await invoke('reader', 'get_pipeline', identifier)
            assert missing.json()['result']['isError']
            expected = 'Resource not found' if identifier else 'validation error'
            assert expected in missing.text
        deleted = await invoke('writer', 'delete_pipeline', 'pipeline-beta')
        assert not deleted.json()['result']['isError']
        async with db.connect() as connection:
            assert (await connection.scalars(sa.select(LegacyPipeline.uuid))).all() == ['pipeline-alpha']
