"""Stopping, steering, recovering and showing pages, with persistence scopes that belong to one task."""

import asyncio
import contextlib
import contextvars
import datetime
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.http.controller.groups.assistant import TurnInput, ViewInput
from langbot.pkg.api.http.service import assistant as assistant_module
from langbot.pkg.api.http.service import assistant_pages
from langbot.pkg.api.http.service.assistant import AssistantError, AssistantService, _now
from langbot.pkg.api.http.service.assistant_tools import validate_call
from langbot.pkg.entity.persistence.assistant import AssistantConversation
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata

from tests.unit_tests.api.test_management_assistant import context, proposal, setup_plan


@pytest.fixture
async def assistant(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/assistant.db')
    metadata = sa.MetaData()
    sa.Table('users', metadata, sa.Column('uuid', sa.String, primary_key=True))
    sa.Table('workspaces', metadata, sa.Column('uuid', sa.String, primary_key=True))
    AssistantConversation.__table__.to_metadata(metadata)
    WorkspaceMetadata.__table__.to_metadata(metadata)
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    active = contextvars.ContextVar('active', default=None)

    @contextlib.asynccontextmanager
    async def tenant_scope(workspace):
        # Like PersistenceScopeBoundary: a child task inherits the variable but may not use it.
        token = active.set(asyncio.current_task())
        try:
            yield
        finally:
            active.reset(token)

    async def execute(statement):
        if active.get() is not None and active.get() is not asyncio.current_task():
            raise RuntimeError('Scoped persistence boundaries cannot be inherited by child tasks')
        async with engine.begin() as connection:
            return await connection.execute(statement)

    provider = SimpleNamespace()
    model = SimpleNamespace(
        provider=provider, model_entity=SimpleNamespace(name='test-model', abilities=['func_call'], extra_args={})
    )
    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(execute_async=execute, tenant_scope=tenant_scope),
        logger=logging.getLogger('assistant-test'),
        space_service=SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'model'})),
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)),
        pipeline_service=SimpleNamespace(create_pipeline=AsyncMock(return_value='created-pipeline')),
        bot_service=SimpleNamespace(get_bot=AsyncMock(return_value={'uuid': 'bot-1', 'name': 'QQ bot'})),
    )
    ap.application_api = ApplicationAPI(ap)
    existing = asyncio.all_tasks()
    yield AssistantService(ap), ap, provider
    # Runs and heartbeats outlive a test that stops asserting early. Finish them
    # before disposing, or a task destroyed mid-transaction leaks its aiosqlite
    # connection and the warning fails whichever test happens to run next.
    leftover = asyncio.all_tasks() - existing - {asyncio.current_task()}
    for task in leftover:
        task.cancel()
    await asyncio.gather(*leftover, return_exceptions=True)
    await engine.dispose()


def call(name, arguments='{}', ident='call-1'):
    return Message.model_validate(
        {
            'role': 'assistant',
            'content': '',
            'tool_calls': [{'id': ident, 'type': 'function', 'function': {'name': name, 'arguments': arguments}}],
        }
    )


def script(provider, *replies):
    """Each reply is a message, or a function that awaits before giving one."""
    seen = []
    waiting = list(replies)

    async def stream(**kwargs):
        seen.append(kwargs['messages'])
        reply = waiting.pop(0)
        if callable(reply):
            yield MessageChunk(role='assistant', content='Partial')
            reply = await reply()
        yield MessageChunk(role='assistant', content=reply.content or '', tool_calls=reply.tool_calls, is_final=True)

    provider.invoke_llm_stream = stream
    return seen


async def until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.005)


async def begin(service, ctx, **body):
    conversation_id = (await service.create(ctx))['uuid']
    service.start_run(ctx, conversation_id, TurnInput(revision=0, **(body or {'text': 'Hi'})))
    return conversation_id


async def ended(service, conversation_id):
    await until(lambda: conversation_id not in service._runs)


def hang():
    reached = asyncio.Event()

    async def reply():
        reached.set()
        await asyncio.Event().wait()

    return reply, reached


async def test_stopping_is_saved_although_the_run_owns_its_persistence_scope(assistant):
    service, _, provider = assistant
    reply, reached = hang()
    script(provider, reply, Message(role='assistant', content='Again'))
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    stopped = await service.stop(ctx, cid, 1)
    assert (stopped['status'], stopped['error']) == ('failed', 'stopped')
    assert stopped['messages'][-1]['content'] == 'Partial'
    await ended(service, cid)
    assert (await service.progress(ctx, cid))['status'] == 'failed'
    assert [item['status'] for item in await service.list_conversations(ctx)] == ['failed']
    # And the conversation goes on from there.
    service.start_run(ctx, cid, TurnInput(revision=1, text='Continue'))
    await ended(service, cid)
    assert (await service.get(ctx, cid))['status'] == 'ready'


async def test_a_run_that_ignores_cancellation_is_cut_off_and_cannot_save(assistant, monkeypatch):
    service, _, provider = assistant
    monkeypatch.setattr(assistant_module, 'STOP_GRACE', 0.05)
    reached, release = asyncio.Event(), asyncio.Event()

    async def stubborn():
        reached.set()
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()
        return Message(role='assistant', content='Too late')

    script(provider, stubborn)
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    task, queue = service._runs[cid]['task'], service._runs[cid]['queue']
    stopped = await service.stop(ctx, cid, 1)
    assert (stopped['status'], stopped['error'], stopped['revision']) == ('failed', 'stopped', 2)
    frames = [queue.get_nowait() for _ in range(queue.qsize())]
    assert frames[-1]['kind'] == 'completed'
    release.set()
    await asyncio.wait_for(asyncio.wait({task}), 5)
    saved = await service.get(ctx, cid)
    assert saved['error'] == 'stopped'
    assert all(message.get('content') != 'Too late' for message in saved['messages'])


async def test_a_run_that_died_with_its_process_does_not_stay_running(assistant):
    service, ap, _ = assistant
    ctx = context()
    cid = (await service.create(ctx))['uuid']

    async def left_running(age):
        await ap.persistence_mgr.execute_async(
            sa.update(AssistantConversation).values(
                status='running', revision=3, updated_at=_now() - datetime.timedelta(seconds=age)
            )
        )

    await left_running(5)
    # Another process may be running it.
    assert (await service.progress(ctx, cid))['status'] == 'running'
    # But stopping never leaves it running.
    stopped = await service.stop(ctx, cid, 3)
    assert (stopped['status'], stopped['error'], stopped['revision']) == ('failed', 'stopped', 4)
    await left_running(600)
    assert [item['status'] for item in await service.list_conversations(ctx)] == ['failed']
    recovered = await service.progress(ctx, cid)
    assert (recovered['status'], recovered['error']) == ('failed', 'interrupted')


async def test_a_living_run_keeps_its_conversation_fresh(assistant, monkeypatch):
    service, ap, provider = assistant
    monkeypatch.setattr(assistant_module, 'HEARTBEAT', 0.02)
    reply, reached = hang()
    script(provider, reply)
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    await ap.persistence_mgr.execute_async(
        sa.update(AssistantConversation).values(updated_at=_now() - datetime.timedelta(hours=1))
    )
    await asyncio.sleep(0.2)
    assert (await service.get(ctx, cid))['updated_at'] > _now() - datetime.timedelta(minutes=1)
    await service.stop(ctx, cid, 1)


async def test_a_message_sent_meanwhile_is_read_before_the_next_step(assistant):
    service, _, provider = assistant
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow():
        reached.set()
        await release.wait()
        return Message(role='assistant', content='First answer')

    seen = script(provider, slow, Message(role='assistant', content='Second answer'))
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    queued = await service.steer(ctx, cid, 'Use QQ instead')
    assert queued['queued'] == ['Use QQ instead']
    assert (await service.progress(ctx, cid))['queued'] == ['Use QQ instead']
    for other in (context(account='bob'), context(workspace='workspace-b')):
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await service.steer(other, cid, 'Mine')
    release.set()
    await ended(service, cid)
    saved = await service.get(ctx, cid)
    assert [(m['role'], m['content']) for m in saved['messages']] == [
        ('user', 'Hi'),
        ('assistant', 'PartialFirst answer'),
        ('user', 'Use QQ instead'),
        ('assistant', 'Second answer'),
    ]
    assert seen[1][-1].content == 'Use QQ instead'
    assert saved['status'] == 'ready'
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.steer(ctx, cid, 'Too late')


@pytest.mark.parametrize('proposed', [proposal, setup_plan])
async def test_a_message_sent_meanwhile_replaces_what_would_be_confirmed(assistant, proposed):
    service, ap, provider = assistant
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow():
        reached.set()
        await release.wait()
        return proposed()

    script(provider, slow, Message(role='assistant', content='Understood'))
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    await service.steer(ctx, cid, 'Do not')
    release.set()
    await ended(service, cid)
    saved = await service.get(ctx, cid)
    assert saved['status'] == 'ready'
    assert [m['role'] for m in saved['messages']] == ['user', 'assistant', 'tool', 'user', 'assistant']
    ap.pipeline_service.create_pipeline.assert_not_awaited()


async def test_a_message_instead_of_confirming_declines(assistant):
    service, ap, provider = assistant
    script(provider, proposal(), Message(role='assistant', content='Understood'))
    ctx = context()
    cid = await begin(service, ctx)
    await ended(service, cid)
    assert (await service.get(ctx, cid))['status'] == 'approval'
    service.start_run(ctx, cid, TurnInput(revision=1, text='Name it differently'))
    await ended(service, cid)
    saved = await service.get(ctx, cid)
    assert saved['status'] == 'ready'
    assert '"denied"' in saved['messages'][2]['content']
    ap.pipeline_service.create_pipeline.assert_not_awaited()


async def test_a_message_waiting_when_the_run_is_stopped_is_kept(assistant):
    service, _, provider = assistant
    reply, reached = hang()
    script(provider, reply)
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    await service.steer(ctx, cid, 'Remember this')
    stopped = await service.stop(ctx, cid, 1)
    assert 'Remember this' in [message['content'] for message in stopped['messages']]


def report(service, ctx, cid, viewer, **changes):
    body = ViewInput.model_validate({'viewer': viewer, 'active': True, **changes})
    return service.view(
        ctx,
        cid,
        body.viewer,
        active=body.active,
        focused=body.focused,
        done=[item.model_dump() for item in body.done],
    )


async def test_only_the_tab_showing_the_conversation_opens_a_page(assistant):
    service, _, provider = assistant
    script(provider, call('open_page', '{"page": "bot", "id": "bot-1"}'), Message(role='assistant', content='Opened'))
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    elsewhere = (await service.create(ctx))['uuid']
    await report(service, ctx, elsewhere, 'other-conversation', focused=True)
    await report(service, ctx, cid, 'asking')
    await report(service, ctx, cid, 'background')
    service.start_run(ctx, cid, TurnInput(revision=0, text='Show the bot', viewer='asking'))
    await until(lambda: service._viewers._waiting)
    assert await report(service, ctx, elsewhere, 'other-conversation', focused=True) == []
    assert await report(service, ctx, cid, 'background') == []
    for other in (context(account='bob'), context(workspace='workspace-b')):
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await report(service, other, cid, 'asking')
    (command,) = await report(service, ctx, cid, 'asking')
    assert (command['path'], command['name']) == ('/home/bots?id=bot-1', 'QQ bot')
    # Another tab cannot answer for it, and it is handed out once.
    await report(service, ctx, cid, 'background', done=[{'id': command['id'], 'opened': True}])
    assert await report(service, ctx, cid, 'asking') == []
    assert cid in service._runs
    await report(service, ctx, cid, 'asking', done=[{'id': command['id'], 'opened': True}])
    await ended(service, cid)
    result = service.public_view(await service.get(ctx, cid))['messages'][1]['tool']['result']
    assert result == {'opened': True, 'url': '/home/bots?id=bot-1', 'name': 'QQ bot'}


async def test_pages_that_cannot_be_opened_say_why(assistant, monkeypatch):
    service, ap, provider = assistant
    monkeypatch.setattr(assistant_pages, 'OPEN_TIMEOUT', 0.05)
    ctx = context()

    async def opened(viewer=None, answer=None):
        script(provider, call('open_page', '{"page": "bot", "id": "bot-1"}'), Message(role='assistant', content='Done'))
        cid = (await service.create(ctx))['uuid']
        if viewer:
            await report(service, ctx, cid, viewer)
        service.start_run(ctx, cid, TurnInput(revision=0, text='Show'))
        if answer:
            await until(lambda: service._viewers._waiting)
            (command,) = await report(service, ctx, cid, viewer)
            await report(service, ctx, cid, viewer, done=[{'id': command['id'], **answer}])
        await ended(service, cid)
        result = service.public_view(await service.get(ctx, cid))['messages'][1]['tool']['result']
        return cid, result.get('reason') or result.get('error')

    assert (await opened())[1] == 'not_viewing'
    cid, reason = await opened('silent')
    assert reason == 'no_answer'
    # Given up on: not carried out when the tab comes back.
    assert await report(service, ctx, cid, 'silent') == []
    monkeypatch.setattr(assistant_pages, 'OPEN_TIMEOUT', 5)
    assert (await opened('tab', {'opened': False, 'reason': 'unsaved_changes'}))[1] == 'unsaved_changes'
    ap.bot_service.get_bot.return_value = None
    assert (await opened('tab'))[1] == 'Not found'


def test_tabs_that_stop_reporting_are_forgotten(monkeypatch):
    viewers, ctx, clock = assistant_pages.Viewers(), context(), [0.0]
    monkeypatch.setattr(assistant_pages.time, 'monotonic', lambda: clock[0])
    viewers.report(ctx, 'c', 'asked', active=True, focused=False)
    viewers.report(ctx, 'c', 'latest', active=True, focused=False)
    assert viewers.choose(ctx, 'c', 'asked') == 'asked'
    viewers.report(ctx, 'c', 'latest', active=True, focused=True)
    assert viewers.choose(ctx, 'c', 'asked') == 'latest'
    viewers.report(ctx, 'c', 'latest', active=False, focused=False)
    assert viewers.choose(ctx, 'c') == 'asked'
    clock[0] = 60
    assert viewers.choose(ctx, 'c') is None and not viewers._viewers


@pytest.mark.parametrize(
    'arguments',
    [
        {'page': 'https://example.com'},
        {'page': 'processor'},
        {'page': 'dashboard', 'id': 'x'},
        {'page': 'settings', 'id': 'x'},
        {'page': 'bot', 'path': '/elsewhere'},
    ],
)
def test_only_known_pages_can_be_opened(arguments):
    with pytest.raises(ValueError):
        validate_call(context(), 'open_page', arguments)
