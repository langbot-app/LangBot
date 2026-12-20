"""Blocking interaction and callback authorization tests."""

import asyncio
import copy
import time
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionDeliveryCapabilities,
    InteractionHandle,
    InteractionRequest,
)
from langbot.pkg.agent.runner.interaction_manager import InteractionManager
from langbot.pkg.agent.runner.interaction_store import (
    InteractionAlreadySubmittedError,
    InteractionExpiredError,
    InteractionNotFoundError,
    InteractionScopeError,
    InteractionStore,
)
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime


@pytest.mark.parametrize('changed_config', ['_raw_pipeline_config', 'pipeline_config'])
@pytest.mark.parametrize('coerced', [False, True])
def test_pipeline_interaction_admission_with_bot_policy(changed_config, coerced):
    runner = 'plugin:test/Runner/default'
    raw_db_config = {'ai': {'runner': {'id': runner}}, 'output': {'misc': {'failure-hint': 'pipeline hint'}}}
    query = SimpleNamespace(pipeline_uuid='pipeline-1', session=SimpleNamespace(using_conversation=object()))
    policy = MessagePolicyRuntime(None, {'output': {'misc': {'failure-hint': 'bot hint'}}})
    raw_db_config['ai']['runner']['expire-time'] = '60'
    runtime_config = copy.deepcopy(raw_db_config)
    if coerced:
        query._raw_pipeline_config = copy.deepcopy(raw_db_config)
        runtime_config['ai']['runner']['expire-time'] = 60
    policy.attach(query, runtime_config)
    assert query.pipeline_config['ai']['runner']['expire-time'] == runtime_config['ai']['runner']['expire-time']
    assert query.pipeline_config['output']['misc']['failure-hint'] == 'bot hint'

    admission = InteractionManager._pipeline_tool_admission(
        {'execution_query': query}, {'processor_type': 'pipeline', 'processor_id': 'pipeline-1'}, runner
    )
    assert admission['expected_config'] == raw_db_config
    assert admission['authority_check']() is True

    getattr(query, changed_config)['output']['misc']['failure-hint'] = 'changed hint'
    assert admission['authority_check']() is False


def _session():
    return {
        'run_id': 'run-1',
        'runner_id': 'plugin:test/Runner/default',
        'runtime_context': {'deadline_at': time.time() + 300},
        'authorization': {
            'binding_id': 'binding-1',
            'processor_type': 'agent',
            'processor_id': 'agent-1',
            'bot_id': 'bot-1',
            'workspace_id': 'workspace-1',
            'thread_id': None,
            'interactions_enabled': True,
            'interactions_authorized': True,
            'platform_context': {
                'actor': {'actor_id': 'user-1'},
                'delivery': {'reply_target': {'target_type': 'group', 'target_id': 'chat-1'}},
            },
        },
    }


def _request(**changes):
    return {
        'interaction_id': 'approval',
        'title': 'Approve?',
        'actions': [{'id': 'yes', 'label': 'Yes'}, {'id': 'no', 'label': 'No'}],
        **changes,
    }


class Adapter:
    def __init__(self, native=True):
        self.native = native
        self.sent = asyncio.Event()
        self.token = None
        self.updates = []
        self.messages = []

    def get_supported_apis(self):
        return ['send_interaction', 'update_interaction', 'send_message'] if self.native else ['send_message']

    def get_interaction_capabilities(self):
        return InteractionDeliveryCapabilities(
            field_types=['text', 'select'] if self.native else [],
            action_styles=['default', 'primary'] if self.native else [],
            max_fields=8 if self.native else None,
            max_actions=6 if self.native else None,
            supports_updates=self.native,
        )

    async def send_interaction(self, target_type, target_id, request, callback_token, reply_to=None):
        self.token = callback_token
        self.sent.set()
        return InteractionHandle(message_id='card-1')

    async def update_interaction(self, handle, state, submission=None):
        self.updates.append(state)
        return handle

    async def send_message(self, target_type, target_id, message):
        self.messages.append(str(message))
        self.sent.set()


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "interactions.db"}')
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield InteractionStore(engine)
    await engine.dispose()


async def _start(
    manager, adapter, *, request=None, session=None, timeout=30, responders='actor', on_unsupported='error'
):
    # SQLite admission precedes delivery. Allow for CI scheduling without
    # turning a failed request into a timeout waiting for an unsent card.
    task = asyncio.create_task(
        manager.request_interaction(
            session=session if session is not None else _session(),
            adapter=adapter,
            request_payload=request or _request(),
            timeout=timeout,
            on_unsupported=on_unsupported,
            responders=responders,
        )
    )
    sent = asyncio.create_task(adapter.sent.wait())
    try:
        await asyncio.wait({task, sent}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            await task
            pytest.fail('Interaction finished before a response could be submitted')
        assert sent.done(), 'Adapter did not send the interaction within 10 seconds'
        return task
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    finally:
        sent.cancel()
        await asyncio.gather(sent, return_exceptions=True)


@pytest.mark.asyncio
async def test_start_surfaces_admission_failure(store, monkeypatch):
    async def fail(**kwargs):
        raise RuntimeError('admission failed')

    monkeypatch.setattr(store, 'create_request', fail)
    with pytest.raises(RuntimeError, match='admission failed'):
        await _start(InteractionManager(SimpleNamespace(), store=store), Adapter())


def _callback(token, **overrides):
    return {
        **dict(
            callback_token=token,
            submission={'action_ref': 0},
            bot_id='bot-1',
            conversation_id='group_chat-1',
            actor_id='user-1',
        ),
        **overrides,
    }


@pytest.mark.asyncio
async def test_callback_is_single_use_and_stays_in_same_run(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(manager, adapter)
    record = await manager.consume_callback(**_callback(adapter.token, submission={'action_ref': 0, 'action_id': 'no'}))
    assert record['run_id'] == 'run-1'
    assert manager.wake_waiter(record, 'user-1')
    assert (await task)['submission']['action_id'] == 'yes'
    assert adapter.updates == ['submitted']
    with pytest.raises(InteractionAlreadySubmittedError):
        await manager.consume_callback(**_callback(adapter.token))


@pytest.mark.asyncio
async def test_forged_token_actor_and_conversation_do_not_consume(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(manager, adapter)
    with pytest.raises(InteractionNotFoundError):
        await manager.consume_callback(**_callback('forged'))
    for override in ({'actor_id': 'attacker'}, {'conversation_id': 'group-other'}, {'bot_id': 'bot-other'}):
        with pytest.raises(InteractionScopeError):
            await manager.consume_callback(**_callback(adapter.token, **override))
    assert (await store.get_request('run-1', 'approval'))['status'] == 'pending'
    record = await manager.consume_callback(**_callback(adapter.token))
    assert manager.wake_waiter(record, 'user-1')
    await task


@pytest.mark.asyncio
async def test_responder_list_rejects_other_actor_before_consuming(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(manager, adapter, responders=['user-1'])
    with pytest.raises(ValueError, match='allowed responder'):
        await manager.consume_callback(**_callback(adapter.token, actor_id='attacker'))
    assert (await store.get_request('run-1', 'approval'))['status'] == 'pending'
    record = await manager.consume_callback(**_callback(adapter.token))
    assert manager.wake_waiter(record, 'user-1')
    await task


@pytest.mark.asyncio
async def test_restart_cancels_pending_and_old_callback_expires(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(manager, adapter)
    assert await store.cancel_orphaned_pending(set()) == 1
    assert (await store.get_request('run-1', 'approval'))['status'] == 'cancelled'
    with pytest.raises(InteractionExpiredError):
        await manager.consume_callback(**_callback(adapter.token))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_human_wait_pauses_runner_budget(store, monkeypatch, cancel):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    session = _session()
    now = time.time()
    runtime = session['runtime_context'] = {'deadline_at': now + 30, 'hard_deadline_at': now + 1800}
    elapsed = 0
    clock = SimpleNamespace(time=time.time, monotonic=lambda: elapsed)
    monkeypatch.setattr('langbot.pkg.agent.runner.interaction_manager.time', clock)
    task = await _start(manager, adapter, session=session, timeout=3600)
    assert runtime['deadline_at'] == now + 3660
    elapsed = 2400
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        record = await manager.consume_callback(**_callback(adapter.token))
        assert manager.wake_waiter(record, 'user-1')
        assert (await task)['deadline_at'] == now + 2430
    assert runtime == {'deadline_at': now + 2430, 'hard_deadline_at': now + 4200}


@pytest.mark.asyncio
async def test_timeout_updates_card(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    result = await manager.request_interaction(
        session=_session(),
        adapter=adapter,
        request_payload=_request(),
        timeout=0.01,
        on_unsupported='error',
        responders='actor',
    )
    assert result['status'] == 'timeout'
    assert adapter.updates == ['expired']


@pytest.mark.asyncio
@pytest.mark.parametrize('policy', ['degrade', 'error'])
async def test_multi_field_form_never_splits_into_text_questions(store, policy):
    adapter = Adapter(native=False)
    manager = InteractionManager(SimpleNamespace(), store=store)
    result = await manager.request_interaction(
        session=_session(),
        adapter=adapter,
        request_payload=_request(
            actions=[],
            fields=[
                {'id': 'first', 'label': 'First', 'type': 'text'},
                {'id': 'second', 'label': 'Second', 'type': 'text'},
            ],
        ),
        timeout=1,
        on_unsupported=policy,
        responders='actor',
    )
    assert result['unsupported']
    assert adapter.messages == []


@pytest.mark.asyncio
async def test_visual_degradation_keeps_native_form(store):
    adapter = Adapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(
        manager,
        adapter,
        request=_request(
            actions=[],
            fields=[
                {'id': 'name', 'label': 'Name', 'type': 'text', 'placeholder': 'Your name', 'default': 'Alex'},
            ],
        ),
    )
    record = await store.get_request('run-1', 'approval')
    assert record['request']['fields'][0]['placeholder'] is None
    assert record['request']['fields'][0]['default'] is None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize('policy', ['error', 'degrade'])
def test_structural_policy_and_visual_degradation_are_independent(policy):
    capabilities = InteractionDeliveryCapabilities(
        field_types=['text'],
        action_styles=['default'],
        max_fields=8,
        max_actions=2,
        text_fallback=True,
        supports_markdown=False,
    )
    structural = InteractionRequest.model_validate(
        _request(
            actions=[],
            fields=[{'id': 'count', 'label': 'Count', 'type': 'number'}],
        )
    )
    _, _, use_text, issues = InteractionManager._normalize_request(structural, capabilities, policy)
    if policy == 'error':
        assert use_text is False
        assert issues == [{'path': 'fields[0].type', 'reason': 'unsupported_field_type'}]
    else:
        assert use_text is True
        assert issues == []

    visual = InteractionRequest.model_validate(
        _request(
            description='**Approve**',
            actions=[{'id': 'yes', 'label': 'Yes', 'style': 'primary'}],
        )
    )
    normalized, degraded, use_text, issues = InteractionManager._normalize_request(visual, capabilities, policy)
    assert not use_text and not issues
    assert normalized.actions[0].style == 'default'
    assert {(item['path'], item['reason']) for item in degraded} == {
        ('actions[0].style', 'unsupported_style'),
        ('description', 'unsupported_markdown'),
    }


class LegacyAdapter:
    """A pkg/platform/sources adapter: no interaction APIs at all (HTTP Bot, OneBot)."""

    def __init__(self):
        self.sent = asyncio.Event()
        self.messages = []

    def get_supported_apis(self):
        return ['send_message']

    async def send_message(self, target_type, target_id, message):
        self.messages.append(str(message))
        self.sent.set()


@pytest.mark.asyncio
async def test_legacy_adapter_without_capabilities_uses_text_fallback(store):
    adapter = LegacyAdapter()
    manager = InteractionManager(SimpleNamespace(), store=store)
    task = await _start(
        manager, adapter, request=_request(fallback_text='Approve the request?'), on_unsupported='degrade'
    )
    assert 'Approve the request?' in adapter.messages[0]
    assert '1 Yes / 2 No' in adapter.messages[0]

    consumed = await manager.consume_text_message(
        workspace_id='workspace-1',
        bot_id='bot-1',
        conversation_id='group_chat-1',
        actor_id='user-1',
        text='2',
    )

    assert consumed
    result = await asyncio.wait_for(task, 10)
    assert result['status'] == 'submitted'
    assert result['submission']['action_id'] == 'no'


@pytest.mark.asyncio
@pytest.mark.parametrize('ordinary', [True, False])
async def test_interrupted_card_helps_original_user_without_replaying_submission(store, ordinary):
    from unittest.mock import AsyncMock

    from langbot.pkg.platform.botmgr import RuntimeBot
    from langbot_plugin.api.entities.builtin.platform.events import InteractionCallbackEvent

    request = (
        _request(title='Trip', actions=[], fields=[{'id': 'where', 'type': 'text', 'label': 'Destination?'}])
        if ordinary
        else _request(kind='confirmation')
    )
    adapter = Adapter()
    task = await _start(InteractionManager(SimpleNamespace(), store=store), adapter, request=request)
    await store.cancel_orphaned_pending(set())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    bot = object.__new__(RuntimeBot)
    bot.bot_entity = SimpleNamespace(uuid='bot-1')
    bot.workspace_uuid = 'workspace-1'
    bot.ap = SimpleNamespace(
        agent_run_orchestrator=SimpleNamespace(interaction_manager=InteractionManager(SimpleNamespace(), store=store)),
        _message_language_cache={'workspace-1': ('zh_Hans', time.monotonic() + 60)},
    )
    adapter.update_interaction = AsyncMock()
    event = InteractionCallbackEvent(
        adapter_name='lark-omni',
        callback_token=adapter.token,
        target_type='group',
        target_id='chat-1',
        actor_id='user-1',
        action_id=None if ordinary else 'yes',
        values={'where': 'private answer'} if ordinary else {},
    )
    await bot._handle_interaction_submission(event.model_copy(update={'actor_id': 'other'}), adapter)
    adapter.update_interaction.assert_not_awaited()
    await bot._handle_interaction_submission(event, adapter)
    handle, status = adapter.update_interaction.await_args.args
    assert status == 'expired'
    title = handle.context['request']['title']
    assert 'private answer' not in title
    if ordinary:
        assert 'Destination?' in title and '新消息' in title
    else:
        assert '本次回答未生效' in title and '新消息' not in title
    record = await store.get_request('run-1', request['interaction_id'])
    assert record['status'] == 'cancelled' and record['submission'] is None
    assert record['request']['title'] == request['title']
