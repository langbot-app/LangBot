"""Cloud-mode heartbeat delivery using local bindings and a real loopback HTTP receiver."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiohttp import web
import pytest
import sqlalchemy as sa

from langbot.pkg.core.app import Application
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.workflow import Workflow
from langbot.pkg.persistence import heartbeat as stored
from langbot.pkg.persistence.mgr import PersistenceMode
from langbot.pkg.telemetry import heartbeat, usage
from langbot.pkg.telemetry.telemetry import TelemetryManager
from tests.integration.persistence.test_postgres_multi_instance_isolation import (
    WORKSPACE_A,
    WORKSPACE_B,
    manager_pair,  # noqa: F401
)


@pytest.mark.asyncio
async def test_heartbeat_refreshes_workspaces_and_retries_only_unacknowledged_usage(monkeypatch):
    unavailable = SimpleNamespace(mode=PersistenceMode.CLOUD_RUNTIME, execute_async=AsyncMock(side_effect=OSError))
    received = await _deliver_heartbeats(monkeypatch, unavailable)
    assert all(payload['features']['agent_count'] == -1 for payload in received)


@pytest.mark.postgres
@pytest.mark.integration
@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.contract('multi_instance_isolation')
async def test_scoped_heartbeat_counts_at_receiver(manager_pair, monkeypatch):  # noqa: F811
    writer, reader, _ = manager_pair
    for ws, kind in ((WORKSPACE_A, 'agent'), (WORKSPACE_B, 'event_processor')):
        async with writer.tenant_uow(ws) as uow:
            await uow.execute(sa.insert(Agent).values(uuid=ws, workspace_uuid=ws, name='same', kind=kind))
            await uow.execute(sa.insert(Workflow).values(uuid=ws, workspace_uuid=ws, name='same', graph={}))
    received = await _deliver_heartbeats(monkeypatch, reader)
    for payload in received:
        features = payload['features']
        observed = tuple(features[key] for key in ('agent_count', 'event_processor_count', 'workflow_count'))
        assert observed == ((1, 0, 1) if payload['workspace_uuid'] == WORKSPACE_A else (0, 1, 1))
        assert 'workflow_enabled_count' not in features


async def _deliver_heartbeats(monkeypatch, persistence):
    monkeypatch.delenv('LANGBOT_TELEMETRY_INGEST_TOKEN', raising=False)
    monkeypatch.setattr(usage, '_workspaces', {})
    monkeypatch.setattr(stored, '_agent_count_cache', {})
    received = []

    async def receive(request):
        received.append((request.headers.get('Authorization'), await request.json()))
        return web.json_response({'code': 503 if len(received) == 1 else 0})

    receiver = web.Application()
    receiver.router.add_post('/api/v1/telemetry', receive)
    runner = web.AppRunner(receiver)
    await runner.setup()
    await web.TCPSite(runner, '127.0.0.1', 0).start()
    app = Application()
    app.logger = Mock()
    app.instance_config = SimpleNamespace(data={'space': {'url': f'http://127.0.0.1:{runner.addresses[0][1]}'}})
    app.persistence_mgr = persistence
    a = SimpleNamespace(workspace_uuid=WORKSPACE_A, placement_generation=2)
    b = SimpleNamespace(workspace_uuid=WORKSPACE_B, placement_generation=3)
    app.workspace_service = SimpleNamespace(list_active_execution_bindings=AsyncMock(side_effect=[[a], [b, a], [b]]))
    app.user_service = SimpleNamespace(get_workspace_owner=AsyncMock(side_effect=lambda ws: SimpleNamespace(user=ws)))
    app.space_service = SimpleNamespace(get_valid_access_token=AsyncMock(side_effect=lambda owner: f'test-{owner}'))
    app.platform_mgr = SimpleNamespace(bots=[])
    app.pipeline_mgr = SimpleNamespace(pipelines=[a, b, b])
    app.rag_mgr = SimpleNamespace(
        knowledge_bases={
            (binding.workspace_uuid, mode): SimpleNamespace(
                execution_context=binding,
                knowledge_base_entity=SimpleNamespace(retrieval_mode=mode),
                get_knowledge_engine_plugin_id=lambda: 'author/engine',
            )
            for binding, mode in ((a, 'full_text'), (a, 'hybrid'), (b, 'vector'), (b, 'legacy'))
        }
    )
    app.tool_mgr = SimpleNamespace(mcp_tool_loader=SimpleNamespace(sessions={}))
    app.plugin_connector = SimpleNamespace(installation_count=lambda ws: 3 if ws == a.workspace_uuid else 0)
    app.skill_mgr = SimpleNamespace(iter_cached_skill_counts=lambda: iter([(WORKSPACE_B, 4)]))
    app.telemetry = TelemetryManager(app)
    await app.telemetry.initialize()
    usage.inc(app, WORKSPACE_A, 'kb.create')
    usage.inc(app, WORKSPACE_B, 'kb.create', amount=2)

    # Advance three ticks without changing the HTTP client's event loop.
    sleep = AsyncMock(side_effect=[None, None, None, asyncio.CancelledError()])
    monkeypatch.setattr(heartbeat, 'asyncio', SimpleNamespace(sleep=sleep, wait_for=asyncio.wait_for))
    try:
        with pytest.raises(asyncio.CancelledError):
            await heartbeat.heartbeat_loop(app.heartbeat_source(), send=app.telemetry.send, logger=app.logger)
    finally:
        await app.telemetry.shutdown()
        await runner.cleanup()

    assert [payload['workspace_uuid'] for _, payload in received] == [
        WORKSPACE_A,
        WORKSPACE_A,
        WORKSPACE_B,
        WORKSPACE_B,
    ]
    for authorization, payload in received:
        ws = payload['workspace_uuid']
        assert authorization == f'Bearer test-{ws}'
        features = payload['features']
        observed = tuple(
            features[key] for key in ('execution_generation', 'pipeline_count', 'plugin_count', 'skill_count')
        )
        assert observed == ((2, 1, 3, 0) if ws == WORKSPACE_A else (3, 2, 0, 4))
        modes = ('kb_full_text_count', 'kb_vector_count', 'kb_hybrid_count', 'kb_legacy_count')
        assert tuple(features[key] for key in modes) == ((1, 0, 1, 0) if ws == WORKSPACE_A else (0, 1, 0, 1))
    first, retry, other, last = (payload['features'].get('usage') for _, payload in received)
    assert first == retry and first['c'][0][2] == 1
    assert other['c'][0][2] == 2 and other['batch_id'] != first['batch_id']
    assert last is None
    assert usage.take_batch(WORKSPACE_A) is usage.take_batch(WORKSPACE_B) is None
    assert not hasattr(app, '_telemetry_default_workspace')
    return [payload for _, payload in received]
