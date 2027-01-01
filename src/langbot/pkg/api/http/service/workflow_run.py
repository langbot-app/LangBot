from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import time
import typing
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

from ..authz import Permission, PermissionDeniedError, require_permission
from ..context import ExecutionContext, PrincipalType, RequestContext
from ...application.workflow_operations import depth
from ....entity.persistence.workflow import WorkflowExecution, WorkflowExecutionStep
from ....workflow.entities import MessageContext
from ....workflow.receipts import plain_text
from ....workflow.runtime import WorkflowRuntime
from ....workflow.triggers import derive_triggers, parse_command_args, upgrade_graph
from ....workspace.errors import WorkspaceNotFoundError
from .workflow import WorkflowExecutionFailedError, keep_secrets

MAX_WAITING_TESTS = 20
"""Interactive test runs one Workspace may keep waiting for an answer at once."""


def _require_live_key(context: RequestContext) -> str:
    """Live workflow operations require an independent, named Workspace key."""
    actor = context.principal
    if (
        actor.principal_type != PrincipalType.API_KEY
        or not actor.api_key_uuid
        or actor.api_key_uuid in ('global-oss-api-key', 'legacy-oss-api-key')
        or actor.run_id
        or actor.actor_account_uuid
        or actor.support_session_id
        or actor.processor_uuid
    ):
        raise PermissionDeniedError('Named API key required')
    for permission in (Permission.RUNTIME_OPERATE, Permission.RESOURCE_VIEW, Permission.RESOURCE_MANAGE):
        require_permission(context, permission)
    return actor.api_key_uuid


async def get_dispatch_receipt(ap, context: RequestContext, workflow_uuid: str, execution_uuid: str, seq: int) -> dict:
    """Read one owned dispatch without replaying the graph or enriching shared execution history."""
    key_uuid = _require_live_key(context)
    workspace = context.workspace_uuid
    step = WorkflowExecutionStep
    async with ap.persistence_mgr.tenant_uow(workspace) as uow:
        checkpoint = (
            await uow.execute(
                sa.select(step.agent_dispatch)
                .join(WorkflowExecution, WorkflowExecution.uuid == step.execution_uuid)
                .where(
                    WorkflowExecution.workspace_uuid == workspace,
                    WorkflowExecution.workflow_uuid == workflow_uuid,
                    step.workspace_uuid == workspace,
                    step.execution_uuid == execution_uuid,
                    step.seq == seq,
                )
            )
        ).scalar_one_or_none()
    if not checkpoint or checkpoint['api_key_uuid'] != key_uuid:
        raise WorkspaceNotFoundError('Dispatch not found')
    request_id = checkpoint['request_id']
    try:
        receipt = await ap.agent_run_orchestrator.handoffs.receipt(context, request_id)
    except FileNotFoundError:
        # The checkpoint predates submission. A missing Host record cannot justify replay.
        return {'request_id': request_id, 'status': 'unknown'}
    return {'request_id': request_id, **receipt}


async def run_saved_workflow(
    ap, context: RequestContext, workflow_uuid: str, text: str, artifact_ids: list[str]
) -> dict:
    key_uuid = _require_live_key(context)
    execution = ExecutionContext.from_request(context)
    caller = await ap.artifact_service.resolve_manager_context(execution, context)
    require_permission(caller, Permission.RUNTIME_OPERATE)
    session = str(uuid.uuid4())
    runtime = WorkflowRuntime(execution, agent_caller=caller)
    try:
        execution_uuid, _ = await ap.workflow_service.execute_workflow(
            execution,
            workflow_uuid,
            trigger_type='message',
            runtime=runtime,
            session_id=session,
            message_context=MessageContext(
                message_id=session,
                message_content=text,
                platform='api',
                sender_id='api:' + key_uuid,
                conversation_id=session,
            ),
            trigger_data={'payload': {'artifact_ids': artifact_ids}},
        )
    except WorkflowExecutionFailedError as exc:
        return {'execution_uuid': exc.execution_id, 'status': 'failed', 'error': exc.message}
    return {
        'execution_uuid': execution_uuid,
        'status': 'completed',
        'replies': [plain_text(r) for r in runtime.replies],
    }


@dataclasses.dataclass
class _TestRun:
    """A test run that may stop at an "ask" step until the tester answers in the test panel."""

    workspace: str
    workflow_uuid: str
    session_id: str
    runtime: WorkflowRuntime
    signals: asyncio.Queue = dataclasses.field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    question: dict | None = None
    future: asyncio.Future | None = None
    answers: list = dataclasses.field(default_factory=list)
    """(number of replies before it, text) of every answer, to keep the conversation in order."""
    respond: typing.Any = None


_waiting: dict[str, _TestRun] = {}
"""Interactive test runs waiting for an answer, by the id of their question."""


async def run_workflow(
    ap,
    context: RequestContext,
    workflow_uuid: str,
    message: str,
    *,
    session_type: str = 'person',
    graph: dict | None = None,
    triggers: list | None = None,
    event: dict | None = None,
    start: str | None = None,
    payload: dict | None = None,
    memory: dict | None = None,
    history: list | None = None,
    session_id: str | None = None,
    simulate: bool = True,
    interactive: bool = False,
    answer: dict | None = None,
) -> dict:
    require_permission(context, Permission.RUNTIME_OPERATE)
    if answer is not None:
        return await _answer(context, workflow_uuid, answer)
    if graph is not None:
        require_permission(context, Permission.RESOURCE_MANAGE)
        if not isinstance(graph, dict):
            raise ValueError('graph must be an object')
    if start is not None and not isinstance(start, str):
        raise ValueError('start must be the id of a start step')
    if payload is not None and (not isinstance(payload, dict) or len(json.dumps(payload)) > 256 * 1024):
        raise ValueError('payload must be an object under 256 KB')
    if event is not None or start is not None:
        message = message or ''
    if (
        not isinstance(message, str)
        or (event is None and start is None and not message.strip())
        or len(message) > 100_000
    ):
        raise ValueError('message must contain 1..100000 characters')
    if session_type not in ('person', 'group'):
        raise ValueError('session_type must be person or group')
    execution_context = ExecutionContext.from_request(context)
    if memory is not None and (
        not isinstance(memory, dict) or len(json.dumps(memory, ensure_ascii=False)) > 256 * 1024
    ):
        raise ValueError('memory must be an object under 256 KB')
    if session_id is not None and (not isinstance(session_id, str) or not 0 < len(session_id) <= 64):
        raise ValueError('session_id must be a short text')
    # Messages of one test conversation share what they remember.
    session_id = session_id or str(uuid.uuid4())
    history = _test_history(history)
    runtime = WorkflowRuntime(
        execution_context, test=True, simulate=simulate, memory=memory, test_history=history, depth=depth.get()
    )
    message_context = MessageContext(
        message_id=str(uuid.uuid4()),
        message_content=message,
        sender_id='manual',
        sender_name='Manual run',
        platform='manual',
        conversation_id=session_id,
        is_group=session_type == 'group',
        group_id=session_id if session_type == 'group' else None,
    )
    event_data = None
    if event is not None:
        event_data, message_context, platform_context = _test_event(event, message, session_id)
    else:
        platform_context = {
            'event_type': 'message.received',
            'data': {'message_id': message_context.message_id, 'text': message},
            'actor': {'actor_type': 'user', 'actor_id': 'manual', 'actor_name': 'Manual run'},
            'subject': None,
            'delivery': {
                'reply_target': {
                    'target_type': session_type,
                    'target_id': session_id,
                    'message_id': message_context.message_id,
                    **({'group_id': session_id} if session_type == 'group' else {}),
                }
            },
        }
    runtime.platform_session = _mock_session(platform_context)
    run = None
    if interactive:
        run = _TestRun(execution_context.workspace_uuid, workflow_uuid, session_id, runtime)
        runtime.ask_tester = _tester(run)

    def caller(parent):
        async def run(kind, target, text, deliver):
            """Run a processor like on a bot; its answers stay in this test."""
            answers: list[MessageChain] = []
            if kind == 'chat':
                from .pipeline_run import run_pipeline

                result = await run_pipeline(ap, context, target, text, timeout=180)
                if result['status'] != 'completed':
                    raise ValueError(result.get('error') or 'The chat did not answer')
                answers = [MessageChain([Plain(text=item['content'])]) for item in result['replies']]
            elif kind == 'agent':
                inputs = {'text': text, 'conversation_id': session_id}
                if parent.sandbox_scope is None:
                    result = await ap.agent_service.debug_agent(context, target, inputs)
                else:
                    result = await ap.agent_service.run_debug_event(
                        context, target, inputs, shared_sandbox=parent.sandbox_scope
                    )
                answers = [MessageChain([Plain(text=result['final_text'])])] if result['final_text'] else []
            elif kind == 'workflow':
                child = WorkflowRuntime(execution_context, depth=parent.depth + 1, test=True, simulate=parent.simulate)
                child.sandbox_scope = parent.sandbox_scope
                child.platform_session = parent.platform_session
                child.ask_tester = parent.ask_tester
                child.call = caller(child)
                child.dispatch = dispatcher(child, text)
                await ap.workflow_service.execute_workflow(
                    execution_context,
                    target,
                    trigger_type='workflow',
                    session_id=session_id,
                    message_context=message_context.model_copy(update={'message_content': text}),
                    runtime=child,
                )
                answers = child.replies
            else:
                # Plugin processors act on platform events, which a test does not have.
                return {'text': '', 'simulated': True}
            if deliver:
                parent.replies.extend(answers)
            return {'text': '\n'.join(filter(None, map(plain_text, answers)))}

        return run

    def dispatcher(parent, original):
        async def forward(handoff):
            await caller(parent)(handoff['target_type'], handoff['target_uuid'], handoff.get('text') or original, True)

        return forward

    runtime.call = caller(runtime)
    runtime.dispatch = dispatcher(runtime, message)
    if graph is not None:
        stored = await ap.workflow_service.get_workflow(execution_context, workflow_uuid)
        saved = (stored or {}).get('graph') or {'nodes': []}
        graph = keep_secrets(graph, saved)
        ap.workflow_service.check_grants(context, saved, graph)
    definition = {}
    if graph is not None:
        graph = definition = upgrade_graph(graph, triggers)
    elif start is not None or message.strip().startswith('/'):
        workflow = await ap.workflow_service.get_workflow(execution_context, workflow_uuid)
        definition = (workflow or {}).get('graph') or {}
    declared = derive_triggers(definition)
    chosen = next((trigger for trigger in declared if trigger['start'] == start), None)
    args = None
    if event is None:
        command, args = _command_args(declared, message, start)
        start = command or start
    target = (chosen or {}).get('targets') or []

    async def execute():
        try:
            execution_uuid, _ = await ap.workflow_service.execute_workflow(
                execution_context,
                workflow_uuid,
                trigger_type='test',
                graph=graph,
                trigger_data={
                    'message': message,
                    **({'args': args} if args is not None else {}),
                    **({'event': event_data} if event_data is not None else {}),
                    **({'payload': payload} if payload is not None else {}),
                    **({'target': target[0]} if target else {}),
                },
                start=start,
                message_context=message_context,
                session_id=session_id,
                user_id='manual',
                runtime=runtime,
            )
            return execution_uuid, 'completed', None
        except WorkflowExecutionFailedError as exc:
            return exc.execution_id, 'failed', exc.message

    async def respond(execution_uuid, status, error, question=None):
        execution = (
            await ap.workflow_service.get_execution(context, workflow_uuid, execution_uuid)
            if status != 'waiting'
            else None
        ) or {}
        answers = run.answers if run is not None else []
        said, shown = [], 0
        for before, text in [*answers, (len(runtime.replies), None)]:
            said.extend(
                {'role': 'bot', 'text': plain_text(chain), 'time': _now()} for chain in runtime.replies[shown:before]
            )
            if text is not None:
                said.append({'role': 'user', 'text': text, 'time': _now()})
            shown = before
        return {
            'execution_uuid': execution_uuid,
            'status': status,
            'error': error,
            'steps': execution.get('steps') or [],
            'handoff': execution.get('handoff'),
            'replies': [plain_text(chain) for chain in runtime.replies],
            'question': question,
            'session_id': session_id,
            'history': [
                *history,
                *([{'role': 'user', 'text': message, 'time': _now()}] if message.strip() else []),
                *said,
            ][-200:],
            'memory': {scope: values for scope, values in (runtime.memory or {}).items() if scope != 'run' and values},
        }

    if run is None:
        return await respond(*await execute())

    async def detached():
        # The run outlives this request, so it binds the Workspace in its own task.
        tenant_scope = getattr(ap.persistence_mgr, 'tenant_scope', None)
        async with tenant_scope(run.workspace) if callable(tenant_scope) else contextlib.nullcontext():
            return await execute()

    run.respond = respond
    run.task = asyncio.create_task(detached())
    run.task.add_done_callback(lambda _: run.signals.put_nowait('done'))
    return await _settle(run)


def _tester(run: _TestRun):
    async def ask(request, seconds):
        workspace = run.workspace
        if sum(other.workspace == workspace for other in _waiting.values()) >= MAX_WAITING_TESTS:
            raise ValueError('Too many test runs are waiting for an answer')
        run.question = {**request, 'expires_at': int(time.time() + seconds)}
        run.future = asyncio.get_running_loop().create_future()
        _waiting[request['interaction_id']] = run
        run.signals.put_nowait('waiting')
        try:
            return await asyncio.wait_for(run.future, seconds)
        except asyncio.TimeoutError:
            return {'answered': False, 'action_id': None, 'values': {}}
        finally:
            _waiting.pop(request['interaction_id'], None)
            run.question = run.future = None

    return ask


async def _settle(run: _TestRun) -> dict:
    """Wait until the run asks the tester something or ends."""
    if await run.signals.get() == 'waiting':
        return await run.respond(run.runtime.run_id, 'waiting', None, run.question)
    return await run.respond(*run.task.result())


async def _answer(context, workflow_uuid, answer) -> dict:
    """Give an interactive test run the tester's answer and go on to its next question or its end."""
    if not isinstance(answer, dict) or not isinstance(answer.get('interaction_id'), str):
        raise ValueError('answer.interaction_id is required')
    run = _waiting.get(answer['interaction_id'])
    workspace = ExecutionContext.from_request(context).workspace_uuid
    # A second request can arrive after an answer or cancellation but before the waiting task cleans up.
    if (
        run is None
        or run.workspace != workspace
        or run.workflow_uuid != workflow_uuid
        or run.future is None
        or run.future.done()
        or run.task.cancelling()
    ):
        raise ValueError('This question is no longer waiting for an answer')
    if answer.get('cancel') is True:
        run.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await run.task
        return {'execution_uuid': run.runtime.run_id, 'status': 'cancelled', 'session_id': run.session_id}
    question = run.question
    if question['kind'] == 'choice':
        chosen = next((item for item in question['actions'] if item['id'] == answer.get('action_id')), None)
        if chosen is None:
            raise ValueError('Choose one of the buttons')
        result, said = {'answered': True, 'action_id': chosen['id'], 'values': {}}, chosen['label']
    else:
        values, said = _form_values(question['fields'], answer.get('values')), []
        for field in question['fields']:
            if field['id'] in values:
                said.append(f'{field["label"]}: {values[field["id"]]}')
        result, said = {'answered': True, 'action_id': None, 'values': values}, '\n'.join(said) or '-'
    run.answers.append((len(run.runtime.replies), said))
    run.future.set_result(result)
    return await _settle(run)


def _form_values(fields, values) -> dict:
    """Check a filled test form like a platform form: required fields, numbers and options."""
    if not isinstance(values, dict):
        raise ValueError('answer.values must be an object')
    known = {field['id'] for field in fields}
    if unknown := set(values) - known:
        raise ValueError(f'Unknown form field: {sorted(unknown)[0]}')
    filled = {}
    for field in fields:
        value = values.get(field['id'])
        if value is None or value == '':
            if field.get('required'):
                raise ValueError(f'{field["label"]} is required')
            continue
        if field['type'] == 'number':
            try:
                value = float(value)
            except (TypeError, ValueError):
                raise ValueError(f'{field["label"]} must be a number') from None
            value = int(value) if value.is_integer() else value
        elif field['type'] == 'boolean':
            if not isinstance(value, bool):
                raise ValueError(f'{field["label"]} must be true or false')
        elif field['type'] == 'select':
            if value not in {option['value'] for option in field.get('options') or []}:
                raise ValueError(f'{field["label"]} must be one of its options')
        else:
            value = str(value)[:10000]
        filled[field['id']] = value
    return filled


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _test_history(history):
    if history is None:
        return []
    if not isinstance(history, list) or len(json.dumps(history, ensure_ascii=False)) > 512 * 1024:
        raise ValueError('history must be a list under 512 KB')
    return [
        {
            'role': 'bot' if item.get('role') == 'bot' else 'user',
            'text': str(item.get('text') or ''),
            'time': str(item.get('time') or ''),
        }
        for item in history
        if isinstance(item, dict)
    ]


def _command_args(triggers, message, start=None):
    """Parse `/name args` like the bot would; returns the command's start and its arguments."""
    body = message.strip()
    if not body.startswith('/'):
        return None, None
    name, _, rest = body[1:].partition(' ')
    for trigger in triggers:
        if trigger['type'] != 'command' or (start and trigger['start'] != start):
            continue
        if name in (trigger['name'], *(trigger.get('aliases') or [])):
            return trigger['start'], parse_command_args(trigger, rest.strip())[0]
    return None, None


def _mock_session(platform_context):
    """Simulate platform and event actions exactly like an Agent debug run: nothing reaches a bot."""
    from ....agent.runner.platform_tools import PLATFORM_TOOL_DEFINITIONS
    from ....workflow.operations import platform_session

    delivery = platform_context.setdefault('delivery', {})
    delivery['surface'] = 'webui'
    delivery['platform_capabilities'] = {
        'event_type': platform_context.get('event_type'),
        'debug': True,
        'debug_mock': True,
        'supported_apis': sorted({tool.api for tool in PLATFORM_TOOL_DEFINITIONS}),
        'mock_options': {},
    }
    return platform_session(context=platform_context)


def _test_event(event, message, session_id):
    """Build a simulated platform event the way a bot would deliver it."""
    from langbot_plugin.api.entities.builtin.platform import events as platform_events
    from ....platform.botmgr import RuntimeBot

    if not isinstance(event, dict) or not isinstance(event.get('type'), str) or not event['type'].strip():
        raise ValueError('event.type is required')
    event_type = event['type'].strip()
    if event_type == 'message.received':
        raise ValueError('Test received messages with text instead of an event')
    data = event.get('data') if event.get('data') is not None else {}
    if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False)) > 64_000:
        raise ValueError('event.data must be an object under 64 KB')
    try:
        typed = platform_events.parse_eba_event({**data, 'type': event_type})
    except Exception:
        typed = platform_events.PlatformSpecificEvent(action=event_type, data=data)
        typed.type = event_type
    dumped = typed.model_dump(mode='json', exclude={'source_platform_object'})
    target_type, target_id, metadata = RuntimeBot._infer_reply_target(typed)
    person = getattr(typed, 'user', None) or getattr(typed, 'user_id', None)
    if not target_id and person:
        target_type, target_id = 'person', str(getattr(person, 'id', person))
    actor = RuntimeBot._infer_actor_context(typed)
    sender = next(
        (
            getattr(typed, name)
            for name in ('member', 'user', 'editor', 'operator', 'inviter')
            if getattr(typed, name, None)
        ),
        None,
    )
    message_id = str(getattr(typed, 'message_id', '') or '')
    message_context = MessageContext(
        message_id=message_id,
        message_content=message
        or ''.join(part.text for part in getattr(typed, 'new_content', None) or [] if isinstance(part, Plain)),
        sender_id=str(getattr(sender, 'id', '') or getattr(typed, 'user_id', '') or ''),
        sender_name=getattr(sender, 'nickname', '') or '',
        platform='manual',
        conversation_id=target_id or session_id,
        is_group=target_type == 'group',
        group_id=target_id if target_type == 'group' else None,
    )
    platform_context = {
        'event_type': event_type,
        'data': {key: value for key, value in dumped.items() if value is not None},
        'actor': actor.model_dump(mode='json') if actor else None,
        'subject': RuntimeBot._infer_subject_context(typed).model_dump(mode='json'),
        'delivery': {
            'reply_target': {
                'target_type': target_type,
                'target_id': target_id,
                'message_id': message_id or None,
                **metadata,
            }
        },
    }
    return dumped, message_context, platform_context
