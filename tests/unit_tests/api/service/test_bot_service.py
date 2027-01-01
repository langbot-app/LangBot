"""Check Bot management through real persistence, routing and runtime boundaries."""

import asyncio
import hashlib
import hmac
import json
import logging
from copy import deepcopy
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.bot_errors import BotApplyError
from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.core.taskmgr import AsyncTaskManager
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.event_log import EventLog
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.platform.botmgr import PlatformManager
from langbot.pkg.utils import httpclient
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from tests.factories.platform import FakePlatform

pytestmark = pytest.mark.asyncio
OWNER = ExecutionContext('instance', 'workspace-a', 1)
OTHER = ExecutionContext('other-instance', 'workspace-b', 1)


class OfflineAdapter(FakePlatform):
    def __init__(self, config, logger):
        token = config.get('token', '')
        if token.startswith('invalid-'):
            raise ValueError(f'Invalid token: {token}')
        super().__init__(bot_account_id='runtime-account')


async def binding(workspace_uuid, *, expected_generation):
    return OWNER if workspace_uuid == OWNER.workspace_uuid else OTHER


@pytest.fixture
async def service(request, tmp_path):
    # Concurrent writers need separate connections to the same database.
    database = tmp_path / 'bots.db' if getattr(request, 'param', None) == 'file' else ':memory:'
    engine = create_async_engine(f'sqlite+aiosqlite:///{database}')
    manifests = [
        SimpleNamespace(
            metadata=SimpleNamespace(name=name), spec={'config': [{'name': 'webhook', 'type': 'webhook-url'}]}
        )
        for name in ('http_bot', 'wecom')
    ]
    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        event_loop=asyncio.get_running_loop(),
        instance_config=SimpleNamespace(
            data={
                'system': {'limitation': {'max_bots': -1}},
                'api': {'webhook_prefix': 'https://bots.invalid', 'extra_webhook_prefix': 'https://extra.invalid'},
            }
        ),
        discover=SimpleNamespace(get_components_by_kind=lambda _: manifests),
        ver_mgr=SimpleNamespace(get_current_version=lambda: '4.12'),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
        pipeline_mgr=SimpleNamespace(load_pipeline=AsyncMock()),
        sess_mgr=SimpleNamespace(session_list=[]),
    )
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    app.task_mgr = AsyncTaskManager(app)
    app.platform_mgr = PlatformManager(app)
    app.platform_mgr.adapter_dict.update(dict.fromkeys(('telegram', 'http_bot', 'wecom'), OfflineAdapter))
    app.pipeline_service = PipelineService(app)
    app.monitoring_service = MonitoringService(app)
    try:
        async with engine.begin() as conn:
            await conn.execute(sa.text('PRAGMA foreign_keys=ON'))
            for entity in (User, Workspace, LegacyPipeline, Bot, EventLog):
                await conn.run_sync(entity.__table__.create)
            for workspace in (OWNER, OTHER):
                await conn.execute(
                    sa.insert(Workspace).values(
                        uuid=workspace.workspace_uuid,
                        instance_uuid=workspace.instance_uuid,
                        name=workspace.workspace_uuid,
                        slug=workspace.workspace_uuid,
                    )
                )
        yield BotService(app)
    finally:
        await app.platform_mgr.shutdown()
        await engine.dispose()


async def create(service, owner=OWNER, **data):
    return await service.create_bot(owner, {'name': 'Bot', 'adapter': 'telegram', 'adapter_config': {}, **data})


async def runtime(service, key):
    await service.ap.task_mgr.wait_all()
    return await service.ap.platform_mgr.get_bot_by_uuid(OWNER, key)


@pytest.mark.parametrize('service', ['file'], indirect=True)
async def test_concurrent_first_bots_share_one_default_pipeline(service):
    keys = await asyncio.gather(create(service, name='First'), create(service, name='Second'))
    assert len(set(keys)) == 2
    (pipeline,) = await service.ap.pipeline_service.get_pipelines(OWNER)
    assert pipeline['is_default']
    for key in keys:
        routes = (await service.get_bot(OWNER, key))['event_bindings']
        assert [route['target_uuid'] for route in routes] == [pipeline['uuid']] * 2
        assert all(route['enabled'] and route['event_pattern'] == 'message.received' for route in routes)
        assert [route['filters'] for route in routes] == [
            [{'field': 'chat_type', 'operator': 'eq', 'value': 'person'}],
            [
                {'field': 'chat_type', 'operator': 'eq', 'value': 'group'},
                {'field': 'is_at_bot', 'operator': 'eq', 'value': True},
            ],
        ]


async def test_new_bot_prefers_existing_default_and_ignores_legacy_pipeline_columns(service):
    for day, name in enumerate(('default', 'recent'), 1):
        await service.ap.persistence_mgr.execute_async(
            sa.insert(LegacyPipeline).values(
                uuid=name,
                workspace_uuid=OWNER.workspace_uuid,
                name=name,
                description='',
                for_version='4.12',
                config={},
                stages=[],
                created_at=datetime(2026, 1, day),
                is_default=name == 'default',
            )
        )
    payload = {
        'name': 'New Bot',
        'adapter': 'telegram',
        'adapter_config': {},
        'workspace_uuid': OTHER.workspace_uuid,
        'use_pipeline_uuid': 'recent',
        'use_pipeline_name': 'ignored',
    }
    original = deepcopy(payload)
    key = await service.create_bot(OWNER, payload)
    assert UUID(key).version == 4 and payload == original
    row = await service.get_bot(OWNER, key)
    assert row['workspace_uuid'] == OWNER.workspace_uuid
    assert row['name'] == 'New Bot' and row['description'] == ''
    assert row['plugin_processors'] == []
    assert [r['target_uuid'] for r in row['event_bindings']] == ['default', 'default']
    assert len(await service.ap.pipeline_service.get_pipelines(OWNER)) == 2
    assert await runtime(service, key) is None


async def test_manual_route_and_its_status_survive_without_an_active_adapter(service):
    route = {
        'id': 'manual',
        'event_pattern': 'message.received',
        'target_type': 'discard',
        'target_uuid': '',
        'filters': [{'field': 'chat_id', 'operator': 'eq', 'value': 'group-1'}],
        'priority': 10,
        'enabled': False,
        'description': 'Manual',
        'order': 0,
    }
    key = await create(service, event_bindings=[route])
    assert (await service.get_bot(OWNER, key))['event_bindings'] == [route]
    assert await service.ap.pipeline_service.get_pipelines(OWNER) == []
    assert await service.list_event_logs(OWNER, key, -1, 10) == ([], 0)
    status = await service.list_event_route_statuses(OWNER, key)
    (saved,) = status['routes']
    assert saved['binding_id'] == 'manual' and saved['current'] and not saved['enabled']
    assert saved['event_pattern'] == route['event_pattern'] and saved['target_type'] == 'discard'
    assert saved['last_status'] is None and saved['counts_24h'] == {'ai': 0, 'command': 0, 'plugin': 0, 'policy': 0}
    assert status['unmatched_events'] == status['stale_routes'] == []


async def test_quota_listing_and_configuration_visibility_are_workspace_scoped(service):
    service.ap.instance_config.data['system']['limitation']['max_bots'] = 2
    assert await service.get_bots(OWNER) == []
    peer = await create(service, OTHER, name='Peer')
    first = await create(service, name='First', adapter_config={'token': 'private'})
    second = await create(service, name='Second')
    with pytest.raises(ValueError, match='Maximum number of bots'):
        await create(service, enable=True)
    rows = await service.get_bots(OWNER)
    assert {row['uuid']: row['name'] for row in rows} == {first: 'First', second: 'Second'}
    assert all('adapter_config' not in row for row in rows)
    assert 'adapter_config' not in await service.get_bot(OWNER, first)
    configs = {row['uuid']: row['adapter_config'] for row in await service.get_bots(OWNER, include_secret=True)}
    assert configs == {first: {'token': 'private'}, second: {}}
    assert await service.get_bot(OWNER, peer, include_secret=True) is None
    with pytest.raises(WorkspaceNotFoundError):
        await service.get_runtime_bot_info(OWNER, peer)


async def test_basic_edits_keep_the_adapter_and_reject_stale_updates(service):
    neighbor = await create(service, name='Neighbor')
    key = await create(service, enable=True)
    active = await runtime(service, key)
    prior = await service.get_bot(OWNER, key)
    revision = await service.update_bot(
        OWNER,
        key,
        {
            'uuid': neighbor,
            'workspace_uuid': OTHER.workspace_uuid,
            'name': 'Edited',
            'description': 'Changed',
            'use_pipeline_uuid': 'ignored',
            'use_pipeline_name': 'legacy',
        },
        expected_revision=prior['config_revision'],
    )
    with pytest.raises(ConfigConflict):
        await service.update_bot(OWNER, key, {'name': 'Stale'}, expected_revision=prior['config_revision'])
    saved = await service.get_bot(OWNER, key)
    assert saved['config_revision'] == revision and saved['event_bindings'] == prior['event_bindings']
    assert (await service.get_bot(OWNER, neighbor))['name'] == 'Neighbor'
    current = await runtime(service, key)
    assert current.adapter is active.adapter
    assert saved['name'] == current.bot_entity.name == 'Edited'
    assert saved['description'] == current.bot_entity.description == 'Changed'


async def test_delete_removes_only_the_selected_bot_and_its_runtime(service):
    neighbor = await create(service, name='Keep')
    key = await create(service, enable=True)
    with pytest.raises(WorkspaceNotFoundError, match='Bot not found'):
        await service.delete_bot(OTHER, key)
    assert await runtime(service, key) is not None
    await service.delete_bot(OWNER, key)
    assert await service.get_bot(OWNER, key) is None
    assert await runtime(service, key) is None
    assert [row['uuid'] for row in await service.get_bots(OWNER)] == [neighbor]


async def test_failed_apply_keeps_bot_saved_visible_and_retryable(service):
    with pytest.raises(BotApplyError, match='Invalid token') as failure:
        await create(service, enable=True, adapter_config={'token': 'invalid-original'})
    key = failure.value.bot_uuid
    assert UUID(key).version == 4 and 'invalid-original' not in str(failure.value)
    assert (await service.get_bot(OWNER, key, include_secret=True))['adapter_config'] == {'token': 'invalid-original'}
    assert await service.get_bot(OTHER, key) is None
    with pytest.raises(BotApplyError) as retry:
        await service.update_bot(OWNER, key, {'adapter_config': {'token': 'invalid-retry'}})
    assert retry.value.bot_uuid == key and 'invalid-retry' not in str(retry.value)
    assert (await service.get_bot(OWNER, key, include_secret=True))['adapter_config'] == {'token': 'invalid-retry'}
    await service.update_bot(OWNER, key, {'adapter_config': {'token': 'working'}})
    assert (await service.get_bot(OWNER, key, include_secret=True))['adapter_config'] == {'token': 'working'}
    assert [row['uuid'] for row in await service.get_bots(OWNER)] == [key]
    assert (await runtime(service, key)).adapter_status == 'running'


@pytest.mark.parametrize('field', ['name', 'description'])
async def test_text_limit_applies_before_create_and_update(service, field):
    value = '机' * 255
    with pytest.raises(ValueError, match=f'bot_data.{field} must be at most 255 characters'):
        await create(service, **{field: value + 'x'})
    assert await service.get_bots(OWNER) == []
    key = await create(service, **{field: value})
    with pytest.raises(ValueError, match=f'bot_data.{field} must be at most 255 characters'):
        await service.update_bot(OWNER, key, {field: value + 'x'})
    assert (await service.get_bot(OWNER, key))[field] == value


@pytest.mark.parametrize('adapter', ['http_bot', 'wecom', 'telegram'])
async def test_runtime_urls_follow_adapter_manifest(service, adapter):
    key = await create(service, adapter=adapter)
    values = (await service.get_runtime_bot_info(OWNER, key))['adapter_runtime_values']
    if adapter == 'telegram':
        assert values['webhook_url'] is values['webhook_full_url'] is values['extra_webhook_full_url'] is None
    else:
        assert values['webhook_url'] == f'/bots/{key}'
        assert values['webhook_full_url'] == f'https://bots.invalid/bots/{key}'
        assert values['extra_webhook_full_url'] == f'https://extra.invalid/bots/{key}'


async def test_reconnecting_bot_reports_account_and_recent_event_window(service):
    key = await create(service, enable=True)
    bot = await runtime(service, key)
    bot.adapter_reconnecting(bot.adapter)
    values = (await service.get_runtime_bot_info(OWNER, key))['adapter_runtime_values']
    assert values['status'] == 'retrying'
    assert values['last_error'] == 'connection lost'
    assert values['bot_account_id'] == 'runtime-account'
    for text in ('old', 'middle', 'latest'):
        await bot.logger.info(text, no_throw=False)
    logs, count = await service.list_event_logs(OWNER, key, -1, 2)
    assert [row['text'] for row in logs] == ['middle', 'latest']
    assert count == 3


@pytest.mark.parametrize(('target', 'target_id'), [('group', 123), ('person', 'user-456')])
async def test_outbound_delivery_preserves_sdk_content_and_target(service, target, target_id):
    key = await create(service, enable=True)
    adapter = (await runtime(service, key)).adapter
    chain = MessageChain([Plain(text='Hello')])
    await service.send_message(OWNER, key, target, target_id, chain.model_dump())
    (sent,) = adapter.get_outbound_messages()
    assert (sent['target_type'], sent['target_id']) == (target, str(target_id))
    assert isinstance(sent['message'], MessageChain) and sent['message'].model_dump() == chain.model_dump()


async def test_invalid_outbound_requests_never_reach_the_adapter(service):
    key = await create(service, enable=True)
    adapter = (await runtime(service, key)).adapter
    with pytest.raises(Exception, match='Invalid message_chain format'):
        await service.send_message(OWNER, key, 'person', '1', {'invalid': 'format'})
    assert not adapter.get_outbound_messages()
    await service.update_bot(OWNER, key, {'enable': False})
    with pytest.raises(Exception, match='Bot not found'):
        await service.send_message(OWNER, key, 'person', '1', MessageChain([Plain(text='hi')]).model_dump())


async def test_signed_test_message_crosses_the_http_ingress(service, monkeypatch):
    received = []

    async def accept(request):
        received.append((request.path, request.headers, await request.read()))
        return web.json_response({'code': 0, 'data': {'accepted_message_id': 'in-message'}}, status=202)

    ingress = web.Application()
    ingress.router.add_post('/bots/{key}', accept)
    config = {'signature_required': True, 'inbound_secret': 'test-secret'}
    key = await create(service, adapter='http_bot', enable=True, adapter_config=config)
    async with TestServer(ingress, host='127.0.0.1') as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(httpclient, 'get_session', lambda: session)
        service.ap.instance_config.data['api']['port'] = server.port
        result = await service.send_http_bot_test_message(OWNER, key, ' hello ')
    assert result['accepted_message_id'] == 'in-message'
    ((path, headers, body),) = received
    assert path == f'/bots/{key}'
    assert json.loads(body)['message'] == [{'type': 'Plain', 'text': 'hello'}]
    timestamp = headers['X-LB-Timestamp']
    assert timestamp
    digest = hmac.new(b'test-secret', timestamp.encode() + b'.' + body, hashlib.sha256).hexdigest()
    assert headers['X-LB-Signature'] == f'sha256={digest}'


async def test_inbound_test_requires_an_http_bot(service):
    key = await create(service, enable=True)
    with pytest.raises(ValueError, match='only available for HTTP Bot'):
        await service.send_http_bot_test_message(OWNER, key, 'hello')
