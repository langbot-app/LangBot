"""Sequential, request-scoped Pipeline activity notices."""

import asyncio

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

from ..i18n import language_scope, pipeline_notice, t
from ..i18n.workspace import get_workspace_language
from .pool import get_query_execution_context
from .binding_guard import ensure_execution_binding_active, invalidate_execution_binding_lease


def activity_enabled(query, activity: str) -> bool:
    """Only Chat queries with an explicit opt-in emit activity notices."""
    config = getattr(query, 'pipeline_config', None)
    if not isinstance(config, dict):
        return False
    output = config.get('output')
    if not isinstance(output, dict):
        return False
    misc = output.get('misc')
    return (
        isinstance(misc, dict)
        and misc.get('activity-enabled') is True
        and misc.get(f'activity-{activity}', True) is True
    )


async def notify_activity(ap, query, activity: str, name: str, *, source: str = '', source_name: str = '') -> None:
    """Send an optional notice without interrupting the actual operation."""
    if not activity_enabled(query, activity):
        return
    config = query.pipeline_config['output']['misc']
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
                    if activity == 'tool':
                        text = pipeline_notice(query, 'tool-call-hint', 'Agent is calling tool: {tools}', tools=name)
                        if not str(config.get('tool-call-hint') or '').strip():
                            text = '🛠️ ' + text
                    else:
                        text = pipeline_notice(query, 'knowledge-retrieval-hint', templates[activity], name=name)
                        if not str(config.get('knowledge-retrieval-hint') or '').strip():
                            text = '🔍 ' + text
                    if config.get('activity-show-source', False):
                        labels = {
                            'plugin': 'Plugin',
                            'mcp': 'MCP',
                            'native': 'Built-in',
                            'builtin': 'Built-in',
                            'skill': 'Skill',
                            'platform': 'Platform',
                            'knowledge': 'Knowledge base',
                        }
                        if source in labels:
                            origin = t(labels[source])
                            if source_name:
                                origin += ': ' + source_name
                            text += ' · ' + origin
                policy = await ap.message_policy_mgr.for_query(query)
                message = policy.build_notice(query.message_event, MessageChain([Plain(text=text)]))

                async def before_send():
                    await ensure_execution_binding_active(ap, context, force=True)
                    invalidate_execution_binding_lease()

                try:
                    await policy.send_notice(query, message, before_send=before_send, progress=True)
                finally:
                    invalidate_execution_binding_lease()
    except Exception:
        ap.logger.debug('Pipeline activity notification failed', exc_info=True)
