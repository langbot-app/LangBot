from __future__ import annotations

from types import SimpleNamespace

import pytest

from langbot.pkg.platform.adapters.discord.message_converter import DiscordMessageConverter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot.pkg.platform.adapters.qqofficial.message_converter import (
    QQOfficialMessageConverter,
    _is_base64_data,
)
from langbot.pkg.platform.adapters.wecombot.message_converter import WecomBotMessageConverter
from langbot.pkg.provider.tools.loaders.mcp import (
    _blob_size,
    _is_text_like_mime,
    _truncate_text,
    _uri_matches_template,
)
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot_plugin.api.entities.builtin.platform import message as platform_message


@pytest.mark.parametrize(
    ('text', 'expected'),
    [
        ('', []),
        (
            'A @everyone <@!123> @here B',
            [
                platform_message.Plain(text='A '),
                platform_message.AtAll(),
                platform_message.Plain(text=' '),
                platform_message.At(target='123'),
                platform_message.Plain(text=' '),
                platform_message.AtAll(),
                platform_message.Plain(text=' B'),
            ],
        ),
    ],
)
def test_discord_text_components_preserve_mentions_and_boundaries(text, expected):
    actual = DiscordMessageConverter._text_components(text)
    assert [type(item) for item in actual] == [type(item) for item in expected]
    assert [item.model_dump() for item in actual] == [item.model_dump() for item in expected]


def test_lark_mentions_use_identity_and_keep_unknown_placeholder_as_text():
    mention = SimpleNamespace(key='@_user_1', id={'open_id': 'open-1'}, name='Alice')
    result = LarkMessageConverter._split_text_mentions('hi @_user_1 and @_user_2', [mention])
    assert result == [
        {'tag': 'text', 'text': 'hi ', 'style': []},
        {'tag': 'at', 'user_id': 'open-1', 'user_name': 'Alice', 'style': []},
        {'tag': 'text', 'text': ' and ', 'style': []},
        {'tag': 'text', 'text': '@_user_2', 'style': []},
    ]


@pytest.mark.asyncio
async def test_wecombot_inbound_group_event_keeps_bot_at_and_strips_only_exact_bot_name():
    event = SimpleNamespace(
        message_id='fixture-message',
        type='group',
        ai_bot_id='fixture-bot',
        content='@Helper hello',
        images=[],
        picurl=None,
        file=None,
        voice=None,
        video=None,
        link=None,
        quote=None,
        msgtype='text',
    )
    chain = await WecomBotMessageConverter.target2yiri(event, bot_name='Helper')
    assert [item.model_dump() for item in chain] == [
        chain[0].model_dump(),
        platform_message.At(target='fixture-bot').model_dump(),
        platform_message.Plain(text='hello').model_dump(),
    ]


@pytest.mark.asyncio
async def test_wecombot_unknown_event_has_exact_unknown_component():
    event = SimpleNamespace(
        message_id='fixture-message',
        type='person',
        ai_bot_id=None,
        content='',
        images=[],
        picurl=None,
        file=None,
        voice=None,
        video=None,
        link=None,
        quote=None,
        msgtype='fixture-kind',
    )
    chain = await WecomBotMessageConverter.target2yiri(event)
    assert len(chain) == 2
    assert chain[1].model_dump() == platform_message.Unknown(
        text='[unsupported wecombot msgtype: fixture-kind]'
    ).model_dump()


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('', False),
        ('A' * 19, False),
        ('A' * 20, True),
        ('https://example.com/image', False),
        ('data:image/png;base64,x', True),
    ],
)
def test_qq_media_base64_boundary_is_exact(value, expected):
    assert _is_base64_data(value) is expected


def test_qq_media_payload_moves_bare_base64_from_url_to_base64_field():
    payload = QQOfficialMessageConverter._media_payload(
        platform_message.Image(url='A' * 20),
        'image',
    )
    assert payload == {'type': 'image', 'url': None, 'base64': 'A' * 20}


@pytest.mark.parametrize(
    ('text', 'max_bytes', 'expected'),
    [
        ('éé', 4, ('éé', False, 4)),
        ('éé', 3, ('é', True, 4)),
        ('abcdef', 0, ('abcdef', False, 6)),
    ],
)
def test_mcp_truncate_text_uses_utf8_byte_limit_and_exact_boundary(text, max_bytes, expected):
    assert _truncate_text(text, max_bytes) == expected


@pytest.mark.parametrize(
    ('blob', 'expected'),
    [('aGk=', 2), ('aGk', 3), ('', 0), ('abc', 3)],
)
def test_mcp_blob_size_handles_padding_and_unpadded_input(blob, expected):
    assert _blob_size(blob) == expected


def test_mcp_mime_and_uri_helpers_keep_protocol_boundaries():
    assert _is_text_like_mime('text/plain; charset=utf-8') is True
    assert _is_text_like_mime('application/problem+json') is True
    assert _is_text_like_mime('application/octet-stream') is False
    assert _uri_matches_template('fixture://docs/readme', 'fixture://docs/{name}') is True
    assert _uri_matches_template('fixture://docs/read me', 'fixture://docs/{name}') is False
    assert _uri_matches_template('fixture://docs/readme', 'fixture://docs/readme') is True
    assert _uri_matches_template('fixture://docs/readme', 'fixture://docs/readme/') is False


def test_tool_manager_source_refs_drop_malformed_items_and_keep_normalized_ids():
    catalog = [
        {'name': 'fixture-tool', 'source': 'mcp', 'source_id': 'server-a'},
        {'name': 'fixture-tool', 'source': 'mcp', 'source_id': ''},
        {'name': '', 'source': 'plugin', 'source_id': 'author/example'},
        {'name': 'missing-source'},
    ]
    assert ToolManager.source_refs_from_catalog(catalog) == {
        'fixture-tool': {'source': 'mcp', 'source_id': None},
    }


def test_tool_manager_materializes_catalog_with_exact_description_fallbacks():
    tools = ToolManager.tools_from_catalog(
        [
            {
                'name': 'fixture-tool',
                'description': '',
                'human_desc': '',
                'parameters': None,
            }
        ]
    )
    assert len(tools) == 1
    assert tools[0].name == 'fixture-tool'
    assert tools[0].description == ''
    assert tools[0].human_desc == 'fixture-tool'
    assert tools[0].parameters == {}
