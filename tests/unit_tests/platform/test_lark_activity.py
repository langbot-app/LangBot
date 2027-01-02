import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from langbot_plugin.api.entities.builtin.platform import message as messages
from tests.unit_tests.platform.test_lark_eba_adapter import DummyResponse, make_adapter


def source(message_id='incoming', tenant='tenant-a'):
    return SimpleNamespace(
        message_id=message_id, source_platform_object=SimpleNamespace(header=SimpleNamespace(tenant_key=tenant))
    )


def text(value):
    return messages.MessageChain([messages.Plain(text=value)])


async def finish(adapter, event, tool_calls=None):
    await adapter.reply_message_chunk(
        message_source=event,
        message=text('Final answer'),
        bot_message=SimpleNamespace(
            resp_message_id='answer',
            msg_sequence=8,
            tool_calls=tool_calls,
            all_content='Final answer',
        ),
        is_final=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('model_first', [True, False])
@pytest.mark.parametrize('tool_calls', [None, []])
async def test_progress_and_answer_share_one_card(model_first, tool_calls):
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    if model_first:
        await adapter.create_message_card('answer', event)
    for notice in ['Searching knowledge', 'Calling tool A', 'Calling tool B']:
        await adapter.reply_progress(event, text(notice))
    if not model_first:
        await adapter.create_message_card('answer', event)
    await finish(adapter, event, tool_calls)
    await adapter.reply_progress(event, text('Late progress'))
    adapter.api_client.im.v1.message.areply.assert_awaited_once()
    adapter.api_client.cardkit.v1.card.acreate.assert_awaited_once()
    updates = adapter.api_client.cardkit.v1.card_element.acontent.await_args_list
    assert [call.args[0].request_body.content for call in updates] == [
        'Searching knowledge',
        'Calling tool A',
        'Calling tool B',
    ]
    assert [call.args[0].request_body.sequence for call in updates] == [1, 2, 3]
    final_request = adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0]
    assert 'Final answer' in final_request.request_body.card.data
    assert 'Calling tool' not in final_request.request_body.card.data
    assert final_request.request_body.sequence == 4
    assert not adapter.card_id_dict
    assert not adapter.card_sequence_dict
    assert not adapter.card_last_update_dict


@pytest.mark.asyncio
async def test_concurrent_progress_creates_one_reply():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()

    async def delayed_reply(*args):
        await asyncio.sleep(0)
        return DummyResponse(SimpleNamespace(message_id='reply'))

    adapter.api_client.im.v1.message.areply.side_effect = delayed_reply
    await asyncio.gather(*(adapter.reply_progress(event, text(f'tool {i}')) for i in range(5)))
    adapter.api_client.im.v1.message.areply.assert_awaited_once()
    assert [
        c.args[0].request_body.sequence for c in adapter.api_client.cardkit.v1.card_element.acontent.await_args_list
    ] == [1, 2, 3, 4, 5]


@pytest.mark.asyncio
async def test_progress_isolates_inbound_messages_and_tenants():
    adapter = make_adapter({'enable-stream-reply': True})
    object.__setattr__(adapter, 'request_option', MagicMock(side_effect=lambda tenant=None: tenant))
    adapter.api_client.cardkit.v1.card.acreate.side_effect = [
        DummyResponse(SimpleNamespace(card_id='card-a')),
        DummyResponse(SimpleNamespace(card_id='card-b')),
    ]
    first, second = source(), source('incoming-b', 'tenant-b')
    await adapter.reply_progress(first, text('A'))
    await adapter.reply_progress(second, text('B'))
    await adapter.create_message_card('answer', first)
    await finish(adapter, first)
    assert list(adapter.card_id_dict.values()) == ['card-b']
    assert [c.args[1] for c in adapter.api_client.cardkit.v1.card.acreate.await_args_list] == ['tenant-a', 'tenant-b']
    assert [c.args[1] for c in adapter.api_client.cardkit.v1.card_element.acontent.await_args_list] == [
        'tenant-a',
        'tenant-b',
    ]
    assert adapter.api_client.cardkit.v1.card.aupdate.await_args.args[1] == 'tenant-a'


@pytest.mark.asyncio
async def test_failed_progress_does_not_retry_or_prevent_answer():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    adapter.api_client.im.v1.message.areply.side_effect = [
        RuntimeError('temporary failure'),
        DummyResponse(SimpleNamespace(message_id='reply')),
    ]
    with pytest.raises(RuntimeError, match='temporary failure'):
        await adapter.reply_progress(event, text('tool A'))
    await adapter.reply_progress(event, text('tool B'))
    assert not adapter.card_id_dict
    assert not adapter.card_sequence_dict
    adapter.api_client.im.v1.message.areply.assert_awaited_once()
    await adapter.create_message_card('answer', event)
    await finish(adapter, event)
    assert adapter.api_client.im.v1.message.areply.await_count == 2
    adapter.api_client.cardkit.v1.card.aupdate.assert_awaited_once()


@pytest.mark.asyncio
async def test_interruption_finishes_provisional_card():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    await adapter.reply_progress(event, text('tool A'))
    result = await adapter.reply_message(event, text('Request interrupted'))
    await adapter.reply_progress(event, text('late tool'))
    adapter.api_client.im.v1.message.areply.assert_awaited_once()
    assert result.message_id == 'reply-msg'
    assert 'Request interrupted' in adapter.api_client.cardkit.v1.card.aupdate.await_args.args[0].request_body.card.data
    assert not adapter.card_id_dict


@pytest.mark.asyncio
async def test_nonstreaming_progress_retains_normal_messages():
    adapter = make_adapter()
    event = source()
    await adapter.reply_progress(event, text('tool A'))
    await adapter.reply_progress(event, text('tool B'))
    assert adapter.api_client.im.v1.message.areply.await_count == 2
    adapter.api_client.cardkit.v1.card.acreate.assert_not_awaited()


@pytest.mark.asyncio
async def test_explicit_answer_streams_are_not_merged():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    await adapter.create_message_card('first', event)
    await adapter.create_message_card('second', event)
    assert adapter.api_client.im.v1.message.areply.await_count == 2


@pytest.mark.asyncio
async def test_chat_activity_uses_progress_card_through_message_policy():
    from langbot.pkg.pipeline import activity
    from langbot.pkg.message_policy.runtime import MessagePolicyRuntime
    from unit_tests.pipeline.scheduling import enqueue, make_app

    ap = make_app()
    query = await enqueue(ap)
    MessagePolicyRuntime(ap, {}).attach(query, {'output': {'misc': {'activity-enabled': True}}})
    query.adapter = make_adapter({'enable-stream-reply': True})
    query.message_event = source()
    await activity.notify_activity(ap, query, 'tool', 'search')
    await activity.notify_activity(ap, query, 'knowledge', 'docs')
    await query.adapter.create_message_card('answer', query.message_event)
    await finish(query.adapter, query.message_event)
    query.adapter.api_client.im.v1.message.areply.assert_awaited_once()
    updates = query.adapter.api_client.cardkit.v1.card_element.acontent.await_args_list
    assert len(updates) == 2
    assert 'search' in updates[0].args[0].request_body.content
    assert 'docs' in updates[1].args[0].request_body.content
    assert query.resp_messages == []
    assert not query.adapter.card_id_dict


@pytest.mark.asyncio
async def test_closed_streaming_card_continues_updating_same_message():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    response = DummyResponse()
    response.code = 300309
    response.msg = 'streaming mode is closed'
    response.success = lambda: False
    adapter.api_client.cardkit.v1.card_element.acontent.return_value = response
    await adapter.reply_progress(event, text('tool A'))
    await adapter.reply_progress(event, text('tool B'))
    await adapter.create_message_card('answer', event)
    await finish(adapter, event)
    adapter.api_client.im.v1.message.areply.assert_awaited_once()
    assert adapter.api_client.cardkit.v1.card.aupdate.await_count == 3
    assert not adapter.closed_streaming_cards


@pytest.mark.asyncio
async def test_cancelled_progress_releases_lock_and_allows_answer():
    adapter = make_adapter({'enable-stream-reply': True})
    event = source()
    adapter.api_client.im.v1.message.areply.side_effect = [
        asyncio.CancelledError(),
        DummyResponse(SimpleNamespace(message_id='reply')),
    ]
    with pytest.raises(asyncio.CancelledError):
        await adapter.reply_progress(event, text('tool A'))
    await adapter.reply_progress(event, text('tool B'))
    await asyncio.wait_for(adapter.create_message_card('answer', event), timeout=1)
    await finish(adapter, event)
    assert adapter.api_client.im.v1.message.areply.await_count == 2
