import asyncio
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.api.http.authz import PermissionDeniedError
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.api.http.context import RequestContext, WorkspaceContext, PrincipalContext, PrincipalType
from langbot.pkg.api.http.service.workflow import WorkflowService
from langbot.pkg.api.http.service.workflow_run import run_workflow
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.workflow import (
    Workflow,
    WorkflowExecution,
    WorkflowExecutionStep,
    WorkflowMemory,
    WorkflowVersion,
)
from langbot.pkg.persistence.mgr import PersistenceManager


def request_context(workspace='workspace', permissions=frozenset({'runtime.operate'})):
    return RequestContext(
        'instance',
        1,
        'request',
        'test',
        PrincipalContext(PrincipalType.SYSTEM),
        WorkspaceContext(workspace, None, 'owner', permissions),
    )


@pytest.mark.asyncio
async def test_manual_run_requires_runtime_permission():
    with pytest.raises(PermissionDeniedError):
        await run_workflow(SimpleNamespace(), request_context(permissions=frozenset()), 'workflow', 'hello')


async def test_workflow_read_masks_node_secrets_for_viewers():
    from langbot.pkg.api.application.service_operations import WorkflowGetInput, _workflow_result

    payload = {'workflow': {'nodes': [{'config': {'headers': {'Authorization': 'test-secret'}}}]}}
    viewer = request_context(permissions=frozenset({'resource.view'}))
    result = _workflow_result(viewer, WorkflowGetInput(workflow_uuid='w'), payload)
    assert result['workflow']['nodes'][0]['config']['headers']['Authorization'] == '***'
    assert payload['workflow']['nodes'][0]['config']['headers']['Authorization'] == 'test-secret'
    asked = WorkflowGetInput(workflow_uuid='w', include_secret=True)
    with pytest.raises(PermissionDeniedError):
        _workflow_result(viewer, asked, payload)
    editor = request_context(permissions=frozenset({'resource.manage'}))
    assert _workflow_result(editor, asked, payload) == payload


@pytest.mark.parametrize('target', ['chat', 'agent', 'workflow'])
async def test_test_run_collects_target_reply(target, monkeypatch):
    from unittest.mock import AsyncMock
    from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
    from langbot.pkg.api.http.service import pipeline_run

    async def execute(context, ident, *, runtime, message_context, **kwargs):
        if ident == 'parent':
            await runtime.dispatch({'target_type': target, 'target_uuid': 'child', 'text': 'replacement'})
        else:
            assert runtime.test and runtime.depth == 1 and message_context.message_content == 'replacement'
            await runtime.reply(MessageChain([Plain(text='captured')]))
        return 'execution', runtime

    monkeypatch.setattr(
        pipeline_run,
        'run_pipeline',
        AsyncMock(return_value={'status': 'completed', 'replies': [{'content': 'captured'}]}),
    )
    app = SimpleNamespace(
        workflow_service=SimpleNamespace(execute_workflow=execute, get_execution=AsyncMock(return_value={'steps': []})),
        agent_service=SimpleNamespace(debug_agent=AsyncMock(return_value={'final_text': 'captured'})),
    )
    result = await run_workflow(app, request_context(), 'parent', 'original')
    assert result['replies'] == ['captured']


@pytest.mark.asyncio
async def test_saved_and_draft_runs_are_workspace_scoped():
    from langbot.pkg.api.http.service.workflow import initial_graph

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')

    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(persistence_mgr=persistence)
    application.workflow_service = WorkflowService(application)
    service = application.workflow_service
    manager = request_context(permissions=frozenset({'runtime.operate', 'resource.manage'}))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda conn: Base.metadata.create_all(
                    conn,
                    tables=[
                        WorkspaceMetadata.__table__,
                        Workflow.__table__,
                        WorkflowExecution.__table__,
                        WorkflowExecutionStep.__table__,
                        WorkflowMemory.__table__,
                        WorkflowVersion.__table__,
                    ],
                )
            )
            await connection.execute(
                sa.insert(Workflow).values(uuid='wf', workspace_uuid='workspace', name='Echo', graph=initial_graph())
            )
        draft = initial_graph()
        draft['nodes'].append(
            {'id': 'reply', 'type': 'reply', 'name': 'Reply', 'config': {'text': 'Echo {{start.text}}'}}
        )
        draft['edges'].append({'from': 'start', 'to': 'reply'})
        with pytest.raises(PermissionDeniedError):
            await run_workflow(application, request_context(), 'wf', 'hello', graph=draft)
        with pytest.raises(ValueError, match='not found'):
            await run_workflow(application, request_context('other'), 'wf', 'hello')
        result = await run_workflow(application, manager, 'wf', 'hello', graph=draft)
        assert result['status'] == 'completed', result['error']
        assert result['replies'] == ['Echo hello']
        assert [step['node_id'] for step in result['steps']] == ['start', 'reply']
        assert result['steps'][-1]['inputs'] == {'text': 'Echo hello'}
        assert await service.get_execution(request_context('other'), 'wf', result['execution_uuid']) is None
        saved = await service.workflow_response(manager, 'wf')
        assert not saved['issues'] and saved['workflow']['graph'] == initial_graph()
        assert saved['workflow']['triggers'] == [{'type': 'message'}]
        assert saved['workflow']['timezone'] == 'UTC'
        assert not (await run_workflow(application, request_context(), 'wf', 'hello'))['replies']
        draft['nodes'][-1]['config']['text'] = '{{reply.sent}}'
        await service.update_workflow(manager, 'wf', {'graph': draft})
        assert (await service.workflow_response(manager, 'wf'))['issues'][0]['code'] == 'ref_not_upstream'
        invalid = await run_workflow(application, request_context(), 'wf', 'hello')
        assert invalid['status'] == 'failed' and not invalid['steps'] and not invalid['replies']
    finally:
        await engine.dispose()


async def test_recent_history_excludes_other_sessions_and_returns_ten_turns():
    from datetime import datetime, timedelta
    import json
    from langbot.pkg.api.context import ExecutionContext

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    try:
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda db: Base.metadata.create_all(
                    db, tables=[WorkflowExecution.__table__, WorkflowExecutionStep.__table__]
                )
            )
            stamp = datetime(2026, 1, 1)
            for index in range(16):
                stamp += timedelta(seconds=1)
                ident = str(index)
                await conn.execute(
                    sa.insert(WorkflowExecution).values(
                        uuid=ident,
                        workspace_uuid='workspace',
                        workflow_uuid='wf',
                        bot_uuid='bot' if index != 14 else 'other',
                        trigger='test' if index == 15 else 'message',
                        session_id='other' if index == 13 else 'session',
                        status='completed',
                        input_text='q' + ident,
                        started_at=stamp,
                    )
                )
                await conn.execute(
                    sa.insert(WorkflowExecutionStep).values(
                        workspace_uuid='workspace',
                        execution_uuid=ident,
                        seq=1,
                        node_id='reply',
                        node_type='reply',
                        node_name='reply',
                        status='completed',
                        inputs=json.dumps({'text': 'a' + ident}),
                        outputs='{}',
                        started_at=stamp,
                    )
                )
            service = WorkflowService(SimpleNamespace(persistence_mgr=SimpleNamespace(execute_async=conn.execute)))
            context = ExecutionContext('instance', 'workspace', 1, bot_uuid='bot')
            assert await service._recent_history(context, 'wf', 'session') == [
                item
                for index in range(3, 13)
                for item in ({'role': 'user', 'content': f'q{index}'}, {'role': 'assistant', 'content': f'a{index}'})
            ]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_interactive_test_run_waits_for_the_tester(monkeypatch):
    from langbot.pkg.api.http.service import workflow_run
    from langbot.pkg.api.http.service.workflow import initial_graph

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    application = SimpleNamespace(persistence_mgr=persistence)
    application.workflow_service = WorkflowService(application)
    manager = request_context(permissions=frozenset({'runtime.operate', 'resource.manage'}))
    graph = initial_graph()
    graph['nodes'] += [
        {
            'id': 'pick',
            'type': 'ask',
            'name': 'Pick',
            'config': {'text': 'Which one?', 'options': [{'id': 'a', 'label': 'Leave'}, {'id': 'b', 'label': 'Other'}]},
        },
        {
            'id': 'form',
            'type': 'ask',
            'name': 'Form',
            'config': {
                'text': 'Fill in',
                'mode': 'form',
                'options': [{'id': 'ok', 'label': 'Submit'}],
                'fields': [
                    {'key': 'days', 'type': 'number', 'description': 'Days', 'required': True},
                    {'key': 'reason', 'type': 'text', 'description': 'Reason'},
                ],
            },
        },
        {'id': 'done', 'type': 'reply', 'name': 'Done', 'config': {'text': '{{form.days}} days: {{form.reason}}'}},
        {'id': 'other', 'type': 'reply', 'name': 'Other', 'config': {'text': 'other'}},
    ]
    graph['edges'] += [
        {'from': 'start', 'to': 'pick'},
        {'from': 'pick', 'to': 'form', 'branch': 'a'},
        {'from': 'pick', 'to': 'other', 'branch': 'b'},
        {'from': 'form', 'to': 'done', 'branch': 'ok'},
    ]
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda conn: Base.metadata.create_all(
                    conn,
                    tables=[
                        WorkspaceMetadata.__table__,
                        Workflow.__table__,
                        WorkflowExecution.__table__,
                        WorkflowExecutionStep.__table__,
                        WorkflowMemory.__table__,
                        WorkflowVersion.__table__,
                    ],
                )
            )
            await connection.execute(
                sa.insert(Workflow).values(uuid='wf', workspace_uuid='workspace', name='Ask', graph=initial_graph())
            )
        # Without opting in, a test still takes the first choice, as API callers expect.
        simulated = await run_workflow(application, manager, 'wf', 'hi', graph=graph)
        assert simulated['status'] == 'completed' and simulated['question'] is None

        # Like a request, which binds its Workspace: the waiting run must bind its own.
        async with persistence.tenant_scope('workspace'):
            first = await run_workflow(application, manager, 'wf', 'hi', graph=graph, interactive=True)
        assert first['status'] == 'waiting' and first['steps'] == []
        question = first['question']
        assert question['kind'] == 'choice' and [a['label'] for a in question['actions']] == ['Leave', 'Other']
        # The buttons are shown, so the text does not repeat them.
        assert first['replies'] == ['Which one?']
        with pytest.raises(ValueError, match='buttons'):
            await run_workflow(
                application, manager, 'wf', '', answer={'interaction_id': question['interaction_id'], 'action_id': 'x'}
            )
        with pytest.raises(ValueError, match='no longer waiting'):
            await run_workflow(
                application, request_context('other'), 'wf', '', answer={'interaction_id': question['interaction_id']}
            )

        second = await run_workflow(
            application, manager, 'wf', '', answer={'interaction_id': question['interaction_id'], 'action_id': 'a'}
        )
        assert second['status'] == 'waiting' and second['question']['kind'] == 'form'
        assert [field['id'] for field in second['question']['fields']] == ['days', 'reason']
        form = {'interaction_id': second['question']['interaction_id']}
        with pytest.raises(ValueError, match='Days is required'):
            await run_workflow(application, manager, 'wf', '', answer={**form, 'values': {'reason': 'trip'}})
        with pytest.raises(ValueError, match='number'):
            await run_workflow(application, manager, 'wf', '', answer={**form, 'values': {'days': 'two'}})

        last = await run_workflow(
            application, manager, 'wf', '', answer={**form, 'values': {'days': '2', 'reason': 'trip'}}
        )
        assert last['status'] == 'completed', last['error']
        assert last['question'] is None and last['replies'][-1] == '2 days: trip'
        assert [step['node_id'] for step in last['steps']] == ['start', 'pick', 'form', 'done']
        assert [(item['role'], item['text']) for item in last['history']] == [
            ('user', 'hi'),
            ('bot', 'Which one?'),
            ('user', 'Leave'),
            ('bot', 'Fill in'),
            ('user', 'Days: 2\nReason: trip'),
            ('bot', '2 days: trip'),
        ]

        # A single slot must be available after completion, occupied while waiting and reusable after cancellation.
        monkeypatch.setattr(workflow_run, 'MAX_WAITING_TESTS', 1)
        stopped = await run_workflow(application, manager, 'wf', 'hi', graph=graph, interactive=True)
        assert stopped['status'] == 'waiting'
        blocked = await run_workflow(application, manager, 'wf', 'hi', graph=graph, interactive=True)
        assert blocked['status'] == 'failed' and 'Too many test runs' in blocked['error']
        cancelled = await run_workflow(
            application,
            manager,
            'wf',
            '',
            answer={'interaction_id': stopped['question']['interaction_id'], 'cancel': True},
        )
        assert cancelled['status'] == 'cancelled'
        reopened = await run_workflow(application, manager, 'wf', 'hi', graph=graph, interactive=True)
        assert reopened['status'] == 'waiting'
        await run_workflow(
            application,
            manager,
            'wf',
            '',
            answer={'interaction_id': reopened['question']['interaction_id'], 'cancel': True},
        )
    finally:
        await engine.dispose()


@pytest.mark.parametrize('first', ['answer', 'cancel'])
@pytest.mark.parametrize('second', ['answer', 'cancel'])
async def test_only_one_submission_can_consume_a_waiting_question(first, second):
    from tests.unit_tests.workflow.test_loops_tables import node

    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    persistence = PersistenceManager(SimpleNamespace())
    persistence.db = SimpleNamespace(get_engine=lambda: engine)
    app = SimpleNamespace(persistence_mgr=persistence)
    app.workflow_service = WorkflowService(app)
    context = request_context()
    graph = {
        'nodes': [
            node('start', 'start'),
            node('pick', 'ask', text='Go?', options=[{'id': 'yes', 'label': 'Yes'}]),
            node('end', 'reply', text='Done'),
        ],
        'edges': [{'from': 'start', 'to': 'pick'}, {'from': 'pick', 'branch': 'yes', 'to': 'end'}],
    }
    try:
        async with engine.begin() as conn:
            tables = [WorkspaceMetadata, Workflow, WorkflowExecution, WorkflowExecutionStep, WorkflowMemory]
            await conn.run_sync(
                lambda sync: Base.metadata.create_all(sync, tables=[model.__table__ for model in tables])
            )
            await conn.execute(
                sa.insert(Workflow).values(uuid='wf', workspace_uuid='workspace', name='Ask', graph=graph)
            )
        waiting = await run_workflow(app, context, 'wf', 'hello', interactive=True)
        interaction = waiting['question']['interaction_id']

        async def submit(kind):
            answer = {'interaction_id': interaction, 'action_id': 'yes', 'cancel': kind == 'cancel'}
            return await run_workflow(app, context, 'wf', '', answer=answer)

        winner, retry = await asyncio.gather(submit(first), submit(second), return_exceptions=True)
        assert isinstance(retry, ValueError) and 'no longer waiting' in str(retry)
        assert winner['status'] == ('completed' if first == 'answer' else 'cancelled')
        if first == 'answer':
            assert [item['text'] for item in winner['history']] == ['hello', 'Go?', 'Yes', 'Done']
    finally:
        await engine.dispose()


async def test_remember_after_midnight_expires_from_the_write_not_the_start(monkeypatch):
    from datetime import datetime, timezone

    from langbot.pkg.api.context import ExecutionContext
    from langbot.pkg.api.http.service import workflow
    from langbot.pkg.workflow import flow, steps
    from langbot.pkg.workflow.entities import MessageContext
    from tests.unit_tests.workflow.test_loops_tables import node

    class Clock(datetime):
        # 23:45 in Kathmandu on January 1.
        instant = datetime(2035, 1, 1, 18, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    async def wait(seconds):
        assert seconds == 7200
        Clock.instant = datetime(2035, 1, 1, 20, tzinfo=timezone.utc)

    monkeypatch.setattr(workflow, 'datetime', Clock)
    monkeypatch.setattr(flow, 'datetime', Clock)
    monkeypatch.setattr(steps, 'asyncio', SimpleNamespace(sleep=wait))
    graph = {
        'nodes': [
            node('start', 'start'),
            node('wait', 'delay', amount=2, unit='hours'),
            node('daily', 'remember', scope='user', items=[{'key': 'a', 'value': 1}], expires='day'),
            node('hourly', 'remember', scope='user', items=[{'key': 'b', 'value': 2}], expires=1),
        ],
        'edges': [
            {'from': 'start', 'to': 'wait'},
            {'from': 'wait', 'to': 'daily'},
            {'from': 'daily', 'to': 'hourly'},
        ],
    }
    engine = create_async_engine('sqlite+aiosqlite:///:memory:')
    manager = PersistenceManager(SimpleNamespace())
    manager.db = SimpleNamespace(get_engine=lambda: engine)
    try:
        async with engine.begin() as conn:
            models = [WorkspaceMetadata, Workflow, WorkflowExecution, WorkflowExecutionStep, WorkflowMemory]
            await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[m.__table__ for m in models]))
            await conn.execute(
                sa.insert(Workflow).values(
                    uuid='wf', workspace_uuid='workspace', name='Wait', graph=graph, timezone='Asia/Kathmandu'
                )
            )
        service = WorkflowService(SimpleNamespace(persistence_mgr=manager))
        await service.execute_workflow(
            ExecutionContext.from_request(request_context()),
            'wf',
            trigger_type='message',
            message_context=MessageContext(message_id='m', message_content='hi', sender_id='u', platform='chat'),
            session_id='room',
        )
        rows = await manager.execute_async(sa.select(WorkflowMemory.key, WorkflowMemory.expires_at))
        assert dict(rows.all()) == {'a': datetime(2035, 1, 2, 18, 15), 'b': datetime(2035, 1, 1, 21)}
    finally:
        await engine.dispose()
