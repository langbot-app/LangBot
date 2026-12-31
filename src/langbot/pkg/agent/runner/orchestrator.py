"""Agent run orchestrator for coordinating runner execution."""

from __future__ import annotations

import time
import sys
import asyncio
import contextlib
import re
import copy
import dataclasses
import uuid
import typing
from uuid import uuid4

from langbot_plugin.api.entities.builtin.provider import message as provider_message
from langbot_plugin.api.entities.builtin.provider import prompt as provider_prompt
from langbot_plugin.api.entities.builtin.pipeline import query as pipeline_query

from .reply_stream import ReplyStreamRequest, ReplyStreamSession
from .context_extensions import prepare_run_context, snapshot_turn_context
from ..delegation import reusable_delegation_scope
from ...utils import perf
from ...core import app
from ...entity.persistence.agent_run import PRIVATE_ID_PREFIX
from ...i18n import t
from ...i18n.workspace import get_workspace_language
from ...api.http.context import ExecutionContext
from ...persistence.dialect import PersistenceWriteTimeoutError, persistence_write_deadline
from ...pipeline.pool import get_query_execution_context
from .binding_resolver import AgentBindingResolver
from .concurrency import AgentConcurrency
from .context_builder import RunnerContextBuilder, RunnerContextPayload
from .descriptor import RunnerDescriptor
from .errors import RunnerExecutionError
from .config_schema import extract_knowledge_base_uuids, extract_prompt_config
from .execution_context import (
    append_mcp_resource_context_to_event,
    build_mcp_resource_context_addition,
    build_execution_query,
    prepare_execution_query,
    project_mcp_resource_config,
)
from .host_models import AgentBinding, AgentEventEnvelope
from .invoker import RunnerInvoker
from .handoff import EventHandoff
from .interaction_manager import InteractionManager
from .query_bridge import QueryRunBridge
from .registry import RunnerRegistry
from .resource_builder import AgentResourceBuilder
from .platform_tools import PLATFORM_TOOLS_BY_NAME, freeze_platform_context
from .result_normalizer import AgentResultNormalizer
from .run_journal import AgentRunJournal, runner_diagnostics
from .run_ledger_store import TerminalRunTransitionError, TerminalWriteDeferred
from ...utils.execution_lease import defer_run_outcome, terminal_run_outcome
from .session_registry import AgentRunSessionRegistry, get_session_registry
from .state_scope import build_state_context
from . import session_controls
from ...provider.tools.loaders import skill as skill_loader
from ...provider.tools.loaders.native import SANDBOX_TOOL_NAMES
from ...telemetry import resources as telemetry_resources
from ...telemetry import trace as trace_mod
from ...telemetry.execution import bind_trace as bind_execution_trace
from ...telemetry.execution import close_trace as close_execution_trace
from ...telemetry.execution import record as record_execution


_TERMINAL_WRITE_SECONDS = 10.0
_THINK_BLOCK_PATTERN = re.compile(r'<think>.*?(?:</think>|$)', re.IGNORECASE | re.DOTALL)


def _visible_auto_reply_text(content: str) -> str:
    visible = _THINK_BLOCK_PATTERN.sub('', content)
    for size in range(min(7, len(visible)), 0, -1):
        if any(tag.startswith(visible[-size:].lower()) for tag in ('<think>', '</think>')):
            return visible[:-size]
    return visible


async def _await_run_cleanup(operation, logger, description, *, timeout=20):
    """Bound cleanup and defer repeated caller cancellation until finalization finishes."""
    cancellation = None
    deadline = asyncio.get_running_loop().time() + timeout
    try:
        task = asyncio.create_task(operation())
        while not task.done():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                task.cancel()
                task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                raise TimeoutError('Cleanup deadline exceeded')
            try:
                await asyncio.wait_for(asyncio.shield(task), remaining)
            except asyncio.CancelledError as exc:
                cancellation = exc
            except asyncio.TimeoutError:
                continue
        if task.cancelled():
            raise RuntimeError('Cleanup operation was cancelled')
        task.result()
    except Exception as exc:
        logger.warning(f'{description}: {exc}')
    return cancellation


def _group_steering_actor(event):
    target = getattr(getattr(event, 'delivery', None), 'reply_target', None) or {}
    if target.get('target_type') == 'group':
        return getattr(event.actor, 'actor_id', None)
    return None


class AgentRunOrchestrator:
    """Coordinate one Runner execution.

    The orchestrator keeps the run state machine readable and delegates
    transport, Query bridging, and persistence side effects to narrower
    collaborators.
    """

    ap: app.Application
    registry: RunnerRegistry
    context_builder: RunnerContextBuilder
    resource_builder: AgentResourceBuilder
    result_normalizer: AgentResultNormalizer
    binding_resolver: AgentBindingResolver
    query_bridge: QueryRunBridge
    invoker: RunnerInvoker
    interaction_manager: InteractionManager
    journal: AgentRunJournal
    _session_registry: AgentRunSessionRegistry

    def __init__(
        self,
        ap: app.Application,
        registry: RunnerRegistry,
    ):
        self.ap = ap
        self.registry = registry
        self.context_builder = RunnerContextBuilder(ap)
        self.resource_builder = AgentResourceBuilder(ap)
        self.result_normalizer = AgentResultNormalizer(ap)
        self.binding_resolver = AgentBindingResolver()
        self.query_bridge = QueryRunBridge(self.binding_resolver)
        self.invoker = RunnerInvoker(ap)
        self.interaction_manager = InteractionManager(ap)
        self.journal = AgentRunJournal(ap)
        self.handoffs = EventHandoff(ap, self)
        self.concurrency = AgentConcurrency()
        self._session_registry = get_session_registry()
        self.session_admission = session_controls.SessionAdmission()

    async def run(
        self,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        bound_plugins: list[str] | None = None,
        adapter_context: dict[str, typing.Any] | None = None,
    ) -> typing.AsyncGenerator[provider_message.Message | provider_message.MessageChunk, None]:
        context = (adapter_context or {}).get('_execution_context')
        query = (adapter_context or {}).get('_query')
        if context is None and query is not None:
            context = get_query_execution_context(query)
        if not isinstance(context, ExecutionContext):
            raise ValueError('Agent run requires a trusted ExecutionContext')
        if not context.query_uuid:
            context = dataclasses.replace(context, query_uuid=getattr(query, 'query_uuid', None) or str(uuid.uuid4()))
            if query is not None:
                object.__setattr__(query, 'query_uuid', context.query_uuid)
        selection = await self.ap.box_service.resolve_workspace_selection(context)
        backend = selection['backend']
        adapter_context = {
            **(adapter_context or {}),
            '_execution_context': context,
            '_sandbox_backend': backend,
            '_sandbox_e2b_config': selection['e2b'],
            '_sandbox_limits': selection.get('limits', {}),
        }
        mcp_loader = getattr(getattr(self.ap, 'tool_mgr', None), 'mcp_tool_loader', None)
        async with contextlib.AsyncExitStack() as stack:
            if mcp_loader is not None:
                tool_names = (
                    None
                    if binding.resource_policy.allow_all_tools or binding.runner_config.get('mcp-resources')
                    else (binding.resource_policy.allowed_tool_names or [])
                )
                adapter_context['_sandbox_mcp_sessions'] = await stack.enter_async_context(
                    mcp_loader.task_sandbox_scope(
                        context,
                        backend,
                        tool_names=tool_names,
                        **({'limits_selection': selection['limits']} if selection.get('limits') else {}),
                        **({'e2b_selection': selection['e2b']} if backend == 'e2b' else {}),
                    )
                )
            stream = self._run(event, binding, bound_plugins, adapter_context)
            try:
                async for item in stream:
                    yield item
            finally:
                await stream.aclose()

    async def _run(
        self,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        bound_plugins: list[str] | None = None,
        adapter_context: dict[str, typing.Any] | None = None,
    ) -> typing.AsyncGenerator[provider_message.Message | provider_message.MessageChunk, None]:
        """Run an Runner from an event-first envelope."""
        runner_id = binding.runner_id
        execution_query = adapter_context.get('_query') if adapter_context else None
        execution_context = adapter_context.get('_execution_context') if adapter_context else None
        if execution_context is None and execution_query is not None:
            execution_context = get_query_execution_context(execution_query)
        if not isinstance(execution_context, ExecutionContext):
            raise ValueError('Agent run requires a trusted ExecutionContext')
        event_workspace_id = str(event.workspace_id or '').strip()
        if event_workspace_id and event_workspace_id != execution_context.workspace_uuid:
            raise ValueError('Agent event Workspace does not match its trusted ExecutionContext')
        if not event_workspace_id:
            event = event.model_copy(update={'workspace_id': execution_context.workspace_uuid})
        descriptor = await self.registry.get(
            execution_context,
            runner_id,
            bound_plugins,
        )
        usage = 'event' if binding.processor_type == 'event_processor' else 'agent'
        if usage not in descriptor.usages:
            raise ValueError(f'The selected Runner does not support {usage} usage')

        managed = session_controls.declaration(descriptor, binding.runner_config)
        admission = self.session_admission.reserve(event, binding) if managed else contextlib.nullcontext()
        try:
            with admission:
                async with contextlib.aclosing(
                    self._run_admitted(event, binding, adapter_context, execution_context, execution_query, descriptor)
                ) as stream:
                    async for item in stream:
                        yield item
        except session_controls.SessionBusy:
            if execution_query is not None:
                yield provider_message.Message(role='assistant', content=session_controls.busy_text())
            else:
                await session_controls.reply_busy((adapter_context or {}).get('_entry_query'))

    async def _run_admitted(self, event, binding, adapter_context, execution_context, execution_query, descriptor):
        prepared_at = perf.start()
        if execution_query is None:
            entry_query = (adapter_context or {}).get('_entry_query')
            if entry_query is not None:
                execution_context = get_query_execution_context(entry_query)
                execution_query = build_execution_query(event, [], execution_context, entry_query=entry_query)
            else:
                execution_query = build_execution_query(event, [], execution_context)
            # Event runs bypass pipeline prompt preparation, just like debug runs.
            prompt_config = extract_prompt_config(descriptor, binding.runner_config, [])
            execution_query.prompt = provider_prompt.Prompt(
                name='default',
                messages=[provider_message.Message(**item) for item in copy.deepcopy(prompt_config)],
            )
            project_mcp_resource_config(execution_query, binding.runner_config)

        from ...box.binding import BoxRunContext

        # Claim the Query before changing its trusted identity or awaiting
        # publication, input preparation or model resources.
        box_run = BoxRunContext.start(execution_query, None, execution_context, adapter_context or {})
        try:
            async with contextlib.aclosing(
                self._run_with_query(
                    event,
                    binding,
                    adapter_context,
                    execution_context,
                    execution_query,
                    descriptor,
                    box_run,
                    prepared_at,
                )
            ) as stream:
                async for item in stream:
                    yield item
        finally:
            # Also covers failures before a run ID or journal exists.
            await box_run.finish(getattr(self.ap, 'box_service', None))

    async def _run_with_query(
        self, event, binding, adapter_context, execution_context, execution_query, descriptor, box_run, prepared_at
    ):
        object.__setattr__(execution_query, '_execution_context', execution_context)
        object.__setattr__(execution_query, '_activity_notices_allowed', binding.processor_type == 'pipeline')
        publication_service = getattr(self.ap, 'artifact_publication_service', None)
        publication = (
            await publication_service.snapshot_for_run(
                execution_context,
                binding.processor_type,
                binding.processor_id or binding.agent_id,
            )
            if publication_service is not None
            else None
        )
        # An installation-owned assignment cannot send its files to the Agent's regular manager.
        publication = adapter_context.get('_delegation_publication', publication)
        object.__setattr__(execution_query, '_output_publication', publication)
        from ...box.agent_workspace import AgentWorkspaceTurn
        from ...box.managed_turn import ManagedBoxTurn

        event = event.model_copy(deep=True)
        box_run.inputs.grant = adapter_context.get('_input_grant')
        box_run.inputs.prepare(execution_query, event.input)
        execution_event = event
        resource_addition = await build_mcp_resource_context_addition(self.ap, execution_query)
        if resource_addition:
            execution_event = event.model_copy(deep=True)
            append_mcp_resource_context_to_event(execution_event, resource_addition)

        installation, settings = await self.resource_builder.installations_for_run(execution_context, descriptor)
        resources = await self.resource_builder.build_resources_from_binding(
            execution_context=execution_context,
            event=event,
            binding=binding,
            descriptor=descriptor,
            tool_catalog=getattr(execution_query, '_host_tool_catalog', None),
            installation=installation,
        )
        box_allowed = installation is None or self.resource_builder.apply_installation_grants(resources, installation)
        # Resolve ownership once during the existing authorized KB lookup. Only
        # retrievable IDs go to their provider, never pass private tags to a Runner.
        kb_owners = {}
        for kb in resources.get('knowledge_bases', []):
            engine = kb.pop('_engine', None)
            if engine and 'retrieve' in kb.get('operations', ()):
                kb_owners[kb['kb_id']] = engine
        # Telemetry: report what this run was granted (never what it used). The
        # materialized resource list is authoritative for tools/skills/models;
        # the Runner's own config form is authoritative for its selectors.
        try:
            from . import config_schema as runner_config_schema

            capabilities = getattr(descriptor, 'capabilities', None)
            telemetry_resources.note_agent(
                runner_id=descriptor.id,
                resources=resources,
                selectors=runner_config_schema.extract_selected_resources(descriptor, binding.runner_config),
                capabilities=capabilities.model_dump() if hasattr(capabilities, 'model_dump') else None,
                tools_all=getattr(binding.resource_policy, 'allow_all_tools', None),
            )
        except Exception:
            pass

        context = await self.context_builder.build_context_from_event(
            execution_context=execution_context,
            event=execution_event,
            binding=binding,
            descriptor=descriptor,
            resources=resources,
        )
        # A targetless schedule owns a stable conversation even without a chat launcher.
        # Preserve custom Runner templates and leave bot-bound conversations unchanged.
        scheduled = adapter_context.get('_isolated_schedule')
        if (
            scheduled is not None
            and event.conversation_id == f'schedule_{scheduled.task_uuid}'
            and context.get('conversation')
        ):
            context['conversation']['session_id'] = event.conversation_id
        if session_controls.declaration(descriptor, binding.runner_config):
            context['runtime']['metadata']['managed_session'] = True
            context['context']['available_apis']['steering_pull'] = False
            context['context']['available_apis']['steering_ack'] = False
        context['context']['available_apis']['box'] = box_allowed
        context['context']['available_apis']['storage'] = any(resources['storage'].values())
        query_variables = execution_query.variables or {}
        context['config'] = self.resource_builder.automatic_knowledge_config(
            execution_context, descriptor, binding, resources, settings, kb_owners, query_variables
        )
        if context['config'] is not binding.runner_config:
            # An automatic-search veto must not silently disable explicit knowledge tools.
            configured = extract_knowledge_base_uuids(descriptor, binding.runner_config)
            allowed = {kb['kb_id'] for kb in resources['knowledge_bases'] if 'retrieve' in kb['operations']}
            context['context']['selected_knowledge_base_ids'] = [key for key in configured if key in allowed]
        handoff = adapter_context.get('_handoff')
        grant = box_run.inputs.grant
        private = bool(handoff or (grant and grant.hold))
        if private:
            context['run_id'] = context['runtime']['trace_id'] = (
                handoff[0] if handoff else PRIVATE_ID_PREFIX + uuid4().hex
            )
        recovery = (adapter_context or {}).get('_recovery')
        if recovery:
            context['run_id'] = recovery['run_id']
            context['runtime'].setdefault('metadata', {})['recovery'] = recovery['request']

        authorized_skill_names = [
            str(skill['skill_name']) for skill in resources.get('skills', []) if skill.get('skill_name')
        ]
        # Every invocation owns a new run; conversation state is not a recovery snapshot.
        prepare_execution_query(execution_query, event, authorized_skill_names)
        extra = await prepare_run_context(
            self.ap,
            execution_context,
            binding,
            event,
            execution_query,
            resources,
            adapter_context or {},
            turn=context['context'],
            kb_owners=kb_owners,
            settings=settings,
        )
        from .knowledge_lookup import LOOKUP, GUIDANCE, lookup_config, summarize_event

        lookup_enabled = any(
            t.get('source') == 'knowledge' and t.get('source_id') == LOOKUP and 'call' in t['operations']
            for t in resources.get('tools', [])
        )
        if lookup_enabled:
            if binding.runner_config.get('knowledge-auto-retrieve') is False:
                extra = [*(extra or []), {'role': 'system', 'content': GUIDANCE}]
            for hints in context['runtime']['metadata'].get('model_contexts', {}).values():
                if hints.get('supports_tools') is False:
                    hints['tool_names'] = [LOOKUP]
        prompt_extensions = snapshot_turn_context(
            query_variables if binding.processor_type == 'pipeline' else {}, extra
        )
        context['context']['turn_references'] = [
            block['content'] for block in prompt_extensions if isinstance(block['content'], str)
        ]
        execution_query.variables.pop(skill_loader.ACTIVATED_SKILLS_KEY, None)

        session_query_id = None
        if adapter_context:
            session_query_id = adapter_context.get('query_id')
            if execution_query is not None or session_query_id is not None:
                context['context']['available_apis']['prompt_get'] = True
            if 'params' in adapter_context:
                context['adapter']['extra']['params'] = adapter_context['params']

        context['variables'] = {
            key: value
            for key, value in (execution_query.variables or {}).items()
            if isinstance(key, str) and not key.startswith('_') and isinstance(value, (str, int, float, bool))
        }
        context['variables']['query_id'] = execution_query.query_id

        state_context = build_state_context(event, binding, descriptor)
        run_id = context['run_id']

        # Monitoring attributes every call to the processor that ran it and to the
        # record that owns it; a Runner has to claim both itself, since no
        # Pipeline did. Runs before the Runner is invoked and before the run
        # context is handed to it, so its own variables stay private.
        from ...pipeline import monitoring_helper

        await monitoring_helper.prepare_monitoring_identity(
            self.ap,
            execution_query,
            processor_type=binding.processor_type,
            processor_id=binding.processor_id,
            runner_id=binding.runner_id,
            execution_record_id=run_id,
        )
        from .output_files import can_register_outputs

        refs = [item.ref for item in event.input.attachments]
        if box_allowed and any(
            tool.get('source') in {'builtin', 'native'} and tool['tool_name'] in SANDBOX_TOOL_NAMES
            for tool in resources.get('tools', [])
        ):
            from ...box.runner import RunnerBoxService

            plan = RunnerBoxService.plan_files(execution_query, run_id, refs)
            if plan is not None:
                context['runtime']['metadata']['box_files'] = plan
        if len(refs) > 1 and box_run.inputs.bound_assets(execution_query, refs):
            context['context']['available_apis']['input_attachment_batches'] = True

        context['context']['available_apis']['run_outputs'] = can_register_outputs(
            context.get('delivery') or {}, resources.get('tools', []), publication
        )
        context['context']['available_apis']['reply_stream'] = any(
            tool.get('tool_name') == 'event_reply' and tool.get('tool_type') == 'platform'
            for tool in resources.get('tools', [])
        )
        reply_streams = ReplyStreamSession(
            event,
            adapter=(adapter_context or {}).get('_delivery_adapter') or getattr(execution_query, 'adapter', None),
            source=(adapter_context or {}).get('_platform_event')
            or getattr((adapter_context or {}).get('_query'), 'message_event', None),
            delivery_adapter=(adapter_context or {}).get('_recovery_delivery_adapter'),
            policy_query=getattr((adapter_context or {}).get('_platform_event'), '_entry_query', None),
            agent_hooks=binding.processor_type == 'agent',
        )
        available_apis = context.get('context', {}).get('available_apis')
        diagnostics = runner_diagnostics(descriptor, binding, context)
        context.setdefault('metadata', {})['runner_diagnostics'] = diagnostics
        run_authorization = {
            'runner_id': descriptor.id,
            'binding_id': binding.binding_id,
            'processor_type': binding.processor_type,
            'processor_id': binding.processor_id,
            'plugin_identity': descriptor.get_plugin_id(),
            'resources': resources,
            'available_apis': available_apis,
            'conversation_id': event.conversation_id,
            'bot_id': event.bot_id,
            'workspace_id': event.workspace_id,
            'thread_id': event.thread_id,
            'trigger_actor': event.actor.actor_id if event.actor else None,
            'state_policy': {
                'enable_state': binding.state_policy.enable_state,
                'state_scopes': list(binding.state_policy.state_scopes),
            },
            'state_context': state_context,
        }

        contiguous_sequence = 0
        sequences_after_gap: set[int] = set()
        last_sequence = 0
        assistant_transcript_written = False
        terminal_status: str | None = None
        terminal_reason: str | None = None
        terminal_usage: dict[str, typing.Any] | None = None
        finalized: dict[str, typing.Any] | None = None
        execution_outcome = 'unknown'
        execution_error = ''
        auto_reply_enabled = (
            binding.processor_type == 'agent'
            and binding.delivery_policy.enable_reply
            and event.event_type == 'message.received'
            and reply_streams.adapter is not None
        )
        auto_reply_stream_id = uuid4()
        auto_reply_stream_text = ''
        auto_reply_stream_open = False
        auto_reply_cumulative_text = ''
        auto_reply_prefix = ''
        auto_reply_deferred = False
        explicit_event_reply_sent = False
        explicit_reply_text: str | None = None
        pending_explicit_replies: dict[str, str] = {}
        # A run reached without a platform ingress (WebUI debug, service API)
        # owns its own chain; a run inside an ingress reuses that chain.
        trace_binding: trace_mod.TraceBinding | None = None
        run_token: typing.Any = None
        remote_cancel_event = asyncio.Event()
        remote_cancel_reason: list[str] = []
        remote_cancel_watcher: asyncio.Task[None] | None = None
        # Workflow step node for this run; '' until the step scope is opened.
        node = ''
        inputs_bound = False
        artifact_run_context = execution_context.for_run(run_id)

        def runtime_deadline():
            remaining = self._remaining_deadline_seconds(context)
            return None if remaining is None else time.monotonic() + remaining

        def journal_deadline(terminal=False):
            if terminal:
                return persistence_write_deadline(time.monotonic() + _TERMINAL_WRITE_SECONDS, override=True)
            return persistence_write_deadline(runtime_deadline)

        async def create_ledger():
            with journal_deadline(), perf.span('ledger.create', run_id=run_id):
                await self.journal.create_run(
                    event=event,
                    binding=binding,
                    descriptor=descriptor,
                    context=context,
                    authorization=run_authorization,
                    link_run=adapter_context.get('_link_run'),
                    handoff_token=handoff[1] if handoff else None,
                )

        # A losing claimant must never enter finalization or remove another invocation's resources.
        shared_assignment = handoff and reusable_delegation_scope(
            adapter_context, execution_context, run_id, event, grant
        )
        box_run.activate(run_id, private_workspace=private and not shared_assignment)
        if handoff:
            await create_ledger()
        try:
            trace_binding = bind_execution_trace(self.ap, run_id)
            run_token = trace_mod.set_run(run_id)
            perf.record('runner.prepare', prepared_at, run_id=run_id)
            if not handoff:
                await create_ledger()
            # Host adapters can link the ledger even if the Runner produces no messages.
            on_run_created = (adapter_context or {}).get('_on_run_created')
            if on_run_created is not None:
                on_run_created(run_id)
            if recovery:
                with journal_deadline():
                    await self.journal._get_run_ledger_store().authorize_recovery_run(
                        run_id,
                        runner_diagnostics=diagnostics,
                        authorization={
                            **run_authorization,
                            'recovery_event': self.journal._sanitize_event_data(event.model_dump(mode='json')),
                            'recovery_checkpoint': recovery['request']['events'],
                        },
                        deadline_at=context.get('runtime', {}).get('deadline_at'),
                    )
            monitoring_id = (execution_query.variables or {}).get('_monitoring_message_id')
            if monitoring_id and monitoring_id != run_id:
                await self.ap.monitoring_service.link_execution_message(
                    get_query_execution_context(execution_query), monitoring_id, run_id, event.event_id
                )
            turn = ManagedBoxTurn.for_run(
                getattr(self.ap, 'box_service', None), execution_query, run_id, execution_context
            )
            box_run.managed_turn = turn
            if box_allowed and box_run.shared is None:
                agent_turn = AgentWorkspaceTurn.for_run(
                    self.ap,
                    execution_query,
                    run_id,
                    execution_context,
                    event,
                    adapter_context.get('_platform_event'),
                    binding,
                    installation,
                    state_context,
                )
                box_run.agent_turn = agent_turn
            await self._session_registry.register(
                run_id=run_id,
                runner_id=descriptor.id,
                query_id=session_query_id,
                plugin_identity=descriptor.get_plugin_id(),
                resources=resources,
                available_apis=context.get('context', {}).get('available_apis'),
                conversation_id=event.conversation_id,
                bot_id=event.bot_id,
                workspace_id=event.workspace_id,
                thread_id=event.thread_id,
                actor_id=getattr(getattr(event, 'actor', None), 'actor_id', None),
                state_policy={
                    'enable_state': binding.state_policy.enable_state,
                    'state_scopes': list(binding.state_policy.state_scopes),
                },
                state_context=state_context,
                execution_query=execution_query,
                platform_context=freeze_platform_context(event),
                editable_knowledge_base_uuids=binding.resource_policy.editable_knowledge_base_uuids,
                knowledge_config=lookup_config(descriptor, binding.runner_config) if lookup_enabled else None,
                reply_streams=reply_streams,
                binding_id=binding.binding_id,
                processor_type=binding.processor_type,
                processor_id=binding.processor_id or binding.agent_id,
                trigger_actor=event.actor.actor_id if event.actor else None,
                interactions_enabled=binding.delivery_policy.enable_interactions,
                interactions_authorized=descriptor.supports_interactions(),
                runtime_context=context.get('runtime'),
                prompt_extensions=prompt_extensions,
            )
            inputs_bound = await box_run.inputs.bind(self.ap, execution_query, artifact_run_context)
            with journal_deadline():
                recovered_steering = await self._load_recoverable_steering(
                    event=event,
                    descriptor=descriptor,
                    run_id=run_id,
                    binding=binding,
                )
            if recovered_steering:
                restored = await self._session_registry.restore_steering(run_id, recovered_steering)
                if restored:
                    self.ap.logger.info(f'Restored {restored} unacknowledged steering input(s) for run {run_id}')

            with journal_deadline(), perf.span('ledger.input', run_id=run_id):
                await self.journal.write_input(event, run_id, descriptor.id)

            lookup_actions = {}

            replica_coordinator = getattr(self.ap, 'replica_coordinator', None)
            watch_remote_cancel = bool(replica_coordinator is not None and replica_coordinator.enabled)

            async def _poll_remote_cancel() -> None:
                while not remote_cancel_event.is_set():
                    await asyncio.sleep(1.0)
                    if remote_cancel_event.is_set():
                        return
                    try:
                        reason = await self.journal.get_cancel_reason(run_id)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self.ap.logger.warning(f'Remote cancel poll failed for run {run_id}: {exc}')
                        continue
                    if reason is not None:
                        remote_cancel_reason.append(reason)
                        remote_cancel_event.set()
                        return

            async def _finalize_cancelled(cancel_reason: str) -> None:
                nonlocal terminal_status, terminal_reason, finalized
                terminal_status = 'cancelled'
                terminal_reason = cancel_reason
                # The Host closes the stream here, so it owns the missing terminal event.
                cancelled_result = {
                    'type': 'run.failed',
                    'run_id': run_id,
                    'sequence': last_sequence + 1,
                    'data': {
                        'code': 'cancelled',
                        'error': t(
                            'Task was cancelled',
                            locale=await get_workspace_language(self.ap, execution_context.workspace_uuid),
                        ),
                        'retryable': False,
                    },
                }
                with persistence_write_deadline(time.monotonic() + _TERMINAL_WRITE_SECONDS, override=True):
                    cancelled_event = await self.journal.append_run_result(
                        result_dict=cancelled_result,
                        run_id=run_id,
                        sequence=None,
                        source='host',
                    )
                cancelled_result['sequence'] = cancelled_event['sequence']
                if result_observer is not None:
                    await result_observer(cancelled_result)
                finalized = await self._finalize_run(
                    workspace_id=event.workspace_id,
                    run_id=run_id,
                    status=terminal_status,
                    status_reason=terminal_reason,
                    usage=terminal_usage,
                )
                await self.result_normalizer.normalize(cancelled_result, descriptor)

            async def timed_runner_results():
                agent_id = (binding.agent_id or binding.processor_id) if binding.processor_type == 'agent' else None
                with self.concurrency.reserve(
                    execution_context.workspace_uuid, agent_id, run_id, binding.max_concurrent_runs
                ) as admission:
                    slot_start = perf.start()
                    if not admission.done():
                        observer = (adapter_context or {}).get('_result_observer')
                        if not await self._wait_for_agent(admission, run_id, descriptor, context, observer):
                            yield {
                                'type': 'run.failed',
                                'run_id': run_id,
                                'data': {
                                    'code': 'cancelled',
                                    'error': t(
                                        'Task was cancelled',
                                        locale=await get_workspace_language(self.ap, execution_context.workspace_uuid),
                                    ),
                                    'retryable': False,
                                },
                            }
                            return
                    perf.record('runner.slot', slot_start, run_id=run_id)
                    started = time.monotonic()
                    first_result = first_delta = perf.start()
                    try:
                        async with contextlib.aclosing(self.invoker.invoke(descriptor, context)) as stream:
                            if not watch_remote_cancel:
                                async for result_dict in stream:
                                    if first_result:
                                        perf.record('runner.first_result', first_result, run_id=run_id)
                                        first_result = 0
                                    if first_delta and result_dict.get('type') == 'message.delta':
                                        perf.record('runner.first_delta', first_delta, run_id=run_id)
                                        first_delta = 0
                                    yield result_dict
                            else:
                                iterator = stream.__aiter__()
                                while True:
                                    next_task = asyncio.create_task(iterator.__anext__())
                                    cancel_wait = asyncio.create_task(remote_cancel_event.wait())
                                    try:
                                        done, _ = await asyncio.wait(
                                            {next_task, cancel_wait},
                                            return_when=asyncio.FIRST_COMPLETED,
                                        )
                                    except asyncio.CancelledError:
                                        next_task.cancel()
                                        cancel_wait.cancel()
                                        await asyncio.gather(next_task, cancel_wait, return_exceptions=True)
                                        raise
                                    if cancel_wait in done:
                                        next_task.cancel()
                                        await asyncio.gather(next_task, return_exceptions=True)
                                        reason = remote_cancel_reason[0] if remote_cancel_reason else 'cancel_requested'
                                        yield {'type': '__replica_cancel__', 'reason': reason}
                                        return
                                    cancel_wait.cancel()
                                    with contextlib.suppress(asyncio.CancelledError):
                                        await cancel_wait
                                    try:
                                        result_dict = next_task.result()
                                    except StopAsyncIteration:
                                        break
                                    if first_result:
                                        perf.record('runner.first_result', first_result, run_id=run_id)
                                        first_result = 0
                                    if first_delta and result_dict.get('type') == 'message.delta':
                                        perf.record('runner.first_delta', first_delta, run_id=run_id)
                                        first_delta = 0
                                    yield result_dict
                    finally:
                        self.ap.logger.info(
                            f'agent_runner_timing run_id={run_id} runner={descriptor.id} '
                            f'duration_ms={(time.monotonic() - started) * 1000:.3f}'
                        )

            if watch_remote_cancel:
                remote_cancel_watcher = asyncio.create_task(
                    _poll_remote_cancel(),
                    name=f'replica-cancel-watch-{run_id}',
                )

            with trace_mod.stage_scope() as node:
                async with contextlib.aclosing(timed_runner_results()) as results:
                    async for result_dict in results:
                        if result_dict.get('type') == '__replica_cancel__':
                            await _finalize_cancelled(result_dict['reason'])
                            break
                        result_dict = dict(result_dict)
                        sequence = result_dict.get('sequence')
                        if sequence is not None:
                            try:
                                sequence_int = int(sequence)
                            except (TypeError, ValueError, OverflowError):
                                self.ap.logger.warning(
                                    f'Runner {descriptor.id} returned invalid result sequence: {sequence}'
                                )
                                sequence_int = last_sequence + 1
                                result_dict['sequence'] = sequence_int
                            else:
                                if 0 < sequence_int <= contiguous_sequence or sequence_int in sequences_after_gap:
                                    self.ap.logger.warning(
                                        f'Runner {descriptor.id} returned duplicate result sequence '
                                        f'{sequence_int} for run {run_id}; dropping duplicate'
                                    )
                                    continue
                                if sequence_int <= 0:
                                    self.ap.logger.warning(
                                        f'Runner {descriptor.id} returned non-positive result sequence '
                                        f'{sequence_int} for run {run_id}'
                                    )
                                    sequence_int = last_sequence + 1
                                    result_dict['sequence'] = sequence_int
                                elif last_sequence and sequence_int != last_sequence + 1:
                                    self.ap.logger.warning(
                                        f'Runner {descriptor.id} result sequence gap or out-of-order '
                                        f'for run {run_id}: previous={last_sequence}, current={sequence_int}'
                                    )
                        else:
                            sequence_int = last_sequence + 1
                            result_dict['sequence'] = sequence_int
                        # Keep only out-of-order entries until the contiguous prefix catches up.
                        if sequence_int == contiguous_sequence + 1:
                            contiguous_sequence = sequence_int
                            while contiguous_sequence + 1 in sequences_after_gap:
                                contiguous_sequence += 1
                                sequences_after_gap.remove(contiguous_sequence)
                        else:
                            sequences_after_gap.add(sequence_int)
                        last_sequence = max(last_sequence, sequence_int)

                        result_type = result_dict.get('type')
                        if result_type and not self.result_normalizer.validate_payload(
                            result_type,
                            result_dict.get('data', {}),
                            descriptor,
                        ):
                            continue

                        usage = result_dict.get('usage')
                        if isinstance(usage, dict):
                            # Runners may emit cumulative usage snapshots on
                            # progress or message events. Keep the latest
                            # snapshot for cancellation, timeout, and
                            # disconnect finalization.
                            terminal_usage = usage

                        if lookup_enabled and result_type in ('tool.call.started', 'tool.call.completed'):
                            result_dict['data'] = summarize_event(
                                lookup_actions, result_type, result_dict.get('data') or {}
                            )
                        if result_type == 'tool.call.started':
                            result_data = result_dict.get('data') or {}
                            tool_definition = PLATFORM_TOOLS_BY_NAME.get(result_data.get('tool_name'))
                            parameters = result_data.get('parameters') or {}
                            if tool_definition is not None and tool_definition.api == 'send_message':
                                text = parameters.get('text') if isinstance(parameters, dict) else None
                                if isinstance(text, str):
                                    pending_explicit_replies[str(result_data.get('tool_call_id') or '')] = text

                        if result_type == 'tool.call.completed' and auto_reply_enabled:
                            if auto_reply_stream_open:
                                await reply_streams.apply(
                                    ReplyStreamRequest(
                                        stream_id=auto_reply_stream_id,
                                        operation='finish',
                                        text=auto_reply_stream_text,
                                    )
                                )
                            auto_reply_prefix = auto_reply_cumulative_text
                            auto_reply_stream_id = uuid4()
                            auto_reply_stream_text = ''
                            auto_reply_stream_open = False
                            result_data = result_dict.get('data') or {}
                            tool_definition = PLATFORM_TOOLS_BY_NAME.get(result_data.get('tool_name'))
                            auto_reply_deferred = (
                                tool_definition is not None
                                and tool_definition.api == 'send_message'
                                and not result_data.get('error')
                            )
                            if auto_reply_deferred and result_data.get('tool_name') == 'event_reply':
                                explicit_event_reply_sent = True
                            explicit_reply_text = pending_explicit_replies.pop(
                                str(result_data.get('tool_call_id') or ''), None
                            )

                        self.result_normalizer.annotate_result_size(result_dict, descriptor)
                        terminal_status, terminal_reason = terminal_run_outcome(result_type, result_dict.get('data'))

                        terminal_event = terminal_status is not None
                        journal_started = time.monotonic()
                        with journal_deadline(terminal_event), perf.span('ledger.append', run_id=run_id):
                            await self.journal.append_run_result(
                                result_dict=result_dict,
                                run_id=run_id,
                                sequence=sequence_int,
                                deadline_at=context['runtime'].get('deadline_at'),
                            )
                        journal_ms = (time.monotonic() - journal_started) * 1000

                        # Trusted Host observers receive validated events before message-only normalization.
                        result_observer = (adapter_context or {}).get('_result_observer')
                        observer_started = time.monotonic()
                        if result_observer is not None:
                            await result_observer(result_dict)
                        observer_ms = (time.monotonic() - observer_started) * 1000
                        if journal_ms + observer_ms >= 100:
                            self.ap.logger.info(
                                f'Slow runner event consumer run={run_id} type={result_type} '
                                f'journal_ms={journal_ms:.1f} observer_ms={observer_ms:.1f}'
                            )

                        if result_type == 'state.updated':
                            with journal_deadline():
                                await self.journal.handle_state_updated_event(
                                    result_dict,
                                    event,
                                    binding,
                                    descriptor,
                                    run_id=run_id,
                                )
                        has_completed_message = result_type == 'message.completed' or (
                            result_type == 'run.completed'
                            and isinstance(result_dict.get('data'), dict)
                            and bool(result_dict['data'].get('message'))
                        )
                        if (
                            has_completed_message
                            and event.conversation_id
                            and not assistant_transcript_written
                            # Proactive (scheduled) runs record only what was actually delivered.
                            and not (adapter_context or {}).get('_host_writes_transcript')
                        ):
                            with journal_deadline(terminal_event):
                                await self.journal.write_assistant_transcript(
                                    result_dict=result_dict,
                                    event=event,
                                    run_id=run_id,
                                    runner_id=descriptor.id,
                                )
                            assistant_transcript_written = True

                        normalize_started = time.monotonic()
                        try:
                            result = await self.result_normalizer.normalize(result_dict, descriptor)
                        except RunnerExecutionError as exc:
                            if result_type == 'run.failed':
                                # Persist the failure before closing the Runner's transport.
                                finalized = await self._finalize_run(
                                    workspace_id=event.workspace_id,
                                    run_id=run_id,
                                    status=terminal_status,
                                    status_reason=terminal_reason
                                    if terminal_status in {'cancelled', 'timeout'}
                                    else str(exc),
                                    usage=terminal_usage,
                                )
                            raise
                        normalize_ms = (time.monotonic() - normalize_started) * 1000
                        if normalize_ms >= 100:
                            self.ap.logger.info(
                                f'Slow runner result normalization run={run_id} type={result_type} '
                                f'normalize_ms={normalize_ms:.1f}'
                            )
                        file_ids = result_dict.get('data', {}).get('file_ids', [])
                        if file_ids:
                            if result_type != 'message.completed' or result is None:
                                raise ValueError('Files must be attached to a completed message')
                            if binding.processor_type != 'pipeline':
                                raise ValueError('Agent files must be sent explicitly through the reply API')
                            from .output_files import exported_message, locked_outputs

                            async with locked_outputs(execution_query, run_id=run_id):
                                result.attachments = await exported_message(
                                    self.ap, execution_query, file_ids, consume=True
                                )

                        if auto_reply_enabled and not explicit_event_reply_sent and result is not None:
                            if result_type == 'message.delta' and isinstance(result, provider_message.MessageChunk):
                                cumulative_text = result.all_content or result.content
                                if isinstance(cumulative_text, str):
                                    reply_text = _visible_auto_reply_text(cumulative_text)
                                    if auto_reply_prefix and cumulative_text.startswith(auto_reply_prefix):
                                        visible_prefix = _visible_auto_reply_text(auto_reply_prefix)
                                        if reply_text.startswith(visible_prefix):
                                            reply_text = reply_text[len(visible_prefix) :]
                                    else:
                                        auto_reply_prefix = ''
                                    auto_reply_cumulative_text = cumulative_text
                                    auto_reply_stream_text = reply_text
                                    if reply_text.strip() and not auto_reply_deferred:
                                        await reply_streams.apply(
                                            ReplyStreamRequest(
                                                stream_id=auto_reply_stream_id,
                                                operation='update',
                                                text=reply_text,
                                            )
                                        )
                                        auto_reply_stream_open = True
                            elif has_completed_message:
                                content = result.content
                                if isinstance(content, list):
                                    content = ''.join(part.text or '' for part in content if part.type == 'text')
                                if isinstance(content, str):
                                    reply_text = _visible_auto_reply_text(content)
                                    if auto_reply_prefix and content.startswith(auto_reply_prefix):
                                        visible_prefix = _visible_auto_reply_text(auto_reply_prefix)
                                        if reply_text.startswith(visible_prefix):
                                            reply_text = reply_text[len(visible_prefix) :]
                                    if reply_text.strip() and (
                                        not auto_reply_deferred
                                        or explicit_reply_text is None
                                        or reply_text.strip() != explicit_reply_text.strip()
                                    ):
                                        await reply_streams.apply(
                                            ReplyStreamRequest(
                                                stream_id=auto_reply_stream_id,
                                                operation='finish',
                                                text=reply_text,
                                            )
                                        )
                                auto_reply_stream_id = uuid4()
                                auto_reply_stream_text = ''
                                auto_reply_stream_open = False
                                auto_reply_prefix = auto_reply_cumulative_text
                                auto_reply_deferred = False
                                explicit_reply_text = None

                        if auto_reply_enabled and result_type == 'run.completed' and auto_reply_stream_open:
                            await reply_streams.apply(
                                ReplyStreamRequest(
                                    stream_id=auto_reply_stream_id,
                                    operation='finish',
                                    text=auto_reply_stream_text,
                                )
                            )
                            auto_reply_stream_open = False

                        if terminal_status is not None:
                            # A terminal event ends execution; transport cleanup may still wait.
                            finalized = await self._finalize_run(
                                workspace_id=event.workspace_id,
                                run_id=run_id,
                                status=terminal_status,
                                status_reason=terminal_reason,
                                usage=terminal_usage,
                            )

                        if result is not None:
                            yield result

                        if terminal_status is not None:
                            break

                        cancel_reason = await self.journal.get_cancel_reason(run_id)
                        if cancel_reason is not None:
                            await _finalize_cancelled(cancel_reason)
                            break
            if finalized is None:
                terminal_status = terminal_status or 'completed'
                finalized = await self._finalize_run(
                    workspace_id=event.workspace_id,
                    run_id=run_id,
                    status=terminal_status,
                    status_reason=terminal_reason,
                    usage=terminal_usage,
                )
            ledger_status = finalized.get('status') if isinstance(finalized, dict) else None
            if isinstance(ledger_status, str) and ledger_status != (terminal_status or 'completed'):
                # Another writer finished the run first; report what the run
                # ledger holds instead of the status this stream would have set.
                terminal_status = ledger_status
                terminal_reason = finalized.get('status_reason') or terminal_reason
            execution_outcome = {
                'completed': 'success',
                'failed': 'failed',
                'cancelled': 'cancelled',
                'timeout': 'timeout',
            }.get(terminal_status or '', 'unknown')
            execution_error = '' if execution_outcome == 'success' else (terminal_reason or execution_outcome)
        except (asyncio.CancelledError, GeneratorExit):
            if finalized is None:
                expired = handoff and handoff[2].expired()
                execution_outcome = execution_error = 'timeout' if expired else 'cancelled'

                async def record_cancellation():
                    await self._finalize_run(
                        workspace_id=event.workspace_id,
                        run_id=run_id,
                        status=execution_outcome,
                        status_reason='dispatch_timeout' if expired else 'consumer_cancelled',
                        usage=terminal_usage,
                    )

                await _await_run_cleanup(
                    record_cancellation, self.ap.logger, f'Failed to record cancellation for run {run_id}'
                )
            else:
                status = finalized.get('status', 'unknown')
                execution_outcome = 'success' if status == 'completed' else status
                execution_error = '' if execution_outcome == 'success' else (finalized.get('status_reason') or status)
            raise
        except Exception as exc:
            if finalized is None:
                is_timeout = (
                    terminal_status == 'timeout'
                    or (isinstance(exc, RunnerExecutionError) and exc.error_code == 'runner.timeout')
                    or self._is_deadline_exhausted(context)
                )
                execution_outcome = (
                    'cancelled' if terminal_status == 'cancelled' else 'timeout' if is_timeout else 'failed'
                )
            else:
                status = finalized.get('status', 'unknown')
                execution_outcome = 'success' if status == 'completed' else status
            # A chain that broke must always carry a reason, even for a bare exception.
            from ...telemetry.execution import describe_exception

            execution_error = describe_exception(exc)
            failed_usage = terminal_usage
            # Exhausting a terminal write budget is a persistence failure, not a new Runner outcome.
            if finalized is None and terminal_status and isinstance(exc, PersistenceWriteTimeoutError):
                if isinstance(exc, TerminalWriteDeferred):
                    raise
                defer_run_outcome(
                    self.ap.persistence_mgr.get_db_engine(),
                    event.workspace_id,
                    run_id,
                    terminal_status,
                    terminal_reason,
                    terminal_usage,
                )
                raise TerminalWriteDeferred(str(exc)) from exc
            attempted_outcome = execution_outcome
            if finalized is None:
                finalized = await self._finalize_run(
                    workspace_id=event.workspace_id,
                    run_id=run_id,
                    status=execution_outcome,
                    status_reason=(
                        terminal_reason
                        if execution_outcome in {'cancelled', 'timeout'} and terminal_reason is not None
                        else str(exc)
                    ),
                    usage=failed_usage,
                )
                ledger_status = finalized.get('status') if isinstance(finalized, dict) else None
                if isinstance(ledger_status, str):
                    execution_outcome = 'success' if ledger_status == 'completed' else ledger_status
            if attempted_outcome == 'timeout' and isinstance(exc, PersistenceWriteTimeoutError):
                raise RunnerExecutionError(
                    descriptor.id, 'Runner timed out', retryable=True, error_code='runner.timeout'
                ) from exc
            raise
        finally:
            remote_cancel_event.set()
            if remote_cancel_watcher is not None and not remote_cancel_watcher.done():
                remote_cancel_watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await remote_cancel_watcher
            record_execution(
                self.ap,
                execution_context,
                family='runner',
                operation='execute',
                mode=binding.processor_type,
                runner=descriptor.id,
                outcome=execution_outcome,
                synthetic=event.source == 'webui',
                error=execution_error,
                node=node,
            )
            self._observe_agent_alert(binding, event, execution_outcome, execution_error)
            self._note_runner_on_trace(descriptor.id, binding)
            trace_mod.reset_run(run_token)
            if trace_binding is not None and trace_mod.unbind_root(trace_binding):
                close_execution_trace(self.ap, trace_binding.state, 'completed')
            cleanup_original_error = sys.exception()
            cleanup_cancellation = None
            box_run.close()
            binding_box = box_run.binding
            outputs = box_run.outputs
            if binding_box is not None and binding_box.run_id == run_id:
                cleanup = getattr(getattr(self.ap, 'box_service', None), 'cleanup_run_files', None)
                if callable(cleanup):

                    async def clean_box_files():
                        async with outputs.lock, binding_box.recovery_lock:
                            await cleanup(execution_query)

                    cleanup_cancellation = await _await_run_cleanup(
                        clean_box_files,
                        self.ap.logger,
                        f'Failed to clean transient Box files for run {run_id}',
                    )
            for turn in (box_run.managed_turn, box_run.agent_turn):
                if turn is not None and turn.run_id == run_id:
                    turn_cancellation = await _await_run_cleanup(
                        lambda turn=turn: turn.finish(self.ap.box_service.client),
                        self.ap.logger,
                        f'Failed to release Box turn for run {run_id}',
                    )
                    cleanup_cancellation = cleanup_cancellation or turn_cancellation
            if outputs is not None and outputs.run_id == run_id:

                async def expire_output_files():
                    async with outputs.lock:
                        await self.ap.artifact_service.expire_run_outputs(artifact_run_context)

                expiry_cancellation = await _await_run_cleanup(
                    expire_output_files,
                    self.ap.logger,
                    f'Failed to expire transient output assets for run {run_id}',
                )
                cleanup_cancellation = cleanup_cancellation or expiry_cancellation
            if not box_run.inputs.drained.is_set() or inputs_bound:

                async def release_input_files():
                    await box_run.inputs.drained.wait()
                    if inputs_bound:
                        await self.ap.artifact_service.release_run_inputs(artifact_run_context)

                input_cancellation = await _await_run_cleanup(
                    release_input_files,
                    self.ap.logger,
                    f'Failed to release input asset references for run {run_id}',
                )
                cleanup_cancellation = cleanup_cancellation or input_cancellation

            async def close_session():
                session = await self._session_registry.unregister(run_id)
                try:
                    await reply_streams.close()
                finally:
                    pending_steering = session.get('steering_queue', []) if session else []
                    if pending_steering:
                        await self.journal.write_steering_dropped_audits(pending_steering, run_id, descriptor.id)

            session_cancellation = await _await_run_cleanup(
                close_session, self.ap.logger, f'Failed to close Runner session for run {run_id}'
            )
            cleanup_cancellation = cleanup_cancellation or session_cancellation

            if cleanup_cancellation is not None and cleanup_original_error is None:
                raise cleanup_cancellation

    async def _wait_for_agent(self, admission, run_id, descriptor, context, observer):
        """Wait inside the existing deadline and surface queue changes to live debug clients."""

        async def report(stage):
            if observer is not None:
                # These are Host notifications, outside the Runner sequence space.
                await observer({'type': 'run.progress', 'run_id': run_id, 'data': {'stage': stage}})

        await report('agent_queued')
        while True:
            remaining = self._remaining_deadline_seconds(context)
            if remaining is not None and remaining <= 0:
                raise RunnerExecutionError(
                    descriptor.id, 'Agent queue deadline exceeded', retryable=True, error_code='runner.timeout'
                )
            # Stop commands cancel the owning task directly. Plugin requests
            # can also cancel through the ledger, even with no Runner active.
            timeout = 1.0 if remaining is None else min(1.0, remaining)
            await asyncio.wait({admission}, timeout=timeout)
            if await self.journal.get_cancel_reason(run_id) is not None:
                return False
            if admission.done() and not self._is_deadline_exhausted(context):
                await report('agent_admitted')
                return True

    async def run_from_query(
        self,
        query: pipeline_query.Query,
    ) -> typing.AsyncGenerator[provider_message.Message | provider_message.MessageChunk, None]:
        """Run an Runner from the current Pipeline Query entry point."""
        plan = self.query_bridge.build_plan(query)
        adapter_context = dict(plan.adapter_context)
        adapter_context['_query'] = query
        import copy

        adapter_context['_pipeline_expected_config'] = copy.deepcopy(query.pipeline_config)
        adapter_context['_pipeline_conversation'] = getattr(getattr(query, 'session', None), 'using_conversation', None)
        adapter_context['_execution_context'] = get_query_execution_context(query)

        async with contextlib.aclosing(
            self.run(
                plan.event,
                plan.binding,
                bound_plugins=plan.bound_plugins,
                adapter_context=adapter_context,
            )
        ) as results:
            async for result in results:
                yield result

    def _observe_agent_alert(self, binding, event, outcome, error) -> None:
        """Feed a failed Agent run to Workspace alerts; debug runs and cancellations do not count."""
        try:
            alert_service = getattr(self.ap, 'alert_service', None)
            if (
                alert_service is None
                or binding.processor_type != 'agent'
                or outcome not in ('failed', 'timeout')
                or event.source == 'webui'
            ):
                return
            alert_service.observe_failure(
                event.workspace_id,
                'agent_failures',
                binding.processor_id or binding.agent_id,
                error_type=f'agent_run_{outcome}',
                error_message=error or outcome,
            )
        except Exception:
            pass

    @staticmethod
    def _note_runner_on_trace(runner_id: str, binding) -> None:
        """Attach the Runner identity to the execution chain this run belongs to."""
        try:
            from ...telemetry import trace as trace_mod
            from ...utils import runner as runner_utils

            state = trace_mod.current()
            if state is None or state.closed:
                return
            state.runner = state.runner or (runner_id or '')
            if not state.runner_category:
                state.runner_category = runner_utils.get_telemetry_runner_category(
                    runner_id, getattr(binding, 'runner_config', None)
                )
        except Exception:
            pass

    def resolve_runner_id_for_telemetry(self, query: pipeline_query.Query) -> str | None:
        """Resolve runner ID for telemetry/logging without full execution."""
        return self.query_bridge.resolve_runner_id_for_telemetry(query)

    async def cancel_active_from_query(
        self,
        query: pipeline_query.Query,
        *,
        allow_other_actors: bool = False,
    ) -> str | None:
        """Request cancellation and stop the active Runner task for this Query conversation."""

        plan = self.query_bridge.build_plan(query)
        event = plan.event
        binding = plan.binding
        if event.event_type != 'message.received' or not event.conversation_id:
            return None
        descriptor = await self.registry.get(
            get_query_execution_context(query),
            binding.runner_id,
            plan.bound_plugins,
        )
        return await self.cancel_active_from_event(event, descriptor.id, allow_other_actors, query)

    def _replica_coordinator(self):
        return getattr(self.ap, 'replica_coordinator', None)

    async def cancel_active_from_event(self, event, runner_id, allow_other_actors=False, query=None):
        actor = getattr(event, 'actor', None)
        actor_id = getattr(actor, 'actor_id', None)
        if not allow_other_actors and not actor_id:
            return None
        target_run_id = await self._session_registry.find_active_target(
            conversation_id=event.conversation_id,
            runner_id=runner_id,
            bot_id=event.bot_id,
            workspace_id=event.workspace_id,
            thread_id=event.thread_id,
            actor_id=None if allow_other_actors else actor_id,
        )
        if target_run_id is None and not allow_other_actors:
            other_actor_run_id = await self._session_registry.find_active_target(
                conversation_id=event.conversation_id,
                runner_id=runner_id,
                bot_id=event.bot_id,
                workspace_id=event.workspace_id,
                thread_id=event.thread_id,
            )
            if other_actor_run_id is not None and query is not None:
                query.variables['_stop_command_denied'] = True
        if target_run_id is None:
            coordinator = self._replica_coordinator()
            if (
                coordinator is not None
                and coordinator.enabled
                and event.workspace_id
                and event.conversation_id
                and runner_id
            ):
                from .run_ledger_store import RunLedgerStore

                store = RunLedgerStore(self.ap.persistence_mgr.get_db_engine())
                candidates = await store.find_active_runs_for_conversation(
                    workspace_id=event.workspace_id,
                    bot_id=event.bot_id,
                    conversation_id=event.ledger_conversation_id,
                    runner_id=runner_id,
                    thread_id=event.thread_id,
                )
                matched = None
                other_owned = False
                for candidate in candidates:
                    auth = candidate.get('authorization') or {}
                    run_actor = auth.get('trigger_actor')
                    if allow_other_actors or (run_actor is not None and run_actor == actor_id):
                        matched = candidate['run_id']
                        break
                    other_owned = True
                if matched is not None:
                    await store.request_cancel(
                        run_id=matched,
                        status_reason='cancelled by stop command',
                    )
                    return matched
                if other_owned and not allow_other_actors and query is not None:
                    query.variables['_stop_command_denied'] = True
            return None
        if not await self._session_registry.cancel_task(target_run_id, reason='stop_command'):
            return None
        from .run_ledger_store import RunLedgerStore

        store = RunLedgerStore(self.ap.persistence_mgr.get_db_engine())
        await store.request_cancel(
            run_id=target_run_id,
            status_reason='cancelled by stop command',
        )
        return target_run_id

    async def try_claim_steering_from_query(
        self,
        query: pipeline_query.Query,
    ) -> bool:
        """Offer an admitted Chat follow-up to the same binding as the original turn."""
        if (getattr(query, 'variables', None) or {}).get('_standalone_turn'):
            return False
        plan = self.query_bridge.build_plan(query)
        return await self.try_claim_steering_from_event(
            plan.event, plan.binding, get_query_execution_context(query), query=query, bound_plugins=plan.bound_plugins
        )

    async def try_claim_steering_from_event(
        self,
        event: AgentEventEnvelope,
        binding: AgentBinding,
        execution_context: ExecutionContext,
        *,
        query: pipeline_query.Query | None = None,
        bound_plugins: list[str] | None = None,
    ) -> bool:
        """Route eligible input to a waiting interaction or an active run of this processor."""
        if event.event_type != 'message.received' or not event.conversation_id:
            return False
        if event.workspace_id and event.workspace_id != execution_context.workspace_uuid:
            raise ValueError('Agent event Workspace does not match its trusted ExecutionContext')
        if not event.input.attachments and not event.input.to_text().strip():
            return False
        descriptor = await self.registry.get(execution_context, binding.runner_id, bound_plugins)
        if session_controls.declaration(descriptor, getattr(binding, 'runner_config', {})):
            if query is not None and session_controls.scope(event, binding) in self.session_admission.active:
                await session_controls.reply_busy(query)
                return True
            return False
        if not descriptor.supports_steering():
            return False

        scope = dict(
            conversation_id=event.conversation_id,
            runner_id=descriptor.id,
            bot_id=event.bot_id,
            workspace_id=execution_context.workspace_uuid,
            thread_id=event.thread_id,
            binding_id=binding.binding_id,
        )
        actor_id = _group_steering_actor(event)
        if actor_id is not None:
            scope['actor_id'] = actor_id
        waiting = self.interaction_manager.waiting_run_ids()
        target_run_id = None
        if waiting:
            target_run_id = await self._session_registry.find_steering_target(**scope, eligible_run_ids=waiting)
        if target_run_id is None:
            # A new attachment needs its own input handles. Only the existing
            # interaction path may consume the message in the waiting run.
            if event.input.attachments:
                return False
            target_run_id = await self._session_registry.find_steering_target(**scope)
        if target_run_id is None:
            return False

        if event.source == 'platform':
            # Monitoring owns the platform ingress row and replaces its metadata
            # when routing finishes. Keep steering delivery on a separate Host row.
            identity = uuid.uuid5(
                uuid.NAMESPACE_URL, f'{execution_context.workspace_uuid}:{binding.binding_id}:{event.event_id}'
            )
            event = event.model_copy(
                update={
                    'workspace_id': execution_context.workspace_uuid,
                    'event_id': f'steering:{identity}',
                    'source': 'host_adapter',
                }
            )

        execution_event = event
        if query is not None:
            resource_addition = await build_mcp_resource_context_addition(self.ap, query)
            if resource_addition:
                execution_event = event.model_copy(deep=True)
                append_mcp_resource_context_to_event(execution_event, resource_addition)

        return await self._enqueue_steering(
            event, execution_event, target_run_id, descriptor.id, interaction=target_run_id in waiting
        )

    async def _enqueue_steering(
        self,
        event: AgentEventEnvelope,
        execution_event: AgentEventEnvelope,
        target_run_id: str,
        runner_id: str,
        *,
        interaction: bool,
    ) -> bool:
        steering_item = self._build_steering_item(execution_event, target_run_id, runner_id)
        # Never replay answers or approval input as instructions for a later run.
        scope = 'run' if interaction else 'conversation'
        steering_item['metadata'] = {'steering_scope': scope}
        # Reserve queue capacity without exposing an input before its source row exists.
        steering_item['_steering_pending'] = True
        if not await self._session_registry.enqueue_steering(target_run_id, steering_item):
            return False
        try:
            event_log_id = await self.journal.write_event_log(
                event=event,
                run_id=target_run_id,
                runner_id=runner_id,
                metadata={
                    'steering': {
                        'status': 'queued',
                        'scope': scope,
                        'trigger_behavior': 'absorbed_into_active_run',
                        'claimed_by_run_id': target_run_id,
                        'claimed_runner_id': runner_id,
                        'claimed_at': steering_item.get('claimed_at'),
                    }
                },
            )
            published = await self._session_registry.complete_steering_enqueue(
                target_run_id, event.event_id, persisted=True
            )
        except BaseException:
            await self._session_registry.complete_steering_enqueue(target_run_id, event.event_id, persisted=False)
            raise
        if not published:
            from .event_log_store import EventLogStore

            store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
            released = await store.update_steering_status(event.event_id, status='dropped', owner_run_id=target_run_id)
            if released:
                return False
            # Recovery can win the race between the source write and publication.
            # The incoming message must not start a second run in that case.
            row = await store.get_event(event.event_id)
            steering = ((row or {}).get('metadata') or {}).get('steering', {})
            if steering.get('recovery_run_id') or steering.get('status') in ('claimed', 'acknowledged', 'injected'):
                return True
            raise RuntimeError(f'Cannot release steering event {event.event_id} after its run ended')
        try:
            await self.journal.write_user_transcript(event, event_log_id)
        except Exception as exc:
            self.ap.logger.warning(
                f'Failed to write steering transcript for event {event.event_id}: {exc}',
                exc_info=True,
            )
        self.ap.logger.info(f'Claimed event {event.event_id} as steering input for run {target_run_id}')
        return True

    def _build_steering_item(
        self,
        event: AgentEventEnvelope,
        run_id: str,
        runner_id: str,
    ) -> dict[str, typing.Any]:
        """Build the run-scoped steering item returned by the Host pull API."""
        return {
            'claimed_run_id': run_id,
            'runner_id': runner_id,
            'claimed_at': int(time.time()),
            'event': {
                'event_id': event.event_id,
                'event_type': event.event_type,
                'event_time': event.event_time,
                'source': event.source,
                'source_event_type': event.source_event_type,
                'raw_ref': event.raw_ref.model_dump(mode='json') if event.raw_ref else None,
                'data': event.data,
            },
            'conversation': {
                'conversation_id': event.conversation_id,
                'thread_id': event.thread_id,
                'bot_id': event.bot_id,
                'workspace_id': event.workspace_id,
            },
            'actor': event.actor.model_dump(mode='json') if event.actor else None,
            'subject': event.subject.model_dump(mode='json') if event.subject else None,
            'input': {
                'text': event.input.text if event.input else None,
                'contents': [
                    c.model_dump(mode='json') if hasattr(c, 'model_dump') else c
                    for c in (event.input.contents if event.input else [])
                ],
                # Refs address the claimed run's own input; a steering message's
                # media are described as metadata only.
                'attachments': [
                    {**(a.model_dump(mode='json') if hasattr(a, 'model_dump') else dict(a)), 'ref': None}
                    for a in (event.input.attachments if event.input else [])
                ],
            },
        }

    async def _load_recoverable_steering(
        self,
        *,
        event: AgentEventEnvelope,
        descriptor: RunnerDescriptor,
        run_id: str,
        binding: AgentBinding | None = None,
    ) -> list[dict[str, typing.Any]]:
        """Rebuild unacknowledged steering inputs after a run restart."""
        if binding is not None and session_controls.declaration(descriptor, binding.runner_config):
            return []
        if not event.conversation_id or not descriptor.supports_steering():
            return []
        from .event_log_store import EventLogStore

        store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
        actor_id = _group_steering_actor(event)
        ledger_id = event.ledger_conversation_id
        group = (event.delivery.reply_target or {}).get('target_type') == 'group'
        if not actor_id and (group or ledger_id != event.conversation_id):
            return []
        records = await store.list_pending_steering(
            actor_id=actor_id,
            conversation_id=ledger_id,
            source_conversation_id=event.conversation_id if actor_id else None,
            runner_id=descriptor.id,
            bot_id=event.bot_id,
            workspace_id=event.workspace_id,
            thread_id=event.thread_id,
            binding_id=binding.binding_id if binding else None,
        )
        recovered: list[dict[str, typing.Any]] = []
        for record in records:
            source_run_id = record.get('run_id')
            if source_run_id == run_id:
                continue
            if source_run_id and await self._session_registry.get(str(source_run_id)) is not None:
                continue
            if not await store.reserve_steering_recovery(str(record['event_id']), run_id=run_id):
                continue
            metadata = record.get('metadata') if isinstance(record.get('metadata'), dict) else {}
            steering = metadata.get('steering') if isinstance(metadata.get('steering'), dict) else {}
            input_json = record.get('input_json') if isinstance(record.get('input_json'), dict) else {}
            event_data = metadata.get('input_event') if isinstance(metadata.get('input_event'), dict) else {}
            item: dict[str, typing.Any] = {
                'claimed_run_id': run_id,
                'runner_id': descriptor.id,
                'claimed_at': record.get('created_at') or int(time.time()),
                'event': {
                    'event_id': record.get('event_id'),
                    'event_type': record.get('event_type'),
                    'event_time': record.get('event_time'),
                    'source': record.get('source'),
                    'data': event_data,
                },
                'conversation': {
                    'conversation_id': event.conversation_id,
                    'thread_id': record.get('thread_id'),
                    'bot_id': record.get('bot_id'),
                    'workspace_id': record.get('workspace_id'),
                },
                'actor': (
                    {
                        'actor_type': record.get('actor_type'),
                        'actor_id': record.get('actor_id'),
                        'actor_name': record.get('actor_name'),
                    }
                    if record.get('actor_type')
                    else None
                ),
                'subject': (
                    {
                        'subject_type': record.get('subject_type'),
                        'subject_id': record.get('subject_id'),
                    }
                    if record.get('subject_type')
                    else None
                ),
                'input': {
                    'text': input_json.get('text'),
                    'contents': input_json.get('contents') or [],
                    'attachments': input_json.get('attachments') or [],
                },
                'metadata': {'recovered': True, 'source_run_id': source_run_id, 'steering_scope': 'conversation'},
            }
            delivery_id = steering.get('delivery_id')
            lease_expires_at = steering.get('lease_expires_at')
            if delivery_id:
                item['_steering_delivery_id'] = delivery_id
            if isinstance(lease_expires_at, int):
                item['_steering_lease_expires_at'] = lease_expires_at
            recovered.append(item)
        return recovered

    async def _invoke_runner(
        self,
        descriptor: RunnerDescriptor,
        context: RunnerContextPayload,
    ) -> typing.AsyncGenerator[dict[str, typing.Any], None]:
        """Compatibility delegate for older tests and internal callers."""
        async for result in self.invoker.invoke(descriptor, context):
            yield result

    async def _next_with_deadline(
        self,
        gen: typing.AsyncGenerator[dict[str, typing.Any], None],
        descriptor: RunnerDescriptor,
        context: RunnerContextPayload,
    ) -> dict[str, typing.Any]:
        return await self.invoker._next_with_deadline(gen, descriptor, context)

    def _remaining_deadline_seconds(
        self,
        context: RunnerContextPayload,
    ) -> float | None:
        return self.invoker._remaining_deadline_seconds(context)

    def _is_deadline_exhausted(self, context: RunnerContextPayload) -> bool:
        return self.invoker._is_deadline_exhausted(context)

    async def _finalize_run(self, *, workspace_id=None, **kwargs: typing.Any) -> dict[str, typing.Any] | None:
        """Write this execution's terminal status unless the run already has one.

        Another writer can finish the run first: the Runner finalizing its own
        run, a cancel request, or lease recovery marking it interrupted. The
        first terminal status stays; closing the stream afterwards must not
        raise, which would replace the real outcome (or a pending
        cancellation) with a second, unrelated failure.
        """
        try:
            with persistence_write_deadline(time.monotonic() + _TERMINAL_WRITE_SECONDS, override=True):
                return await self.journal.finalize_run(**kwargs)
        except PersistenceWriteTimeoutError as exc:
            defer_run_outcome(
                self.ap.persistence_mgr.get_db_engine(),
                workspace_id,
                kwargs['run_id'],
                kwargs['status'],
                kwargs.get('status_reason'),
                kwargs.get('usage'),
            )
            raise TerminalWriteDeferred(str(exc)) from exc
        except TerminalRunTransitionError as exc:
            self.ap.logger.info(f'Run already finalized, keeping its terminal status: {exc}')
            return await self.journal.get_run(kwargs['run_id'])

    async def _close_generator(
        self,
        gen: typing.AsyncGenerator[dict[str, typing.Any], None],
        descriptor: RunnerDescriptor,
    ) -> None:
        await self.invoker._close_generator(gen, descriptor)

    async def _handle_state_updated_event(
        self,
        result_dict: dict[str, typing.Any],
        event: AgentEventEnvelope,
        binding: AgentBinding,
        descriptor: RunnerDescriptor,
    ) -> None:
        await self.journal.handle_state_updated_event(result_dict, event, binding, descriptor)
