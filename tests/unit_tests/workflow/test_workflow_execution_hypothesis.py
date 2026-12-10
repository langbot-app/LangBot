"""Properties of the graph walker and its persisted terminal state."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sqlalchemy as sa
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.api.http.service.workflow_run import run_workflow
from langbot.pkg.api.http.service.workflow_tables import WorkflowTableService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.workflow import (
    Workflow,
    WorkflowExecution,
    WorkflowExecutionStep,
    WorkflowTable,
    WorkflowTableRow,
)
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workflow import flow
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.memory import RunMemory
from langbot.pkg.workspace.errors import WorkspaceNotFoundError

from .test_loops_tables import loop_graph, node, run
from .test_service import request_context


def branches(choices):
    nodes = [node('start', 'start')]
    edges = []
    tails = [('start', None)]
    expected = ['start']
    for index, choice in enumerate(choices):
        ident, marked = f'test{index}', f'mark{index}'
        rule = {'left': choice, 'op': 'is_true'}
        nodes.extend(
            [
                node(ident, 'condition', cases=[{'id': 'yes', 'rules': [rule]}]),
                node(marked, 'transform', mode='upper', input='ok'),
            ]
        )
        edges.extend({'from': parent, 'to': ident, 'branch': branch} for parent, branch in tails)
        edges.append({'from': ident, 'to': marked, 'branch': 'yes'})
        tails = [(ident, 'else'), (marked, None)]
        expected.append(ident)
        if choice:
            expected.append(marked)
    return {'nodes': nodes, 'edges': edges}, expected


@given(st.lists(st.booleans(), min_size=1, max_size=32))
@example([True, False] * 16)
async def test_branch_trace(choices):
    graph, expected = branches(choices)
    steps, error = await run(graph)
    assert error is None
    assert [step['node_id'] for step in steps] == expected


@given(st.lists(st.booleans(), min_size=1, max_size=16), st.data())
async def test_invalid_edge_stops_before_first_step(choices, data):
    graph, _ = branches(choices)
    source = graph['nodes'][-1]['id']
    fault = data.draw(st.sampled_from(['cycle', 'self', 'dangling', 'missing']))
    edge = {'from': source}
    if fault == 'cycle':
        edge['to'] = data.draw(st.sampled_from([n['id'] for n in graph['nodes'][1:-1]]))
    elif fault == 'self':
        edge['to'] = source
    elif fault == 'dangling':
        edge['to'] = 'absent'
    graph['edges'].append(edge)
    code = 'cycle' if fault in ('cycle', 'self') else 'invalid_graph'
    assert code in {issue['code'] for issue in validate(graph) if issue['severity'] == 'error'}
    steps, error = await run(graph)
    assert steps == [] and code in error


@given(st.from_regex('[a-z]{1,12}', fullmatch=True), st.sampled_from(['syntax', 'key', 'literal']))
async def test_interpolation_validation_and_single_pass(key, kind):
    graph = loop_graph([])
    config = graph['nodes'][-1]['config']['items'][0]
    if kind == 'literal':
        config['value'] = '{{ trigger.text }}'
        literal = '{{ trigger.' + key + ' }}'
        store = RunMemory(None, 'workspace', 'workflow', 'manual', 'user', None)
        steps, error = await flow.execute_flow(
            graph,
            {'text': literal},
            ap=None,
            runtime=None,
            memory=store.values,
            save_memory=store.write,
            history=[],
            models=None,
            targets=None,
        )
        assert error is None and steps[-1]['outputs']['total'] == literal
    else:
        config['value'] = '{{ ' + key if kind == 'syntax' else '{{ trigger.missing_' + key + ' }}'
        steps, error = await run(graph)
        assert steps == []
        assert ('template_invalid' if kind == 'syntax' else 'ref_unknown_key') in error


@given(st.integers(0, 35), st.integers(1, 30), st.integers(-1, 1))
@example(501, 501, 0)
@scaled_settings(deadline=None)
async def test_iteration_and_step_budget(count, limit, delta):
    graph = loop_graph(count)
    graph['nodes'][1]['config']['limit'] = limit
    iterations = min(count, limit, 500)
    trace = ['start', 'loop', *(['double'] * iterations), 'after']
    cap = len(trace) + delta
    with patch.object(flow, 'MAX_STEPS', cap):
        steps, error = await run(graph)
    assert [s['node_id'] for s in steps] == trace[:cap]
    assert [s['seq'] for s in steps] == list(range(1, len(steps) + 1))
    assert error == (f'Workflow ran more than {cap} steps' if cap < len(trace) else None)


@given(st.booleans(), st.integers(1, 8))
@scaled_settings(max_examples=12, deadline=None)
async def test_cancellation_and_sibling_failure_are_workspace_scoped(cancel_first, depth):
    graph, _ = branches([True] * depth)
    graph['nodes'][-1]['config'] = {'mode': 'number', 'input': '{{ trigger.text }}'}
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    app = SimpleNamespace(persistence_mgr=manager)
    app.workflow_service = WorkflowService(app)
    tasks = []
    entered = [asyncio.Event(), asyncio.Event()]
    release = asyncio.Event()
    original = flow.run_step

    async def gated(kind, inputs, message, **kwargs):
        if kwargs['step_id'] == graph['nodes'][-1]['id']:
            entered[int(message['text'] == 'bad')].set()
            await release.wait()
        return await original(kind, inputs, message, **kwargs)

    try:
        async with engine.begin() as conn:
            tables = [Workflow, WorkflowExecution, WorkflowExecutionStep, WorkspaceMetadata]
            await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[t.__table__ for t in tables]))
            for index in range(2):
                await conn.execute(
                    sa.insert(Workflow).values(uuid=f'w{index}', workspace_uuid=f's{index}', name='wf', graph=graph)
                )
        already_running = asyncio.all_tasks()
        with patch.object(flow, 'run_step', gated):
            for index, value in enumerate(('42', 'bad')):
                tasks.append(asyncio.create_task(run_workflow(app, request_context(f's{index}'), f'w{index}', value)))
                await asyncio.wait_for(entered[index].wait(), 3)
            victim = int(not cancel_first)
            tasks[victim].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[victim]
            release.set()
            result = await tasks[1 - victim]
        assert asyncio.all_tasks() <= already_running
        assert result['status'] == ('failed' if cancel_first else 'completed')
        if cancel_first:
            assert 'not a number' in result['error']
        async with engine.connect() as conn:
            rows = (
                (await conn.execute(sa.select(WorkflowExecution).order_by(WorkflowExecution.workspace_uuid)))
                .mappings()
                .all()
            )
        assert len(rows) == 2
        assert all(row['finished_at'] for row in rows)
        assert rows[victim]['status'] == 'failed' and 'cancel' in rows[victim]['error'].lower()
        assert rows[1 - victim]['status'] == result['status']
        for index, row in enumerate(rows):
            assert (
                await app.workflow_service.get_execution(request_context(f's{1 - index}'), f'w{index}', row['uuid'])
                is None
            )
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await engine.dispose()


@given(st.integers(-10, 0), st.booleans())
async def test_nonpositive_retry_budget_still_attempts_step(retry, keep_going):
    graph = {
        'nodes': [
            node('start', 'start'),
            node('lookup', 'history', retry=retry, on_error='continue' if keep_going else 'stop'),
            node('end', 'transform', mode='upper', input='done'),
        ],
        'edges': [{'from': 'start', 'to': 'lookup'}, {'from': 'lookup', 'to': 'end'}],
    }
    attempts = []

    def sample(step, _inputs):
        if step['id'] == 'lookup':
            attempts.append(step['id'])
            raise ValueError('history unavailable')

    steps, error = await flow.execute_flow(
        graph,
        {},
        ap=None,
        runtime=None,
        memory={},
        save_memory=None,
        history=[],
        models=None,
        targets=None,
        sample=sample,
    )
    assert attempts == ['lookup']
    assert steps[1]['status'] == 'failed' and steps[1]['error'] == 'history unavailable'
    assert [step['node_id'] for step in steps] == (['start', 'lookup', 'end'] if keep_going else ['start', 'lookup'])
    assert error == (None if keep_going else 'lookup: history unavailable')


@given(
    st.lists(
        st.tuples(st.booleans(), st.sampled_from(['insert', 'update', 'delete']), st.integers(-99, 99)),
        min_size=1,
        max_size=8,
    )
)
@scaled_settings(max_examples=12, deadline=None)
async def test_persisted_table_steps_respect_workspace_and_simulation(actions):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    tables = WorkflowTableService(SimpleNamespace(persistence_mgr=manager))
    try:
        async with engine.begin() as conn:
            models = [WorkflowTable, WorkflowTableRow, WorkspaceMetadata]
            await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[t.__table__ for t in models]))
        table = (await tables.create_table('owner', 'Scores', [{'key': 'score', 'type': 'number'}]))['uuid']
        expected = {}
        for simulate, action, score in actions:
            config = {
                'table': table,
                'action': action,
                'values': {'score': score},
                'row_id': next(iter(expected), 'absent'),
            }
            with pytest.raises(WorkspaceNotFoundError):
                await tables.step('other', config, simulate=simulate)
            if not simulate and action != 'insert' and not expected:
                with pytest.raises(WorkspaceNotFoundError):
                    await tables.step('owner', config)
            else:
                result = await tables.step('owner', config, simulate=simulate)
                if not simulate:
                    if action == 'delete':
                        del expected[config['row_id']]
                    else:
                        expected[result['id']] = score
            page = await tables.step('owner', {'table': table, 'action': 'find'})
            assert {row['id']: row['score'] for row in page['rows']} == expected
    finally:
        await engine.dispose()
