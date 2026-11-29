"""Optional, bounded progress delivery for a workflow operation."""

import asyncio
import logging

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

from ..i18n import language_scope
from ..i18n.activity import activity_notice
from ..i18n.workspace import get_workspace_language


async def notify_activity(ap, runtime, activity, name, *, source='', source_name=''):
    config = getattr(runtime, 'activity_config', None)
    if not isinstance(config, dict) or config.get('activity-enabled') is not True:
        return
    if config.get(f'activity-{activity}', True) is not True:
        return
    try:
        async with asyncio.timeout(3):
            locale = await get_workspace_language(ap, runtime.execution_context.workspace_uuid)
            with language_scope(locale):
                text = activity_notice(config, activity, name, source=source, source_name=source_name)
            chain = MessageChain([Plain(text=text)])
            if runtime.notice_sender is not None:
                await runtime.notice_sender(chain)
            elif runtime.test:
                runtime.replies.append(chain)
    except Exception:
        logging.getLogger(__name__).debug('Workflow activity notification failed', exc_info=True)
