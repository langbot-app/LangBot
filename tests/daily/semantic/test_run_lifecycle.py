"""Resume durable runner output and re-ask an interrupted question after restart."""

import json

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope
from langbot.pkg.agent.runner.interaction_store import InteractionStore
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.run_recovery import _interrupted_question, _resume_events
from langbot.pkg.entity.persistence.agent_interaction import AgentInteraction
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_resume_checkpoint')
@semantic_examples
@given(
    gap=st.one_of(st.sampled_from([0, 96, 97, 98, 99, 100, 199]), st.integers(0, 210)),
    noise=st.lists(
        st.sampled_from(['message.delta', 'processor.log', 'run.progress', 'audit']), min_size=1, max_size=5
    ),
    calls=st.lists(st.booleans(), min_size=1, max_size=4),
)
@example(gap=99, noise=['message.delta', 'audit'], calls=[True, True])
@example(gap=100, noise=['processor.log'], calls=[True, False])
async def test_checkpoint_keeps_completed_effects_and_the_actual_runner_cursor(gap, noise, calls):
    inherited = [
        {'type': 'state.updated', 'data': {'value': 'previous'}},
        {'type': 'message.delta', 'data': {'text': 'old draft'}},
    ]
    rows = []
    persisted, complete = [inherited[0]], list(inherited)

    def emit(kind, data, *, transient=False, host=False):
        sequence = len(rows) + 1
        rows.append(
            dict(
                run_id='child',
                sequence=sequence,
                type=kind,
                source='host' if host else 'runner',
                data_json=json.dumps(data),
            )
        )
        if not host:
            item = {'type': kind, 'data': data}
            complete.append(item)
            if not transient:
                persisted.append(item)

    # The tool starts and completions can straddle one or two 100-event page boundaries.
    for index in range(len(calls)):
        emit('tool.call.started', {'tool_call_id': str(index)})
    for i in range(gap):
        frame = noise[i % len(noise)]
        emit(frame, {'fragment': i}, transient=True, host=frame == 'audit')
    for index in reversed(range(len(calls))):
        if calls[index]:
            emit('tool.call.completed', {'tool_call_id': str(index), 'result': {'id': index}})
    emit('run.progress', {'percent': 99}, transient=True)
    cursor = len(rows)
    emit('audit', {'message': 'disconnect'}, host=True)

    async with storage(AgentRun, AgentRunEvent) as db:
        ledger = RunLedgerStore(db.get_db_engine())
        await ledger.create_run(
            run_id='child',
            event_id='start',
            binding_id='plan',
            runner_id='runner',
            status='failed',
            authorization={'recovery_checkpoint': inherited},
        )
        async with db.get_db_engine().begin() as conn:
            await conn.execute(sa.insert(AgentRunEvent), rows)
        for committed, expected in ((True, persisted), (False, complete)):
            if not all(calls):
                with pytest.raises(ValueError, match='no committed completion'):
                    await _resume_events(ledger, 'child', cursor, committed_only=committed)
                continue
            events, resumed_at = await _resume_events(ledger, 'child', cursor, committed_only=committed)
            assert resumed_at == cursor
            assert [{'type': item['type'], 'data': item['data']} for item in events] == expected
            with pytest.raises(ValueError, match='latest committed'):
                await _resume_events(ledger, 'child', cursor - 1, committed_only=committed)


@pytest.mark.contract('semantic_question_recovery')
@semantic_examples
@given(
    prompts=st.lists(
        st.tuples(
            st.sampled_from(['paused', 'live']),
            st.sampled_from(['blocking', 'passive', 'dismissed', 'expired', 'failed']),
            st.sampled_from(['text', 'textarea', 'boolean']),
        ),
        min_size=1,
        max_size=8,
    )
)
@example(prompts=[('paused', 'blocking', 'textarea'), ('live', 'blocking', 'text'), ('paused', 'expired', 'text')])
@example(prompts=[('paused', 'blocking', 'text'), ('paused', 'blocking', 'boolean')])
async def test_restart_reasks_only_one_unambiguous_interrupted_text_question(prompts):
    target = {'target_type': 'group', 'target_id': 'orders'}
    event = AgentEventEnvelope(
        event_id='continue',
        event_type='message.received',
        source='platform',
        bot_id='bot',
        workspace_id='shop',
        conversation_id='group_orders',
        actor={'actor_type': 'user', 'actor_id': 'alice'},
        input={'text': 'continue'},
        delivery={'surface': 'platform', 'reply_target': target},
    )
    binding = AgentBinding(binding_id='inbox', runner_id='runner', processor_id='orders')
    expected_status = {}
    interrupted = []
    sources = {}
    async with storage(AgentInteraction) as db:
        store = InteractionStore(db.get_db_engine())
        for i, (run, outcome, field_type) in enumerate(prompts):
            key = (run, f'prompt-{i}')
            title, label = f'Order {i}', f'送到哪里？{i}'
            request = {
                'title': title,
                'kind': 'form',
                'fields': [
                    {
                        'id': 'address',
                        'type': field_type,
                        'label': label,
                        'default': 'previous input' if field_type != 'boolean' else True,
                    },
                ],
            }
            source, _ = await store.create_request(
                run_id=run,
                interaction_id=key[1],
                binding_id=binding.binding_id,
                runner_id=binding.runner_id,
                processor_type='agent',
                processor_id='orders',
                bot_id=event.bot_id,
                workspace_id=event.workspace_id,
                actor_id='alice',
                conversation_id=event.conversation_id,
                request=request,
                delivery_target=target,
                blocking=outcome != 'passive',
            )
            sources[run] = source
            if outcome == 'failed':
                assert await store.mark_delivery_failed(*key, 'offline')
                expected_status[key] = 'delivery_failed'
            elif outcome in ('dismissed', 'expired'):
                expected_status[key] = 'cancelled' if outcome == 'dismissed' else 'expired'
                assert await store.mark_terminal(*key, expected_status[key])
            elif outcome == 'blocking' and run == 'paused':
                interrupted.append((field_type, {'title': title, 'label': label}))
                expected_status[key] = 'cancelled'
            else:
                expected_status[key] = 'pending'

        reopened = InteractionStore(db.get_db_engine())
        assert await reopened.cancel_orphaned_pending({'live'}) == len(interrupted)
        assert await reopened.cancel_orphaned_pending({'live'}) == 0
        for key, status in expected_status.items():
            assert (await reopened.get_request(*key))['status'] == status
        for run, source in sources.items():
            expected = None
            if run == 'paused' and len(interrupted) == 1 and interrupted[0][0] in ('text', 'textarea'):
                expected = interrupted[0][1]
            assert await _interrupted_question(db.get_db_engine(), source, event, binding, 'orders') == expected
