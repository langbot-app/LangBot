"""A cleanup between submission and delivery must preserve queued inputs and other owners."""

from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.entity.persistence.content import ContentObject
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_artifact_handoffs import EXECUTION, OWNER, _core, _pins, _selection, _step
from tests.daily.semantic.test_shared_history import _collect, _schedule

pytestmark = pytest.mark.daily_semantic


async def _deliver(bodies, order, retained, selected, *, interleave):
    with TemporaryDirectory() as root:
        async with _core(root, initialize=True) as (host, tasks, queue):
            files = host.artifact_service
            ids = [(await files.create(OWNER, 'report.txt', body))['id'] for body in bodies]
            task = await _schedule(tasks, ids)
            await files.retain(OWNER, ids[retained])
            inputs = [ids[i] for i in order]
            live = await _step(host, inputs, 'live')
            other = await _step(host, ids[::-1], 'other')
            replacement = {'action_spec': _selection([ids[selected]])}
            if interleave:
                await tasks.update_schedule(OWNER, task, replacement)
            assert (await queue.cancel(OWNER, other['request_id']))['status'] == 'cancelled'
            if interleave:
                # The live request is now the only holder of some of the original inputs.
                await _collect(files, limit=1)

        async with _core(root) as (host, tasks, queue):
            files = host.artifact_service
            assert await _step(host, inputs, 'live') == live
            assert await queue.process_next(EXECUTION)
            assert not await queue.process_next(EXECUTION)
            if not interleave:
                await tasks.update_schedule(OWNER, task, replacement)
            for _ in range(len(ids) if interleave else 1):
                if not await _collect(files, limit=1 if interleave else 100):
                    break
            # Lost acknowledgements may be retried after even the input bytes have gone.
            assert await _step(host, inputs, 'live') == dict(live, status='completed')
            assert await _step(host, ids[::-1], 'other') == dict(other, status='cancelled')
            assert not await queue.process_next(EXECUTION)
            [(run, reads)] = host.plugin_connector.reads
            assert run == live['run_id']
            assert await _pins(queue.store.engine) == {
                (ids[selected], 'task_input', task),
                (ids[retained], 'principal', f'account:{OWNER.account_uuid}'),
            }
            async with queue.store.engine.connect() as conn:
                stored = await conn.execute(sa.select(ContentObject.owner, ContentObject.value))
                return [(ids.index(key), body) for key, body in reads], sorted((ids.index(k), v) for k, v in stored)


@pytest.mark.contract('semantic_shared_equivalence')
@semantic_examples
@given(
    bodies=st.lists(st.binary(max_size=24), min_size=4, max_size=4),
    order=st.lists(st.integers(0, 3), min_size=1, max_size=3, unique=True),
    retained=st.integers(0, 3),
    selected=st.integers(0, 3),
)
@example(bodies=[b'same', b'same', b'', b'old'], order=[1, 0], retained=2, selected=2)
async def test_early_rebind_and_paged_gc_preserve_ordered_delivery_and_survivors(bodies, order, retained, selected):
    direct = await _deliver(bodies, order, retained, selected, interleave=False)
    assert direct == (
        [(i, bodies[i]) for i in order],
        [(i, bodies[i]) for i in sorted({retained, selected})],
    )
    assert await _deliver(bodies, order, retained, selected, interleave=True) == direct
