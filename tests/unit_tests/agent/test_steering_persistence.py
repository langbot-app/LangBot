"""Steering publication stays behind its durable source event."""

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.event_log_store import EventLogStore
from langbot.pkg.agent.runner.host_models import AgentEventEnvelope
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.run_ledger_store import RunLedgerStore
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.entity.persistence.base import Base
from tests.unit_tests.agent.conftest import make_resources
from tests.unit_tests.agent.test_orchestrator_integration import (
    FakeApplication,
    FakePluginConnector,
    FakeRegistry,
    TEST_CONTEXT,
    make_descriptor,
    make_query,
)
from tests.unit_tests.agent.test_run_recovery import secured_host


@pytest.fixture
async def ingress(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "steering.sqlite"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    descriptor = make_descriptor()
    descriptor.capabilities.steering = True
    ap = FakeApplication(FakePluginConnector(), engine)
    orchestrator = AgentRunOrchestrator(ap, FakeRegistry(descriptor))
    query = make_query()
    plan = orchestrator.query_bridge.build_plan(query)
    registry = get_session_registry()
    await registry.register(
        run_id='pending-steering-run',
        runner_id=descriptor.id,
        plugin_identity=descriptor.get_plugin_id(),
        query_id=1,
        actor_id=plan.event.actor.actor_id,
        resources=make_resources(),
        available_apis={'steering_pull': True, 'steering_ack': True},
        conversation_id=plan.event.conversation_id,
        bot_id=plan.event.bot_id,
        workspace_id=plan.event.workspace_id,
        thread_id=plan.event.thread_id,
        binding_id=plan.binding.binding_id,
    )
    orchestrator.interaction_manager.waiting_run_ids = lambda: {'pending-steering-run'}
    host, binding = secured_host(ap, workspace_id=plan.event.workspace_id, plugin_identity=descriptor.get_plugin_id())

    async def invoke(entrypoint, *, suffix=''):
        incoming_query = query
        incoming_plan = plan
        if suffix:
            incoming_query = make_query()
            incoming_query.message_chain[0].id += suffix
            incoming_plan = orchestrator.query_bridge.build_plan(incoming_query)
        if entrypoint == 'query':
            return await orchestrator.try_claim_steering_from_query(incoming_query)
        return await orchestrator.try_claim_steering_from_event(
            incoming_plan.event, incoming_plan.binding, TEST_CONTEXT
        )

    async def pull(claim, *, limit=None):
        token = host._current_action_context.set(binding)
        try:
            response = await host.actions['steering_pull'](
                {'run_id': 'pending-steering-run', 'claim': claim, 'limit': limit}
            )
            assert response.code == 0, response.message
            return response.data['items']
        finally:
            host._current_action_context.reset(token)

    try:
        yield SimpleNamespace(
            orchestrator=orchestrator,
            invoke=invoke,
            pull=pull,
            registry=registry,
            store=EventLogStore(engine),
            event=plan.event,
            binding=plan.binding,
            descriptor=descriptor,
            ledger=RunLedgerStore(engine),
        )
    finally:
        await registry.unregister('pending-steering-run')
        await engine.dispose()


def pause_source_write(ingress, monkeypatch):
    entered = asyncio.Event()
    release = asyncio.Event()
    write = ingress.orchestrator.journal.write_event_log

    async def paused(**kwargs):
        if kwargs['event'].event_id == ingress.event.event_id:
            entered.set()
            await release.wait()
        return await write(**kwargs)

    monkeypatch.setattr(ingress.orchestrator.journal, 'write_event_log', paused)
    return entered, release


@pytest.mark.asyncio
@pytest.mark.parametrize('entrypoint', ['query', 'event'])
@pytest.mark.parametrize('claim', [False, True])
async def test_pull_waits_for_persisted_source(ingress, monkeypatch, entrypoint, claim):
    entered, release = pause_source_write(ingress, monkeypatch)
    task = asyncio.create_task(ingress.invoke(entrypoint))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert await ingress.pull(claim) == []
        assert len((await ingress.registry.get('pending-steering-run'))['steering_queue']) == 1
    finally:
        release.set()
    assert await task is True
    items = await ingress.pull(claim)
    assert [item['event']['event_id'] for item in items] == [ingress.event.event_id]
    assert '_steering_pending' not in items[0]
    source = await ingress.store.get_event(ingress.event.event_id)
    assert source['metadata']['steering']['status'] == ('claimed' if claim else 'injected')
    assert await ingress.pull(claim) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('entrypoint', ['query', 'event'])
@pytest.mark.parametrize('claim', [False, True])
async def test_later_persisted_input_cannot_overtake_pending_input(ingress, monkeypatch, entrypoint, claim):
    entered, release = pause_source_write(ingress, monkeypatch)
    first = asyncio.create_task(ingress.invoke(entrypoint))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert await ingress.invoke(entrypoint, suffix='-second') is True
        queue = (await ingress.registry.get('pending-steering-run'))['steering_queue']
        expected_ids = [item['event']['event_id'] for item in queue]
        assert len(expected_ids) == 2 and expected_ids[0] != expected_ids[1]
        assert await ingress.pull(claim) == []
    finally:
        release.set()
    assert await first is True
    assert [item['event']['event_id'] for item in await ingress.pull(claim)] == expected_ids


@pytest.mark.asyncio
@pytest.mark.parametrize('entrypoint', ['query', 'event'])
async def test_source_write_failure_removes_unpublished_input(ingress, monkeypatch, entrypoint):
    async def fail(**kwargs):
        raise RuntimeError('source database unavailable')

    monkeypatch.setattr(ingress.orchestrator.journal, 'write_event_log', fail)
    with pytest.raises(RuntimeError, match='source database unavailable'):
        await ingress.invoke(entrypoint)
    assert (await ingress.registry.get('pending-steering-run'))['steering_queue'] == []
    assert await ingress.store.get_event(ingress.event.event_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('entrypoint', ['query', 'event'])
async def test_cancel_before_publication_does_not_block_later_input(ingress, monkeypatch, entrypoint):
    entered = asyncio.Event()
    complete = ingress.registry.complete_steering_enqueue

    async def paused(run_id, event_id, *, persisted):
        if persisted and event_id == ingress.event.event_id:
            entered.set()
            await asyncio.Event().wait()
        return await complete(run_id, event_id, persisted=persisted)

    monkeypatch.setattr(ingress.registry, 'complete_steering_enqueue', paused)
    task = asyncio.create_task(ingress.invoke(entrypoint))
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await ingress.registry.get('pending-steering-run'))['steering_queue'] == []
    source = await ingress.store.get_event(ingress.event.event_id)
    assert source['metadata']['steering']['status'] == 'queued'
    assert await ingress.invoke(entrypoint, suffix='-second') is True
    items = await ingress.pull(True)
    assert len(items) == 1 and items[0]['event']['event_id'] != ingress.event.event_id


@pytest.mark.asyncio
@pytest.mark.parametrize('entrypoint', ['query', 'event'])
async def test_run_ending_during_persistence_does_not_absorb_input(ingress, monkeypatch, entrypoint):
    entered, release = pause_source_write(ingress, monkeypatch)
    task = asyncio.create_task(ingress.invoke(entrypoint))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        await ingress.registry.unregister('pending-steering-run')
    finally:
        release.set()
    assert await task is False
    source = await ingress.store.get_event(ingress.event.event_id)
    assert source['metadata']['steering']['status'] == 'dropped'
    assert await ingress.registry.get('pending-steering-run') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('status, claim_first', [('completed', False), ('failed', True), ('cancelled', True)])
async def test_platform_followups_survive_shutdown_in_order_without_overwriting_ingress(ingress, status, claim_first):
    host = ingress.orchestrator
    host.interaction_manager.waiting_run_ids = set
    binding = ingress.binding.model_copy(update={'processor_type': 'agent'})
    source = ingress.event.model_copy(deep=True)
    source.delivery.reply_target = {'target_type': 'group'}
    other = source.model_copy(deep=True)
    other.actor.actor_id = 'other-member'
    assert not await host.try_claim_steering_from_event(
        other.model_copy(update={'input': source.input.model_copy(update={'attachments': [], 'contents': []})}),
        binding,
        TEST_CONTEXT,
    )
    run_id = 'pending-steering-run'
    await ingress.ledger.create_run(
        run_id=run_id,
        binding_id=binding.binding_id,
        runner_id=binding.runner_id,
        event_id='initial',
        workspace_id=source.workspace_id,
        bot_id=source.bot_id,
        conversation_id=source.conversation_id,
        status=status,
    )
    for text in ('A', 'B'):
        # Direct platform ingress shares its own event row with monitoring.
        event_id = f'platform:{source.bot_id}:{text}'
        await ingress.store.append_event(
            event_id=event_id,
            event_type='message.received',
            source='platform',
            workspace_id=source.workspace_id,
            bot_id=source.bot_id,
            metadata={'status': 'running'},
        )
        incoming = source.model_copy(
            update={
                'source': 'platform',
                'event_id': event_id,
                'workspace_id': None,
                'input': source.input.model_copy(update={'text': text, 'contents': [], 'attachments': []}),
            }
        )
        assert await host.try_claim_steering_from_event(incoming, binding, TEST_CONTEXT)
        assert (await ingress.store.get_event(event_id))['metadata'] == {'status': 'running'}
    if claim_first:
        assert [item['input']['text'] for item in await ingress.pull(True, limit=1)] == ['A']
    session = await ingress.registry.unregister(run_id)
    await host.journal.write_steering_dropped_audits(session['steering_queue'], run_id, binding.runner_id)

    async def recover(next_run, target_binding):
        return await host._load_recoverable_steering(
            event=source,
            descriptor=ingress.descriptor,
            run_id=next_run,
            binding=target_binding,
        )

    assert await recover('wrong-binding', binding.model_copy(update={'binding_id': 'other'})) == []
    assert not await host._load_recoverable_steering(
        event=other, descriptor=ingress.descriptor, run_id='other-actor', binding=binding
    )
    recovered = await recover('next-run', binding)
    assert [item['input']['text'] for item in recovered] == ['A', 'B']
    assert all(item['conversation']['workspace_id'] == TEST_CONTEXT.workspace_uuid for item in recovered)
    assert await recover('competing-run', binding) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('member_mode', [True, False])
async def test_group_followup_recovery_matches_the_original_session_before_reserving(ingress, member_mode):
    host = ingress.orchestrator
    binding = ingress.binding.model_copy(update={'processor_type': 'agent'})
    group = 'sales_team'
    shared = f'group_{group}'
    member = f'groupmember_{len(group)}_{group}_alice'

    def event(session, event_id):
        return AgentEventEnvelope(
            event_id=event_id,
            event_type='message.received',
            source='host_adapter',
            bot_id=ingress.event.bot_id,
            workspace_id=TEST_CONTEXT.workspace_uuid,
            conversation_id=session,
            legacy_identity={'session_id': session},
            actor={'actor_type': 'user', 'actor_id': 'alice'},
            input={'text': event_id},
            delivery={'surface': 'platform', 'reply_target': {'target_type': 'group', 'target_id': group}},
        )

    # Both modes use the same monitoring ledger. Mode changes must not transfer outstanding inputs.
    for session in (member, shared):
        source = event(session, f'question-{session}')
        assert source.ledger_conversation_id == shared
        await ingress.ledger.create_run(
            run_id=session,
            event_id=f'start-{session}',
            runner_id=binding.runner_id,
            binding_id=binding.binding_id,
            workspace_id=source.workspace_id,
            bot_id=source.bot_id,
            conversation_id=source.ledger_conversation_id,
            authorization={'conversation_id': session},
            status='failed',
        )
        await host.journal.write_event_log(
            source, session, binding.runner_id, metadata={'steering': {'status': 'queued', 'scope': 'conversation'}}
        )

    async def recover(current, run_id):
        return await host._load_recoverable_steering(
            event=current, descriptor=ingress.descriptor, run_id=run_id, binding=binding
        )

    missing_actor = event(member if member_mode else shared, 'missing')
    missing_actor.actor = None
    assert await recover(missing_actor, 'unattributed') == []

    # Rows stored directly under the member conversation must stay in the same queue.
    await ingress.store.append_event(
        event_id='direct',
        event_type='message.received',
        source='host_adapter',
        workspace_id=TEST_CONTEXT.workspace_uuid,
        bot_id=ingress.event.bot_id,
        conversation_id=member,
        actor_id='alice',
        actor_type='user',
        input_json={'text': 'direct'},
        runner_id=binding.runner_id,
        run_id=member,
        metadata={'steering': {'status': 'queued'}},
    )
    for session in (member, shared) if member_mode else (shared, member):
        items = await recover(event(session, 'next'), f'new-{session}')
        expected = [(f'question-{session}', session)]
        if session == member:
            expected.append(('direct', member))
        assert [(item['input']['text'], item['conversation']['conversation_id']) for item in items] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('claim', [False, True])
async def test_interaction_input_cannot_be_recovered_as_a_later_prompt(ingress, claim):
    assert await ingress.invoke('event')
    if claim:
        assert len(await ingress.pull(True)) == 1
    run_id = 'pending-steering-run'
    args = dict(
        workspace_id=ingress.event.workspace_id,
        bot_id=ingress.event.bot_id,
        conversation_id=ingress.event.conversation_id,
        runner_id=ingress.binding.runner_id,
    )
    # A restart can occur before the normal shutdown audit.
    assert not await ingress.store.list_pending_steering(**args)
    session = await ingress.registry.unregister(run_id)
    await ingress.orchestrator.journal.write_steering_dropped_audits(
        session['steering_queue'], run_id, ingress.binding.runner_id
    )
    row = await ingress.store.get_event(ingress.event.event_id)
    assert row['metadata']['steering']['status'] == 'dropped'
    assert not await ingress.store.list_pending_steering(**args)


@pytest.mark.asyncio
async def test_active_steering_respects_platform_scope_and_attachments(ingress):
    host = ingress.orchestrator
    host.interaction_manager.waiting_run_ids = lambda: {'unrelated-run'}
    claim = host.try_claim_steering_from_event
    event, binding = ingress.event, ingress.binding
    assert event.input.attachments
    assert not await claim(event, binding, TEST_CONTEXT)
    text = event.model_copy(update={'input': event.input.model_copy(update={'attachments': [], 'contents': []})})
    with pytest.raises(ValueError, match='Workspace'):
        await claim(text.model_copy(update={'workspace_id': 'other'}), binding, TEST_CONTEXT)
    for field in ('bot_id', 'thread_id', 'conversation_id'):
        assert not await claim(text.model_copy(update={field: 'other'}), binding, TEST_CONTEXT)
    assert not await claim(text, binding.model_copy(update={'binding_id': 'other'}), TEST_CONTEXT)
    assert await claim(text, binding, TEST_CONTEXT)


@pytest.mark.asyncio
async def test_recovery_winning_during_publication_suppresses_new_run_fallback(ingress, monkeypatch):
    host = ingress.orchestrator
    host.interaction_manager.waiting_run_ids = set
    complete = ingress.registry.complete_steering_enqueue

    async def replace(run_id, event_id, *, persisted):
        if persisted:
            await ingress.registry.unregister(run_id)
            assert await ingress.store.reserve_steering_recovery(event_id, run_id='replacement')
        return await complete(run_id, event_id, persisted=persisted)

    monkeypatch.setattr(ingress.registry, 'complete_steering_enqueue', replace)
    event = ingress.event.model_copy(
        update={'input': ingress.event.input.model_copy(update={'attachments': [], 'contents': []})}
    )
    assert await host.try_claim_steering_from_event(event, ingress.binding, TEST_CONTEXT)
    row = await ingress.store.get_event(event.event_id)
    assert row['metadata']['steering']['status'] == 'queued'
    assert row['metadata']['steering']['recovery_run_id'] == 'replacement'


@pytest.mark.asyncio
async def test_blank_messages_are_not_absorbed_as_steering(ingress):
    event = ingress.event.model_copy(deep=True)
    event.input.text = '  \n\t'
    event.input.contents = []
    event.input.attachments = []
    assert not await ingress.orchestrator.try_claim_steering_from_event(event, ingress.binding, TEST_CONTEXT)
    assert not await ingress.pull(True)
    assert await ingress.store.get_event(event.event_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['file_url', 'file_base64', 'image_url', 'image_base64'])
async def test_structured_media_followup_cannot_be_injected_into_another_run(ingress, source):
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    host = ingress.orchestrator
    host.interaction_manager.waiting_run_ids = lambda: {'different-run'}
    media = {
        'file_url': ContentElement.from_file_url('https://example.invalid/new', 'new.txt'),
        'file_base64': ContentElement.from_file_base64('bmV3', 'new.txt'),
        'image_url': ContentElement.from_image_url('https://example.invalid/new.png'),
        'image_base64': ContentElement.from_image_base64('cG5n'),
    }[source]
    event = ingress.event.model_copy(deep=True)
    event.input.attachments = []
    event.input.contents = [ContentElement.from_text('use this revision'), media]
    assert not await host.try_claim_steering_from_event(event, ingress.binding, TEST_CONTEXT)
    assert not await ingress.pull(True)
    assert await ingress.store.get_event(event.event_id) is None
    # Leave the original intact for admission into a fresh Run.
    assert event.input.contents[-1] == media
