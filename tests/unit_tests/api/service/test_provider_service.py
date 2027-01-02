"""Provider edits, discovery and ownership through the service and the running catalog."""

from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.persistence.model import ModelProvider
from langbot.pkg.persistence.mgr import PersistenceMode
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.unit_tests.api.service.model_catalog import CTX, FAMILIES, LocalRequester, model_catalog  # noqa: F401

pytestmark = pytest.mark.asyncio
URL = 'https://api.example.invalid/v1'
SPACE = '00000000-0000-0000-0000-000000000000'
SYSTEM_REQUESTER = 'space-chat-completions'


async def add(catalog, name='Main', **fields):
    return await catalog.provider_service.create_provider(
        CTX, {'name': name, 'requester': 'local', 'base_url': URL, **fields}
    )


async def test_create_lists_only_owned_providers_and_loads_normalized_keys(catalog):
    service = catalog.provider_service
    assert await service.get_providers(CTX) == []
    key = await add(catalog, uuid='from-client', workspace_uuid='other', api_keys=[' first ', '', 'second', 'first'])
    assert UUID(key).version == 4
    (public,) = await service.get_providers(CTX)
    assert (public['uuid'], public['name'], public['api_keys']) == (key, 'Main', ['***', '***'])
    assert await service.get_providers('other') == []
    assert await service.get_provider('other', key) is None
    runtime = await catalog.model_mgr.get_provider_by_uuid(CTX, key)
    assert runtime.provider_entity.api_keys == ['first', 'second']


@pytest.mark.parametrize('encoded, expected', [('["one","two"]', ['one', 'two']), ('not-json', [])])
async def test_legacy_key_strings_read_consistently_in_list_and_detail(catalog, encoded, expected):
    await catalog.persistence_mgr.execute_async(
        sa.insert(ModelProvider).values(
            uuid='old',
            workspace_uuid=CTX.workspace_uuid,
            name='Legacy',
            requester='local',
            base_url=URL,
            api_keys=encoded,
        )
    )
    service = catalog.provider_service
    (row,) = await service.get_providers(CTX, include_secret=True)
    detail = await service.get_provider(CTX, 'old', include_secret=True)
    assert detail['api_keys'] == row['api_keys'] == expected


@pytest.mark.parametrize(
    'invalid, error',
    [
        ([], 'JSON object required'),
        ({'requester': {}}, 'requester'),
        ({'name': []}, 'name'),
        ({'base_url': {}}, 'base_url'),
        ({'api_keys': True}, 'api_keys'),
    ],
)
async def test_invalid_input_is_rejected_on_create_and_update(invalid, error):
    service = ModelProviderService(SimpleNamespace())
    payload = {'requester': 'local', **invalid} if isinstance(invalid, dict) else invalid
    with pytest.raises(ValueError, match=error):
        await service.create_provider(CTX, payload)
    with pytest.raises(ValueError, match=error):
        await service.update_provider(CTX, 'id', invalid)


@pytest.mark.parametrize('fields', [{}, {'requester': ' '}])
async def test_new_provider_requires_a_requester(fields):
    with pytest.raises(ValueError, match='requester is required'):
        await ModelProviderService(SimpleNamespace()).create_provider(CTX, fields)


async def test_edit_changes_only_the_selected_provider_and_rejects_stale_writes(catalog):
    service = catalog.provider_service
    untouched = await add(catalog, 'Neighbor')
    key = await add(catalog, config_revision='forged')
    original = await service.get_provider(CTX, key)
    revision = original['config_revision']
    assert revision != 'forged'
    saved = await service.update_provider(
        CTX,
        key,
        {'name': 'Published', 'uuid': untouched, 'workspace_uuid': 'other', 'config_revision': 'client'},
        expected_revision=revision,
    )
    assert saved and saved not in (revision, 'client')
    with pytest.raises(ConfigConflict):
        await service.update_provider(
            CTX, key, {'name': 'Stale', 'config_revision': 'forged'}, expected_revision=revision
        )
    row = await service.get_provider(CTX, key)
    assert (row['name'], row['config_revision']) == ('Published', saved)
    assert (await service.get_provider(CTX, untouched))['name'] == 'Neighbor'
    assert (await catalog.model_mgr.get_provider_by_uuid(CTX, key)).provider_entity.name == 'Published'


async def test_concurrent_deletion_during_reload_reports_not_found(catalog, monkeypatch):
    service = catalog.provider_service
    key = await add(catalog)
    reload = catalog.model_mgr.reload_provider

    async def delete_first(context, provider_uuid):
        await catalog.persistence_mgr.execute_async(sa.delete(ModelProvider).where(ModelProvider.uuid == provider_uuid))
        await reload(context, provider_uuid)

    monkeypatch.setattr(catalog.model_mgr, 'reload_provider', delete_first)
    with pytest.raises(WorkspaceNotFoundError, match='Provider not found'):
        await service.update_provider(CTX, key, {'name': 'Edited'})
    assert await service.get_provider(CTX, key) is None


async def test_editing_masked_credentials_keeps_original_url_and_key_positions(catalog):
    service = catalog.provider_service
    url = 'https://user:password@api.example.invalid/v1?access_token=token&region=sg'
    key = await add(catalog, api_keys=['first', 'second'], base_url=url)
    public = await service.get_provider(CTX, key)
    assert public['base_url'] == 'https://***@api.example.invalid/v1?access_token=***&region=sg'
    assert public['api_keys'] == ['***', '***']
    await service.update_provider(CTX, key, {'api_keys': ['***', 'replacement'], 'base_url': public['base_url']})
    with pytest.raises(ValueError, match='no existing value'):
        await service.update_provider(CTX, key, {'api_keys': ['***', '***', '***']})
    current = await service.get_provider(CTX, key, include_secret=True)
    assert (current['base_url'], current['api_keys']) == (url, ['first', 'replacement'])
    assert (await catalog.model_mgr.get_provider_by_uuid(CTX, key)).provider_entity.api_keys == current['api_keys']


async def test_inline_providers_match_normalized_keys_and_endpoint_within_one_workspace(catalog):
    find = catalog.provider_service.find_or_create_provider
    key = await find(CTX, 'local', URL, ['one', 'two'])
    assert (await catalog.provider_service.get_provider(CTX, key))['name'] == 'api.example.invalid'
    assert await find(CTX, 'local', URL, ['two', ' one ', 'two']) == key
    different_endpoint = await find(CTX, 'local', URL + '/other', ['one', 'two'])
    different_keys = await find(CTX, 'local', URL, ['one'])
    other_workspace = await find('other', 'local', URL, ['one', 'two'])
    assert len({key, different_endpoint, different_keys, other_workspace}) == 4


async def test_space_key_rotation_only_affects_the_space_provider(catalog):
    service = catalog.provider_service
    await catalog.persistence_mgr.execute_async(
        sa.insert(ModelProvider).values(
            uuid=SPACE,
            workspace_uuid=CTX.workspace_uuid,
            name='Space',
            requester='local',
            base_url=URL,
            api_keys=['old'],
        )
    )
    neighbor = await add(catalog, api_keys=['other'])
    with pytest.raises(WorkspaceNotFoundError):
        await service.update_space_model_provider_api_keys('other', 'wrong')
    await service.update_space_model_provider_api_keys(CTX, 'new')
    assert (await service.get_provider(CTX, SPACE, include_secret=True))['api_keys'] == ['new']
    assert (await service.get_provider(CTX, neighbor, include_secret=True))['api_keys'] == ['other']
    assert (await catalog.model_mgr.get_provider_by_uuid(CTX, SPACE)).provider_entity.api_keys == ['new']


async def test_counts_and_scan_status_distinguish_model_families_and_providers(catalog):
    class Directory(LocalRequester):
        async def scan_models(self, api_key=None):
            assert api_key == 'catalog-key'
            return [{'id': 'shared', 'type': kind} for _, kind, _ in FAMILIES] + [
                {'name': 'llm-0', 'supports_web_search': True},
                {'name': 'elsewhere', 'supports_url_context': True},
            ]

    catalog.model_mgr.requester_dict['local'] = Directory
    service = catalog.provider_service
    key = await add(catalog, api_keys=['catalog-key'])
    other = await add(catalog, 'Other')
    expected = {'llm_count': 1, 'embedding_count': 2, 'rerank_count': 3, 'asr_count': 4, 'tts_count': 5}
    assert await service.get_provider_model_counts(CTX, key) == dict.fromkeys(expected, 0)
    for service_type, kind, entity in FAMILIES:
        attr = 'llm_model_service' if kind == 'llm' else f'{kind}_models_service'
        setattr(catalog, attr, service_type(catalog))
        names = [f'{kind}-{i}' for i in range(expected[kind + '_count'])]
        if kind in ('embedding', 'rerank', 'tts'):
            names[0] = 'shared'
        for name in names:
            await catalog.persistence_mgr.execute_async(
                sa.insert(entity).values(
                    uuid=f'{kind}-{name}', workspace_uuid=CTX.workspace_uuid, provider_uuid=key, name=name
                )
            )
    await catalog.llm_model_service.create_llm_model(
        CTX, {'provider_uuid': other, 'name': 'elsewhere'}, auto_set_to_default_pipeline=False
    )
    assert await service.get_provider_model_counts(CTX, key) == expected
    scanned = (await service.scan_provider_models(CTX, key))['models']
    assert [row['name'] for row in scanned if row['supports_web_search']] == ['llm-0']
    assert [row['name'] for row in scanned if row['supports_url_context']] == ['elsewhere']
    assert sorted((row['type'], row['name'], row['already_added']) for row in scanned) == [
        ('asr', 'shared', False),
        ('embedding', 'shared', True),
        ('llm', 'elsewhere', False),
        ('llm', 'llm-0', True),
        ('llm', 'shared', False),
        ('rerank', 'shared', True),
        ('tts', 'shared', True),
    ]
    assert (await service.scan_provider_models(CTX, key, 'rerank'))['models'] == [
        row for row in scanned if row['type'] == 'rerank'
    ]


async def test_scan_distinguishes_unknown_and_unsupported_providers(catalog):
    key = await add(catalog)
    with pytest.raises(WorkspaceNotFoundError):
        await catalog.provider_service.scan_provider_models('other', key)
    with pytest.raises(ValueError, match='does not support model scanning'):
        await catalog.provider_service.scan_provider_models(CTX, key)


async def test_cloud_reserves_the_system_provider_while_oss_allows_it(catalog):
    service = catalog.provider_service
    catalog.model_mgr.requester_dict[SYSTEM_REQUESTER] = LocalRequester
    catalog.model_mgr.requester_components.append(
        SimpleNamespace(metadata=SimpleNamespace(name=SYSTEM_REQUESTER), spec={})
    )
    key = await add(catalog, requester=SYSTEM_REQUESTER)
    catalog.persistence_mgr.mode = PersistenceMode.CLOUD_RUNTIME
    async with catalog.persistence_mgr.tenant_scope(CTX.workspace_uuid):
        with pytest.raises(ValueError, match='reserved'):
            await add(catalog, requester=SYSTEM_REQUESTER)
        with pytest.raises(ValueError, match='reserved'):
            await service.find_or_create_provider(CTX, SYSTEM_REQUESTER, URL, [])
        with pytest.raises(ValueError, match='managed by Cloud'):
            await service.update_provider(CTX, key, {'name': 'Renamed'})
        with pytest.raises(ValueError, match='managed by Cloud'):
            await service.delete_provider(CTX, key)
        assert (await service.get_provider(CTX, key))['name'] == 'Main'
