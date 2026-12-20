"""Workflow and assistant telemetry: what is counted, and that nothing of the user's is in it (LANG-811)."""

from __future__ import annotations

import datetime
import json
import logging
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.context import ExecutionContext, PrincipalContext, PrincipalType
from langbot.pkg.api.http.service import assistant_usage, workflow_usage
from langbot.pkg.api.http.service import workflow as workflow_module
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.telemetry import resources, usage
from langbot.pkg.workflow.entities import MessageContext

from tests.unit_tests.api.test_management_assistant import context as assistant_context

from test_pipeline_lane import build_counters, stop_counters


@pytest.fixture(autouse=True)
def reset_usage():
    usage._workspaces.clear()
    yield
    usage._workspaces.clear()


def counted(workspace='ws'):
    batch = usage.take_batch(workspace)
    return {(metric, *dims.values()): count for metric, dims, count in (batch or {'c': []})['c']}


@pytest.fixture
async def service(tmp_path, monkeypatch):
    counters, ap = build_counters()
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "run.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    ap.persistence_mgr = PersistenceManager(SimpleNamespace())
    ap.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    ap.logger = logging.getLogger(__name__)
    ap.instance_config = SimpleNamespace(data={})
    service = workflow_module.WorkflowService(ap)

    async def nothing(*_):
        return []

    async def language(*_):
        return 'en_US'

    monkeypatch.setattr(service, 'validate_graph', nothing)
    monkeypatch.setattr(service, '_reconcile_schedules', nothing)
    monkeypatch.setattr(workflow_module, 'get_workspace_language', language)
    yield service, ap, counters
    await stop_counters(counters)
    await engine.dispose()


def graph(*steps):
    nodes = [{'id': 's', 'type': 'start', 'name': 'SECRET start', 'config': {'type': 'message'}}]
    nodes += [
        {'id': f'SECRET{i}', 'type': kind, 'name': 'SECRET step', 'config': config}
        for i, (kind, config) in enumerate(steps)
    ]
    return {
        'nodes': nodes,
        'edges': [{'from': a['id'], 'to': b['id'], 'branch': None} for a, b in zip(nodes, nodes[1:])],
    }


STEPS = (
    ('random', {'mode': 'pick', 'items': ['SECRET']}),
    ('transform', {'mode': 'number', 'input': 'SECRET not a number'}),
)


async def execute(service, workflow_uuid, trigger='message'):
    context = ExecutionContext(
        instance_uuid='instance-1',
        workspace_uuid='ws',
        placement_generation=1,
        trigger_principal=PrincipalContext(PrincipalType.SYSTEM),
    )
    return await service.execute_workflow(
        context,
        workflow_uuid,
        trigger_type=trigger,
        message_context=MessageContext(message_id='', message_content='SECRET', sender_id='SECRET', platform='x'),
        session_id='SECRET',
    )


@pytest.mark.asyncio
@pytest.mark.parametrize('elapsed, bucket', [(0.5, '<1s'), (1.0, '<10s')])
async def test_a_failed_run_reports_its_steps_but_none_of_its_content(service, monkeypatch, elapsed, bucket):
    service, ap, counters = service
    workflow_uuid = await service.create_workflow('ws', {'name': 'SECRET', 'graph': graph(*STEPS)})
    usage._workspaces.clear()
    # Control only the workflow timer, leaving the event loop's monotonic clock untouched.
    ticks = iter((100.0, 100.0 + elapsed))
    monkeypatch.setattr(workflow_module, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(Exception, match='SECRET'):
        await execute(service, workflow_uuid)
    counts = counted()
    assert counts[('workflow.run', 'message', 'failed')] == 1
    assert counts[('workflow.size', '<=3', bucket)] == 1
    assert counts[('workflow.step', 'random', 'ok')] == 1
    assert counts[('workflow.step', 'transform', 'failed')] == 1
    assert counts[('workflow.step.detail', 'start', 'message', 'ok')] == 1
    assert counts[('workflow.step.error', 'transform', 'ValueError')] == 1
    assert 'SECRET' not in str(counts)

    [chain] = [record for record in counters.records if record['event_type'] == 'execution_chain']
    [run] = chain['resources']['workflow']['runs']
    assert (run['trigger'], run['step_count'], run['nodes']) == (
        'message',
        3,
        {'start': 1, 'random': 1, 'transform': 1},
    )
    assert [(step['type'], step['outcome'], step.get('err')) for step in run['steps']] == [
        ('start', 'ok', None),
        ('random', 'ok', None),
        ('transform', 'failed', 'ValueError'),
    ]
    assert 'SECRET' not in json.dumps(chain['resources'])


@pytest.mark.asyncio
async def test_test_runs_count_apart(service):
    service, ap, counters = service
    workflow_uuid = await service.create_workflow('ws', {'name': 'x', 'graph': graph()})
    usage._workspaces.clear()
    await execute(service, workflow_uuid, trigger='test')
    assert counted() == {('workflow.test', 'ok'): 1}


@pytest.mark.asyncio
async def test_saving_reports_who_changed_which_step_types(service):
    service, ap, counters = service
    person = assistant_context()
    workflow_uuid = await service.create_workflow(person, {'name': 'SECRET', 'graph': graph(*STEPS)})
    assert counted('workspace-a') == {
        ('workflow.save', 'create', 'webui'): 1,
        ('workflow.design', 'start', 'added', 'webui'): 1,
        ('workflow.design', 'random', 'added', 'webui'): 1,
        ('workflow.design', 'transform', 'added', 'webui'): 1,
    }
    usage._workspaces.clear()

    token = usage.actor.set('assistant')
    try:
        await service.update_workflow(person, workflow_uuid, {'graph': graph(STEPS[0], STEPS[0])})
    finally:
        usage.actor.reset(token)
    assert counted('workspace-a') == {
        ('workflow.save', 'update', 'assistant'): 1,
        ('workflow.design', 'random', 'added', 'assistant'): 1,
        ('workflow.design', 'transform', 'removed', 'assistant'): 1,
    }
    usage._workspaces.clear()

    # A legacy on/off field is ignored and saves nothing.
    await service.update_workflow(person, workflow_uuid, {'is_enabled': False})
    await service.copy_workflow(person, workflow_uuid)
    await service.delete_workflow(person, workflow_uuid)
    saves = {key[1:]: count for key, count in counted('workspace-a').items() if key[0] == 'workflow.save'}
    assert saves == {('copy', 'webui'): 1, ('delete', 'webui'): 1}


def test_step_details_are_known_codes_only():
    detail = workflow_usage.step_detail
    assert detail('operation', {'operation': 'bot.list'}) == 'bot.list'
    assert detail('platform', {'action': 'platform_send_message'}) == 'platform_send_message'
    assert detail('tool', {'source': 'mcp', 'tool': 'SECRET'}) == 'mcp'
    assert detail('operation', {'operation': 'SECRET'}) == 'other'
    assert detail('platform', {'action': ['SECRET']}) == detail('table', None) == 'other'
    assert detail('llm', {'prompt': 'SECRET'}) == ''


def test_chain_steps_are_bounded():
    step = {'type': 'http', 'detail': '', 'outcome': 'ok', 'ms': 1, 'err': ''}
    with resources.collected():
        for _ in range(20):
            resources.note_workflow_run(trigger='workflow', steps=[step] * 1000)
        found = resources.snapshot()['workflow']
    assert found['run_count'] == 20 and len(found['runs']) == resources.MAX_WORKFLOW_RUNS
    assert sum(len(run['steps']) for run in found['runs']) == resources.MAX_WORKFLOW_STEPS
    assert all(run['nodes'] == {'http': 1000} for run in found['runs'])


def turn_row(**changes):
    now = datetime.datetime(2026, 12, 3)
    return {
        'kind': 'approval',
        'status': 'ready',
        'error': None,
        'started_at': now,
        'ended_at': now + datetime.timedelta(seconds=20),
        'input_tokens': 2_500_001,
        'output_tokens': 10,
        'steps': [],
        'messages': [],
        **changes,
    }


@pytest.mark.parametrize('verb', ['save', 'restore', 'edit'])
def test_assistant_document_output_is_an_update(verb):
    arguments = {'operation_id': f'knowledge.document.{verb}', 'arguments': {'markdown': 'SECRET'}}
    assert assistant_usage.output_of('workspace_call', arguments, {}) == ('knowledge.document', 'update', 1)


def test_assistant_turn_counts_tools_operations_and_outputs():
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    calls = [
        ('save_workflow', {'name': 'SECRET', 'workflow_uuid': 'SECRET'}, {'uuid': 'SECRET'}, 'ok'),
        ('export_files', {'paths': ['SECRET']}, {'files': [{'name': 'SECRET'}, {'name': 'SECRET'}]}, 'ok'),
        ('workspace_call', {'operation_id': 'bot.create', 'arguments': {'n': 'SECRET'}}, {'ok': True}, 'ok'),
        ('workspace_call', {'operation_id': 'workflow.table.create'}, {'status': 'denied'}, 'denied'),
        ('workspace_call', {'operation_id': 'bot.list'}, {'ok': True}, 'ok'),
        ('workspace_call', {'operation_id': 'SECRET.create'}, {'error': 'SECRET'}, 'error'),
        ('SECRET_tool', {}, {'error': 'SECRET'}, 'error'),
        ('assistant_skill_read', {'name': 'SECRET'}, {'content': 'SECRET'}, 'ok'),
    ]
    conversation = {
        'messages': [
            {
                'role': 'assistant',
                'tool_calls': [
                    {'id': str(i), 'function': {'name': name, 'arguments': json.dumps(arguments)}}
                    for i, (name, arguments, _, _) in enumerate(calls)
                ],
            }
        ]
    }
    row = turn_row(
        steps=[
            {'type': 'model', 'model': 'SECRET', 'status': 'success', 'error': None},
            {'type': 'model', 'model': 'SECRET', 'status': 'error', 'error': 'quota_exceeded'},
            {'type': 'model', 'model': 'SECRET', 'status': 'error', 'error': 'cancelled'},
            *(
                {'type': 'tool', 'call_id': str(i), 'name': name, 'status': status}
                for i, (name, _, _, status) in enumerate(calls)
            ),
        ],
        messages=[
            {'role': 'tool', 'tool_call_id': str(i), 'content': json.dumps(result)}
            for i, (_, _, result, _) in enumerate(calls)
        ],
    )
    context = SimpleNamespace(workspace_uuid='ws')
    assistant_usage.assistant_turn(ap, context, row, conversation, stopped=False, official=True)
    counts = counted()
    assert 'SECRET' not in str(counts)
    assert counts == {
        # Why the two failed calls failed, as codes only (LANG-871).
        ('assistant.failure', 'workspace_call', 'other', 'failed'): 1,
        ('assistant.failure', 'other', 'none', 'failed'): 1,
        ('assistant.turn', 'approval', 'ready', 'ok', ''): 1,
        ('assistant.size', '<=5', '<=20', '<60s'): 1,
        ('assistant.ktokens', 'input'): 2501,
        ('assistant.ktokens', 'output'): 1,
        ('assistant.model', 'official', 'ok', ''): 1,
        ('assistant.model', 'official', 'failed', 'quota_exceeded'): 1,
        ('assistant.model', 'official', 'cancelled', ''): 1,
        ('assistant.tool', 'save_workflow', 'ok'): 1,
        ('assistant.tool', 'export_files', 'ok'): 1,
        ('assistant.tool', 'workspace_call', 'ok'): 2,
        ('assistant.tool', 'workspace_call', 'denied'): 1,
        ('assistant.tool', 'workspace_call', 'failed'): 1,
        ('assistant.tool', 'other', 'failed'): 1,
        ('assistant.tool', 'assistant_skill_read', 'ok'): 1,
        ('assistant.operation', 'bot.create', 'ok'): 1,
        ('assistant.operation', 'workflow.table.create', 'denied'): 1,
        ('assistant.operation', 'bot.list', 'ok'): 1,
        ('assistant.operation', 'other', 'failed'): 1,
        ('assistant.skill', 'other'): 1,
        ('assistant.output', 'workflow', 'update'): 1,
        ('assistant.output', 'artifact', 'create'): 2,
        ('assistant.output', 'bot', 'create'): 1,
    }


@pytest.mark.parametrize(
    'status,error,stopped,expected',
    [
        ('approval', None, False, ('approval', 'ok', '')),
        ('paused', 'round_limit', False, ('paused', 'failed', 'round_limit')),
        ('failed', 'result_unknown', True, ('stopped', 'cancelled', '')),
        ('failed', 'free text: SECRET', False, ('failed', 'failed', 'other')),
    ],
)
def test_assistant_turn_outcomes(status, error, stopped, expected):
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    row = turn_row(kind='message', status=status, error=error)
    context = SimpleNamespace(workspace_uuid='ws')
    assistant_usage.assistant_turn(ap, context, row, {'messages': []}, stopped=stopped, official=False)
    assert ('assistant.turn', 'message', *expected) in counted()


def test_nothing_is_counted_with_telemetry_off():
    ap = SimpleNamespace(instance_config=SimpleNamespace(data={'space': {'disable_telemetry': True}}))
    context = SimpleNamespace(workspace_uuid='ws')
    assistant_usage.assistant_turn(ap, context, turn_row(), {'messages': []}, stopped=False, official=False)
    workflow_usage.workflow_saved(ap, context, 'ws', 'create', None, graph(*STEPS))
    assert counted() == {}
