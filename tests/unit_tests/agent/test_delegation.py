"""Host assignment policy shared by direct plugin calls and existing schedules."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message
from langbot_plugin.api.entities.builtin.runner.result import RunnerResult

from langbot.pkg.agent import delegation, schedule_executor
from langbot.pkg.agent.runner.context_extensions import prepare_run_context
from langbot.pkg.agent.runner.execution_context import build_execution_query
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.agent.runner.run_context import RunContext
from langbot.pkg.entity.shared_sandbox import SharedSandbox
from tests.unit_tests.agent.test_handoff_ledger import TARGET, accept, ledger  # noqa: F401

pytestmark = pytest.mark.asyncio
EXECUTION = ExecutionContext(
    'instance', 'workspace', 3, trigger_principal=PrincipalContext(PrincipalType.PLUGIN, installation_uuid='one')
)
ACTION = dict(type='agent', agent_uuid='worker', prompt_template='draft', requested_tools=['read', 'exec', 'comment'])


@pytest.fixture
def host(monkeypatch):
    owner = SimpleNamespace(plugin_author='example', plugin_name='Research', enabled=True, tombstoned_at=None)
    grants = {
        'workspace_operations': ['agent.list', 'agent.delegation.submit', 'agent.delegation.receipt'],
        'capabilities': ['schedule.sandbox', 'schedule.plugin_tools'],
        'delegated_tools': {'remember': 'example/Notes'},
    }
    loader = AsyncMock(return_value=(owner, grants))
    monkeypatch.setattr(delegation, 'load_schedule_installation', loader)
    monkeypatch.setattr(schedule_executor, 'load_schedule_installation', loader)
    agent = {
        'kind': 'agent',
        'config': {
            'runner': {'id': 'test'},
            'runner_config': {'test': {'enable-all-tools': True}},
            'allowed_tools': ['read', 'comment', 'remember'],
        },
    }
    catalog = [
        dict(name='exec', source='builtin'),
        dict(name='read', source='builtin'),
        dict(name='comment', source='plugin', source_id='example/Research'),
        dict(name='remember', source='plugin', source_id='example/Notes'),
    ]
    return SimpleNamespace(
        agent_service=SimpleNamespace(get_agent=AsyncMock(return_value=agent)),
        tool_mgr=SimpleNamespace(get_resolved_tool_catalog=AsyncMock(return_value=catalog)),
        application_api=SimpleNamespace(_operations={}),
        grants=grants,
        owner=owner,
    )


async def test_direct_turn_preserves_callback_retrieval_and_directory_identity(host):
    action = dict(
        ACTION,
        sandbox_scope='experiment:1',
        requested_tools=[*ACTION['requested_tools'], 'remember'],
        requested_tool_sources={'remember': 'example/Notes'},
        memory_scope='research:papers-2026',
        retrieval_query='goal',
    )
    resolve = delegation.resolve_delegation
    binding, event, adapter = await resolve(host, EXECUTION, 'one', action, 'eba_1')
    assert binding.resource_policy.allowed_tool_sources == {
        'read': {'source': 'builtin', 'source_id': None},
        'comment': {'source': 'plugin', 'source_id': 'example/Research'},
        'remember': {'source': 'plugin', 'source_id': 'example/Notes'},
    }
    assert not binding.delivery_policy.enable_reply and not binding.state_policy.enable_state
    query = build_execution_query(event, [], EXECUTION)
    turn = {}
    notes = SimpleNamespace(
        plugin_author='example',
        plugin_name='Notes',
        enabled=True,
        tombstoned_at=None,
        workspace_uuid='workspace',
        permission_declaration={'scheduled_tools': ['remember']},
        permission_grants={},
    )
    tool = dict(tool_name='remember', operations=['call'], source='plugin', source_id='example/Notes')
    resources = {'tools': [tool]}
    await prepare_run_context(host, EXECUTION, binding, event, query, resources, adapter, turn=turn, settings=[notes])
    assert turn['scheduled_task']['instruction_author'] == 'agent' and turn['scheduled_task']['task_mode'] == 'internal'
    assert turn['query_text'] == 'goal'
    assert query._delegated_tool_context['example/Notes', 'remember']['project_scope_id'].startswith('project-')
    assert query.session.host_trigger == 'schedule' and query.session.scheduled_agent_id == 'worker'
    assert query.session.schedule_task_uuid == query.session.schedule_run_uuid == 'eba_1'

    shared = delegation.reusable_delegation_scope
    assert shared(adapter, EXECUTION, 'eba_1', event, None)
    assert not shared(adapter, EXECUTION, 'eba_1', event, SimpleNamespace(ids={'input'}))
    assert not shared(adapter, replace(EXECUTION, workspace_uuid='different'), 'eba_1', event, None)
    assert not shared(adapter, replace(EXECUTION, trigger_principal=None), 'eba_1', event, None)
    host.tool_mgr.get_resolved_tool_catalog.return_value.reverse()
    rebound, _, next_turn = await resolve(host, EXECUTION, 'one', action, 'eba_2')
    assert rebound == binding
    with pytest.raises(PermissionError):
        await resolve(host, EXECUTION, 'two', action, 'eba_3')
    _, _, other = await resolve(host, replace(EXECUTION, trigger_principal=None), 'two', action, 'eba_3')
    assert next_turn['_sandbox_scope'] == adapter['_sandbox_scope'] != other['_sandbox_scope']
    host.grants['workspace_operations'].append('schedule.create')
    previous = await schedule_executor.resolve_schedule_plugin(host, adapter['_isolated_schedule'], 'experiment:1')
    assert previous.sandbox_scope == adapter['_sandbox_scope']
    host.grants['delegated_tools'].clear()
    rebound, _, _ = await resolve(host, EXECUTION, 'one', action, 'eba_1')
    assert 'remember' not in rebound.resource_policy.allowed_tool_names


async def test_file_assignment_uses_only_its_own_run_workspace(host):
    action = dict(ACTION, artifact_ids=['art_' + 'b' * 32])
    resolve = delegation.resolve_delegation
    with pytest.raises(ValueError):
        await resolve(host, EXECUTION, 'one', dict(action, sandbox_scope='experiment:1'), 'eba_1')
    binding, event, adapter = await resolve(host, EXECUTION, 'one', action, 'eba_1')
    assert adapter['_sandbox_scope'] is None
    assert 'read' in binding.resource_policy.allowed_tool_names
    query = build_execution_query(event, [], EXECUTION)
    run = RunContext.start(query, None, EXECUTION)
    reusable = delegation.reusable_delegation_scope(adapter, EXECUTION, 'eba_1', event, None)
    run.activate('eba_1', private_workspace=not reusable)
    assert run.box is None
    box = run.ensure_box()
    assert run.ensure_box() is box
    assert box.shared == SharedSandbox.for_run('workspace', 'eba_1')
    assert box.shared.scope != SharedSandbox.for_run('workspace', 'eba_2').scope
    host.grants['capabilities'].clear()
    binding, _, _ = await resolve(host, EXECUTION, 'one', action, 'eba_1')
    assert 'read' not in binding.resource_policy.allowed_tool_names


async def test_delegation_rechecks_target_and_installation_authority(host):
    async def submit(**extra):
        await delegation.resolve_delegation(host, EXECUTION, 'one', {**ACTION, **extra}, 'eba_1')

    for change in (
        {'sandbox_group': 'native'},
        {'conversation_mode': 'target_session'},
        {
            'response_delivery': {
                'mode': 'bot_target',
                'bot_uuid': 'b',
                'target': {'target_type': 'group', 'target_id': 'g'},
            }
        },
        {'workspace_uuid': 'other'},
        {'runner_id': 'foreign'},
    ):
        with pytest.raises(ValueError):
            await submit(**change)
    host.agent_service.get_agent.return_value = {'kind': 'pipeline'}
    with pytest.raises(ValueError, match='Agent unavailable'):
        await submit()
    host.grants['capabilities'].clear()
    with pytest.raises(PermissionError):
        await submit(sandbox_scope='experiment:1')
    host.owner.enabled = False
    with pytest.raises(PermissionError):
        await submit()
    host.owner.enabled = True
    host.grants['workspace_operations'].remove('agent.delegation.receipt')
    with pytest.raises(PermissionError):
        await submit()


@pytest.mark.parametrize(
    'trailing, terminal, expected',
    [(0, None, 'ready'), (1, None, 'ready'), (17, None, 'ready'), (2, 'revised', 'revised'), (1, '', '')],
)
async def test_delegation_receipt_selects_the_last_assistant_message(ledger, trailing, terminal, expected):  # noqa: F811
    owner = ['plugin', 'team']
    workspace, run_id = TARGET['workspace_id'], TARGET['run_id']
    await accept(ledger, payload={'owner': owner, 'fingerprint': 'assignment'})
    claim = await ledger.claim_handoff(workspace_id=workspace)
    await ledger.create_run(**TARGET, handoff_token=claim['claim_token'])

    # The SDK permits a separate run completion after several completed messages.
    events = [
        RunnerResult.message_completed(run_id, Message(role='assistant', content=text)) for text in ('draft', 'ready')
    ]
    for index in range(trailing):
        tool = Message(role='tool', tool_call_id=str(index), content='stored')
        events.append(RunnerResult.message_completed(run_id, tool))
    final = Message(role='assistant', content=terminal) if terminal is not None else None
    events.append(RunnerResult.run_completed(run_id, message=final))
    for sequence, event in enumerate(events, start=1):
        await ledger.append_event(run_id=run_id, sequence=sequence, event_type=event.type.value, data=event.data)
    await ledger.finalize_run(run_id=run_id, status='completed')

    receipt = await ledger.delegation_receipt(workspace, run_id, owner, can_read_files=False)
    assert receipt['status'] == 'completed'
    assert receipt['result_summary'] == expected
