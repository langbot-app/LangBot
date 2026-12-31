"""Loop, delay and data-table steps, data tables and workflow version history."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.workflow_tables import TableError, WorkflowTableService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.workflow import WorkflowTable, WorkflowTableRow
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workflow.flow import execute_flow
from langbot.pkg.workflow.graph import validate
from langbot.pkg.workflow.steps import loop_items
from langbot.pkg.workflow.memory import RunMemory
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


def node(ident, kind, **config):
    if kind == 'start':
        config = config or {'type': 'message'}
    return dict(id=ident, name=ident, type=kind, config=config)


async def run(graph, runtime=None, ap=None):
    store = RunMemory(None, 'workspace', 'workflow', 'qq', 'user', None)
    return await execute_flow(
        graph,
        {'text': 'hi'},
        ap=ap,
        runtime=runtime or SimpleNamespace(simulate=True),
        memory=store.values,
        save_memory=store.write,
        history=[],
        models=set(),
        targets=None,
    )


def loop_graph(items, body_end=True):
    nodes = [
        node('start', 'start'),
        node('loop', 'loop', items=items),
        node('double', 'transform', mode='calc', input='{{ loop.item }}', op='multiply', by=2),
        node('after', 'set', items=[{'key': 'total', 'value': '{{ loop.count }}'}]),
    ]
    edges = [
        {'from': 'start', 'to': 'loop'},
        {'from': 'loop', 'to': 'double', 'branch': 'each'},
        {'from': 'loop', 'to': 'after', 'branch': 'else'},
    ]
    return {'nodes': nodes, 'edges': edges}


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ([1, 2], [1, 2]),
        ('a\n\nb', ['a', 'b']),
        ('["x", "y"]', ['x', 'y']),
        ('3', [1, 2, 3]),
        (2, [1, 2]),
        ({'k': 'v'}, [{'key': 'k', 'value': 'v'}]),
    ],
)
def test_loop_items(value, expected):
    assert loop_items(value) == expected


def test_loop_items_limit_and_errors():
    assert loop_items(list(range(1000)), 3) == [0, 1, 2]
    assert len(loop_items(10_000)) == 100
    for bad in (None, True, -1, 1.5):
        with pytest.raises(ValueError):
            loop_items(bad)


def test_loop_and_delay_validation():
    graph = loop_graph('{{ trigger.text }}')
    assert [i for i in validate(graph) if i['severity'] == 'error'] == []
    graph['edges'].append({'from': 'loop', 'to': 'after', 'branch': 'other'})
    assert 'branch_unknown' in {i['code'] for i in validate(graph)}

    def delay(**config):
        graph = {
            'nodes': [node('start', 'start'), node('wait', 'delay', **config)],
            'edges': [{'from': 'start', 'to': 'wait'}],
        }
        return {i['code'] for i in validate(graph) if i['severity'] == 'error'}

    assert delay(amount=5, unit='minutes') == set()
    assert delay(amount=25, unit='hours') == {'out_of_range'}
    assert delay(amount=5, unit='days') == {'unsupported_type'}
    assert delay(unit='hours') == {'required_missing'}

    table = {
        'nodes': [node('start', 'start'), node('t', 'table', table='x', action='delete')],
        'edges': [{'from': 'start', 'to': 't'}],
    }
    assert 'required_missing' in {i['code'] for i in validate(table)}


@pytest.mark.asyncio
async def test_loop_runs_each_item_then_else():
    steps, error = await run(loop_graph([1, 2, 3]))
    assert error is None
    assert [step['node_id'] for step in steps] == ['start', 'loop', 'double', 'double', 'double', 'after']
    assert [step['outputs']['value'] for step in steps if step['node_id'] == 'double'] == [2, 4, 6]
    assert [step['inputs']['input'] for step in steps if step['node_id'] == 'double'] == [1, 2, 3]
    assert steps[-1]['inputs']['items'][0]['value'] == 3


@pytest.mark.asyncio
async def test_empty_loop_goes_straight_to_else_and_results_are_collected():
    steps, error = await run(loop_graph([]))
    assert error is None
    assert [step['node_id'] for step in steps] == ['start', 'loop', 'after']
    assert steps[1]['branch'] == 'else'

    graph = loop_graph(['a', 'b'])
    graph['nodes'][2] = node('double', 'transform', mode='upper', input='{{ loop.item }}')
    graph['nodes'][3] = node('after', 'set', items=[{'key': 'all', 'value': '{{ loop.results }}'}])
    steps, error = await run(graph)
    assert error is None
    assert [item['value'] for item in steps[-1]['inputs']['items'][0]['value']] == ['A', 'B']


@pytest.mark.asyncio
async def test_nested_loops_and_step_cap():
    graph = {
        'nodes': [
            node('start', 'start'),
            node('outer', 'loop', items=2),
            node('inner', 'loop', items=3),
            node('mark', 'set', items=[{'key': 'x', 'value': '{{ outer.item }}-{{ inner.item }}'}]),
        ],
        'edges': [
            {'from': 'start', 'to': 'outer'},
            {'from': 'outer', 'to': 'inner', 'branch': 'each'},
            {'from': 'inner', 'to': 'mark', 'branch': 'each'},
        ],
    }
    steps, error = await run(graph)
    assert error is None
    assert [step['inputs']['items'][0]['value'] for step in steps if step['node_id'] == 'mark'] == [
        '1-1',
        '1-2',
        '1-3',
        '2-1',
        '2-2',
        '2-3',
    ]
    graph['nodes'][1]['config'] = {'items': 500, 'limit': 500}
    graph['nodes'][2]['config'] = {'items': 500, 'limit': 500}
    # The short run above checks both loop variables. Use a literal here so
    # the template deadline cannot interrupt the independent step limit.
    graph['nodes'][3] = node('mark', 'set', items=[{'key': 'x', 'value': 'mark'}])
    steps, error = await run(graph)
    assert error == 'Workflow ran more than 1000 steps'
    assert len(steps) == 1000 and steps[-1]['seq'] == 1000


def alternating_branch_graph(*, nested):
    loop = 'inner' if nested else 'loop'
    graph = {
        'nodes': [
            node('start', 'start'),
            node('seed', 'transform', mode='upper', input='seed'),
            node(loop, 'loop', items='{{ outer.item }}' if nested else ['a', 'b', 'a']),
            node(
                'cond',
                'condition',
                cases=[{'id': 'a', 'rules': [{'left': '{{ ' + loop + '.item }}', 'op': 'equals', 'right': 'a'}]}],
            ),
            node('left', 'transform', mode='upper', input='{{ ' + loop + '.item }}'),
            node('remember', 'remember', scope='run', items=[{'key': 'last_a', 'value': '{{ left.value }}'}]),
            node('right', 'transform', mode='upper', input='{{ ' + loop + '.item }}'),
            node(
                'join',
                'transform',
                mode='upper',
                input=('{{ outer_mark.value }}|' if nested else '{{ seed.value }}|')
                + 'A={{ left.value }}|B={{ right.value }}|MEM={{ memory.run.last_a }}',
            ),
            node(
                'after',
                'set',
                items=[
                    {'key': 'all', 'value': '{{ ' + ('outer' if nested else loop) + '.results }}'},
                ],
            ),
        ],
        'edges': [
            {'from': 'start', 'to': 'seed'},
            {'from': loop, 'to': 'cond', 'branch': 'each'},
            {'from': 'cond', 'to': 'left', 'branch': 'a'},
            {'from': 'left', 'to': 'remember'},
            {'from': 'remember', 'to': 'join'},
            {'from': 'cond', 'to': 'right', 'branch': 'else'},
            {'from': 'right', 'to': 'join'},
        ],
    }
    if nested:
        graph['nodes'].extend(
            [
                node('outer', 'loop', items=[['a', 'b', 'a'], [], ['b', 'a']]),
                node('outer_mark', 'transform', mode='upper', input='outer-{{ outer.index }}'),
                node(
                    'after_inner',
                    'set',
                    items=[
                        {'key': 'outer_value', 'value': '{{ outer_mark.value }}:{{ inner.count }}'},
                        {'key': 'inner_collected', 'value': '{{ inner.results }}'},
                    ],
                ),
            ]
        )
        graph['edges'].extend(
            [
                {'from': 'seed', 'to': 'outer'},
                {'from': 'outer', 'to': 'outer_mark', 'branch': 'each'},
                {'from': 'outer_mark', 'to': loop},
                {'from': loop, 'to': 'after_inner', 'branch': 'else'},
                {'from': 'outer', 'to': 'after', 'branch': 'else'},
            ]
        )
    else:
        graph['edges'].extend(
            [
                {'from': 'seed', 'to': loop},
                {'from': loop, 'to': 'after', 'branch': 'else'},
            ]
        )
    return graph


@pytest.mark.asyncio
async def test_loop_branch_outputs_are_current_iteration_only():
    steps, error = await run(alternating_branch_graph(nested=False))
    assert error is None
    expected = ['SEED|A=A|B=|MEM=A', 'SEED|A=|B=B|MEM=A', 'SEED|A=A|B=|MEM=A']
    assert [step['outputs']['value'] for step in steps if step['node_id'] == 'join'] == expected
    after = steps[-1]['inputs']['items']
    assert [item['value'] for item in after[0]['value']] == expected


@pytest.mark.asyncio
async def test_nested_loop_branch_outputs_preserve_parent_and_explicit_memory():
    steps, error = await run(alternating_branch_graph(nested=True))
    assert error is None
    assert [step['outputs']['value'] for step in steps if step['node_id'] == 'join'] == [
        'OUTER-0|A=A|B=|MEM=A',
        'OUTER-0|A=|B=B|MEM=A',
        'OUTER-0|A=A|B=|MEM=A',
        'OUTER-2|A=|B=B|MEM=A',
        'OUTER-2|A=A|B=|MEM=A',
    ]
    expected = ['OUTER-0:3', 'OUTER-1:0', 'OUTER-2:2']
    inner = [step for step in steps if step['node_id'] == 'after_inner']
    assert [step['inputs']['items'][0]['value'] for step in inner] == expected
    assert [[item['value'] for item in step['inputs']['items'][1]['value']] for step in inner] == [
        ['OUTER-0|A=A|B=|MEM=A', 'OUTER-0|A=|B=B|MEM=A', 'OUTER-0|A=A|B=|MEM=A'],
        [],
        ['OUTER-2|A=|B=B|MEM=A', 'OUTER-2|A=A|B=|MEM=A'],
    ]
    after = steps[-1]['inputs']['items']
    assert [item['outer_value'] for item in after[0]['value']] == expected


@pytest.mark.asyncio
async def test_handoff_inside_a_loop_ends_the_run():
    graph = {
        'nodes': [
            node('start', 'start'),
            node('loop', 'loop', items=[1, 2]),
            node('give', 'handoff', target_type='chat', target_uuid='p'),
        ],
        'edges': [{'from': 'start', 'to': 'loop'}, {'from': 'loop', 'to': 'give', 'branch': 'each'}],
    }
    steps, error = await run(graph)
    assert error is None
    assert [step['node_id'] for step in steps] == ['start', 'loop', 'give']


@pytest.mark.asyncio
async def test_delay_waits_only_outside_tests(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    from langbot.pkg.workflow import steps as steps_module

    monkeypatch.setattr(steps_module.asyncio, 'sleep', sleep)
    graph = {
        'nodes': [node('start', 'start'), node('wait', 'delay', amount=2, unit='minutes')],
        'edges': [{'from': 'start', 'to': 'wait'}],
    }
    steps, error = await run(graph)
    assert error is None and steps[-1]['outputs'] == {'waited': 120, 'simulated': True}
    assert slept == []
    freed = []

    def free(name):
        @contextlib.asynccontextmanager
        async def scope():
            freed.append(name)
            yield
            freed.append(f'{name} again')

        return scope

    runtime = SimpleNamespace(simulate=False, idle=free('bot'), pause=free('conversation'))
    steps, error = await run(graph, runtime=runtime)
    assert error is None and steps[-1]['outputs'] == {'waited': 120}
    assert slept == [120]
    # The wait lets the bot and the conversation take other messages meanwhile.
    assert freed == ['bot', 'conversation', 'conversation again', 'bot again']


@pytest.fixture
async def tables(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "tables.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(
                sync, tables=[WorkflowTable.__table__, WorkflowTableRow.__table__, WorkspaceMetadata.__table__]
            )
        )
    mgr = PersistenceManager(SimpleNamespace())
    mgr.db = SimpleNamespace(engine=engine, get_engine=lambda: engine)
    yield WorkflowTableService(SimpleNamespace(persistence_mgr=mgr))
    await engine.dispose()


COLUMNS = [
    {'key': 'name', 'type': 'text'},
    {'key': 'score', 'type': 'number'},
    {'key': 'vip', 'type': 'boolean'},
    {'key': 'joined', 'type': 'date'},
]


@pytest.mark.asyncio
async def test_table_crud_filters_and_isolation(tables):
    table = await tables.create_table('ws', 'Members', COLUMNS)
    assert table['row_count'] == 0 and table['columns'][0]['label'] == 'name'
    for name, score, vip in (('Ann', '10', 'yes'), ('Bob', 3, False), ('Cid', None, None)):
        await tables.add_row('ws', table['uuid'], {'name': name, 'score': score, 'vip': vip, 'joined': '2026-12-01'})
    page = await tables.list_rows(
        'ws', table['uuid'], filters=[{'column': 'score', 'op': 'gte', 'value': '3'}], order_by='score'
    )
    assert [row['values']['name'] for row in page['rows']] == ['Bob', 'Ann'] and page['total'] == 2
    assert page['rows'][1]['values'] == {'name': 'Ann', 'score': 10, 'vip': True, 'joined': '2026-12-01T00:00:00'}
    empty = await tables.list_rows('ws', table['uuid'], filters=[{'column': 'score', 'op': 'is_empty'}])
    assert [row['values']['name'] for row in empty['rows']] == ['Cid']
    found = await tables.list_rows('ws', table['uuid'], filters=[{'column': 'name', 'op': 'contains', 'value': 'b'}])
    assert [row['values']['name'] for row in found['rows']] == ['Bob']

    changed = await tables.update_rows(
        'ws', table['uuid'], {'score': 7}, filters=[{'column': 'name', 'op': 'equals', 'value': 'Cid'}]
    )
    assert changed[0]['values']['score'] == 7 and changed[0]['values']['name'] == 'Cid'
    assert await tables.delete_rows('ws', table['uuid'], row_id=changed[0]['id']) == 1
    assert (await tables.get_table('ws', table['uuid']))['row_count'] == 2

    with pytest.raises(TableError):
        await tables.add_row('ws', table['uuid'], {'score': 'many'})
    with pytest.raises(TableError):
        await tables.add_row('ws', table['uuid'], {'unknown': 1})
    with pytest.raises(TableError):
        await tables.delete_rows('ws', table['uuid'])
    with pytest.raises(TableError):
        await tables.create_table('ws', 'Bad', [{'key': 'a b'}])
    with pytest.raises(WorkspaceNotFoundError):
        await tables.get_table('other', table['uuid'])
    assert await tables.list_tables('other') == []

    await tables.update_table('ws', table['uuid'], name='People', columns=COLUMNS[:2])
    listed = await tables.list_tables('ws')
    assert listed[0]['name'] == 'People' and listed[0]['row_count'] == 2
    page = await tables.list_rows('ws', table['uuid'])
    assert set(page['rows'][0]['values']) == {'name', 'score'}

    await tables.delete_table('ws', table['uuid'])
    assert await tables.list_tables('ws') == []


@pytest.mark.asyncio
async def test_table_step_actions_and_simulation(tables):
    table = (await tables.create_table('ws', 'Points', COLUMNS[:2]))['uuid']

    async def step(simulate=False, **config):
        return await tables.step('ws', {'table': table, **config}, simulate=simulate)

    inserted = await step(action='insert', values={'name': 'Ann', 'score': 1})
    assert inserted['count'] == 1 and inserted['id'] and inserted['row'] == {'name': 'Ann', 'score': 1}
    assert (await step(simulate=True, action='insert', values={'name': 'Bob'}))['id'] is None
    assert (await step(action='count'))['count'] == 1
    filters = [{'column': 'name', 'op': 'equals', 'value': 'Ann'}]
    assert (await step(simulate=True, action='delete', filters=filters))['count'] == 0
    found = await step(action='find', filters=filters, limit=1)
    assert found['row']['score'] == 1 and found['id'] == inserted['id']
    updated = await step(action='update', filters=filters, values={'score': 5})
    assert updated['row']['score'] == 5
    assert (await step(action='delete', row_id=inserted['id']))['count'] == 1
    assert (await step(action='find'))['rows'] == []
    with pytest.raises(TableError):
        await step(action='drop')


@pytest.mark.asyncio
async def test_workflow_versions(tmp_path):
    from langbot.pkg.api.http.service.workflow import WorkflowService
    from langbot.pkg.entity.persistence.workflow import Workflow, WorkflowVersion

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "versions.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync: Base.metadata.create_all(sync, tables=[Workflow.__table__, WorkflowVersion.__table__])
        )

    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(persistence_mgr=persistence)
    service = WorkflowService(application)
    service._reconcile_schedules = _noop
    service.check_grants = lambda *args: None
    graph = {'nodes': [{'id': 'start', 'type': 'start', 'name': '', 'config': {'type': 'message'}}], 'edges': []}
    async with engine.begin() as conn:
        await conn.execute(sa.insert(Workflow).values(uuid='wf', workspace_uuid='ws', name='Old', graph=graph))

    # A workflow saved before version history keeps its state as version 1.
    await service.update_workflow('ws', 'wf', {'name': 'New'})
    await service.update_workflow('ws', 'wf', {'name': 'New'})
    versions = await service.list_versions('ws', 'wf')
    assert [(item['version'], item['name']) for item in versions] == [(2, 'New'), (1, 'Old')]
    from langbot.pkg.api.application.contracts import ApplicationAPIException

    with pytest.raises(ApplicationAPIException) as stale:
        await service.restore_version('ws', 'wf', 1, expected_revision='stale')
    assert stale.value.error.status_code == 409
    assert (await service.get_workflow('ws', 'wf'))['name'] == 'New'
    assert await service.list_versions('ws', 'wf') == versions
    await service.restore_version('ws', 'wf', 1)
    assert (await service.get_workflow('ws', 'wf'))['name'] == 'Old'
    versions = await service.list_versions('ws', 'wf')
    assert versions[0]['version'] == 3 and versions[0]['note'] == 'restore:1'
    await asyncio.gather(*(service.update_workflow('ws', 'wf', {'name': name}) for name in ('first', 'second')))
    concurrent = (await service.list_versions('ws', 'wf'))[:2]
    assert {item['name'] for item in concurrent} == {'first', 'second'}
    assert [item['version'] for item in concurrent] == [5, 4]
    assert await service.list_versions('other', 'wf') == []
    with pytest.raises(ValueError):
        await service.restore_version('ws', 'wf', 99)
    for index in range(55):
        await service.update_workflow('ws', 'wf', {'name': f'n{index}'})
    versions = await service.list_versions('ws', 'wf')
    assert len(versions) == 50 and versions[-1]['version'] == versions[0]['version'] - 49
    await engine.dispose()


async def _noop(*args, **kwargs):
    return None


async def test_table_row_limits(tables, monkeypatch):
    from langbot.pkg.api.http.service import workflow_tables

    monkeypatch.setattr(workflow_tables, 'MAX_ROWS', 1)
    table = (await tables.create_table('ws', 'Test', COLUMNS))['uuid']
    results = await asyncio.gather(*(tables.add_row('ws', table, {}) for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(result, TableError) for result in results) == 1
    assert (await tables.get_table('ws', table))['row_count'] == 1
    with pytest.raises(TableError):
        await tables.delete_rows('ws', table, filters=['invalid'])
    row_id = next(result['id'] for result in results if isinstance(result, dict))
    await asyncio.gather(
        tables.update_rows('ws', table, {'score': 3}, row_id=row_id),
        tables.update_rows('ws', table, {'name': 'Jane'}, row_id=row_id),
    )
    values = (await tables.list_rows('ws', table))['rows'][0]['values']
    assert (values['name'], values['score']) == ('Jane', 3)
    monkeypatch.setattr(workflow_tables, 'MAX_ROW_CHARS', 48)
    with pytest.raises(TableError, match='characters'):
        await tables.update_rows('ws', table, {'name': 'x' * 32}, row_id=row_id)
    monkeypatch.setattr(workflow_tables, 'MAX_TABLES', 2)
    results = await asyncio.gather(
        *(tables.create_table('ws', 'Another', COLUMNS) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(result, TableError) for result in results) == 1


def test_observed_step_keeps_its_kind():
    import logging
    from langbot.pkg.api.http.service.workflow import WorkflowService
    from langbot.pkg.telemetry import usage

    ap = SimpleNamespace(instance_config=SimpleNamespace(data={}), logger=logging.getLogger(__name__))
    service = WorkflowService(ap)
    service._observe_run('observed', 'wf', 'run', 'schedule', [{'node_type': 'loop', 'status': 'completed'}], None, 1)
    batch = usage.take_batch('observed')
    assert ['workflow.step', {'step': 'loop', 'outcome': 'ok'}, 1] in batch['c']
    usage.ack('observed', batch)


def test_workflow_usage_counters():
    from langbot.pkg.telemetry import usage

    ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    usage._workspaces.pop('ws-usage', None)
    usage.inc(ap, 'ws-usage', 'workflow.run', trigger='schedule', outcome='failed')
    usage.inc(ap, 'ws-usage', 'workflow.run', trigger='bogus', outcome='ok')
    usage.inc(ap, 'ws-usage', 'workflow.step', step='loop', outcome='ok')
    usage.inc(ap, 'ws-usage', 'workflow.step', step='made_up', outcome='weird')
    entries = {(m, tuple(d.values())): c for m, d, c in usage.take_batch('ws-usage')['c']}
    assert entries == {
        ('workflow.run', ('schedule', 'failed')): 1,
        ('workflow.run', ('other', 'ok')): 1,
        ('workflow.step', ('loop', 'ok')): 1,
        ('workflow.step', ('other', 'other')): 1,
    }
    usage._workspaces.pop('ws-usage', None)


def test_step_catalog_matches_telemetry():
    from langbot.pkg.telemetry.usage import WORKFLOW_STEPS
    from langbot.pkg.workflow.graph import CATALOG

    assert set(WORKFLOW_STEPS) == set(CATALOG)


@pytest.mark.asyncio
async def test_stale_runs_are_failed(tmp_path):
    import datetime

    from langbot.pkg.api.http.service.workflow import WorkflowService
    from langbot.pkg.entity.persistence.workflow import WorkflowExecution

    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "stale.db"}')
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[WorkflowExecution.__table__]))
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    async with engine.begin() as conn:
        for uuid, hours, status in (
            ('old', 30, 'running'),
            ('new', 2, 'running'),
            ('waiting', 48, 'running'),
            ('done', 30, 'completed'),
        ):
            await conn.execute(
                sa.insert(WorkflowExecution).values(
                    uuid=uuid,
                    workspace_uuid='ws',
                    workflow_uuid='wf',
                    status=status,
                    trigger='message',
                    session_id='s',
                    input_text='',
                    started_at=now - datetime.timedelta(hours=hours),
                    last_wait_at=now - datetime.timedelta(hours=20) if uuid == 'waiting' else None,
                )
            )

    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    service = WorkflowService(SimpleNamespace(persistence_mgr=persistence))
    assert await service.fail_stale_runs('ws') == 1
    assert await service.fail_stale_runs('other') == 0
    async with engine.begin() as conn:
        rows = dict((await conn.execute(sa.select(WorkflowExecution.uuid, WorkflowExecution.status))).all())
    assert rows == {'old': 'failed', 'new': 'running', 'waiting': 'running', 'done': 'completed'}
    await engine.dispose()


def test_reminder_actions_are_provided_by_langbot():
    from langbot.pkg.agent.runner.platform_tools import platform_tool_catalog

    by_name = {tool['name']: tool for tool in platform_tool_catalog()}
    assert by_name['reminder_cancel']['provided_by'] == 'langbot'
    assert by_name['reminder_create']['provided_by'] == 'langbot'
    assert by_name['event_delete_message']['provided_by'] == 'adapter'
