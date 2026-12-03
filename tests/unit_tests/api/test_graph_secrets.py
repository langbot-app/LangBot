"""A graph read with masked secrets still works when it is sent back."""

import time

import pytest

from langbot.pkg.api.graph_secrets import is_graph, redact_graph
from langbot.pkg.api.http.service.workflow import WorkflowService, keep_secrets
from langbot.pkg.api.secrets import redact_secrets


def graph():
    return {
        'nodes': [
            {'id': 'start', 'type': 'start', 'config': {'type': 'webhook', 'secret': 'hook-secret-value'}},
            {
                'id': 'http',
                'type': 'http',
                'config': {
                    'url': 'https://u:pw@example.com/a?q={{ start.text }}&api_key=abc123456&page=1 2',
                    'headers': [
                        {'key': 'Authorization', 'value': 'Bearer literal-token'},
                        {'key': 'X-Api-Key', 'value': 'Bearer {{ settings.k }}'},
                        {'key': 'Accept', 'value': 'text/plain'},
                    ],
                    'body': '{"key": "{{ start.text }}"}',
                },
            },
            {'id': 'mem', 'type': 'remember', 'config': {'items': [{'key': 'token_count', 'value': '1'}]}},
            {
                'id': 'ai',
                'type': 'agent',
                'config': {'agent': {'runner_config': {'dify': {'api-key': 'app-dify', 'base-url': 'https://d.com'}}}},
            },
        ],
        'edges': [{'from': 'start', 'to': 'http'}],
        'settings': [
            {'key': 'k', 'type': 'secret', 'value': 'very-secret'},
            {'key': 'name', 'type': 'text', 'value': 'x'},
        ],
    }


def test_masking_hides_secrets_and_nothing_else():
    shown = redact_secrets({'workflow': {'graph': graph()}})['workflow']['graph']
    text = str(shown)
    for secret in ('hook-secret-value', 'pw@', 'abc123456', 'literal-token', 'app-dify', 'very-secret'):
        assert secret not in text
    config = shown['nodes'][1]['config']
    assert config['url'] == 'https://***@example.com/a?q={{ start.text }}&api_key=***&page=1 2'
    assert [item['key'] for item in config['headers']] == ['Authorization', 'X-Api-Key', 'Accept']
    assert config['headers'][1]['value'] == 'Bearer {{ settings.k }}' and config['headers'][2]['value'] == 'text/plain'
    assert config['body'] == '{"key": "{{ start.text }}"}'
    assert [item['key'] for item in shown['settings']] == ['k', 'name']
    assert redact_graph(shown) == shown


def test_what_was_masked_comes_back_also_after_other_edits():
    shown = redact_graph(graph())
    assert keep_secrets(shown, graph()) == graph()
    config = shown['nodes'][1]['config']
    config['url'] = config['url'].replace('page=1 2', 'page=3')
    config['headers'].reverse()
    shown['nodes'].reverse()
    kept = keep_secrets(shown, graph())
    http = next(node for node in kept['nodes'] if node['id'] == 'http')['config']
    assert http['url'] == 'https://u:pw@example.com/a?q={{ start.text }}&api_key=abc123456&page=3'
    assert http['headers'][-1] == {'key': 'Authorization', 'value': 'Bearer literal-token'}
    assert next(node for node in kept['nodes'] if node['id'] == 'start')['config']['secret'] == 'hook-secret-value'


def test_a_mask_with_nothing_behind_it_is_not_saved():
    new = graph()
    new['nodes'][1]['id'] = 'other'
    kept = keep_secrets(redact_graph(new), graph())
    with pytest.raises(ValueError, match='other'):
        WorkflowService.check_masked(kept)
    WorkflowService.check_masked(graph())


def test_a_mixed_value_is_still_a_secret():
    value = graph()
    value['nodes'][1]['config']['headers'][0]['value'] = 'sk-abcdefgh12{{ settings.k }}'
    assert 'abcdefgh' not in str(redact_graph(value))


def test_only_graphs_are_treated_as_graphs():
    assert is_graph(graph())
    assert not is_graph({'nodes': [{'api_key': 'x'}], 'edges': []})
    assert redact_secrets({'nodes': [{'api_key': 'x'}], 'edges': []})['nodes'][0]['api_key'] == '***'


@pytest.mark.parametrize('unit', ['a', 'a-', 'a.', '{{', '{%', '?', '?a={{', 'a:{{', 'a://', 'a '])
def test_long_values_are_scanned_in_linear_time(unit):
    from langbot.pkg.api.graph_secrets import credential_literals

    text = (unit * 200_000)[:200_000]
    nodes = [{'type': 'http', 'config': {'url': text, 'body': text}}, {'type': 'code', 'config': {'code': text}}]
    started = time.monotonic()
    list(credential_literals({'nodes': nodes, 'edges': []}))
    redact_graph({'nodes': nodes, 'edges': []})
    assert time.monotonic() - started < 10
