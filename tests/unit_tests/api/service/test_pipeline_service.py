"""Pipeline service contracts against an in-memory database and a stub runtime."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.platform_tools import default_pipeline_platform_tools
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


pytestmark = pytest.mark.asyncio
WORKSPACE_UUID = 'workspace-a'


@pytest.fixture
async def service():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(LegacyPipeline.__table__.create)
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={'system': {'limitation': {'max_pipelines': -1}}}),
            ver_mgr=SimpleNamespace(get_current_version=lambda: '1.0.0'),
            application_api=SimpleNamespace(_operations={}),
            pipeline_mgr=SimpleNamespace(
                load_pipeline=AsyncMock(),
                remove_pipeline=AsyncMock(),
                prepare_pipeline=AsyncMock(),
                publish_pipeline=Mock(),
            ),
            sess_mgr=SimpleNamespace(session_list=[]),
        )
        ap.persistence_mgr = PersistenceManager(ap)
        ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        ap.bot_service = BotService(ap)
        ap.bot_service.get_bots = AsyncMock(return_value=[])
        yield PipelineService(ap)
    finally:
        await engine.dispose()


async def seed_pipeline(service, pipeline_uuid, **fields):
    row = {
        'uuid': pipeline_uuid,
        'workspace_uuid': WORKSPACE_UUID,
        'name': f'Pipeline {pipeline_uuid}',
        'description': 'Original description',
        'for_version': '1.0.0',
        'stages': ['Stage1', 'Stage2'],
        'config': {'key': 'value'},
        **fields,
    }
    await service.ap.persistence_mgr.execute_async(sa.insert(LegacyPipeline).values(**row))


async def test_metadata_excludes_settings_moved_to_bot_message_policy():
    ap = SimpleNamespace(
        pipeline_config_meta_ai={'ai': {}},
        pipeline_config_meta_speech={'speech': {}},
        pipeline_config_meta_output={'output': {}},
    )
    metadata = await PipelineService(ap).get_pipeline_metadata(WORKSPACE_UUID)
    assert metadata == [{'ai': {}}, {'speech': {}}, {'output': {}}]


async def test_pipeline_list_orders_visible_rows_by_creation_or_update_time(service):
    assert await service.get_pipelines(WORKSPACE_UUID) == []
    # Both sort keys differ from insertion order and from one another.
    for key, created, updated in [('a', 2, 6), ('b', 1, 4), ('c', 3, 5)]:
        await seed_pipeline(service, key, created_at=datetime(2025, 1, created), updated_at=datetime(2025, 1, updated))
    await seed_pipeline(service, 'foreign', workspace_uuid='workspace-b')

    recent = await service.get_pipelines(WORKSPACE_UUID)
    assert [(row['uuid'], row['name']) for row in recent] == [
        ('c', 'Pipeline c'),
        ('a', 'Pipeline a'),
        ('b', 'Pipeline b'),
    ]
    updated = await service.get_pipelines(WORKSPACE_UUID, sort_by='updated_at', sort_order='ASC')
    assert [row['uuid'] for row in updated] == ['b', 'c', 'a']


async def test_get_pipeline_requires_both_uuid_and_workspace(service):
    await seed_pipeline(service, 'other')
    await seed_pipeline(service, 'selected', name='Found Pipeline')
    row = await service.get_pipeline(WORKSPACE_UUID, 'selected')
    assert (row['uuid'], row['name']) == ('selected', 'Found Pipeline')
    assert await service.get_pipeline(WORKSPACE_UUID, 'nonexistent-uuid') is None
    assert await service.get_pipeline('workspace-b', 'selected') is None


@pytest.mark.parametrize('operation', ['create', 'copy'])
async def test_pipeline_limit_rejects_an_extra_write(service, operation):
    service.ap.instance_config.data['system']['limitation']['max_pipelines'] = 2
    await seed_pipeline(service, 'one')
    await seed_pipeline(service, 'two')
    with pytest.raises(ValueError, match='Maximum number of pipelines'):
        if operation == 'copy':
            await service.copy_pipeline(WORKSPACE_UUID, 'one')
        else:
            await service.create_pipeline(WORKSPACE_UUID, {'name': 'New Pipeline'})
    assert {row['uuid'] for row in await service.get_pipelines(WORKSPACE_UUID)} == {'one', 'two'}
    service.ap.pipeline_mgr.load_pipeline.assert_not_awaited()


@pytest.mark.parametrize(('fields', 'default'), [({}, False), ({'config': {}}, False), ({}, True)])
async def test_create_pipeline_applies_defaults_before_loading_runtime(service, fields, default):
    pipeline_id = await service.create_pipeline(WORKSPACE_UUID, {'name': 'New Pipeline', **fields}, default=default)
    row = await service.get_pipeline(WORKSPACE_UUID, pipeline_id, include_secret=True)
    assert uuid.UUID(pipeline_id).version == 4
    assert row['uuid'] == pipeline_id
    assert row['workspace_uuid'] == WORKSPACE_UUID
    assert row['name'] == 'New Pipeline'
    assert row['description'] == ''
    assert row['for_version'] == '1.0.0'
    assert row['is_default'] is default
    assert row['config']['ai']['runner']['group-context'] == 'member'
    assert row['stages'].index('MessageProcessor') < row['stages'].index('SendResponseBackStage')
    service.ap.pipeline_mgr.load_pipeline.assert_awaited_once_with(WORKSPACE_UUID, row)

    prefs = row['extensions_preferences']
    assert prefs == {
        'enable_all_plugins': True,
        'enable_all_mcp_servers': True,
        'plugins': [],
        'mcp_servers': [],
        'mcp_resources': [],
        'mcp_resource_agent_read_enabled': True,
        'allowed_platform_tools': default_pipeline_platform_tools(),
    }
    allowed = prefs['allowed_platform_tools']
    # Pipelines reply automatically. Explicit reply tools stay off by default.
    assert 'event_reply' not in allowed
    assert 'platform_send_message' not in allowed
    assert 'event_get_actor' in allowed
    assert 'platform_get_user_info' in allowed


async def test_update_keeps_protected_fields_and_invalidates_only_affected_conversations(service):
    await seed_pipeline(service, 'target')
    sessions = service.ap.sess_mgr.session_list
    for workspace, pipeline in [(WORKSPACE_UUID, 'target'), (WORKSPACE_UUID, 'other'), ('workspace-b', 'target')]:
        sessions.append(
            SimpleNamespace(workspace_uuid=workspace, using_conversation=SimpleNamespace(pipeline_uuid=pipeline))
        )
    await service.update_pipeline(
        WORKSPACE_UUID,
        'target',
        {
            'uuid': 'replaced',
            'workspace_uuid': 'workspace-b',
            'for_version': 'replaced',
            'stages': ['replaced'],
            'is_default': True,
            'description': 'New description',
        },
    )
    row = await service.get_pipeline(WORKSPACE_UUID, 'target')
    assert row['description'] == 'New description'
    assert row['for_version'] == '1.0.0'
    assert row['stages'] == ['Stage1', 'Stage2']
    assert row['is_default'] is False
    assert sessions[0].using_conversation is None
    assert sessions[1].using_conversation.pipeline_uuid == 'other'
    assert sessions[2].using_conversation.pipeline_uuid == 'target'


async def test_rename_does_not_rewrite_bot_bindings(service):
    await seed_pipeline(service, 'target')
    service.ap.bot_service.update_bot = AsyncMock()
    await service.update_pipeline(WORKSPACE_UUID, 'target', {'name': 'New Name'})
    assert (await service.get_pipeline(WORKSPACE_UUID, 'target'))['name'] == 'New Name'
    service.ap.bot_service.update_bot.assert_not_awaited()


async def test_delete_removes_the_persisted_pipeline_and_its_runtime_once(service):
    await seed_pipeline(service, 'target')
    await seed_pipeline(service, 'other')
    await service.delete_pipeline(WORKSPACE_UUID, 'target')
    assert await service.get_pipeline(WORKSPACE_UUID, 'target') is None
    assert await service.get_pipeline(WORKSPACE_UUID, 'other') is not None
    with pytest.raises(WorkspaceNotFoundError, match='Pipeline not found'):
        await service.delete_pipeline(WORKSPACE_UUID, 'target')
    service.ap.pipeline_mgr.remove_pipeline.assert_awaited_once_with(WORKSPACE_UUID, 'target')


async def test_copy_rejects_missing_or_foreign_pipeline(service):
    with pytest.raises(WorkspaceNotFoundError, match='Pipeline original-uuid not found'):
        await service.copy_pipeline(WORKSPACE_UUID, 'original-uuid')
    await seed_pipeline(service, 'original-uuid', workspace_uuid='workspace-b')
    with pytest.raises(WorkspaceNotFoundError):
        await service.copy_pipeline(WORKSPACE_UUID, 'original-uuid')
    assert await service.get_pipelines(WORKSPACE_UUID) == []


@pytest.mark.parametrize('default', [False, True])
async def test_copy_preserves_settings_without_duplicating_default_status(service, default):
    await seed_pipeline(
        service,
        'original-uuid',
        name='Original Pipeline',
        is_default=default,
        extensions_preferences={'enable_all_plugins': False, 'plugins': ['plugin1']},
    )
    copied_id = await service.copy_pipeline(WORKSPACE_UUID, 'original-uuid')
    copied = await service.get_pipeline(WORKSPACE_UUID, copied_id, include_secret=True)
    assert uuid.UUID(copied_id).version == 4
    assert copied['uuid'] == copied_id
    assert copied['workspace_uuid'] == WORKSPACE_UUID
    assert copied['name'] == 'Original Pipeline (Copy)'
    assert copied['description'] == 'Original description'
    assert copied['stages'] == ['Stage1', 'Stage2']
    assert copied['config'] == {'key': 'value'}
    assert copied['extensions_preferences']['enable_all_plugins'] is False
    assert copied['extensions_preferences']['plugins'] == []
    assert copied['is_default'] is False
    assert (await service.get_pipeline(WORKSPACE_UUID, 'original-uuid'))['is_default'] is default
    service.ap.pipeline_mgr.load_pipeline.assert_awaited_once_with(WORKSPACE_UUID, copied)


async def test_update_extensions_requires_a_visible_pipeline(service):
    with pytest.raises(WorkspaceNotFoundError, match='Pipeline nonexistent-uuid not found'):
        await service.update_pipeline_extensions(WORKSPACE_UUID, 'nonexistent-uuid', [])
    await seed_pipeline(service, 'foreign', workspace_uuid='workspace-b')
    with pytest.raises(WorkspaceNotFoundError):
        await service.update_pipeline_extensions(WORKSPACE_UUID, 'foreign', [])


async def test_editing_plugins_preserves_omitted_mcp_servers_and_resource_access(service):
    resources = [{'server_uuid': 'srv-1', 'uri': 'file:///README.md'}]
    await seed_pipeline(
        service,
        'target',
        extensions_preferences={
            'enable_all_plugins': True,
            'plugins': [],
            'enable_all_mcp_servers': True,
            'mcp_servers': ['existing-server'],
            'mcp_resources': resources,
            'mcp_resource_agent_read_enabled': False,
        },
    )
    plugins = [{'author': 'test', 'name': 'plugin-1'}]
    await service.update_pipeline_extensions(
        WORKSPACE_UUID,
        'target',
        bound_plugins=plugins,
        enable_all_plugins=False,
    )
    prefs = (await service.get_pipeline(WORKSPACE_UUID, 'target'))['extensions_preferences']
    assert prefs['enable_all_plugins'] is False
    assert prefs['plugins'] == [{'author': 'test', 'name': 'plugin-1'}]
    assert prefs['mcp_servers'] == ['existing-server']
    assert prefs['mcp_resources'] == resources
    assert prefs['mcp_resource_agent_read_enabled'] is False

    await service.update_pipeline_extensions(WORKSPACE_UUID, 'target', bound_plugins=[])
    prefs = (await service.get_pipeline(WORKSPACE_UUID, 'target'))['extensions_preferences']
    assert prefs['plugins'] == []
    assert prefs['mcp_servers'] == ['existing-server']
    assert prefs['mcp_resources'] == resources
    assert prefs['mcp_resource_agent_read_enabled'] is False


async def test_update_extensions_sets_mcp_servers(service):
    await seed_pipeline(service, 'target')
    await service.update_pipeline_extensions(
        WORKSPACE_UUID,
        'target',
        bound_plugins=[],
        bound_mcp_servers=['mcp-server-1'],
        enable_all_mcp_servers=False,
    )
    prefs = (await service.get_pipeline(WORKSPACE_UUID, 'target'))['extensions_preferences']
    assert prefs['enable_all_mcp_servers'] is False
    assert prefs['mcp_servers'] == ['mcp-server-1']


async def test_masked_runner_config_round_trip_preserves_stored_secrets(service):
    runner = {
        'webhook-url': 'https://hook.invalid/bearer-secret',
        'headers': {'Authorization': 'Bearer secret'},
        'timeout': 30,
    }
    await seed_pipeline(service, 'pipeline-secret', config={'ai': {'n8n': runner}})
    (visible,) = await service.get_pipelines(WORKSPACE_UUID)
    masked = visible['config']['ai']['n8n']
    assert masked['webhook-url'] == '***'
    assert masked['headers']['Authorization'] == '***'

    masked['timeout'] = 60
    # Clients predating the bot message policy still submit trigger and safety.
    await service.update_pipeline(
        WORKSPACE_UUID,
        'pipeline-secret',
        {'config': {'trigger': {}, 'safety': {}, 'output': {}, 'ai': {'n8n': masked}}},
    )
    stored = await service.get_pipeline(WORKSPACE_UUID, 'pipeline-secret', include_secret=True)
    assert stored['config'] == {'output': {}, 'ai': {'n8n': {**runner, 'timeout': 60}}}


async def test_delete_refused_while_bound_and_nothing_is_removed(service):
    """A pipeline that a Bot still routes to cannot be deleted (LANG-357)."""
    await seed_pipeline(service, 'p-1')
    service.ap.bot_service.get_bots.return_value = [
        {
            'uuid': 'bot-1',
            'name': 'QQ Bot',
            'event_bindings': [{'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': 'p-1'}],
            'plugin_processors': [],
        },
        {'uuid': 'bot-2', 'name': 'Other', 'event_bindings': [], 'plugin_processors': []},
    ]
    with pytest.raises(ApplicationAPIException) as exc_info:
        await service.delete_pipeline(WORKSPACE_UUID, 'p-1')

    assert exc_info.value.error.code == 'resource_in_use'
    assert exc_info.value.error.status_code == 409
    assert exc_info.value.error.details == {'bots': ['QQ Bot']}
    assert 'QQ Bot' in exc_info.value.error.message
    assert await service.get_pipeline(WORKSPACE_UUID, 'p-1') is not None
    service.ap.pipeline_mgr.remove_pipeline.assert_not_awaited()


async def test_unbound_pipeline_and_string_bindings_are_handled(service):
    bot_service = service.ap.bot_service
    bot_service.get_bots.return_value = [
        {
            'uuid': 'bot-1',
            'name': 'Bot',
            # Legacy rows may still hold the JSON-encoded form.
            'event_bindings': json.dumps(
                [{'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': 'p-2'}]
            ),
            'plugin_processors': [{'processor_uuid': 'proc-1', 'enabled': True}],
        }
    ]
    await bot_service.require_processor_unbound(WORKSPACE_UUID, 'p-1')
    with pytest.raises(ApplicationAPIException):
        await bot_service.require_processor_unbound(WORKSPACE_UUID, 'p-2')
    with pytest.raises(ApplicationAPIException):
        await bot_service.require_processor_unbound(WORKSPACE_UUID, 'proc-1')
