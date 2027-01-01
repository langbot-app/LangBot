"""Host-owned durable Box turns for private conversations routed to an Agent."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass

from langbot_plugin.api.entities.builtin.platform.entities import ChatType
from langbot_plugin.api.entities.builtin.platform.events import MessageReceivedEvent
from langbot_plugin.box.errors import BoxValidationError

from ..i18n import t
from .backend_policy import AGENT_BACKENDS, agent_storage_matches
from .binding import BoxScope, SessionHandle
from .config import get_box_config


@dataclass(frozen=True, slots=True)
class AgentWorkspaceOwner:
    installation_uuid: str
    name: str


class AgentWorkspaceTurn:
    """Freeze the owner at platform ingress, without allocating a Box until requested."""

    def __init__(self, run_id, action, installation_uuid, name, backend, provider):
        self.run_id = run_id
        self.context = action
        self.installation_uuid = installation_uuid
        self.name = name
        self.backend = backend
        self.provider = provider
        self.id = uuid.uuid4().hex
        self.lock = asyncio.Lock()
        self.closed = False
        self.receipt: SessionHandle | None = None
        self.quota_mb: int | None = None

    @staticmethod
    def capture_owner(context, event, native, binding, installation, state_context) -> AgentWorkspaceOwner | None:
        """Take the identity from the admitted message, before any Runner operation."""
        if (
            not isinstance(native, MessageReceivedEvent)
            or binding.processor_type != 'agent'
            or binding.scope.scope_type != 'bot'
            or event.source != 'platform'
            or event.event_type != 'message.received'
            or native.chat_type != ChatType.PRIVATE
            or native.group is not None
            or not native.chat_id
            or not native.sender.id
            or not context.bot_uuid
            or context.bot_uuid != event.bot_id
            or event.bot_id != binding.scope.scope_id
            or (native.bot_uuid and native.bot_uuid != event.bot_id)
            or context.workspace_uuid != event.workspace_id
            or event.conversation_id != f'person_{native.chat_id}'
            or not binding.binding_id
            or not binding.processor_id
            or not getattr(installation, 'installation_uuid', None)
            or not state_context['scope_keys'].get('conversation')
        ):
            return None
        # The Host's conversation scope includes runner, binding, bot, workspace and any envelope thread.
        # Neither request variables nor the Runner's reuse_key grant access to a directory.
        identity = [
            context.instance_uuid,
            state_context['scope_keys']['conversation'],
            binding.processor_id,
            installation.installation_uuid,
            str(native.sender.id),
        ]
        # The conversation key already includes any Runner thread. Older SDK
        # events may lack the optional platform thread ID.
        thread_id = getattr(native, 'thread_id', None)
        if thread_id and not event.thread_id:
            identity.append(thread_id)
        digest = hashlib.sha256(json.dumps(identity, separators=(',', ':')).encode()).hexdigest()
        return AgentWorkspaceOwner(installation.installation_uuid, 'agent-' + digest[:26])

    @classmethod
    def for_run(cls, ap, backend, run_id, context, owner: AgentWorkspaceOwner | None):
        if owner is None or backend not in AGENT_BACKENDS or ap.box_service.managed_admission_required:
            return None
        config = get_box_config(ap)
        if config.get('agent_workspaces', {}).get('enabled') is not True:
            return None
        return cls(
            run_id,
            ap.box_service.action_context(context),
            owner.installation_uuid,
            owner.name,
            backend,
            config.get('workspace_storage', {}).get('provider', 'local'),
        )

    def authorize(self, context, installation_uuid):
        if (
            self.closed
            or self.installation_uuid != installation_uuid
            or self.context.instance_uuid != context.instance_uuid
            or self.context.workspace_uuid != context.workspace_uuid
            or self.context.placement_generation != context.placement_generation
        ):
            raise BoxValidationError(t('Box not found in the current Workspace'))

    async def _prepare(self, box, context):
        from .agent_retention import reserve_agent_directory

        status = await box.get_status(context)
        features = set(status.get('features') or ())
        if (
            not status.get('available')
            or not {'durable_workspace', 'durable_turn_release'} <= features
            or not agent_storage_matches(self.backend, self.provider, features)
        ):
            raise BoxValidationError(t('Agent workspaces require a matching Box Runtime and storage provider'))
        self.quota_mb = await box.assistant._quota(context)
        await reserve_agent_directory(box, context, self.name, self.backend)

    async def acquire(self, box, context, query, spec):
        """Serialize acquire, timeout recovery and release, including late RPC replies."""
        from ..agent.runner.run_context import run_context

        state = run_context(query)
        scope = BoxScope.for_run(context, query, None)
        async with self.lock:
            if self.closed or state.closing or run_context(query) is not state:
                raise BoxValidationError(t('The Box turn has ended'))
            if self.receipt is None:
                await self._prepare(box, context)
            if self.closed or state.closing or run_context(query) is not state:
                raise BoxValidationError(t('The Box turn has ended'))
            spec = {
                **spec,
                'session_id': self.name,
                'durable_workspace': self.name,
                'durable_turn_id': self.id,
                'workspace_quota_mb': self.quota_mb,
            }
            # A concurrent acquisition may have completed while this one
            # waited for the turn lock. Only timeout recovery can replace it.
            if self.receipt is not None and 'recover_from_generation' not in spec:
                spec['expected_session_generation'] = self.receipt.generation
            task = asyncio.create_task(
                box.create_session(
                    context,
                    spec,
                    selected_backend=self.backend,
                    selected_e2b_config=state.box.e2b_config,
                    selected_limits=state.box.limits,
                    query=query,
                )
            )
            # The RPC may already have claimed this directory. Save its generation
            # before propagating cancellation so finalization can release the hold.
            cancellation = None
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError as exc:
                    cancellation = exc
                except Exception:
                    break
            if cancellation and (task.cancelled() or task.exception()):
                raise cancellation
            result = task.result()
            session_id, generation = result.get('session_id'), result.get('session_generation')
            if (
                result.get('durable_turn_tracked') is not True
                or result.get('durable_workspace') != self.name
                or not session_id
                or not generation
                or result.get('backend_name') != self.backend
            ):
                raise BoxValidationError(t('Box Runtime did not confirm the Agent workspace turn'))
            self.receipt = SessionHandle.from_session(scope, result)
            if self.closed:
                # A run can end while its initial acquisition is still in flight.
                await self._release(box.client)
            if cancellation:
                raise cancellation
            if self.closed or state.closing or run_context(query) is not state:
                raise BoxValidationError(t('The Box turn has ended'))
            return result

    async def _release(self, client):
        if self.receipt:
            await client.finish_durable_turn(self.receipt.session_id, self.receipt.generation, self.id, self.context)
            self.receipt = None

    async def finish(self, client):
        self.closed = True
        async with self.lock:
            await self._release(client)
