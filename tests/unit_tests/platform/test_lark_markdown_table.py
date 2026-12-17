"""Markdown table detection for Lark/Feishu outbound messages (issue #3739)."""

import pytest

from langbot.pkg.platform.adapters.lark.adapter import LarkAdapter
from langbot.pkg.platform.adapters.lark.message_converter import LarkMessageConverter
from langbot_plugin.api.entities.builtin.platform import message as platform_message


def _md(text: str) -> list[list[dict]]:
    return [[{'tag': 'md', 'text': text}]]


def _msg_types(text_elements: list[list[dict]]) -> list[str]:
    adapter = LarkAdapter.model_construct()
    return [msg_type for msg_type, _ in adapter._outbound_payloads(text_elements, [])]


TABLES = {
    'plain_separator': '| a | b |\n|---|---|\n| 1 | 2 |',
    'left_right_alignment': '| a | b |\n|:---|---:|\n| 1 | 2 |',
    'center_alignment': '| a | b |\n|:---:|:---:|\n| 1 | 2 |',
    'alignment_with_spaces': '| a | b |\n| :--- | :---: | ---: |\n| 1 | 2 |',
    'no_outer_pipes': 'a | b\n--- | ---\n1 | 2',
    'no_outer_pipes_aligned': 'a | b\n:--- | ---:',
    'leading_pipe_only': '| a | b\n| :--- | ---:\n| 1 | 2',
    'trailing_pipe_only': 'a | b |\n:--- | ---: |\n1 | 2 |',
    'indented_lines': '  | a | b |\n  |:---|---:|\n  | 1 | 2 |',
    'single_column_aligned': '| a |\n|:---:|\n| 1 |',
    'table_after_text': 'Here is the result:\n\n| a | b |\n|:---|---:|\n| 1 | 2 |',
}

NOT_TABLES = {
    'plain_text': 'plain text',
    'pipes_without_separator': 'a | b\nc | d',
    'thematic_break': 'Title\n---\nbody',
    'thematic_break_with_pipes_elsewhere': 'a | b\n\n---',
    'colon_without_dash': 'a | b\n: | :\n1 | 2',
    'dash_list': '- item one\n- item two',
    'separator_with_letters': '| a | b |\n|--x--|--|\n| 1 | 2 |',
    'inline_code_pipe': 'use `a | b` or `c | d`',
}


@pytest.mark.parametrize('text', TABLES.values(), ids=TABLES.keys())
def test_markdown_tables_are_sent_as_interactive_cards(text):
    assert _msg_types(_md(text)) == ['interactive']


@pytest.mark.parametrize('text', NOT_TABLES.values(), ids=NOT_TABLES.keys())
def test_non_tables_are_sent_as_plain_text(text):
    assert _msg_types(_md(text)) == ['text']


def test_table_card_keeps_original_markdown():
    text = TABLES['left_right_alignment']
    adapter = LarkAdapter.model_construct()
    [(_, content)] = adapter._outbound_payloads(_md(text), [])
    assert content['body']['elements'] == [{'tag': 'markdown', 'content': text}]


def test_table_with_mentions_still_uses_interactive_card():
    elements = [[{'tag': 'at', 'user_id': 'ou_1'}, {'tag': 'md', 'text': TABLES['center_alignment']}]]
    assert _msg_types(elements) == ['interactive']


def test_non_md_elements_are_not_scanned_for_tables():
    assert _msg_types([[{'tag': 'text', 'text': TABLES['left_right_alignment']}]]) == ['text']


@pytest.mark.asyncio
async def test_aligned_table_from_message_chain_is_sent_as_interactive_card():
    chain = platform_message.MessageChain([platform_message.Plain(text=TABLES['no_outer_pipes_aligned'])])
    elements, media = await LarkMessageConverter.yiri2target(chain, None)
    assert _msg_types(elements) == ['interactive']
    assert media == []
