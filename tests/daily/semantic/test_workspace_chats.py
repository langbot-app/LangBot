"""Follow Chat edits through Workspace storage, bot routing and the running pipeline."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.message_policy.manager import MessagePolicyManager
from langbot.pkg.pipeline.pipelinemgr import PipelineManager
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.factories import text_query

pytestmark = pytest.mark.daily_semantic

WORKSPACES = ('shop', 'office')
plugins = st.lists(st.sampled_from(['report', 'ticket', 'search']), unique=True)
servers = st.lists(st.sampled_from(['docs', 'sales', 'stock']), unique=True)


def _route(target):
    return [{'id': 'messages', 'event_pattern': 'message.received', 'target_type': 'pipeline', 'target_uuid': target}]


@asynccontextmanager
async def _chats(bot_count=0):
    contexts = {ws: ExecutionContext('local', ws, 1) for ws in WORKSPACES}

    async def binding(ws, *, expected_generation=None):
        assert expected_generation in (None, 1)
        return contexts[ws]

    async with storage(Bot, LegacyPipeline) as db:
        ap = SimpleNamespace(
            persistence_mgr=db,
            instance_config=SimpleNamespace(data={}),
            logger=Mock(),
            sess_mgr=SimpleNamespace(session_list=[]),
            platform_mgr=SimpleNamespace(remove_bot=AsyncMock()),
            workspace_service=SimpleNamespace(get_execution_binding=binding),
            ver_mgr=SimpleNamespace(get_current_version=lambda: '4.11'),
        )
        ap.pipeline_mgr = PipelineManager(ap)
        ap.message_policy_mgr = MessagePolicyManager(ap)
        ap.pipeline_service = PipelineService(ap)
        ap.bot_service = BotService(ap)
        for ws in WORKSPACES:
            await db.execute_async(
                sa.insert(LegacyPipeline).values(
                    workspace_uuid=ws,
                    uuid=f'chat-{ws}',
                    name='Help',
                    description='',
                    for_version='4.11',
                    stages=[],
                    config={},
                    extensions_preferences={
                        'enable_all_plugins': False,
                        'plugins': [{'author': 'local', 'name': ws}],
                        'enable_all_mcp_servers': False,
                        'mcp_servers': [ws],
                        'allow_reminders': True,
                    },
                )
            )
            for index in range(bot_count):
                await db.execute_async(
                    sa.insert(Bot).values(
                        workspace_uuid=ws,
                        uuid=f'{ws}-{index}',
                        name=f'Bot {index}',
                        description='',
                        adapter='web',
                        adapter_config={},
                        event_bindings=_route(f'chat-{ws}'),
                    )
                )
        await ap.pipeline_mgr.initialize()
        yield ap, contexts


async def _next_query(ap, ctx, key):
    runtime = await ap.pipeline_mgr.get_pipeline_by_uuid(ctx, key)
    assert runtime is not None
    query = text_query(
        pipeline_uuid=key, instance_uuid='local', workspace_uuid=ctx.workspace_uuid, placement_generation=1
    )
    object.__setattr__(query, '_execution_context', runtime.execution_context)
    with patch.object(runtime, 'process_query', new_callable=AsyncMock) as first_stage:
        await runtime.run(query)
        first_stage.assert_awaited_once_with(query)
    values = query.variables
    return values['_pipeline_bound_plugins'], values['_pipeline_bound_mcp_servers'], values['_pipeline_allow_reminders']


async def _change(ap, ctx, key, selection, revision):
    names, mcp, reminders = selection
    return await ap.pipeline_service.update_pipeline_extensions(
        ctx,
        key,
        [{'author': 'local', 'name': name} for name in names],
        bound_mcp_servers=mcp,
        enable_all_plugins=False,
        enable_all_mcp_servers=False,
        allow_reminders=reminders,
        expected_revision=revision,
    )


async def _check(ap, ctx, key, selection):
    names, mcp, reminders = selection
    saved = await ap.pipeline_service.get_pipeline(ctx, key)
    prefs = saved['extensions_preferences']
    assert prefs['plugins'] == [{'author': 'local', 'name': name} for name in names]
    assert prefs['mcp_servers'] == mcp and prefs['allow_reminders'] is reminders
    assert await _next_query(ap, ctx, key) == (['local/' + name for name in names], mcp, reminders)


@pytest.mark.contract('semantic_workspace_chat_bindings')
@semantic_examples
@given(edits=st.lists(st.tuples(st.sampled_from(WORKSPACES), plugins, servers, st.booleans()), min_size=1, max_size=5))
@example(edits=[('office', [], [], False), ('shop', ['ticket'], ['sales'], True), ('office', ['report'], [], True)])
async def test_extension_edits_and_stale_retries_affect_only_the_edited_workspace(edits):
    async with _chats() as (ap, contexts):
        expected = {ws: ([ws], [ws], True) for ws in WORKSPACES}
        revisions = {ws: '0' for ws in WORKSPACES}
        for ws, names, mcp, reminders in edits:
            ctx = contexts[ws]
            key = f'chat-{ws}'
            previous = revisions[ws]
            expected[ws] = (names, mcp, reminders)
            revisions[ws] = await _change(ap, ctx, key, expected[ws], previous)
            with pytest.raises(ConfigConflict):
                await _change(ap, ctx, key, (['discarded'], [], not reminders), previous)
            for workspace, owner in contexts.items():
                await _check(ap, owner, f'chat-{workspace}', expected[workspace])


@pytest.mark.contract('semantic_workspace_chat_editors')
@semantic_examples
@given(active=st.sampled_from(WORKSPACES), names=plugins, mcp=servers, reminders=st.booleans(), same=st.booleans())
@example(active='shop', names=[], mcp=[], reminders=False, same=True)
@example(active='office', names=['report'], mcp=['stock'], reminders=True, same=False)
async def test_chat_rename_does_not_republish_bindings_replaced_while_preparing(active, names, mcp, reminders, same):
    async with _chats() as (ap, contexts):
        ctx = contexts[active]
        target = active if same else next(ws for ws in WORKSPACES if ws != active)
        selection = (names, mcp, reminders)
        key = f'chat-{active}'
        prepare = ap.pipeline_mgr.prepare_pipeline

        async def prepare_with_edit(*args, **kwargs):
            nonlocal edited
            candidate = await prepare(*args, **kwargs)
            if not edited:
                edited = True
                await _change(ap, contexts[target], f'chat-{target}', selection, '0')
            return candidate

        edited = False
        with patch.object(ap.pipeline_mgr, 'prepare_pipeline', prepare_with_edit):
            try:
                await ap.pipeline_service.update_pipeline(ctx, key, {'name': 'Renamed'}, expected_revision='0')
            except ConfigConflict:
                assert same
                saved = await ap.pipeline_service.get_pipeline(ctx, key)
                assert saved['name'] == 'Help'
                await ap.pipeline_service.update_pipeline(
                    ctx, key, {'name': 'Renamed'}, expected_revision=saved['config_revision']
                )
        assert edited
        assert (await ap.pipeline_service.get_pipeline(ctx, key))['name'] == 'Renamed'
        for ws, owner in contexts.items():
            await _check(ap, owner, f'chat-{ws}', selection if ws == target else ([ws], [ws], True))


@pytest.mark.contract('semantic_workspace_chat_replacement')
@semantic_examples
@given(active=st.sampled_from(WORKSPACES), order=st.permutations([0, 1, 2]), names=plugins)
@example(active='office', order=[1, 0, 2], names=[])
async def test_chat_can_be_retired_only_after_the_last_bot_moves_to_its_replacement(active, order, names):
    async with _chats(bot_count=len(order)) as (ap, contexts):
        ctx = contexts[active]
        source = f'chat-{active}'
        replacement = await ap.pipeline_service.copy_pipeline(ctx, source)
        await _change(ap, ctx, replacement, (names, [], False), '0')
        for pos, index in enumerate(order):
            with pytest.raises(ApplicationAPIException) as failure:
                await ap.pipeline_service.delete_pipeline(ctx, source)
            assert failure.value.error.code == 'resource_in_use'
            assert failure.value.error.details['bots'] == sorted(f'Bot {i}' for i in order[pos:])
            await ap.bot_service.update_bot(ctx, f'{active}-{index}', {'event_bindings': _route(replacement)})
        await ap.pipeline_service.delete_pipeline(ctx, source)
        for reload in (False, True):
            if reload:
                await ap.pipeline_mgr.load_pipelines_from_db()
            assert await ap.pipeline_mgr.get_pipeline_by_uuid(ctx, source) is None
            for ws, owner in contexts.items():
                target = replacement if ws == active else f'chat-{ws}'
                assert [item['uuid'] for item in await ap.pipeline_service.get_pipelines(owner)] == [target]
                for index in order:
                    result = await ap.bot_service.dry_run_event_route(owner, f'{ws}-{index}', 'message.received')
                    assert result['matched'] and result['target_uuid'] == target
                await _check(ap, owner, target, (names, [], False) if ws == active else ([ws], [ws], True))
