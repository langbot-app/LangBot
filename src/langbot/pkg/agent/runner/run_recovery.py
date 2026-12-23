"""Dispatch explicit retry/resume requests through the normal Host Runner path."""

from __future__ import annotations

import asyncio
import contextlib
import json
from uuid import uuid4

from langbot_plugin.api.entities.builtin.platform import entities as platform_entities
from langbot_plugin.api.entities.builtin.platform import events as platform_events

from ...api.http.context import ExecutionContext
from .host_models import AgentEventEnvelope
from .interaction_store import InteractionStore
from .pipeline_entry import build_pipeline_query
from .run_ledger_store import RunLedgerStore, TERMINAL_STATUSES, TerminalWriteDeferred


class _RecoveryDeliveryAdapter:
    """Keep Pipeline output stages while replying from the durable event target."""

    def __init__(self, adapter, event, *, quote_origin):
        self._adapter = adapter
        self._target = event.delivery.reply_target or {}
        if not self._target.get('target_type') or not self._target.get('target_id'):
            raise ValueError('Recovery input has no complete reply target')
        self._context = {
            'event_type': event.event_type,
            'data': event.data,
            'delivery': event.delivery.model_dump(mode='json'),
            'quote_origin': quote_origin,
        }
        if quote_origin and (
            not self._target.get('message_id')
            or not (
                callable(getattr(adapter, 'reply_to_event', None)) or callable(getattr(adapter, 'get_message', None))
            )
        ):
            raise ValueError('This platform cannot restore the original message for a quoted Pipeline reply')

    def __getattr__(self, name):
        return getattr(self._adapter, name)

    async def is_stream_output_supported(self):
        return False

    async def reply_message(self, message_source, message, quote_origin=False):
        target_type, target_id = self._target['target_type'], self._target['target_id']
        reply_to_event = getattr(self._adapter, 'reply_to_event', None)
        if callable(reply_to_event):
            return await reply_to_event(
                context={**self._context, 'quote_origin': quote_origin},
                target_type=target_type,
                target_id=target_id,
                message=message,
            )
        if quote_origin:
            source = await self._adapter.get_message(
                chat_type=target_type,
                chat_id=target_id,
                message_id=self._target['message_id'],
            )
            return await self._adapter.reply_message(source, message, quote_origin=True)
        return await self._adapter.send_message(target_type, target_id, message)


def _has_redacted_content(value):
    if isinstance(value, dict):
        return value.get('content_redacted') is True or any(_has_redacted_content(v) for v in value.values())
    return isinstance(value, list) and any(_has_redacted_content(v) for v in value)


async def _resume_events(store, source_run_id, from_sequence, *, committed_only=False):
    """Retain the actual Runner cursor even when the Runner opts out of transient frames."""
    authorization = await store.get_run_authorization(source_run_id)
    events = []
    size = 0

    def retain(item):
        nonlocal size
        if committed_only and item['type'] in {'message.delta', 'run.progress', 'processor.log'}:
            return
        # JSON list brackets or the comma and space before the next entry.
        size += len(json.dumps(item).encode()) + 2
        if len(events) >= 1000 or size > 1024 * 1024:
            raise ValueError('Resume checkpoint exceeds the bounded context; inspect prior effects before retrying')
        events.append(item)

    for item in authorization.get('recovery_checkpoint', []):
        retain(item)
    last_sequence = 0
    cursor = None
    while True:
        page, cursor, _, more = await store.page_run_events(run_id=source_run_id, after_sequence=cursor, limit=100)
        for item in page:
            if item['source'] == 'runner':
                last_sequence = item['sequence']
                retain(item)
        if not more:
            break
    if from_sequence is not None and from_sequence != last_sequence:
        raise ValueError(
            f'Resume requires the latest committed Runner sequence ({last_sequence}); rewinding is not supported'
        )
    outstanding = set()
    for event in events:
        data = event['data']
        if event['type'] == 'tool.call.started':
            outstanding.add(data.get('tool_call_id'))
        elif event['type'] == 'tool.call.completed':
            outstanding.discard(data.get('tool_call_id'))
    if outstanding:
        raise ValueError('A tool has no committed completion; inspect its effects before retrying')
    return events, last_sequence


async def _interrupted_question(engine, source, event, binding, processor_id):
    """Match the original human and delivery scope before asking a fresh question."""
    actor = event.actor
    target = event.delivery.reply_target or {}
    if event.event_type != 'message.received' or not actor or actor.actor_type != 'user' or not actor.actor_id:
        return None
    if not event.bot_id or not event.workspace_id or not target.get('target_type') or not target.get('target_id'):
        return None
    if (
        event.thread_id != source.get('thread_id')
        or event.ledger_conversation_id != source.get('conversation_id')
        or binding.processor_id != processor_id
    ):
        return None
    return await InteractionStore(engine).get_interrupted_question(
        source_run=source,
        processor_type=binding.processor_type,
        processor_id=processor_id,
        actor_id=actor.actor_id,
        target_type=target['target_type'],
        target_id=target['target_id'],
    )


async def dispatch_recovery(ap, source, *, resume=False, from_sequence=None, reason=None):
    """Return the new execution; leave the source attempt and its results intact."""
    if source['status'] not in TERMINAL_STATUSES:
        raise ValueError('Only terminal runs can be retried or resumed')
    if resume and source['status'] == 'completed':
        raise ValueError('A completed run has no interrupted work to resume')
    engine = ap.persistence_mgr.get_db_engine()
    store = RunLedgerStore(engine)
    authorization = await store.get_run_authorization(source['run_id'])
    snapshot = authorization.get('recovery_event')
    if not isinstance(snapshot, dict) or _has_redacted_content(snapshot):
        raise ValueError('This run has no complete durable input; submit the original input again')
    event = AgentEventEnvelope.model_validate(snapshot)
    if event.workspace_id != source['workspace_id'] or event.bot_id != source['bot_id']:
        raise ValueError('Recovery input does not match the recorded execution scope')
    placement = await ap.workspace_service.get_execution_binding(source['workspace_id'])
    context = ExecutionContext(
        instance_uuid=placement.instance_uuid,
        workspace_uuid=placement.workspace_uuid,
        placement_generation=placement.placement_generation,
        bot_uuid=source['bot_id'],
        pipeline_uuid=authorization.get('processor_id') if authorization.get('processor_type') == 'pipeline' else None,
    )
    processor_id = source.get('agent_id') or authorization.get('processor_id')
    if not processor_id:
        raise ValueError('Run has no processor to dispatch')
    orchestrator = ap.agent_run_orchestrator
    bound_plugins = None
    if authorization.get('processor_type') == 'pipeline':
        pipeline = await ap.pipeline_service.get_pipeline(context, processor_id, include_secret=True)
        if not pipeline:
            raise ValueError('Pipeline is no longer available in this Workspace')
        query, binding, bound_plugins = await build_pipeline_query(ap, context, event, processor_id, pipeline)
    else:
        agent = await ap.agent_service.get_agent(context, processor_id)
        if not agent or agent.get('kind') != authorization.get('processor_type'):
            raise ValueError('Processor is no longer available in this Workspace')
        from ...platform.botmgr import RuntimeBot

        binding = RuntimeBot._agent_product_to_binding(agent, {}, event.event_type, event.bot_id)
        query = None
    if binding is None or binding.runner_id != source['runner_id']:
        raise ValueError('Processor Runner has changed; submit a new request')
    binding.binding_id = source['binding_id']
    descriptor = await orchestrator.registry.get(context, binding.runner_id, bound_plugins)
    events, sequence = [], None
    metadata = descriptor.raw_manifest.get('metadata', {})
    committed_only = metadata.get('resume_checkpoint') == 'committed_events'
    if resume:
        if not descriptor.supports_resume():
            raise ValueError('This Runner does not support checkpoint resume')
        events, sequence = await _resume_events(
            store,
            source['run_id'],
            from_sequence,
            committed_only=committed_only,
        )
    request = {
        'mode': 'resume' if resume else 'retry',
        'source_run_id': source['run_id'],
        'from_sequence': sequence,
        'events': events,
        'reason': reason,
    }
    adapter = None
    if event.delivery.surface == 'platform' and event.delivery.reply_target:
        bot = await ap.bot_mgr.get_bot_by_uuid(context, event.bot_id)
        if bot is None:
            raise ValueError('The original delivery bot is no longer available')
        adapter = bot.adapter
        if (
            resume
            and committed_only
            and metadata.get('resume_questions') is True
            and binding.delivery_policy.enable_interactions
            and descriptor.supports_interactions()
        ):
            question = await _interrupted_question(engine, source, event, binding, processor_id)
            if question is not None:
                request['interrupted_question'] = question
    output_pipeline = None
    if query is not None and adapter is not None:
        output_pipeline = await ap.pipeline_mgr.prepare_pipeline(context, pipeline)
        query.adapter = _RecoveryDeliveryAdapter(
            adapter, event, quote_origin=query.pipeline_config['output']['misc']['quote-origin']
        )
        query.resp_message_chain = []
        query.message_event = platform_events.MessageReceivedEvent(
            timestamp=query.message_event.time or 0.0,
            message_id=str(event.delivery.reply_target.get('message_id') or ''),
            message_chain=query.message_chain,
            sender=platform_entities.User(id=query.sender_id),
            chat_type='group' if query.launcher_type.value == 'group' else 'private',
            chat_id=query.launcher_id,
        ).to_legacy_event()
        # Recovered Pipeline output follows its normal filters/wrapper/sender,
        # never the Agent-only direct reply shortcut.
        event.delivery.supports_streaming = False
    run_id = str(uuid4())
    event = event.model_copy(update={'event_id': f'recovery:{run_id}'}, deep=True)
    record, created = await store.create_recovery_run(
        source_run_id=source['run_id'],
        run_id=run_id,
        event_id=event.event_id,
        metadata={
            'processor_type': binding.processor_type,
            'processor_id': processor_id,
            'recovery': {key: request[key] for key in ('mode', 'source_run_id', 'from_sequence', 'reason')},
        },
    )
    if not created:
        return record

    async def execute():
        tenant_scope = getattr(ap.persistence_mgr, 'tenant_scope', None)
        async with tenant_scope(context.workspace_uuid) if tenant_scope else contextlib.nullcontext():
            await execute_in_scope()

    async def execute_in_scope():
        try:
            await ap.workspace_service.get_execution_binding(
                context.workspace_uuid, expected_generation=context.placement_generation
            )
            adapter_context = {
                '_execution_context': context,
                '_delivery_adapter': adapter,
                '_recovery': {'run_id': run_id, 'request': request},
            }
            if query is not None:
                adapter_context['_query'] = query
                if output_pipeline is not None:
                    adapter_context['_recovery_delivery_adapter'] = query.adapter
            async with contextlib.aclosing(orchestrator.run(event, binding, bound_plugins, adapter_context)) as results:
                async for result in results:
                    from langbot_plugin.api.entities.builtin.provider.message import Message

                    if output_pipeline is not None and isinstance(result, Message):
                        await output_pipeline.deliver_runner_result(query, result)
        except TerminalWriteDeferred:
            raise
        except BaseException as exc:
            latest = await store.get_run(run_id)
            if latest and latest['status'] not in TERMINAL_STATUSES:
                await store.finalize_run(
                    run_id=run_id,
                    status='cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed',
                    status_reason=str(exc) or type(exc).__name__,
                )
            raise

    try:
        ap.task_mgr.create_user_task(
            execute(),
            kind='runner-recovery',
            name=run_id,
            instance_uuid=context.instance_uuid,
            workspace_uuid=context.workspace_uuid,
            placement_generation=context.placement_generation,
        )
    except Exception as exc:
        await store.finalize_run(run_id=run_id, status='failed', status_reason=str(exc))
        raise
    return record
