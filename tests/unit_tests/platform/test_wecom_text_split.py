"""Long WeCom replies are cut between lines or words, not inside them."""

from unittest.mock import AsyncMock

import pytest

from langbot.pkg.platform.adapters.wecom.message_converter import WecomMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message

LIMIT = 2048
LINK = 'https://example.com/docs/getting-started?page=2'


async def split(text):
    chain = platform_message.MessageChain([platform_message.Plain(text=text)])
    parts = [item['content'] for item in await WecomMessageConverter.yiri2target(chain, AsyncMock())]
    assert all(len(part.encode()) <= LIMIT for part in parts)
    assert ''.join(parts) == text
    return parts


@pytest.mark.asyncio
async def test_a_long_list_of_links_is_cut_between_lines():
    lines = [f'{index}. 第{index}章 {LINK}' for index in range(1, 80)]

    parts = await split('\n'.join(lines))

    assert len(parts) > 1
    assert [line for part in parts for line in part.splitlines()] == lines


@pytest.mark.asyncio
async def test_a_long_paragraph_is_cut_between_words():
    parts = await split(f'{"word " * 405}{LINK}{" word" * 400}')

    assert len(parts) > 1
    assert all(part.endswith(' ') for part in parts[:-1])
    assert sum(LINK in part for part in parts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['你' * 2000, f'Title\n{"你" * 2000}', 'x' * 5000])
async def test_text_without_a_good_place_fills_each_message(text):
    parts = await split(text)

    assert all(len(part.encode()) > LIMIT - 4 for part in parts[:-1])


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['one line\nand another', 'word ' * 409])
async def test_a_text_within_the_limit_stays_one_message(text):
    assert await split(text) == [text]
