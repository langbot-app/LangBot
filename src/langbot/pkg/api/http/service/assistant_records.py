"""Per-turn records of the workspace assistant, kept under the Workspace's own retention.

Each turn of a conversation leaves one row with what the model was asked under
(prompt and tool-list versions), every model call (timing, tokens, outcome),
every tool call (timing, outcome), the messages the turn added with
untruncated tool results, and the user's feedback. Records stay in this
instance's database; nothing here uploads them anywhere. Product telemetry only
counts turns (see ``assistant_usage``), it never carries their content.
"""

from __future__ import annotations

import contextlib
import datetime
import hashlib
import json
import time
import uuid

import sqlalchemy as sa

from ....entity.persistence.assistant import AssistantConversation, AssistantTurn
from ....persistence.workspace_metadata import get_workspace_metadata, upsert_workspace_metadata
from ....telemetry import usage
from ..authz import Permission, require_permission
from ..context import PrincipalType

RETENTION_KEY = 'assistant_record_retention_days'
#: 0 keeps records until they are deleted by hand; what installs had before this setting.
DEFAULT_RETENTION_DAYS = 0
MAX_RETENTION_DAYS = 3650
#: A full tool result is kept up to this size; the conversation itself keeps 16 000 characters.
MAX_FULL_RESULT_CHARS = 512_000
MAX_NOTE_CHARS = 1000
MAX_EXPORT_PAGE = 200
TURN_KEY = 'turn'
FULL_RESULTS_KEY = '_full_results'
RATINGS = ('up', 'down')


def _now():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def version_of(value) -> str:
    """A short, stable fingerprint of a prompt or tool list."""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()[:12]


class RecordsError(Exception):
    def __init__(self, code: str, status: int = 400):
        self.code = code
        self.status = status
        super().__init__(code)


class TurnRecorder:
    """Collects one turn while it runs; written once when it ends."""

    def __init__(self, conversation: dict, kind: str):
        self.uuid = str(uuid.uuid4())
        self.kind = kind
        self.revision = conversation['revision']
        self.started_at = _now()
        self._clock = time.perf_counter()
        self.steps: list[dict] = []
        self._tool_ms: dict[str, int] = {}
        self.prompt_version: str | None = None
        self.tools_version: str | None = None
        self.input_tokens = 0
        self.output_tokens = 0
        # What the conversation held before; never attributed to this turn.
        self._before = {id(message) for message in conversation['messages']}

    def observe_model_call(self, call: dict) -> None:
        """Requester observer: one model call finished, well or not."""
        usage = call.get('usage') or {}
        input_tokens = int(usage.get('prompt_tokens') or 0)
        output_tokens = int(usage.get('completion_tokens') or 0)
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        timing = call.get('timing') or {}
        self.steps.append(
            {
                'type': 'model',
                'model': call.get('model'),
                'status': call.get('status'),
                'error': call.get('error'),
                'ms': int(timing.get('total_ms') or 0),
                'first_event_ms': timing.get('first_event_ms'),
                'attempts': timing.get('attempts'),
                'input_tokens': input_tokens,
                'output_tokens': output_tokens,
            }
        )

    def saw(self, prompt: str, tools) -> None:
        self.prompt_version = version_of(prompt)
        self.tools_version = version_of([tool.model_dump(mode='json') for tool in tools or []])

    def tool_started(self) -> float:
        return time.perf_counter()

    def tool_finished(self, call_id: str, started: float) -> None:
        self._tool_ms[call_id] = int((time.perf_counter() - started) * 1000)

    def tag(self, messages: list[dict]) -> None:
        """Mark what this turn added; earlier messages keep their marks, or none."""
        for message in messages:
            if id(message) not in self._before:
                message.setdefault(TURN_KEY, self.uuid)

    def row(self, context, conversation: dict) -> dict:
        full = conversation.get(FULL_RESULTS_KEY) or {}
        messages = []
        # A confirmed call was proposed by an earlier turn than the one that runs it.
        calls = {
            call.get('id'): call.get('function') or {}
            for message in conversation['messages']
            for call in message.get('tool_calls') or []
        }
        for message in conversation['messages']:
            if message.get(TURN_KEY) != self.uuid:
                continue
            item = {key: value for key, value in message.items() if key != TURN_KEY}
            if message.get('role') == 'tool' and message.get('tool_call_id') in full:
                item['content'] = full[message['tool_call_id']]
            messages.append(item)
        return dict(
            uuid=self.uuid,
            workspace_uuid=context.workspace_uuid,
            account_uuid=context.account_uuid,
            conversation_uuid=conversation['uuid'],
            revision=self.revision,
            kind=self.kind,
            started_at=self.started_at,
            ended_at=_now(),
            status=conversation['status'],
            error=(conversation.get('error') or None) and str(conversation['error'])[:64],
            model_uuid=conversation.get('model_uuid'),
            model_name=conversation.get('model_name'),
            prompt_version=self.prompt_version,
            tools_version=self.tools_version,
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            steps=self.steps + self._tool_steps(messages, calls),
            messages=messages,
        )

    def _tool_steps(self, messages: list[dict], calls: dict) -> list[dict]:
        steps = []
        for message in messages:
            if message.get('role') != 'tool':
                continue
            call_id = message.get('tool_call_id')
            function = calls.get(call_id) or {}
            try:
                arguments = json.loads(function.get('arguments') or '{}')
            except (TypeError, json.JSONDecodeError):
                arguments = {}
            try:
                result = json.loads(message.get('content') or '{}')
            except (TypeError, json.JSONDecodeError):
                result = {}
            outcome = 'ok'
            if isinstance(result, dict):
                if result.get('status') == 'denied':
                    outcome = 'denied'
                elif result.get('error') or result.get('ok') is False:
                    outcome = 'error'
            step = {
                'type': 'tool',
                'call_id': call_id,
                'name': function.get('name'),
                'status': outcome,
                'ms': self._tool_ms.get(call_id),
            }
            if isinstance(arguments, dict) and isinstance(arguments.get('operation_id'), str):
                step['operation_id'] = arguments['operation_id']
            steps.append(step)
        return steps


def keep_full_result(conversation: dict, call_id: str, content: str) -> None:
    """Remember a result the conversation only keeps a preview of."""
    conversation.setdefault(FULL_RESULTS_KEY, {})[call_id] = content[:MAX_FULL_RESULT_CHARS]


def public_record(row) -> dict:
    row = dict(row)
    started, ended = row['started_at'], row['ended_at']
    return {
        'uuid': row['uuid'],
        'conversation_uuid': row['conversation_uuid'],
        'account_uuid': row['account_uuid'],
        'revision': row['revision'],
        'kind': row['kind'],
        'started_at': started.isoformat() + 'Z',
        'ended_at': ended.isoformat() + 'Z',
        'duration_ms': int((ended - started).total_seconds() * 1000),
        'status': row['status'],
        'error': row['error'],
        'model_uuid': row['model_uuid'],
        'model_name': row['model_name'],
        'prompt_version': row['prompt_version'],
        'tools_version': row['tools_version'],
        'usage': {'input_tokens': row['input_tokens'], 'output_tokens': row['output_tokens']},
        'steps': row['steps'],
        'messages': row['messages'],
        'feedback': row['feedback'],
        'feedback_note': row['feedback_note'],
        'feedback_at': row['feedback_at'].isoformat() + 'Z' if row['feedback_at'] else None,
    }


def _naive(value: datetime.datetime | None) -> datetime.datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        value = value.astimezone(datetime.UTC).replace(tzinfo=None)
    return value


class AssistantRecords:
    """Settings, export, feedback and retention of assistant turn records."""

    def __init__(self, ap):
        self.ap = ap

    def tenant_scope(self, workspace_uuid):
        return self._tenant_scope(workspace_uuid)

    def _tenant_scope(self, workspace_uuid):
        tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
        return tenant_scope(workspace_uuid) if callable(tenant_scope) else contextlib.nullcontext()

    def _deployment(self) -> str:
        return 'cloud' if getattr(getattr(self.ap, 'deployment', None), 'mode', None) == 'cloud' else 'oss'

    async def retention_days(self, workspace_uuid: str) -> int:
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            stored = await get_workspace_metadata(uow, workspace_uuid, RETENTION_KEY)
        try:
            days = int(stored) if stored is not None else DEFAULT_RETENTION_DAYS
        except ValueError:
            return DEFAULT_RETENTION_DAYS
        return days if 0 <= days <= MAX_RETENTION_DAYS else DEFAULT_RETENTION_DAYS

    async def settings(self, context) -> dict:
        require_permission(context, Permission.RESOURCE_VIEW)
        return {
            'retention_days': await self.retention_days(context.workspace_uuid),
            'max_retention_days': MAX_RETENTION_DAYS,
            'deployment': self._deployment(),
        }

    async def update_settings(self, context, retention_days: int) -> dict:
        require_permission(context, Permission.WORKSPACE_UPDATE)
        if not 0 <= retention_days <= MAX_RETENTION_DAYS:
            raise RecordsError('invalid_retention')
        async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
            await upsert_workspace_metadata(
                uow, context.workspace_uuid, RETENTION_KEY, str(retention_days), target=self.ap.persistence_mgr
            )
        return await self.settings(context)

    async def write(self, context, row: dict) -> None:
        async with self._tenant_scope(context.workspace_uuid):
            await self.ap.persistence_mgr.execute_async(sa.insert(AssistantTurn).values(**row))

    async def feedback_for(self, context, conversation_uuid: str) -> dict[str, dict]:
        result = await self.ap.persistence_mgr.execute_async(
            sa.select(AssistantTurn.uuid, AssistantTurn.feedback, AssistantTurn.feedback_note).where(
                AssistantTurn.workspace_uuid == context.workspace_uuid,
                AssistantTurn.account_uuid == context.account_uuid,
                AssistantTurn.conversation_uuid == conversation_uuid,
                AssistantTurn.feedback.is_not(None),
            )
        )
        return {row.uuid: {'rating': row.feedback, 'note': row.feedback_note} for row in result}

    async def give_feedback(self, context, conversation_uuid: str, turn_uuid: str, rating, note) -> dict:
        """The member rates a turn of their own conversation; a null rating takes it back."""
        if context.principal.principal_type != PrincipalType.ACCOUNT or not context.account_uuid:
            raise RecordsError('account_required', 403)
        require_permission(context, Permission.RUNTIME_OPERATE)
        if rating is not None and rating not in RATINGS:
            raise RecordsError('invalid_input')
        note = (note or '').strip()[:MAX_NOTE_CHARS] or None
        result = await self.ap.persistence_mgr.execute_async(
            sa.update(AssistantTurn)
            .where(
                AssistantTurn.uuid == turn_uuid,
                AssistantTurn.workspace_uuid == context.workspace_uuid,
                AssistantTurn.account_uuid == context.account_uuid,
                AssistantTurn.conversation_uuid == conversation_uuid,
            )
            .values(
                feedback=rating,
                feedback_note=note if rating else None,
                feedback_at=_now() if rating else None,
            )
        )
        if result.rowcount != 1:
            raise RecordsError('turn_not_found', 404)
        if rating:
            usage.inc(self.ap, context.workspace_uuid, 'assistant.feedback', rating=rating)
        return {'turn': turn_uuid, 'rating': rating, 'note': note if rating else None}

    async def export(
        self,
        context,
        *,
        since: datetime.datetime | None = None,
        until: datetime.datetime | None = None,
        after: str | None = None,
        limit: int = 100,
    ) -> dict:
        """One page of the Workspace's records, oldest first; every member's conversations."""
        require_permission(context, Permission.WORKSPACE_UPDATE)
        limit = max(1, min(limit, MAX_EXPORT_PAGE))
        conditions = [AssistantTurn.workspace_uuid == context.workspace_uuid]
        if since is not None:
            conditions.append(AssistantTurn.started_at >= _naive(since))
        if until is not None:
            conditions.append(AssistantTurn.started_at < _naive(until))
        if after:
            try:
                stamp, last = after.split('|', 1)
                at = datetime.datetime.fromisoformat(stamp)
            except ValueError as exc:
                raise RecordsError('invalid_cursor') from exc
            conditions.append(
                sa.or_(
                    AssistantTurn.started_at > at,
                    sa.and_(AssistantTurn.started_at == at, AssistantTurn.uuid > last),
                )
            )
        result = await self.ap.persistence_mgr.execute_async(
            sa.select(AssistantTurn)
            .where(*conditions)
            .order_by(AssistantTurn.started_at, AssistantTurn.uuid)
            .limit(limit + 1)
        )
        rows = list(result.mappings())
        more = len(rows) > limit
        rows = rows[:limit]
        cursor = f'{rows[-1]["started_at"].isoformat()}|{rows[-1]["uuid"]}' if more and rows else None
        return {'records': [public_record(row) for row in rows], 'next': cursor}

    async def cleanup(self, workspace_uuid: str, *, now: datetime.datetime | None = None) -> dict:
        """Delete turns and idle conversations older than the Workspace keeps them."""
        days = await self.retention_days(workspace_uuid)
        if days <= 0:
            return {'turns': 0, 'conversations': 0}
        cutoff = (now or _now()) - datetime.timedelta(days=days)
        async with self._tenant_scope(workspace_uuid):
            turns = await self.ap.persistence_mgr.execute_async(
                sa.delete(AssistantTurn).where(
                    AssistantTurn.workspace_uuid == workspace_uuid,
                    AssistantTurn.started_at < cutoff,
                )
            )
            conversations = await self.ap.persistence_mgr.execute_async(
                sa.delete(AssistantConversation).where(
                    AssistantConversation.workspace_uuid == workspace_uuid,
                    AssistantConversation.updated_at < cutoff,
                    AssistantConversation.status != 'running',
                )
            )
        return {'turns': turns.rowcount or 0, 'conversations': conversations.rowcount or 0}


def shared_records(ap) -> AssistantRecords:
    records = getattr(ap, '_application_assistant_records', None)
    if records is None:
        records = ap._application_assistant_records = AssistantRecords(ap)
    return records
