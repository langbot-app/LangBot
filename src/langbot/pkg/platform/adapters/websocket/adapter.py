"""Browser progress stays separate from reply content and history."""

import asyncio
import logging
from datetime import datetime
import uuid

from langbot_plugin.api.entities.builtin.platform import entities, events, message
from ....core import entities as core_entities
from ....core.task_boundary import create_detached_task
from .debug_reply import DebugFailedReply, DebugToolOutcome
from .media import DashboardDocuments, inline_upload
from ...sources.websocket_adapter import (
    WebSocketAdapter as WebSocketTransport,
    WebSocketMessage,
    WebSocketReplyContext,
    _current_pipeline_uuid,
)
from ...sources.websocket_manager import is_valid_session_id, ws_connection_manager


class WebSocketAdapter(WebSocketTransport):
    @staticmethod
    def _parse_embed_target(target_id: str) -> tuple[str, str] | None:
        """Parse internal dialog addresses, not client-supplied HTTP session IDs."""
        if not isinstance(target_id, str):
            return None
        for prefix in ('websocket_', 'websocketgroup_'):
            if target_id.startswith(prefix):
                pipeline, sep, dialog = target_id[len(prefix) :].partition(':')
                if not (pipeline and sep) or any(c.isspace() for c in pipeline) or ':' in dialog:
                    return None
                if is_valid_session_id(dialog):
                    return pipeline, dialog
                if dialog.startswith('debug-'):
                    try:
                        identifier = uuid.UUID(dialog.removeprefix('debug-'))
                    except ValueError:
                        return None
                    if identifier.version == 5 and dialog == f'debug-{identifier}':
                        return pipeline, dialog
        return None

    async def send_message(self, target_type: str, target_id: str, message: message.MessageChain) -> dict:
        """Resolve the address before the transport allocates a message id or history."""
        if (
            target_type not in ('person', 'group')
            or not isinstance(target_id, str)
            or not target_id.strip()
            or target_id.strip() != target_id
        ):
            raise ValueError('Invalid WebSocket delivery target')
        session = self.websocket_group_session if target_type == 'group' else self.websocket_person_session
        if target_id.startswith(('websocket_', 'websocketgroup_')):
            prefix = 'websocketgroup_' if target_type == 'group' else 'websocket_'
            if not target_id.startswith(prefix):
                raise ValueError('WebSocket target type does not match its launcher')
            if ':' in target_id:
                destination = self._parse_embed_target(target_id)
                if destination is None:
                    raise ValueError('Invalid WebSocket dialog address')
                pipeline, dialog = destination
                if (
                    dialog.startswith('debug-')
                    and self._conversation_key(pipeline, dialog) not in session.message_lists
                ):
                    # Debug IDs are server-issued: only an admitted dialog, never just a
                    # string resembling one, may create its first outgoing history entry.
                    peers = await ws_connection_manager.get_connections_by_pipeline(pipeline, scope=self._scope())
                    if not any(c.is_active and c.session_type == target_type and c.session_id == dialog for c in peers):
                        raise ValueError('Unknown WebSocket debug dialog')
            else:
                alias = target_id.removeprefix(prefix)
                connection = await ws_connection_manager.get_connection(alias, scope=self._scope())
                if connection is None:
                    # Legacy unqualified session aliases are only meaningful when
                    # every matching tab belongs to the same conversation.
                    peers = await ws_connection_manager.get_connections_by_session_type(
                        target_type, scope=self._scope()
                    )
                    matches = [c for c in peers if c.is_active and c.session_id == alias]
                    if len({c.pipeline_uuid for c in matches}) != 1:
                        raise ValueError('Unresolved WebSocket launcher')
                    connection = matches[0]
                if not connection.is_active or connection.session_type != target_type:
                    raise ValueError('Unresolved WebSocket launcher')
                # Freeze the resolved address before handing off: if a transient
                # socket disconnects, its launcher must not become a pipeline.
                target_id = connection.pipeline_uuid
                if connection.session_id is not None:
                    target_id = f'{prefix}{target_id}:{connection.session_id}'
        elif ':' in target_id:
            raise ValueError('Invalid WebSocket pipeline address')
        elif target_id not in session.message_lists:
            peers = await ws_connection_manager.get_connections_by_pipeline(target_id, scope=self._scope())
            if not any(c.is_active and c.session_type == target_type and c.session_id is None for c in peers):
                raise ValueError('Unknown WebSocket pipeline destination')
        return await super().send_message(target_type, target_id, message)

    async def _get_message_context(self, message_source) -> tuple[str, str | None]:
        # Prefer the route captured at ingress, even after a socket disconnects.
        context = getattr(message_source, '_websocket_reply_context', None)
        if isinstance(context, WebSocketReplyContext):
            if context.scope != self._scope():
                raise ValueError('WebSocket reply context does not match this adapter scope')
            return context.pipeline_uuid, context.session_id
        return await super()._get_message_context(message_source)

    async def _process_image_components(
        self,
        connection,
        message_chain_obj: list,
    ):
        """Resolve legacy upload_image keys. Keep image references for history."""
        attachments = {}
        for part in message_chain_obj:
            if part.get('path') and part.get('type') in ('Image', 'Voice', 'File'):
                attachments.setdefault(part['path'], []).append(part)
        if not attachments:
            return
        storage = self.ap.storage_mgr
        context = connection.execution_context
        prefix = storage.scoped_prefix(context, owner_type='upload_image')
        for key, parts in attachments.items():
            if not key.startswith(prefix) or not storage.is_scoped_object_key(key, expected_owner_type='upload_image'):
                await self.logger.warning('Rejected attachment outside the WebSocket connection scope')
                raise ValueError('Attachment key does not belong to this WebSocket connection')
            try:
                await inline_upload(storage, context, key, parts, owner_type='upload_image')
                if all(part['type'] != 'Image' for part in parts):
                    await storage.delete_scoped_object_key(context, key, expected_owner_type='upload_image')
            except Exception:
                await self.logger.error('Failed to load a WebSocket attachment')
                raise

    @staticmethod
    def _inbound_event(connection, message_chain):
        pipeline_uuid = connection.pipeline_uuid
        session_type = connection.session_type
        # History numbers restart in each dialog. Monitoring keys must not.
        message_chain.insert(0, message.Source(id=uuid.uuid4().hex, time=datetime.now().timestamp()))

        launcher_id = f'{pipeline_uuid}:{connection.session_id}' if connection.session_id else connection.connection_id
        if session_type == 'person':
            sender = entities.Friend(id=f'websocket_{launcher_id}', nickname='User', remark='User')
            event = events.FriendMessage(sender=sender, message_chain=message_chain, time=datetime.now().timestamp())
        else:
            group = entities.Group(
                id=f'websocketgroup_{launcher_id}' if connection.session_id else 'websocketgroup',
                name='Group',
                permission=entities.Permission.Member,
            )
            sender = entities.GroupMember(
                id=f'websocket_{launcher_id}',
                member_name='User',
                group=group,
                permission=entities.Permission.Member,
            )
            event = events.GroupMessage(sender=sender, message_chain=message_chain, time=datetime.now().timestamp())

        # Embedded widgets lack a dashboard principal; legacy sockets without a
        # tab-scoped dialog do not get diagnostic metadata either.
        if connection.trigger_principal is not None and connection.session_id:
            object.__setattr__(event, '_runner_result_observer', DebugToolOutcome())
        object.__setattr__(
            event,
            '_websocket_reply_context',
            WebSocketReplyContext(
                scope=connection.scope,
                pipeline_uuid=pipeline_uuid,
                session_id=connection.session_id,
            ),
        )
        object.__setattr__(event, '_langbot_pipeline_uuid', pipeline_uuid)
        return event

    async def _record_message(self, connection, chain, parts):
        kind = connection.session_type
        session = self.websocket_group_session if kind == 'group' else self.websocket_person_session
        key = self._conversation_key(connection.pipeline_uuid, connection.session_id)
        # Allocate only when publishing. A reset or another sender may have
        # advanced the dialog while the document transaction was in flight.
        item = WebSocketMessage(
            id=session.next_message_id(key),
            role='user',
            content=str(chain),
            message_chain=self._history_message_chain(parts),
            timestamp=datetime.now().isoformat(),
            connection_id=connection.connection_id,
            is_final=True,
        )
        session.append_message(key, item)
        await ws_connection_manager.broadcast_to_pipeline(
            connection.pipeline_uuid,
            {'type': 'user_message', 'session_type': kind, 'data': item.model_dump()},
            scope=connection.scope,
            session_type=kind,
            session_id=connection.session_id,
        )

    def _start_listener(self, connection, listener_coro):
        task_manager = getattr(self.ap, 'task_mgr', None)
        if not callable(getattr(type(task_manager), 'create_task', None)):
            listener_task = create_detached_task(listener_coro, workspace_uuid=connection.workspace_uuid)
        else:
            listener_task = task_manager.create_task(
                listener_coro,
                kind='websocket-message',
                name=f'websocket-message-{connection.connection_id}',
                scopes=[
                    core_entities.LifecycleControlScope.APPLICATION,
                    core_entities.LifecycleControlScope.PLATFORM,
                ],
                instance_uuid=connection.instance_uuid,
                workspace_uuid=connection.workspace_uuid,
                placement_generation=connection.placement_generation,
            ).task
        self.inbound_listener_tasks.add(listener_task)
        listener_task.add_done_callback(self._listener_task_done)
        return listener_task

    async def handle_websocket_message(
        self, connection, message_data, owner_bot=None, *, document_uploads: DashboardDocuments | None = None
    ):
        parts = message_data.get('message', [])
        await self._process_image_components(connection, parts)
        chain = message.MessageChain.model_validate(parts)
        if document_uploads is not None:
            document_uploads.attach(connection, chain, len(parts))
        event = self._inbound_event(connection, chain)

        # Stream and reply routing belong to this turn. Capacity and history
        # belong to the shared adapter, including embedded page bots.
        turn = self.model_copy(update={'stream_enabled': message_data.get('stream', True)})
        target = owner_bot.adapter if owner_bot else self
        listener = (target.listeners or self.listeners).get(type(event))
        if document_uploads is None:
            await self._record_message(connection, chain, parts)
        if owner_bot:
            target.set_ws_adapter(self)
        tasks = self.inbound_listener_tasks
        tasks.difference_update([task for task in tasks if task.done()])
        if listener is None or len(tasks) >= 100:
            reason = (
                'No WebSocket inbound listener' if listener is None else 'WebSocket inbound listener capacity reached'
            )
            if document_uploads is not None:
                raise RuntimeError(reason)
            if listener is not None:
                await self.logger.warning(f'{reason}; dropping message')
            return

        async def run_listener():
            if document_uploads is not None:
                if not await asyncio.shield(document_uploads.accepted):
                    return
                try:
                    await self._record_message(connection, chain, parts)
                except Exception as exc:
                    # The original key is gone. An optional browser update
                    # must not prevent delivery of the accepted message.
                    logging.getLogger(__name__).warning('Dashboard history update failed (%s)', type(exc).__name__)
            callback_adapter = turn
            if owner_bot:
                callback_adapter = target.model_copy()
                callback_adapter.set_ws_adapter(turn)
                object.__setattr__(event, '_embed_origin', (owner_bot.bot_entity.uuid, event.message_chain.message_id))
            token = _current_pipeline_uuid.set(connection.pipeline_uuid)
            try:
                await listener(event, callback_adapter)
            finally:
                _current_pipeline_uuid.reset(token)

        task = self._start_listener(connection, run_listener())
        if document_uploads is not None:
            document_uploads.listener = task

    def feedback_target(self, pipeline_uuid, session_type, session_id, message_id):
        session = self.websocket_group_session if session_type == 'group' else self.websocket_person_session
        key = self._conversation_key(pipeline_uuid, session_id)
        for item in reversed(session.message_lists.get(key, ())):
            if item.role == 'assistant' and str(item.id) == str(message_id):
                return item
        return None

    async def reply_message(self, message_source, message, quote_origin=False, *, error=None):
        if not DebugToolOutcome.failed_for(message_source):
            return await super().reply_message(message_source, message, quote_origin, error=error)
        return await self._publish_failed_tool_reply(message_source, message, error=error)

    async def reply_message_chunk(self, message_source, bot_message, message, quote_origin=False, is_final=False):
        if not DebugToolOutcome.failed_for(message_source):
            return await super().reply_message_chunk(message_source, bot_message, message, quote_origin, is_final)
        return await self._publish_failed_tool_reply(
            message_source,
            message,
            response_id=str(getattr(bot_message, 'resp_message_id', '') or ''),
            final=is_final and bot_message.tool_calls is None,
        )

    async def _publish_failed_tool_reply(self, source, chain, *, response_id='', final=True, error=None):
        pipeline, dialog = await self._get_message_context(source)
        kind = 'group' if isinstance(source, events.GroupMessage) else 'person'
        session = self.websocket_group_session if kind == 'group' else self.websocket_person_session
        key = self._conversation_key(pipeline, dialog)
        # Reuse the existing turn entry even when the first chunks arrived before the failed call.
        history = session.get_message_list(key)
        index = session.get_stream_message_indexes(key).get(response_id) if response_id else None
        previous = history[index] if index is not None and 0 <= index < len(history) else None
        item = DebugFailedReply(
            id=previous.id if previous is not None else session.next_message_id(key),
            timestamp=previous.timestamp if previous is not None else datetime.now().isoformat(),
            role='assistant',
            content=str(chain),
            message_chain=[part.__dict__ for part in chain],
            is_final=final,
            error=error,
        )
        if previous is not None:
            history[index] = item
        else:
            session.append_message(key, item)
            if response_id:
                session.get_stream_message_indexes(key)[response_id] = len(session.message_lists[key]) - 1
        data = item.model_dump()
        await ws_connection_manager.broadcast_to_pipeline(
            pipeline,
            {'type': 'response', 'session_type': kind, 'data': data},
            scope=self._scope(),
            session_type=kind,
            session_id=dialog,
        )
        return data

    async def reply_progress(self, message_source, message, quote_origin=False):
        pipeline_uuid, session_id = await self._get_message_context(message_source)
        session_type = 'group' if isinstance(message_source, events.GroupMessage) else 'person'
        payload = {
            'type': 'activity',
            'session_type': session_type,
            'data': {
                'content': str(message)[:2000],
                'timestamp': datetime.now().isoformat(),
                'is_final': False,
            },
        }
        connections = await ws_connection_manager.get_connections_by_pipeline(pipeline_uuid, scope=self._scope())
        for connection in connections:
            if (
                connection.is_active
                and connection.session_type == session_type
                and connection.session_id == session_id
                and not connection.send_queue.full()
            ):
                # No await between capacity check and enqueue: optional progress must
                # never evict an answer from a slow browser's queue.
                connection.send_queue.put_nowait(payload)
        return payload
