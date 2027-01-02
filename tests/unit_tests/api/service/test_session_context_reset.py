import contextlib
import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.monitoring import MonitoringService
from langbot.pkg.agent.runner.context_reset import get_reset_generation
from langbot.pkg.agent.runner.transcript_store import TranscriptStore
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.monitoring import MonitoringSession
from langbot.pkg.entity.persistence.runner_state import RunnerState
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.transcript import Transcript
from langbot.pkg.utils.constants import WEBSOCKET_PROXY_BOT_UUID


class Persistence:
    def __init__(self, engine):
        self.engine = engine

    def get_db_engine(self):
        return self.engine

    @contextlib.asynccontextmanager
    async def tenant_uow(self, workspace, *, operation=None):
        async with self.engine.begin() as conn:
            self.conn = conn
            yield

    tenant_write_uow = tenant_uow

    async def execute_async(self, statement):
        return await self.conn.execute(statement)


@pytest.fixture
async def context_service(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "reset.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(
            sa.insert(MonitoringSession).values(
                workspace_uuid='w',
                bot_id='b',
                session_id='person_u',
                bot_name='Bot',
                pipeline_id='p',
                pipeline_name='Pipeline',
                start_time=datetime.datetime.utcnow(),
                last_activity=datetime.datetime.utcnow(),
            )
        )
        for workspace, bot, conversation, scope in [
            ('w', 'b', 'person_u', 'conversation'),
            ('w', 'b2', 'person_u', 'conversation'),
            ('w2', 'b', 'person_u', 'conversation'),
            ('w', 'b', 'person_other', 'conversation'),
            ('w', 'b', 'person_u', 'actor'),
        ]:
            await conn.execute(
                sa.insert(RunnerState).values(
                    workspace_id=workspace,
                    bot_id=bot,
                    conversation_id=conversation,
                    scope=scope,
                    scope_key=f'{workspace}:{bot}:{conversation}:{scope}',
                    state_key='checkpoint',
                    runner_id='runner',
                    binding_identity='binding',
                    value_json=json.dumps('old'),
                )
            )
    yield MonitoringService(SimpleNamespace(persistence_mgr=Persistence(engine))), engine
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('media', [None, 'image_url', 'file_url'])
async def test_retry_reads_structured_local_agent_turn(context_service, media):
    _, engine = context_service
    store = TranscriptStore(engine)
    parts = [{'type': 'text', 'text': 'Hello '}, {'type': 'text', 'text': 'world'}]
    if media:
        parts.append({'type': media})
    await store.append_transcript(
        None,
        'user-event',
        'person_u',
        'user',
        bot_id='b',
        workspace_id='w',
        content_json={'role': 'user', 'content': parts},
    )
    await store.append_transcript(None, 'reply', 'person_u', 'assistant', bot_id='b', workspace_id='w', content='reply')
    result = await store.pop_last_turn('person_u', 'b', 'w', None, require_text=True)
    remaining = await store.get_legacy_provider_messages('person_u', bot_id='b', workspace_id='w')
    if media:
        assert result is None and len(remaining) == 2
    else:
        assert result.content == 'Hello world' and remaining == []


@pytest.mark.asyncio
async def test_pop_last_turn_preserves_other_bot_and_previous_turn(context_service):
    _, engine = context_service
    store = TranscriptStore(engine)
    for bot in ('b', 'other'):
        for role, text in [('user', 'first'), ('assistant', 'one'), ('user', 'second'), ('assistant', 'two')]:
            await store.append_transcript(None, 'event', 'person_u', role, bot_id=bot, workspace_id='w', content=text)
    previous = await store.pop_last_turn('person_u', 'b', 'w', None, require_text=True)
    assert previous.content == 'second'
    for bot, expected in [('b', ['first', 'one']), ('other', ['first', 'one', 'second', 'two'])]:
        messages = await store.get_legacy_provider_messages('person_u', bot_id=bot, workspace_id='w')
        assert [message.content for message in messages] == expected


@pytest.mark.asyncio
async def test_debug_reset_uses_persisted_history_after_monitoring_retention(context_service):
    service, engine = context_service
    store = TranscriptStore(engine)
    bot = WEBSOCKET_PROXY_BOT_UUID
    group = 'websocketgroup_p:debug-tab'
    shared = f'group_{group}'
    member = f'groupmember_{len(group)}_{group}_websocket_p:debug-tab'
    private = 'person_websocket_p:debug-tab'
    neighbor = 'person_websocket_p:debug-other'
    for target in (private, shared, member, neighbor):
        await store.append_transcript(None, 'event', target, 'user', bot_id=bot, workspace_id='w', content='old')

    async def visible(target):
        return bool((await store.page_transcript(target, bot_id=bot, workspace_id='w'))[0])

    await service.reset_debug_chat_context('w', 'p', 'group', 'debug-tab')
    assert not await visible(member)
    assert not await visible(shared)
    assert await visible(private)
    await service.reset_debug_chat_context('w', 'p', 'person', 'debug-tab')
    assert not await visible(private)
    assert await visible(neighbor)
    await service.reset_debug_chat_context('w', 'p', 'person', 'debug-empty')
    assert await get_reset_generation(engine, 'w', bot, 'person_websocket_p:debug-empty') is None


@pytest.mark.asyncio
async def test_busy_debug_group_keeps_both_context_modes(context_service):
    from langbot.pkg.entity.errors.platform import SessionBusyError

    service, engine = context_service
    bot = WEBSOCKET_PROXY_BOT_UUID
    group = 'websocketgroup_p:debug-tab'
    shared = f'group_{group}'
    member = f'groupmember_{len(group)}_{group}_websocket_p:debug-tab'
    await TranscriptStore(engine).append_transcript(None, 'event', shared, 'user', bot_id=bot, workspace_id='w')
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentRun).values(
                run_id='run',
                event_id='evt',
                agent_id='agent',
                binding_id='binding',
                runner_id='runner',
                workspace_id='w',
                bot_id=bot,
                conversation_id=member,
                status='running',
            )
        )
    with pytest.raises(SessionBusyError):
        await service.reset_debug_chat_context('w', 'p', 'group', 'debug-tab')
    assert await get_reset_generation(engine, 'w', bot, shared) is None


@pytest.mark.asyncio
async def test_reset_preserves_logs_and_isolates_context(context_service):
    service, engine = context_service
    store = TranscriptStore(engine)
    for bot in ['b', 'b2']:
        await store.append_transcript(None, 'event', 'person_u', 'user', bot_id=bot, workspace_id='w', content='old')
    await service.reset_session_context('w', 'b', 'person_u')
    assert await get_reset_generation(engine, 'w', 'b', 'person_u')
    async with engine.connect() as conn:
        assert (await conn.execute(sa.select(sa.func.count()).select_from(Transcript))).scalar() == 2
        assert (await conn.execute(sa.select(sa.func.count()).select_from(MonitoringSession))).scalar() == 1
        remaining = (
            await conn.execute(
                sa.select(
                    RunnerState.workspace_id, RunnerState.bot_id, RunnerState.conversation_id, RunnerState.scope
                ).where(RunnerState.runner_id == 'runner')
            )
        ).all()
        assert set(remaining) == {
            ('w', 'b2', 'person_u', 'conversation'),
            ('w2', 'b', 'person_u', 'conversation'),
            ('w', 'b', 'person_other', 'conversation'),
            ('w', 'b', 'person_u', 'actor'),
        }
    page = await store.page_transcript('person_u', bot_id='b', workspace_id='w')
    assert not page[0]
    assert (await store.page_transcript('person_u', bot_id='b2', workspace_id='w'))[0]
    await store.append_transcript(None, 'new', 'person_u', 'user', bot_id='b', workspace_id='w', content='fresh')
    assert len((await store.page_transcript('person_u', bot_id='b', workspace_id='w'))[0]) == 1
    await service.reset_session_context('w', 'b', 'person_u')
    assert not (await store.page_transcript('person_u', bot_id='b', workspace_id='w'))[0]


@pytest.mark.asyncio
async def test_reset_refuses_wrong_scope_and_running_tasks(context_service):
    service, engine = context_service
    for workspace, bot in [('other', 'b'), ('w', 'other')]:
        with pytest.raises(LookupError):
            await service.reset_session_context(workspace, bot, 'person_u')
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentRun).values(
                run_id='run',
                event_id='evt',
                agent_id='agent',
                binding_id='binding',
                runner_id='runner',
                workspace_id='w',
                bot_id='b',
                conversation_id='person_u',
                status='running',
            )
        )
    with pytest.raises(RuntimeError):
        await service.reset_session_context('w', 'b', 'person_u')
    assert await get_reset_generation(engine, 'w', 'b', 'person_u') is None


@pytest.mark.asyncio
async def test_reset_starts_new_external_runner_conversation(context_service):
    from unit_tests.agent.test_state_store import FakeBinding, FakeEventEnvelope, make_descriptor
    from langbot.pkg.agent.runner.persistent_state_store import PersistentStateStore

    service, engine = context_service
    store = PersistentStateStore(engine)
    event = FakeEventEnvelope(workspace_id='w', bot_id='b', conversation_id='person_u')
    binding = FakeBinding()
    descriptor = make_descriptor()
    await store.apply_update_from_event(
        event, binding, descriptor, 'conversation', 'external.conversation_id', 'remote-old', None
    )
    assert (await store.build_snapshot_from_event(event, binding, descriptor))['conversation'][
        'external.conversation_id'
    ] == 'remote-old'
    await service.reset_session_context('w', 'b', 'person_u')
    snapshot = await store.build_snapshot_from_event(event, binding, descriptor)
    generation = await get_reset_generation(engine, 'w', 'b', 'person_u')
    assert isinstance(generation, str) and generation and generation not in {'remote-old', 'person_u'}
    assert 'external.conversation_id' not in snapshot['conversation']


@pytest.mark.asyncio
async def test_signed_http_reset_uses_normal_adapter_wiring_and_clears_persisted_history(context_service):
    import quart

    from langbot.pkg.api.http.context import ExecutionContext
    from langbot.pkg.platform.logger import EventLogger
    from langbot.pkg.platform.adapters.http_bot.adapter import HttpBotAdapter
    from langbot.pkg.platform.sources import http_bot_signing as signing

    service, engine = context_service
    app = SimpleNamespace(monitoring_service=service)
    context = ExecutionContext(instance_uuid='instance', workspace_uuid='w', placement_generation=1, bot_uuid='b')
    adapter = HttpBotAdapter(
        config={'inbound_secret': 'test-secret', 'signature_required': True},
        logger=EventLogger('test', app, context, 'b'),
    )
    # Match BotManager's injection path; no synthetic attributes or model_construct.
    assert hasattr(adapter, 'ap')
    adapter.ap = app
    adapter.set_bot_uuid('b')
    store = TranscriptStore(engine)
    for conversation in ('person_u', 'person_peer'):
        await store.append_transcript(None, 'event', conversation, 'user', bot_id='b', workspace_id='w', content='old')
    web = quart.Quart(__name__)
    body = json.dumps({'session_id': 'u', 'session_type': 'person'}).encode()
    timestamp, signature = signing.sign('test-secret', body)
    async with web.test_request_context(
        '/bots/b/reset',
        method='POST',
        data=body,
        headers={signing.HEADER_TIMESTAMP: timestamp, signing.HEADER_SIGNATURE: signature},
    ):
        response, status = await adapter.handle_unified_webhook('b', 'reset', quart.request)
        assert status == 200
        assert (await response.get_json())['data'] == {'session_id': 'u', 'removed': True}
    assert not (await store.page_transcript('person_u', bot_id='b', workspace_id='w'))[0]
    assert (await store.page_transcript('person_peer', bot_id='b', workspace_id='w'))[0]
    async with engine.connect() as conn:
        assert (await conn.execute(sa.select(sa.func.count()).select_from(Transcript))).scalar() == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', [None, 'member', 'group'])
async def test_reset_group_per_sender_session(context_service, mode):
    from langbot.pkg.entity.persistence.pipeline import LegacyPipeline

    service, engine = context_service
    store = TranscriptStore(engine)
    async with engine.begin() as conn:
        await conn.execute(
            sa.insert(MonitoringSession).values(
                workspace_uuid='w',
                bot_id='b',
                session_id='groupmember_4_g100_u42',
                bot_name='Bot',
                pipeline_id='p',
                pipeline_name='Pipeline',
                user_id='u42',
                user_name='Alice',
                start_time=datetime.datetime.utcnow(),
                last_activity=datetime.datetime.utcnow(),
            )
        )
        if mode:
            await conn.execute(
                sa.insert(LegacyPipeline).values(
                    uuid='p',
                    workspace_uuid='w',
                    name='chat',
                    description='',
                    for_version='1',
                    stages=[],
                    config={'ai': {'runner': {'group-context': mode}}},
                )
            )
    target = 'group_g100' if mode == 'group' else 'groupmember_4_g100_u42'
    await store.append_transcript(None, 'event', target, 'user', bot_id='b', workspace_id='w', content='old')
    result = await service.reset_session_context('w', 'b', 'groupmember_4_g100_u42')
    assert result == {'reset': True, 'session_id': 'groupmember_4_g100_u42'}
    assert await get_reset_generation(engine, 'w', 'b', target)
    assert not await get_reset_generation(engine, 'w', 'b', 'groupmember_4_g100_u43')
    assert not (await store.page_transcript(target, bot_id='b', workspace_id='w'))[0]


@pytest.mark.asyncio
async def test_reset_whole_group_resets_shared_and_member_conversations(context_service):
    """HTTP Bot group reset sends ``group_<id>``; groups are monitored per member."""
    service, engine = context_service
    store = TranscriptStore(engine)
    async with engine.begin() as conn:
        for session_id in ('groupmember_4_g100_u42', 'groupmember_4_g100_u43', 'groupmember_6_g100_x_u44'):
            await conn.execute(
                sa.insert(MonitoringSession).values(
                    workspace_uuid='w',
                    bot_id='b',
                    session_id=session_id,
                    bot_name='Bot',
                    pipeline_id='p',
                    pipeline_name='Pipeline',
                    start_time=datetime.datetime.utcnow(),
                    last_activity=datetime.datetime.utcnow(),
                )
            )
    for target in ('group_g100', 'groupmember_4_g100_u42', 'groupmember_4_g100_u43'):
        await store.append_transcript(None, 'event', target, 'user', bot_id='b', workspace_id='w', content='old')

    result = await service.reset_session_context('w', 'b', 'group_g100')

    assert result == {'reset': True, 'session_id': 'group_g100'}
    for target in ('group_g100', 'groupmember_4_g100_u42', 'groupmember_4_g100_u43'):
        assert await get_reset_generation(engine, 'w', 'b', target)
        assert not (await store.page_transcript(target, bot_id='b', workspace_id='w'))[0]
    # A different group whose ID merely starts with the same text is untouched.
    assert not await get_reset_generation(engine, 'w', 'b', 'groupmember_6_g100_x_u44')
    with pytest.raises(LookupError):
        await service.reset_session_context('w', 'b', 'group_g999')


@pytest.mark.asyncio
async def test_reset_conversation_handles_missing_query_session(context_service):
    from langbot.pkg.agent.runner.context_reset import reset_conversation
    from langbot_plugin.api.entities.builtin.provider import session as provider_session

    _, engine = context_service
    get_session_calls = 0

    class SessionMgr:
        async def get_session(self, q):
            nonlocal get_session_calls
            get_session_calls += 1
            return None

    ap = SimpleNamespace(persistence_mgr=Persistence(engine), sess_mgr=SessionMgr())
    query = SimpleNamespace(
        workspace_uuid='w',
        bot_uuid='b',
        _execution_context=SimpleNamespace(workspace_uuid='w'),
        launcher_type=provider_session.LauncherTypes.PERSON,
        launcher_id='u1',
        sender_id='u1',
        session=None,
        use_prompt_name='default',
        pipeline_uuid='p',
    )

    await reset_conversation(ap, query, conversation_id='person_u1')
    assert get_session_calls == 0
    assert await get_reset_generation(engine, 'w', 'b', 'person_u1')

    session = SimpleNamespace(using_conversation=object(), _command_model_uuid='model-1')
    query.session = session
    await reset_conversation(ap, query, conversation_id='person_u2')
    assert session.using_conversation is None
    assert session._command_model_uuid is None
    assert await get_reset_generation(engine, 'w', 'b', 'person_u2')


@pytest.mark.parametrize(
    ('session_id', 'kind', 'target'),
    [('person_u', 'person', 'u'), ('GROUP_g_1', 'group', 'g_1'), ('groupmember_3_g_1_u', 'group', 'g_1')],
)
async def test_send_session_message(context_service, session_id, kind, target):
    service, engine = context_service
    async with engine.begin() as conn:
        await conn.execute(sa.update(MonitoringSession).values(session_id=session_id))
    adapter = AsyncMock()
    service.ap.platform_mgr = SimpleNamespace(get_bot_by_uuid=AsyncMock(return_value=SimpleNamespace(adapter=adapter)))
    service.ap.bot_service = BotService(service.ap)
    service.ap.bot_service.get_bot = AsyncMock(return_value={})
    await service.send_session_message('w', 'b', session_id, 'hello')
    adapter.send_message.assert_awaited_once()
    actual_kind, actual_id, chain = adapter.send_message.await_args.args
    assert (actual_kind, actual_id) == (kind, target)
    assert len(chain.root) == 1 and chain.root[0].text == 'hello'


async def test_send_session_message_rejects_invalid_or_unrelated_sessions(context_service):
    service, _ = context_service
    service.ap.bot_service = AsyncMock()
    for workspace, bot in [('other', 'b'), ('w', 'other')]:
        with pytest.raises(LookupError):
            await service.send_session_message(workspace, bot, 'person_u', 'hi')
    for session_id, text in [('person_u', '  '), ('groupmember_bad', 'hi'), ('unknown_u', 'hi'), ('group_', 'hi')]:
        with pytest.raises(ValueError):
            await service.send_session_message('w', 'b', session_id, text)
    service.ap.bot_service.send_message.assert_not_awaited()
