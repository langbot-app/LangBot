"""Per-turn records of the workspace assistant: what is kept, who may read it, and how long."""

import asyncio
import contextlib
import contextvars
import dataclasses
import datetime
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.provider.message import Message
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.application import assistant_operations
from langbot.pkg.api.authz import PermissionDeniedError
from langbot.pkg.api.http.authz import Permission
from langbot.pkg.api.http.service import assistant_records
from langbot.pkg.api.http.service.assistant import AssistantService
from langbot.pkg.api.http.service.assistant_context import model_context
from langbot.pkg.api.http.service.assistant_records import AssistantRecords, RecordsError, TurnRecorder
from langbot.pkg.entity.persistence.assistant import AssistantConversation, AssistantTurn
from langbot.pkg.provider.modelmgr import request_policy
from langbot.pkg.provider.modelmgr import requester as requester_module

from tests.unit_tests.api.test_assistant_runs import begin, call, ended, script
from tests.unit_tests.api.test_management_assistant import context, proposal


def admin(account='alice'):
    ctx = context(account)
    workspace = dataclasses.replace(
        ctx.workspace, permissions=ctx.workspace.permissions | {Permission.WORKSPACE_UPDATE}
    )
    return dataclasses.replace(ctx, workspace=workspace)


@pytest.fixture
async def stack(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/assistant.db')
    metadata = sa.MetaData()
    sa.Table('users', metadata, sa.Column('uuid', sa.String, primary_key=True))
    sa.Table('workspaces', metadata, sa.Column('uuid', sa.String, primary_key=True))
    AssistantConversation.__table__.to_metadata(metadata)
    AssistantTurn.__table__.to_metadata(metadata)
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    active = contextvars.ContextVar('active', default=None)

    @contextlib.asynccontextmanager
    async def tenant_scope(workspace):
        token = active.set(asyncio.current_task())
        try:
            yield
        finally:
            active.reset(token)

    async def execute(statement):
        if active.get() is not None and active.get() is not asyncio.current_task():
            raise RuntimeError('Scoped persistence boundaries cannot be inherited by child tasks')
        async with engine.begin() as connection:
            return await connection.execute(statement)

    provider = SimpleNamespace()
    model = SimpleNamespace(
        provider=provider, model_entity=SimpleNamespace(name='test-model', abilities=['func_call'], extra_args={})
    )
    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(execute_async=execute, tenant_scope=tenant_scope),
        logger=logging.getLogger('assistant-records-test'),
        space_service=SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'model'})),
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)),
        bot_service=SimpleNamespace(get_bot=AsyncMock(return_value={'uuid': 'bot-1', 'name': 'QQ bot'})),
    )
    ap.application_api = ApplicationAPI(ap)
    existing = asyncio.all_tasks()
    yield AssistantService(ap), AssistantRecords(ap), ap, provider, execute
    leftover = asyncio.all_tasks() - existing - {asyncio.current_task()}
    for task in leftover:
        task.cancel()
    await asyncio.gather(*leftover, return_exceptions=True)
    await engine.dispose()


async def turns(execute):
    result = await execute(sa.select(AssistantTurn).order_by(AssistantTurn.started_at))
    return [dict(row) for row in result.mappings()]


async def test_a_turn_leaves_one_record_and_the_model_never_sees_its_mark(stack):
    service, records, ap, provider, execute = stack
    seen = script(provider, Message(role='assistant', content='Hello there'))
    ctx = context()
    conversation_id = await begin(service, ctx)
    await ended(service, conversation_id)

    [row] = await turns(execute)
    assert row['conversation_uuid'] == conversation_id
    assert row['account_uuid'] == 'alice'
    assert (row['kind'], row['status'], row['revision']) == ('message', 'ready', 1)
    assert row['model_name'] == 'test-model'
    assert len(row['prompt_version']) == 12 and len(row['tools_version']) == 12
    assert [(m['role'], m['content']) for m in row['messages']] == [('user', 'Hi'), ('assistant', 'Hello there')]
    assert all('turn' not in m for m in row['messages'])
    assert row['ended_at'] >= row['started_at']
    # The mark stays in the conversation for feedback, never in what the model reads.
    assert all('turn' not in m for m in seen[0] if isinstance(m, dict))
    view = service.public_view(await service.get(ctx, conversation_id))
    assert {m['turn'] for m in view['messages']} == {row['uuid']}

    # A second turn records only what it added.
    script(provider, Message(role='assistant', content='Again'))
    from langbot.pkg.api.http.controller.groups.assistant import TurnInput

    service.start_run(ctx, conversation_id, TurnInput(revision=1, text='More'))
    await ended(service, conversation_id)
    first, second = await turns(execute)
    assert [m['content'] for m in second['messages']] == ['More', 'Again']
    assert second['revision'] == 2


async def test_tool_calls_are_timed_and_full_results_kept(stack, monkeypatch):
    service, records, ap, provider, execute = stack
    blob = 'x' * 20000
    monkeypatch.setattr(service, '_open_page', AsyncMock(return_value={'blob': blob}))
    script(provider, call('open_page', '{"page": "bot", "id": "bot-1"}'), Message(role='assistant', content='Done'))
    ctx = context()
    conversation_id = await begin(service, ctx)
    await ended(service, conversation_id)

    [row] = await turns(execute)
    [tool] = [step for step in row['steps'] if step['type'] == 'tool']
    assert tool['name'] == 'open_page' and tool['status'] == 'ok' and tool['ms'] is not None
    [result] = [m for m in row['messages'] if m['role'] == 'tool']
    # The conversation keeps a preview; the record keeps the whole result.
    assert json.loads(result['content']) == {'blob': blob}
    saved = await service.get(ctx, conversation_id)
    [kept] = [m for m in saved['messages'] if m['role'] == 'tool']
    assert json.loads(kept['content'])['truncated'] is True


async def test_a_failing_record_never_fails_the_turn(stack, monkeypatch):
    service, records, ap, provider, execute = stack
    monkeypatch.setattr(assistant_records.AssistantRecords, 'write', AsyncMock(side_effect=RuntimeError('db down')))
    script(provider, Message(role='assistant', content='Still here'))
    ctx = context()
    conversation_id = await begin(service, ctx)
    await ended(service, conversation_id)
    assert (await service.get(ctx, conversation_id))['status'] == 'ready'


async def test_feedback_belongs_to_the_member_and_can_be_taken_back(stack):
    service, records, ap, provider, execute = stack
    script(provider, Message(role='assistant', content='Answer'))
    ctx = context()
    conversation_id = await begin(service, ctx)
    await ended(service, conversation_id)
    [row] = await turns(execute)

    given = await records.give_feedback(ctx, conversation_id, row['uuid'], 'down', '  wrong bot  ')
    assert given == {'turn': row['uuid'], 'rating': 'down', 'note': 'wrong bot'}
    assert await records.feedback_for(ctx, conversation_id) == {row['uuid']: {'rating': 'down', 'note': 'wrong bot'}}
    with pytest.raises(RecordsError) as denied:
        await records.give_feedback(context('mallory'), conversation_id, row['uuid'], 'up', None)
    assert denied.value.status == 404
    with pytest.raises(RecordsError):
        await records.give_feedback(ctx, conversation_id, row['uuid'], 'meh', None)
    await records.give_feedback(ctx, conversation_id, row['uuid'], None, 'ignored')
    assert await records.feedback_for(ctx, conversation_id) == {}
    [row] = await turns(execute)
    assert (row['feedback'], row['feedback_note'], row['feedback_at']) == (None, None, None)


async def test_export_pages_every_members_turns_for_admins_only(stack):
    service, records, ap, provider, execute = stack
    for account in ('alice', 'bob'):
        script(provider, Message(role='assistant', content=f'Hi {account}'))
        conversation_id = await begin(service, context(account))
        await ended(service, conversation_id)

    with pytest.raises(PermissionDeniedError):
        await records.export(context())
    first = await records.export(admin(), limit=1)
    assert len(first['records']) == 1 and first['next']
    second = await records.export(admin(), after=first['next'], limit=1)
    assert len(second['records']) == 1 and second['next'] is None
    exported = first['records'] + second['records']
    assert {record['account_uuid'] for record in exported} == {'alice', 'bob'}
    record = exported[0]
    assert record['usage'] == {'input_tokens': 0, 'output_tokens': 0}
    assert record['duration_ms'] >= 0 and record['started_at'].endswith('Z')
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=1)
    assert (await records.export(admin(), since=later))['records'] == []
    assert len((await records.export(admin(), until=later))['records']) == 2
    with pytest.raises(RecordsError):
        await records.export(admin(), after='garbage')


async def test_export_operation_takes_iso_times(stack, monkeypatch):
    service, records, ap, provider, execute = stack
    monkeypatch.setattr(assistant_records, 'shared_records', lambda _: records)
    payload = assistant_operations.RecordExport(since='2026-01-01T00:00:00Z', limit=5)
    assert await assistant_operations.records_export(ap, admin(), payload) == {'records': [], 'next': None}
    with pytest.raises(ValueError):
        await assistant_operations.records_export(ap, admin(), assistant_operations.RecordExport(since='yesterday'))


async def test_retention_removes_old_turns_and_idle_conversations(stack, monkeypatch):
    service, records, ap, provider, execute = stack
    ctx = context()
    for _ in range(2):
        script(provider, Message(role='assistant', content='Hi'))
        conversation_id = await begin(service, ctx)
        await ended(service, conversation_id)
    old, recent = await turns(execute)
    long_ago = datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=40)
    await execute(sa.update(AssistantTurn).where(AssistantTurn.uuid == old['uuid']).values(started_at=long_ago))
    await execute(
        sa.update(AssistantConversation)
        .where(AssistantConversation.uuid == old['conversation_uuid'])
        .values(updated_at=long_ago)
    )

    monkeypatch.setattr(records, 'retention_days', AsyncMock(return_value=0))
    assert await records.cleanup('workspace-a') == {'turns': 0, 'conversations': 0}
    monkeypatch.setattr(records, 'retention_days', AsyncMock(return_value=30))
    assert await records.cleanup('workspace-a') == {'turns': 1, 'conversations': 1}
    assert [row['uuid'] for row in await turns(execute)] == [recent['uuid']]
    assert [c['uuid'] for c in await service.list_conversations(ctx)] == [recent['conversation_uuid']]


async def test_retention_setting_is_bounded_and_owner_only(stack, monkeypatch):
    service, records, ap, provider, execute = stack
    stored = {}

    @contextlib.asynccontextmanager
    async def tenant_uow(workspace):
        yield None

    async def get(uow, workspace, key):
        return stored.get(key)

    async def upsert(uow, workspace, key, value, target=None):
        stored[key] = value

    ap.persistence_mgr.tenant_uow = tenant_uow
    monkeypatch.setattr(assistant_records, 'get_workspace_metadata', get)
    monkeypatch.setattr(assistant_records, 'upsert_workspace_metadata', upsert)

    assert await records.settings(context()) == {'retention_days': 0, 'max_retention_days': 3650, 'deployment': 'oss'}
    with pytest.raises(PermissionDeniedError):
        await records.update_settings(context(), 30)
    for bad in (-1, 3651):
        with pytest.raises(RecordsError):
            await records.update_settings(admin(), bad)
    assert (await records.update_settings(admin(), 90))['retention_days'] == 90
    stored['assistant_record_retention_days'] = 'junk'
    assert await records.retention_days('workspace-a') == 0
    ap.deployment = SimpleNamespace(mode='cloud')
    assert (await records.settings(context()))['deployment'] == 'cloud'


def test_recorder_counts_tokens_and_classifies_tool_outcomes():
    conversation = {'uuid': 'c', 'revision': 3, 'messages': [{'role': 'user', 'content': 'old'}]}
    recorder = TurnRecorder(conversation, 'approval')
    recorder.observe_model_call(
        {
            'model': 'm',
            'status': 'success',
            'timing': {'total_ms': 12.7, 'attempts': 1},
            'usage': {'prompt_tokens': 100, 'completion_tokens': 7},
        }
    )
    calls = [
        {'id': f'c{i}', 'type': 'function', 'function': {'name': 'workspace_call', 'arguments': arguments}}
        for i, arguments in enumerate(['{"operation_id": "bot.create"}', '{}', '{}'])
    ]
    conversation['messages'] += [
        {'role': 'assistant', 'content': '', 'tool_calls': calls},
        {'role': 'tool', 'tool_call_id': 'c0', 'content': '{"status": "denied"}'},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"error": "nope"}'},
        {'role': 'tool', 'tool_call_id': 'c2', 'content': '{"ok": true}'},
    ]
    recorder.tag(conversation['messages'])
    assert 'turn' not in conversation['messages'][0]
    row = recorder.row(SimpleNamespace(workspace_uuid='w', account_uuid='a'), {**conversation, 'status': 'ready'})
    assert (row['input_tokens'], row['output_tokens'], row['kind']) == (100, 7, 'approval')
    assert [m['role'] for m in row['messages']] == ['assistant', 'tool', 'tool', 'tool']
    model, *tools = row['steps']
    assert model['ms'] == 12 and model['input_tokens'] == 100
    assert [(t['status'], t.get('operation_id')) for t in tools] == [
        ('denied', 'bot.create'),
        ('error', None),
        ('ok', None),
    ]


def test_marks_are_stripped_from_model_input():
    messages = [{'role': 'user', 'content': 'Hi', 'turn': 't', 'page': '[Open page: bots]'}]
    [sent] = model_context(messages)
    sent = sent if isinstance(sent, dict) else sent.model_dump()
    assert 'turn' not in sent and sent['content'].startswith('[Open page: bots]')
    assert messages[0]['turn'] == 't'


async def test_requester_reports_calls_without_a_query_to_the_observer():
    seen = []
    token = request_policy.llm_call_observer.set(seen.append)
    try:
        state = SimpleNamespace(metrics={'attempts': 1}, usage={'prompt_tokens': 5, 'completion_tokens': 2})
        state.mark = lambda name: state.metrics.__setitem__(name, 3.0)
        fake = SimpleNamespace(requester=SimpleNamespace(ap=SimpleNamespace(logger=logging.getLogger('t'))))
        model = SimpleNamespace(model_entity=SimpleNamespace(name='m'))
        await requester_module.RuntimeProvider._record_call(fake, None, model, state, 'success', None)
    finally:
        request_policy.llm_call_observer.reset(token)
    assert seen == [
        {
            'model': 'm',
            'status': 'success',
            'error': None,
            'timing': {'attempts': 1, 'total_ms': 3.0},
            'usage': {'prompt_tokens': 5, 'completion_tokens': 2},
        }
    ]


async def test_turns_approvals_and_feedback_reach_telemetry_without_content(stack):
    from langbot.pkg.telemetry import usage

    service, records, ap, provider, execute = stack
    ap.instance_config = SimpleNamespace(data={})
    binding = SimpleNamespace(instance_uuid='instance')
    ap.workspace_service = SimpleNamespace(get_execution_binding=AsyncMock(return_value=binding))
    ap.pipeline_service = SimpleNamespace(create_pipeline=AsyncMock(return_value='SECRET-uuid'))
    usage._workspaces.clear()
    ctx = context()
    script(provider, proposal(), Message(role='assistant', content='SECRET'))
    conversation_id = await begin(service, ctx)
    await ended(service, conversation_id)
    saved = await service.get(ctx, conversation_id)
    assert saved['status'] == 'approval'
    from langbot.pkg.api.http.controller.groups.assistant import TurnInput

    service.start_run(ctx, conversation_id, TurnInput(revision=saved['revision'], approved=True))
    await ended(service, conversation_id)

    proposed, confirmed = await turns(execute)
    # The write was proposed by the turn before the one that ran it.
    [written] = [step for step in confirmed['steps'] if step['type'] == 'tool']
    assert written['name'] == 'workspace_call' and written['operation_id'] == 'pipeline.create'
    await records.give_feedback(ctx, conversation_id, confirmed['uuid'], 'down', 'SECRET note')
    counts = {(metric, *dims.values()): count for metric, dims, count in usage.take_batch(ctx.workspace_uuid)['c']}
    usage._workspaces.clear()
    assert counts[('assistant.conversation', 'create')] == 1
    assert counts[('assistant.turn', 'message', 'approval', 'ok', '')] == 1
    assert counts[('assistant.turn', 'approval', 'ready', 'ok', '')] == 1
    assert counts[('assistant.approval', 'approved')] == 1
    assert counts[('assistant.operation', 'pipeline.create', 'ok')] == 1
    assert counts[('assistant.output', 'pipeline', 'create')] == 1
    assert counts[('assistant.feedback', 'down')] == 1
    assert 'SECRET' not in str(counts) and 'Demo' not in str(counts)
