"""Keep a group's actual workflow history stable under delayed attribution and unrelated traffic."""

from collections import Counter
from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.workflow.operations import history
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_session_summaries import CHAT, ROUTE, _ingress, _monitor

pytestmark = pytest.mark.daily_semantic


async def _view(group, turns, limit, *, delayed):
    base = f'group_{group}'
    pending = []
    async with _monitor(AgentRun) as service:
        for index, (sender, reply) in enumerate(turns):
            key = f'question-{index}'
            actor = str(sender)
            target = f'groupmember_{len(group)}_{group}_{actor}'
            if delayed:
                await _ingress(service, key, base)
            else:
                await _ingress(service, key, base, actor)
            message = await service.record_message(
                CHAT,
                **ROUTE,
                session_id=target,
                user_id=actor,
                user_name=f'User {actor}',
                message_content=key,
                event_id=None if delayed else key,
            )
            if reply:
                await service.record_message(
                    CHAT, **ROUTE, session_id=target, message_content=f'answer-{index}', role='assistant', event_id=key
                )
            if delayed:
                await _ingress(service, key, base, actor)
                pending.append((message, key))
                # A later record from a different group must not occupy a slot in this group's window.
                await service.record_message(
                    CHAT,
                    **ROUTE,
                    session_id=f'groupmember_{len(group)}_{group.lower()}_{actor}',
                    message_content=f'other-{index}',
                    user_name='Other',
                )

        for message, key in reversed(pending):
            await service.link_execution_message(CHAT, message, f'run-{key}', key)
            await service.link_execution_message(CHAT, message, f'run-{key}', key)
        rows, total = await service.get_sessions(CHAT, launcher_id=group)
        assert len(rows) == total
        counts = {r['session_id']: r['message_count'] for r in rows}
        details, size = await service.get_messages(CHAT, bot_ids=['desk'], session_ids=[base, *counts])
        assert len(details) == size == sum(counts.values())
        credits = Counter((m['event_id'], m['role'], m['session_id']) for m in details)
        picker = await service.get_session_candidates(CHAT, q='User ', types=['group'])
        [candidate] = picker['candidates']
        runtime = SimpleNamespace(execution_context=CHAT, session_id=base)
        async with service.ap.persistence_mgr.tenant_uow(CHAT.workspace_uuid):
            transcript = await history({'scope': 'group', 'limit': limit}, service.ap, runtime)
        return counts, credits, candidate['session'], candidate['message_count'], transcript['text']


@pytest.mark.contract('semantic_monitoring_session_equivalence')
@semantic_examples
@given(
    group=st.sampled_from(['A_b%', 'Team', '频道_📦A', 'G%1']),
    turns=st.lists(st.tuples(st.integers(1, 3), st.booleans()), min_size=1, max_size=4),
    limit=st.integers(1, 6),
)
@example(group='A_b%', turns=[(1, True), (2, False)], limit=1)
async def test_deferred_group_links_and_other_traffic_preserve_the_selected_history(group, turns, limit):
    direct = await _view(group, turns, limit, delayed=False)
    lines = []
    for index, (sender, reply) in enumerate(turns):
        lines.append(f'User {sender}: question-{index}')
        if reply:
            lines.append(f'AI: answer-{index}')
    assert direct[2:] == (f'group_{group}', len(lines), '\n'.join(lines[-limit:]))
    assert await _view(group, turns, limit, delayed=True) == direct
