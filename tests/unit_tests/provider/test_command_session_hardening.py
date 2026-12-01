"""Regression tests for command authority and process-local session retention."""

import logging
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.command.context import CommandReturn
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.command.cmdmgr import CommandManager
from langbot.pkg.command.runs import CommandRunRecorder
from langbot.pkg.entity.persistence.bot import BotAdmin
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, ExecutionContextRequiredError
from langbot.pkg.provider.session import sessionmgr
from tests.factories import command_query


CONTEXT = ExecutionContext(instance_uuid='instance', workspace_uuid='workspace', placement_generation=1, bot_uuid='bot')


def session_manager(**limits):
    config = {'concurrency': {'session': 1}, 'system': {'session_retention': limits}}
    return sessionmgr.SessionManager(SimpleNamespace(instance_config=SimpleNamespace(data=config)))


def lookup(manager, launcher='user', context=CONTEXT):
    return manager.get_session_by_launcher(context, context.bot_uuid, 'person', launcher)


@pytest.mark.asyncio
async def test_admin_requires_workspace_bot_and_person():
    engine = sa.create_engine('sqlite://', poolclass=sa.pool.NullPool)
    with engine.begin() as conn:
        table = BotAdmin.__table__
        conn.execute(sa.schema.CreateTable(table, include_foreign_key_constraints=[]))
        grant = {'workspace_uuid': 'a', 'bot_uuid': 'bot', 'launcher_type': 'person', 'launcher_id': 'u'}
        conn.execute(table.insert(), grant)
        execute = AsyncMock(side_effect=lambda statement: conn.execute(statement))
        manager = CommandManager(SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=execute)))
        assert await manager.is_admin('a', 'bot', 'group', 'room', 'u')
        assert not await manager.is_admin('b', 'bot', 'group', 'room', 'u')
        assert not await manager.is_admin('a', 'other', 'group', 'room', 'u')
        assert not await manager.is_admin('a', 'bot', 'group', 'u', 'other')
        execute.reset_mock()
        for workspace, bot in [(None, 'bot'), ('', 'bot'), (' ', 'bot'), ('a', ''), ('a', ' ')]:
            assert not await manager.is_admin(workspace, bot, 'person', 'u')
        execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_pipeline_dispatch_and_privilege_use_attached_scope():
    query = command_query('echo')
    scope = query._execution_context
    query.workspace_uuid = 'other'
    session = await session_manager().get_session(query)
    command = SimpleNamespace(metadata=SimpleNamespace(name='echo'))
    connector = SimpleNamespace(list_commands=AsyncMock(return_value=[command]))
    delivered = []

    async def dispatch(context, bound_plugins):
        delivered.append(context)
        yield CommandReturn(text='ok')

    connector.execute_command = dispatch
    manager = CommandManager(SimpleNamespace(plugin_connector=connector))
    manager.cmd_list = []
    manager.is_admin = AsyncMock(return_value=True)
    assert await manager.resolve_privilege(query) == 2
    assert [ret.text async for ret in manager.execute('echo', '/echo', query, session)] == ['ok']
    assert [call.args[:2] for call in manager.is_admin.await_args_list] == [(scope.workspace_uuid, scope.bot_uuid)] * 2
    (context,) = delivered
    assert (context.instance_uuid, context.workspace_uuid, context.placement_generation) == (
        scope.instance_uuid,
        scope.workspace_uuid,
        scope.placement_generation,
    )


@pytest.mark.asyncio
async def test_command_recording_failure_keeps_bound_values_out_of_host_log(monkeypatch, caplog):
    logger = logging.getLogger(__name__)
    recorder = CommandRunRecorder(SimpleNamespace(logger=logger), 'workspace')
    error = sa.exc.StatementError('write failed', 'INSERT', {'text': 'private-command-argument'}, ValueError())
    store = SimpleNamespace(create_run=AsyncMock(side_effect=error))
    monkeypatch.setattr(recorder, '_store', lambda: store)
    with caplog.at_level(logging.WARNING, logger=__name__):
        await recorder.start(
            processor_uuid='processor',
            plugin_id='author/plugin',
            command_name='draw',
            full_command_text='draw private-command-argument',
            bot_uuid='bot',
            conversation_id='person_u',
            source='platform',
        )
    assert recorder.run_id is None
    assert 'StatementError' in caplog.text
    assert 'private-command-argument' not in caplog.text


@pytest.mark.asyncio
async def test_launcher_validates_scope_before_cache_or_marker_lookup(monkeypatch):
    manager = session_manager()
    cached = await lookup(manager)
    marker = AsyncMock(return_value=None)
    manager.ap.persistence_mgr = Mock()
    monkeypatch.setattr('langbot.pkg.agent.runner.context_reset.get_reset_generation', marker)
    with pytest.raises(ExecutionContextMismatchError):
        await manager.get_session_by_launcher(replace(CONTEXT, bot_uuid='other'), 'bot', 'person', 'user')
    for context, bot in [(replace(CONTEXT, workspace_uuid=' '), 'bot'), (CONTEXT, None), (CONTEXT, '')]:
        with pytest.raises(ExecutionContextRequiredError):
            await manager.get_session_by_launcher(context, bot, 'person', 'user')
    marker.assert_not_awaited()
    assert await manager.get_session_by_launcher(replace(CONTEXT, bot_uuid=None), 'bot', 'person', 'user') is cached


@pytest.mark.asyncio
async def test_expiry_on_direct_hit_honors_ttl_and_busy_sessions(monkeypatch):
    manager = session_manager(idle_ttl_seconds=5)
    clock = Mock(return_value=0)
    monkeypatch.setattr(sessionmgr, 'time', SimpleNamespace(monotonic=clock))
    original = await lookup(manager)
    clock.return_value = 4
    assert await lookup(manager) is original
    clock.return_value = 9
    fresh = await lookup(manager)
    assert fresh is not original
    async with fresh._semaphore:
        clock.return_value = 14
        assert await lookup(manager) is fresh


@pytest.mark.asyncio
async def test_workspace_rejection_preserves_other_workspace_at_global_capacity():
    manager = session_manager(max_entries_per_workspace=1, max_entries=2)
    other_context = replace(CONTEXT, workspace_uuid='other')
    other = await lookup(manager, context=other_context)
    busy = await lookup(manager)
    async with busy._semaphore:
        with pytest.raises(RuntimeError, match='Workspace session cache capacity reached'):
            await lookup(manager, 'another')
        assert await lookup(manager, context=other_context) is other
    replacement = await lookup(manager, 'another')
    assert replacement is not busy
    assert await lookup(manager, context=other_context) is other


@pytest.mark.asyncio
async def test_global_capacity_preserves_busy_session_until_released():
    manager = session_manager(max_entries_per_workspace=2, max_entries=1)
    busy = await lookup(manager)
    async with busy._semaphore:
        with pytest.raises(RuntimeError, match='Session cache capacity reached'):
            await lookup(manager, 'other')
        assert await lookup(manager) is busy
    other = await lookup(manager, 'other')
    assert manager.session_list == [other]


@pytest.mark.asyncio
@pytest.mark.parametrize('recent', ['first', 'second'])
async def test_workspace_eviction_orders_equal_timestamps_by_last_access(monkeypatch, recent):
    manager = session_manager(max_entries_per_workspace=2)
    monkeypatch.setattr(sessionmgr, 'time', SimpleNamespace(monotonic=lambda: 1))
    await lookup(manager, 'first')
    await lookup(manager, 'second')
    survivor = await lookup(manager, recent)
    third = await lookup(manager, 'third')
    assert await lookup(manager, recent) is survivor
    assert manager.session_list == [survivor, third]


@pytest.mark.asyncio
async def test_late_marker_read_preserves_new_generation_and_its_session(monkeypatch):
    manager = session_manager()
    old = await lookup(manager)
    manager.ap.persistence_mgr = Mock()
    fresh = None
    first_read = True

    async def read_marker(*args):
        nonlocal first_read, fresh
        if first_read:
            first_read = False
            # Complete a post-reset lookup before the older database read returns.
            fresh = await lookup(manager)
            return None
        return 'new'

    monkeypatch.setattr('langbot.pkg.agent.runner.context_reset.get_reset_generation', read_marker)
    resumed = await lookup(manager)
    assert resumed is fresh
    assert resumed is not old
    assert await lookup(manager) is resumed


@pytest.mark.asyncio
async def test_conversation_hit_skips_prompt_build_and_switch_keeps_latest_conversations():
    manager = session_manager(max_conversations_per_session=2)
    query = command_query()
    session = await manager.get_session(query)
    prompt = [{'role': 'system', 'content': 'first prompt'}]
    first = await manager.get_conversation(query, session, prompt, query.pipeline_uuid, query.bot_uuid)

    class UnusedPrompt(list):
        def __iter__(self):
            raise AssertionError('A cache hit should reuse the existing prompt')

    hit = await manager.get_conversation(query, session, UnusedPrompt(prompt), query.pipeline_uuid, query.bot_uuid)
    assert hit is first
    for name in ('second', 'third'):
        query = command_query(pipeline_uuid=name)
        prompt = [{'role': 'system', 'content': name}]
        current = await manager.get_conversation(query, session, prompt, name, query.bot_uuid)
        assert current.prompt.messages[0].content == name
    assert [conversation.pipeline_uuid for conversation in session.conversations] == ['second', 'third']


@pytest.mark.parametrize(('rounds', 'expected'), [(1, ['2', '3']), (2, ['1', '2', '3']), (0, ['2', '3'])])
def test_trimming_obeys_both_bounds_and_preserves_chronology(rounds, expected):
    manager = session_manager(max_messages_per_conversation=3)
    messages = [Message(role=role, content=str(i)) for i, role in enumerate(['user', 'assistant', 'user', 'assistant'])]
    conversation = SimpleNamespace(messages=messages)
    manager.trim_conversation_messages(conversation, max_rounds=rounds)
    assert [message.content for message in conversation.messages] == expected


def test_trimming_does_not_visit_discarded_prefix_in_tool_only_history():
    class Discarded:
        @property
        def role(self):
            raise AssertionError('Read beyond the message retention limit')

    manager = session_manager(max_messages_per_conversation=2)
    kept = [Message(role='tool', content='one'), Message(role='assistant', content='two')]
    conversation = SimpleNamespace(messages=[Discarded(), *kept])
    manager.trim_conversation_messages(conversation, max_rounds=1)
    assert conversation.messages == kept
