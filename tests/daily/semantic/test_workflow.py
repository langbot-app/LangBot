"""Check workflow execution and persisted state against independent small models."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.service.workflow_tables import WorkflowTableService
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.workflow import WorkflowMemory, WorkflowTable, WorkflowTableRow
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.workflow.memory import RunMemory
from tests.daily.semantic import semantic_examples
from tests.unit_tests.workflow.test_loops_tables import node, run

pytestmark = pytest.mark.daily_semantic


@asynccontextmanager
async def storage(*models):
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[t.__table__ for t in models]))
        yield manager
    finally:
        await engine.dispose()


@pytest.mark.contract('semantic_loop_branches')
@semantic_examples
@given(items=st.lists(st.tuples(st.booleans(), st.integers(0, 100)), max_size=16))
@example(items=[(True, 7), (False, 7), (True, 0), (False, 2)])
async def test_returned_items_and_sales_keep_input_order_across_loop_branches(items):
    graph = {
        'nodes': [
            node('start', 'start'),
            node('order', 'loop', items=[{'returned': flag, 'amount': value} for flag, value in items]),
            node(
                'choose',
                'condition',
                cases=[{'id': 'refund', 'rules': [{'left': '{{ order.item.returned }}', 'op': 'is_true'}]}],
            ),
            node('refund', 'transform', mode='calc', input='{{ order.item.amount }}', op='multiply', by=-1),
            node('sale', 'transform', mode='calc', input='{{ order.item.amount }}', op='multiply', by=1),
            node('summary', 'set', items=[{'key': 'amounts', 'value': '{{ order.results }}'}]),
        ],
        'edges': [
            {'from': 'start', 'to': 'order'},
            {'from': 'order', 'to': 'choose', 'branch': 'each'},
            {'from': 'choose', 'to': 'refund', 'branch': 'refund'},
            {'from': 'choose', 'to': 'sale', 'branch': 'else'},
            {'from': 'order', 'to': 'summary', 'branch': 'else'},
        ],
    }
    steps, error = await run(graph)
    assert error is None
    assert [s['node_id'] for s in steps if s['node_id'] in ('sale', 'refund')] == [
        'refund' if returned else 'sale' for returned, _ in items
    ]
    assert steps[-1]['node_id'] == 'summary'
    rows = steps[-1]['inputs']['items'][0]['value']
    assert [row['value'] for row in rows] == [-amount if returned else amount for returned, amount in items]


# One customer can continue a user-scoped workflow across bots. A bot_user
# counter follows only that bot. A new workflow starts with neither counter.
actors = [('desk', 'a', 'one'), ('desk', 'a', 'two'), ('desk', 'b', 'one'), ('returns', 'a', 'one')]


@pytest.mark.contract('semantic_memory_scopes')
@semantic_examples
@given(
    actions=st.lists(
        st.tuples(st.integers(0, 3), st.sampled_from(['user', 'bot_user']), st.one_of(st.none(), st.integers(-5, 8))),
        min_size=2,
        max_size=10,
    )
)
@example(actions=[(0, 'user', 3), (1, 'user', 2), (1, 'bot_user', 7), (0, 'user', None), (2, 'user', 4)])
async def test_new_runs_observe_committed_changes_only_in_their_scope(actions):
    # Track observable values for each reader, without constructing database keys.
    balances = [{} for _ in actors]
    async with storage(WorkflowMemory) as store:

        def fresh(index):
            workflow, user, bot = actors[index]
            return RunMemory(store, 'local', workflow, 'chat', user, None, bot_uuid=bot)

        for index, scope, delta in actions:
            change = (
                {'key': 'units', 'op': 'delete'}
                if delta is None
                else {'key': 'units', 'op': 'increment', 'value': delta}
            )
            await fresh(index).write(scope, [change])
            for reader, actor in enumerate(actors):
                if actor[:2] != actors[index][:2] or (scope == 'bot_user' and reader != index):
                    continue
                if delta is None:
                    balances[reader].pop(scope, None)
                else:
                    balances[reader][scope] = balances[reader].get(scope, 0) + delta

        # A failure after a valid increment must leave even a newly inserted root unchanged.
        with pytest.raises(ValueError, match='not a map'):
            await fresh(0).write(
                'user', [{'key': 'units', 'op': 'increment', 'value': 1}, {'key': 'units.child', 'value': 7}]
            )
        for reader, expected in enumerate(balances):
            memory = fresh(reader)
            for scope in ('user', 'bot_user'):
                assert await memory.read(scope) == ({'units': expected[scope]} if scope in expected else {})


@pytest.mark.contract('semantic_table_paging')
@semantic_examples
@given(
    scores=st.lists(st.integers(-30, 30), min_size=3, max_size=11, unique=True),
    threshold=st.integers(-24, 24),
    page_size=st.integers(1, 5),
    descending=st.booleans(),
)
@example(scores=[20, -1, 0, 2, 14, 21], threshold=2, page_size=2, descending=True)
async def test_table_filter_order_and_counts_survive_partial_edits_and_simulated_deletion(
    scores, threshold, page_size, descending
):
    async with storage(WorkflowTable, WorkflowTableRow, WorkspaceMetadata) as store:
        service = WorkflowTableService(SimpleNamespace(persistence_mgr=store))
        table = await service.create_table(
            'local', 'scores', [{'key': 'score', 'type': 'number'}, {'key': 'chosen', 'type': 'boolean'}]
        )
        key = table['uuid']
        ids = {}
        for score in scores:
            row = await service.add_row('local', key, {'score': str(score), 'chosen': False})
            ids[score] = row['id']
        chosen = sorted([v for v in scores if v >= threshold], reverse=descending)
        filters = [{'column': 'score', 'op': 'gte', 'value': str(threshold)}]
        updated = await service.step(
            'local', {'table': key, 'action': 'update', 'filters': filters, 'values': {'chosen': True}}
        )
        assert updated['count'] == len(chosen)
        view = {'table': key, 'filters': [{'column': 'chosen', 'value': True}]}
        await service.step('local', {**view, 'action': 'delete'}, simulate=True)
        assert (await service.step('local', {**view, 'action': 'count'}))['count'] == len(chosen)
        found = []
        for offset in range(0, len(chosen) + 1, page_size):
            page = await service.list_rows(
                'local',
                key,
                filters=view['filters'],
                order_by='score',
                descending=descending,
                offset=offset,
                limit=page_size,
            )
            assert page['total'] == len(chosen)
            assert len(page['rows']) == len(chosen[offset : offset + page_size])
            found.extend((r['id'], r['values']) for r in page['rows'])
        assert found == [(ids[v], {'score': v, 'chosen': True}) for v in chosen]
        await service.step('local', {**view, 'action': 'delete'})
        survivors = (await service.list_rows('local', key))['rows']
        assert {r['id'] for r in survivors} == {ids[v] for v in scores if v < threshold}
