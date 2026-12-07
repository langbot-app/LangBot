"""Signatures, search and argument errors that let the assistant call an operation in one try (LANG-871)."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from langbot.pkg.api.http.service.assistant_disclosure import (
    WorkspaceCall,
    explain_invalid_call,
    workspace_describe,
    workspace_search,
)
from langbot.pkg.api.http.service.assistant_signatures import MAX_CHARS, signature
from langbot.pkg.api.http.service.assistant_tools import UnknownOperationError, validate_proposal
from langbot.pkg.api.http.service.assistant_usage import failure_kind
from langbot.pkg.telemetry import usage

from .test_assistant_disclosure import make_context, mock_app  # noqa: F401


def schema_of(app, operation_id):
    return app.application_api._operations[operation_id].input_type.model_json_schema()


def test_signatures_come_from_the_schemas(mock_app):  # noqa: F811
    assert (
        signature('bot.create', schema_of(mock_app, 'bot.create'))
        == 'bot.create(bot_data: {name: string, adapter: string, adapter_config: object, ...})'
    )
    assert signature('agent.get', schema_of(mock_app, 'agent.get')) == 'agent.get(agent_uuid: string)'
    messages = signature('monitoring.messages', schema_of(mock_app, 'monitoring.messages'))
    assert messages.startswith('monitoring.messages(bot_ids?: [string], pipeline_ids?: [string]')
    assert 'limit?: integer' in messages


def test_every_operation_has_a_short_signature(mock_app):  # noqa: F811
    for operation_id, spec in mock_app.application_api._operations.items():
        text = signature(operation_id, spec.input_type.model_json_schema())
        assert text.startswith(operation_id + '(') and text.endswith(')') and len(text) <= MAX_CHARS


def test_search_ranks_by_words_and_says_how_to_call(mock_app):  # noqa: F811
    ctx = make_context()
    hits = workspace_search(mock_app, ctx, query='create bot')
    assert hits[0]['id'] == 'bot.create'
    assert hits[0]['call'].startswith('bot.create(bot_data:')
    assert workspace_search(mock_app, ctx, query='pipeline.update')[0]['id'] == 'pipeline.update'
    assert workspace_search(mock_app, ctx, query='zzqx qqzv') == []
    assert workspace_describe(mock_app, ctx, operation_id='agent.get')['call'] == 'agent.get(agent_uuid: string)'


def test_fields_next_to_operation_id_are_folded_into_arguments():
    call = WorkspaceCall.model_validate({'operation_id': 'pipeline.get', 'pipeline_uuid': 'p'})
    assert call.arguments == {'pipeline_uuid': 'p'}
    call = WorkspaceCall.model_validate({'operation': 'bot.list', 'arguments': '{"limit": 2}', 'x': 1})
    assert (call.operation_id, call.arguments) == ('bot.list', {'x': 1, 'limit': 2})
    with pytest.raises(ValidationError) as missing:
        WorkspaceCall.model_validate({'pipeline_uuid': 'p'})
    assert 'operation_id is missing' in str(missing.value)
    with pytest.raises(ValidationError):
        WorkspaceCall.model_validate({'operation_id': 'bot.list', 'workspace_uuid': 'other', 'limit': 1})


def explain(app, arguments, raw=None):
    ctx = make_context()
    try:
        if raw is not None:
            arguments = json.loads(raw)
        validate_proposal(app, ctx, 'workspace_call', arguments)
    except Exception as exc:  # noqa: BLE001 - the explanation is what is tested
        return explain_invalid_call(app, ctx, 'workspace_call', arguments, exc)
    raise AssertionError('the call was valid')


def test_wrong_fields_come_back_with_the_expected_shape(mock_app):  # noqa: F811
    problem = explain(mock_app, {'operation_id': 'agent.get', 'arguments': {'uuid': 'a'}})
    assert problem['error'].startswith('Invalid tool arguments. agent_uuid: Field required')
    assert problem['expected'] == 'agent.get(agent_uuid: string)'
    # What the model sent is never repeated.
    problem = explain(mock_app, {'operation_id': 'bot.create', 'arguments': {'name': 'SECRET-NAME'}})
    assert 'SECRET-NAME' not in json.dumps(problem)
    assert problem['expected'].startswith('bot.create(bot_data:')


def test_unknown_operations_and_broken_json_are_named(mock_app):  # noqa: F811
    problem = explain(mock_app, {'operation_id': 'pipeline.updat', 'arguments': {}})
    assert problem['error'].startswith("Unknown operation 'pipeline.updat'")
    assert 'pipeline.update' in problem['did_you_mean']
    assert explain(mock_app, None, raw='{"operation_id": ')['error'].startswith('The tool arguments are not valid JSON')
    assert explain(mock_app, {'limit': 2})['error'].startswith('Invalid tool arguments. workspace_call: Value error')
    with pytest.raises(UnknownOperationError):
        validate_proposal(mock_app, make_context(), 'workspace_call', {'operation_id': 'nope', 'arguments': {}})


@pytest.mark.parametrize(
    'result,kind',
    [
        ({'error': 'Invalid tool arguments. agent_uuid: Field required'}, 'invalid_arguments'),
        (
            {'error': 'Invalid tool arguments. workspace_call: Value error, operation_id is missing'},
            'invalid_arguments',
        ),
        ({'error': 'Invalid tool arguments. operation_id: Field required'}, 'missing_operation'),
        ({'error': "Unknown operation 'x', or one this member may not use."}, 'unknown_operation'),
        ({'error': 'The tool arguments are not valid JSON. Send one JSON object.'}, 'invalid_json'),
        ({'ok': False, 'error': {'code': 'resource_not_found', 'message': 'Resource not found'}}, 'resource_not_found'),
        ({'error': 'read_failed'}, 'read_failed'),
        ({'error': 'Something with private words in it'}, 'failed'),
        ('not a dict', 'failed'),
    ],
)
def test_failures_are_counted_by_kind_only(result, kind):
    assert failure_kind(result) == kind


def test_the_failure_metric_is_accepted():
    assert usage.normalize(
        'assistant.failure', {'tool': 'workspace_call', 'operation': 'bot.create', 'err': 'x_y'}
    ) == (
        'workspace_call',
        'bot.create',
        'x_y',
    )
