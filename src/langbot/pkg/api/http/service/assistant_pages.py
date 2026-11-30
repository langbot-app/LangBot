"""Pages the assistant can open, and the browser tabs it can open them in.

A tab reports that it is showing a conversation; only such a tab is ever asked
to open a page, and it answers whether it did. Nothing is remembered about tabs
that stopped reporting.
"""

from __future__ import annotations

import asyncio
import dataclasses
import time
import uuid
from typing import Literal
from urllib.parse import quote

import sqlalchemy
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ....entity.persistence.plugin import PluginSetting
from .tenant import require_workspace_uuid

#: A tab reports every couple of seconds; one that missed a few is gone.
VIEWER_TTL = 7.0
#: Long enough for a tab to pick the request up with its next report.
OPEN_TIMEOUT = 8.0
MAX_VIEWERS = 20

SETTINGS = {
    'models': 'showModelSettings',
    'api': 'showApiIntegrationSettings',
    'workspace': 'showWorkspaceSettings',
    'account': 'showAccountSettings',
    'storage': 'showStorageAnalysis',
    'operation_logs': 'showOperationTrace',
    'alerts': 'showAlerts',
}
#: Pages with a list in the sidebar rather than a page of their own.
NEEDS_ID = {'processor', 'plugin', 'mcp_server', 'skill'}
WITH_ID = NEEDS_ID | {'bot', 'knowledge_base', 'settings'}


class OpenPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    page: Literal[
        'dashboard',
        'bot',
        'processor',
        'knowledge_base',
        'extensions',
        'plugin',
        'mcp_server',
        'skill',
        'add_extension',
        'settings',
    ]
    id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        description='Which one. Processors (Agents, Chats, workflows, plugin processors), bots and knowledge bases: uuid. '
        'Plugins: author/name. MCP servers and skills: name. Settings: ' + ', '.join(SETTINGS) + '.',
    )

    @model_validator(mode='after')
    def _check(self):
        if self.page in NEEDS_ID and not self.id:
            raise ValueError(f'{self.page} needs an id')
        if self.id and self.page not in WITH_ID:
            raise ValueError(f'{self.page} takes no id')
        if self.page == 'settings' and self.id and self.id not in SETTINGS:
            raise ValueError('Unknown settings page')
        return self


async def resolve(ap, context, page: str, ident: str | None) -> dict:
    """Path and name of a page of this Workspace; nothing else can be opened."""
    if page == 'dashboard':
        return {'path': '/home/monitoring'}
    if page == 'extensions':
        return {'path': '/home/extensions'}
    if page == 'add_extension':
        return {'path': '/home/add-extension'}
    if page == 'settings':
        action = SETTINGS[ident or 'models']
        # A dialog over whatever page is open.
        return {'path': f'/home/monitoring?action={action}', 'action': action}
    if page == 'bot':
        return await _entity('/home/bots', ident, ap.bot_service.get_bot, context)
    if page == 'knowledge_base':
        return await _entity('/home/knowledge', ident, ap.knowledge_service.get_knowledge_base, context)
    if page == 'processor':
        workflow = await ap.workflow_service.get_workflow(context, ident)
        if workflow is not None:
            return _page('/home/workflows', ident, workflow['name'])
        agent = await ap.agent_service.get_agent(context, ident)
        if agent is not None:
            return _page('/home/agents', ident, agent['name'])
        raise LookupError('Processor not found')
    if page == 'mcp_server':
        return await _entity('/home/mcp', ident, ap.mcp_service.get_mcp_server_by_name, context)
    if page == 'skill':
        return await _entity('/home/skills', ident, ap.skill_service.get_skill, context)
    author, _, name = ident.partition('/')
    installed = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(PluginSetting.plugin_name).where(
            PluginSetting.workspace_uuid == require_workspace_uuid(context),
            PluginSetting.plugin_author == author,
            PluginSetting.plugin_name == name,
        )
    )
    if installed.first() is None:
        raise LookupError('Plugin not found')
    return _page('/home/extensions', ident, name)


def _page(route, ident, name):
    return {'path': f'{route}?id={quote(ident, safe="")}', 'name': name}


async def _entity(route, ident, read, context):
    if ident is None:
        return {'path': route}
    found = await read(context, ident)
    if found is None:
        raise LookupError('Not found')
    return _page(route, ident, found.get('display_name') or found.get('name') or ident)


@dataclasses.dataclass
class _Viewer:
    seen: float
    focused: bool
    commands: list[dict] = dataclasses.field(default_factory=list)


class Viewers:
    """Tabs showing conversations right now, and what they were asked to open."""

    def __init__(self):
        # ponytail: per process like runs themselves; a run and its tabs meet in the process that runs it.
        self._viewers: dict[tuple[str, str, str], dict[str, _Viewer]] = {}
        self._waiting: dict[str, tuple[tuple, str, asyncio.Future]] = {}

    @staticmethod
    def _key(context, conversation_id):
        # Reports of another account or Workspace can never address this conversation.
        return context.workspace_uuid, context.account_uuid, conversation_id

    def report(self, context, conversation_id, viewer_id, *, active, focused, done=()) -> list[dict]:
        """A tab says whether it shows the conversation; returns what it should open."""
        key = self._key(context, conversation_id)
        for item in done:
            waiting = self._waiting.get(item['id'])
            if waiting and waiting[:2] == (key, viewer_id) and not waiting[2].done():
                waiting[2].set_result(item)
        viewers = self._viewers.setdefault(key, {})
        if not active:
            viewers.pop(viewer_id, None)
            if not viewers:
                self._viewers.pop(key, None)
            return []
        viewer = viewers.get(viewer_id)
        if viewer is None:
            viewer = viewers[viewer_id] = _Viewer(0.0, focused)
            while len(viewers) > MAX_VIEWERS:
                viewers.pop(min(viewers, key=lambda item: viewers[item].seen if item != viewer_id else float('inf')))
        viewer.seen, viewer.focused = time.monotonic(), focused
        commands, viewer.commands = viewer.commands, []
        # A request that was given up on is not carried out late.
        return [command for command in commands if command['id'] in self._waiting]

    def choose(self, context, conversation_id, preferred=None) -> str | None:
        """The tab being looked at: the focused one, else the one that asked, else the latest."""
        key = self._key(context, conversation_id)
        viewers = self._viewers.get(key, {})
        oldest = time.monotonic() - VIEWER_TTL
        for viewer_id in [item for item, viewer in viewers.items() if viewer.seen < oldest]:
            viewers.pop(viewer_id)
        if not viewers:
            self._viewers.pop(key, None)
            return None
        return max(viewers, key=lambda item: (viewers[item].focused, item == preferred, viewers[item].seen))

    async def open(self, context, conversation_id, target, *, preferred=None, notify=None) -> dict:
        """Ask one tab to open a page and wait for its answer."""
        viewer_id = self.choose(context, conversation_id, preferred)
        if viewer_id is None:
            return {'opened': False, 'reason': 'not_viewing'}
        key = self._key(context, conversation_id)
        command = {'id': str(uuid.uuid4()), **target}
        future = asyncio.get_running_loop().create_future()
        self._waiting[command['id']] = (key, viewer_id, future)
        self._viewers[key][viewer_id].commands.append(command)
        try:
            if notify is not None:
                await notify(viewer_id)
            async with asyncio.timeout(OPEN_TIMEOUT):
                answer = await future
        except TimeoutError:
            return {'opened': False, 'reason': 'no_answer'}
        finally:
            self._waiting.pop(command['id'], None)
        if answer['opened']:
            return {'opened': True}
        return {'opened': False, 'reason': answer.get('reason') or 'declined'}
