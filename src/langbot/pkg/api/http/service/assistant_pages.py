"""Pages the assistant can open, and the browser tabs it can open them in.

A tab reports that it is showing a conversation; only such a tab is ever asked
to open a page, and it answers whether it did. Nothing is remembered about tabs
that stopped reporting.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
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


class CurrentPage(BaseModel):
    """What a tab shows when a message is sent; ids only, the server looks up the rest."""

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
    ]
    id: str | None = Field(default=None, min_length=1, max_length=255)
    #: Id of the step selected in a workflow.
    step: str | None = Field(default=None, pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,63}$')
    creating: bool = False
    unsaved: bool = False


_KINDS = {
    'agent': 'Agent',
    'pipeline': 'Chat (pipeline)',
    'event_processor': 'plugin processor',
    'command_processor': 'command processor',
    'bot': 'bot',
    'knowledge_base': 'knowledge base',
    'mcp_server': 'MCP server',
    'skill': 'skill',
    'plugin': 'plugin',
    'workflow': 'workflow',
}
_LISTS = {
    'dashboard': ('/home/monitoring', 'the dashboard'),
    'extensions': ('/home/extensions', 'the list of installed extensions'),
    'add_extension': ('/home/add-extension', 'the page for adding extensions'),
    'bot': ('/home/bots', 'the bots page'),
    'processor': ('/home/agents', 'the processors page'),
    'knowledge_base': ('/home/knowledge', 'the knowledge bases page'),
    'plugin': ('/home/extensions', 'the list of installed extensions'),
    'mcp_server': ('/home/mcp', 'the MCP servers page'),
    'skill': ('/home/skills', 'the skills page'),
}


async def _find(ap, context, page: str, ident: str) -> tuple[str, str, dict]:
    """Route, kind and content of something in this Workspace."""
    if page == 'processor':
        workflow = await ap.workflow_service.get_workflow(context, ident)
        if workflow is not None:
            return '/home/workflows', 'workflow', workflow
        agent = await ap.agent_service.get_agent(context, ident)
        if agent is None:
            raise LookupError('Processor not found')
        return '/home/agents', agent.get('kind') or 'agent', agent
    if page == 'plugin':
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
        return '/home/extensions', 'plugin', {'name': name}
    read = {
        'bot': lambda: ap.bot_service.get_bot,
        'knowledge_base': lambda: ap.knowledge_service.get_knowledge_base,
        'mcp_server': lambda: ap.mcp_service.get_mcp_server_by_name,
        'skill': lambda: ap.skill_service.get_skill,
    }[page]()
    found = await read(context, ident)
    if found is None:
        raise LookupError('Not found')
    return _LISTS[page][0], page, found


def _name(entity, ident):
    return str(entity.get('display_name') or entity.get('name') or ident)


async def resolve(ap, context, page: str, ident: str | None) -> dict:
    """Path and name of a page of this Workspace; nothing else can be opened."""
    if page == 'settings':
        action = SETTINGS[ident or 'models']
        # A dialog over whatever page is open.
        return {'path': f'/home/monitoring?action={action}', 'action': action}
    if ident is None:
        return {'path': _LISTS[page][0]}
    route, _kind, entity = await _find(ap, context, page, ident)
    return {'path': f'{route}?id={quote(ident, safe="")}', 'name': _name(entity, ident)}


async def describe(ap, context, current: CurrentPage) -> str | None:
    """A note for the model about the page a message was sent from."""

    def quoted(text):
        # Names are data of the Workspace; they must not read as part of the note.
        return json.dumps(str(text)[:100], ensure_ascii=False)

    if current.creating:
        place = f'a form for creating a new {_KINDS.get(current.page, "processor")}'
    elif current.id is None:
        place = _LISTS[current.page][1]
    else:
        try:
            _route, kind, entity = await _find(ap, context, current.page, current.id)
        except Exception:
            # Deleted meanwhile or not theirs to see: the message stands on its own.
            return None
        place = f'{_KINDS.get(kind, kind)} {quoted(_name(entity, current.id))} (id {quoted(current.id)})'
        nodes = (entity.get('graph') or {}).get('nodes') or [] if kind == 'workflow' else []
        step = next((node for node in nodes if node.get('id') == current.step), None) if current.step else None
        if step:
            place += f', with step {quoted(step.get("name") or step["type"])} (id {step["id"]}) selected'
    unsaved = '; it has edits the user has not saved' if current.unsaved else ''
    return f'[Open page: {place}{unsaved}]'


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
