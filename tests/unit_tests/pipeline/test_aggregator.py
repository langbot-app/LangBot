"""Delivery boundaries for debounce windows, routing and shutdown."""

import asyncio
import contextvars
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.persistence.mgr import PersistenceManager, PersistenceMode
from langbot.pkg.persistence.tenant_uow import PersistenceScope
from langbot.pkg.pipeline.aggregator import MAX_BUFFER_MESSAGES, MessageAggregator, PendingMessage
from langbot.pkg.pipeline.pool import ExecutionContextMismatchError, ExecutionContextRequiredError
from langbot.pkg.workspace.errors import WorkspaceGenerationMismatchError
from unit_tests.pipeline.scheduling import SCOPE, make_app, message


def policy(enabled=True, delay=10):
    return {'trigger': {'message-aggregation': {'enabled': enabled, 'delay': delay}}}


def inbox(app, *, routes=(), default=True, delay=10):
    entity = SimpleNamespace(message_policy=policy(default, delay), event_bindings=list(routes))
    bot = SimpleNamespace(bot_entity=entity)
    app.platform_mgr = SimpleNamespace(find_runtime_bot=lambda *_: bot)
    return MessageAggregator(app)


def scoped(text, context=SCOPE, **fields):
    return {
        **message(text),
        'execution_context': context,
        'bot_uuid': context.bot_uuid,
        'pipeline_uuid': context.pipeline_uuid,
        **fields,
    }


async def test_only_routed_chat_messages_wait_for_aggregation():
    app = make_app()
    aggregator = inbox(
        app,
        default=False,
        routes=[
            {'id': 'collect', 'target_type': 'pipeline', 'target_uuid': 'chat', 'policy': policy(True)},
            {'id': 'immediate', 'target_type': 'pipeline', 'target_uuid': 'chat', 'policy': policy(False)},
            {'id': 'independent', 'target_type': 'pipeline', 'target_uuid': 'chat', 'policy': policy(True)},
        ],
    )
    await aggregator.add_message(**message('first'), route_id='collect')
    await aggregator.add_message(**message('other'), route_id='independent')
    await aggregator.add_message(**message('now'), route_id='immediate')
    await aggregator.add_message(**message('last'), route_id='collect', routed_by_rule=True)
    [immediate] = app.query_pool.queries
    assert str(immediate.message_chain) == 'now'
    assert immediate.variables['_message_route_id'] == 'immediate'
    await aggregator.flush_all()
    await aggregator.flush_all()
    assert len(app.query_pool.queries) == 3
    delivered = {q.variables['_message_route_id']: q for q in app.query_pool.queries}
    assert str(delivered['collect'].message_chain) == 'first\nlast'
    assert delivered['collect'].variables['_routed_by_rule'] is True
    assert str(delivered['independent'].message_chain) == 'other'


async def test_control_callback_bypasses_neighbors_without_losing_its_payload():
    app = make_app()
    aggregator = inbox(app)
    await aggregator.add_message(**message('chat'))
    await aggregator.add_message(**message('confirm'), variables={'form': {'id': 'approval'}})
    [callback] = app.query_pool.queries
    assert str(callback.message_chain) == 'confirm'
    assert callback.variables['form'] == {'id': 'approval'}
    await aggregator.flush_all()
    assert [str(q.message_chain) for q in app.query_pool.queries] == ['confirm', 'chat']


async def test_missing_policy_or_messaging_target_does_not_buffer():
    app = make_app()
    await MessageAggregator(app).add_message(**message('unknown'))
    await inbox(app).add_message(**scoped('unrouted', replace(SCOPE, pipeline_uuid=None)))
    assert [str(q.message_chain) for q in app.query_pool.queries] == ['unknown', 'unrouted']


@pytest.mark.parametrize('raw,seconds', [(0.5, 1.0), ('2', 2.0), (15, 10.0), ('invalid', 1.5)])
async def test_debounce_bounds_and_invalid_setting_fallback(raw, seconds):
    # Check the policy rule directly so the upper bound does not cost a ten second sleep.
    aggregator = inbox(make_app(), delay=raw)
    assert await aggregator._get_aggregation_config(SCOPE, 'chat', bot_uuid='bot') == (True, seconds)


async def test_full_batch_is_visible_immediately_and_drain_only_delivers_the_remainder():
    app = make_app()
    aggregator = inbox(app)
    lines = [str(i) for i in range(MAX_BUFFER_MESSAGES)]
    for text in lines[:-1]:
        await aggregator.add_message(**message(text))
    assert not app.query_pool.queries
    await aggregator.add_message(**message(lines[-1]))
    [full] = app.query_pool.queries
    assert str(full.message_chain) == '\n'.join(lines)
    assert (full.bot_uuid, full.pipeline_uuid, full.workspace_uuid) == ('bot', 'chat', 'workspace')
    await aggregator.add_message(**message('remainder'))
    await aggregator.flush_all()
    assert [str(q.message_chain) for q in app.query_pool.queries] == ['\n'.join(lines), 'remainder']


async def test_group_members_aggregate_independently_in_one_shared_chat():
    app = make_app()
    aggregator = inbox(app)
    for sender, text in [(1, 'one'), (2, 'two'), (1, 'three')]:
        await aggregator.add_message(**message(text, group=True, sender=sender))
    # A private chat with the same numeric launcher is a separate conversation.
    await aggregator.add_message(**message('direct', sender=10))
    await aggregator.flush_all()
    assert sorted((q.launcher_id, q.sender_id, str(q.message_chain)) for q in app.query_pool.queries) == [
        (10, 1, 'one\nthree'),
        (10, 2, 'two'),
        (10, 10, 'direct'),
    ]


async def test_one_launcher_in_multiple_workspaces_and_bots_keeps_each_destination():
    app = make_app()

    async def binding(workspace_uuid, *, expected_generation):
        return replace(SCOPE, workspace_uuid=workspace_uuid, placement_generation=expected_generation)

    app.workspace_service.get_execution_binding = binding
    aggregator = inbox(app)
    for text, scope in [
        ('one', SCOPE),
        ('other workspace', replace(SCOPE, workspace_uuid='east')),
        ('other bot', replace(SCOPE, bot_uuid='other')),
        ('two', SCOPE),
    ]:
        await aggregator.add_message(**scoped(text, scope))
    await aggregator.flush_all()
    assert sorted((q.workspace_uuid, q.bot_uuid, str(q.message_chain)) for q in app.query_pool.queries) == [
        ('east', 'bot', 'other workspace'),
        ('workspace', 'bot', 'one\ntwo'),
        ('workspace', 'other', 'other bot'),
    ]


async def test_workspace_and_global_limits_bypass_only_new_windows_and_recover_after_drain():
    app = make_app()
    app.instance_config.data['concurrency'].update(pending_queries=2, pending_queries_per_workspace=1)

    async def binding(workspace_uuid, *, expected_generation):
        return replace(SCOPE, workspace_uuid=workspace_uuid, placement_generation=expected_generation)

    app.workspace_service.get_execution_binding = binding
    aggregator = inbox(app)
    await aggregator.add_message(**message('one'))
    await aggregator.add_message(**message('local overflow', sender=8))
    await aggregator.add_message(**scoped('east', replace(SCOPE, workspace_uuid='east')))
    await aggregator.add_message(**scoped('global overflow', replace(SCOPE, workspace_uuid='west')))
    await aggregator.add_message(**message('two'))
    assert [str(q.message_chain) for q in app.query_pool.queries] == ['local overflow', 'global overflow']
    await aggregator.flush_all()
    assert sorted(str(q.message_chain) for q in app.query_pool.queries[2:]) == ['east', 'one\ntwo']
    await aggregator.add_message(**message('new'))
    assert len(app.query_pool.queries) == 4
    await aggregator.flush_all()
    assert str(app.query_pool.queries[-1].message_chain) == 'new'


async def test_admission_does_not_scan_buffers_across_workspaces():
    class NoScan(dict):
        def __iter__(self):
            raise AssertionError('admission scanned all buffers')

        items = values = __iter__

    app = make_app()
    aggregator = inbox(app)
    await aggregator.add_message(**message('first'))
    original = aggregator.buffers
    aggregator.buffers = NoScan(original)
    try:
        await aggregator.add_message(**message('second', sender=9))
    finally:
        aggregator.buffers = aggregator.buffers.copy()
        await aggregator.flush_all()
    assert sorted(str(q.message_chain) for q in app.query_pool.queries) == ['first', 'second']


async def test_missing_context_and_cross_scope_merge_are_rejected():
    app = make_app()
    aggregator = inbox(app)
    fields = message()
    fields['execution_context'] = None
    with pytest.raises(ExecutionContextRequiredError):
        await aggregator.add_message(**fields)
    other = replace(SCOPE, workspace_uuid='other')
    first = PendingMessage(**message('first'))
    second = PendingMessage(**scoped('second', other))
    with pytest.raises(ExecutionContextMismatchError):
        aggregator._merge_messages([first, second])
    await aggregator.add_message(**message('first'))
    # Even a stale timer with the right key must not claim another scope.
    [key] = aggregator.buffers
    with pytest.raises(ExecutionContextMismatchError):
        await aggregator._flush_buffer(key, other)
    await aggregator.flush_all()
    assert [str(q.message_chain) for q in app.query_pool.queries] == ['first']


async def test_timer_uses_a_fresh_cloud_transaction_and_discards_only_moved_work(tmp_path):
    app = make_app()
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "timers.db"}')
    db = app.persistence_mgr = PersistenceManager(app, mode=PersistenceMode.CLOUD_RUNTIME)
    db.db = SimpleNamespace(get_engine=lambda: engine)
    aggregator = inbox(app, delay=1)
    local = contextvars.ContextVar('request', default=None)
    observed = {}
    completed = asyncio.Event()

    async def binding(workspace_uuid, *, expected_generation):
        observed[workspace_uuid] = (
            local.get(),
            db.current_scope(),
            db.current_session() is not None,
            expected_generation,
        )
        if len(observed) == 2:
            completed.set()
        if workspace_uuid == 'moved':
            raise WorkspaceGenerationMismatchError('moved')
        return SCOPE

    app.workspace_service.get_execution_binding = binding
    token = local.set('old request')
    try:
        await aggregator.add_message(**message('one'))
        await aggregator.add_message(**message('two'))
        await aggregator.add_message(
            **scoped('discard', replace(SCOPE, workspace_uuid='moved', placement_generation=3))
        )
        await asyncio.wait_for(completed.wait(), timeout=5)
        await aggregator.flush_all()
        assert observed == {
            'workspace': (None, PersistenceScope.workspace('workspace'), True, 1),
            'moved': (None, PersistenceScope.workspace('moved'), True, 3),
        }
        [delivered] = app.query_pool.queries
        assert (delivered.workspace_uuid, str(delivered.message_chain)) == ('workspace', 'one\ntwo')
    finally:
        local.reset(token)
        await aggregator.flush_all()
        await engine.dispose()
