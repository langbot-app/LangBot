"""Tenant-scoped execution inputs, outputs, related runs and conversation history."""

from __future__ import annotations

import datetime
import json
import re
from types import SimpleNamespace
from langbot_plugin.api.entities.builtin.platform.events import event_summary

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from ....entity.persistence.agent_run import AgentRun, AgentRunEvent, is_handoff_run, non_handoff_id
from ....entity.persistence.event_log import EventLog
from ....entity.persistence.transcript import Transcript
from ....entity.persistence.workflow import WorkflowExecution, WorkflowExecutionStep
from ....entity.persistence import monitoring as models
from ....persistence.dialect import json_text
from ....plugin.webhook_ingress import WEBHOOK_DELIVERY_EVENT_TYPE, WEBHOOK_DELIVERY_SOURCE
from .tenant import require_workspace_uuid


class ExecutionNotFound(ValueError):
    error_code = 'not_found'
    status_code = 404


def epoch(value):
    if value is None:
        return None
    return int(value.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)


def parsed(value, fallback=None):
    try:
        return json.loads(value) if value else fallback
    except (TypeError, ValueError):
        return fallback


def event_content(content, event_data):
    """Keep event-specific properties alongside the normalized message input."""
    if not isinstance(event_data, dict) or not event_data:
        return content
    # Keep the original event intact; text is the existing normalized input field.
    return {'text': event_summary(event_data), 'event': event_data, 'input': content}


def event_preview(payload, fallback='', event_type=''):
    """Never use serialized event metadata as a human-readable list preview."""
    if event_type.startswith('wecomcs.'):
        return ''
    if isinstance(payload, dict):
        if payload.get('type'):
            if str(payload['type']).startswith('wecomcs.'):
                return ''
            return event_summary(payload)[:1000]
        if isinstance(payload.get('text'), str):
            return payload['text'][:1000]
    if fallback and not isinstance(parsed(fallback), (dict, list)):
        return fallback[:1000]
    return ''


def _entity(value):
    if isinstance(value, dict):
        identity = value.get('id')
        name = value.get('nickname') or value.get('member_name') or value.get('name')
        return (str(identity) if identity not in (None, '') else None), (str(name) if name else None)
    if value not in (None, ''):
        return str(value), None
    return None, None


def chat_context(row, events=()):
    """Who sent the triggering event and in which chat, for display and routing.

    ``chat_id`` is exactly the value the bot routing ``chat_id`` condition
    matches, so the UI can offer it for copy/route creation.
    """
    from ....persistence.session_summary_contract import parse_group_member_id

    chat = {'type': None, 'id': None, 'name': None, 'sender_id': None, 'sender_name': None}
    for event in events:
        data = parsed(event.input_json, None)
        if not isinstance(data, dict):
            continue
        chat_type = data.get('chat_type')
        chat_type = getattr(chat_type, 'value', chat_type)
        group_id, group_name = _entity(data.get('group'))
        sender_id, sender_name = _entity(data.get('sender') or data.get('user'))
        if chat_type in ('group', 'private', 'person') or group_id:
            chat.update(
                type='group' if chat_type == 'group' or (group_id and chat_type is None) else 'person',
                id=str(data.get('chat_id') or group_id or sender_id or '') or None,
                name=group_name if chat_type == 'group' or group_id else None,
                sender_id=sender_id or event.actor_id,
                sender_name=sender_name or event.actor_name,
            )
            break
    scope = row.get('session_id') or row.get('conversation_id') or ''
    if not chat['id'] and scope:
        member = parse_group_member_id(scope)
        if member:
            chat.update(type='group', id=member[0], sender_id=chat['sender_id'] or member[1])
        else:
            kind, _, identity = scope.partition('_')
            if kind in ('group', 'person') and identity and '#' not in identity:
                chat.update(type=kind, id=identity)
    if not chat['sender_id']:
        chat['sender_id'] = row.get('user_id')
    if not chat['sender_name']:
        chat['sender_name'] = row.get('user_name')
    return chat if chat['id'] or chat['sender_id'] else None


def event_item(row):
    metadata = parsed(row.metadata_json, {})
    return {
        'id': row.event_id,
        'event_type': row.event_type,
        'source': row.source,
        'timestamp_ms': epoch(row.event_time or row.created_at),
        'actor_id': row.actor_id,
        'actor_name': row.actor_name,
        'conversation_id': row.conversation_id,
        'thread_id': row.thread_id,
        'content': event_content(parsed(row.input_json, None) or row.input_summary, metadata.get('input_event')),
        'metadata': metadata,
    }


def message_item(row):
    return {
        'id': row.id,
        'role': row.role or 'user',
        'timestamp_ms': epoch(row.timestamp),
        'content': parsed(row.message_content, None) or row.message_content,
        'actor_id': row.user_id,
        'actor_name': row.user_name,
        'status': row.status,
        'event_id': row.event_id,
        'run_id': row.run_id,
        'handled_by': getattr(row, 'handled_by', None),
        'origin': 'delivery' if row.role == 'assistant' else 'input',
        'delivery': parsed(row.variables, {}) if row.role == 'assistant' else None,
    }


def transcript_item(row):
    return {
        'id': row.transcript_id,
        'role': row.role,
        'timestamp_ms': epoch(row.created_at),
        'content': parsed(row.content_json, None) or row.content,
        'attachments': parsed(row.attachment_refs_json, []),
        'event_id': row.event_id,
        'run_id': row.run_id,
        'origin': 'generated' if row.role == 'assistant' else 'input',
    }


# Chat filter stages and the message policy item each one enforces.
_FILTER_STAGE_POLICY_ITEMS = {
    'BanSessionCheckStage': 'access-control',
    'GroupRespondRuleCheckStage': 'group-respond-rules',
    'PreContentFilterStage': 'content-filter',
    'PostContentFilterStage': 'content-filter',
    'RequireRateLimitOccupancy': 'rate-limit',
}


_DROP_REASON = re.compile(r'^(bot|route):[^ ]*: (?:trigger|safety|output)\.([a-z-]+)$')


def pipeline_handling(handled_by: str | None) -> dict:
    """Handling facts of a Chat query from its recorded owner."""
    handled_by = handled_by or ''
    if handled_by.startswith('filtered:'):
        return {
            'handling': 'policy',
            'policy_item': _FILTER_STAGE_POLICY_ITEMS.get(handled_by.removeprefix('filtered:')),
        }
    if handled_by.startswith('plugin:'):
        return {'handling': 'plugin'}
    return {'handling': 'ai'}


def event_handling(metadata: dict) -> dict:
    """Handling facts of an ingress event from its first (primary) route."""
    routes = [route for route in metadata.get('routes') or () if isinstance(route, dict)]
    route = routes[0] if routes else {}
    target = route.get('target_type')
    facts: dict = {}
    if route.get('failure_code') == 'message_policy' or metadata.get('policy_item'):
        # Rows written before structured fields only carry the drop reason,
        # ``<bot|route>:<id>: <section>.<item>``.
        legacy = _DROP_REASON.match(str(metadata.get('reason') or route.get('reason') or ''))
        facts = {
            'handling': 'policy',
            'policy_item': metadata.get('policy_item')
            or route.get('policy_item')
            or (legacy.group(2) if legacy else None),
            'policy_layer': metadata.get('policy_layer')
            or route.get('policy_layer')
            or (legacy.group(1) if legacy else None),
        }
    elif target in {'builtin_command', 'plugin_command'}:
        name = str(route.get('target_uuid') or '')
        facts = {
            'handling': 'command',
            'command_kind': 'builtin' if target == 'builtin_command' else 'plugin',
            'command_name': name.rsplit('/', 1)[-1] or None,
            'command_denied': route.get('status') == 'denied',
        }
    elif target in {'plugin', 'event_processor'}:
        facts = {'handling': 'plugin', 'hook': route.get('hook')}
    elif target in {'pipeline', 'agent', 'workflow'}:
        facts = {'handling': 'ai'}
    return facts


class ExecutionDetailsMixin:
    def _conversation_message_source(self, workspace, bot_ids):
        """Count and page identities without carrying historical payloads."""
        fields = ('id', 'workspace_uuid', 'timestamp', 'bot_id', 'session_id')
        return sa.union_all(
            *[
                query.with_only_columns(
                    *[query.selected_columns[field] for field in fields],
                    sa.literal(origin).label('_source'),
                )
                for origin, query in zip(('message', 'event'), self._conversation_message_queries(workspace, bot_ids))
            ]
        ).subquery()

    def _conversation_message_queries(self, workspace, bot_ids):
        """Combine delivered messages with ingress missing from the legacy ledger."""
        message = models.MonitoringMessage
        conversation = sa.func.coalesce(
            EventLog.conversation_id,
            sa.select(AgentRun.conversation_id)
            .where(
                AgentRun.workspace_id == workspace,
                AgentRun.bot_id == EventLog.bot_id,
                AgentRun.event_id == EventLog.event_id,
            )
            .order_by(AgentRun.id)
            .limit(1)
            .scalar_subquery(),
            sa.case(
                (
                    self._execution_json_text(EventLog.input_json, 'chat_type') == 'group',
                    sa.literal('group_') + self._execution_json_text(EventLog.input_json, 'chat_id'),
                ),
                (
                    self._execution_json_text(EventLog.input_json, 'chat_type') == 'private',
                    sa.literal('person_') + self._execution_json_text(EventLog.input_json, ('sender', 'id')),
                ),
            ),
        )
        group_id = sa.func.substr(conversation, 7)
        actor_id = sa.func.trim(EventLog.actor_id)
        monitoring_session = sa.case(
            (
                sa.and_(
                    conversation.like('group\\_%', escape='\\'),
                    ~conversation.like('%#%', escape='\\'),
                    EventLog.actor_id.is_not(None),
                    actor_id != '',
                ),
                sa.literal('groupmember_')
                .concat(sa.func.length(group_id))
                .concat('_')
                .concat(group_id)
                .concat('_')
                .concat(actor_id),
            ),
            else_=conversation,
        )
        values = {
            'id': EventLog.event_id,
            'workspace_uuid': EventLog.workspace_id,
            'timestamp': sa.func.coalesce(EventLog.event_time, EventLog.created_at),
            'bot_id': EventLog.bot_id,
            'bot_name': sa.func.coalesce(self._execution_json_text(EventLog.metadata_json, 'bot_name'), ''),
            'pipeline_id': sa.func.coalesce(
                self._execution_json_text(EventLog.metadata_json, ('routes', 0, 'target_uuid')), ''
            ),
            'pipeline_name': sa.func.coalesce(
                self._execution_json_text(EventLog.metadata_json, ('routes', 0, 'target_type')), ''
            ),
            'message_content': sa.func.coalesce(EventLog.input_json, EventLog.input_summary, ''),
            'session_id': monitoring_session,
            'status': sa.func.coalesce(self._execution_json_text(EventLog.metadata_json, 'status'), 'success'),
            'level': sa.literal('info'),
            'platform': self._execution_json_text(EventLog.metadata_json, 'platform'),
            'user_id': EventLog.actor_id,
            'user_name': EventLog.actor_name,
            'role': sa.literal('user'),
            'event_id': EventLog.event_id,
            'run_id': EventLog.run_id,
        }
        columns = list(message.__table__.columns)
        stored = sa.select(*columns).where(message.workspace_uuid == workspace, message.bot_id.in_(bot_ids))
        incoming = sa.select(
            *[values.get(column.name, sa.literal(None)).label(column.name) for column in columns]
        ).where(
            EventLog.workspace_id == workspace,
            EventLog.bot_id.in_(bot_ids),
            EventLog.source == 'platform',
            EventLog.event_type == 'message.received',
            conversation.is_not(None),
            conversation != '',
            ~sa.exists(
                sa.select(message.id).where(
                    message.workspace_uuid == workspace,
                    message.bot_id == EventLog.bot_id,
                    sa.func.coalesce(message.role, 'user') != 'assistant',
                    message.event_id == EventLog.event_id,
                )
            ),
            ~sa.exists(
                sa.select(message.id).where(
                    message.workspace_uuid == workspace,
                    message.bot_id == EventLog.bot_id,
                    sa.func.coalesce(message.role, 'user') != 'assistant',
                    message.id == EventLog.event_id,
                )
            ),
        )
        return stored, incoming

    async def _conversation_projection_page(self, workspace, statement, limit, offset):
        count = (
            await self._execution_query(
                workspace, sa.select(sa.func.count()).select_from(statement.order_by(None).subquery())
            )
        ).scalar_one()
        page = (await self._execution_query(workspace, statement.limit(limit).offset(offset))).mappings().all()
        if not page:
            return [], count

        # Fetch payloads only for identities selected by the bounded page.
        queries = self._conversation_message_queries(workspace, list({row['bot_id'] for row in page}))
        rows = {}
        for origin, query in zip(('message', 'event'), queries):
            keys = [(row['bot_id'], row['id']) for row in page if row['_source'] == origin]
            if not keys:
                continue
            selected = query.selected_columns
            result = await self._execution_query(
                workspace,
                sa.select(*selected).where(
                    selected.workspace_uuid == workspace,
                    sa.tuple_(selected.bot_id, selected.id).in_(keys),
                ),
            )
            for row in result.mappings():
                rows[(origin, row['bot_id'], row['id'])] = row

        messages = []
        for identity in page:
            row = rows.get((identity['_source'], identity['bot_id'], identity['id']))
            if row is not None:
                messages.append(
                    {
                        key: value.isoformat() if isinstance(value, datetime.datetime) else value
                        for key, value in row.items()
                    }
                )
        from ....platform.image_urls import refresh_message_rows

        await refresh_message_rows(self.ap, workspace, messages)
        return messages, count

    def _execution_json_text(self, column, key):
        return json_text(self.ap.persistence_mgr, column, key)

    async def link_execution_message(self, context, message_id, run_id, event_id):
        workspace = self._require_write_context(context)
        statement = (
            sa.update(models.MonitoringMessage)
            .where(
                models.MonitoringMessage.workspace_uuid == workspace,
                models.MonitoringMessage.id == message_id,
            )
            .values(run_id=run_id, event_id=sa.func.coalesce(models.MonitoringMessage.event_id, event_id))
        )
        async with self._summary_write_session(workspace, 'monitoring.link_event') as session:
            message = (
                await session.execute(
                    sa.select(
                        models.MonitoringMessage.bot_id,
                        models.MonitoringMessage.event_id,
                        models.MonitoringMessage.role,
                    ).where(
                        models.MonitoringMessage.workspace_uuid == workspace, models.MonitoringMessage.id == message_id
                    )
                )
            ).first()
            await session.execute(statement)
            if message is not None and not message.event_id and message.role != 'assistant':
                await self._summary_writer().link_event(session, workspace, message.bot_id, message_id, event_id)

    def _event_handling_expression(self):
        """SQL form of ``event_handling``: ai/command/plugin/policy or NULL."""

        def route_field(name):
            return self._execution_json_text(EventLog.metadata_json, ('routes', 0, name))

        target = route_field('target_type')
        return sa.case(
            (
                sa.or_(
                    route_field('failure_code') == 'message_policy',
                    self._execution_json_text(EventLog.metadata_json, 'policy_item').is_not(None),
                ),
                'policy',
            ),
            (target.in_(['builtin_command', 'plugin_command']), 'command'),
            (target.in_(['plugin', 'event_processor']), 'plugin'),
            (target.in_(['pipeline', 'agent', 'workflow']), 'ai'),
        )

    async def route_counts_24h(self, context, bot_uuid):
        workspace = require_workspace_uuid(context)
        binding = self._execution_json_text(EventLog.metadata_json, ('routes', 0, 'binding_id'))
        category = self._event_handling_expression()
        rows = await self._execution_query(
            workspace,
            sa.select(binding, category, sa.func.count())
            .where(
                EventLog.workspace_id == workspace,
                EventLog.bot_id == bot_uuid,
                EventLog.event_type == 'message.received',
                EventLog.created_at
                >= datetime.datetime.now(datetime.UTC).replace(tzinfo=None) - datetime.timedelta(days=1),
            )
            .group_by(binding, category),
        )
        counts = {}
        for route_id, kind, count in rows:
            if route_id and kind:
                counts.setdefault(route_id, {})[kind] = count
        return counts

    async def record_policy_event(self, context, event_id, policy_event):
        workspace = self._require_write_context(context)
        scoped = (EventLog.workspace_id == workspace, EventLog.event_id == event_id)
        async with self._summary_write_session(workspace, 'monitoring.policy') as session:
            raw = (await session.execute(sa.select(EventLog.metadata_json).where(*scoped).with_for_update())).first()
            if raw is not None:
                metadata = parsed(raw[0], {})
                metadata.setdefault('policy_events', []).append(policy_event)
                if policy_event['type'] == 'admission':
                    metadata.update(
                        {key: policy_event[key] for key in ('policy_item', 'policy_layer', 'reason')}, status='ignored'
                    )
                await session.execute(sa.update(EventLog).where(*scoped).values(metadata_json=json.dumps(metadata)))

    async def record_ingress_event(
        self,
        context,
        *,
        event_id,
        event_type,
        bot_id,
        bot_name,
        platform,
        payload,
        actor_id=None,
        actor_name=None,
        conversation_id=None,
        status='running',
        routes=None,
    ):
        """Persist entry facts even when routing never creates a processor run."""
        from ....agent.runner.event_log_store import EventLogStore

        workspace = self._require_write_context(context)
        store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
        # Reuse the message sanitizer (including inline-media handling) instead
        # of storing an unbounded adapter object in the event journal.
        content = parsed(self._sanitize_message_content(json.dumps(payload, ensure_ascii=False, default=str)), {})
        summary = event_preview(content, event_type=event_type)
        safe_routes = []
        for route in routes or ():
            if isinstance(route, BaseException):
                safe_routes.append({'status': 'failed', 'reason': str(route) or type(route).__name__})
            elif isinstance(route, dict):
                safe_routes.append(
                    {
                        key: route.get(key)
                        for key in (
                            'status',
                            'reason',
                            'target_type',
                            'target_uuid',
                            'run_id',
                            'failure_code',
                            'binding_id',
                            'route_ref',
                            'policy_layer',
                            'policy_item',
                            'hook',
                            'denied_reply',
                            'command_kind',
                        )
                    }
                )
        metadata = {'status': status, 'bot_name': bot_name, 'platform': platform}
        if routes is not None:
            metadata['routes'] = safe_routes
            if safe_routes and safe_routes[0].get('failure_code') == 'message_policy':
                metadata['reason'] = safe_routes[0]['reason']
                if status == 'completed':
                    metadata['status'] = 'ignored'
            if safe_routes and safe_routes[0].get('target_type') == 'plugin':
                metadata['handled_by'] = safe_routes[0]['target_uuid']
            elif (
                safe_routes
                and safe_routes[0].get('target_type') == 'workflow'
                and safe_routes[0]['status'] == 'delivered'
            ):
                metadata['handled_by'] = safe_routes[0]['route_ref']
            elif safe_routes and safe_routes[0].get('target_type') == 'builtin_command':
                metadata['handled_by'] = 'builtin_command:' + safe_routes[0]['target_uuid']
                if safe_routes[0]['status'] == 'failed':
                    metadata['status'] = 'failed'
            if any(route.get('status') == 'denied' and route.get('denied_reply') == 'notice' for route in safe_routes):
                metadata['status'] = 'denied'
        async with self._summary_write_session(workspace, 'monitoring.ingress') as session:
            await store.append_event(
                event_id=event_id,
                event_type=event_type,
                source='platform',
                workspace_id=workspace,
                bot_id=bot_id,
                actor_id=actor_id,
                actor_name=actor_name,
                conversation_id=conversation_id,
                actor_type='user' if actor_id else 'system',
                input_summary=summary,
                input_json=content,
                metadata=metadata,
                session=session,
            )
            if routes is not None:
                previous = (
                    await session.execute(
                        sa.select(EventLog.metadata_json)
                        .where(EventLog.workspace_id == workspace, EventLog.event_id == event_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                policy_events = parsed(previous, {}).get('policy_events')
                if policy_events:
                    metadata['policy_events'] = policy_events
                    for event in policy_events:
                        if event['type'] == 'admission':
                            metadata.update(
                                {key: event[key] for key in ('policy_item', 'policy_layer', 'reason')}, status='ignored'
                            )
                await session.execute(
                    sa.update(EventLog)
                    .where(
                        EventLog.workspace_id == workspace,
                        EventLog.event_id == event_id,
                    )
                    .values(metadata_json=json.dumps(metadata, ensure_ascii=False))
                )
            if event_type == 'message.received':
                from ....persistence.session_summary_writer import ingress_summary_change

                event = (
                    (
                        await session.execute(
                            sa.select(
                                EventLog.bot_id,
                                EventLog.event_id,
                                EventLog.conversation_id,
                                EventLog.created_at,
                                EventLog.event_time,
                                EventLog.actor_id,
                                EventLog.actor_name,
                                EventLog.metadata_json,
                            ).where(EventLog.workspace_id == workspace, EventLog.event_id == event_id)
                        )
                    )
                    .mappings()
                    .one()
                )
                await self._summary_writer().apply_once(
                    session,
                    ingress_summary_change(workspace, event),
                )

    async def record_plugin_webhook_delivery(self, context, *, event_id, summary, preview, metadata):
        """Keep one public plugin Webhook request in the Workspace event log.

        ``preview`` is already stripped of credentials by the ingress.
        """
        from ....agent.runner.event_log_store import EventLogStore

        workspace = self._require_write_context(context)
        store = EventLogStore(self.ap.persistence_mgr.get_db_engine())
        async with self._summary_write_session(workspace, 'monitoring.plugin_webhook') as session:
            await store.append_event(
                event_id=event_id,
                event_type=WEBHOOK_DELIVERY_EVENT_TYPE,
                source=WEBHOOK_DELIVERY_SOURCE,
                workspace_id=workspace,
                actor_type='external',
                actor_id=metadata.get('remote_addr'),
                actor_name=metadata.get('user_agent'),
                subject_type='plugin',
                subject_id=metadata.get('plugin'),
                input_summary=summary[:1000],
                input_json=preview,
                metadata=metadata,
                session=session,
            )

    async def list_plugin_webhook_deliveries(
        self, context, *, plugin, webhook_name=None, status=None, limit=20, offset=0
    ):
        """Recent public Webhook requests of one plugin, newest first.

        Each delivery carries the messages the plugin sent while handling it,
        plus per-webhook totals for the last 24 hours.
        """
        workspace = require_workspace_uuid(context)
        limit, offset = self.normalize_page_window(limit, offset)
        limit = min(limit, 100)
        webhook_column = self._execution_json_text(EventLog.metadata_json, 'webhook_name')
        status_column = self._execution_json_text(EventLog.metadata_json, 'status')
        scope = [
            EventLog.workspace_id == workspace,
            EventLog.event_type == WEBHOOK_DELIVERY_EVENT_TYPE,
            EventLog.subject_id == plugin,
        ]
        conditions = list(scope)
        if webhook_name:
            conditions.append(webhook_column == webhook_name)
        if status:
            conditions.append(status_column == status)
        total = (
            await self._execution_query(workspace, sa.select(sa.func.count()).select_from(EventLog).where(*conditions))
        ).scalar_one()
        rows = await self._execution_rows(
            workspace,
            sa.select(EventLog)
            .where(*conditions)
            .order_by(EventLog.created_at.desc(), EventLog.id.desc())
            .offset(offset)
            .limit(limit),
        )
        sends: dict[str, list] = {}
        if rows:
            messages = await self._execution_rows(
                workspace,
                sa.select(models.MonitoringMessage)
                .where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    models.MonitoringMessage.parent_message_id.in_([row.event_id for row in rows]),
                    models.MonitoringMessage.role == 'assistant',
                )
                .order_by(models.MonitoringMessage.timestamp.asc(), models.MonitoringMessage.id.asc()),
            )
            for message in messages:
                sends.setdefault(message.parent_message_id, []).append(
                    {
                        **message_item(message),
                        'bot_id': message.bot_id,
                        'bot_name': message.bot_name,
                        'session_id': message.session_id,
                    }
                )
        items = []
        for row in rows:
            metadata = parsed(row.metadata_json, {})
            items.append(
                {
                    'id': row.event_id,
                    'created_at_ms': epoch(row.created_at),
                    'status': metadata.get('status'),
                    'request': parsed(row.input_json, {}),
                    'sends': sends.get(row.event_id, []),
                    **{
                        key: metadata.get(key)
                        for key in (
                            'webhook_name',
                            'method',
                            'path',
                            'response_status',
                            'error_code',
                            'reason',
                            'duration_ms',
                            'request_bytes',
                            'response_bytes',
                            'remote_addr',
                            'user_agent',
                        )
                    },
                }
            )
        since = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) - datetime.timedelta(hours=24)
        stats: dict[str, dict] = {}
        for name, state, count, last in (
            await self._execution_query(
                workspace,
                sa.select(webhook_column, status_column, sa.func.count(), sa.func.max(EventLog.created_at))
                .where(*scope, EventLog.created_at >= since)
                .group_by(webhook_column, status_column),
            )
        ).all():
            entry = stats.setdefault(name or '', {'completed_24h': 0, 'failed_24h': 0, 'last_at_ms': None})
            entry['completed_24h' if state == 'completed' else 'failed_24h'] += count
            entry['last_at_ms'] = max(entry['last_at_ms'] or 0, epoch(last) or 0) or None
        return {
            'items': items,
            'total': total,
            'limit': limit,
            'offset': offset,
            'has_more': total > offset + len(items),
            'stats': stats,
        }

    async def _execution_query(self, workspace, statement):
        tenant_uow = getattr(self.ap.persistence_mgr, 'tenant_uow', None)
        if callable(tenant_uow):
            async with tenant_uow(workspace) as uow:
                return await uow.session.execute(statement)
        async with AsyncSession(self.ap.persistence_mgr.get_db_engine()) as session:
            return await session.execute(statement)

    async def _execution_rows(self, workspace, statement, *, summary_only=False):
        result = await self._execution_query(workspace, statement)
        if not summary_only:
            return list(result.scalars().all())
        records = []
        for row in result.mappings():
            fields = dict(row)
            metadata = {
                key.removeprefix('display_metadata_'): fields.pop(key)
                for key in row
                if key.startswith('display_metadata_')
            }
            if metadata:
                fields['metadata_json'] = json.dumps(metadata, ensure_ascii=False)
            records.append(SimpleNamespace(**fields))
        return records

    def _execution_statement(self, model, *, summary_only=False):
        """Keep periodic snapshots independent of message and attachment sizes."""
        if not summary_only:
            return sa.select(model)
        columns = [
            column
            for column in model.__table__.columns
            if column.name not in {'message_content', 'variables', 'input_json', 'authorization_json', 'metadata_json'}
        ]
        if model is models.MonitoringMessage or not hasattr(model, 'metadata_json'):
            return sa.select(*columns)
        keys = (
            ('processor_id', 'processor_type', 'event_type', 'agent_name', 'target_name', 'bot_name')
            if model is AgentRun
            else ('platform', 'bot_name')
        )
        # Metadata also contains complete inputs. Project only the small display
        # fields in SQL, rather than deserializing an attachment-bearing object.
        for key in keys:
            columns.append(self._execution_json_text(model.metadata_json, key).label(f'display_metadata_{key}'))
        return sa.select(*columns)

    async def _execution_page(self, workspace, statement, convert, offset, limit):
        rows = await self._execution_rows(workspace, statement.offset(offset).limit(limit + 1))
        return {
            'items': [convert(row) for row in rows[:limit]],
            'has_more': len(rows) > limit,
            'next_offset': offset + min(len(rows), limit),
        }

    async def _conversation_message_page(self, workspace, statement, offset, limit):
        """Select a page from the covering index before loading its payloads."""
        message = models.MonitoringMessage
        identities = list(
            (
                await self._execution_query(
                    workspace, statement.with_only_columns(message.id).offset(offset).limit(limit + 1)
                )
            ).scalars()
        )
        selected = identities[:limit]
        records = {}
        if selected:
            # Equality joins keep SQLite on the primary key even for multiple IDs.
            page = sa.union_all(*[sa.select(sa.literal(identity).label('id')) for identity in selected]).subquery()
            rows = await self._execution_rows(
                workspace,
                sa.select(message)
                .select_from(page)
                .join(message, message.id == page.c.id)
                .where(message.workspace_uuid == workspace, non_handoff_id(message.run_id)),
            )
            records = {row.id: row for row in rows}
        return {
            'items': [message_item(records[identity]) for identity in selected if identity in records],
            'has_more': len(identities) > limit,
            'next_offset': offset + len(selected),
        }

    def _unhandled_event_conditions(self, workspace, bot_ids=None, start_time=None, end_time=None):
        # Absorbed steering events belong to an existing run, too.
        conditions = [
            EventLog.workspace_id == workspace,
            non_handoff_id(EventLog.event_id),
            non_handoff_id(EventLog.run_id),
            # The primary route is first; plugin subscriptions follow it.
            # Delivered pipeline ingress is not an unhandled execution, including
            # older queued/aggregated messages whose trace identity was lost.
            ~sa.and_(
                sa.func.coalesce(self._execution_json_text(EventLog.metadata_json, ('routes', 0, 'target_type')), '')
                == 'pipeline',
                sa.func.coalesce(self._execution_json_text(EventLog.metadata_json, ('routes', 0, 'status')), '')
                == 'delivered',
            ),
            ~sa.exists(
                sa.select(AgentRun.id).where(
                    AgentRun.workspace_id == workspace,
                    sa.or_(
                        AgentRun.event_id == EventLog.event_id,
                        AgentRun.run_id == EventLog.run_id,
                        self._execution_json_text(AgentRun.metadata_json, 'ingress_event_id') == EventLog.event_id,
                    ),
                )
            ),
            ~sa.exists(
                sa.select(models.MonitoringMessage.id).where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    models.MonitoringMessage.event_id == EventLog.event_id,
                    # A command's reply is an output of the event, not its processor.
                    sa.func.coalesce(models.MonitoringMessage.parent_message_id, '') != EventLog.event_id,
                )
            ),
        ]
        if bot_ids:
            conditions.append(EventLog.bot_id.in_(bot_ids))
        if start_time:
            conditions.append(EventLog.created_at >= start_time)
        if end_time:
            conditions.append(EventLog.created_at <= end_time)
        return conditions

    def _serialize_event_execution(self, row):
        metadata = parsed(row.metadata_json, {})
        status = metadata.get('status', 'ignored')
        webhook = row.event_type == WEBHOOK_DELIVERY_EVENT_TYPE
        return {
            'source': 'event',
            'id': row.event_id,
            'event_id': row.event_id,
            'status': status,
            'status_group': status,
            'title': row.event_type,
            'input_preview': row.input_summary
            if webhook
            else event_preview(parsed(row.input_json), row.input_summary, row.event_type),
            'target_kind': 'event',
            'target_id': None,
            'target_name': None,
            'handled_by': metadata.get('handled_by'),
            'bot_id': row.bot_id,
            'bot_name': metadata.get('bot_name'),
            # A webhook caller is not a chat platform.
            'platform': None if webhook else metadata.get('platform') or row.source,
            'user_id': row.actor_id,
            'user_name': row.actor_name,
            'conversation_id': row.conversation_id,
            'session_id': row.conversation_id,
            'created_at_ms': epoch(row.created_at),
            'started_at_ms': None,
            'finished_at_ms': None,
            'duration_ms': metadata.get('duration_ms') if webhook else None,
            'usage': None,
            'cost': None,
            'queue_name': None,
            'pipeline_id': None,
            'pipeline_name': None,
            'runner_id': None,
            'debug': row.source == 'debug',
            'has_error': status == 'failed',
            'status_reason': metadata.get('reason')
            or '; '.join(
                route.get('reason') or route.get('failure_code') or 'failure_reason_not_recorded'
                for route in metadata.get('routes', [])
                if isinstance(route, dict) and route.get('status') == 'failed'
            )
            or None,
            **event_handling(metadata),
            **(
                {
                    'webhook': {
                        key: metadata.get(key)
                        for key in (
                            'plugin',
                            'webhook_name',
                            'method',
                            'path',
                            'response_status',
                            'error_code',
                            'request_bytes',
                            'response_bytes',
                        )
                    }
                }
                if webhook
                else {}
            ),
        }

    async def enrich_execution_rows(self, workspace, items, *, summary_only=False):
        pipeline_items = {item['id']: item for item in items if item.get('source') == 'pipeline'}
        dropped = {
            item['event_id']: item
            for item in pipeline_items.values()
            if item.get('handling') == 'policy' and item.get('event_id')
        }
        if dropped and not summary_only:
            # Chat filter stages record which layer dropped the message on the
            # ingress event; the query row only knows the stage.
            result = await self._execution_query(
                workspace,
                sa.select(EventLog.event_id, EventLog.metadata_json).where(
                    EventLog.workspace_id == workspace, EventLog.event_id.in_(list(dropped))
                ),
            )
            for event_id, raw in result.all():
                metadata = parsed(raw, {})
                item = dropped[event_id]
                legacy = _DROP_REASON.match(str(metadata.get('reason') or ''))
                item['policy_layer'] = metadata.get('policy_layer') or (legacy.group(1) if legacy else None)
                item['policy_item'] = (
                    metadata.get('policy_item') or item.get('policy_item') or (legacy.group(2) if legacy else None)
                )
        if pipeline_items:
            # Pipeline rows own the UI identity; their linked Runner ledger owns
            # timing and usage. Read them in one batch for both list and detail.
            linked = await self._execution_query(
                workspace,
                sa.select(
                    models.MonitoringMessage.id,
                    AgentRun.started_at,
                    AgentRun.finished_at,
                    AgentRun.usage_json,
                    AgentRun.cost_json,
                )
                .select_from(models.MonitoringMessage)
                .join(
                    AgentRun,
                    sa.and_(
                        AgentRun.workspace_id == workspace,
                        AgentRun.run_id == models.MonitoringMessage.run_id,
                    ),
                )
                .where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    models.MonitoringMessage.id.in_(pipeline_items),
                ),
            )
            for run in linked.all():
                pipeline_items[run.id].update(
                    started_at_ms=epoch(run.started_at),
                    finished_at_ms=epoch(run.finished_at),
                    duration_ms=int(round((run.finished_at - run.started_at).total_seconds() * 1000))
                    if run.started_at and run.finished_at
                    else None,
                    usage=self._deserialize_json(run.usage_json) or None,
                    cost=self._deserialize_json(run.cost_json) or None,
                )

            calls = models.MonitoringLLMCall
            usage_rows = await self._execution_query(
                workspace,
                sa.select(
                    calls.message_id,
                    sa.func.sum(calls.input_tokens),
                    sa.func.sum(calls.output_tokens),
                    sa.func.sum(calls.total_tokens),
                )
                .where(
                    calls.workspace_uuid == workspace,
                    calls.message_id.in_(pipeline_items),
                )
                .group_by(calls.message_id),
            )
            for message_id, input_tokens, output_tokens, total_tokens in usage_rows.all():
                if not pipeline_items[message_id].get('usage'):
                    pipeline_items[message_id]['usage'] = {
                        'input_tokens': int(input_tokens or 0),
                        'output_tokens': int(output_tokens or 0),
                        'total_tokens': int(total_tokens or 0),
                    }
        ids = {item['event_id'] for item in items if item.get('event_id')}
        if not ids:
            return
        events = await self._execution_rows(
            workspace,
            self._execution_statement(EventLog, summary_only=summary_only).where(
                EventLog.workspace_id == workspace,
                EventLog.event_id.in_(ids),
                non_handoff_id(EventLog.event_id),
                non_handoff_id(EventLog.run_id),
            ),
            summary_only=summary_only,
        )
        by_id = {row.event_id: row for row in events}
        for item in items:
            event = by_id.get(item.get('event_id'))
            if event:
                meta = parsed(event.metadata_json, {})
                item.update(
                    event_type=event.event_type,
                    input_preview=event_preview(
                        None if summary_only else parsed(event.input_json), event.input_summary, event.event_type
                    ),
                    user_id=event.actor_id,
                    user_name=event.actor_name,
                    platform=meta.get('platform') or event.source,
                    bot_name=item.get('bot_name') or meta.get('bot_name'),
                )

    async def get_execution_detail(self, context, source, execution_id, *, section=None, offset=0, limit=100):
        workspace = require_workspace_uuid(context)
        limit, offset = self.normalize_page_window(limit, offset)
        limit = min(limit, 100)
        sections = {
            'inputs',
            'outputs',
            'deliveries',
            'conversation',
            'related',
            'events',
            'llm_calls',
            'tool_calls',
            'errors',
        }
        if source in {'auto', 'workflow'}:
            sections.add('steps')
        if section is not None and section not in sections | {'overview'}:
            raise ValueError('Unknown execution section')
        requested = (
            sections
            if section is None
            else ({'inputs', 'outputs', 'deliveries', 'errors'} if section == 'overview' else {section})
        )

        if is_handoff_run(execution_id):
            raise ExecutionNotFound('Execution not found')
        run = message = event = None
        if source in {'agent', 'auto'}:
            rows = await self._execution_rows(
                workspace,
                sa.select(AgentRun).where(
                    AgentRun.workspace_id == workspace,
                    AgentRun.run_id == execution_id,
                ),
            )
            run = rows[0] if rows else None
        if run is None and source in {'pipeline', 'auto'}:
            rows = await self._execution_rows(
                workspace,
                sa.select(models.MonitoringMessage).where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    models.MonitoringMessage.id == execution_id,
                    non_handoff_id(models.MonitoringMessage.run_id),
                ),
            )
            message = rows[0] if rows else None
            if message and message.parent_message_id:
                return await self.get_execution_detail(
                    context, 'auto', message.parent_message_id, section=section, offset=offset, limit=limit
                )
        if run is None and message is None and source in {'event', 'auto'}:
            rows = await self._execution_rows(
                workspace,
                sa.select(EventLog).where(
                    EventLog.workspace_id == workspace,
                    EventLog.event_id == execution_id,
                    non_handoff_id(EventLog.run_id),
                ),
            )
            event = rows[0] if rows else None
        workflow = None
        if run is None and message is None and event is None:
            if source in {'workflow', 'auto'}:
                rows = await self._execution_rows(
                    workspace,
                    sa.select(WorkflowExecution).where(
                        *self._workflow_execution_conditions(workspace), WorkflowExecution.uuid == execution_id
                    ),
                )
                if rows:
                    workflow = self._serialize_workflow_execution(rows[0], await self._workflow_names(workspace, rows))
            if not workflow:
                raise ExecutionNotFound('Execution not found')

        if message and message.run_id:
            linked = await self._execution_rows(
                workspace,
                sa.select(AgentRun).where(AgentRun.workspace_id == workspace, AgentRun.run_id == message.run_id),
            )
            if linked:
                linked_run = linked[0]
            else:
                linked_run = None
        else:
            linked_run = None

        if run:
            names = await self._agent_names(workspace, [run])
            row = self._serialize_agent_execution(run, names)
            event_id, bot, conversation, thread = run.event_id, run.bot_id, run.conversation_id, run.thread_id
            run_id = run.run_id
        elif message:
            row = self._serialize_pipeline_execution(message)
            event_id, bot, conversation, thread = message.event_id, message.bot_id, message.session_id, None
            run_id = message.run_id
            if linked_run:
                row['duration_ms'] = (
                    int((linked_run.finished_at - linked_run.started_at).total_seconds() * 1000)
                    if linked_run.started_at and linked_run.finished_at
                    else None
                )
                row['usage'] = parsed(linked_run.usage_json)
                row['status_reason'] = linked_run.status_reason
        elif workflow:
            row = workflow
            event_id, bot, conversation, thread = None, row['bot_id'], row['session_id'], None
            run_id = execution_id
        else:
            row = self._serialize_event_execution(event)
            event_id, bot, conversation, thread = event.event_id, event.bot_id, event.conversation_id, event.thread_id
            run_id = event.run_id
        await self.enrich_execution_rows(workspace, [row])

        ledger = run or linked_run
        ingress_id = parsed(ledger.metadata_json, {}).get('ingress_event_id') if ledger else None
        event_conditions = [
            EventLog.workspace_id == workspace,
            non_handoff_id(EventLog.event_id),
            non_handoff_id(EventLog.run_id),
            sa.or_(
                EventLog.event_id == ingress_id if ingress_id else sa.false(),
                EventLog.event_id == ledger.event_id if ledger else sa.false(),
                EventLog.event_id == event_id if event_id else sa.false(),
                EventLog.run_id == run_id if run_id else sa.false(),
            ),
        ]
        event_ids = sa.select(EventLog.event_id).where(*event_conditions)
        # All joins use explicit identities. Session/time matching is reserved
        # for the visibly separate conversation history section.
        message_scope = [
            models.MonitoringMessage.workspace_uuid == workspace,
            non_handoff_id(models.MonitoringMessage.run_id),
        ]
        related_message = sa.or_(
            models.MonitoringMessage.id == message.id if message else sa.false(),
            # Command replies and webhook-triggered sends hang off their event.
            models.MonitoringMessage.parent_message_id == event.event_id if event else sa.false(),
            models.MonitoringMessage.parent_message_id == (message.id if message else run_id)
            if message or run_id
            else sa.false(),
            models.MonitoringMessage.run_id == run_id if run_id else sa.false(),
        )
        transcript_scope = [
            Transcript.workspace_id == workspace,
            Transcript.bot_id == bot,
            non_handoff_id(Transcript.run_id),
            non_handoff_id(Transcript.event_id),
        ]
        transcripts = sa.select(Transcript).where(
            *transcript_scope,
            sa.or_(
                Transcript.run_id == run_id if run_id else sa.false(),
                sa.and_(Transcript.role == 'user', Transcript.event_id.in_(event_ids)),
            ),
        )
        call_ids = sa.select(models.MonitoringMessage.id).where(*message_scope, related_message)
        statements = {
            'inputs': (sa.select(EventLog).where(*event_conditions).order_by(EventLog.id.asc()), event_item),
            'outputs': (transcripts.where(Transcript.role != 'user').order_by(Transcript.seq.asc()), transcript_item),
            'deliveries': (
                sa.select(models.MonitoringMessage)
                .where(*message_scope, related_message, models.MonitoringMessage.role == 'assistant')
                .order_by(models.MonitoringMessage.timestamp.asc(), models.MonitoringMessage.id.asc()),
                message_item,
            ),
            'events': (
                sa.select(AgentRunEvent)
                .where(AgentRunEvent.run_id == run_id if run_id else sa.false())
                .order_by(AgentRunEvent.sequence.asc()),
                lambda r: {
                    'id': r.id,
                    'sequence': r.sequence,
                    'type': r.type,
                    'data': parsed(r.data_json, {}),
                    'timestamp_ms': epoch(r.created_at),
                },
            ),
        }
        for name, model in [
            ('llm_calls', models.MonitoringLLMCall),
            ('tool_calls', models.MonitoringToolCall),
            ('errors', models.MonitoringError),
        ]:
            statements[name] = (
                sa.select(model)
                .where(
                    model.workspace_uuid == workspace,
                    sa.or_(
                        model.message_id.in_(call_ids),
                        model.message_id == run_id if run_id else sa.false(),
                    ),
                )
                .order_by(model.timestamp.asc(), model.id.asc()),
                lambda r, model=model: self.ap.persistence_mgr.serialize_model(model, r),
            )
        if message:
            # Keep the ordered page on the conversation index. Check the off-index
            # run link by primary key before LIMIT, and again when loading payloads.
            candidate = models.MonitoringMessage.__table__.alias()
            statements['conversation'] = (
                sa.select(models.MonitoringMessage)
                .where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    sa.exists().where(
                        candidate.c.id == models.MonitoringMessage.id,
                        candidate.c.workspace_uuid == workspace,
                        non_handoff_id(candidate.c.run_id),
                    ),
                    models.MonitoringMessage.bot_id == bot,
                    models.MonitoringMessage.session_id == conversation,
                )
                .order_by(models.MonitoringMessage.timestamp.desc(), models.MonitoringMessage.id.desc()),
                message_item,
            )
        else:
            statements['conversation'] = (
                sa.select(Transcript)
                .where(
                    *transcript_scope,
                    Transcript.conversation_id == conversation if conversation else sa.false(),
                    Transcript.thread_id == thread,
                )
                .order_by(Transcript.seq.desc()),
                transcript_item,
            )

        counts = {}
        if workflow:
            step = WorkflowExecutionStep
            statements['steps'] = (
                sa.select(step)
                .where(step.workspace_uuid == workspace, step.execution_uuid == execution_id)
                .order_by(step.seq),
                lambda item: {
                    'seq': item.seq,
                    'node_id': item.node_id,
                    'node_type': item.node_type,
                    'node_name': item.node_name,
                    'status': item.status,
                    'started_at_ms': epoch(item.started_at),
                    'finished_at_ms': epoch(item.finished_at),
                    'error': item.error,
                    'inputs': item.inputs[:1000],
                    'outputs': item.outputs[:1000],
                },
            )
        if section in (None, 'overview'):
            # Cheap totals let collapsed diagnostics show their size up front.
            for name in ('llm_calls', 'tool_calls', 'events'):
                query = statements[name][0].order_by(None)
                counts[name] = (
                    await self._execution_query(workspace, sa.select(sa.func.count()).select_from(query.subquery()))
                ).scalar_one()

        pages = {}
        for name, (query, convert) in statements.items():
            if name in requested:
                pages[name] = (
                    await self._conversation_message_page(workspace, query, offset, limit)
                    if name == 'conversation' and message
                    else await self._execution_page(workspace, query, convert, offset, limit)
                )
        if run:
            meta = parsed(run.metadata_json, {})
            for item in pages.get('inputs', {}).get('items', []):
                # Older event logs omitted data, but the root run may retain it.
                # Do not apply the root snapshot to later steering events.
                if item['id'] == run.event_id and not item.get('metadata', {}).get('input_event'):
                    item['content'] = event_content(item['content'], meta.get('input_event'))
        if message and 'inputs' in requested:
            # The original rich message is authoritative even when the event
            # log is absent or only retained a compact event summary.
            if offset == 0:
                pages['inputs']['items'].insert(0, message_item(message))
        if run and not pages.get('inputs', {}).get('items') and offset == 0 and 'inputs' in requested:
            meta = parsed(run.metadata_json, {})
            content = event_content(meta.get('input'), meta.get('input_event'))
            if content:
                pages['inputs']['items'] = [
                    {'id': run.event_id or run.run_id, 'content': content, 'timestamp_ms': epoch(run.created_at)}
                ]

        from ....platform.image_urls import refresh_history_items

        image_items = []
        response_items = []
        for name in ('inputs', 'outputs', 'deliveries', 'conversation'):
            for item in pages.get(name, {}).get('items', []):
                response_items.append(item)
                image_items.append(
                    {
                        'workspace_id': workspace,
                        'bot_id': bot,
                        'event_id': item.get('event_id') or (item['id'] if name == 'inputs' else None),
                        'content_json': {'content': item.get('content'), 'metadata': item.get('metadata')},
                        'attachment_refs': item.get('attachments', []),
                    }
                )
        await refresh_history_items(self.ap, workspace, bot, image_items)
        for item, refreshed in zip(response_items, image_items):
            item['content'] = refreshed['content_json']['content']
            if 'metadata' in item:
                item['metadata'] = refreshed['content_json']['metadata']
            if 'attachments' in item:
                item['attachments'] = refreshed['attachment_refs']

        if 'related' in requested:
            # Union of ledger executions and legacy pipeline roots. SQL paging
            # avoids silently dropping siblings on highly fanned-out events.
            related_runs = sa.select(
                sa.literal('agent').label('source'), AgentRun.run_id.label('id'), AgentRun.created_at.label('time')
            ).where(
                AgentRun.workspace_id == workspace,
                sa.or_(
                    AgentRun.event_id.in_(event_ids),
                    self._execution_json_text(AgentRun.metadata_json, 'ingress_event_id').in_(event_ids),
                ),
                AgentRun.run_id != (run_id or ''),
                non_handoff_id(AgentRun.run_id),
                ~sa.exists().where(
                    models.MonitoringMessage.workspace_uuid == workspace,
                    models.MonitoringMessage.run_id == AgentRun.run_id,
                    models.MonitoringMessage.role != 'assistant',
                ),
            )
            related_messages = sa.select(
                sa.literal('pipeline'), models.MonitoringMessage.id, models.MonitoringMessage.timestamp
            ).where(
                *message_scope,
                sa.or_(models.MonitoringMessage.event_id.in_(event_ids), related_message)
                if workflow
                else models.MonitoringMessage.event_id.in_(event_ids),
                models.MonitoringMessage.role != 'assistant',
                models.MonitoringMessage.id != (message.id if message else ''),
            )
            union = sa.union_all(related_runs, related_messages).subquery()
            refs = (
                await self._execution_query(
                    workspace,
                    sa.select(union).order_by(union.c.time, union.c.source, union.c.id).offset(offset).limit(limit + 1),
                )
            ).all()
            related = []
            for ref in refs[:limit]:
                if ref.source == 'agent':
                    records = await self._execution_rows(
                        workspace,
                        sa.select(AgentRun).where(AgentRun.workspace_id == workspace, AgentRun.run_id == ref.id),
                    )
                    related.append(
                        self._serialize_agent_execution(records[0], await self._agent_names(workspace, records))
                    )
                else:
                    records = await self._execution_rows(
                        workspace,
                        sa.select(models.MonitoringMessage).where(
                            *message_scope, models.MonitoringMessage.id == ref.id
                        ),
                    )
                    related.append(self._serialize_pipeline_execution(records[0]))
            pages['related'] = {
                'items': related,
                'has_more': len(refs) > limit,
                'next_offset': offset + min(len(refs), limit),
            }

        ingress = await self._execution_rows(
            workspace,
            sa.select(EventLog)
            .where(*event_conditions, EventLog.input_json.is_not(None))
            .order_by(EventLog.id.asc())
            .limit(5),
        )
        result = {
            'source': row['source'],
            'row': row,
            'chat': chat_context(row, ingress),
            'counts': counts,
            'pages': pages,
            'legacy_context': bool(message and not message.event_id),
        }
        if run:
            # Do not expose runtime authorization, leases or claim tokens.
            result['run'] = {'run_id': run.run_id, 'status': run.status, 'status_reason': run.status_reason}
        if message:
            result['message'] = self.ap.persistence_mgr.serialize_model(models.MonitoringMessage, message)
        # Backwards-compatible fields for existing API consumers.
        for key in ('steps', 'events', 'llm_calls', 'tool_calls', 'errors'):
            if key in pages:
                result[key] = pages[key]['items']
        result['has_more'] = pages.get('events', {}).get('has_more', False)
        result['next_cursor'] = pages.get('events', {}).get('next_offset')
        return result
