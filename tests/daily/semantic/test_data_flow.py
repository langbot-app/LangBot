"""Check what workflow users receive after typed transforms, import errors and routing."""

import json
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.memory import RunMemory
from tests.daily.semantic import semantic_examples
from tests.unit_tests.workflow.test_loops_tables import node

pytestmark = pytest.mark.daily_semantic


async def _deliver(data, nodes, edges):
    sent = []

    async def record(action, payload, message):
        assert action == 'reply_message'
        (part,) = payload['message_chain']
        assert part['type'] == 'Plain'
        sent.append(part['text'])
        return {}

    graph = {
        'nodes': [
            node('start', 'start'),
            node('parse', 'transform', mode='parse_json', input='{{ trigger.text }}'),
            *nodes,
        ],
        'edges': [{'from': 'start', 'to': 'parse'}, {'from': 'parse', 'to': nodes[0]['id']}, *edges],
    }
    memory = RunMemory(None, 'local', 'orders', 'chat', 'user', None)
    steps, error = await execute_flow(
        graph,
        {'text': json.dumps(data, ensure_ascii=False)},
        ap=None,
        runtime=SimpleNamespace(api=record),
        memory=memory.values,
        save_memory=memory.write,
        history=[],
        models=set(),
        targets=set(),
        words=('是', '否'),
    )
    return steps, error, sent


@pytest.mark.contract('semantic_workflow_selection')
@semantic_examples
@given(
    items=st.lists(
        st.one_of(st.none(), st.booleans(), st.integers(-9, 9), st.sampled_from(['', '0', '茶', '{{ trigger.text }}'])),
        max_size=8,
    ),
    position=st.one_of(st.integers(1, 9), st.integers(-9, -1)),
)
@example(items=['茶', False, ''], position=-2)
@example(items=[0, None], position=1)
@example(items=['{{ trigger.text }}'], position=-1)
@example(items=[True], position=-2)
async def test_list_selection_preserves_typed_answers_and_defaults_only_missing_values(items, position):
    steps, error, sent = await _deliver(
        items,
        [
            node('pick', 'transform', mode='item', input='{{ parse.value }}', position=position),
            node('answer', 'transform', mode='default', input='{{ pick.value }}', fallback='未提供'),
            node('show', 'reply', text='选择：{{ answer.value }}'),
        ],
        [{'from': 'pick', 'to': 'answer'}, {'from': 'answer', 'to': 'show'}],
    )
    assert error is None
    ordered = items if position > 0 else items[::-1]
    selected = ordered[abs(position) - 1] if abs(position) <= len(items) else None
    expected = '未提供' if selected is None or selected == '' else selected
    actual = steps[-2]['outputs']['value']
    assert type(actual) is type(expected) and actual == expected
    label = '是' if expected is True else '否' if expected is False else str(expected)
    assert sent == [f'选择：{label}']


@pytest.mark.contract('semantic_workflow_row_import')
@semantic_examples
@given(
    amounts=st.lists(st.one_of(st.integers(-100000, 100000), st.none()), min_size=1, max_size=10), recover=st.booleans()
)
@example(amounts=[1200, None, 0, None, -3200], recover=True)
@example(amounts=[0, None, 12], recover=False)
async def test_import_stops_at_bad_rows_or_delivers_one_fallback_and_resumes(amounts, recover):
    rows = [f'{n:,}' if n is not None else '待定' for n in amounts]
    steps, error, sent = await _deliver(
        rows,
        [
            node('batch', 'loop', items='{{ parse.value }}'),
            node(
                'amount',
                'transform',
                mode='number',
                input='{{ batch.item }}',
                on_error='continue' if recover else 'stop',
            ),
            node('display', 'transform', mode='default', input='{{ amount.value }}', fallback='请核对'),
            node('show', 'reply', text='{{ batch.index }} / {{ display.value }}'),
            node('done', 'reply', text='共 {{ batch.count }} 条'),
        ],
        [
            {'from': 'batch', 'to': 'amount', 'branch': 'each'},
            {'from': 'amount', 'to': 'display'},
            {'from': 'display', 'to': 'show'},
            {'from': 'batch', 'to': 'done', 'branch': 'else'},
        ],
    )
    stopped = not recover and None in amounts
    delivered = amounts[: amounts.index(None)] if stopped else amounts
    processed = [*delivered, None] if stopped else delivered
    expected = [f'{i} / {n if n is not None else "请核对"}' for i, n in enumerate(delivered)]
    if stopped:
        assert error and steps[-1]['node_id'] == 'amount'
    else:
        assert error is None
        expected.append(f'共 {len(amounts)} 条')
    assert sent == expected
    statuses = [step['status'] for step in steps if step['node_id'] == 'amount']
    assert statuses == ['failed' if n is None else 'completed' for n in processed]


@pytest.mark.contract('semantic_workflow_routing')
@semantic_examples
@given(
    tickets=st.lists(
        st.tuples(
            st.integers(0, 120), st.booleans(), st.lists(st.sampled_from(['urgent', 'not-urgent', 'new']), max_size=3)
        ),
        min_size=1,
        max_size=10,
    ),
    limit=st.integers(1, 120),
)
@example(
    tickets=[(30, True, ['urgent']), (1, False, ['not-urgent']), (29, True, []), (40, False, ['urgent'])], limit=30
)
async def test_first_matching_queue_wins_and_a_shared_reply_uses_each_tickets_assignment(tickets, limit):
    rows = [{'minutes': minutes, 'vip': vip, 'tags': tags} for minutes, vip, tags in tickets]
    vip = {'left': '{{ ticket.item.vip }}', 'op': 'is_true'}
    cases = [
        {
            'id': 'overdue',
            'match': 'all',
            'rules': [vip, {'left': '{{ ticket.item.minutes }}', 'op': 'gte', 'right': limit}],
        },
        {
            'id': 'priority',
            'match': 'any',
            'rules': [vip, {'left': '{{ ticket.item.tags }}', 'op': 'contains', 'right': 'urgent'}],
        },
    ]
    queues = {'overdue': '升级', 'priority': '优先', 'else': '常规'}
    nodes = [
        node('ticket', 'loop', items='{{ parse.value }}'),
        node('route', 'condition', cases=cases),
        node('show', 'reply', text='{{ ticket.index }} / {{ memory.run.queue }}'),
    ]
    edges = [{'from': 'ticket', 'to': 'route', 'branch': 'each'}]
    for key, label in queues.items():
        step = f'assign_{key}'
        nodes.append(node(step, 'set', items=[{'key': 'queue', 'value': label}]))
        edges.extend([{'from': 'route', 'to': step, 'branch': key}, {'from': step, 'to': 'show'}])
    steps, error, sent = await _deliver(rows, nodes, edges)
    assert error is None
    expected = [
        'overdue' if vip and minutes >= limit else 'priority' if vip or 'urgent' in tags else 'else'
        for minutes, vip, tags in tickets
    ]
    assert [step['branch'] for step in steps if step['node_id'] == 'route'] == expected
    assert sent == [f'{i} / {queues[key]}' for i, key in enumerate(expected)]
