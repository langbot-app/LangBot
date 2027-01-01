"""Changing batch boundaries and publication order must preserve the same task results."""

from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.schedule.spi import ScheduledExecutionContext
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_task_publication import OWNER, WORKSPACE, _link, _replica, _task

pytestmark = pytest.mark.daily_semantic


async def _publish(payloads, cut, outcome):
    launches = []
    with TemporaryDirectory() as root:
        async with _replica(root, launches, initialize=True) as core:
            task = await _task(core)
            row = await core.repository.trigger_task(WORKSPACE, task)
            attempt = ScheduledExecutionContext(
                WORKSPACE, task, row.uuid, row.occurrence_key, 'manual', row.scheduled_for
            )
            await _link(core, attempt, 'reporter')
            run = ExecutionContext.from_request(OWNER).for_run('reporter')
            service = core.ap.artifact_service
            keys = []
            for i, data in enumerate(payloads):
                output = await service.create_run_output(run, f'{i}.bin', data, 'application/octet-stream')
                keys.append(output['id'])
            if cut:
                await service.commit_run_outputs(run, keys[cut:][::-1], manager_context=OWNER)
            else:
                await service.commit_run_outputs(run, keys, manager_context=OWNER)

        async with _replica(root, launches) as recovered:
            files = recovered.ap.artifact_service
            if cut:
                await files.commit_run_outputs(run, keys[:cut][::-1], manager_context=OWNER)
            released = await files.release(OWNER, keys[0])
            if cut:
                # A late acknowledgement loss may repeat every commit, including the released file.
                await files.commit_run_outputs(run, keys[::-1], manager_context=OWNER)
                assert await files.get(OWNER, keys[0]) == released
            await recovered.repository.complete_run(WORKSPACE, row.uuid, outcome, agent_run_id='reporter')
            await RunLedgerStore(recovered.repository.engine).finalize_run(run_id='reporter', status=outcome)
            assert await files.expire_run_outputs(run) == 0
            [receipt] = await recovered.list_runs(OWNER, task)
            assert sorted(receipt['output_artifact_ids']) == sorted(keys)
            visible = []
            for key in receipt['output_artifact_ids']:
                item = await files.read(OWNER, key)
                metadata = item['metadata']
                visible.append((metadata['name'], item['content'], metadata['lifecycle']))
            return receipt['status'], sorted(visible)


@pytest.mark.contract('semantic_task_publication_equivalence')
@semantic_examples
@given(
    first=st.lists(st.binary(max_size=16), min_size=1, max_size=2),
    second=st.lists(st.binary(max_size=16), min_size=1, max_size=2),
    outcome=st.sampled_from(('completed', 'failed')),
)
@example(first=[b'same', b''], second=[b'same'], outcome='failed')
async def test_reordered_replayed_batches_preserve_released_outputs_and_each_report(first, second, outcome):
    payloads = first + second
    direct = await _publish(payloads, 0, outcome)
    assert direct == (
        outcome,
        [(f'{i}.bin', data, 'temporary' if i == 0 else 'persistent') for i, data in enumerate(payloads)],
    )
    assert await _publish(payloads, len(first), outcome) == direct
