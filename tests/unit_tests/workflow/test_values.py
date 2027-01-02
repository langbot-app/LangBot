"""Plain-language values: typed references, conditions, constants and conversions."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.memory import RunMemory
from langbot.pkg.workflow.steps import matches
from langbot.pkg.workflow.templates import render
from langbot.pkg.workflow.values import YES_NO, convert, transform
from langbot.pkg.i18n import SUPPORTED_LANGUAGES


def check(left, op, right=''):
    return matches({'left': left, 'op': op, 'right': right}, [], 'case')


@pytest.mark.parametrize('value', [True, 'true', 'Yes', '是', ' True ', 1])
def test_yes_reads_as_yes(value):
    assert check(value, 'is_true') and not check(value, 'is_false')
    assert check(value, 'equals', 'true') or not isinstance(value, bool)


@pytest.mark.parametrize('value', [False, 'false', 'No', '否', 0, None, ''])
def test_no_reads_as_no(value):
    assert check(value, 'is_false') and not check(value, 'is_true')


def test_text_is_neither_yes_nor_no():
    assert not check('hello', 'is_true') and not check('hello', 'is_false')


@pytest.mark.parametrize(
    'left, op, right, expected',
    [
        (True, 'equals', '是', True),
        (False, 'not_equals', 'true', True),
        (3, 'equals', '3.0', True),
        (3, 'gte', '3', True),
        ('1,200', 'gt', '999', True),
        ('abc', 'lt', '3', False),
        (2, 'lte', '', False),
        (['a', 1], 'contains', '1', True),
        (['ab'], 'contains', 'a', False),
        (['a', 'b'], 'count_gte', '2', True),
        ([], 'count_lte', '0', True),
        (None, 'count_gte', '1', False),
        ([], 'is_empty', '', True),
        (0, 'is_empty', '', False),
        (False, 'not_empty', '', True),
        (None, 'contains', '', True),
        (12, 'starts_with', '1', True),
        ('a1', 'regex', '[a-z]\\d', True),
    ],
)
def test_conditions_compare_by_meaning(left, op, right, expected):
    assert check(left, op, right) is expected


def test_lone_references_keep_their_type():
    results = {'s': {'ok': False, 'n': 3, 'list': [1, {'a': 2}], 'text': 'hi', 'none': None, '称呼': True}}
    config = {
        'v': ['{{ s.ok }}', '{{s.n}}', '{{ s.list }}', '{{ s.list.1.a }}', '{{ s.text }}', '{{ s.none }}'],
        'mixed': '{{ s.ok }}!',
        'cn': '{{ s.称呼 }}',
        'now': '{{ now.year }}',
        'expr': "{{ s.missing | default('x') }}",
        'private': '{{ _render_budget.0 }}',
    }
    typed = render(config, results, {}, native=tuple(config))
    assert typed['v'] == [False, 3, [1, {'a': 2}], 2, 'hi', None]
    assert typed['mixed'] == 'false!' and typed['cn'] is True and typed['expr'] == 'x'
    assert typed['now'].isdigit()
    assert isinstance(typed['private'], str)
    typed['v'][2][1]['a'] = 9
    assert results['s']['list'][1]['a'] == 2


def test_yes_and_no_read_naturally_in_text_and_stay_json_elsewhere():
    results = {'s': {'ok': True, 'none': None}}
    text = '{{ s.ok }}|{{ s.none }}'
    assert render(text, results, {}, words=('是', '否')) == '是|'
    assert render(text, results, {}, as_json=True) == 'true|null'
    assert set(YES_NO) == set(SUPPORTED_LANGUAGES)


@pytest.mark.parametrize('language', SUPPORTED_LANGUAGES)
@pytest.mark.parametrize('value', [True, False])
def test_localized_boolean_round_trips_through_conditions_and_conversion(language, value):
    label = convert('text', value, YES_NO[language])
    answer = f' {label.upper()} '
    assert check(answer, 'is_true') is value
    assert check(answer, 'is_false') is not value
    assert convert('boolean', answer) is value


def test_typed_constants():
    assert convert('number', ' 1,200.0 ') == 1200
    assert convert('boolean', '否') is False
    assert convert('text', True, ('是', '否')) == '是'
    with pytest.raises(ValueError):
        convert('number', 'abc')
    with pytest.raises(ValueError):
        convert('boolean', 'maybe')


@pytest.mark.parametrize(
    'config, expected',
    [
        ({'mode': 'map', 'input': True, 'rows': [{'from': 'true', 'to': '群聊'}], 'fallback': '私聊'}, '群聊'),
        ({'mode': 'map', 'input': False, 'rows': [{'from': 'true', 'to': '群聊'}], 'fallback': '私聊'}, '私聊'),
        ({'mode': 'map', 'input': 'x', 'rows': []}, 'x'),
        ({'mode': 'default', 'input': None, 'fallback': 'guest'}, 'guest'),
        ({'mode': 'default', 'input': 0, 'fallback': 'guest'}, 0),
        ({'mode': 'replace', 'input': 'a-b', 'find': '-', 'with': ''}, 'ab'),
        ({'mode': 'replace', 'input': 'ab', 'find': ''}, 'ab'),
        ({'mode': 'trim', 'input': ' a '}, 'a'),
        ({'mode': 'upper', 'input': 'a'}, 'A'),
        ({'mode': 'split', 'input': 'a, b,', 'separator': ','}, ['a', 'b']),
        ({'mode': 'join', 'input': ['a', True], 'separator': '、'}, 'a、是'),
        ({'mode': 'item', 'input': ['a', 'b'], 'position': '2'}, 'b'),
        ({'mode': 'item', 'input': ['a', 'b'], 'position': '-1'}, 'b'),
        ({'mode': 'item', 'input': ['a'], 'position': '5'}, None),
        ({'mode': 'count', 'input': ['a', 'b']}, 2),
        ({'mode': 'number', 'input': '3'}, 3),
        ({'mode': 'round', 'input': '3.456', 'digits': '1'}, 3.5),
        ({'mode': 'calc', 'input': '0.1', 'op': 'add', 'by': 0.2}, 0.3),
        ({'mode': 'calc', 'input': 6, 'op': 'divide', 'by': '3'}, 2),
        ({'mode': 'parse_json', 'input': '{"a": 1}'}, {'a': 1}),
    ],
)
def test_conversions(config, expected):
    assert transform(config, words=('是', '否')) == expected


@pytest.mark.parametrize(
    'config',
    [
        {'mode': 'calc', 'input': 1, 'op': 'divide', 'by': 0},
        {'mode': 'item', 'input': 'text'},
        {'mode': 'parse_json', 'input': '{'},
        {'mode': 'nope', 'input': 'x'},
    ],
)
def test_impossible_conversions_explain_themselves(config):
    with pytest.raises(ValueError):
        transform(config)


@pytest.mark.parametrize('position', [0, 0.0, '0', False])
def test_item_rejects_invalid_positions_instead_of_selecting_first(position):
    with pytest.raises(ValueError, match='whole number other than 0'):
        transform({'mode': 'item', 'input': ['first'], 'position': position})


def test_item_defaults_only_when_position_is_missing_or_blank():
    config = {'mode': 'item', 'input': ['first', 'second']}
    assert transform(config) == 'first'
    assert transform({**config, 'position': ''}) == 'first'
    assert transform({**config, 'position': -1}) == 'second'


def step(ident, kind, **config):
    return {'id': ident, 'type': kind, 'name': '', 'config': config}


def default_graph(**options):
    return {
        'nodes': [
            step('start', 'start', type='message'),
            step('value', 'transform', mode='default', fallback='unknown', **options),
            step('out', 'reply', text='Answer: {{ value.value }}'),
        ],
        'edges': [{'from': 'start', 'to': 'value'}, {'from': 'value', 'to': 'out'}],
    }


@pytest.mark.parametrize('value', [0, 0.0, False])
def test_transform_accepts_explicit_zero_and_false(value):
    assert validate(default_graph(input=value)) == []


@pytest.mark.parametrize('options', [{}, {'input': None}, {'input': ''}, {'input': []}, {'input': {}}])
def test_transform_still_requires_an_input(options):
    assert {'code': 'required_missing', 'node_id': 'value', 'field': 'input', 'severity': 'error'} in validate(
        default_graph(**options)
    )


def greeting(second='称呼'):
    rule = {'left': '{{ start.is_group }}', 'op': 'is_true'}
    return {
        'nodes': [
            step('start', 'start', type='message'),
            step('where', 'condition', cases=[{'id': 'group', 'label': 'Group', 'rules': [rule]}]),
            step('a', 'set', items=[{'key': '称呼', 'type': 'text', 'value': '群聊'}]),
            step('b', 'set', items=[{'key': second, 'type': 'text', 'value': '私聊'}]),
            step('out', 'reply', text='Hi，{{ memory.run.称呼 }}'),
        ],
        'edges': [
            {'from': 'start', 'to': 'where'},
            {'from': 'where', 'to': 'a', 'branch': 'group'},
            {'from': 'where', 'to': 'b', 'branch': 'else'},
            {'from': 'a', 'to': 'out'},
            {'from': 'b', 'to': 'out'},
        ],
    }


@pytest.mark.parametrize('is_group, expected', [(True, 'Hi，群聊'), (False, 'Hi，私聊')])
async def test_one_reply_uses_the_constant_of_the_branch_that_ran(is_group, expected):
    memory = RunMemory(None, 'ws', 'wf', '', '', '', test=True)
    runtime = SimpleNamespace(reply=AsyncMock(return_value=None))
    steps, error = await execute_flow(
        greeting(),
        {'is_group': is_group, 'text': 'x'},
        ap=None,
        runtime=runtime,
        memory=memory.values,
        save_memory=memory.write,
        history=[],
        models=set(),
        targets=set(),
        words=('是', '否'),
    )
    assert error is None
    assert steps[-1]['inputs']['text'] == expected
    assert steps[-2]['outputs'] == {'称呼': expected.split('，')[1]}


def test_a_value_set_in_every_branch_is_never_missing():
    assert validate(greeting()) == []
    assert [(item['code'], item['node_id'], item['severity']) for item in validate(greeting('other'))] == [
        ('ref_maybe_empty', 'out', 'warning')
    ]
    broken = greeting()
    broken['nodes'][2]['config']['items'][0]['key'] = ''
    assert {'required_missing'} == {item['code'] for item in validate(broken) if item['severity'] == 'error'}
