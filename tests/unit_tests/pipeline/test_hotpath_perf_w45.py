from __future__ import annotations

from types import SimpleNamespace

import pytest

import langbot_plugin.api.entities.builtin.platform.message as platform_message


def test_discord_mention_conversion_keeps_component_boundaries():
    from langbot.pkg.platform.adapters.discord.message_converter import DiscordMessageConverter

    components = DiscordMessageConverter._text_components('before @everyone and <@!123> after')

    assert [(type(item), getattr(item, 'text', None), getattr(item, 'target', None)) for item in components] == [
        (platform_message.Plain, 'before ', None),
        (platform_message.AtAll, None, None),
        (platform_message.Plain, ' and ', None),
        (platform_message.At, None, '123'),
        (platform_message.Plain, ' after', None),
    ]


def test_lark_mention_split_keeps_text_and_identity():
    from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter

    mention = SimpleNamespace(key='@_user_1', id={'open_id': 'test-user'}, name='Test User')

    assert LarkMessageConverter._split_text_mentions('hello @_user_1!', [mention]) == [
        {'tag': 'text', 'text': 'hello ', 'style': []},
        {'tag': 'at', 'user_id': 'test-user', 'user_name': 'Test User', 'style': []},
        {'tag': 'text', 'text': '!', 'style': []},
    ]


@pytest.mark.asyncio
async def test_lark_plain_conversion_keeps_paragraphs():
    from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter

    chain = platform_message.MessageChain([platform_message.Plain(text='first\n\nsecond')])

    elements, media = await LarkMessageConverter.yiri2target(chain, None)

    assert elements == [
        [{'tag': 'md', 'text': 'first'}],
        [{'tag': 'md', 'text': 'second'}],
    ]
    assert media == []


def test_legacy_lark_table_detection_keeps_markdown_result():
    from langbot.pkg.platform.sources.lark import LarkAdapter

    assert (
        LarkAdapter._has_markdown_table(
            [[{'tag': 'md', 'text': '| name | value |\n| --- | --- |\n| fixture | test |'}]]
        )
        is True
    )
    assert LarkAdapter._has_markdown_table([[{'tag': 'md', 'text': 'plain text'}]]) is False


def test_qq_base64_detection_keeps_url_and_payload_classification():
    from langbot.pkg.platform.adapters.qqofficial.message_converter import _is_base64_data as adapter_check
    from langbot.pkg.platform.sources.qqofficial import _is_base64_data as source_check

    for check in (adapter_check, source_check):
        assert check('A' * 20) is True
        assert check('https://example.com/image.png') is False
        assert check('A' * 19) is False
        assert check('data:image/png;base64,fixture') is True
