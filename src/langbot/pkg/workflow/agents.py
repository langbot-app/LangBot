"""Let a workflow step run an Agent, a tool or another processor and use what it answers."""

import json
import time
import typing
import uuid
from contextlib import aclosing

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain
from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.event import (
    ActorContext,
    RawEventRef,
    SubjectContext,
)
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from ..agent.runner.config_resolver import RunnerConfigResolver
from ..agent.runner.errors import RunnerExecutionError
from ..agent.runner.host_models import (
    AgentBinding,
    AgentEventEnvelope,
    BindingScope,
    DeliveryPolicy,
    StatePolicy,
)
from ..agent.runner.platform_tools import resolve_agent_platform_tool_names
from ..agent.runner.resource_policy import ResourcePolicyProjector
from ..i18n import t
from . import access
from .operations import STEP_ONLY_TOOLS

MAX_DEPTH = 8


def output_text(output) -> str:
    content = getattr(output, 'all_content', None) or getattr(output, 'content', None)
    if content is None or isinstance(content, str):
        return content or ''
    if isinstance(content, list):
        parts = [item.model_dump(mode='json') if hasattr(item, 'model_dump') else item for item in content]
        return ''.join(str(item.get('text') or '') if isinstance(item, dict) else str(item) for item in parts)
    return str(content)


def _envelope(runtime, message, text) -> AgentEventEnvelope:
    """The event the Agent sees: the one that started the workflow, asking what the step says."""
    if runtime.envelope is not None:
        envelope = runtime.envelope()
        kept = [
            item
            for item in envelope.input.contents
            if (item.get('type') if isinstance(item, dict) else getattr(item, 'type', None)) != 'text'
        ]
        envelope.input = AgentInput(
            text=text,
            contents=[{'type': 'text', 'text': text}, *kept],
            attachments=envelope.input.attachments,
        )
        return envelope
    session = runtime.platform_session or {}
    context = (session.get('authorization') or {}).get('platform_context') or {}
    delivery = dict(context.get('delivery') or {})
    target = delivery.get('reply_target') or {}
    event_type = context.get('event_type') or 'message.received'
    return AgentEventEnvelope(
        event_id='',
        event_type=event_type,
        event_time=int(time.time()),
        source='webui' if runtime.test else 'api',
        source_event_type=event_type,
        bot_id=runtime.execution_context.bot_uuid,
        conversation_id=f'{target["target_type"]}_{target["target_id"]}' if target.get('target_id') else None,
        actor=ActorContext.model_validate(
            context.get('actor')
            or {'actor_type': 'user', 'actor_id': message.get('sender_id') or 'workflow', 'actor_name': None}
        ),
        subject=SubjectContext.model_validate(context['subject']) if context.get('subject') else None,
        input=AgentInput(text=text, contents=[{'type': 'text', 'text': text}]),
        delivery=DeliveryContext.model_validate(
            {'surface': 'webui' if runtime.test else 'platform', 'supports_streaming': False, **delivery}
        ),
        raw_ref=RawEventRef(ref_id=str(uuid.uuid4()), storage_key=None),
        data=context.get('data') or {},
    )


def agent_request_id(workflow_uuid: str, execution_uuid: str, occurrence_id: str) -> str:
    identity = (workflow_uuid, execution_uuid, occurrence_id)
    if not all(isinstance(value, str) and value.strip() for value in identity):
        raise ValueError('Workflow dispatch requires a stable step occurrence')
    return 'workflow:' + uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(identity)).hex


async def submit_agent(ap, runtime, caller, *, occurrence_id: str, processor_id: str, text: str, artifact_ids=None):
    """Host-only delegation. A retry reuses the occurrence, a loop iteration gets its own."""
    if runtime.test or runtime.simulate or runtime.execution_context is None:
        raise PermissionError('Only live, authenticated workflows can delegate')
    request_id = agent_request_id(runtime.workflow_uuid, runtime.run_id, occurrence_id)
    receipt = await ap.agent_run_orchestrator.handoffs.submit(
        caller,
        request_id,
        processor_id,
        text,
        source='workflow',
        artifact_ids=artifact_ids,
        execution=runtime.execution_context,
    )
    return dict(receipt, request_id=request_id)


async def run_agent(ap, runtime, message, *, config, text, deliver, use_history, step_id, processor_id) -> str:
    """Run one Agent turn. ``deliver`` sends the answer to the user as the Agent itself would."""
    _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(config)
    if not runner_id:
        raise ValueError('Choose how this Agent runs')
    envelope = _envelope(runtime, message, text)
    envelope.event_id = f'workflow:{step_id}:{uuid.uuid4()}'
    envelope.workspace_id = runtime.execution_context.workspace_uuid
    if not use_history:
        envelope.conversation_id = None
    elif runtime.test and runtime.session_id:
        envelope.conversation_id = f'workflow-test:{runtime.session_id}'
    event_type = envelope.event_type
    # Streaming and file replies only exist for a message on a real bot.
    live = deliver and event_type == 'message.received' and runtime.delivery is not None
    envelope.delivery.supports_streaming = live
    binding = AgentBinding(
        binding_id=f'workflow:{step_id}',
        scope=BindingScope(scope_type='agent', scope_id=processor_id or runtime.workflow_uuid),
        event_types=[event_type],
        runner_id=runner_id,
        runner_config=runner_config,
        max_concurrent_runs=config.get('max_concurrent_runs', 0),
        resource_policy=ResourcePolicyProjector.from_agent_config(
            config,
            runner_config,
            allowed_platform_tool_names=[
                name
                for name in resolve_agent_platform_tool_names(config, event_type)
                # The flow decides what to send when the answer is only collected.
                if live or name not in STEP_ONLY_TOOLS
            ],
        ),
        state_policy=StatePolicy(state_scopes=['conversation', 'actor', 'subject', 'runner']),
        delivery_policy=DeliveryPolicy(enable_streaming=live, enable_reply=live, enable_interactions=live),
        agent_id=processor_id,
        processor_type='agent',
        processor_id=processor_id,
    )
    answer = ''
    parts: list[str] = []
    cancelled = False

    async def observe(result):
        # Normalization omits run.cancelled from the message stream. Let the orchestrator finalize the run first.
        nonlocal cancelled
        if result.get('type') == 'run.cancelled':
            cancelled = True

    adapter_context = {'_execution_context': runtime.execution_context, **(runtime.delivery if live else {})}
    adapter_context['_result_observer'] = observe
    scope = getattr(runtime, 'sandbox_scope', None)
    if scope is not None:
        adapter_context['_sandbox_scope'] = scope
    async with aclosing(ap.agent_run_orchestrator.run(envelope, binding, adapter_context=adapter_context)) as stream:
        async for output in stream:
            current = output_text(output)
            if type(output).__name__ == 'MessageChunk':
                answer = current or answer
            elif current:
                parts.append(current)
                answer = ''
    if cancelled:
        raise RunnerExecutionError(runner_id, t('Task was cancelled'), error_code='cancelled')
    answer = '\n'.join([*parts, answer] if answer else parts).strip()
    if not deliver:
        return answer
    chain = MessageChain([Plain(text=answer)])
    if live:
        runtime.replies.append(chain)
    elif answer:
        reason = await runtime.reply(chain)
        if reason:
            raise ValueError(reason)
    return answer


async def run_processor(ap, context, data) -> dict:
    """Run an existing processor and return what it answered."""
    runtime = context.runtime
    if data.target_type == 'agent':
        entity = await ap.agent_service.get_agent(runtime.execution_context, data.target_uuid)
        if not entity or entity.get('kind') != 'agent':
            raise ValueError('The Agent was not found')
        if not data.text.strip():
            raise ValueError('There is nothing to ask the Agent')
        return {
            'text': await run_agent(
                ap,
                runtime,
                context.message,
                config=entity.get('config'),
                text=data.text,
                deliver=data.deliver,
                use_history=True,
                step_id=f'{context.workflow_uuid}:{data.step_id}',
                processor_id=data.target_uuid,
            )
        }
    if runtime.call is None:
        raise ValueError('This processor cannot be called here')
    if runtime.depth >= MAX_DEPTH:
        raise ValueError(f'Processors call each other more than {MAX_DEPTH} levels deep')
    return await runtime.call(data.target_type, data.target_uuid, data.text, data.deliver)


def _value(item) -> typing.Any:
    if hasattr(item, 'model_dump'):
        return item.model_dump(mode='json')
    if isinstance(item, (list, tuple)):
        return [_value(part) for part in item]
    if isinstance(item, dict):
        return {key: _value(part) for key, part in item.items()}
    return item if item is None or isinstance(item, (str, int, float, bool)) else str(item)


def tool_output(result) -> dict:
    """Plugins and MCP servers answer with text, JSON or content parts."""
    value = _value(result)
    parts = value if isinstance(value, list) else [value]
    if all(isinstance(part, dict) and part.get('type') in ('text', 'image_url', 'image_base64') for part in parts):
        text = '\n'.join(str(part.get('text') or '') for part in parts if part.get('type') == 'text')
        value = text
    else:
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return {'text': text, 'result': value}


def field_type(field) -> str | None:
    """The type a schema field takes; optional ones list it next to null."""
    field = field if isinstance(field, dict) else {}
    kinds = [
        field.get('type'),
        *(option.get('type') for option in field.get('anyOf') or [] if isinstance(option, dict)),
    ]
    return next((kind for kind in kinds if isinstance(kind, str) and kind != 'null'), None)


def tool_parameters(schema, raw) -> dict:
    """Turn rendered text into what the tool's schema asks for; empty optional values are left out."""
    from .values import number, yes_no

    schema = schema if isinstance(schema, dict) else {}
    required = set(schema.get('required') or [])
    parameters = {}
    for name, value in raw.items():
        kind = field_type((schema.get('properties') or {}).get(name))
        if value in (None, ''):
            if name in required:
                raise ValueError(f'{name} is required')
            continue
        if kind in ('integer', 'number'):
            converted = number(value)
            if converted is None or (kind == 'integer' and not isinstance(converted, int)):
                raise ValueError(f'{name} must be a number')
            value = converted
        elif kind == 'boolean':
            value = yes_no(value)
            if value is None:
                raise ValueError(f'{name} must be yes or no')
        elif kind in ('array', 'object') and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                if kind == 'object':
                    raise ValueError(f'{name} must be JSON') from exc
                value = [part.strip() for part in value.splitlines() if part.strip()]
        elif kind == 'string' and not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        parameters[name] = value
    missing = required - set(parameters)
    if missing:
        raise ValueError(f'{sorted(missing)[0]} is required')
    return parameters


async def call_tool(ap, context, data) -> dict:
    """Run one tool of a plugin or MCP server for a workflow."""
    from ..agent.runner.execution_context import build_execution_query

    runtime = context.runtime
    item = await find_tool(ap, context.execution, data.tool_name, data.source, data.source_id)
    envelope = _envelope(runtime, context.message, context.message.get('text') or '')
    envelope.event_id = f'workflow:{context.workflow_uuid}:{data.step_id}:{uuid.uuid4()}'
    envelope.workspace_id = context.execution.workspace_uuid
    query = build_execution_query(envelope, [], context.execution)
    object.__setattr__(query, '_execution_context', context.execution)
    result = await ap.tool_mgr.execute_func_call(
        data.tool_name,
        data.parameters,
        query,
        source_ref={'source': item['source'], 'source_id': item.get('source_id')},
    )
    return {'result': _value(result)}


async def find_tool(ap, execution, name, source=None, source_id=None) -> dict:
    catalog = await ap.tool_mgr.get_tool_catalog(execution)
    item = next(
        (
            entry
            for entry in catalog
            if entry.get('name') == name
            and (not source or entry.get('source') == source)
            and (not source_id or entry.get('source_id') == source_id)
        ),
        None,
    )
    if item is None:
        raise ValueError('The tool is not available; check its plugin or MCP server')
    return item


async def tool(step_id, config, message, ap, runtime):
    """The step that uses one tool."""
    name, source, source_id = config['tool'], config.get('source') or None, config.get('source_id') or None
    item = await find_tool(ap, runtime.execution_context, name, source, source_id)
    parameters = tool_parameters(item.get('parameters'), dict(config.get('params') or {}))
    if runtime.simulate:
        return {'text': '', 'result': None, 'simulated': True}
    answer = await access.invoke(
        ap,
        runtime,
        'call_tool',
        {
            'tool_name': name,
            'parameters': parameters,
            'source': source,
            'source_id': source_id,
            'step_id': step_id,
        },
        message=message,
    )
    return tool_output(answer['result'])


async def operation(step_id, config, message, ap, runtime):
    """The step that uses one operation of LangBot itself."""
    name, raw = config['operation'], dict(config.get('params') or {})
    spec = next((item for item in runtime.step_operations() if item['id'] == name), None)
    if spec is None:
        raise ValueError(f'The operation {name} is not available')
    parameters = tool_parameters(spec['input_schema'], raw)
    if spec['side_effect'] and runtime.simulate:
        return {'text': '', 'result': None, 'simulated': True}
    if name.startswith('execution.'):
        result = await access.invoke(ap, runtime, name.removeprefix('execution.'), parameters, message=message)
        # One value is easier to use than an object around it.
        for key in ('value', 'values', 'keys', 'items', 'results', 'vectors', 'bots', 'bot'):
            if key in result:
                result = result[key]
                break
        return tool_output(result)
    answer = await access.invoke(
        ap,
        runtime,
        'call_application_operation',
        {'operation_id': name, 'arguments': parameters},
        message=message,
    )
    if not answer['ok']:
        raise ValueError((answer.get('error') or {}).get('message') or f'{name} failed')
    return tool_output(answer['result'])
