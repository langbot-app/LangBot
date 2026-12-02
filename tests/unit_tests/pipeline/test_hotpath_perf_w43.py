from __future__ import annotations

import pytest

import langbot_plugin.api.entities.builtin.platform.message as platform_message


@pytest.mark.asyncio
async def test_safe_regex_matching_and_masking_keep_the_existing_results():
    from langbot.pkg.utils import safe_regex

    assert await safe_regex.matches_any(['^hello', r'world$'], 'hello world', mode='match') is True
    assert await safe_regex.matches_any([r'world$'], 'hello world') is True
    assert await safe_regex.matches_any([r'absent'], 'hello world') is False
    assert await safe_regex.mask_patterns(
        [r'password=\w+'],
        'password=fixture',
        mask='*',
        mask_word='[redacted]',
    ) == (True, '[redacted]')


def test_strip_markdown_keeps_tts_text_equivalent():
    from langbot.pkg.pipeline.speech.speech import strip_markdown

    source = '# Title\n\n**bold** [link](https://example.com) ![image](https://example.com/a.png)\n> quote'

    assert strip_markdown(source) == 'Title\n\nbold link \nquote'


def test_stream_text_formatting_keeps_thinking_boundaries():
    from langbot.pkg.platform.adapters.wecombot.stream_text import format_stream_text

    assert format_stream_text('plain text') == 'plain text'
    assert format_stream_text('<think>private reasoning</think>answer') == (
        '<think>\nprivate reasoning\n</think>\n\nanswer'
    )
    assert format_stream_text('<think>private reasoning') == '<think>\nprivate reasoning'
    assert format_stream_text('<thin') == ''


@pytest.mark.asyncio
async def test_dingtalk_message_chain_rendering_keeps_order_and_mentions():
    from langbot.pkg.platform.adapters.dingtalk.message_converter import DingTalkMessageConverter

    message_chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='a'),
            platform_message.At(target='test-user', display='Test User'),
            platform_message.Plain(text='b'),
            platform_message.Forward(
                node_list=[
                    platform_message.ForwardMessageNode(
                        sender_id='fixture',
                        sender_name='Fixture',
                        message_chain=platform_message.MessageChain([platform_message.Plain(text='c')]),
                    )
                ]
            ),
        ]
    )

    content, mentioned = await DingTalkMessageConverter.yiri2target(message_chain)

    assert content == 'a@Test Userb\n[Fixture] c'
    assert mentioned is True
