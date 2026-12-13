from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import events

import collaboration
import team_chat


class TeamContext(EventListener):
    def __init__(self):
        super().__init__()

        @self.handler(events.GroupNormalMessageReceived)
        @self.handler(events.PersonNormalMessageReceived)
        async def review(ctx):
            await team_chat.confirm_message(self.plugin, ctx)

        event_type = getattr(events, 'AgentContextRequested', None)
        if event_type is None:
            return

        @self.handler(event_type)
        async def provide(ctx):
            event = ctx.event
            event.context_text = collaboration.role_context(await self.plugin.load(), event.agent_id, set(event.tools))
