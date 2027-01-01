import sqlalchemy as sa
from langbot_plugin.box.async_utils import await_shielded_deferred_cancel

from ..agent.runner import config_schema, session_controls
from ..agent.runner.config_resolver import RunnerConfigResolver
from ..agent.runner.context_reset import reset_conversation
from ..agent.runner.descriptor import is_local_agent
from ..agent.runner.errors import RunnerNotFoundError
from ..agent.runner.query_entry_adapter import QueryEntryAdapter
from ..agent.runner.transcript_store import TranscriptStore
from ..agent.runner.resource_policy import ResourcePolicyProjector
from ..entity.persistence.monitoring import MonitoringLLMCall, MonitoringSession
from ..i18n import language, t
from ..persistence.session_summary_contract import conversation_scope
from ..platform.command_registration import descriptions
from ..utils import constants
from . import runner_sessions
from .catalog import DESCRIPTIONS
from .permissions import builtin_settings, command_allowed


async def _help(bot, event, settings, is_admin, adapter=None):
    capabilities = None
    prefix = settings.get('prefixes', ['/'])[0]
    lines = []
    manifests = await bot._effective_plugin_commands(event, settings.get('processors', []))
    delegated = {
        m.metadata.name: (owner, m) for owner, _, m in manifests if isinstance(m, runner_sessions.SessionCommand)
    }
    candidates = {}
    for name, description in DESCRIPTIONS.items():
        if builtin_settings(settings, name)['enabled']:
            owner, manifest = delegated.get(name, ('', None))
            candidates[name] = (owner, manifest, t(description))
    seen = set(candidates)
    if 'new' in seen:
        seen.add('reset')
    for owner, _, manifest in manifests:
        name = manifest.metadata.name
        if name in seen:
            continue
        seen.add(name)
        localized = descriptions(manifest)
        candidates[name] = (owner, manifest, localized.get(language.get()) or localized.get('en_US', name))
    for name, (owner, manifest, description) in candidates.items():
        if not command_allowed(settings, owner, name, is_admin):
            continue
        if isinstance(manifest, runner_sessions.SessionCommand) and session_controls.is_setting(name):
            if capabilities is None:
                capabilities = await runner_sessions.visible_settings(bot, event, adapter, manifest.route)
            if name not in capabilities:
                continue
        lines.append(f'{prefix}{name} — {description}')
    service = getattr(getattr(bot, 'ap', None), 'workflow_service', None)
    if service is not None:
        for workflow in await service.command_workflows(bot.execution_context):
            for trigger in workflow.get('triggers') or []:
                bots = trigger.get('bots', 'all')
                if trigger.get('type') != 'command' or trigger['name'] in seen:
                    continue
                if bots != 'all' and bot.bot_entity.uuid not in bots:
                    continue
                if trigger.get('admin_only') and not is_admin:
                    continue
                seen.add(trigger['name'])
                usage = ''.join(f' <{arg["name"]}>' for arg in trigger.get('args') or [])
                lines.append(f'{prefix}{trigger["name"]}{usage} — {trigger.get("description") or workflow["name"]}')
    return '\n'.join(lines)


async def _remind(bot, query, text, is_admin, prefix):
    from ..api.http.service.schedule_reminder import ReminderDenied, ReminderScope, ReminderService

    service = ReminderService(bot.ap)
    target_type = query.launcher_type.value
    scope = ReminderScope(
        bot.execution_context.workspace_uuid,
        bot.bot_entity.uuid,
        target_type,
        str(query.launcher_id),
        str(query.sender_id),
        target_type == 'group' and is_admin,
    )
    args = text.split()[1:]
    action = args[0].lower() if args else 'list'
    try:
        if action == 'list':
            items = await service.list(scope)
            if not items:
                return t('No reminders in this chat')
            lines = [
                f'{item["id"]} · {item["next_run"] or t("Paused")} · {item["when"]}\n  {item["instruction"][:80]}'
                for item in items
            ]
            return '\n'.join([*lines, t('Cancel with {command} <id>', command=f'{prefix}remind cancel')])
        if action == 'cancel' and len(args) == 2:
            return t('Cancelled {count} reminder(s)', count=await service.cancel(scope, args[1], by='command'))
        if action in ('off', 'on'):
            count = await service.set_paused(scope, action == 'off')
            return (
                t('Paused {count} reminder(s)', count=count)
                if action == 'off'
                else t('Resumed {count} reminder(s)', count=count)
            )
    except ReminderDenied:
        return t('You can only manage reminders you set yourself')
    except ValueError:
        return t('No such reminder in this chat')
    return t('Usage: {command} [list | cancel <id|all> | off | on]', command=f'{prefix}remind')


async def _publish_retry(pool, reserved, history, scope, transcript_id):
    published = False
    try:
        if await history.pop_last_turn(*scope, require_text=True, expected_user_id=transcript_id) is None:
            return False
        await pool.enqueue_registered(reserved)
        published = True
        return True
    finally:
        if not published:
            await pool.remove_query(reserved)


async def execute_builtin(bot, event, adapter, name, text, query, session, is_admin):
    settings = bot.bot_entity.command_settings or {}
    route = getattr(event, '_selected_route', None) or {}
    kind = route.get('target_type')
    target = route.get('target_uuid')
    context = bot.execution_context
    ap = bot.ap
    unsupported = t('This processor does not support this command')
    if name == 'help':
        return await _help(bot, event, settings, is_admin, adapter)
    if name == 'version':
        return f'LangBot {constants.semantic_version}'
    launcher = f'{query.launcher_type.value}_{query.launcher_id}'
    if name == 'whoami':
        return t(
            'Sender: {sender}\nSession: {session}\nSet administrators in Session Monitoring.',
            sender=f'person_{event.sender.id}',
            session=launcher,
        )
    if name == 'remind':
        return await _remind(bot, query, text, is_admin, settings.get('prefixes', ['/'])[0])
    if name == 'plugins':
        selected = query._listener_plugins
        plugins = await ap.plugin_connector.list_plugins()
        installed = [item['manifest']['manifest']['metadata'] for item in plugins if item.get('enabled', True)]
        names = [f'{item["author"]}/{item["name"]}' for item in installed]
        return '\n'.join(names if selected is None else [item for item in selected if item in names]) or '—'

    if name not in ('usage', 'status') and (not target or kind not in ('agent', 'pipeline', 'event_processor')):
        return t('No processor handles this message')
    pipeline = None
    agent = None
    binding = None
    runner_id = None
    runner_config = {}
    if kind == 'pipeline':
        pipeline = await ap.pipeline_mgr.get_pipeline_by_uuid(context, target)
        if pipeline:
            config = pipeline.pipeline_entity.config
            await ap.message_policy_mgr.bind_query(query, config)
            runner_id = RunnerConfigResolver.resolve_runner_id(config)
            runner_config = RunnerConfigResolver.resolve_runner_config(config, runner_id) if runner_id else {}
    elif kind == 'agent':
        agent = await ap.agent_service.get_agent(context, target)
        binding = bot._agent_product_to_binding(agent, route, event.type, query.bot_uuid) if agent else None
        if binding:
            runner_id, runner_config = binding.runner_id, binding.runner_config
    session = await ap.sess_mgr.get_session(query) if pipeline else session
    query.session = session
    envelope = bot._eba_event_to_agent_envelope(event, adapter) if binding else None
    scope = envelope.conversation_id if envelope else conversation_scope(query)
    if name in ('status', 'usage'):
        async with ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            count = (
                await uow.execute(
                    sa.select(MonitoringSession.message_count).where(
                        MonitoringSession.workspace_uuid == context.workspace_uuid,
                        MonitoringSession.bot_id == query.bot_uuid,
                        MonitoringSession.session_id == scope,
                    )
                )
            ).scalar() or 0
            if name == 'usage':
                tokens = (
                    await uow.execute(
                        sa.select(sa.func.sum(MonitoringLLMCall.total_tokens)).where(
                            MonitoringLLMCall.workspace_uuid == context.workspace_uuid,
                            MonitoringLLMCall.bot_id == query.bot_uuid,
                            MonitoringLLMCall.session_id == scope,
                        )
                    )
                ).scalar() or 0
                return t('Messages: {count} · Tokens: {tokens}', count=count, tokens=tokens)
    if name == 'new' and (pipeline or binding):
        await reset_conversation(ap, query, envelope.conversation_id if envelope else None)
        return t('New conversation started')
    if name in ('retry', 'undo') and pipeline and runner_id:
        if not is_local_agent(await ap.runner_registry.get(context, runner_id, pipeline.bound_plugins)):
            return unsupported
        conversation = QueryEntryAdapter._build_conversation_context(query)
        history = TranscriptStore(ap.persistence_mgr.get_db_engine())
        turn_scope = (
            conversation.conversation_id,
            query.bot_uuid,
            context.workspace_uuid,
            getattr(conversation, 'thread_id', None),
        )
        if name == 'undo':
            return t('Last turn removed') if await history.pop_last_turn(*turn_scope) is not None else unsupported
        candidate = await history.peek_retry(*turn_scope)
        if candidate is None:
            return unsupported
        transcript_id, previous = candidate
        chain = previous.get_content_platform_message_chain()
        # Secure capacity without evicting another waiting request or making the retry runnable.
        reserved = await ap.query_pool.add_query(
            bot_uuid=query.bot_uuid,
            launcher_type=query.launcher_type,
            launcher_id=query.launcher_id,
            sender_id=query.sender_id,
            message_event=query.message_event.model_copy(update={'message_chain': chain}),
            message_chain=chain,
            adapter=adapter,
            pipeline_uuid=target,
            routed_by_rule=True,
            variables={'_standalone_turn': True},
            execution_context=context,
            route_id=route.get('id'),
            enqueue=False,
            allow_eviction=False,
        )
        # Cancellation must not strand a reservation or interrupt publication after commit.
        published = await await_shielded_deferred_cancel(
            _publish_retry(ap.query_pool, reserved, history, turn_scope, transcript_id)
        )
        return t('Regenerating reply') if published else unsupported
    if name == 'stop' and (pipeline or binding):
        if pipeline and not runner_id:
            return t('No active reply')
        if binding:
            stopped = await ap.agent_run_orchestrator.cancel_active_from_event(envelope, runner_id, is_admin)
        else:
            stopped = await ap.agent_run_orchestrator.cancel_active_from_query(query, allow_other_actors=is_admin)
        return t('Reply stopped') if stopped else t('No active reply')
    if name in ('status', 'model'):
        try:
            descriptor = await ap.runner_registry.get(context, runner_id) if runner_id else None
        except RunnerNotFoundError:
            descriptor = None
        model_uuid, _ = config_schema.extract_model_selection(descriptor, runner_config)
        if pipeline and is_local_agent(descriptor):
            model_uuid = getattr(session, '_command_model_uuid', None) or model_uuid
        models = await ap.model_mgr.runtime_llm_models_for_workspace(context)
        model = models.get(model_uuid)
        model_name = model.model_entity.name if model else '—'
        if name == 'status':
            processor = pipeline.pipeline_entity.name if pipeline else (agent or {}).get('name', '—')
            if kind == 'workflow':
                workflow = await ap.workflow_service.get_workflow(context, target)
                processor = (workflow or {}).get('name', '—')
            return t(
                'Bot: {bot}\nRoute: {route}\nProcessor: {processor}\nModel: {model}\nSession: {session}\nMessages: {count}',
                bot=bot.bot_entity.name,
                route=route.get('description') or route.get('id') or '—',
                processor=f'{processor} ({kind or "—"})',
                model=model_name,
                session=launcher,
                count=count,
            )
        args = text.split(maxsplit=1)
        if len(args) == 1:
            return model_name
        if pipeline and is_local_agent(descriptor) and config_schema.uses_host_models(descriptor):
            for candidate in models.values():
                if candidate.model_entity.name == args[1]:
                    session._command_model_uuid = candidate.model_entity.uuid
                    return t('Switched to {model} for this session', model=candidate.model_entity.name)
            return t('model not found')
    if name == 'tools' and (pipeline or binding):
        catalog = await ap.tool_mgr.get_resolved_tool_catalog(
            context, getattr(pipeline, 'bound_plugins', None), getattr(pipeline, 'bound_mcp_servers', None)
        )
        policy = (
            binding.resource_policy
            if binding
            else ResourcePolicyProjector.from_runner_config(
                runner_config,
                resolved_tool_names=ResourcePolicyProjector.extract_tool_names(catalog),
                allowed_workspace_operations=pipeline.workspace_operations,
            )
        )
        return (
            '\n'.join(ResourcePolicyProjector.extract_tool_names(ResourcePolicyProjector.filter_tools(catalog, policy)))
            or '—'
        )
    return unsupported
