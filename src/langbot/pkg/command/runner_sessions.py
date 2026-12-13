"""Adapt a selected Runner's optional session operations to bot commands."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

from ..agent.runner import config_schema, session_controls
from ..agent.runner.descriptor import RunnerDescriptor
from ..i18n import t


@dataclasses.dataclass
class SessionCommand:
    owner: str
    metadata: SimpleNamespace
    route: CommandRunner


@dataclasses.dataclass
class CommandRunner:
    """The selected runner and its original binding for one command lookup."""

    descriptor: RunnerDescriptor
    config: dict
    pipeline: object | None = None
    agent: dict | None = None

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
            prompt = config_schema.extract_prompt_config(self.descriptor, self.config, [])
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


def private_entry(event):
    return getattr(event, 'chat_type', None) == 'private' and getattr(event, '_entry_query', None) is not None


async def merge_commands(bot, event, selected: CommandRunner, commands_by_plugin, allowed) -> None:
    """Project controls without invoking the Runner, including for route previews."""
    controls = session_controls.declaration(selected.descriptor, selected.config)
    if not controls:
        return
    owner = selected.descriptor.get_plugin_id()
    if allowed is not None and owner not in allowed:
        return
    eligible = (
        private_entry(event)
        and (not selected.agent or event._selected_route.get('id'))
        and session_controls.authorized(controls, selected.config, bot.bot_entity.uuid, event.sender.id)
    )
    for name, description in controls['commands'].items():
        # Older runtimes could publish both handlers. Never let a regular Command
        # bypass the private owner check or swallow the page needed by /resume.
        if commands_by_plugin.get(owner, {}).pop(name, None) is not None:
            await bot.logger.warning(
                f'Duplicate /{name} in {owner} for {selected.descriptor.id}. Ignoring the ordinary Command.'
            )
        if eligible:
            metadata = SimpleNamespace(name=name, description=description)
            commands_by_plugin.setdefault(owner, {})[name] = SessionCommand(owner, metadata, selected)


async def visible_settings(bot, event, adapter, route):
    try:
        reply = await route.invoke(bot, event, adapter, 'describe')
        return reply.settings
    except session_controls.SessionBusy:
        return {}
    except Exception as exc:
        await bot.logger.warning(f'Runner settings discovery failed: {type(exc).__name__}')
        return {}
