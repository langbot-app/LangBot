"""Only committed messages can join a debounce window or the shutdown drain."""

import asyncio
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from langbot_plugin.api.entities.builtin.provider.session import LauncherTypes

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.pipeline.aggregator import MessageAggregator
from langbot.pkg.pipeline.pool import QueryPool
from tests.factories import friend_message_event, text_chain


@pytest.fixture
async def inbox():
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    db = PersistenceManager(object(), mode=PersistenceMode.CLOUD_RUNTIME)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    context = ExecutionContext('instance', 'workspace', 1, bot_uuid='bot', pipeline_uuid='chat')

    async def active(*args, **kwargs):
        return context

    policy = {'trigger': {'message-aggregation': {'enabled': True, 'delay': 10}}}
    pool = QueryPool()
    app = SimpleNamespace(
        instance_config=SimpleNamespace(data={}),
        logger=logging.getLogger(__name__),
        persistence_mgr=db,
        query_pool=pool,
        workspace_service=SimpleNamespace(get_execution_binding=active),
        message_policy_mgr=SimpleNamespace(effective_policy=lambda *args, **kwargs: policy),
    )
    inbox = MessageAggregator(app)

    async def send(text):
        chain = text_chain(text)
        event = friend_message_event(chain)
        fields = dict(
            bot_uuid='bot',
            launcher_type=LauncherTypes.PERSON,
            launcher_id=1,
            sender_id=1,
            message_event=event,
            message_chain=chain,
            adapter=None,
            pipeline_uuid='chat',
            execution_context=context,
        )
        entry = await pool.add_query(**fields, enqueue=False, allow_eviction=False)
        object.__setattr__(event, '_entry_query', entry)
        await inbox.add_message(**fields)
        return entry

    try:
        yield db, pool, inbox, send
    finally:
        await inbox.flush_all()
        await engine.dispose()


@pytest.mark.parametrize('before,after', [(False, False), (True, False), (False, True), (True, True)])
async def test_rollback_cannot_replay_or_displace_committed_neighbors(inbox, before, after):
    db, pool, aggregator, send = inbox
    if before:
        async with db.tenant_uow('workspace'):
            await send('first')
    with pytest.raises(ValueError, match='rollback'):
        async with db.tenant_uow('workspace'):
            discarded = await send('discarded')
            raise ValueError('rollback')
    if after:
        async with db.tenant_uow('workspace'):
            await send('last')

    await aggregator.flush_all()
    expected = [text for text, keep in [('first', before), ('last', after)] if keep]
    assert [str(q.message_chain) for q in pool.queries] == (['\n'.join(expected)] if expected else [])
    assert await pool.get_query('workspace', discarded.query_uuid) is None


async def test_drain_cannot_publish_an_open_transaction(inbox):
    db, pool, aggregator, send = inbox
    async with db.tenant_uow('workspace'):
        await send('first')
        await send('last')
        await asyncio.wait_for(aggregator.flush_all(), timeout=1)
        assert [str(q.message_chain) for q in pool.queries] == []
    # The next non-transactional arrival must not overtake the committed pair.
    await send('tail')
    await aggregator.flush_all()
    assert [str(q.message_chain) for q in pool.queries] == ['first\nlast\ntail']


async def test_drain_waits_for_a_timer_that_already_claimed_its_message(inbox):
    _, pool, aggregator, send = inbox
    claimed, resume = asyncio.Event(), asyncio.Event()
    service = aggregator.ap.workspace_service
    delivery = None
    active = service.get_execution_binding

    async def delayed_binding(*args, **kwargs):
        nonlocal delivery
        delivery = asyncio.current_task()
        claimed.set()
        await resume.wait()
        return await active(*args, **kwargs)

    service.get_execution_binding = delayed_binding
    aggregator.ap.message_policy_mgr.effective_policy()['trigger']['message-aggregation']['delay'] = 1
    try:
        async with asyncio.timeout(6):
            entry = await send('pending')
            await claimed.wait()
            assert not pool.queries
            # The timer can only continue once the drain gives up the event loop.
            asyncio.get_running_loop().call_soon(resume.set)
            await aggregator.flush_all()
            assert [q.query_uuid for q in pool.queries] == [entry.query_uuid]
    finally:
        resume.set()
        if delivery is not None:
            await delivery
