from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.command.cmdmgr import CommandManager
from langbot.pkg.command.permissions import normalize_permissions
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from langbot.pkg.storage.providers.localstorage import LocalStorageProvider, _safe_resolve
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes, Session


def test_command_actor_id_prefers_sender_and_rejects_blank_group_identity():
    assert CommandManager._command_actor_id('group', 'group-1', '  user-1  ') == 'user-1'
    assert CommandManager._command_actor_id(LauncherTypes.PERSON, 'person-1') == 'person-1'
    assert CommandManager._command_actor_id('group', 'group-1', '   ') is None
    assert CommandManager._command_actor_id('person', '   ') is None


@pytest.mark.asyncio
async def test_build_context_shifts_only_the_command_token_and_preserves_empty_argument():
    manager = CommandManager(SimpleNamespace())
    session = Session(
        launcher_type=LauncherTypes.PERSON,
        launcher_id='test-user',
        sender_id='test-user',
    )

    context = await manager.build_context(
        command_text='draw  cat',
        full_command_text='/draw  cat',
        session=session,
        instance_uuid='fixture-instance',
        workspace_uuid='fixture-workspace',
        placement_generation=1,
        query_id=42,
        query_uuid='fixture-query-uuid',
        bot_uuid='fixture-bot',
        launcher_type='person',
        launcher_id='test-user',
        is_admin=False,
    )

    assert context.command == context.crt_command == 'draw'
    assert context.params == ['draw', '', 'cat']
    assert context.crt_params == ['', 'cat']
    assert context.privilege == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('command_text', ['draw\na cat', 'draw\ta cat', 'draw\r\na cat'])
async def test_build_context_ends_the_command_name_at_any_whitespace(command_text):
    # The plugin command matcher reads the name with str.split(), so "/draw"
    # followed by a newline must run "draw", not look up "draw\na".
    manager = CommandManager(SimpleNamespace())
    session = Session(
        launcher_type=LauncherTypes.PERSON,
        launcher_id='test-user',
        sender_id='test-user',
    )

    context = await manager.build_context(
        command_text=command_text,
        full_command_text='/' + command_text,
        session=session,
        instance_uuid='fixture-instance',
        workspace_uuid='fixture-workspace',
        placement_generation=1,
        query_id=42,
        query_uuid='fixture-query-uuid',
        bot_uuid='fixture-bot',
        launcher_type='person',
        launcher_id='test-user',
        is_admin=False,
    )

    assert context.command == context.crt_command == 'draw'
    assert context.params == ['draw', 'a', 'cat']
    assert context.crt_params == ['a', 'cat']


@pytest.mark.parametrize(
    'settings',
    [
        {'builtin': {'help': {'enabled': True, 'permission': 'everyone'}}},
        {'plugin_permissions': {'author/example/action': 'admins'}},
        {'denied_reply': 'silent'},
    ],
)
def test_normalize_permissions_keeps_valid_public_shapes(settings):
    assert normalize_permissions(settings) == settings


@pytest.mark.parametrize(
    'settings',
    [
        {'builtin': {'help': {'enabled': 1}}},
        {'builtin': {'help': {'permission': 'owner'}}},
        {'plugin_permissions': {'author/example': 'everyone'}},
        {'plugin_permissions': {'author/example/action/extra': 'everyone'}},
        {'plugin_permissions': {'/example/action': 'everyone'}},
        {'denied_reply': 'ignore'},
    ],
)
def test_normalize_permissions_rejects_invalid_boundaries(settings):
    with pytest.raises(ValueError):
        normalize_permissions(settings)


def test_safe_resolve_accepts_nested_key_but_rejects_sibling_prefix_escape(tmp_path):
    base = str(tmp_path / 'storage')
    nested = _safe_resolve(base, 'fixture/file.bin')
    assert nested == str(tmp_path / 'storage' / 'fixture' / 'file.bin')

    with pytest.raises(ValueError, match='Path traversal detected'):
        _safe_resolve(base, '../storage_evil/file.bin')


@pytest.mark.asyncio
async def test_local_storage_bounded_load_accepts_exact_limit_and_rejects_one_more(tmp_path, monkeypatch):
    storage_root = tmp_path / 'storage'
    monkeypatch.setattr('langbot.pkg.storage.providers.localstorage.LOCAL_STORAGE_PATH', str(storage_root))
    provider = LocalStorageProvider(SimpleNamespace())
    await provider.save('fixture.bin', b'1234')

    assert await provider.load_bounded('fixture.bin', max_bytes=4) == b'1234'
    with pytest.raises(ValueError, match='3-byte read limit'):
        await provider.load_bounded('fixture.bin', max_bytes=3)


@pytest.mark.asyncio
async def test_rag_vector_upsert_excludes_deleting_knowledge_bases_and_defaults_metadata():
    persistence = SimpleNamespace(
        execute_async=AsyncMock(return_value=SimpleNamespace(first=lambda: ('fixture-kb', 'legacy'))),
    )
    app = SimpleNamespace(
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='fixture-instance')),
        ),
        persistence_mgr=persistence,
        vector_db_mgr=SimpleNamespace(upsert=AsyncMock()),
    )
    context = ExecutionContext('fixture-instance', 'fixture-workspace', 1)

    await RAGRuntimeService(app).vector_upsert(context, 'fixture-collection', [[0.25], [0.75]], ['a', 'b'])

    statement = persistence.execute_async.await_args.args[0]
    assert 'deleting' in str(statement).lower()
    app.vector_db_mgr.upsert.assert_awaited_once_with(
        execution_context=context,
        knowledge_base_uuid='fixture-kb',
        vectors=[[0.25], [0.75]],
        ids=['a', 'b'],
        metadata=[{}, {}],
        documents=None,
    )
