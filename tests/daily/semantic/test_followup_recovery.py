"""Recover only the unfinished conversation inputs from a retired group run."""

from types import SimpleNamespace

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.entity.persistence.event_log import EventLog
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.unit_tests.agent.test_orchestrator_integration import FakeRegistry, make_descriptor

pytestmark = pytest.mark.daily_semantic


def _message(group, member_mode, sender, thread, index):
    session = f'groupmember_{len(group)}_{group}_{sender}' if member_mode else f'group_{group}'
    return AgentEventEnvelope(
        event_id=f'event-{index}',
        event_type='message.received',
        source='host_adapter',
        bot_id='bot',
        workspace_id='studio',
        conversation_id=session,
        legacy_identity={'session_id': session},
        actor={'actor_type': 'user', 'actor_id': sender},
        input={'text': f'追问 {index}'},
        thread_id=thread,
        delivery={'surface': 'platform', 'reply_target': {'target_type': 'group', 'target_id': group}},
    )


@pytest.mark.contract('semantic_steering_recovery')
@semantic_examples
@given(
    group=st.text(alphabet='北区_ab12', min_size=1, max_size=10),
    member_mode=st.booleans(),
    thread=st.sampled_from([None, 'topic']),
    inputs=st.lists(st.sampled_from(['queued', 'claimed', 'ack', 'other', 'different-topic', 'answer']), max_size=10),
)
@example(group='42', member_mode=True, thread=None, inputs=[])
@example(group='team_one', member_mode=False, thread=None, inputs=['ack', 'other', 'answer', 'claimed'])
@example(group='team_one', member_mode=True, thread='topic', inputs=['queued', 'other', 'ack', 'different-topic'])
async def test_restart_recovers_each_unfinished_group_followup_once_in_order(group, member_mode, thread, inputs):
    descriptor = make_descriptor()
    descriptor.capabilities.steering = True
    binding = AgentBinding(binding_id='inbox', runner_id=descriptor.id)
    current = _message(group, member_mode, 'alice', thread, 'new')
    async with storage(AgentRun, EventLog) as db:
        app = SimpleNamespace(persistence_mgr=db)
        host = AgentRunOrchestrator(app, FakeRegistry(descriptor))
        host._session_registry = AgentRunSessionRegistry()
        store = EventLogStore(db.get_db_engine())
        ledger = RunLedgerStore(db.get_db_engine())
        for sender in ('alice', 'bob'):
            source = _message(group, member_mode, sender, thread, 0)
            await ledger.create_run(
                run_id=sender,
                event_id=f'start-{sender}',
                runner_id=descriptor.id,
                binding_id=binding.binding_id,
                workspace_id='studio',
                bot_id='bot',
                conversation_id=source.ledger_conversation_id,
                authorization={'conversation_id': source.conversation_id},
                thread_id=thread,
                status='failed',
            )
        expected, processed = [], []
        # Even an empty prefix has one outstanding message and one already accepted by the Runner.
        for i, state in enumerate([*inputs, 'queued', 'ack']):
            sender = 'bob' if state == 'other' else 'alice'
            topic = 'different' if state == 'different-topic' else thread
            event = _message(group, member_mode, sender, topic, i)
            await host.journal.write_event_log(
                event,
                sender,
                descriptor.id,
                metadata={'steering': {'status': 'queued', 'scope': 'run' if state == 'answer' else 'conversation'}},
            )
            if state in ('ack', 'claimed'):
                delivery = f'delivery-{i}'
                assert await store.claim_steering_delivery(
                    event.event_id, run_id=sender, delivery_id=delivery, lease_expires_at=1
                )
                if state == 'ack':
                    processed.append(delivery)
            if state in ('queued', 'claimed'):
                expected.append((event.event_id, event.input.text))
        received = await store.acknowledge_steering_deliveries(
            processed, run_id='alice', workspace_id='studio', conversation_id=current.conversation_id
        )
        assert received == sorted(processed)

        async def recover(run_id):
            return await host._load_recoverable_steering(
                event=current, descriptor=descriptor, binding=binding, run_id=run_id
            )

        items = await recover('restart')
        assert [(item['event']['event_id'], item['input']['text']) for item in items] == expected
        assert all(item['claimed_run_id'] == 'restart' and item['actor']['actor_id'] == 'alice' for item in items)
        assert all(item['conversation']['conversation_id'] == current.conversation_id for item in items)
        assert not await recover('concurrent-restart')
