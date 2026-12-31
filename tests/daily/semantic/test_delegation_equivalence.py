"""Reordering assignments and replaying dropped acknowledgements preserves per-card results."""

from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_delegated_runs import WORKER, _installation, _submit
from tests.daily.semantic.test_delegation_history import AGENTS, Echo

pytestmark = pytest.mark.daily_semantic


async def _assign(prompts, stopped, *, replays):
    runner, storage = Echo(), {}
    with TemporaryDirectory() as root:
        async with _installation(root, storage, runner, initialize=True) as (team, queue):
            board = await team.load()
            for agent in reversed(AGENTS) if replays else AGENTS:
                if replays:
                    team.loss = 'after'
                    with pytest.raises(TimeoutError):
                        await _submit(team, board, agent, prompts[agent])
                else:
                    await _submit(team, board, agent, prompts[agent])
                    await team.save(board)
            refs = {c['id']: c['attempts'][0]['ref'] for c in board['cards']}
            if stopped:
                await team.call('agent.delegation.cancel', request_id=refs[stopped])
            for agent in AGENTS:
                if agent != stopped:
                    assert await queue.process_next(WORKER)
            if not replays:
                return await _outcome(team, queue, runner, refs)

        async with _installation(root, storage, runner) as (team, queue):
            # The original worker already finished. Delayed deliveries still carry the old keys.
            for _ in range(replays):
                for card in (await team.load())['cards']:
                    await team.admit(card, card['attempts'][0])
            return await _outcome(team, queue, runner, refs)


async def _outcome(team, queue, runner, refs):
    assert not await queue.process_next(WORKER)
    board = await team.sync(await team.load())
    assert not board['unavailable']
    observed = {}
    for card in board['cards']:
        agent = card['id']
        [attempt] = card['attempts']
        assert attempt['ref'] == refs[agent]
        calls = [c['event']['data']['instruction'] for c in runner.contexts if c['run_id'] == attempt['agent_run']]
        observed[agent] = (card['state'], attempt['status'], attempt['output'], calls)
    assert sum(len(row[-1]) for row in observed.values()) == len(runner.contexts)
    return observed


@pytest.mark.contract('semantic_delegation_equivalence')
@semantic_examples
@given(
    note=st.text(alphabet='AB 中文📦', max_size=12),
    stopped=st.sampled_from([None, *AGENTS]),
    replays=st.integers(1, 3),
)
@example(note='报表', stopped='report', replays=2)
async def test_replaying_reversed_assignments_after_restart_preserves_each_card(note, stopped, replays):
    prompts = {agent: f'{agent} {note}!' for agent in AGENTS}
    expected = {
        agent: ('failed', 'cancelled', '', []) if agent == stopped else ('done', 'completed', prompt, [prompt])
        for agent, prompt in prompts.items()
    }
    direct = await _assign(prompts, stopped, replays=0)
    recovered = await _assign(prompts, stopped, replays=replays)
    assert recovered == direct == expected
