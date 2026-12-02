"""Migration must not abandon native or durable human-input requests."""

import copy
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa

from tests.unit_tests.api.service import test_pipeline_migration as existing
from tests.unit_tests.api.service.test_pipeline_migration import (
    context,
    selection,
    execute,
    rows,
    WS,
    OTHER,
    SOURCE,
)
from langbot.pkg.entity.persistence.agent_interaction import AgentInteraction

env = existing.env
NATIVE = 'langbot.pkg.provider.runners.difysvapi'


async def add_request(env, status='pending', workspace=WS, pipeline='one'):
    async with env.engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentInteraction).values(
                interaction_id='form',
                run_id=f'{workspace}-{pipeline}-{status}',
                binding_id='binding',
                runner_id='plugin:langbot-team/DifyAgent/default',
                processor_type='pipeline',
                processor_id=pipeline,
                workspace_id=workspace,
                status=status,
                request_json='{"secret":"private-form"}',
                callback_token_hash=f'{workspace}-{pipeline}-{status}',
            )
        )


def native(monkeypatch, workspace=WS, pipeline='one', instance='instance'):
    forms = {
        (instance, workspace, 1, 'bot', pipeline, 'adapter', 'person', 'actor'): {
            'private-token': {'inputs': {'secret': 'private-form'}}
        }
    }
    monkeypatch.setitem(sys.modules, NATIVE, NS(_PENDING_FORMS=forms))
    return forms


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'durable'])
async def test_pending_preview_readonly_secret_free(env, monkeypatch, source):
    cache = native(monkeypatch) if source == 'native' else None
    if source == 'durable':
        await add_request(env)
    before = copy.deepcopy(cache)
    writes = []

    def observe(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')):
            writes.append(statement)

    sa.event.listen(env.engine.sync_engine, 'before_cursor_execute', observe)
    result = await env.svc.preview(context())
    item = result['items'][0]
    assert item['state'] == 'blocked'
    assert {'code': 'runtime.pending_interaction'} in item['blockers']
    assert item['preview_token'] is None
    assert result['items'][1]['state'] == 'ready'
    assert 'private-' not in str(result)
    assert cache == before and not writes
    env.ap.pipeline_mgr.prepare_pipeline.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('status', ['submitted', 'cancelled', 'expired', 'delivery_failed'])
async def test_terminal_requests_allow_migration(env, status):
    await add_request(env, status)
    task = await execute(env)
    assert task.task_context.metadata['results'][0]['state'] == 'migrated'


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'durable'])
async def test_other_scope_does_not_block(env, monkeypatch, source):
    if source == 'native':
        native(monkeypatch, workspace=OTHER)
    else:
        await add_request(env, workspace=OTHER)
        await add_request(env, pipeline='two')
    task = await execute(env)
    assert task.task_context.metadata['results'][0]['state'] == 'migrated'


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'durable'])
async def test_request_after_preview_stales_token(env, monkeypatch, source):
    body = await selection(env)
    if source == 'native':
        native(monkeypatch)
    else:
        await add_request(env)
    with pytest.raises(env.m.MigrationError, match='preview_stale'):
        await env.svc.execute(context(), body)
    assert not env.ap.task_mgr.tasks


@pytest.mark.asyncio
@pytest.mark.parametrize('source', ['native', 'durable'])
async def test_new_request_during_prepare_prevents_snapshot_and_reset(env, monkeypatch, source):
    conversation = NS(pipeline_uuid='one')
    session = NS(workspace_uuid=WS, instance_uuid='instance', using_conversation=conversation)
    env.ap.sess_mgr.session_list = [session]

    async def prepare(*args):
        if source == 'native':
            native(monkeypatch)
        else:
            await add_request(env)
        return 'candidate'

    env.ap.pipeline_mgr.prepare_pipeline.side_effect = prepare
    task = await execute(env)
    configs, snapshots = await rows(env)
    assert configs['one'] == SOURCE and not snapshots
    assert session.using_conversation is conversation
    assert task.task_context.metadata['results'][0]['state'] == 'stale'
    env.ap.pipeline_mgr.publish_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_activation_boundary_catches_new_request(env, monkeypatch):
    original = env.svc._commit

    async def commit(*args):
        result = await original(*args)
        await add_request(env)
        return result

    monkeypatch.setattr(env.svc, '_commit', commit)
    task = await execute(env)
    assert task.task_context.metadata['results'][0] == {
        'pipeline_uuid': 'one',
        'state': 'activation_pending',
        'code': 'runtime.pending_interaction',
    }
    env.ap.pipeline_mgr.publish_pipeline.assert_not_called()
    _, snapshots = await rows(env)
    assert snapshots[0]['state'] == 'activation_pending'


@pytest.mark.asyncio
async def test_activation_retry_cannot_erase_pending_form(env):
    env.ap.pipeline_mgr.publish_pipeline.side_effect = RuntimeError('activation failed')
    await execute(env)
    body = await selection(env)
    before = await rows(env)
    await add_request(env)
    with pytest.raises(env.m.MigrationError, match='preview_stale'):
        await env.svc.execute(context(), body)
    assert await rows(env) == before
    assert (await env.svc.preview(context()))['items'][0]['state'] == 'blocked'


@pytest.mark.asyncio
async def test_missing_interaction_table_fails_closed(env):
    async with env.engine.begin() as conn:
        await conn.run_sync(lambda c: AgentInteraction.__table__.drop(c))
    result = await env.svc.preview(context())
    assert result['items'][0]['state'] == 'blocked'
    assert {'code': 'runtime.pending_interaction'} in result['items'][0]['blockers']


@pytest.mark.asyncio
async def test_unknown_native_scope_fails_closed_without_payload(env, monkeypatch):
    native(monkeypatch, workspace='')
    result = await env.svc.preview(context())
    assert result['items'][0]['state'] == 'blocked'
    assert 'private-' not in str(result)


@pytest.mark.asyncio
async def test_terminal_state_change_requires_fresh_preview(env):
    await add_request(env, 'submitted')
    body = await selection(env)
    async with env.engine.begin() as conn:
        await conn.execute(sa.update(AgentInteraction).values(status='cancelled'))
    with pytest.raises(env.m.MigrationError, match='preview_stale'):
        await env.svc.execute(context(), body)


@pytest.mark.asyncio
async def test_unsupported_atomic_boundary_not_advertised_ready(env, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='unsupported')))
    monkeypatch.setattr(env.pm, 'execute_async', AsyncMock(return_value=NS(all=lambda: [])))
    _, blocked = await env.svc._interaction_state(context(), 'one')
    assert blocked


@pytest.mark.asyncio
async def test_dialect_guards_propagate_engine_lookup_failure(env, monkeypatch):
    def missing_engine():
        raise AttributeError('engine unavailable')

    monkeypatch.setattr(env.pm, 'get_db_engine', missing_engine)
    with pytest.raises(AttributeError, match='engine unavailable'):
        await env.svc._interaction_state(context(), 'one')
    with pytest.raises(AttributeError, match='engine unavailable'):
        await env.svc._lock(context(), 'one', AsyncMock())


@pytest.mark.asyncio
async def test_lock_rejects_unsupported_dialect_before_for_update(env, monkeypatch):
    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='mysql')))
    session = AsyncMock()

    with pytest.raises(env.m.MigrationError, match='runtime.pending_interaction'):
        await env.svc._lock(context(), 'one', session)

    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_interaction_state_unsupported_boundary_payload_shape(env, monkeypatch):
    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='mysql')))

    state, blocked = await env.svc._interaction_state(context(), 'one')

    assert state == {'boundary': 'unavailable'}
    assert blocked is True


@pytest.mark.asyncio
async def test_interaction_state_query_targets_exact_workspace_scope(env, monkeypatch):
    captured = []
    Row = __import__('collections').namedtuple('Row', 'id status updated_at workspace_id')

    class Result:
        def all(self):
            return [Row('interaction-1', 'submitted', '2026-01-02', WS)]

    async def execute_async(statement, *args, **kwargs):
        captured.append(str(statement.compile(compile_kwargs={'literal_binds': True})))
        return Result()

    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='postgresql')))
    monkeypatch.setattr(env.pm, 'execute_async', execute_async)
    monkeypatch.setattr(env.svc, '_native_interactions', lambda ctx, pipeline: [])

    state, blocked = await env.svc._interaction_state(context(), 'one')

    assert set(state) == {'durable', 'native'}
    assert state['durable'] == [('interaction-1', 'submitted', '2026-01-02', WS)]
    assert blocked is False
    sql = captured[0]
    select_list = sql.split('FROM')[0]
    for column in ('id', 'status', 'updated_at', 'workspace_id'):
        assert f'agent_interaction.{column}' in select_list
    assert 'agent_interaction.workspace_id IS NULL' in sql
    assert "agent_interaction.workspace_id = ''" in sql
    assert 'ORDER BY agent_interaction.id' in sql


@pytest.mark.asyncio
async def test_interaction_state_store_failure_is_unavailable_not_empty(env, monkeypatch):
    async def execute_async(statement, *args, **kwargs):
        raise RuntimeError('store unavailable')

    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='sqlite')))
    monkeypatch.setattr(env.pm, 'execute_async', execute_async)
    monkeypatch.setattr(env.svc, '_native_interactions', lambda ctx, pipeline: [])

    state, blocked = await env.svc._interaction_state(context(), 'one')

    assert state == {'durable': ['unavailable'], 'native': []}
    assert blocked is True


@pytest.mark.asyncio
async def test_interaction_state_only_reads_pipeline_processors(env):
    async with env.engine.begin() as conn:
        await conn.execute(
            sa.insert(AgentInteraction).values(
                interaction_id='other-processor',
                run_id='other-processor-run',
                binding_id='binding',
                runner_id='plugin:langbot-team/DifyAgent/default',
                processor_type='bot',
                processor_id='one',
                workspace_id=WS,
                status='pending',
                request_json='{}',
                callback_token_hash='other-processor-token',
            )
        )

    state, blocked = await env.svc._interaction_state(context(), 'one')

    assert state['durable'] == []
    assert blocked is False


@pytest.mark.asyncio
async def test_interaction_state_treats_null_and_empty_workspace_as_uncertain(env):
    await add_request(env, status='cancelled', workspace=None)
    await add_request(env, status='cancelled', workspace='')

    state, blocked = await env.svc._interaction_state(context(), 'one')

    assert len(state['durable']) == 2
    assert blocked is False


@pytest.mark.asyncio
async def test_lock_statement_scope_contract(env, monkeypatch):
    captured = []

    class Result:
        rowcount = 1

        def scalar_one(self):
            return {}

    class Session:
        async def execute(self, statement):
            captured.append(str(statement.compile(compile_kwargs={'literal_binds': True})))
            return Result()

    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='postgresql')))

    await env.svc._lock(context(), 'one', Session())

    sql = '\n'.join(captured)
    assert 'SELECT users.uuid' in sql
    assert 'SELECT NULL AS anon_1' not in sql
    assert 'SELECT workspaces.' in sql
    assert "users.uuid = 'account'" in sql
    assert "users.uuid != 'account'" not in sql
    assert 'workspaces' in sql
    assert 'workspace_execution_states' in sql
    assert 'workspace_memberships' in sql
    assert 'plugin_settings' in sql
    assert "workspaces.uuid = '00000000-0000-0000-0000-000000000001'" in sql
    assert "workspaces.uuid != '00000000-0000-0000-0000-000000000001'" not in sql
    assert "workspace_execution_states.workspace_uuid = '00000000-0000-0000-0000-000000000001'" in sql
    assert "workspace_execution_states.workspace_uuid != '00000000-0000-0000-0000-000000000001'" not in sql
    assert "workspace_memberships.workspace_uuid = '00000000-0000-0000-0000-000000000001'" in sql
    assert "workspace_memberships.account_uuid = 'account'" in sql
    assert "plugin_settings.workspace_uuid = '00000000-0000-0000-0000-000000000001'" in sql


@pytest.mark.asyncio
async def test_lock_rejection_message_is_stable(env, monkeypatch):
    monkeypatch.setattr(env.pm, 'get_db_engine', lambda: NS(dialect=NS(name='mysql')))
    session = AsyncMock()

    with pytest.raises(env.m.MigrationError) as excinfo:
        await env.svc._lock(context(), 'one', session)

    assert str(excinfo.value) == 'runtime.pending_interaction'


@pytest.mark.asyncio
async def test_native_form_arriving_during_cas_rolls_back(env, monkeypatch):
    original = env.pm.execute_async

    async def execute_sql(statement, *args, **kwargs):
        result = await original(statement, *args, **kwargs)
        if isinstance(statement, sa.sql.dml.Insert) and statement.table.name == 'pipeline_migration_snapshots':
            native(monkeypatch)
        return result

    monkeypatch.setattr(env.pm, 'execute_async', execute_sql)
    await execute(env)
    configs, snapshots = await rows(env)
    assert configs['one'] == SOURCE and not snapshots
    env.ap.pipeline_mgr.publish_pipeline.assert_not_called()
