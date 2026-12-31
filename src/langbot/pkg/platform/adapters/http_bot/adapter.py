"""Unified HTTP adapter with progress isolated from final reply transport.

Reuse the frozen transport's signing, callback retries and reset logic.
The wire format and saved http_bot configurations remain compatible by default.
"""

from datetime import datetime

import pydantic
import quart
from langbot_plugin.api.definition.abstract.platform.adapter import AbstractPlatformAdapter
from langbot_plugin.api.entities.builtin.platform import events

from ....persistence.replica_coordination import (
    LEASE_KIND_SESSION_SYNC,
    ReplicaLeaseBusyError,
    build_session_lease_key,
)
from ...sources.http_bot import _IDEMPOTENCY_TTL
from ...sources.http_bot import HttpBotAdapter as HttpTransport
from ...sources.http_bot_signing import HEADER_IDEMPOTENCY
from .event_converter import received


class HttpBotAdapter(HttpTransport, AbstractPlatformAdapter):
    _sync_targets: dict[str, tuple[str, str]] = pydantic.PrivateAttr(default_factory=dict)
    _activities: dict[tuple[str, str], list[dict]] = pydantic.PrivateAttr(default_factory=dict)
    _workspace_uuid: str = pydantic.PrivateAttr(default='')

    _event_listeners: dict = pydantic.PrivateAttr(default_factory=dict)

    def set_workspace_uuid(self, workspace_uuid: str) -> None:
        """Bind the owning Workspace UUID for cross-replica coordination keys."""
        self._workspace_uuid = str(workspace_uuid or '')

    def _replica_coordinator(self):
        return getattr(self.ap, 'replica_coordinator', None)

    def _idempotency_namespace(self) -> str:
        workspace = self._workspace_uuid
        if not workspace and self.ap is not None:
            workspace_service = getattr(self.ap, 'workspace_service', None)
            if workspace_service is not None:
                workspace = str(getattr(workspace_service, 'instance_uuid', '') or '')
        return f'http_bot:{workspace}:{self.bot_uuid}'

    async def _reserve_idempotency_key_async(self, key: str) -> str:
        local_result = self._reserve_idempotency_key(key)
        if local_result != 'accepted':
            return local_result
        coordinator = self._replica_coordinator()
        if coordinator is None or not coordinator.enabled:
            return 'accepted'
        claimed = await coordinator.claim_idempotency_key(
            self._idempotency_namespace(),
            key,
            ttl_seconds=_IDEMPOTENCY_TTL,
        )
        if not claimed:
            self.idempotency_cache.pop(key, None)
            return 'duplicate'
        return 'accepted'

    async def _release_idempotency_key_async(self, key: str) -> None:
        self.idempotency_cache.pop(key, None)
        coordinator = self._replica_coordinator()
        if coordinator is None or not coordinator.enabled:
            return
        try:
            await coordinator.release_idempotency_key(self._idempotency_namespace(), key)
        except Exception:
            pass

    def register_listener(self, event_type, func):
        self._event_listeners[event_type] = func
        self._bind_dispatcher()

    def unregister_listener(self, event_type, func):
        if self._event_listeners.get(event_type) == func:
            self._event_listeners.pop(event_type)
        self._bind_dispatcher()

    def _bind_dispatcher(self):
        # The transport looks up exact message types; Core subscribes to EBAEvent.
        if any(issubclass(events.MessageReceivedEvent, kind) for kind in self._event_listeners):
            self.listeners[events.MessageReceivedEvent] = self._dispatch_event
        else:
            self.listeners.pop(events.MessageReceivedEvent, None)

    async def _dispatch_event(self, event, adapter):
        for kind in type(event).__mro__:
            callback = self._event_listeners.get(kind)
            if callback is not None:
                await callback(event, adapter)
                return

    def get_supported_events(self):
        return ['message.received']

    async def _handle_inbound(self, request, sync: bool):
        data, error = await self._read_and_verify(request)
        if error is not None:
            return error
        if 'session_id' not in data or 'message' not in data:
            return self._err('bad_request', 'session_id and message are required')

        try:
            event, session_id, _, message_id = self._build_event(data)
        except Exception as exc:
            return self._err('bad_request', f'failed to parse message: {exc}')
        listener = self.listeners.get(type(event))
        if listener is None:
            return self._err('internal', 'no listener registered for event type')

        key = request.headers.get(HEADER_IDEMPOTENCY)
        if key:
            reservation = await self._reserve_idempotency_key_async(key)
            if reservation == 'duplicate':
                return self._err('duplicate', 'idempotency key already accepted')
            if reservation == 'overloaded':
                return self._err('overloaded', 'idempotency capacity reached; retry later')

        if sync:
            response, status = await self._run_sync(event, listener, session_id, message_id)
            if key and status in (409, 503):
                # Both responses are issued before a listener starts.
                await self._release_idempotency_key_async(key)
            return response, status
        if self._start_inbound_task(listener(event, self)) is None:
            if key:
                await self._release_idempotency_key_async(key)
            return self._err('overloaded', 'too many inbound messages are already being processed')
        return quart.jsonify(
            code=0,
            msg='accepted',
            data={'session_id': session_id, 'accepted_message_id': message_id, 'aggregating': True},
        ), 202

    def _build_event(self, data):
        legacy, session_id, session_type, message_id = super()._build_event(data)
        event = received(
            legacy,
            session_id,
            message_id,
            self.bot_uuid,
            activity_events=data.get('activity_events') is True,
        )
        # The legacy projection keeps this trusted metadata even when a filter
        # replaces the message chain and removes its Source component.
        event.source_platform_object['http_bot_message_id'] = message_id
        return event, session_id, session_type, message_id

    @staticmethod
    def _extract_reply_to(message_source):
        source = getattr(message_source, 'source_platform_object', None)
        if isinstance(source, dict) and source.get('http_bot_message_id'):
            return source['http_bot_message_id']
        return HttpTransport._extract_reply_to(message_source)

    async def _emit_reply(self, message_source, message, **kwargs):
        target = self._sync_targets.get(self._extract_session_id(message_source))
        if target and target[0] != self._extract_reply_to(message_source):
            # Share callback queues and sequence counters without exposing a
            # different turn's collector or mutating the live waiter registry.
            callback = self.model_copy(update={'sync_waiters': {}})
            return await HttpTransport._emit_reply(callback, message_source, message, **kwargs)
        return await super()._emit_reply(message_source, message, **kwargs)

    async def send_message(self, target_type, target_id, message):
        target = self._sync_targets.get(str(target_id))
        if target and target[1] != target_type:
            callback = self.model_copy(update={'sync_waiters': {}})
            return await HttpTransport.send_message(callback, target_type, target_id, message)
        return await super().send_message(target_type, target_id, message)

    @staticmethod
    def _extract_session_id(message_source):
        if isinstance(message_source, events.MessageReceivedEvent):
            return str(message_source.chat_id)
        return HttpTransport._extract_session_id(message_source)

    def get_launcher_id(self, event):
        return self._extract_session_id(event)

    @staticmethod
    def _wants_activity(event):
        source = event.source_platform_object
        return isinstance(source, dict) and source.get('activity_events') is True

    async def reply_progress(self, message_source, message, quote_origin=False):
        """An opt-in progress event never completes a turn or enters answer content."""
        if not self._wants_activity(message_source):
            return {'sent': False, 'reason': 'activity_not_requested'}
        session_id = self._extract_session_id(message_source)
        reply_to = self._extract_reply_to(message_source)
        payload = {
            'kind': 'activity',
            'session_id': session_id,
            'reply_to': reply_to,
            'is_final': False,
            'stream': False,
            'message': [{'type': 'Plain', 'text': str(message)[:2000]}],
            'timestamp': datetime.now().isoformat(),
        }
        key = (session_id, reply_to)
        if self._sync_targets.get(session_id, (None,))[0] == reply_to:
            # Bound diagnostic storage independently of final reply collection.
            items = self._activities.get(key)
            if items is not None and len(items) < 100:
                items.append(payload)
            return payload
        if self._outbound_state(session_id).queue.full():
            return {'sent': False, 'reason': 'progress_queue_full'}
        payload['sequence'] = self._next_sequence(session_id, is_final=False)
        await self._enqueue_callback(session_id, payload)
        return payload

    async def _run_sync(self, event, listener, session_id, message_id):
        if session_id in self.sync_waiters:
            return self._err('duplicate', 'a sync request is already in flight for this session')
        coordinator = self._replica_coordinator()
        if coordinator is not None and coordinator.enabled:
            sync_key = build_session_lease_key(
                self._workspace_uuid,
                self.bot_uuid,
                str(session_id),
            )
            try:
                async with coordinator.hold_lease(
                    LEASE_KIND_SESSION_SYNC,
                    sync_key,
                    fail_fast=True,
                    reentrant=False,
                ):
                    return await self._run_sync_local(event, listener, session_id, message_id)
            except ReplicaLeaseBusyError:
                return self._err('duplicate', 'a sync request is already in flight for this session')
        return await self._run_sync_local(event, listener, session_id, message_id)

    async def _run_sync_local(self, event, listener, session_id, message_id):
        group = isinstance(event, events.GroupMessage) or getattr(event, 'chat_type', None) == 'group'
        self._sync_targets[session_id] = (message_id, 'group' if group else 'person')
        object.__setattr__(event, '_langbot_standalone_turn', True)
        activity = self._wants_activity(event)
        key = (session_id, message_id)
        if activity:
            self._activities[key] = []
        try:
            response, status = await super()._run_sync(event, listener, session_id, message_id)
            if activity and status == 200:
                body = await response.get_json()
                body['data']['activities'] = self._activities[key]
                response = quart.jsonify(body)
            return response, status
        finally:
            self._activities.pop(key, None)
            self._sync_targets.pop(session_id, None)
