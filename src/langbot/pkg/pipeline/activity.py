"""Sequential activity notices for a Chat query or one workflow Agent run."""

import asyncio

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

from ..i18n import language_scope
from ..i18n.activity import activity_notice
from ..i18n.workspace import get_workspace_language
from .pool import get_query_execution_context
from .binding_guard import ensure_execution_binding_active, invalidate_execution_binding_lease


def activity_config(query) -> dict:
    """A Host-bound Agent override takes precedence over Chat defaults."""
    if hasattr(query, '_activity_config'):
        config = query._activity_config
        return config if isinstance(config, dict) else {}
    config = getattr(query, 'pipeline_config', None)
    if not isinstance(config, dict):
        return {}
    output = config.get('output')
    if not isinstance(output, dict):
        return {}
    misc = output.get('misc')
    return misc if isinstance(misc, dict) else {}


def activity_enabled(query, activity: str) -> bool:
    """Only an explicit per-Chat or per-Agent opt-in emits notices."""
    misc = activity_config(query)
    return (
        isinstance(misc, dict)
        and misc.get('activity-enabled') is True
        and misc.get(f'activity-{activity}', True) is True
    )


async def notify_activity(ap, query, activity: str, name: str, *, source: str = '', source_name: str = '') -> None:
    """Send an optional notice without interrupting the actual operation."""
    if not activity_enabled(query, activity):
        return
    config = activity_config(query)
    agent_run = hasattr(query, '_activity_config')
    sender = getattr(query, '_activity_notice_sender', None)
    if agent_run and sender is None:
        return
    templates = {
        'tool': 'Agent is calling tool: {tools}',
        'knowledge': 'Agent is searching knowledge base: {name}',
    }
    if activity not in templates:
        return
    lock = getattr(query, '_activity_notice_lock', None)
    if lock is None:
        lock = asyncio.Lock()
        object.__setattr__(query, '_activity_notice_lock', lock)
    try:
        async with lock:
            async with asyncio.timeout(3):
                context = get_query_execution_context(query)
                locale = await get_workspace_language(ap, context.workspace_uuid)
                with language_scope(locale):
                    text = activity_notice(config, activity, name, source=source, source_name=source_name)
                chain = MessageChain([Plain(text=text)])

                async def before_send():
                    await ensure_execution_binding_active(ap, context, force=True)
                    invalidate_execution_binding_lease()

                try:
                    if agent_run:
                        await before_send()
                        await sender(chain)
                    else:
                        policy = await ap.message_policy_mgr.for_query(query)
                        message = policy.build_notice(query.message_event, chain)
                        await policy.send_notice(query, message, before_send=before_send, progress=True)
                finally:
                    invalidate_execution_binding_lease()
    except Exception:
        ap.logger.debug('Activity notification failed', exc_info=True)
