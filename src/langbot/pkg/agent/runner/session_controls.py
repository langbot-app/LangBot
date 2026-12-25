"""Host admission and persistence for optional private Runner session operations."""

from __future__ import annotations

import asyncio
import contextlib
import json

from ...i18n import t
from ...persistence.replica_coordination import (
    LEASE_KIND_SESSION_TURN,
    ReplicaLeaseBusyError,
    build_session_lease_key,
)
from .persistent_state_store import get_persistent_state_store
from .state_scope import get_binding_identity


def is_setting(name: str) -> bool:
    # Published SDKs predating the opt-in extension can still run ordinary commands.
    from langbot_plugin.api.entities.builtin.runner.session_controls import SESSION_SETTING_KEYS

    return name in SESSION_SETTING_KEYS


def declaration(descriptor, config):
    """Only opted-in bindings use exclusive admission. The plugin rechecks access."""
    manifest = getattr(descriptor, 'raw_manifest', None)
    if not isinstance(manifest, dict):
        return None
    controls = (manifest.get('metadata') or {}).get('session_controls')
    if isinstance(controls, dict) and controls.get('commands') and _owners(controls, config):
        return controls
    return None


def _owners(controls, config):
    owners = config.get(controls.get('owners_config'))
    if isinstance(owners, str):
        try:
            owners = json.loads(owners)
        except ValueError:
            return {}
    return owners if isinstance(owners, dict) else {}


def authorized(controls, config, bot_id, sender):
    return bool(bot_id and sender and _owners(controls, config).get(bot_id) == sender)


def scope(event, binding):
    # A query can be waiting for its first conversation UUID when a follow-up
    # arrives. Use the stable Host session for admission, never a vendor ID.
    identity = event.legacy_identity
    chat = (identity.session_id if identity else None) or event.conversation_id
    return (event.workspace_id, event.bot_id, get_binding_identity(binding), binding.runner_id, chat, event.thread_id)


def busy_text():
    return t('A session task is running. This message was not applied. Please retry when it finishes.')


class SessionBusy(Exception):
    pass


class SessionAdmission:
    """One ordinary turn or control operation per chat on a dedicated host."""

    def __init__(self):
        self.active = set()

    @contextlib.contextmanager
    def reserve(self, event, binding):
        key = scope(event, binding)
        if key in self.active:
            raise SessionBusy
        self.active.add(key)
        try:
            yield
        finally:
            self.active.remove(key)


async def session_operation(orchestrator, context, event, binding, descriptor, operation, argument=''):
    """Invoke only the typed session handler. It has no agent tools or separate state namespace."""
    from langbot_plugin.api.entities.builtin.runner.session_controls import SessionRequest

    controls = declaration(descriptor, binding.runner_config)
    if (
        not controls
        or descriptor.id != binding.runner_id
        or event.workspace_id != context.workspace_uuid
        or not event.conversation_id
        or not event.actor
        or event.actor.actor_type != 'user'
        or event.event_type != 'message.received'
        or event.input.attachments
        or not (
            (
                event.source == 'host_adapter'
                and event.legacy_identity
                and event.legacy_identity.session_id == f'person_{event.actor.actor_id}'
            )
            or (event.source == 'platform' and event.conversation_id == f'person_{event.actor.actor_id}')
        )
        or not authorized(controls, binding.runner_config, event.bot_id, event.actor.actor_id)
        or (operation != 'describe' and operation not in controls['commands'])
        or not binding.state_policy.enable_state
        or 'conversation' not in binding.state_policy.state_scopes
    ):
        raise ValueError('Invalid session control scope')
    request = SessionRequest(operation=operation, argument=argument)
    coordinator = getattr(orchestrator.ap, 'replica_coordinator', None)
    with orchestrator.session_admission.reserve(event, binding):
        if coordinator is not None and coordinator.enabled:
            scope_tuple = scope(event, binding)
            lease_key = build_session_lease_key(
                str(scope_tuple[0] or ''),
                str(scope_tuple[1] or ''),
                str(scope_tuple[4] or ''),
                str(scope_tuple[5] or '') or None,
            )
            try:
                async with coordinator.hold_lease(
                    LEASE_KIND_SESSION_TURN,
                    lease_key,
                    fail_fast=True,
                ):
                    return await _run_session_operation_body(
                        orchestrator, context, event, binding, descriptor, operation, argument, invoke_request=request
                    )
            except ReplicaLeaseBusyError as exc:
                raise SessionBusy from exc
        return await _run_session_operation_body(
            orchestrator, context, event, binding, descriptor, operation, argument, invoke_request=request
        )


async def _run_session_operation_body(
    orchestrator, context, event, binding, descriptor, operation, argument, *, invoke_request
):
    from langbot_plugin.api.entities.builtin.runner.session_controls import SessionReply, SessionRequest

    controls = declaration(descriptor, binding.runner_config)
    request = invoke_request

    async def invoke(command):
        payload = await orchestrator.context_builder.build_context_from_event(
            execution_context=context, event=event, binding=binding, descriptor=descriptor, resources={}
        )
        payload['session_control'] = command.model_dump(mode='json')
        payload['context']['available_apis'] = {}
        payload['input'] = {'text': '', 'contents': [], 'attachments': []}
        payload['state'] = {'conversation': payload['state']['conversation']}
        async with (
            asyncio.timeout(30),
            contextlib.aclosing(orchestrator.invoker.invoke(descriptor, payload)) as stream,
        ):
            result = await anext(stream, None)
            if not result or result.get('type') != 'run.completed' or result.get('run_id') != payload['run_id']:
                raise ValueError('Runner session operation failed')
            return SessionReply.model_validate(result['data']['session_control'])

    if is_setting(operation):
        capabilities = await invoke(SessionRequest(operation='describe'))
        setting = capabilities.settings.get(operation)
        if not setting:
            return SessionReply(text=t('This processor does not support this command'))
        if setting.scope != 'session' or not setting.writable:
            label = t('Account setting (read-only)') if setting.scope == 'account' else t('Session setting (read-only)')
            return SessionReply(text=f'{label} · {operation} = {setting.current or "?"}')
        if argument and argument not in setting.allowed:
            return SessionReply(text=t('Allowed values') + ' · ' + ', '.join(setting.allowed))
    reply = await invoke(request)
    if operation == 'describe':
        reply.settings = {name: item for name, item in reply.settings.items() if name in controls['commands']}
    if reply.changes:
        if operation not in ('sessions', 'resume', 'back', 'new'):
            raise ValueError('Unexpected selection update')
        store = get_persistent_state_store(orchestrator.ap.persistence_mgr.get_db_engine())
        success, error = await store.apply_patch_from_event(event, binding, descriptor, 'conversation', reply.changes)
        if not success:
            raise ValueError(error)
    return reply


async def reply_busy(query):
    from langbot_plugin.api.entities.builtin.platform import message

    if query is None or not getattr(query, '_message_policy', None):
        raise SessionBusy(busy_text())
    chain = message.MessageChain([message.Plain(text=busy_text())])
    await query._message_policy.send_command_reply(query, chain, handled_by='runner:busy')
