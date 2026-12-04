"""High-signal boundary checks for legacy platform source adapters."""

from types import SimpleNamespace

import pytest

import langbot_plugin.api.entities.builtin.platform.message as platform_message
from langbot.pkg.platform.sources import aiocqhttp as aiocqhttp_source
from langbot.pkg.platform.sources import dingtalk as dingtalk_source
from langbot.pkg.platform.sources import mattermost as mattermost_source
from langbot.pkg.platform.sources import satori as satori_source
from langbot.pkg.platform.sources import slack as slack_source
from langbot.pkg.platform.sources import telegram as telegram_source
from langbot.pkg.platform.sources import wecom as wecom_source


@pytest.mark.parametrize(
    ('form_data', 'expected'),
    [
        (
            {
                '_current_input_field': 'choice',
                'input_defs': [
                    {
                        'output_variable_name': 'choice',
                        'type': 'select',
                        'option_source': {'value': 'A\n B\n\nC'},
                    }
                ],
            },
            ('choice', ['A', 'B', 'C']),
        ),
        (
            {
                '_current_input_field': 'choice',
                'input_defs': [
                    {
                        'output_variable_name': 'choice',
                        'type': 'select',
                        'options': [{'label': 'First'}, {'value': 'second'}, 'third', ''],
                    }
                ],
            },
            ('choice', ['First', 'second', 'third']),
        ),
    ],
)
def test_telegram_select_options_keep_field_and_filter_values(form_data, expected):
    assert telegram_source._telegram_select_field_options(form_data) == expected


def test_telegram_message_args_keep_markdown_and_thread_boundaries(monkeypatch):
    adapter = telegram_source.TelegramAdapter.model_construct(config={'markdown_card': True})
    monkeypatch.setattr(telegram_source.telegramify_markdown, 'markdownify', lambda content: f'formatted:{content}')

    assert adapter._build_message_args(12, 'hello', 0) == {
        'chat_id': 12,
        'text': 'formatted:hello',
        'parse_mode': 'MarkdownV2',
    }
    assert adapter._build_message_args(12, 'hello', 7, disable_notification=True) == {
        'chat_id': 12,
        'text': 'formatted:hello',
        'disable_notification': True,
        'message_thread_id': 7,
        'parse_mode': 'MarkdownV2',
    }


@pytest.mark.parametrize(
    ('value', 'expected'),
    [('', True), ('\u200b\ufeff  ', True), ('\u200bvisible', False)],
)
def test_telegram_form_placeholder_only_accepts_invisible_chunks(value, expected):
    assert telegram_source.TelegramAdapter._is_form_placeholder_chunk(value) is expected


@pytest.mark.asyncio
async def test_legacy_slack_converter_drops_unusable_media_without_losing_text():
    chain = platform_message.MessageChain(
        [
            platform_message.Plain(text='hello'),
            platform_message.Image(url='https://example.com/image.png'),
            platform_message.Image(),
            platform_message.File(url='https://example.com/file.txt', name='file.txt'),
        ]
    )

    assert await slack_source.SlackMessageConverter.yiri2target(chain) == [
        {'type': 'text', 'content': 'hello'},
        {'type': 'image', 'content': 'https://example.com/image.png'},
    ]


def test_dingtalk_input_hints_and_current_field_respect_select_only_state():
    form_data = {
        '_current_input_field': 'choice',
        'input_defs': [
            {
                'output_variable_name': 'comment',
                'type': 'text',
            },
            {
                'output_variable_name': 'choice',
                'type': 'select',
                'option_source': {'value': ['A', 'B']},
            },
            {
                'output_variable_name': 'files',
                'type': 'file-list',
                'number_limits': 2,
                'allowed_file_types': ['pdf'],
            },
        ],
    }

    assert dingtalk_source._dingtalk_input_hint_lines(form_data) == ['- choice: 1. A, 2. B']
    assert dingtalk_source._dingtalk_select_options(form_data['input_defs'][1]) == ['A', 'B']
    assert dingtalk_source._dingtalk_current_input_field(form_data) == form_data['input_defs'][1]
    assert (
        dingtalk_source._dingtalk_current_input_field({**form_data, '_action_select_only': True})
        is None
    )


@pytest.mark.asyncio
async def test_mattermost_mentions_require_word_boundaries_and_convert_media_urls():
    chain = mattermost_source.MattermostMessageConverter
    converted = await chain.target2yiri({'id': 'p', 'create_at': 1000, 'message': '@bot @bot.foo'}, 'bot')
    assert [type(item) for item in converted] == [
        platform_message.Source,
        platform_message.At,
        platform_message.Plain,
    ]
    assert converted[-1].text == '@bot.foo'

    outbound = await chain.yiri2target(
        platform_message.MessageChain(
            [
                platform_message.Plain(text='hello'),
                platform_message.Image(url='https://example.com/image.png'),
                platform_message.File(url='https://example.com/file.txt', name='file.txt'),
            ]
        )
    )
    assert outbound == 'hellohttps://example.com/image.pnghttps://example.com/file.txt'


def test_wecom_source_split_preserves_utf8_boundaries():
    parts = wecom_source.split_string_by_bytes('你好hello', limit=7)

    assert parts == ['你好h', 'ello']
    assert ''.join(parts) == '你好hello'
    assert all(len(part.encode('utf-8')) <= 7 for part in parts)


@pytest.mark.asyncio
async def test_satori_converter_escapes_plain_text_and_parses_ordered_components():
    outbound = await satori_source.SatoriMessageConverter.yiri2target(
        platform_message.MessageChain(
            [
                platform_message.Plain(text='<&>'),
                platform_message.At(target='user-1'),
                platform_message.Image(url='https://example.com/image.png'),
            ]
        ),
        None,
    )
    assert outbound == '&lt;&amp;&gt;<at id="user-1"/><img src="https://example.com/image.png"/>'

    class Logger:
        async def debug(self, _message):
            return None

    inbound = await satori_source.SatoriMessageConverter.target2yiri(
        {'content': 'before<at id="user-1"/>after'},
        SimpleNamespace(logger=Logger()),
    )
    assert isinstance(inbound[0], platform_message.Plain)
    assert inbound[0].text == 'before'
    assert inbound[1] == platform_message.At(target='user-1')
    assert inbound[2].text == 'after'


def test_aiocqhttp_source_field_helpers_use_type_conversion_and_fallback_order():
    assert aiocqhttp_source._get_field({'user_id': 42}, 'user_id') == '42'
    assert aiocqhttp_source._get_field({}, 'missing', 'fallback') == 'fallback'
    assert aiocqhttp_source._get_group_member_name({'card': '', 'nickname': '', 'user_id': 42}) == '42'
    assert aiocqhttp_source._get_group_name_placeholder('group-1') == 'Group group-1'
