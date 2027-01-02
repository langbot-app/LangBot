"""Stream replies through the SDK, real output policy and a recording platform."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langbot_plugin.api.entities.builtin.platform import events, entities, message
from langbot_plugin.api.entities.builtin.runner.context_access import ContextAPICapabilities
from langbot_plugin.api.entities.context import EventContext
from langbot_plugin.api.proxies.runner import RunnerAPIProxy
from langbot_plugin.api.proxies.runner.common import PermissionDeniedError
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.agent.runner.reply_stream import ReplyStreamRequest, ReplyStreamSession
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
from tests.factories import FakePlatform, text_chain
from unit_tests.pipeline.scheduling import enqueue, make_app


class Platform(FakePlatform):
    def __init__(self, native=True):
        super().__init__(stream_output_supported=native)
        self.cards = {}

    async def create_message_card(self, message_id, event):
        assert message_id not in self.cards
        self.cards[message_id] = event
        return True

    @property
    def frames(self):
        return [(chunk['bot_message'].all_content, chunk['is_final']) for chunk in self.get_outbound_chunks()]


def session(platform, source=None, *, simulated=False, query=None):
    delivery = SimpleNamespace(
        surface='webui' if simulated else 'platform',
        platform_capabilities={'debug_mock': simulated},
        reply_target={'target_type': 'person', 'target_id': 'user-1', 'message_id': 'original'},
    )
    return ReplyStreamSession(
        SimpleNamespace(delivery=delivery), platform, source, policy_query=query, agent_hooks=query is not None
    )


def incoming():
    return events.MessageReceivedEvent(
        message_id='source-1',
        sender=entities.User(id='user-1'),
        chat_id='user-1',
        chat_type=entities.ChatType.PRIVATE,
        message_chain=text_chain(),
        source_platform_object=object(),
    )


def request(key, operation='update', text='hello'):
    return ReplyStreamRequest(stream_id=key, operation=operation, text=text)


def proxy_for(host, *, allowed=True, advertised=True):
    if not hasattr(RunnerAPIProxy, 'reply_stream'):
        pytest.skip('SDK does not provide the optional streaming reply API')
    context = SimpleNamespace(
        run_id='run-1',
        runtime=SimpleNamespace(deadline_at=None),
        context=SimpleNamespace(available_apis=ContextAPICapabilities(reply_stream=advertised)),
        resources=SimpleNamespace(
            models=[],
            knowledge_bases=[],
            tools=[SimpleNamespace(tool_name='event_reply', operations=['call'])] if allowed else [],
        ),
    )
    requests = []
    return RunnerAPIProxy(context, bridge(host, requests)), requests


def bridge(host, requests):
    async def action(action, data, timeout, *, cancel_peer_on_cancel=False):
        requests.append(data)
        assert not cancel_peer_on_cancel and action == PluginToRuntimeAction.REPLY_STREAM
        assert data['run_id'] == 'run-1'
        frame = ReplyStreamRequest.model_validate({k: v for k, v in data.items() if k != 'run_id'})
        return {'result': await host.apply(frame)}

    return SimpleNamespace(call_action=action)


@pytest.mark.parametrize('native', [True, False])
async def test_agent_output_hooks_and_policy_follow_actual_delivery(native):
    app = make_app()
    query = await enqueue(app, group=True)
    events_seen, receipts = [], []

    async def respond(event, selected):
        events_seen.append(event.response_text)
        ctx = EventContext.from_event(event)
        ctx.event.reply_message_chain = text_chain('revised draft')
        return ctx

    async def record(context, ingress, event):
        receipts.append((context.workspace_uuid, ingress, sorted(event['actions'], key=lambda action: action['kind'])))

    app.plugin_connector = SimpleNamespace(emit_event=respond)
    app.monitoring_service = SimpleNamespace(record_policy_event=record)
    app.sensitive_meta = SimpleNamespace(data={'words': ['draft'], 'mask': '*', 'mask_word': 'answer'})
    policy = MessagePolicyRuntime(
        app,
        {
            'safety': {'content-filter': {'scope': 'all', 'check-sensitive-words': True}},
            'output': {
                'misc': {'at-sender': True, 'quote-origin': True},
                'force-delay': {'min': 0.005, 'max': 0.005},
                'message-conversion': {'strategy': 'forward', 'threshold': 4},
            },
        },
    )
    await policy.initialize()
    policy.attach(query)
    object.__setattr__(query, '_policy_ingress_id', 'turn')
    platform = Platform(native)
    host = session(platform, query.message_event, query=query)
    api, _ = proxy_for(host)
    async with api.reply_stream() as stream:
        await stream.update('partial')
        await stream.update('complete')
    await host.close()
    assert events_seen == ['complete']
    actions = [{'kind': 'delay', 'ms': 5}, {'kind': 'at'}, {'kind': 'quote'}]
    if native:
        # A visible card keeps its snapshots, even when the completed hook supplies a new reply.
        assert platform.frames == [('partial', False), ('complete', False), ('complete', True)]
        assert not platform.get_outbound_messages()
        final = platform.last_chunk()
        assert final['message'][-1].text == 'complete'
    else:
        assert not platform.frames
        [final] = platform.get_outbound_messages()
        forwarded = final['message'][-1]
        assert isinstance(forwarded, message.Forward)
        assert str(forwarded.node_list[0].message_chain) == 'revised answer'
        actions.insert(0, {'kind': 'long_text', 'strategy': 'forward'})
    assert isinstance(final['message'][0], message.At) and final['quote_origin']
    assert receipts == [('workspace', 'turn', sorted(actions, key=lambda action: action['kind']))]


@pytest.mark.parametrize('suppressed', [True, False])
async def test_buffered_receipt_follows_plugin_rewrite_or_suppression(suppressed):
    app = make_app()
    query = await enqueue(app)

    async def respond(event, selected):
        ctx = EventContext.from_event(event)
        if suppressed:
            ctx.prevent_default()
        else:
            ctx.event.reply_message_chain = text_chain('public reply')
        return ctx

    app.plugin_connector = SimpleNamespace(emit_event=respond)
    (await app.message_policy_mgr.neutral_runtime()).attach(query)
    platform = Platform(False)
    host = session(platform, query.message_event, query=query)
    record = AsyncMock()
    await host.apply(request(uuid4(), 'finish', 'draft'), on_delivery=record)
    await host.close()
    if suppressed:
        assert not platform.get_outbound_messages()
        record.assert_not_awaited()
    else:
        [reply] = platform.get_outbound_messages()
        assert str(reply['message']) == 'public reply'
        record.assert_awaited_once_with(reply['message'], True)


async def test_neutral_agent_reply_preserves_message():
    app = make_app()
    query = await enqueue(app)

    async def pass_through(event, selected):
        return EventContext.from_event(event)

    app.plugin_connector = SimpleNamespace(emit_event=pass_through)
    (await app.message_policy_mgr.neutral_runtime()).attach(query)
    platform = Platform(False)
    host = session(platform, query.message_event, query=query)
    await host.apply(request(uuid4(), 'finish'))
    await host.close()
    [reply] = platform.get_outbound_messages()
    assert reply['source'] is query.message_event and not reply['quote_origin']
    assert str(reply['message']) == 'hello'


@pytest.mark.parametrize('mode', ['streaming', 'buffered', 'target', 'non-message', 'simulated'])
async def test_sdk_turn_reaches_only_its_delivery_surface(mode):
    source = incoming()
    if mode == 'target':
        source = None
    if mode == 'non-message':
        source = events.PlatformSpecificEvent(
            type='platform.specific', adapter_name='wecombot-omni', action='test.event', data={}
        )
    platform = Platform(mode != 'buffered')
    host = session(platform, source, simulated=mode == 'simulated')
    api, _ = proxy_for(host)
    async with api.reply_stream() as stream:
        await stream.update('hello')
        await stream.update('hello world')
        assert not platform.get_outbound_messages()
    await host.close()
    assert stream.result['status'] == 'completed' and stream.result['text'] == 'hello world'
    if mode == 'streaming':
        assert platform.frames == [('hello', False), ('hello world', False), ('hello world', True)]
        [card] = platform.cards
        assert platform.cards[card].source_platform_object is source.source_platform_object
        assert not platform.get_outbound_messages()
        for sequence, chunk in enumerate(platform.get_outbound_chunks(), 1):
            reply = chunk['bot_message']
            assert reply.resp_message_id == card and reply.msg_sequence == sequence
            assert reply.tool_calls is None and reply.is_final == chunk['is_final']
        return
    assert not platform.frames and not platform.cards
    if mode == 'simulated':
        assert stream.result['mock'] and not platform.get_outbound_messages()
        return
    [delivered] = platform.get_outbound_messages()
    assert str(delivered['message']) == 'hello world'
    if mode == 'buffered':
        assert (
            delivered['type'] == 'reply' and delivered['source'].source_platform_object is source.source_platform_object
        )
    else:
        assert (delivered['type'], delivered['target_type'], delivered['target_id']) == ('send', 'person', 'user-1')


async def test_target_streaming_card_reuses_the_same_destination():
    class TargetPlatform(Platform):
        async def create_message_card_for_target(self, message_id, target_type, target_id):
            self.cards[message_id] = (target_type, target_id)
            return True

        async def reply_message_chunk_for_target(self, *, message_id, content, is_final):
            updates.append((self.cards[message_id], content, is_final))

    updates = []
    platform = TargetPlatform()
    host = session(platform)
    key = uuid4()
    await host.apply(request(key))
    result = await host.apply(request(key, 'finish', 'hello world'))
    await host.close()
    assert result['delivery'] == 'streaming' and len(platform.cards) == 1
    assert updates == [(('person', 'user-1'), 'hello', False), (('person', 'user-1'), 'hello world', True)]
    assert not platform.get_outbound_messages()


@pytest.mark.parametrize('native', [True, False])
@pytest.mark.parametrize('error', [RuntimeError, asyncio.CancelledError])
async def test_exception_only_finalizes_an_already_visible_card(native, error):
    platform = Platform(native)
    host = session(platform, incoming())
    api, _ = proxy_for(host)
    with pytest.raises(error):
        async with api.reply_stream() as stream:
            await stream.update('partial')
            raise error()
    expected = [('partial', False), ('partial', True)] if native else []
    assert platform.frames == expected
    await host.close()
    assert platform.frames == expected and not platform.get_outbound_messages()


@pytest.mark.parametrize('allowed,advertised', [(False, True), (True, False)])
async def test_unavailable_stream_never_reaches_the_host(allowed, advertised):
    api, requests = proxy_for(session(Platform(), incoming()), allowed=allowed, advertised=advertised)
    with pytest.raises(PermissionDeniedError):
        async with api.reply_stream():
            pytest.fail('unexpected stream')
    assert not requests


async def test_empty_stream_duplicate_finish_and_late_updates():
    platform = Platform(False)
    host = session(platform, incoming())
    record = AsyncMock(side_effect=RuntimeError('monitor unavailable'))
    await host.apply(request(uuid4(), 'finish', ''), on_delivery=record)
    assert not platform.get_outbound_messages()
    key = uuid4()
    await host.apply(request(key), on_delivery=record)
    record.assert_not_awaited()
    first = await host.apply(request(key, 'finish'), on_delivery=record)
    assert await host.apply(request(key, 'finish'), on_delivery=record) == first
    record.assert_awaited_once_with(text_chain('hello'), True)
    with pytest.raises(ValueError, match='closed'):
        await host.apply(request(key))
    await host.close()
    with pytest.raises(ValueError, match='ended'):
        await host.apply(request(uuid4()))
    assert [str(m['message']) for m in platform.get_outbound_messages()] == ['hello']


async def test_uncertain_final_send_is_not_retried_by_finish_or_cleanup():
    class LostAcknowledgement(Platform):
        async def reply_message(self, *args, **kwargs):
            await super().reply_message(*args, **kwargs)
            raise TimeoutError('Response lost')

    platform = LostAcknowledgement(False)
    host = session(platform, incoming())
    key = uuid4()
    record = AsyncMock()
    with pytest.raises(TimeoutError):
        await host.apply(request(key, 'finish'), on_delivery=record)
    with pytest.raises(ValueError, match='closed'):
        await host.apply(request(key, 'finish'), on_delivery=record)
    record.assert_awaited_once_with(text_chain('hello'), False)
    await host.close()
    assert [str(m['message']) for m in platform.get_outbound_messages()] == ['hello']


@pytest.mark.parametrize('failure', ['failed', 'inflight'])
async def test_cleanup_settles_an_interrupted_card_exactly_once(failure):
    started = asyncio.Event()

    class Interrupted(Platform):
        async def reply_message_chunk(self, **kwargs):
            if kwargs['is_final']:
                return await super().reply_message_chunk(**kwargs)
            started.set()
            if failure == 'failed':
                raise RuntimeError('update failed')
            await asyncio.Event().wait()

    platform = Interrupted()
    host = session(platform, incoming())
    async with asyncio.timeout(3):
        task = asyncio.create_task(host.apply(request(uuid4())))
        try:
            await started.wait()
            if failure == 'failed':
                with pytest.raises(RuntimeError, match='update failed'):
                    await task
            else:
                await host.close()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            await host.close()
    assert platform.frames == [('hello', True)]
    assert not platform.get_outbound_messages()


async def test_stream_budget_and_buffered_replies_are_local_to_one_run():
    platform = Platform(False)
    first = session(platform, incoming())
    second = session(platform, incoming())
    key = uuid4()
    await first.apply(request(key, text='unpublished'))
    for _ in range(15):
        await first.apply(request(uuid4(), 'finish', ''))
    with pytest.raises(ValueError, match='at most'):
        await first.apply(request(uuid4()))
    await second.apply(request(key, 'finish', 'second'))
    await second.close()
    await first.close()
    assert [str(m['message']) for m in platform.get_outbound_messages()] == ['second']


async def test_shared_adapter_keeps_independent_cards_when_two_runs_reuse_a_plugin_id():
    platform = Platform()
    first, second = session(platform, incoming()), session(platform, incoming())
    key = uuid4()
    await first.apply(request(key, text='first'))
    await second.apply(request(key, text='second'))
    await first.close()
    await second.close()
    assert len(platform.cards) == 2 and str(key) not in platform.cards
    histories = {card: [] for card in platform.cards}
    for frame in platform.get_outbound_chunks():
        histories[frame['bot_message'].resp_message_id].append((str(frame['message']), frame['is_final']))
    assert sorted(histories.values()) == [[(word, False), (word, True)] for word in ('first', 'second')]


async def test_event_processor_emits_one_trace_for_the_stream():
    from langbot_plugin.api.definition.components.runner import Runner, RunnerContext

    source = incoming()
    platform = Platform()
    host = session(platform, source)
    processor = Runner()
    processor.bind_runtime(plugin_runtime_handler=bridge(host, []))

    @processor.handler(events.MessageReceivedEvent)
    async def handle(ctx):
        async with ctx.reply_stream() as stream:
            await stream.update('one')
            await stream.update('one two')

    context = RunnerContext.model_validate(
        {
            'run_id': 'run-1',
            'trigger': {'type': source.type},
            'event': {
                'event_id': 'one',
                'event_type': source.type,
                'source': 'test',
                'data': source.model_dump(mode='json', exclude={'source_platform_object', 'legacy_event'}),
            },
            'input': {},
            'delivery': {'surface': 'test'},
            'context': {'available_apis': {'reply_stream': True}},
            'resources': {'tools': [{'tool_name': 'event_reply', 'tool_type': 'platform', 'operations': ['call']}]},
            'runtime': {},
        }
    )
    results = [result async for result in processor.invoke(context)]
    await host.close()
    assert [r.type for r in results] == ['tool.call.started', 'tool.call.completed', 'run.completed']
    assert results[1].data['result']['text'] == 'one two'
    assert platform.frames == [('one', False), ('one two', False), ('one two', True)]
