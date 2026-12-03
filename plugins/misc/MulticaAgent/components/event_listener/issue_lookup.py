"""Reply with issue overviews when a group message mentions Multica identifiers."""

from __future__ import annotations

import asyncio
import logging

from langbot_plugin.api.definition.components.common.event_listener import EventListener
from langbot_plugin.api.entities import context, events
from langbot_plugin.api.entities.builtin.platform import message as platform_message

from pkg.errors import MulticaAPIError
from pkg.issues import (
    MAX_ISSUES_PER_MESSAGE,
    find_identifiers,
    issue_url,
    render_issue,
    workspaces_for_group,
)
from pkg.multica_client import AsyncMulticaClient

logger = logging.getLogger(__name__)

DEFAULT_SERVER_URL = "https://api.multica.ai"
# The message waits for this lookup before it reaches the bot's Chat or Agent.
LOOKUP_TIMEOUT = 10.0


class IssueLookupListener(EventListener):
    """Never consumes the message: the bot still handles it as usual."""

    async def initialize(self):
        await super().initialize()

        @self.handler(events.GroupMessageReceived)
        async def on_group_message(event_context: context.EventContext):
            try:
                await asyncio.wait_for(self.handle(event_context), LOOKUP_TIMEOUT)
            except TimeoutError:
                logger.warning("Multica issue lookup timed out")
            except MulticaAPIError as exc:
                logger.warning("Multica issue lookup failed (%s)", exc.code)
            except Exception as exc:
                # Class name only: messages may quote the configured endpoint.
                logger.warning("Multica issue lookup failed (%s)", exc.__class__.__name__)

    async def handle(self, event_context: context.EventContext) -> None:
        event = event_context.event
        # Top-level text only: quoted messages were already expanded when first sent.
        text = "\n".join(c.text for c in event.message_chain if isinstance(c, platform_message.Plain))
        candidates = find_identifiers(text)
        if not candidates:
            return

        config = self.plugin.get_config()
        token = str(config.get("issue-api-token") or "").strip()
        workspaces = workspaces_for_group(
            config.get("issue-groups"),
            event.launcher_id,
            str(config.get("issue-workspace-id") or "").strip(),
        )
        if not token or not workspaces:
            return

        server_url = str(config.get("issue-server-url") or "").strip() or DEFAULT_SERVER_URL
        language = self.plugin.get_language()
        conversation = (await event_context.get_bot_uuid(), str(event.launcher_id))
        cards: list[str] = []
        claims: list[tuple] = []
        try:
            for workspace_id in workspaces:
                client = AsyncMulticaClient(server_url, token, workspace_id, timeout=LOOKUP_TIMEOUT)
                workspace = await self.plugin.get_issue_workspace(client)
                for prefix, number in candidates:
                    if len(cards) >= MAX_ISSUES_PER_MESSAGE:
                        break
                    if prefix != workspace["prefix"]:
                        continue
                    identifier = f"{prefix}-{number}"
                    claim = (*conversation, workspace_id, identifier)
                    if not self.plugin.claim_issue(claim):
                        continue
                    claims.append(claim)
                    issue = await client.get_issue(identifier)
                    if issue is None:
                        continue
                    url = issue_url(config.get("issue-app-url"), workspace["slug"], identifier)
                    cards.append(render_issue(issue, identifier, url, language))
            if cards:
                await event_context.reply(
                    platform_message.MessageChain([platform_message.Plain(text="\n\n".join(cards))])
                )
        except BaseException:
            # Nothing was shown (error or timeout), so the next mention may try again.
            for claim in claims:
                self.plugin.release_issue(claim)
            raise
