"""Browser progress stays separate from reply content and history."""

import asyncio
from datetime import datetime
import uuid

from langbot_plugin.api.entities.builtin.platform import entities, events, message
from ....core import entities as core_entities
from .media import inline_upload
from ...sources.websocket_adapter import (
    WebSocketAdapter as WebSocketTransport,
    WebSocketMessage,
    WebSocketReplyContext,
    _current_pipeline_uuid,
)
from ...sources.websocket_manager import ws_connection_manager


class WebSocketAdapter(WebSocketTransport):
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

    async def handle_websocket_message(self, connection, message_data, owner_bot=None, *, document_uploads=None):
        pipeline_uuid = connection.pipeline_uuid
        session_type = connection.session_type
        conversation_key = self._conversation_key(pipeline_uuid, connection.session_id)

        # Isolate streaming and reply routing per turn. History and capacity remain shared.
        turn = self.model_copy(update={'stream_enabled': message_data.get('stream', True)})

        use_session = self.websocket_group_session if session_type == 'group' else self.websocket_person_session

        message_chain_obj = message_data.get('message', [])

        await self._process_image_components(connection, message_chain_obj)

        message_chain = message.MessageChain.model_validate(message_chain_obj)

        if document_uploads is not None:
            if len(message_chain) != len(message_chain_obj):
                raise ValueError('Invalid dashboard message')
            for index, upload in document_uploads.uploads.items():
                upload.require_scope(connection)
                component = message_chain[index]
                if not isinstance(component, message.File):
                    raise ValueError('Invalid dashboard document')
                object.__setattr__(component, '_dashboard_upload', upload)

        message_id = use_session.next_message_id(conversation_key)

        user_message = WebSocketMessage(
            id=message_id,
            role='user',
            content=str(message_chain),
            message_chain=self._history_message_chain(message_chain_obj),
            timestamp=datetime.now().isoformat(),
            connection_id=connection.connection_id,
            is_final=True,
        )

        async def record_message():
            use_session.append_message(conversation_key, user_message)

            await ws_connection_manager.broadcast_to_pipeline(
                pipeline_uuid,
                {
                    'type': 'user_message',
                    'session_type': session_type,
                    'data': user_message.model_dump(),
                },
                scope=connection.scope,
                session_type=session_type,
                session_id=connection.session_id,
            )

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

        target = owner_bot.adapter if owner_bot else self
        listener = (target.listeners or self.listeners).get(type(event))
        if document_uploads is None:
            await record_message()
        if owner_bot:
            target.set_ws_adapter(self)
        listener_tasks = self.inbound_listener_tasks
        listener_tasks.difference_update([task for task in listener_tasks if task.done()])
        if listener is None or len(listener_tasks) >= 100:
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
                await record_message()
            callback_adapter = turn
            if owner_bot:
                callback_adapter = target.model_copy()
                callback_adapter.set_ws_adapter(turn)
                object.__setattr__(event, '_embed_origin', (owner_bot.bot_entity.uuid, event.message_chain.message_id))
            token = _current_pipeline_uuid.set(pipeline_uuid)
            try:
                await listener(event, callback_adapter)
            finally:
                _current_pipeline_uuid.reset(token)

        listener_coro = run_listener()
        task_manager = getattr(self.ap, 'task_mgr', None)
        if task_manager is None or not isinstance(getattr(task_manager, 'tasks', None), list):
            listener_task = asyncio.create_task(listener_coro)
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
        listener_tasks.add(listener_task)
        listener_task.add_done_callback(self._listener_task_done)

    def feedback_target(self, pipeline_uuid, session_type, session_id, message_id):
        session = self.websocket_group_session if session_type == 'group' else self.websocket_person_session
        key = self._conversation_key(pipeline_uuid, session_id)
        for item in reversed(session.message_lists.get(key, ())):
            if item.role == 'assistant' and str(item.id) == str(message_id):
                return item
        return None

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
