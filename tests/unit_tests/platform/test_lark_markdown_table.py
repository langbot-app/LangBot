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
    'alignment_with_spaces': '| a | b | c |\n| :--- | :---: | ---: |\n| 1 | 2 | 3 |',
    'no_outer_pipes': 'a | b\n--- | ---\n1 | 2',
    'no_outer_pipes_aligned': 'a | b\n:--- | ---:',
    'leading_pipe_only': '| a | b\n| :--- | ---:\n| 1 | 2',
    'trailing_pipe_only': 'a | b |\n:--- | ---: |\n1 | 2 |',
    'indented_lines': '  | a | b |\n  |:---|---:|\n  | 1 | 2 |',
    'single_column_aligned': '| a |\n|:---:|\n| 1 |',
    'crlf': '| a | b |\r\n|---|---|\r\n| 1 | 2 |',
    'crlf_aligned': 'a | b\r\n:--- | ---:\r\n1 | 2',
    'unicode_whitespace': '\u00a0| a | b |\n|---|---|\u3000\n| 1 | 2 |',
    'unicode_whitespace_aligned': '| a | b |\n\u00a0|:---|---:|\u3000\n| 1 | 2 |',
    'escaped_pipe_in_header': 'a \\| x | b\n:--- | ---:\n1 | 2',
    'after_closed_code_fence': '```sh\na | b\n```\na | b\n--- | ---\n1 | 2',
    'after_inline_triple_backticks': '```x``` done\na | b\n--- | ---\n1 | 2',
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
    'code_fence': '```text\na | b\n--- | ---\n1 | 2\n```',
    'code_fence_aligned_tilde': '~~~\n| a | b |\n|:---|---:|\n~~~',
    'code_fence_longer_than_inner': '````md\n```\na | b\n--- | ---\n```\n````',
    'code_fence_unclosed': '```\na | b\n--- | ---',
    'delimiter_not_adjacent': 'a | b\n\n--- | ---',
    'delimiter_without_header': '--- | ---\n1 | 2',
    'column_count_mismatch': 'if a || b then\n-- | --\nend',
    'diff_header': '--- a/x | 3\n+++ b/x | 4',
    'mediawiki_table': '{| class="wikitable"\n|-\n| a || b\n|}',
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


async def _payloads(*components) -> list[tuple[str, dict]]:
    elements, media = await LarkMessageConverter.yiri2target(platform_message.MessageChain(list(components)), None)
    return LarkAdapter.model_construct()._outbound_payloads(elements, media)


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['plain_separator', 'center_alignment', 'no_outer_pipes'])
async def test_table_card_keeps_mentions_on_separate_lines(name):
    table = TABLES[name]
    [(msg_type, content)] = await _payloads(
        platform_message.At(target='ou_1'),
        platform_message.Plain(text=table),
        platform_message.AtAll(),
    )
    assert msg_type == 'interactive'
    assert content['body']['elements'][0]['content'] == f'<at id=ou_1></at>\n\n{table}\n\n<at id=all></at>'


@pytest.mark.asyncio
async def test_code_fence_with_blank_lines_is_not_a_table():
    """The converter splits on blank lines, so the fence and its table land in different paragraphs."""
    [(msg_type, _)] = await _payloads(platform_message.Plain(text='```\nx\n\na | b\n--- | ---\n1 | 2\n\ny\n```'))
    assert msg_type == 'text'


@pytest.mark.parametrize('count, expected', [(4, 'interactive'), (5, 'text')])
def test_newly_detected_tables_respect_the_card_table_limit(count, expected):
    assert _msg_types(_md('\n\n'.join([TABLES['no_outer_pipes']] * count))) == [expected]


@pytest.mark.asyncio
async def test_aligned_table_from_message_chain_is_sent_as_interactive_card():
    chain = platform_message.MessageChain([platform_message.Plain(text=TABLES['no_outer_pipes_aligned'])])
    elements, media = await LarkMessageConverter.yiri2target(chain, None)
    assert _msg_types(elements) == ['interactive']
    assert media == []
