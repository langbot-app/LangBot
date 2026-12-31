"""Execution operations of a running workflow.

A workflow step reaches models, knowledge, tools, platforms, storage, memory and
other processors only through ``ExecutionAPI``. Operations that plugins have too
keep their id and their implementation (``capabilities``); the ones only a
workflow needs are defined here with scope ``workflow``.
"""

from __future__ import annotations

import base64
import contextvars
import dataclasses
from datetime import datetime
from typing import Annotated, Literal

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from pydantic import Field, JsonValue

from . import capabilities
from .execution import (
    _BY_ID,
    ExecutionAPI,
    ExecutionOperation,
    KeysOutput,
    Nonnegative,
    Object,
    Positive,
    ResultOutput,
    Text,
    WorkflowExecutionContext,
    _input,
    _output,
)

MAX_DEPTH = 8
# A Workspace operation may start another workflow run; those count as nested.
depth: contextvars.ContextVar[int] = contextvars.ContextVar('workflow_operation_depth', default=0)


def bind(ap, runtime) -> None:
    """Let the steps of one run use the Execution API, and nothing beyond it."""
    from .workflow_catalog import step_operations

    api = ExecutionAPI(ap)

    async def invoke(action, payload, message):
        return await api.invoke(f'execution.{action}', run_context(runtime, message), payload)

    runtime.api = invoke
    runtime.step_operations = lambda: step_operations(ap)


def run_context(runtime, message) -> WorkflowExecutionContext:
    return WorkflowExecutionContext(
        execution=runtime.execution_context,
        workflow_uuid=getattr(runtime, 'workflow_uuid', ''),
        run_id=getattr(runtime, 'run_id', ''),
        runtime=runtime,
        message=message,
        state=getattr(runtime, 'state', None),
        operations=getattr(runtime, 'operations', frozenset()),
    )


WORKFLOW_HANDLERS: dict[str, tuple[ExecutionOperation, object]] = {}


def shared(action, **overrides):
    """An operation plugins have too, with the parts a workflow states differently."""

    def register(handler):
        operation = dataclasses.replace(_BY_ID[f'execution.{action}'], **overrides)
        WORKFLOW_HANDLERS[operation.operation_id] = (operation, handler)
        return handler

    return register


def own(action, input_type, output_type, *, side_effect=False):
    def register(handler):
        operation = ExecutionOperation(action, input_type, output_type, 'workflow', side_effect)
        WORKFLOW_HANDLERS[operation.operation_id] = (operation, handler)
        return handler

    return register


# Models


@shared('invoke_llm')
async def invoke_llm(ap, context, data):
    from ...provider.modelmgr.reasoning import model_with_reasoning_level
    from ...provider.modelmgr.request_policy import llm_call_observer

    model = await capabilities.llm_model(ap, context.execution, data.llm_model_uuid)
    calls = []
    observing = llm_call_observer.set(calls.append)
    try:
        message = await capabilities.invoke_llm(
            ap,
            context.execution,
            model_with_reasoning_level(model, data.reasoning_level),
            data.messages,
            extra_args=data.extra_args,
            remove_think=data.remove_think,
        )
    finally:
        llm_call_observer.reset(observing)
        await _record_llm_calls(ap, context, calls)
    if isinstance(message, tuple):
        message = message[0]
    return {'message': message.model_dump(mode='json')}


async def _record_llm_calls(ap, context, calls):
    """Model calls of a workflow step go into the monitoring records like those of a Chat."""
    runtime = context.runtime
    service = getattr(ap, 'monitoring_service', None)
    if service is None or runtime is None or getattr(runtime, 'test', False):
        return
    for call in calls:
        try:
            usage = call.get('usage') or {}
            details = {'workflow_run': context.run_id}
            # Providers may report an authoritative total without a complete breakdown.
            if usage.get('total_tokens') is not None:
                details['usage'] = {'total_tokens': usage['total_tokens']}
            await service.record_llm_call(
                context.execution,
                bot_id=getattr(context.execution, 'bot_uuid', None) or '',
                bot_name='',
                pipeline_id=context.workflow_uuid,
                pipeline_name=getattr(runtime, 'workflow_name', '') or '',
                session_id=getattr(runtime, 'session_id', '') or '',
                model_name=call.get('model') or '',
                input_tokens=usage.get('prompt_tokens', 0) or 0,
                output_tokens=usage.get('completion_tokens', 0) or 0,
                duration=int((call.get('timing') or {}).get('total_ms') or 0),
                status='success' if call.get('status') == 'success' else 'error',
                error_message=call.get('error'),
                details=details,
            )
        except Exception as exc:
            ap.logger.warning(f'Failed to record a workflow model call: {type(exc).__name__}')


@shared('get_llm_models')
async def get_llm_models(ap, context, data):
    return {'llm_models': await capabilities.list_llm_models(ap, context.execution)}


@shared('invoke_embedding')
async def invoke_embedding(ap, context, data):
    model = await capabilities.embedding_model(ap, context.execution, data.embedding_model_uuid)
    return {'vectors': await capabilities.invoke_embedding(context.execution, model, data.texts)}


@shared('invoke_rerank')
async def invoke_rerank(ap, context, data):
    model = await capabilities.rerank_model(ap, context.execution, data.rerank_model_uuid)
    return {
        'results': await capabilities.invoke_rerank(
            context.execution, model, data.query, data.documents, top_k=data.top_k, extra_args=data.extra_args
        )
    }


@own(
    'invoke_tts',
    _input('ExecutionSpeechInput', tts_model_uuid=(Text, ...), text=(Text, ...), voice=(str, '')),
    _output('ExecutionSpeechOutput', voice=(str, ...)),
    side_effect=True,
)
async def invoke_tts(ap, context, data):
    from ...workflow import operations

    return await operations.tts(
        {'model_uuid': data.tts_model_uuid, 'text': data.text, 'voice': data.voice}, ap, context.runtime
    )


@own(
    'invoke_asr',
    _input('ExecutionTranscriptionInput', asr_model_uuid=(Text, ...), voice=(Text, ...)),
    _output('ExecutionTranscriptionOutput', text=(str, ...)),
    side_effect=True,
)
async def invoke_asr(ap, context, data):
    from ...workflow import operations

    return await operations.asr({'model_uuid': data.asr_model_uuid, 'voice': data.voice}, ap, context.runtime)


# Knowledge


@shared('list_knowledge_bases')
async def list_knowledge_bases(ap, context, data):
    return {'knowledge_bases': await capabilities.list_knowledge_bases(ap, context.execution)}


@shared('retrieve_knowledge')
async def retrieve_knowledge(ap, context, data):
    kb = await capabilities.knowledge_base(ap, context.execution, data.kb_id)
    entries = await kb.retrieve(
        context.execution, data.query_text, settings={'top_k': data.top_k, 'filters': data.filters or {}}
    )
    return {'results': [entry.model_dump(mode='json') for entry in entries]}


@shared('vector_search')
async def vector_search(ap, context, data):
    return {
        'results': capabilities.plain(
            await ap.rag_runtime_service.vector_search(
                context.execution,
                data.collection_id,
                data.query_vector,
                data.top_k,
                data.filters,
                data.search_type,
                data.query_text,
                vector_weight=data.vector_weight,
            )
        )
    }


@shared('vector_upsert')
async def vector_upsert(ap, context, data):
    for rows in (data.vectors, data.metadata, data.documents):
        if rows is not None and len(rows) != len(data.ids):
            raise ValueError('ids, vectors, metadata and documents must have the same length')
    await ap.rag_runtime_service.vector_upsert(
        context.execution, data.collection_id, data.vectors, data.ids, data.metadata, data.documents
    )


@shared('vector_delete')
async def vector_delete(ap, context, data):
    return {
        'count': await ap.rag_runtime_service.vector_delete(
            context.execution, data.collection_id, data.file_ids, data.filters
        )
    }


@shared('vector_list')
async def vector_list(ap, context, data):
    items, total = await ap.rag_runtime_service.vector_list(
        context.execution, data.collection_id, data.filters, data.limit, data.offset
    )
    return {'items': capabilities.plain(items), 'total': total}


# Bots, messages and platforms


@shared('get_langbot_version')
async def get_langbot_version(ap, context, data):
    from ...utils import constants

    return {'version': constants.semantic_version}


@shared('get_bots')
async def get_bots(ap, context, data):
    return {'bots': capabilities.plain(await capabilities.list_bots(ap, context.execution))}


@shared('get_bot_info')
async def get_bot_info(ap, context, data):
    bot = await ap.bot_service.get_runtime_bot_info(context.execution, data.bot_uuid, include_secret=False)
    if not bot:
        raise ValueError(f'Bot with bot_uuid {data.bot_uuid} not found')
    return {'bot': capabilities.plain(bot)}


@shared(
    'reply_message',
    input_type=_input('ExecutionWorkflowReplyInput', message_chain=(list[Object], ...), quote_origin=(bool, False)),
)
async def reply_message(ap, context, data):
    chain = MessageChain.model_validate(data.message_chain)
    reason = await context.runtime.reply(chain, data.quote_origin)
    if reason:
        raise ValueError(reason)


@shared(
    'send_message',
    input_type=_input(
        'ExecutionWorkflowSendInput',
        bot_uuid=(str, ''),
        target_type=(Literal['person', 'group'], ...),
        target_id=(Text, ...),
        message_chain=(list[Object], ...),
    ),
)
async def send_message(ap, context, data):
    chain = MessageChain.model_validate(data.message_chain)
    if getattr(context.runtime, 'simulate', False):
        # A test run shows what would be sent, and to whom.
        shown = [Plain(text=f'→ {data.target_type} {data.target_id}\n'), *chain]
        context.runtime.replies.append(MessageChain(shown))
        return {'result': None, 'simulated': True}
    if getattr(context.runtime, 'target_sender', None) is None:
        raise ValueError('This workflow test has no sending bot')
    result = None
    if data.bot_uuid and data.bot_uuid != context.execution.bot_uuid:
        bot = await ap.platform_mgr.get_bot_by_uuid(context.execution, data.bot_uuid)
        if bot is None:
            raise ValueError('Target bot is not running')
        result = await bot.adapter.send_message(data.target_type, data.target_id, chain)
    else:
        await context.runtime.send(data.target_type, data.target_id, chain)
    return {'result': capabilities.plain(result)}


@shared(
    'call_platform_api',
    input_type=_input('ExecutionWorkflowPlatformInput', bot_uuid=(str, ''), action=(Text, ...), params=(Object, {})),
)
async def call_platform_api(ap, context, data):
    from ...workflow import operations

    result = await operations.platform(
        {'bot_uuid': data.bot_uuid, 'action': data.action, 'params': data.params},
        ap,
        context.runtime,
        capabilities.call_platform_api,
    )
    return capabilities.plain(result)


@shared(
    'request_interaction',
    input_type=_input(
        'ExecutionWorkflowInteractionInput',
        text=(Text, ...),
        actions=(list[Object], []),
        fields=(list[Object], []),
        timeout=(Annotated[float, Field(gt=0, le=86400, strict=False)], 600),
        responders=(Literal['actor', 'any'], 'actor'),
        step_id=(str, ''),
    ),
    output_type=_output('ExecutionWorkflowInteractionOutput', answered=(bool, ...)),
)
async def request_interaction(ap, context, data):
    from ...workflow import interaction

    return await interaction.ask(
        ap,
        context.runtime,
        text=data.text,
        actions=data.actions,
        fields=data.fields,
        seconds=data.timeout,
        responders=data.responders,
        step_id=data.step_id or 'ask',
    )


# Tools, code and the outside


@shared('list_tools')
async def list_tools(ap, context, data):
    return {'tools': capabilities.plain(await ap.tool_mgr.get_tool_catalog(context.execution))}


@shared('get_tool_detail')
async def get_tool_detail(ap, context, data):
    tool = await ap.tool_mgr.get_tool_detail(context.execution, data.tool_name)
    if tool is None:
        raise ValueError(f'Tool {data.tool_name} not found')
    return {'tool': capabilities.plain(tool)}


@shared(
    'call_tool',
    input_type=_input(
        'ExecutionWorkflowToolInput',
        tool_name=(Text, ...),
        parameters=(Object, {}),
        source=(str | None, None),
        source_id=(str | None, None),
        step_id=(str, ''),
    ),
    output_type=ResultOutput,
)
async def call_tool(ap, context, data):
    from ...workflow import agents

    return await agents.call_tool(ap, context, data)


@own(
    'run_code',
    _input('ExecutionCodeInput', code=(Text, ...), inputs=(Object, {})),
    _output('ExecutionCodeOutput', result=(Object, ...)),
    side_effect=True,
)
async def run_code(ap, context, data):
    from ...workflow import operations

    return {'result': await operations.code({'code': data.code, 'inputs': data.inputs}, ap, context.runtime)}


@own(
    'http_request',
    _input(
        'ExecutionHttpInput',
        url=(Text, ...),
        method=(str, 'GET'),
        headers=(list[Object], []),
        body=(str | None, None),
        timeout=(Annotated[float, Field(gt=0, le=30, strict=False)], 30),
    ),
    _output('ExecutionHttpOutput', status=(int, ...), body=(str, ...)),
    side_effect=True,
)
async def http_request(ap, context, data):
    from ...workflow import steps

    return await steps.request(data.model_dump())


@shared('get_box_status')
async def get_box_status(ap, context, data):
    box = ap.box_service
    return {
        'available': bool((await box.get_status(context.execution)).get('available')),
        'enabled': bool(box.enabled),
    }


# Storage


StorageScope = Literal['workflow', 'workspace']
StorageKey = _input('ExecutionWorkflowStorageInput', owner_type=(StorageScope, 'workspace'), key=(Text, ...))


def _owner(context: WorkflowExecutionContext, owner_type: str) -> str:
    # `workspace` is what plugins call workspace storage, so both see the same values.
    return context.workflow_uuid if owner_type == 'workflow' else context.execution.workspace_uuid


@shared('get_binary_storage', input_type=StorageKey)
async def get_binary_storage(ap, context, data):
    value = await capabilities.storage_get(
        ap, context.execution, data.owner_type, _owner(context, data.owner_type), data.key
    )
    try:
        text = None if value is None else value.decode()
    except UnicodeDecodeError:
        text = None
    return {
        'value_base64': base64.b64encode(value or b'').decode(),
        'value': text,
        'found': value is not None,
    }


@shared(
    'set_binary_storage',
    input_type=_input(
        'ExecutionWorkflowSetStorageInput', owner_type=(StorageScope, 'workspace'), key=(Text, ...), value=(str, ...)
    ),
)
async def set_binary_storage(ap, context, data):
    await capabilities.storage_set(
        ap,
        context.execution,
        data.owner_type,
        _owner(context, data.owner_type),
        data.key,
        base64.b64encode(data.value.encode()).decode(),
    )


@shared('delete_binary_storage', input_type=StorageKey)
async def delete_binary_storage(ap, context, data):
    await capabilities.storage_delete(
        ap, context.execution, data.owner_type, _owner(context, data.owner_type), data.key
    )


@shared(
    'get_binary_storage_keys',
    input_type=_input('ExecutionWorkflowStorageKeysInput', owner_type=(StorageScope, 'workspace')),
    output_type=KeysOutput,
)
async def get_binary_storage_keys(ap, context, data):
    return {
        'keys': await capabilities.storage_list(
            ap, context.execution, data.owner_type, _owner(context, data.owner_type)
        )
    }


# Remembered values


StateScope = Literal['run', 'session', 'user', 'bot_user', 'group', 'workflow']
StateKey = _input('ExecutionWorkflowStateInput', scope=(StateScope, ...), key=(Text, ...))


@shared('state_get', input_type=StateKey)
async def state_get(ap, context, data):
    value = await context.state.read(data.scope)
    for part in data.key.split('.'):
        value = value.get(part) if isinstance(value, dict) else None
    return {'value': value}


@shared(
    'state_set',
    input_type=_input(
        'ExecutionWorkflowSetStateInput', scope=(StateScope, ...), key=(Text, ...), value=(JsonValue, ...)
    ),
)
async def state_set(ap, context, data):
    await context.state.write(data.scope, [{'key': data.key, 'value': data.value}])
    return {'success': True}


@shared('state_delete', input_type=StateKey)
async def state_delete(ap, context, data):
    await context.state.write(data.scope, [{'key': data.key, 'op': 'delete'}])
    return {'success': True}


@shared(
    'state_list',
    input_type=_input(
        'ExecutionWorkflowStateListInput', scope=(StateScope, ...), prefix=(str | None, None), limit=(Positive, 100)
    ),
)
async def state_list(ap, context, data):
    keys = sorted(key for key in await context.state.read(data.scope) if key.startswith(data.prefix or ''))
    return {'keys': keys[: data.limit], 'has_more': len(keys) > data.limit}


@own(
    'state_update',
    _input(
        'ExecutionStateUpdateInput',
        scope=(StateScope, ...),
        items=(list[Object], ...),
        expires_at=(str | None, None),
    ),
    _output('ExecutionStateUpdateOutput', values=(Object, ...)),
    side_effect=True,
)
async def state_update(ap, context, data):
    """Set, add to, append, remove or forget several values in one transaction."""
    expires_at = datetime.fromisoformat(data.expires_at) if data.expires_at else None
    return {'values': await context.state.write(data.scope, data.items, expires_at)}


@own(
    'conversation_messages',
    _input(
        'ExecutionConversationInput',
        scope=(Literal['conversation', 'group'], 'conversation'),
        limit=(Annotated[int, Field(ge=1, le=1000)], 200),
        since_hours=(Annotated[float, Field(gt=0, strict=False)] | None, None),
    ),
    _output('ExecutionConversationOutput', messages=(list[Object], ...), text=(str, ...), count=(Nonnegative, ...)),
)
async def conversation_messages(ap, context, data):
    from ...workflow import operations

    return await operations.history(data.model_dump(exclude_none=True), ap, context.runtime)


@own(
    'data_table',
    _input(
        'ExecutionDataTableInput',
        table=(Text, ...),
        action=(Literal['insert', 'find', 'update', 'delete', 'count'], ...),
        values=(Object, {}),
        filters=(list[Object], []),
        row_id=(str | None, None),
        order_by=(str | None, None),
        descending=(bool, False),
        limit=(Annotated[int, Field(ge=1, le=200)] | None, None),
    ),
    _output(
        'ExecutionDataTableOutput',
        rows=(list[Object], ...),
        row=(Object | None, None),
        count=(Nonnegative, ...),
        id=(str | None, None),
    ),
    side_effect=True,
)
async def data_table(ap, context, data):
    """Add, find, update, delete or count rows of a Workspace data table."""
    from ..http.service.workflow_tables import shared_tables

    return await shared_tables(ap).step(
        context.execution,
        data.model_dump(),
        simulate=getattr(context.runtime, 'simulate', False) is True,
    )


# Other processors


@own(
    'run_agent',
    _input(
        'ExecutionRunAgentInput',
        agent=(Object, ...),
        text=(Text, ...),
        deliver=(bool, False),
        use_history=(bool, True),
        step_id=(str, ''),
    ),
    _output('ExecutionRunAgentOutput', text=(str, ...)),
    side_effect=True,
)
async def run_agent(ap, context, data):
    from ...workflow import agents

    return {
        'text': await agents.run_agent(
            ap,
            context.runtime,
            context.message,
            config=data.agent,
            text=data.text,
            deliver=data.deliver,
            use_history=data.use_history,
            step_id=f'{context.workflow_uuid}:{data.step_id}',
            # It lives in the workflow only, so no Agent of the Workspace owns the run.
            processor_id=None,
        )
    }


@own(
    'run_processor',
    _input(
        'ExecutionRunProcessorInput',
        target_type=(Literal['agent', 'chat', 'workflow', 'event_processor'], ...),
        target_uuid=(Text, ...),
        text=(str, ''),
        deliver=(bool, True),
        step_id=(str, ''),
    ),
    _output('ExecutionRunProcessorOutput', text=(str, ...)),
    side_effect=True,
)
async def run_processor(ap, context, data):
    from ...workflow import agents

    return await agents.run_processor(ap, context, data)


@own(
    'dispatch_agent',
    _input(
        'ExecutionDispatchAgentInput',
        target_uuid=(Text, ...),
        text=(Text, ...),
        artifact_ids=(list[Text], ...),
        step_id=(Text, ...),
        seq=(Positive, ...),
        loop_path=(list[tuple[str, Nonnegative]], ...),
    ),
    _output('ExecutionDispatchAgentOutput', request_id=(str, ...), run_id=(str, ...), status=(str, ...)),
    side_effect=True,
)
async def dispatch_agent(ap, context, data):
    from ...workflow import agent_dispatch

    return await agent_dispatch.dispatch(ap, context.runtime, data)


@own(
    'agent_receipt',
    _input('ExecutionAgentReceiptInput', request_id=(Text, ...), action=(Literal['query', 'cancel'], ...)),
    _output('ExecutionAgentReceiptOutput', run_id=(str, ...), status=(str, ...), output_artifact_ids=(list[str], ...)),
    side_effect=True,
)
async def agent_receipt(ap, context, data):
    from ...workflow import agent_dispatch

    return await agent_dispatch.receipt(ap, context.runtime, data)


# Workspace operations


async def _request_context(ap, context):
    from .processor_context import build_processor_request_context

    return await build_processor_request_context(
        ap,
        workspace_uuid=context.execution.workspace_uuid,
        processor_kind='workflow',
        processor_uuid=context.workflow_uuid,
        run_id=context.run_id,
        operation_ids=context.operations,
        trigger_actor=getattr(context.runtime, 'user_id', None) or None,
    )


@shared('list_application_operations')
async def list_application_operations(ap, context, data):
    from .granted_operations import domains, list_granted

    operations = list_granted(ap, await _request_context(ap, context), consumer='processor')
    return {'operations': [item.as_dict() for item in operations], 'domains': domains(operations)}


@shared('call_application_operation')
async def call_application_operation(ap, context, data):
    from .granted_operations import call

    level = max(depth.get(), getattr(context.runtime, 'depth', 0)) + 1
    if level > MAX_DEPTH:
        raise ValueError(f'Processors call each other more than {MAX_DEPTH} levels deep')
    if data.operation_id not in context.operations:
        raise ValueError(f'This workflow may not use {data.operation_id}; save it again with the right permissions')
    token = depth.set(level)
    try:
        return await call(
            ap, await _request_context(ap, context), data.operation_id, data.arguments, consumer='processor'
        )
    finally:
        depth.reset(token)
