"""Delegation authority belongs to a saved, explicit Workflow selection."""

import pytest

from langbot.pkg.workflow.delegation_config import DelegationConfigError, parse_dispatch, parse_receipt
from langbot.pkg.workflow.graph import CATALOG, validate

POLICY = {
    'target_uuid': 'worker',
    'bot_uuid': 'inbox',
    'allowed_senders': 'sender1\nsender2',
    'allowed_chats': 'group:team\r\nperson:sender1',
}


def flow():
    return {
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {'type': 'message'}},
            {'id': 'job', 'type': 'dispatch_agent', 'config': {**POLICY, 'text': '{{ trigger.text }}'}},
            {'id': 'other', 'type': 'reply', 'config': {'text': '{{ job.request_id }}'}},
            {'id': 'receipt', 'type': 'agent_receipt', 'config': {'dispatch_id': 'job'}},
            {'id': 'result', 'type': 'reply', 'config': {'text': '{{ receipt.status }}'}},
        ],
        'edges': [
            {'from': 'start', 'to': 'job'},
            {'from': 'job', 'to': 'other'},
            {'from': 'other', 'to': 'receipt'},
            {'from': 'receipt', 'to': 'result'},
        ],
    }


def test_receipt_uses_saved_agent_on_every_path():
    graph = flow()
    assert validate(graph, targets={('agent', 'worker')}) == []
    assert set(CATALOG['agent_receipt']['outputs']) == {
        'request_id',
        'run_id',
        'status',
        'output_artifact_ids',
        'delivery',
        'message_id',
    }
    graph['nodes'].append({'id': 'another', 'type': 'start', 'config': {'type': 'command', 'name': 'hello'}})
    graph['edges'].append({'from': 'another', 'to': 'receipt'})
    assert any(i['code'] == 'invalid_dispatch_source' and i['severity'] == 'error' for i in validate(graph))


@pytest.mark.parametrize('source', ['missing', 'other', 'result', 'receipt'])
def test_receipt_rejects_non_dispatch_source(source):
    graph = flow()
    graph['nodes'][3]['config']['dispatch_id'] = source
    assert {i['code'] for i in validate(graph)} == {'invalid_dispatch_source'}


@pytest.mark.parametrize('targets', [set(), {('chat', 'worker')}, {('agent', 'worker'), ('event_processor', 'worker')}])
def test_only_saved_agent_can_be_selected(targets):
    assert {i['code'] for i in validate(flow(), targets=targets)} == {'target_not_found'}


def test_dispatch_requires_a_message_start():
    graph = flow()
    graph['nodes'][0]['config'] = {'type': 'command', 'name': 'example'}
    assert {i['code'] for i in validate(graph)} == {'dispatch_message_only'}


def test_exact_names_and_defaults():
    parsed = parse_dispatch({**POLICY, 'input_files': '订单 表.xlsx\n订单二.csv\n'})
    assert parsed['input_files'] == ['订单 表.xlsx', '订单二.csv']
    assert parsed['allowed_senders'] == ['sender1', 'sender2']
    assert parsed['allowed_chats'] == ['group:team', 'person:sender1']
    assert parsed['ttl_seconds'] == 300 and parsed['text'] == ''
    assert parse_receipt({'dispatch_id': 'job'}) == {'dispatch_id': 'job', 'action': 'wait', 'reply_files': []}
    assert parse_receipt({'dispatch_id': 'job', 'reply_files': 'result.csv'})['reply_files'] == ['result.csv']


@pytest.mark.parametrize(
    'key, value',
    [
        ('target_uuid', '{{ trigger.sender_id }}'),
        ('bot_uuid', '{% if a %}bot{% endif %}'),
        ('allowed_chats', 'group:*'),
        ('allowed_chats', 'group:'),
        ('allowed_chats', 'private:bob'),
        ('allowed_chats', 'person:bob\x00'),
        ('allowed_senders', '\n'),
        ('allowed_senders', '*'),
        ('allowed_senders', 'bob\nbob'),
        ('allowed_senders', ['u']),
        ('input_files', '../report.csv'),
        ('input_files', 'a\\data'),
        ('input_files', 'a\na'),
        ('input_files', ' data'),
        ('input_files', '{{ trigger.text }}'),
        ('input_files', '\n'.join(map(str, range(21)))),
        ('ttl_seconds', 0),
        ('ttl_seconds', 3601),
        ('ttl_seconds', '60'),
        ('ttl_seconds', True),
        ('text', []),
        ('retry', 1),
        ('manager_id', 'arbitrary-account'),
    ],
)
def test_dispatch_rejects_dynamic_or_ambiguous_authority(key, value):
    graph = flow()
    config = graph['nodes'][1]['config']
    config[key] = value
    with pytest.raises(DelegationConfigError) as caught:
        parse_dispatch(config)
    assert any(issue.get('field') == caught.value.field and issue['severity'] == 'error' for issue in validate(graph))


@pytest.mark.parametrize(
    'bad',
    [
        {'action': 'check', 'reply_files': 'a'},
        {'action': 'cancel', 'reply_files': 'a'},
        {'dispatch_id': '{{ trigger.text }}'},
        {'reply_files': '../a'},
        {'reply_files': 'all*'},
        {'action': 'retry'},
        {'run_id': 'another'},
        {'request_id': 'another'},
        {'action': {}},
    ],
)
def test_receipt_never_accepts_external_ids_or_implicit_delivery(bad):
    with pytest.raises(DelegationConfigError):
        parse_receipt({'dispatch_id': 'job', **bad})
