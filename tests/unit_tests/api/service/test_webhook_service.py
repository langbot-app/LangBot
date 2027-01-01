"""Webhook catalog behavior with persisted rows in two workspaces."""

from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.authz import WorkspaceRequiredError
from langbot.pkg.api.http.service.webhook import WebhookService
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.webhook import Webhook
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.mgr import PersistenceManager


@pytest.fixture
async def service():
    app = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    engine = create_async_engine('sqlite+aiosqlite://')
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    try:
        async with engine.begin() as connection:
            await connection.exec_driver_sql('PRAGMA foreign_keys=ON')
            for model in (User, Workspace, Webhook):
                await connection.run_sync(model.__table__.create)
            for key in ('a', 'b'):
                await connection.execute(
                    sa.insert(Workspace).values(
                        uuid=key, instance_uuid='instance', name=key, slug=key, source='cloud_projection'
                    )
                )
        yield WebhookService(app)
    finally:
        await engine.dispose()


async def test_directory_and_dispatch_observe_different_views_of_the_same_rows(service):
    with pytest.raises(WorkspaceRequiredError):
        await service.get_webhooks(None)
    assert await service.get_webhooks('a') == []
    assert await service.get_enabled_webhooks('a') == []
    first = await service.create_webhook('  a  ', 'Deploy', 'https://a.invalid/hook')
    other = await service.create_webhook('b', 'Deploy', 'https://b.invalid/hook')
    off = await service.create_webhook('a', 'Build', 'https://a.invalid/build', description='Paused', enabled=False)
    assert first['workspace_uuid'] == 'a' and first['enabled'] and first['description'] == ''
    assert first['url'] == 'https://a.invalid/hook'
    assert other['workspace_uuid'] == 'b'
    assert (off['description'], off['enabled']) == ('Paused', False)
    assert [(row['id'], row['url']) for row in await service.get_webhooks('  a  ')] == [
        (first['id'], '***'),
        (off['id'], '***'),
    ]
    assert await service.get_webhooks('a', include_secret=True) == [first, off]
    assert await service.get_enabled_webhooks('a') == [first]
    assert await service.get_enabled_webhooks('b') == [other]
    assert await service.get_webhook('a', first['id']) == {**first, 'url': '***'}


async def test_update_and_delete_leave_other_workspace_and_unrelated_rows_intact(service):
    original = {'name': 'Deploy', 'url': 'https://a.invalid', 'description': 'first', 'enabled': True}
    row = await service.create_webhook('a', **original)
    neighbor = await service.create_webhook('a', 'other', 'https://a.invalid/other')
    other = await service.create_webhook('b', **original)
    key = row['id']
    assert await service.get_webhook('b', key) is None
    assert not await service.update_webhook('b', key, name='ignored')
    assert not await service.delete_webhook('b', key)
    assert not await service.update_webhook('b', key)
    assert await service.update_webhook('a', key)
    assert await service.get_webhook('a', key, include_secret=True) == row

    edits = [
        {'name': 'Renamed'},
        {'description': 'Manual'},
        {'enabled': False},
        {'url': 'https://a.invalid/new'},
        {'name': 'Final', 'description': '', 'enabled': True, 'url': 'https://a.invalid/end'},
    ]
    for change in edits:
        assert await service.update_webhook('a', key, **change)
        original.update(change)
        stored = await service.get_webhook('a', key, include_secret=True)
        assert {field: stored[field] for field in original} == original
        assert stored['workspace_uuid'] == 'a' and stored['id'] == key

    assert await service.delete_webhook('a', key)
    assert not await service.delete_webhook('a', key)
    assert await service.get_webhook('a', key) is None
    assert await service.get_webhooks('a', include_secret=True) == [neighbor]
    assert await service.get_webhooks('b', include_secret=True) == [other]


async def test_editing_a_masked_webhook_can_preserve_replace_and_clear_the_url(service):
    with pytest.raises(ValueError, match='Masked secret has no existing value'):
        await service.create_webhook('a', 'Deploy', '***')
    assert not await service.get_webhooks('a')
    key = (await service.create_webhook('a', 'Deploy', 'https://a.invalid'))['id']
    masked = (await service.get_webhook('a', key))['url']
    for value, expected in [
        (masked, 'https://a.invalid'),
        ('https://a.invalid/new', 'https://a.invalid/new'),
        ('', ''),
    ]:
        assert await service.update_webhook('a', key, url=value)
        assert (await service.get_webhook('a', key, include_secret=True))['url'] == expected


async def test_creation_cap_counts_disabled_rows_and_dispatch_cap_applies_after_filtering(service):
    await service.create_webhook('a', 'off', 'https://a.invalid/off', enabled=False)
    keys = [
        (await service.create_webhook('a', name, 'https://a.invalid/' + name))['id'] for name in ('one', 'two', 'three')
    ]
    service.ap.instance_config.data = {'webhooks': {'max_per_workspace': 2}}
    assert [w['id'] for w in await service.get_enabled_webhooks('a')] == keys[:2]
    assert len(await service.get_webhooks('a')) == 4
    await service.create_webhook('b', 'off', 'https://b.invalid/off', enabled=False)
    await service.create_webhook('b', 'live', 'https://b.invalid')
    with pytest.raises(ValueError, match=r'Maximum number of webhooks \(2\) reached'):
        await service.create_webhook('b', 'extra', 'https://b.invalid/extra')
    assert len(await service.get_webhooks('b')) == 2


def test_delivery_limit_is_bounded_even_with_invalid_configuration():
    config = {}
    service = WebhookService(SimpleNamespace(instance_config=SimpleNamespace(data={'webhooks': config})))
    assert service.max_per_workspace() == 16
    for raw, expected in [(999999, 64), (0, 1), ('invalid', 16)]:
        config['max_per_workspace'] = raw
        assert service.max_per_workspace() == expected
