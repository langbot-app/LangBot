"""Run grants and identity are supplied only by the live Host invocation."""

from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from langbot.pkg.agent.runner.id import format_runner_id, parse_runner_id
from langbot.pkg.agent.runner.knowledge_lookup import lookup_tool
from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.agent.runner.runtime_catalog import harness_catalog, runtime_descriptor
from langbot.pkg.agent.runner.runtime_invocation import _start, remote_servers
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.application import runtime_operations as operations
from langbot.pkg.api.application.execution import ExecutionAPI
from langbot.pkg.api.context import ExecutionContext


def test_declarative_catalog_does_not_trust_runner_config(monkeypatch, tmp_path):
    spec = {
        'id': 'sample',
        'protocol': 'acp-v1',
        'command': 'sample-acp',
        'args': ['--safe'],
        'signature': {'key_id': 'one', 'value': 'signed'},
    }
    (tmp_path / 'sample.json').write_text(json.dumps(spec))
    monkeypatch.setenv('LANGBOT_HARNESS_DIR', str(tmp_path))
    descriptor = runtime_descriptor('node', harness_catalog()['sample'])
    parts = parse_runner_id(descriptor.id)
    assert parts.source == 'runtime'
    assert (
        format_runner_id(parts.source, parts.plugin_author, parts.plugin_name, parts.runner_name)
        == 'runtime:node/sample'
    )
    session = {
        'run_id': 'turn',
        'authorization': {
            'workspace_id': 'a',
            'conversation_id': 'c',
            'resources': {},
            'available_apis': {'input_attachments': True},
        },
    }
    context = {
        'config': {'command': 'other', 'args': ['override'], 'env-json': 'ignored', 'session-prompt': 'configured'},
        'input': {
            'text': 'hello',
            'attachments': [
                {'name': 'document.txt', 'ref': 'att-1', 'url': 'hidden', 'content': 'hidden', 'path': 'hidden'}
            ],
        },
    }
    first = _start(descriptor, context, session)
    assert first['harness'] == spec
    assert first['attachments'] == [{'name': 'document.txt', 'ref': 'att-1'}]
    assert all(word not in json.dumps(first) for word in ('hidden', 'ignored', 'override'))
    assert 'configured' in first['prompt'] and 'hello' in first['prompt']
    session['run_id'] = 'later'
    assert _start(descriptor, context, session)['session_id'] == first['session_id']
    session['authorization']['workspace_id'] = 'b'
    assert _start(descriptor, context, session)['session_id'] != first['session_id']
    (tmp_path / 'sample.json').write_text(json.dumps({**spec, 'env': {'PATH': 'other'}}))
    (tmp_path / 'codex.json').write_text('{')
    catalog = harness_catalog()
    assert 'codex' not in catalog and 'sample' not in catalog
    assert 'gemini' in catalog


@pytest.mark.parametrize(
    'name', ['runtime:', 'runtime:desk', 'runtime:../codex', 'runtime:desk/a/b', 'runtime:desk/', 'runtime:/cli']
)
def test_runtime_names_must_be_unambiguous(name):
    with pytest.raises(ValueError):
        parse_runner_id(name)


@pytest.mark.parametrize(
    'config',
    [
        [{'name': 'a', 'command': 'remote'}],
        [{'name': 'a', 'type': 'stdio', 'url': 'https://mcp.invalid'}],
        [{'name': 'a', 'url': 'file:///local'}],
        [{'name': 'a', 'url': 'https://mcp.invalid', 'headers': {'bad': 'x\ny'}}],
    ],
)
def test_remote_mcp_cannot_launch_local_programs(config):
    with pytest.raises(ValueError):
        remote_servers(config)


@pytest.fixture
async def live():
    registry = get_session_registry()
    run_id = str(uuid4())
    execution = ExecutionContext('instance', 'ws', 3)
    query = SimpleNamespace(_execution_context=execution)
    knowledge = {'knowledge-tool-enabled': True, 'knowledge-bases': ['books', 'not-granted']}
    bases = [{'kb_id': 'books', 'operations': ['retrieve']}]
    resources = {
        'tools': [
            {
                'tool_name': 'lookup',
                'tool_type': 'plugin',
                'source': 'plugin',
                'source_id': 'org/tool',
                'operations': ['call'],
            },
            {
                'tool_name': 'describe_only',
                'tool_type': 'plugin',
                'source': 'plugin',
                'source_id': 'org/schema',
                'operations': ['detail'],
            },
            lookup_tool(knowledge, bases, ['detail', 'call']),
        ],
        'knowledge_bases': bases,
        'skills': [],
        'workspace_operations': [{'id': 'bot.list'}],
    }
    await registry.register(
        run_id,
        'runtime:desk/codex',
        None,
        'runtime:desk/codex',
        resources,
        workspace_id='ws',
        knowledge_config=knowledge,
        bot_id='bot',
        execution_query=query,
        processor_type='agent',
        processor_id='agent',
        trigger_actor='member',
        available_apis={'input_attachments': True},
        interactions_enabled=True,
        interactions_authorized=True,
    )
    app = SimpleNamespace(
        rag_mgr=AsyncMock(),
        tool_mgr=AsyncMock(),
        agent_run_orchestrator=SimpleNamespace(interaction_manager=AsyncMock()),
        platform_mgr=AsyncMock(),
        workspace_service=AsyncMock(),
        logger=Mock(),
    )
    session = await registry.get(run_id)
    try:
        yield app, session, execution
    finally:
        await registry.unregister(run_id)
        if state := getattr(query, '_run_context', None):
            state.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('op', 'args'),
    [
        ('input.read', {'ref': 'foreign'}),
        ('output.upload', {}),
        ('output.commit', {'file_ids': ['draft']}),
        ('reply.files', {}),
        ('history.list', {'conversation_id': 'other'}),
        ('knowledge.search', {'kb_id': 'unlisted'}),
        ('knowledge.edit', {'kb_id': 'books', 'arguments': {}}),
        ('workspace.call', {'operation_id': 'arbitrary'}),
        ('workspace.describe', {'operation_id': 'arbitrary'}),
        ('tool.call', {'name': 'unlisted'}),
        ('tool.call', {'name': 'describe_only'}),
        ('tool.describe', {'name': 'unlisted'}),
        ('tool.describe', {'name': 'lookup'}),
        ('skill.read', {'name': 'unknown'}),
        ('plugin.install', {}),
    ],
)
async def test_scope_precedes_side_effects(live, op, args):
    app, session, _ = live
    with pytest.raises(PermissionError):
        await ExecutionAPI(app).invoke_runtime(op, session, args)
    app.tool_mgr.execute_func_call.assert_not_awaited()
    app.tool_mgr.get_tool_detail.assert_not_awaited()
    app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()


@pytest.mark.asyncio
async def test_knowledge_and_frozen_tool_source(live):
    app, session, execution = live
    api = ExecutionAPI(app)
    kb = AsyncMock()
    app.rag_mgr.get_knowledge_base_by_uuid.return_value = kb
    kb.read_passages.return_value = {'text': 'second page'}
    kb.retrieve.return_value = []
    assert await api.invoke_runtime(
        'knowledge.read', session, {'kb_id': 'books', 'document_id': 'page', 'offset': 5}
    ) == {'text': 'second page'}
    kb.read_passages.assert_awaited_once_with(execution, document_id='page', offset=5)
    assert await api.invoke_runtime('knowledge.search', session, {'kb_id': 'books', 'query': 'first'}) == {
        'results': []
    }
    app.tool_mgr.execute_func_call.return_value = 'result'
    assert await api.invoke_runtime(
        'tool.call', session, {'name': 'lookup', 'source_id': 'other', 'arguments': {'k': 'x'}}
    ) == {'result': 'result'}
    assert app.tool_mgr.execute_func_call.await_args.kwargs['source_ref'] == {
        'source': 'plugin',
        'source_id': 'org/tool',
    }


@pytest.mark.asyncio
async def test_interaction_cannot_choose_recipient_or_approve_on_timeout(live):
    app, session, _ = live
    api = ExecutionAPI(app)
    manager = app.agent_run_orchestrator.interaction_manager
    data = {
        'question': 'Proceed?',
        'options': [{'id': 'allow', 'label': 'Allow'}],
        'responders': 'any',
        'target_id': 'other',
    }
    manager.request_interaction.return_value = {'status': 'timeout'}
    with pytest.raises(PermissionError):
        await api.invoke_runtime('interaction.request', session, data)
    manager.request_interaction.return_value = {'status': 'submitted', 'submission': {'action_id': 'allow'}}
    assert await api.invoke_runtime('interaction.request', session, data) == {'option_id': 'allow'}
    call = manager.request_interaction.await_args.kwargs
    assert call['responders'] == 'actor' and 'target_id' not in call and call['session'] is session


@pytest.mark.asyncio
async def test_workspace_scope_and_replacement(live, monkeypatch):
    app, session, execution = live
    api = ExecutionAPI(app)
    app.workspace_service.get_execution_binding.return_value = execution
    invoke = AsyncMock(return_value={'ok': True})
    monkeypatch.setattr(operations.granted_operations, 'call', invoke)
    assert await api.invoke_runtime('workspace.call', session, {'operation_id': 'bot.list'}) == {'ok': True}
    assert invoke.await_args.args[1].allowed_operation_ids == frozenset({'bot.list'})
    app.workspace_service.get_execution_binding.return_value = replace(execution, placement_generation=4)
    with pytest.raises(PermissionError):
        await api.invoke_runtime('workspace.call', session, {'operation_id': 'bot.list'})
    await get_session_registry().unregister(session['run_id'])
    with pytest.raises(PermissionError):
        await api.invoke_runtime('resources.list', session, {})


@pytest.mark.asyncio
async def test_history_uses_frozen_thread_and_after_cursor_zero(live, monkeypatch):
    app, session, _ = live
    session['authorization']['available_apis']['history_page'] = True
    session['authorization'].update(conversation_id='own', thread_id='own-thread')
    app.persistence_mgr = Mock()
    store = AsyncMock()
    store.page_transcript.return_value = ([], None, None, False)
    monkeypatch.setattr(operations, 'TranscriptStore', lambda _: store)
    api = ExecutionAPI(app)
    await api.invoke_runtime(
        'history.list', session, {'after_cursor': 0, 'conversation_id': 'other', 'thread_id': 'other'}
    )
    values = store.page_transcript.await_args.kwargs
    assert values['conversation_id'] == 'own' and values['thread_id'] == 'own-thread' and values['strict_thread']
    assert values['direction'] == 'forward' and values['after_seq'] == 0
    for invalid in [{'before_cursor': 1, 'after_cursor': 2}, {'before_cursor': -1}, {'after_cursor': True}]:
        with pytest.raises(ValueError):
            await api.invoke_runtime('history.list', session, invalid)


@pytest.mark.asyncio
async def test_cached_input_ranges_still_require_authorization(live):
    app, session, _ = live
    run_context(session['execution_query']).inputs.grant = InputGrant(None, frozenset({'art_first'}))
    app.artifact_service = AsyncMock()
    read = app.artifact_service.read_bound_run_inputs
    read.return_value = {'art_first': {'content': b'abcd', 'metadata': {'mime_type': 'text/plain'}}}
    api = ExecutionAPI(app)
    for invalid in [{'offset': -1}, {'length': None}, {'length': 0}, {'length': True}]:
        with pytest.raises(ValueError):
            await api.invoke_runtime('input.read', session, {'ref': 'art_first', **invalid})
    read.assert_not_awaited()
    assert await api.invoke_runtime('input.read', session, {'ref': 'art_first', 'offset': 1}) == (b'bcd', 4)
    read.side_effect = PermissionError('revoked')
    with pytest.raises(PermissionError):
        await api.invoke_runtime('input.read', session, {'ref': 'art_first', 'length': 1})
    assert read.await_count == 2 and read.await_args.kwargs['cached'] == {'art_first': b'abcd'}


@pytest.mark.asyncio
async def test_asset_budget_counts_returned_bytes_and_requires_live_grant(live, monkeypatch):
    from langbot.pkg.agent.runner import input_media

    app, session, _ = live
    query = session['execution_query']
    run_context(query).inputs.grant = InputGrant(None, frozenset({'art_first'}))
    app.artifact_service = AsyncMock()
    read = app.artifact_service.read_bound_run_inputs
    read.return_value = {'art_first': {'content': b'abcd', 'metadata': {'mime_type': 'text/plain'}}}
    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', 4)
    api = ExecutionAPI(app)
    for offset in (0, 2):
        content, size = await api.invoke_runtime(
            'input.read', session, {'ref': 'art_first', 'offset': offset, 'length': 2}
        )
        assert size == 4 and content == b'abcd'[offset : offset + 2]
    with pytest.raises(PermissionError):
        await api.invoke_runtime('input.read', session, {'ref': 'art_first'})
    assert read.await_count == 2
    assert [call.kwargs['cached'] for call in read.await_args_list] == [{}, {'art_first': b'abcd'}]
    assert all(call.args[0].trigger_principal.run_id == session['run_id'] for call in read.await_args_list)


@pytest.mark.parametrize(
    'outcome', ['run.completed', 'message.completed', 'with-deltas', 'run.failed', 'run.cancelled']
)
async def test_queued_files_require_a_successful_message(live, monkeypatch, outcome):
    from langbot.pkg.agent.runner import runtime_invocation

    app, session, _ = live
    session['authorization']['processor_type'] = 'pipeline'
    session['runtime_reply_files'] = ['file']
    descriptor = runtime_descriptor('desk', harness_catalog()['codex'])
    message = {'role': 'assistant', 'content': 'summary'}

    async def events(*args, **kwargs):
        if outcome in ('run.failed', 'run.cancelled'):
            yield {'type': outcome, 'data': {}}
            return
        if outcome == 'message.completed':
            yield {'type': 'message.completed', 'data': {'message': message}}
        yield {'type': 'run.completed', 'data': {'message': message} if outcome == 'with-deltas' else {}}

    monkeypatch.setattr(runtime_invocation, 'gateway_for', lambda ap: SimpleNamespace(run=events))
    result = [e async for e in runtime_invocation.invoke_runtime(app, descriptor, {'run_id': session['run_id']})]
    if outcome in ('run.failed', 'run.cancelled'):
        assert result == [{'type': outcome, 'data': {}}]
        return
    assert [e['type'] for e in result] == ['message.completed', 'run.completed']
    assert result[0]['data']['file_ids'] == ['file']
    assert result[0]['data']['message']['content'] == ('' if outcome == 'run.completed' else 'summary')
    assert result[1]['data'] == {}
    assert 'runtime_reply_files' not in session


async def test_edit_uses_live_document_grant_and_forwards_expected_version(live):
    app, session, execution = live
    app.workspace_service.get_execution_binding.return_value = execution
    app.agent_service = AsyncMock()
    app.application_api = AsyncMock()
    config = {
        'runner': {'id': session['runner_id']},
        'runner_config': {session['runner_id']: {'knowledge-bases': ['books']}},
        'editable_knowledge_base_uuids': ['books'],
    }
    app.agent_service.get_agent.return_value = {'kind': 'agent', 'config': config}
    auth = session['authorization']
    auth['editable_knowledge_base_uuids'] = frozenset({'books'})
    auth['resources']['tools'].append(
        {
            'tool_name': 'knowledge_document',
            'source_id': 'knowledge_document',
            'source': 'knowledge',
            'operations': ['call'],
        }
    )
    result = {'file_id': 'chapter', 'version': 3, 'created_at': '2026-01-01'}
    app.application_api.execute.return_value = result
    api = ExecutionAPI(app)
    params = {
        'file_id': 'chapter',
        'expected_version': 2,
        'old_text': 'before',
        'new_text': 'after',
    }
    data = {'kb_id': 'books', 'arguments': {**params, 'action': 'create', 'kb_uuid': 'unselected'}}
    assert await api.invoke_runtime('knowledge.edit', session, data) == result
    operation, context, arguments = app.application_api.execute.await_args.args
    assert operation == 'knowledge.document.edit'
    assert context.allowed_operation_ids == frozenset({operation})
    assert arguments == {**params, 'kb_uuid': 'books'}
    config['editable_knowledge_base_uuids'] = []
    with pytest.raises(PermissionError):
        await api.invoke_runtime('knowledge.edit', session, data)
    app.application_api.execute.assert_awaited_once()


async def test_commit_is_explicit_scoped_and_uses_only_the_host_recipient(live):
    from langbot.pkg.agent.runner.errors import RunValidationError
    from langbot.pkg.agent.runner import output_files

    app, session, _ = live
    query = session['execution_query']
    auth = session['authorization']
    auth['available_apis']['run_outputs'] = True
    registry = output_files.outputs_for(query, run_id=session['run_id'], create=True)
    registry.exported.update(
        {'report': {'id': 'report', 'artifact_id': 'asset'}, 'draft': {'id': 'draft', 'artifact_id': 'private'}}
    )
    api = ExecutionAPI(app)
    app.artifact_service = AsyncMock()
    commit = app.artifact_service.commit_run_outputs
    commit.return_value = [{'id': 'asset', 'manager_id': 'hidden'}]
    selected = {'file_ids': ['report']}
    assert 'output_commit' not in await api.invoke_runtime('resources.list', session, {})
    with pytest.raises(PermissionError):
        await api.invoke_runtime('output.commit', session, selected)
    query._output_publication = {'manager_id': 'hidden', 'revision': 3}
    # A retained policy on a Query must never grant publication by itself.
    with pytest.raises(PermissionError):
        await api.invoke_runtime('output.commit', session, selected)
    auth['available_apis']['output_commit'] = True
    resources = await api.invoke_runtime('resources.list', session, {})
    assert resources['output_commit'] is True and 'hidden' not in json.dumps(resources)
    with pytest.raises(ValueError):
        await api.invoke_runtime('output.commit', session, dict(selected, manager_id='other'))
    for ids in [[], ['foreign'], ['report', 'report']]:
        with pytest.raises(RunValidationError):
            await api.invoke_runtime('output.commit', session, {'file_ids': ids})
    commit.assert_not_awaited()
    result = await api.invoke_runtime('output.commit', session, selected)
    assert result == {'items': [{'id': 'report', 'artifact_id': 'asset'}]}
    ctx, assets = commit.await_args.args
    assert assets == ['asset'] and ctx.trigger_principal.run_id == session['run_id']
    assert commit.await_args.kwargs == {'publication': query._output_publication}
    assert not registry.submitted
    commit.side_effect = PermissionError('revoked')
    with pytest.raises(PermissionError):
        await api.invoke_runtime('output.commit', session, selected)


async def test_pipeline_validates_the_combined_reply_before_queuing(live, monkeypatch):
    from langbot.pkg.agent.runner.errors import RunValidationError
    from langbot.pkg.agent.runner import output_files

    app, session, _ = live
    session['authorization']['processor_type'] = 'pipeline'
    session['authorization']['available_apis'].update(run_outputs=True, output_reply=True)
    query = session['execution_query']
    registry = output_files.outputs_for(query, run_id=session['run_id'], create=True)
    registry.exported.update({'first': {}, 'second': {}, 'third': {}})
    authorize = AsyncMock()
    monkeypatch.setattr(output_files, 'authorize_output_delivery', authorize)
    api = ExecutionAPI(app)

    async def queue(ids):
        return await api.invoke_runtime('reply.files', session, {'file_ids': ids})

    with pytest.raises(ValueError):
        await queue([])
    assert await queue(['first']) == {'status': 'queued', 'file_ids': ['first']}
    with pytest.raises(RunValidationError):
        await queue(['first', 'second'])
    with pytest.raises(RunValidationError):
        await queue(['unregistered'])
    assert session['runtime_reply_files'] == ['first']
    await queue(['second'])
    assert session['runtime_reply_files'] == ['first', 'second']
    authorize.side_effect = PermissionError
    with pytest.raises(PermissionError):
        await queue(['third'])
    assert session['runtime_reply_files'] == ['first', 'second']
    assert not registry.submitted


async def test_workspace_discovery_uses_processor_grants_without_plugin_installation(live, monkeypatch):
    from langbot.pkg.agent.runner.resource_builder import AgentResourceBuilder

    app, session, execution = live
    app.workspace_service.get_execution_binding.return_value = execution
    descriptor = runtime_descriptor('desk', harness_catalog()['codex'])
    event = SimpleNamespace(event_id='event')
    binding = SimpleNamespace(
        processor_id='agent',
        processor_type='agent',
        resource_policy=SimpleNamespace(allowed_workspace_operations=['x.y']),
    )
    approved = SimpleNamespace(as_dict=lambda: {'id': 'x.y'})
    lookup = Mock(return_value=[approved])
    monkeypatch.setattr(operations.granted_operations, 'list_granted', lookup)
    builder = AgentResourceBuilder(app)
    assert await builder._build_workspace_operations_from_binding(execution, event, binding, descriptor) == [
        {'id': 'x.y'}
    ]
    assert lookup.call_args.args[1].allowed_operation_ids == frozenset({'x.y'})
    assert lookup.call_args.kwargs == {'consumer': 'processor', 'granted': ['x.y']}


@pytest.mark.asyncio
async def test_direct_file_reply_distinguishes_authorization_and_delivery_failure(live, monkeypatch):
    from langbot.pkg.agent.runner.errors import RunValidationError
    from langbot.pkg.agent.runner import output_files, runtime_files

    app, session, execution = live
    query = session['execution_query']
    registry = output_files.outputs_for(query, run_id=session['run_id'], create=True)
    registry.exported['file'] = {}
    authorize = AsyncMock(side_effect=RunValidationError('run closed'))
    monkeypatch.setattr(output_files, 'authorize_output_delivery', authorize)
    monkeypatch.setattr(output_files, 'exported_message', AsyncMock(return_value=Mock()))
    monkeypatch.setattr(
        runtime_files.platform_tools, 'resolve_platform_api_call', Mock(return_value=('send', {}, None))
    )

    async def refuse(*args, before_delivery, **kwargs):
        await before_delivery()
        raise RuntimeError('private channel error')

    send = AsyncMock(side_effect=refuse)
    monkeypatch.setattr(runtime_files.platform_tools, 'execute_platform_tool', send)
    with pytest.raises(RunValidationError, match='run closed'):
        await runtime_files.reply(app, execution, session, ['file'])
    authorize.side_effect = None
    with pytest.raises(runtime_files.RuntimeDeliveryError) as error:
        await runtime_files.reply(app, execution, session, ['file'])
    assert str(error.value.__cause__) == 'private channel error'
    assert registry.unconfirmed == {'file'} and not registry.submitted
    with pytest.raises(RunValidationError, match='unconfirmed'):
        await runtime_files.reply(app, execution, session, ['file'])
    assert send.await_count == 2


@pytest.mark.asyncio
async def test_suppressed_direct_reply_does_not_consume_file(live, monkeypatch):
    from langbot_plugin.api.entities.builtin.platform import message as pm
    from langbot.pkg.agent.runner import output_files, runtime_files

    app, session, execution = live
    registry = output_files.outputs_for(session['execution_query'], run_id=session['run_id'], create=True)
    registry.exported['file'] = {}
    chain = pm.MessageChain([pm.File(name='result.txt', base64='YWJj')])
    monkeypatch.setattr(output_files, 'authorize_output_delivery', AsyncMock())
    monkeypatch.setattr(output_files, 'exported_message', AsyncMock(return_value=chain))
    adapter = SimpleNamespace(get_supported_apis=lambda: ['send_message'], reply_message=AsyncMock(return_value=None))
    app.platform_mgr.get_bot_by_uuid.return_value = SimpleNamespace(adapter=adapter)
    session['authorization'].update(
        platform_context={'delivery': {'reply_target': {'target_type': 'group', 'target_id': '1'}}},
        resources={'tools': [{'tool_name': 'event_reply', 'source': 'platform', 'operations': ['call']}]},
    )
    session['reply_streams'] = SimpleNamespace(
        adapter=adapter,
        source=object(),
        policy_query=SimpleNamespace(_message_policy=SimpleNamespace(quote_origin=False)),
        prepare_reply=AsyncMock(side_effect=[None, chain]),
    )
    with pytest.raises(PermissionError):
        await runtime_files.reply(app, execution, session, ['file'])
    adapter.reply_message.assert_not_awaited()
    assert not registry.submitted

    result = await runtime_files.reply(app, execution, session, ['file'])
    assert result == {'status': 'delivered', 'file_ids': ['file']}
    adapter.reply_message.assert_awaited_once()
    assert registry.submitted == {'file'}


def test_antigravity_model_options_only_apply_to_the_reviewed_launch_template():
    spec = harness_catalog()['antigravity']
    descriptor = runtime_descriptor('studio', spec, runtime_options=True)
    session = {'run_id': 'turn', 'authorization': {'workspace_id': 'w', 'resources': {}, 'available_apis': {}}}
    config = {'command': 'other', 'args': ['override'], 'runtime-options': {'model': 'fast'}}
    start = _start(descriptor, {'config': config}, session)
    assert start['harness'] == {'id': 'antigravity', 'protocol': 'acp-v1', 'command': 'agy', 'args': ['acp']}
    assert start['runtime_options'] == {'model': 'fast'}
    custom = runtime_descriptor('studio', spec.model_copy(update={'args': ['other']}), runtime_options=True)
    assert not any(field['name'] == 'runtime-options' for field in custom.config_schema)
    with pytest.raises(ValueError, match='does not support'):
        _start(custom, {'config': config}, session)


def test_runtime_model_selection_starts_a_distinct_session_without_changing_the_default():
    descriptor = runtime_descriptor('studio', harness_catalog()['codex'], runtime_options=True)
    auth = {'workspace_id': 'workspace', 'conversation_id': 'one', 'resources': {}, 'available_apis': {}}
    session = {'run_id': 'turn', 'authorization': auth}
    default = _start(descriptor, {}, session)
    empty = {'provider': '', 'model': '', 'effort': ''}
    assert 'runtime_options' not in default

    def start(value):
        return _start(descriptor, {'config': {'runtime-options': value}}, session)

    assert start(empty) == default
    selected = {'model': 'review', 'effort': 'high', 'provider': 'office'}
    first = start(selected)
    assert first['runtime_options'] == selected
    assert first['session_id'] != default['session_id']
    session['run_id'] = 'later'
    assert start(dict(reversed(selected.items())))['session_id'] == first['session_id']
    for changed in ({'provider': 'home'}, {'model': 'fast'}, {'effort': 'low'}):
        assert start(selected | changed)['session_id'] != first['session_id']
    assert start({})['session_id'] == default['session_id']
    custom = harness_catalog()['codex'].model_copy(update={'command': 'other'})
    descriptor = runtime_descriptor('studio', custom, runtime_options=True)
    assert not any(item['name'] == 'runtime-options' for item in descriptor.config_schema)
    with pytest.raises(ValueError, match='does not support'):
        start(selected)


@pytest.mark.parametrize(
    ('program', 'value'),
    [
        ('codex', {'env': {'CUSTOM': 'abc'}}),
        ('codex', {'effort': True}),
        ('codex', {'provider': 'local/custom'}),
        ('codex', {'provider': 'a' * 65}),
        ('codex', {'model': 'test\n'}),
        ('codex', {'model': '--flag'}),
        ('codex', {'model': 'local/../other'}),
        ('codex', {'model': 'a' * 161}),
        ('codex', ['x']),
        ('opencode', {'provider': 'home', 'model': 'work/code'}),
        ('opencode', {'provider': 'home'}),
        ('gemini', {'provider': 'workspace'}),
        ('antigravity', {'provider': 'workspace'}),
    ],
)
def test_runtime_model_options_validate_for_agent_and_pipeline_only(program, value):
    from langbot.pkg.agent.runner.config_resolver import RunnerConfigResolver

    def config(runner):
        return {'runner': {'id': runner}, 'runner_config': {runner: {'runtime-options': value}}}

    invalid = config('runtime:station/' + program)
    with pytest.raises(ValueError):
        RunnerConfigResolver.validate_agent_config(invalid)
    with pytest.raises(ValueError):
        RunnerConfigResolver.validate_pipeline_config({'ai': invalid})
    plugin = config('plugin:team/existing/default')
    assert RunnerConfigResolver.validate_agent_config(plugin) == plugin
    assert RunnerConfigResolver.validate_pipeline_config({'ai': plugin}) == {'ai': plugin}


def test_runtime_option_catalog_has_bounded_untrusted_fields():
    from langbot.pkg.agent.runner.runtime_options import catalog

    for bad in (
        None,
        {'models': [{'id': 'a'}] * 513},
        {'providers': ['a'] * 65},
        {'efforts': ['a'] * 17},
        {'models': [{'id': 'model', 'efforts': ['a'] * 17}]},
        {'models': ['not a model']},
        {'providers': 'foo'},
    ):
        with pytest.raises(ValueError):
            catalog(bad)
    assert catalog({'models': [{'id': 'work/m-2.1:[1]@a~b', 'efforts': None}], 'providers': None}) == {
        'models': [{'id': 'work/m-2.1:[1]@a~b', 'efforts': []}],
        'providers': [],
        'efforts': [],
    }


@pytest.mark.parametrize(
    'bad',
    [
        None,
        '',
        'AUTO',
        'default',
        'unknown',
        'inherit',
        '__kimi_env_model__',
        'https://example.invalid',
        'a' * 161,
        'work model',
        'lbp_' + 'a' * 32,
        'sk-test-value',
        'bEaReR-private',
        {'id': 'private'},
        ['not-a-string'],
    ],
)
def test_unreadable_runtime_defaults_are_independent(bad):
    from langbot.pkg.agent.runner.runtime_options import catalog

    base = {'providers': [], 'models': [], 'efforts': []}
    assert catalog({'current_model': bad, 'current_effort': 'off'}) == {**base, 'current_effort': 'off'}
    assert catalog({'current_model': 'work/alpha', 'current_effort': bad}) == {**base, 'current_model': 'work/alpha'}


def test_current_values_are_not_inferred_from_options_or_another_provider():
    from langbot.pkg.agent.runner.runtime_options import catalog

    raw = {'current_model': 'office/a', 'current_effort': 'none'}
    empty = {'providers': [], 'models': [], 'efforts': []}
    assert catalog(raw, harness='opencode', provider='office') == {**empty, **raw}
    assert catalog(raw, harness='opencode', provider='other') == empty
    assert catalog({'current_model': 'a' * 160, 'current_effort': 'a' * 65}) == {**empty, 'current_model': 'a' * 160}
    assert catalog({'current_effort': 'low'}, harness='opencode', provider='work') == empty
    for level in ('ultra', 'persistent', 'ULTRA'):
        assert catalog({'current_effort': level}, harness='codex') == empty
        assert catalog({'current_effort': level}, harness='gemini') == {**empty, 'current_effort': level}


def test_kimi_environment_selector_can_resolve_to_a_concrete_model():
    from langbot.pkg.agent.runner.runtime_options import catalog

    raw = {'current_model': 'kimi-k2', 'current_effort': 'high'}
    empty = {'providers': [], 'models': [], 'efforts': []}
    selector = '__kimi_env_model__'
    assert catalog(raw, harness='kimi', requested_model=selector) == {**empty, **raw}
    assert catalog(raw, harness='opencode', requested_model=selector) == empty
    assert catalog(raw, harness='kimi', requested_model='__other__') == empty


@pytest.mark.parametrize('requested', ['', 'default'])
def test_claude_default_versioned_name_is_display_only(requested):
    from langbot.pkg.agent.runner.runtime_options import catalog, selection

    raw = {'current_model': 'Opus 5.6', 'current_effort': 'medium'}
    result = catalog(raw, harness='claude-code', requested_model=requested)
    assert result == {'providers': [], 'models': [], 'efforts': [], **raw}
    for harness in ('kimi', 'opencode', 'codex', 'gemini', 'antigravity'):
        assert 'current_model' not in catalog(raw, harness=harness, requested_model=requested)
    assert 'current_model' not in catalog(raw, harness='claude-code', requested_model='opus')
    for discovering in (False, True):
        with pytest.raises(ValueError):
            selection('claude-code', {'model': 'Opus 5.6'}, discovering=discovering)
    with pytest.raises(ValueError):
        catalog({'models': [{'id': 'Opus 5.6'}]}, harness='claude-code')


def test_claude_default_display_name_limits():
    from langbot.pkg.agent.runner.runtime_options import catalog

    for name in ('Ab 1', 'A' * 24 + ' 123.456.789'):
        assert catalog({'current_model': name}, harness='claude-code')['current_model'] == name
    for bad in ('A 1', 'A' * 25 + ' 1', 'Opus 1234', 'Opus 5.6.7.8', 'Opus 5.6\n', 'Opus  5.6', 'Bearer 123', None):
        result = catalog({'current_model': bad, 'current_effort': 'low'}, harness='claude-code')
        assert 'current_model' not in result
        assert result['current_effort'] == 'low'
    assert catalog({'current_model': 'claude-opus'}, harness='claude-code')['current_model'] == 'claude-opus'
    assert 'current_model' not in catalog(
        {'current_model': 'claude-opus'}, harness='claude-code', requested_model='default'
    )


@pytest.mark.asyncio
async def test_read_only_knowledge_tool_uses_the_common_lookup(live, monkeypatch):
    from langbot.pkg.agent.runner import knowledge_tools

    app, session, execution = live
    name = knowledge_tools.LOOKUP
    auth = session['authorization']
    tool = next(item for item in auth['resources']['tools'] if item['tool_name'] == name)
    auth['authorized_operations']['tool'][name] = ['call']
    lookup = AsyncMock(return_value={'text': 'result'})
    monkeypatch.setattr(knowledge_tools, 'execute_lookup', lookup)
    params = {'query': 'find'}
    result = await ExecutionAPI(app).invoke_runtime('tool.call', session, {'name': name, 'arguments': params})
    assert result == {'result': {'text': 'result'}}
    lookup.assert_awaited_once_with(app, execution, session, session['execution_query'], tool, params)


async def test_describe_only_tool_uses_pinned_implementation(live):
    app, session, execution = live
    api = ExecutionAPI(app)
    name = 'describe_only'
    expected = {'name': name, 'description': 'Read order', 'parameters': {'type': 'object'}}
    detail = app.tool_mgr.get_tool_detail
    detail.return_value = {**expected, 'source_id': 'host-only'}
    with pytest.raises(ValueError):
        await api.invoke_runtime('tool.describe', session, {'name': name, 'source_id': 'replacement'})
    detail.assert_not_awaited()
    assert await api.invoke_runtime('tool.describe', session, {'name': name}) == expected
    context, selected = detail.await_args.args
    assert selected == name and context.run_session is session and context.execution_context == execution
    assert detail.await_args.kwargs == {'source_ref': {'source': 'plugin', 'source_id': 'org/schema'}}
    detail.return_value = None
    with pytest.raises(FileNotFoundError):
        await api.invoke_runtime('tool.describe', session, {'name': name})
    app.tool_mgr.execute_func_call.assert_not_awaited()


async def test_workspace_describe_uses_current_processor_catalog(live):
    from langbot.pkg.api.application.contracts import Input, Operation
    from langbot.pkg.api.authz import Permission
    from langbot.pkg.api.context import PrincipalType

    class ListInput(Input):
        include_secret: bool
        sort_by: str

    app, session, execution = live
    api = ExecutionAPI(app)
    app.workspace_service.get_execution_binding.return_value = execution
    spec = Operation('bot.list', Permission.RESOURCE_VIEW, AsyncMock(), ListInput, dict)
    app.application_api = SimpleNamespace(_operations={'bot.list': spec}, execute=AsyncMock())
    data = {'operation_id': 'bot.list'}
    detail = await api.invoke_runtime('workspace.describe', session, data)
    assert detail['id'] == 'bot.list'
    assert set(detail['input_schema']['properties']) == {'sort_by'}
    assert detail['input_schema']['required'] == ['sort_by']
    with pytest.raises(ValueError):
        await api.invoke_runtime('workspace.describe', session, {**data, 'include_secret': True})
    app.application_api._operations['bot.list'] = replace(spec, principals=frozenset({PrincipalType.ACCOUNT}))
    with pytest.raises(PermissionError):
        await api.invoke_runtime('workspace.describe', session, data)
    app.application_api._operations['bot.list'] = spec
    app.workspace_service.get_execution_binding.return_value = replace(execution, placement_generation=4)
    with pytest.raises(PermissionError):
        await api.invoke_runtime('workspace.describe', session, data)
    app.application_api.execute.assert_not_awaited()
    spec.handler.assert_not_awaited()


async def test_knowledge_call_uses_read_only_host_lookup_in_its_own_run(live):
    from langbot.pkg.provider.tools.toolmgr import ToolManager

    app, session, execution = live
    api = ExecutionAPI(app)
    app.tool_mgr = ToolManager(app)
    app.application_api = AsyncMock()
    app.agent_service = AsyncMock()
    query = session['execution_query']
    query.session = SimpleNamespace(launcher_type=SimpleNamespace(value='group'), launcher_id='current')
    query.bot_uuid = 'bot'
    execution = replace(execution, bot_uuid='bot')
    query.sender_id = 'member'
    kb = app.rag_mgr.get_knowledge_base_by_uuid.return_value
    kb.retrieve.return_value = [SimpleNamespace(model_dump=lambda **_: {'id': 'c1', 'content': '5% paid orders'})]
    page = {'document_id': 'rules', 'items': [{'chunk_id': 'c1', 'text': '5% paid orders'}]}
    kb.read_passages.return_value = page
    detail = await api.invoke_runtime('tool.describe', session, {'name': 'knowledge'})
    assert set(detail['parameters']['properties']['action']['enum']) == {'search', 'read', 'read_figure'}

    async def call(**arguments):
        return (await api.invoke_runtime('tool.call', session, {'name': 'knowledge', 'arguments': arguments}))['result']

    assert 'error' in await call(action='read_figure', figure_ref='unknown')
    assert 'error' in await call(action='read', kb_id='not-granted', document_id='rules')
    assert 'error' in await call(action='edit', kb_id='books', document_id='rules')
    app.rag_mgr.get_knowledge_base_by_uuid.assert_not_awaited()
    search = await call(action='search', query_text='commission', top_k=2)
    assert [r['text'] for r in search['results']] == ['5% paid orders']
    kb.retrieve.assert_awaited_once_with(
        execution,
        'commission',
        settings={'top_k': 2, 'filters': {}, 'session_name': 'group_current', 'bot_uuid': 'bot', 'sender_id': 'member'},
    )
    assert await call(action='read', kb_id='books', document_id='rules') == page
    kb.read_passages.assert_awaited_once_with(execution, document_id='rules')
    with pytest.raises(PermissionError):
        await api.invoke_runtime('knowledge.edit', session, {'kb_id': 'books', 'arguments': {}})
    with pytest.raises(PermissionError):
        await api.invoke_runtime('tool.call', session, {'name': 'knowledge_document', 'arguments': {}})
    app.agent_service.get_agent.assert_not_awaited()
    app.application_api.execute.assert_not_awaited()


@pytest.mark.parametrize('processor', ['agent', 'pipeline'])
async def test_publication_cannot_authorize_file_reply(live, processor, monkeypatch):
    app, session, _ = live
    api = ExecutionAPI(app)
    auth = session['authorization']
    auth['processor_type'] = processor
    auth['available_apis'].update(run_outputs=True, output_commit=True, output_reply=False)
    session['execution_query']._output_publication = {'manager_id': 'private'}
    deliver = AsyncMock(return_value={'status': 'delivered'})
    monkeypatch.setattr(operations.runtime_files, 'reply', deliver)
    advertised = await api.invoke_runtime('resources.list', session, {})
    assert advertised['output_commit'] is True and advertised['output_reply'] is False
    request = {'file_ids': ['file']}
    with pytest.raises(PermissionError):
        await api.invoke_runtime('reply.files', session, request)
    auth['available_apis'].update(output_commit=False, output_reply=True)
    session['execution_query']._output_publication = None
    advertised = await api.invoke_runtime('resources.list', session, {})
    assert advertised['output_reply'] is True and 'output_commit' not in advertised
    with pytest.raises(PermissionError):
        await api.invoke_runtime('output.commit', session, request)
    if processor == 'agent':
        with pytest.raises(PermissionError):
            await api.invoke_runtime('reply.files', session, request)
        auth['authorized_operations']['tool']['event_reply'] = {'call'}
    deliver.assert_not_awaited()
    await api.invoke_runtime('reply.files', session, request)
    deliver.assert_awaited_once()
