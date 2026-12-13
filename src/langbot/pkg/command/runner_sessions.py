"""Adapt a selected Runner's optional session operations to bot commands."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from ..agent.runner import config_schema, session_controls
from ..agent.runner.config_resolver import RunnerConfigResolver
from ..i18n import t
from .permissions import can_run

SETTINGS = ('model', 'effort', 'fast')


@dataclasses.dataclass
class SessionCommand:
    owner: str
    metadata: SimpleNamespace
    route: SessionRoute


@dataclasses.dataclass
class SessionRoute:
    descriptor: object
    commands: dict
    pipeline: object = None
    agent: object = None

    async def invoke(self, bot, event, adapter, operation, argument=''):
        """Use the original chat binding. No command-supplied session or caller IDs."""
        query = event._entry_query
        ap = bot.ap
        context = bot.execution_context
        orchestrator = ap.agent_run_orchestrator
        if self.pipeline:
            config = self.pipeline.pipeline_entity.config
            await ap.message_policy_mgr.bind_query(query, config)
            query.session = await ap.sess_mgr.get_session(query)
            runner_config = RunnerConfigResolver.resolve_runner_config(config, self.descriptor.id)
            prompt = config_schema.extract_prompt_config(self.descriptor, runner_config, [])
            await ap.sess_mgr.get_conversation(query, query.session, prompt, query.pipeline_uuid, query.bot_uuid)
            plan = orchestrator.query_bridge.build_plan(query)
            envelope, binding = plan.event, plan.binding
        else:
            binding = bot._agent_product_to_binding(self.agent, event._selected_route, event.type, query.bot_uuid)
            envelope = bot._eba_event_to_agent_envelope(event, adapter).model_copy(
                update={'workspace_id': context.workspace_uuid}
            )
        return await session_controls.session_operation(
            orchestrator, context, envelope, binding, self.descriptor, operation, argument
        )

    async def execute(self, bot, event, adapter, cmd_ctx):
        parts = cmd_ctx.command_text.split(maxsplit=1)
        argument = parts[1] if len(parts) == 2 else ''
        try:
            reply = await self.invoke(bot, event, adapter, cmd_ctx.command, argument.strip())
            return reply.text or t('This processor does not support this command')
        except session_controls.SessionBusy:
            return session_controls.busy_text()
        except Exception as exc:
            await bot.logger.warning(f'Runner session command failed: {type(exc).__name__}')
            return t('This processor does not support this command')


async def commands(bot, event, allowed):
    """Discover declared names only. Preview and matching never launch a process."""
    route = getattr(event, '_selected_route', None) or {}
    target = route.get('target_uuid')
    if (
        not target
        or not getattr(event, '_entry_query', None)
        or event.chat_type != 'private'
        or not getattr(bot.ap, 'runner_registry', None)
    ):
        return []
    try:
        pipeline = agent = None
        if route.get('target_type') == 'pipeline':
            pipeline = await bot.ap.pipeline_mgr.get_pipeline_by_uuid(bot.execution_context, target)
            if not pipeline:
                return []
            config = pipeline.pipeline_entity.config
            runner_id = RunnerConfigResolver.resolve_runner_id(config)
            runner_config = RunnerConfigResolver.resolve_runner_config(config, runner_id) if runner_id else {}
        elif route.get('target_type') == 'agent' and route.get('id'):
            agent = await bot.ap.agent_service.get_agent(bot.execution_context, target)
            if not agent or agent.get('kind') != 'agent':
                return []
            _, runner_id, runner_config = RunnerConfigResolver.resolve_agent_config(agent.get('config'))
        else:
            return []
        if not runner_id:
            return []
        descriptor = await bot.ap.runner_registry.get(bot.execution_context, runner_id)
        controls = session_controls.declaration(descriptor, runner_config)
        if (
            not controls
            or 'agent' not in descriptor.usages
            or not session_controls.authorized(controls, runner_config, bot.bot_entity.uuid, event.sender.id)
        ):
            return []
        owner = descriptor.get_plugin_id()
        if allowed is not None and owner not in allowed:
            return []
        selection = SessionRoute(descriptor, controls['commands'], pipeline, agent)
        return [
            SessionCommand(owner, SimpleNamespace(name=name, description=description), selection)
            for name, description in selection.commands.items()
        ]
    except Exception as exc:
        await bot.logger.warning(f'Runner session discovery failed: {type(exc).__name__}')
        return []


async def visible_settings(bot, event, adapter, route):
    try:
        reply = await route.invoke(bot, event, adapter, 'describe')
        return reply.settings
    except session_controls.SessionBusy:
        return {}
    except Exception as exc:
        await bot.logger.warning(f'Runner settings discovery failed: {type(exc).__name__}')
        return {}


async def builtin_session_command(bot, event, adapter, settings, is_admin, cmd_ctx):
    """Keep built-in permissions and the /reset alias when a Runner handles /new or /model."""
    for owner, _, manifest in await bot._effective_plugin_commands(event, settings.get('processors', [])):
        if isinstance(manifest, SessionCommand) and manifest.metadata.name == cmd_ctx.command:
            if not can_run(
                settings.get('plugin_permissions', {}).get(f'{owner}/{cmd_ctx.command}', 'everyone'), is_admin
            ):
                return t('This processor does not support this command')
            return await manifest.route.execute(bot, event, adapter, cmd_ctx)
    return None
