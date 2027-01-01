"""Exercise the foundation without HTTP, with independent SQLite readback."""

import dataclasses
import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException, Input, Operation
from langbot.pkg.api.authz import Permission
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.apikey import ApiKeyService
from langbot.pkg.api.http.service.webhook import WebhookService
from langbot.pkg.entity.persistence.apikey import ApiKey
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.webhook import Webhook
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workspace.service import WorkspaceService


def context(workspace='workspace-a', permissions=frozenset(Permission), generation=1):
    return RequestContext(
        instance_uuid='foundation-instance',
        placement_generation=generation,
        request_id='test-request',
        auth_type='api-key',
        principal=PrincipalContext(PrincipalType.API_KEY, api_key_uuid='test-key'),
        workspace=WorkspaceContext(workspace, None, None, frozenset(permissions)),
    )


@pytest.fixture
async def foundation(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "foundation.db"}')
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
            await connection.execute(
                sa.insert(Workspace),
                [
                    {
                        'uuid': name,
                        'instance_uuid': 'foundation-instance',
                        'name': name,
                        'slug': name,
                        'source': 'cloud_projection',
                    }
                    for name in ('workspace-a', 'workspace-b')
                ],
            )
            await connection.execute(
                sa.insert(WorkspaceExecutionState),
                [
                    {
                        'workspace_uuid': name,
                        'instance_uuid': 'foundation-instance',
                        'active_generation': 1,
                        'source': 'cloud',
                    }
                    for name in ('workspace-a', 'workspace-b')
                ],
            )
        ap = SimpleNamespace(instance_config=SimpleNamespace(data={}), logger=logging.getLogger('foundation'))
        ap.persistence_mgr = PersistenceManager(ap)
        ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        ap.workspace_service = WorkspaceService(ap, instance_uuid='foundation-instance')
        ap.webhook_service = WebhookService(ap)
        ap.apikey_service = ApiKeyService(ap)
        api = ApplicationAPI(ap)
        yield api, ap, engine
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.p0_permissions
@pytest.mark.contract('permission_workspace_isolation')
async def test_session_push_workspace_isolation(foundation):
    from langbot.pkg.api.http.service.session_push import SessionPushService
    from langbot.pkg.entity.persistence.bot import Bot
    from langbot.pkg.workspace.errors import WorkspaceNotFoundError

    api, ap, engine = foundation
    ap.instance_config.data['api'] = {'webhook_prefix': 'https://core.example'}
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(Bot).values(
                uuid='bot-a',
                workspace_uuid='workspace-a',
                name='A',
                description='',
                adapter='http_bot',
                adapter_config={},
            )
        )
    service = SessionPushService(ap)
    payload = dict(
        name='CI',
        session_id='groupmember_4_team_Ada',
        target_type='group',
        target_id='member',
        keywords=[],
        secret_enabled=True,
    )
    prefix = 'bot.push_webhook.'
    bot = {'bot_uuid': 'bot-a'}
    viewer_context = context(permissions={Permission.RESOURCE_VIEW})
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute(prefix + 'create', viewer_context, {**bot, 'config': payload})
    assert denied.value.error.status_code == 403
    row = await api.execute(prefix + 'create', context(), {**bot, 'config': payload})
    assert row['target_id'] == 'team'
    assert row['secret'] and row['url'].startswith('https://core.example/')
    key = {**bot, 'hook_uuid': row['uuid']}
    for actor in (context(), viewer_context):
        [metadata] = await api.execute(prefix + 'list', actor, bot)
        assert (metadata['url'], metadata['secret'], metadata['credentials_visible']) == (None, None, False)
    updated = await api.execute(prefix + 'update', context(), {**key, 'changes': {'enabled': False}})
    assert not updated['enabled'] and updated['secret'] == row['secret']
    assert not (await api.execute(prefix + 'test', context(), key))['ok']
    rotated = await api.execute(prefix + 'rotate', context(), {**key, 'reset_secret': True})
    assert rotated['secret'] != row['secret'] and rotated['url'] != row['url']
    (viewer,) = await service.list(context(), 'bot-a', row['session_id'], False)
    assert not viewer['credentials_visible'] and viewer['url'] is None and viewer['secret'] is None
    other = context('workspace-b')
    with pytest.raises(WorkspaceNotFoundError):
        await service.list(other, 'bot-a', None, True)
    with pytest.raises(WorkspaceNotFoundError):
        await service.create(other, 'bot-a', payload.copy())
    with pytest.raises(WorkspaceNotFoundError):
        await service.change(other, 'bot-a', row['uuid'], {'enabled': False})
    with pytest.raises(WorkspaceNotFoundError):
        await service.delete(other, 'bot-a', row['uuid'])
    await api.execute(prefix + 'delete', context(), key)
    assert await api.execute(prefix + 'list', context(), bot) == []


@pytest.mark.asyncio
@pytest.mark.p0_permissions
@pytest.mark.contract('permission_workspace_isolation')
async def test_webhook_lifecycle_secrets_and_workspace_isolation(foundation):
    api, _, engine = foundation
    created = await api.execute(
        'webhook.create', context(), {'name': 'same-name', 'url': 'https://example.test/?token=private'}
    )
    other = await api.execute(
        'webhook.create', context('workspace-b'), {'name': 'same-name', 'url': 'https://other.test/'}
    )
    assert created['id'] != other['id']
    viewer = context(permissions={Permission.RESOURCE_VIEW})
    assert (await api.execute('webhook.list', viewer, {}))[0]['url'] == '***'
    with pytest.raises(ApplicationAPIException) as denied:
        await api.execute('webhook.get', viewer, {'webhook_id': created['id'], 'include_secret': True})
    assert denied.value.error.code == 'permission_denied'
    with pytest.raises(ApplicationAPIException) as missing:
        await api.execute('webhook.get', context('workspace-b'), {'webhook_id': created['id']})
    assert missing.value.error.code == 'resource_not_found'
    await api.execute('webhook.update', context(), {'webhook_id': created['id'], 'name': 'renamed', 'url': '***'})
    async with engine.connect() as connection:
        row = (await connection.execute(sa.select(Webhook).where(Webhook.id == created['id']))).mappings().one()
        assert row['workspace_uuid'] == 'workspace-a'
        assert row['name'] == 'renamed'
        assert row['url'] == 'https://example.test/?token=private'
    assert await api.execute('webhook.delete', context(), {'webhook_id': created['id']}) is True
    assert await api.execute('webhook.list', context(), {}) == []
    assert len(await api.execute('webhook.list', context('workspace-b'), {})) == 1


@pytest.mark.asyncio
async def test_key_grants_are_persisted_without_secret_or_escalation(foundation):
    api, _, engine = foundation
    limited = context(permissions={Permission.API_KEY_MANAGE, Permission.RESOURCE_VIEW})
    with pytest.raises(ApplicationAPIException) as error:
        await api.execute('api_key.create', limited, {'name': 'escalation', 'scopes': ['resource.manage']})
    assert error.value.error.code == 'permission_denied'
    created = await api.execute('api_key.create', limited, {'name': 'reader', 'scopes': ['resource.view']})
    empty = await api.execute('api_key.create', limited, {'name': 'empty', 'scopes': []})
    async with engine.connect() as connection:
        rows = (await connection.execute(sa.select(ApiKey))).mappings().all()
        assert len(rows) == 2
        assert rows[0]['key_hash'] == hashlib.sha256(created['key'].encode()).hexdigest()
        assert rows[0]['scopes'] == ['resource.view']
        assert rows[1]['scopes'] == []
    listed = await api.execute('api_key.list', limited, {})
    assert all('key' not in row and 'key_hash' not in row for row in listed)
    assert empty['key'] != created['key']


@pytest.mark.asyncio
async def test_untrusted_fields_stale_placement_and_wrong_instance_fail_before_write(foundation):
    api, _, engine = foundation
    for payload in (
        {'name': 'bad', 'url': 'secret://private', 'workspace_uuid': 'workspace-b'},
        {'name': 'bad', 'url': 'secret://private', 'enabled': 'false'},
    ):
        with pytest.raises(ApplicationAPIException) as error:
            await api.execute('webhook.create', context(), payload)
        assert error.value.error.code == 'invalid_input'
        assert 'secret://private' not in str(error.value)
    with pytest.raises(ApplicationAPIException) as stale:
        await api.execute('webhook.create', context(generation=2), {'name': 'stale', 'url': 'https://example.test/'})
    assert stale.value.error.code == 'workspace_unavailable'
    with pytest.raises(ApplicationAPIException) as wrong_instance:
        await api.execute('webhook.list', dataclasses.replace(context(), instance_uuid='other-instance'), {})
    assert wrong_instance.value.error.code == 'invalid_authentication'
    async with engine.connect() as connection:
        assert (await connection.execute(sa.select(sa.func.count()).select_from(Webhook))).scalar_one() == 0


@pytest.mark.asyncio
async def test_every_registered_operation_denies_missing_permission():
    api = ApplicationAPI(SimpleNamespace())
    for spec in api._operations.values():
        principal = PrincipalContext(PrincipalType.ACCOUNT, account_uuid='user')
        denied_context = dataclasses.replace(context(permissions=set()), principal=principal)
        with pytest.raises(ApplicationAPIException) as error:
            if spec.streaming:
                await anext(api.stream(spec.operation_id, denied_context, {}))
            else:
                await api.execute(spec.operation_id, denied_context, {})
        assert error.value.error.code == 'permission_denied', spec.operation_id
        spec.as_dict()


@pytest.mark.asyncio
async def test_invalid_output_fails_and_cancellation_propagates(foundation):
    import asyncio

    _, ap, _ = foundation
    handler = AsyncMock(return_value='not-an-object')
    api = ApplicationAPI(ap, operations=[Operation('example', Permission.RESOURCE_VIEW, handler, Input, dict)])
    with pytest.raises(ApplicationAPIException) as error:
        await api.execute('example', context(), {})
    assert error.value.error.code == 'invalid_output'
    handler.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await api.execute('example', context(), {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'fields', [{'name': 'Edited'}, {'name': 'Edited', 'config': {}, 'supported_event_patterns': ['*']}]
)
async def test_unconfigured_event_processor_can_be_edited_without_subscribing(foundation, fields):
    from langbot.pkg.api.http.service.agent import AgentService

    api, ap, _ = foundation
    ap.agent_service = AgentService(ap)
    created = await api.execute('agent.create', context(), {'agent_data': {'name': 'Draft', 'kind': 'event_processor'}})
    identity = {'agent_uuid': created['uuid']}
    await api.execute('agent.update', context(), {**identity, 'agent_data': fields})
    saved = await api.execute('agent.get', context(), identity)
    assert saved['name'] == 'Edited'
    assert saved['config'] == {}
    assert saved['component_ref'] is None
    assert saved['supported_event_patterns'] == []
