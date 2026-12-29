"""Offline semantic checks at IM protocol boundaries. All text is synthetic."""

from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.platform import message as pm
import pytest
from telegram import Message

from langbot.pkg.platform.adapters.aiocqhttp.message_converter import AiocqhttpMessageConverter
from langbot.pkg.platform.adapters.dingtalk.message_converter import DingTalkMessageConverter
from langbot.pkg.platform.adapters.discord.message_split import send_split
from langbot.pkg.platform.adapters.line.adapter import LineAdapter
from langbot.pkg.platform.adapters.line.message_converter import LineMessageConverter
from langbot.pkg.platform.adapters.officialaccount.message_converter import OfficialAccountMessageConverter
from langbot.pkg.platform.adapters.qqofficial.message_converter import QQOfficialMessageConverter
from langbot.pkg.platform.adapters.telegram.message_converter import TelegramMessageConverter
from langbot.pkg.platform.adapters.wecom.message_converter import WecomMessageConverter
from langbot.pkg.platform.adapters.wecombot.message_converter import WecomBotMessageConverter
from langbot.pkg.platform.adapters.wecomcs.message_converter import WecomCSMessageConverter
from langbot.pkg.platform.adapters.whatsapp.message_converter import WhatsAppMessageConverter
from langbot.pkg.platform.adapters.zalo.message_converter import ZaloMessageConverter
from langbot.pkg.platform.sources.mattermost import MattermostAdapter
from langbot.pkg.platform.sources.openclaw_weixin import OpenClawWeixinMessageConverter
from langbot.pkg.platform.sources.satori import SatoriMessageConverter
from langbot.pkg.platform.sources.wechatpad import WeChatPadMessageConverter
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.im_peers import (
    chain,
    line_mentions,
    kook_posts,
    lark_payloads,
    matrix_payloads,
    slack_posts,
    units,
    wecom_bot_posts,
)
from tests.unit_tests.platform.test_telegram_eba_adapter import _LimitedBot, make_adapter

pytestmark = pytest.mark.daily_semantic

# Expand short, shrinkable parameters to each platform's boundary in the test.
glyph = st.sampled_from(['x', 'é', '中', '😀', '𠀋', 'a\u0301', '👩‍💻', '🇨🇳'])
glyphs = st.lists(glyph, min_size=1, max_size=10)
tokens = glyphs.map(''.join)
edge = st.integers(-5, 5)


def check_chunks(original, chunks, limit, measure=len):
    sizes = [measure(chunk) for chunk in chunks]
    assert sizes and min(sizes) > 0 and max(sizes) <= limit, (limit, sizes)
    assert ''.join(chunks) == original, (len(original), sizes)


@pytest.mark.contract('semantic_im_wecom')
@pytest.mark.parametrize('converter', [WecomMessageConverter, WecomCSMessageConverter])
@semantic_examples
@given(prefix=tokens, position=edge, crossing=glyph, tail=tokens)
@example(prefix='界', position=-1, crossing='😀', tail='é')
async def test_wecom_text_budget_is_in_utf8_bytes(converter, prefix, position, crossing, tail):
    text = prefix + 'a' * (2048 + position - len(prefix.encode())) + crossing + tail
    requests = await converter.yiri2target(chain(text), None)
    assert all(item['type'] == 'text' for item in requests)
    check_chunks(text, [item['content'] for item in requests], 2048, lambda s: len(s.encode('utf-8')))


@pytest.mark.contract('semantic_im_line')
@semantic_examples
@given(prefix=tokens, slack=st.integers(0, 5), extra=st.integers(1, 11))
async def test_line_exact_fit_and_request_batches_keep_order(prefix, slack, extra):
    # A single component fits the wire budget; the chain needs multiple requests.
    body = prefix + 'a' * (5000 - slack - units(prefix))
    parts = [body] + [f'part-{i}' for i in range(extra)]
    # Include a full BMP chunk followed by a mixed-width continuation.
    parts.append('x' * 5000 + prefix)
    push = Mock()
    peer = SimpleNamespace(message_converter=LineMessageConverter, bot=SimpleNamespace(push_message=push))
    await LineAdapter.send_message(peer, 'person', 'Urecipient', chain(*parts))
    requests = [call.args[0] for call in push.call_args_list]
    assert all(r.to == 'Urecipient' and 1 <= len(r.messages) <= 5 for r in requests)
    texts = [m.text for r in requests for m in r.messages]
    check_chunks(''.join(parts), texts, 5000, units)
    assert texts == [*parts[:-1], 'x' * 5000, prefix]


@pytest.mark.contract('semantic_im_whatsapp')
@semantic_examples
@given(prefix=tokens, position=edge, suffix=tokens)
async def test_whatsapp_adjacent_text_shares_one_quote(prefix, position, suffix):
    tail = 'b' * (4096 + position - len(prefix)) + suffix
    message = pm.MessageChain(
        [pm.Quote(id='source', origin=pm.MessageChain([])), pm.Plain(text=prefix), pm.Plain(text=tail)]
    )
    outgoing = await WhatsAppMessageConverter.yiri2target(message)
    assert all(item.type == 'text' for item in outgoing)
    check_chunks(prefix + tail, [item.body['body'] for item in outgoing], 4096)
    assert [m.context_message_id for m in outgoing] == ['source'] + [None] * (len(outgoing) - 1)


@pytest.mark.contract('semantic_im_zalo')
@semantic_examples
@given(prefix=tokens, position=edge, suffix=tokens)
async def test_zalo_keeps_the_photo_between_text_runs(prefix, position, suffix):
    first = prefix + 'q' * (2000 + position - len(prefix))
    last = 'r' * 2000 + suffix
    url = 'https://example.test/photo.png'
    message = pm.MessageChain([pm.Plain(text=first), pm.Image(url=url), pm.Plain(text=last)])
    calls = await ZaloMessageConverter.yiri2target(message)
    methods = [name for name, _ in calls]
    assert methods.count('sendPhoto') == 1
    index = methods.index('sendPhoto')
    assert calls[index][1]['photo'] == url
    for original, run in [(first, calls[:index]), (last, calls[index + 1 :])]:
        assert all(name == 'sendMessage' for name, _ in run)
        check_chunks(original, [body['text'] for _, body in run], 2000)


@pytest.mark.contract('semantic_im_telegram')
@semantic_examples
@given(prefix=tokens, position=edge, suffix=tokens, repeats=st.integers(1, 3))
async def test_telegram_retry_keeps_topic_but_quotes_only_once(prefix, position, suffix, repeats):
    # The existing peer rejects overlong sends; inspect accepted messages only.
    text = prefix + 'a' * (4096 * repeats + position - units(prefix)) + suffix
    adapter = make_adapter()
    bot = _LimitedBot()
    object.__setattr__(adapter, 'bot', bot)
    result = await adapter._send_to_target('123#42', chain(text), reply_to_message_id=7)
    check_chunks(text, [call['text'] for call in bot.sent], 4096, units)
    assert {(call['chat_id'], call['message_thread_id']) for call in bot.sent} == {(123, 42)}
    assert [call.get('reply_to_message_id') for call in bot.sent] == [7] + [None] * (len(bot.sent) - 1)
    assert result.raw['message_ids'] == list(range(1, len(bot.sent) + 1))


@pytest.mark.contract('semantic_im_discord')
@semantic_examples
@given(prefix=tokens, position=st.integers(-5, 0), tail=glyphs)
@example(prefix='中', position=-1, tail=['👩‍💻', '🇨🇳'])
@example(prefix='😀', position=-1, tail=['a\u0301', 'x'])
async def test_discord_hard_cut_and_attachment_order(prefix, position, tail):
    # Plain tokens avoid whitespace normalization and Markdown fence rewriting.
    lead = prefix + 'x' * (2000 + position - len(prefix))
    text = lead + ''.join(tail)
    send = AsyncMock()
    await send_split(send, text, files=['parcel'], first_kwargs={'reference': 'source'})
    sent = [call.kwargs for call in send.await_args_list]
    check_chunks(text, [item['content'] for item in sent], 2000)
    # Reassembly alone would miss cuts inside a flag, combining mark or ZWJ sequence.
    boundaries = {len(lead) + len(''.join(tail[:i])) for i in range(len(tail) + 1)}
    assert len(sent[0]['content']) in boundaries
    assert [i for i, item in enumerate(sent) if item.get('reference') == 'source'] == [0]
    assert [i for i, item in enumerate(sent) if item.get('files') == ['parcel']] == [len(sent) - 1]


@pytest.mark.contract('semantic_im_payloads')
@semantic_examples
@given(left=tokens, right=tokens, margin=st.integers(0, 8))
async def test_bounded_posts_obey_the_destination_and_format(left, right, margin):
    # Slack inserts one newline when combining adjacent plain components.
    text = left + 's' * (40000 - len(left) - len(right) - 1 - margin)
    check_chunks(text + '\n' + right, await slack_posts(text, right), 40000)
    text = left + 'k' * (8000 - len(left) - margin)
    check_chunks(text, await kook_posts(text), 8000)
    bot_text = '界' * 6750 + 'a' * (230 - len(left.encode()) - margin) + left
    check_chunks(bot_text, await wecom_bot_posts(bot_text), 20480, lambda s: len(s.encode()))
    for mention in (True, False):
        [(kind, body)] = await lark_payloads(left, mention)
        if mention:
            assert kind == 'post'
            (line,) = body['zh_Hans']['content']
            assert line[0]['text'] == left and line[1]['tag'] == 'at' and line[1]['user_id'] == 'ou_parcel'
        else:
            assert kind == 'text' and body['text'] == left
    [event] = await matrix_payloads(left)
    assert event['msgtype'] == 'm.text' and event['body'] == left
    assert event['m.relates_to']['m.in_reply_to']['event_id'] == '$parent'


@pytest.mark.contract('semantic_im_mattermost')
@semantic_examples
@given(prefix=tokens, position=edge)
async def test_mattermost_rejects_oversize_before_posting(prefix, position):
    post = AsyncMock(return_value={'id': 'ok'})
    client = SimpleNamespace(_api_request=post)
    text = prefix + 'm' * (16383 + position - len(prefix))
    if position > 0:
        with pytest.raises(ValueError, match='16383'):
            await MattermostAdapter._post_message(client, 'ch', text, 'parent')
        post.assert_not_awaited()
    else:
        await MattermostAdapter._post_message(client, 'ch', text, 'parent')
        post.assert_awaited_once_with(
            'POST', '/posts', payload={'channel_id': 'ch', 'message': text, 'root_id': 'parent'}
        )


@pytest.mark.contract('semantic_im_components')
@semantic_examples
@given(first=tokens, last=tokens, user=st.integers(1, 9999))
async def test_mentions_do_not_consume_surrounding_text(first, last, user):
    uid = str(user)
    message = pm.MessageChain([pm.Plain(text=first), pm.At(target=uid, display='Courier'), pm.Plain(text=last)])
    segments, _, _ = await AiocqhttpMessageConverter.yiri2target(message)
    assert [s['type'] for s in segments] == ['text', 'at', 'text']
    assert [segments[0]['data']['text'], str(segments[1]['data']['qq']), segments[2]['data']['text']] == [
        first,
        uid,
        last,
    ]
    for target, expected in [('group', ''), ('channel', f'<qqbot-at-user id="{uid}" />'), ('c2c', '@Courier')]:
        result = await QQOfficialMessageConverter.yiri2target(message, target)
        assert result == [{'type': 'text', 'content': first + expected + last}]
    wx = await WecomBotMessageConverter.yiri2target(message)
    assert [(item['type'], item['text']) for item in wx] == [('text', first), ('text', '@Courier'), ('text', last)]
    assert await OfficialAccountMessageConverter.yiri2target(message) == '\n'.join([first, '@Courier', last])
    body, has_at = await DingTalkMessageConverter.yiri2target(message, markdown_enabled=False)
    assert has_at and body == first + '@Courier' + last


@pytest.mark.contract('semantic_im_encoding')
@semantic_examples
@given(left=tokens, right=tokens)
async def test_text_is_not_reinterpreted_as_markup_or_a_different_item_type(left, right):
    plain = left + '<&amp;><tag>' + right
    message = chain(plain)
    markup = await SatoriMessageConverter.yiri2target(message, None)
    assert '<' not in markup and '>' not in markup and unescape(markup) == plain
    assert await WeChatPadMessageConverter.yiri2target(message) == [{'type': 'text', 'content': plain}]
    assert await OpenClawWeixinMessageConverter.yiri2target(message) == [{'type': 1, 'text_item': {'text': plain}}]


@pytest.mark.contract('semantic_im_entities')
@semantic_examples
@given(left=tokens, right=tokens, command=st.booleans(), title=st.sampled_from(['bot', '机器人', 'café']))
@example(left='😀', right='𠀋', command=True, title='bot')
async def test_mentions_preserve_text_around_entities(left, right, command, title):
    # Telegram removes the bot suffix from commands. A literal in a code
    # entity is part of the text even when it looks like another mention.
    prefix = left + ' '
    token = ('/help' if command else '') + '@TEST_BOT'
    between = ' ' + right + ' '
    literal = '@test_bot'
    raw = prefix + token + between + literal
    entities = [
        {'type': 'bot_command' if command else 'mention', 'offset': units(prefix), 'length': units(token)},
        {'type': 'code', 'offset': units(prefix + token + between), 'length': units(literal)},
    ]
    msg = Message.de_json(
        {
            'message_id': 10,
            'date': 1700000000,
            'chat': {'id': 123, 'type': 'private'},
            'text': raw,
            'entities': entities,
        },
        None,
    )
    received = await TelegramMessageConverter.target2yiri(msg, None, 'test_bot')
    text = prefix + ('/help' if command else '') + between + literal
    assert list(received) == [pm.At(target='test_bot'), pm.Plain(text=text)]

    # LINE keeps the mention in place. Supplementary characters inside or
    # before a LINE mention are covered by the separate boundary probe.
    actual, expected = await line_mentions('会话 ' + title + ' ', '@' + title, ' ' + left + right)
    assert actual == expected
