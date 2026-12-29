"""Tenant-scoped scheduled task control service."""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import uuid
from typing import Any

from ....schedule.parser import ScheduleSpec, parse_schedule
from ....schedule.schemas import validate_action_spec
from ....schedule.spi import ScheduledExecutionContext
from ....storage.artifact_references import InputHold
from ....entity.errors.schedule import ScheduleChanged
from ....persistence.repositories.schedule import SchedulerRepository
from ....api.authz import AuthorizationError, Permission, permissions_for_role
from ....api.context import PrincipalType, RequestContext
from ....workspace.errors import WorkspaceNotFoundError
from . import schedule_usage
from .tenant import TenantContext, require_workspace_uuid


# Fields a caller may set on a schedule. Everything else (status, owner,
# circuit/run bookkeeping, versions) is owned by the scheduler itself.
_USER_FIELDS = frozenset(
    {
        'name',
        'description',
        'enabled',
        'schedule_type',
        'type',
        'cron_expression',
        'interval_seconds',
        'run_at',
        'timezone',
        'jitter_seconds',
        'remaining_runs',
        'misfire_policy',
        'concurrency_policy',
        'timeout_seconds',
        'retry_policy',
        'action_spec',
        'action_spec_json',
        'action_type',
    }
)
# Columns a create/update may write after validation.
_STORED_FIELDS = (_USER_FIELDS - {'type', 'retry_policy', 'action_spec'}) | {
    'retry_policy_json',
    'next_run_at',
    'user_overridden_schedule',
}
_PLUGIN_OWNER_FIELDS = frozenset({'owner_type', 'owner_ref', 'owner_key'})
_GROUP_PERMISSIONS = frozenset({Permission.RESOURCE_MANAGE, Permission.RUNTIME_OPERATE})


class _ScheduleDenied(AuthorizationError, PermissionError):
    """Preserve the service's PermissionError contract and map denials to 403 on all transports."""

    error_code = 'permission_denied'


def _user_input(data: dict[str, Any] | None) -> dict[str, Any]:
    data = dict(data or {})
    # Clients historically send the owner of a user-created task; only that
    # value is accepted, the owner is never caller-controlled otherwise.
    if data.get('owner_type') == 'user':
        data.pop('owner_type')
    unknown = sorted(key for key in data if key not in _USER_FIELDS)
    if unknown:
        raise ValueError(f'unsupported schedule fields: {", ".join(unknown)}')
    if 'action_spec_json' in data:
        if 'action_spec' in data:
            raise ValueError('Provide only one action specification')
        data['action_spec'] = data.pop('action_spec_json')
    return data


def _stored(values: dict[str, Any], extra: frozenset[str] = frozenset()) -> dict[str, Any]:
    return {key: value for key, value in values.items() if key in _STORED_FIELDS or key in extra}


def _value(row: Any, key: str, default: Any = None) -> Any:
    return row.get(key, default) if isinstance(row, dict) else getattr(row, key, default)


def _dump(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        data = dict(row)
    else:
        data = {column.name: getattr(row, column.name) for column in row.__table__.columns}
    # The dispatch index is an internal scheduler concern and never part of a
    # tenant API response.
    if str(data.get('created_by') or '').startswith('schedule:'):
        data['created_by'] = None
    if 'action_spec_json' in data:
        data['action_spec'] = data.pop('action_spec_json')
    for key in (
        'created_at',
        'updated_at',
        'archived_at',
        'run_at',
        'next_run_at',
        'last_run_at',
        'scheduled_for',
        'started_at',
        'finished_at',
        'execution_lease_expires_at',
        'circuit_open_until',
    ):
        if isinstance(data.get(key), dt.datetime):
            data[key] = data[key].isoformat()
    if not isinstance(row, dict) and hasattr(row, 'targets'):
        data['targets'] = [_dump(target) for target in (getattr(row, 'targets', None) or [])]
    elif isinstance(data.get('targets'), list):
        data['targets'] = [_dump(target) for target in data['targets']]
    return data


def _datetime(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return value
    return value


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _naive_utc(value: dt.datetime) -> dt.datetime:
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


class ScheduleService:
    def __init__(self, ap: Any, *, repository: SchedulerRepository | Any | None = None):
        self.ap = ap
        shared_repository = getattr(getattr(ap, 'scheduler_mgr', None), 'repository', None)
        self.repository = repository or shared_repository or SchedulerRepository(ap.persistence_mgr)
        configured_max_tasks = getattr(ap, 'schedule_max_tasks', -1)
        self.max_tasks = int(-1 if configured_max_tasks is None else configured_max_tasks)

    async def _audit(
        self,
        workspace_uuid: str,
        operation: str,
        schedule_uuid: str | None = None,
        *,
        outcome: str = 'ok',
        detail: dict[str, Any] | None = None,
    ) -> None:
        """Queue a best-effort mutation audit without affecting the request."""

        service = getattr(self.ap, 'operation_log_service', None) or getattr(
            self.ap, 'workspace_settings_service', None
        )
        if service is None:
            return
        record = getattr(service, 'record_schedule_operation', None) or getattr(service, 'record_operation', None)
        if record is None:
            record = getattr(service, 'record', None)
        if not callable(record):
            return
        try:
            if getattr(record, '__name__', '') == 'record' and hasattr(service, 'effective_level'):
                from ....entity.persistence.operation_log import OPERATION_LEVEL_MUTATION
                from ....operation_trace.service import ActionRule

                level = service.effective_level(workspace_uuid, None)
                if inspect.isawaitable(level):
                    level = await level
                result = record(
                    workspace_uuid,
                    rule=ActionRule(
                        action=f'schedule_{operation}',
                        category='resource',
                        bucket='write',
                        resource_type='scheduled_task',
                    ),
                    level=int(level if level is not None else OPERATION_LEVEL_MUTATION),
                    resource_id=schedule_uuid,
                    outcome=outcome,
                    detail=detail,
                )
            else:
                try:
                    result = record(
                        workspace_uuid,
                        operation=operation,
                        resource_id=schedule_uuid,
                        outcome=outcome,
                        detail=detail,
                    )
                except TypeError:
                    result = record(workspace_uuid, operation, schedule_uuid)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger = getattr(self.ap, 'logger', None)
            if logger is not None:
                logger.debug('Scheduled task audit failed', exc_info=True)

    @staticmethod
    def _spec_for_task(task: Any) -> ScheduleSpec:
        return ScheduleSpec(
            schedule_type=_value(task, 'schedule_type'),
            cron_expression=_value(task, 'cron_expression'),
            interval_seconds=_value(task, 'interval_seconds'),
            run_at=_value(task, 'run_at'),
            timezone=_value(task, 'timezone', 'UTC'),
            task_uuid=_value(task, 'uuid'),
            jitter_seconds=int(_value(task, 'jitter_seconds', 0) or 0),
            remaining_runs=_value(task, 'remaining_runs'),
            misfire_policy=_value(task, 'misfire_policy', 'skip'),
            timeout_seconds=int(_value(task, 'timeout_seconds', 300) or 300),
            retry_policy=_value(task, 'retry_policy_json', {}) or {},
        )

    @staticmethod
    def _schedule_values(data: dict[str, Any], *, now: dt.datetime | None = None) -> dict[str, Any]:
        values = dict(data)
        if 'run_at' in values:
            values['run_at'] = _datetime(values['run_at'])
        action = values.pop('action_spec', values.pop('action_spec_json', None))
        if action is None:
            raise ValueError('action_spec is required')
        validated = validate_action_spec(action)
        action_type = values.get('action_type', validated.type)
        if action_type != validated.type:
            raise ValueError('action_type does not match action_spec.type')
        values['action_type'] = action_type
        values['action_spec_json'] = validated.model_dump(mode='json')
        for field in ('sandbox_scope', 'sandbox_group', 'retrieval_query', 'memory_scope'):
            if values['action_spec_json'].get(field) is None:
                values['action_spec_json'].pop(field, None)
        if not values['action_spec_json'].get('requested_tool_sources'):
            values['action_spec_json'].pop('requested_tool_sources', None)
        values.setdefault('name', '')
        if not values['name']:
            raise ValueError('name is required')
        values.setdefault('schedule_type', values.get('type'))
        values.pop('type', None)
        if not values.get('schedule_type'):
            raise ValueError('schedule_type is required')
        spec = parse_schedule(
            {
                key: values.get(key)
                for key in (
                    'schedule_type',
                    'cron_expression',
                    'interval_seconds',
                    'run_at',
                    'timezone',
                    'task_uuid',
                    'jitter_seconds',
                    'remaining_runs',
                    'misfire_policy',
                    'timeout_seconds',
                    'retry_policy',
                )
                if key in values
            },
            now=now or dt.datetime.now(dt.timezone.utc),
        )
        values['schedule_type'] = spec.schedule_type
        values['timezone'] = spec.timezone
        values['next_run_at'] = spec.next_run(dt.datetime.now(dt.timezone.utc))
        values.pop('retry_policy', None)
        values['retry_policy_json'] = dict(spec.retry_policy)
        if spec.schedule_type == 'cron':
            values['cron_expression'] = spec.cron_expression
        elif spec.schedule_type == 'interval':
            values['interval_seconds'] = spec.interval_seconds
        else:
            values['run_at'] = spec.run_at
        return values

    async def list_schedules(
        self,
        context: TenantContext,
        status: str | None = None,
        owner_type: str | None = None,
        action_type: str | None = None,
        include_archived: bool = False,
    ) -> list[dict]:
        workspace_uuid = require_workspace_uuid(context)
        rows = await self.repository.list_tasks(workspace_uuid, include_archived=include_archived)
        return [
            self._schedule_view(context, row)
            for row in rows
            if (status is None or _value(row, 'status') == status)
            and (owner_type is None or _value(row, 'owner_type') == owner_type)
            and (action_type is None or _value(row, 'action_type') == action_type)
        ]

    async def get_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        row = await self.repository.get_task(require_workspace_uuid(context), schedule_uuid)
        return self._schedule_view(context, row) if row is not None else None

    def _file_change(self, context, *, retiring=False):
        """Update independent file holds in the same transaction as the task."""

        async def save(uow, task):
            ids = task.action_spec_json.get('artifact_ids') or []
            if ids or not retiring:
                await self.ap.artifact_service.replace_input_holds(
                    uow, context, InputHold.task(task.uuid), [] if retiring else ids
                )

        return save

    async def archive_plugin_tasks(self, uow, context, installation_uuid: str) -> None:
        from ....core.task_boundary import create_detached_task

        notify = await self.repository.archive_plugin_tasks(
            uow,
            context.workspace_uuid,
            installation_uuid,
            creator=f'schedule:plugin:{installation_uuid}',
            dependent=lambda task: bool(task.action_spec_json.get('artifact_ids')),
            before_commit=self._file_change(context, retiring=True),
        )
        if notify:
            # The plugin transaction may have joined a longer-lived caller transaction.
            create_detached_task(
                notify(), after_commit_manager=self.ap.persistence_mgr, workspace_uuid=context.workspace_uuid
            )

    async def create_schedule(self, context: TenantContext, schedule_data: dict) -> dict:
        workspace_uuid = require_workspace_uuid(context)
        max_tasks = self.max_tasks
        try:
            from .workspace_limits import workspace_limits

            limits = await workspace_limits(self.ap, workspace_uuid)
            configured = limits.get('max_scheduled_tasks', limits.get('schedules.max'))
            if configured is not None:
                max_tasks = int(configured)
        except (ImportError, TypeError, ValueError):
            pass
        # Reminders people set in chats have their own limits.
        configured_tasks = [
            row
            for row in await self.list_schedules(context, include_archived=False)
            if row.get('owner_type') != 'conversation'
        ]
        if max_tasks >= 0 and len(configured_tasks) >= max_tasks:
            raise ValueError(f'Maximum number of schedules ({max_tasks}) reached')
        data = _user_input(schedule_data)
        if not data.get('timezone'):
            data['timezone'] = await self._workspace_timezone(workspace_uuid)
        values = _stored(self._schedule_values(data))
        self._pin_caller_plugin(context, values)
        await self._check_conversation(context, values)
        action = values['action_spec_json']
        if values['action_type'] == 'agent' or action.get('sandbox_scope') or action.get('sandbox_group'):
            # Keep the trusted creator outside the client-controlled action.
            values['created_by'] = self._agent_creator(context)
        self._check_action_creator(context, action, values.get('created_by'))
        row = await self.repository.create_task(
            workspace_uuid, values, before_commit=self._file_change(context) if action.get('artifact_ids') else None
        )
        await self._audit(workspace_uuid, 'create', _value(row, 'uuid'))
        schedule_usage.task_changed(self.ap, context, workspace_uuid, 'create', row)
        return self._schedule_view(context, row)

    async def _workspace_timezone(self, workspace_uuid: str) -> str:
        from ....i18n.workspace import get_workspace_timezone

        return await get_workspace_timezone(self.ap, workspace_uuid)

    @staticmethod
    def _can_manage_sandbox(context: TenantContext) -> bool:
        return bool(
            isinstance(context, RequestContext)
            and context.principal.principal_type is PrincipalType.ACCOUNT
            and context.principal.account_uuid
            and not context.principal.run_id
            and not context.principal.processor_uuid
            and not context.principal.actor_account_uuid
            and not context.principal.support_session_id
            and _GROUP_PERMISSIONS <= context.workspace.permissions
        )

    @classmethod
    def _can_group(cls, context: TenantContext, creator: str | None) -> bool:
        return cls._can_manage_sandbox(context) and creator == cls._agent_creator(context)

    @classmethod
    def _schedule_view(cls, context: TenantContext, row: Any) -> dict:
        data = _dump(row)
        action = data.get('action_spec') or {}
        if action.get('artifact_ids') and not (
            _value(row, 'created_by') and cls._agent_creator(context) == _value(row, 'created_by')
        ):
            data['action_spec'] = dict(action, artifact_ids=[])
        if action.get('type') == 'agent' or action.get('sandbox_group'):
            can_edit = cls._can_group(context, _value(row, 'created_by'))
            if can_edit or action.get('sandbox_group'):
                data['can_edit_sandbox_group'] = can_edit
        return data

    @classmethod
    def _check_action_creator(cls, context: TenantContext, action: dict, creator: str | None) -> None:
        if action.get('artifact_ids') and (not creator or creator != cls._agent_creator(context)):
            raise _ScheduleDenied('Only the task creator can select file inputs')
        if action.get('sandbox_scope') and not (creator or '').startswith('schedule:plugin:'):
            raise _ScheduleDenied('Only plugin-created isolated schedules can request a sandbox scope')
        if action.get('sandbox_group') and not cls._can_group(context, creator):
            raise _ScheduleDenied('Only the creating member with runtime permission can use this sandbox group')

    async def resolve_member_sandbox(self, context: ScheduledExecutionContext, group: str) -> str:
        """Recheck the creator at dispatch, including delayed and retried executions."""
        if not context.is_member_task or not context.workspace_uuid:
            raise PermissionError('A sandbox group requires a member schedule')
        _, account_uuid = context.author
        account = await self.ap.user_service.get_user_by_uuid(account_uuid)
        if account is None or account.status != 'active':
            raise PermissionError('Scheduled sandbox member unavailable')
        try:
            access = await self.ap.workspace_collaboration_service.resolve_account_workspace(
                account_uuid, context.workspace_uuid
            )
        except WorkspaceNotFoundError as exc:
            raise PermissionError('Scheduled sandbox membership unavailable') from exc
        if (
            access.workspace.uuid != context.workspace_uuid
            or access.membership.account_uuid != account_uuid
            or not _GROUP_PERMISSIONS <= permissions_for_role(access.membership.role)
        ):
            raise PermissionError('Scheduled sandbox permission unavailable')
        # Keep member names separate from plugin-local labels, even for identical IDs.
        identity = f'member\0{context.workspace_uuid}\0{account_uuid}\0{group}'
        return 'scheduled-' + hashlib.sha256(identity.encode()).hexdigest()

    @staticmethod
    def _agent_creator(context: TenantContext) -> str | None:
        """Only an authenticated member can grant an isolated run native Agent tools."""
        if not isinstance(context, RequestContext):
            return None
        caller = context.principal
        if caller.support_session_id or caller.actor_account_uuid or caller.processor_uuid:
            return None
        if caller.principal_type is PrincipalType.PLUGIN and caller.installation_uuid:
            return f'schedule:plugin:{caller.installation_uuid}'
        if caller.run_id:
            return None
        if caller.principal_type is PrincipalType.API_KEY and caller.api_key_uuid:
            try:
                if str(uuid.UUID(caller.api_key_uuid)) == caller.api_key_uuid:
                    return f'schedule:api_key:{caller.api_key_uuid}'
            except ValueError:
                return None
        if caller.principal_type is PrincipalType.ACCOUNT and caller.account_uuid:
            return f'schedule:member:{caller.account_uuid}'
        return None

    @staticmethod
    def _instruction_author(context: TenantContext) -> str:
        """Who wrote a conversation task's instruction, from the caller, never from input."""
        if not isinstance(context, RequestContext):
            return 'member'
        kind = context.principal.principal_type
        if kind in (PrincipalType.PLUGIN, PrincipalType.PROCESSOR):
            return 'agent'
        if kind is PrincipalType.PUBLIC_BOT:
            return 'end_user'
        return 'member'

    async def _check_conversation(self, context: TenantContext, values: dict[str, Any], previous: Any = None) -> None:
        """A conversation task must name an existing bot and, when fixed, an existing Agent."""
        action = values.get('action_spec_json')
        if not isinstance(action, dict) or action.get('type') != 'conversation':
            return
        previous = previous if isinstance(previous, dict) and previous.get('type') == 'conversation' else {}
        if previous.get('instruction') == action.get('instruction') and previous.get('instruction_author'):
            # Changing the time of a task does not make someone else's words one's own.
            action['instruction_author'] = previous['instruction_author']
        else:
            action['instruction_author'] = self._instruction_author(context)
        # Reminder facts come from the run that created it, never from input.
        if previous.get('reminder'):
            action['reminder'] = previous['reminder']
        else:
            action.pop('reminder', None)
        bot_service = getattr(self.ap, 'bot_service', None)
        if bot_service is not None and callable(getattr(bot_service, 'get_bot', None)):
            bot = bot_service.get_bot(context, action['bot_uuid'], include_secret=False)
            if inspect.isawaitable(bot):
                bot = await bot
            if bot is None:
                raise ValueError('bot not found')
        processor = action.get('processor') or {}
        if processor.get('mode') == 'agent':
            agent_service = getattr(self.ap, 'agent_service', None)
            if agent_service is not None and callable(getattr(agent_service, 'get_agent', None)):
                agent = agent_service.get_agent(context, processor['agent_uuid'])
                if inspect.isawaitable(agent):
                    agent = await agent
                # An unchanged processor may be gone: a reminder then follows the route.
                if processor != previous.get('processor') and (
                    not agent or agent.get('kind') not in {'agent', 'event_processor'}
                ):
                    raise ValueError('agent not found')
        if processor.get('mode') == 'pipeline' and processor != previous.get('processor'):
            pipeline_service = getattr(self.ap, 'pipeline_service', None)
            if pipeline_service is not None and not await pipeline_service.get_pipeline(
                context, processor['pipeline_uuid']
            ):
                raise ValueError('chat not found')

    @staticmethod
    def _pin_caller_plugin(context: TenantContext, values: dict[str, Any]) -> None:
        """A plugin may only schedule its own handlers, never another plugin's."""
        if not isinstance(context, RequestContext) or context.principal.principal_type is not PrincipalType.PLUGIN:
            return
        action = values.get('action_spec_json')
        if not isinstance(action, dict) or action.get('type') != 'plugin_handler':
            return
        own = str(context.principal.installation_uuid or '').strip()
        if not own or action.get('installation_uuid') != own:
            raise PermissionError('plugins can only schedule their own handlers')

    async def update_schedule(
        self, context: TenantContext, schedule_uuid: str, schedule_data: dict, *, expected_revision: str | None = None
    ) -> dict | None:
        existing = await self.repository.get_task(require_workspace_uuid(context), schedule_uuid)
        if existing is None:
            return None
        self._guard_task(context, existing, editing=True)
        if expected_revision is not None and expected_revision != str(_value(existing, 'schedule_version')):
            raise ScheduleChanged('Schedule changed during editing')
        values = _user_input(schedule_data)
        replacing_action = 'action_spec' in values
        if any(key in values for key in _USER_FIELDS - {'name', 'description', 'enabled'}):
            merged = _dump(existing)
            merged['retry_policy'] = merged.pop('retry_policy_json', None) or {}
            merged.update(values)
            values = self._schedule_values(merged)
        values = _stored(values)
        self._pin_caller_plugin(context, values)
        await self._check_conversation(context, values, _value(existing, 'action_spec_json'))
        # Never retain an earlier principal's authority across edits or action type changes.
        creator = _value(existing, 'created_by')
        if creator and creator.startswith('schedule:') and creator != self._agent_creator(context):
            values['created_by'] = None
        action = values.get('action_spec_json') or {}
        self._check_action_creator(context, action, values.get('created_by', creator))
        change_inputs = replacing_action and (
            action.get('artifact_ids') or (_value(existing, 'action_spec_json') or {}).get('artifact_ids')
        )
        if (
            any(
                key in schedule_data
                for key in ('schedule_type', 'type', 'cron_expression', 'interval_seconds', 'run_at', 'timezone')
            )
            and _value(existing, 'owner_type') == 'plugin'
        ):
            values['user_overridden_schedule'] = True
        workspace_uuid = require_workspace_uuid(context)
        row = await self.repository.update_task(
            workspace_uuid,
            schedule_uuid,
            values,
            expected_version=_value(existing, 'schedule_version'),
            before_commit=self._file_change(context) if change_inputs else None,
        )
        if row is not None:
            await self._audit(workspace_uuid, 'update', schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'update', row)
        return self._schedule_view(context, row) if row is not None else None

    @classmethod
    def _guard_task(cls, context: TenantContext, task: Any, *, editing: bool = False) -> None:
        # Even a metadata edit must not strip the trusted creator from a shared task.
        action = _value(task, 'action_spec_json') or {}
        creator = _value(task, 'created_by')
        cls._check_action_creator(context, action, creator)
        if action.get('sandbox_scope'):
            if not editing and cls._can_manage_sandbox(context):
                return
            if not (creator or '').startswith('schedule:plugin:') or cls._agent_creator(context) != creator:
                raise _ScheduleDenied('Only the creating plugin can modify this sandbox task')

    @staticmethod
    def _plugin_owner(context: TenantContext) -> tuple[str, str]:
        if not isinstance(context, RequestContext):
            raise PermissionError('Plugin installation context is required')
        principal = context.principal
        if principal.principal_type is not PrincipalType.PLUGIN or principal.run_id is not None:
            raise PermissionError('schedule.self operations are only available to the plugin itself')
        installation_uuid = str(principal.installation_uuid or '').strip()
        if not installation_uuid:
            raise PermissionError('Plugin installation context is required')
        return context.workspace_uuid, installation_uuid

    async def _self_task(self, context: TenantContext, key: str):
        workspace_uuid, installation_uuid = self._plugin_owner(context)
        key = str(key).strip()
        if not key or len(key) > 128:
            raise ValueError('key must be a non-empty string of at most 128 characters')
        getter = getattr(self.repository, 'get_task_by_owner_key', None)
        if not callable(getter):
            raise RuntimeError('scheduler repository does not support plugin-owned schedules')
        row = getter(workspace_uuid, 'plugin', installation_uuid, key)
        return workspace_uuid, installation_uuid, await row if inspect.isawaitable(row) else row

    @staticmethod
    def _plugin_schedule_data(installation_uuid: str, key: str, schedule_data: dict) -> dict:
        data = dict(schedule_data or {})
        nested = data.pop('schedule', None)
        if isinstance(nested, dict):
            data = {**nested, **data}
        data['owner_type'] = 'plugin'
        data['owner_ref'] = installation_uuid
        data['owner_key'] = key
        data.setdefault('name', key)
        action = data.get('action_spec') or data.get('action_spec_json')
        if action is None:
            handler_key = str(data.pop('handler_key', key)).strip()
            action = {
                'type': 'plugin_handler',
                'installation_uuid': installation_uuid,
                'handler_key': handler_key,
                'payload': data.pop('payload', {}),
            }
        else:
            action = dict(action)
            if action.get('type') != 'plugin_handler':
                raise ValueError('plugin schedules must use a plugin_handler action')
            action['installation_uuid'] = installation_uuid
        data['action_spec'] = action
        data['action_type'] = 'plugin_handler'
        return data

    async def upsert_self_schedule(self, context: TenantContext, key: str, schedule_data: dict) -> dict:
        workspace_uuid, installation_uuid, existing = await self._self_task(context, key)
        data = self._plugin_schedule_data(installation_uuid, key, schedule_data)
        if existing is None:
            if not data.get('timezone'):
                data['timezone'] = await self._workspace_timezone(workspace_uuid)
            row = await self.repository.create_task(
                workspace_uuid, _stored(self._schedule_values(data), _PLUGIN_OWNER_FIELDS)
            )
        else:
            merged = _dump(existing)
            merged['retry_policy'] = merged.pop('retry_policy_json', None) or {}
            merged.update(data)
            values = _stored(self._schedule_values(merged))
            if _value(existing, 'user_overridden_schedule'):
                for field in (
                    'schedule_type',
                    'cron_expression',
                    'interval_seconds',
                    'run_at',
                    'timezone',
                    'jitter_seconds',
                    'remaining_runs',
                    'misfire_policy',
                    'concurrency_policy',
                    'next_run_at',
                ):
                    if field in merged:
                        values[field] = _value(existing, field)
                values['user_overridden_schedule'] = True
            row = await self.repository.update_task(workspace_uuid, _value(existing, 'uuid'), values)
        await self._audit(workspace_uuid, 'self_upsert', _value(row, 'uuid'))
        if existing is None:
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'create', row)
        return _dump(row)

    async def schedule_once_self_schedule(self, context: TenantContext, key: str, schedule_data: dict) -> dict:
        data = dict(schedule_data or {})
        data['schedule_type'] = 'once'
        return await self.upsert_self_schedule(context, key, data)

    async def list_self_schedules(self, context: TenantContext, status: str | None = None) -> list[dict]:
        workspace_uuid, installation_uuid = self._plugin_owner(context)
        rows = await self.repository.list_tasks(workspace_uuid, include_archived=False)
        return [
            _dump(row)
            for row in rows
            if _value(row, 'owner_type') == 'plugin'
            and _value(row, 'owner_ref') == installation_uuid
            and (status is None or _value(row, 'status') == status)
        ]

    async def get_self_schedule(self, context: TenantContext, key: str) -> dict | None:
        _, _, row = await self._self_task(context, key)
        return _dump(row) if row is not None else None

    async def pause_self_schedule(self, context: TenantContext, key: str) -> dict | None:
        workspace_uuid, _, row = await self._self_task(context, key)
        if row is None:
            return None
        paused = await self.repository.pause_task(workspace_uuid, row.uuid)
        schedule_usage.task_changed(self.ap, context, workspace_uuid, 'pause', paused)
        return _dump(paused)

    async def resume_self_schedule(
        self, context: TenantContext, key: str, run_at: dt.datetime | None = None
    ) -> dict | None:
        workspace_uuid, _, row = await self._self_task(context, key)
        if row is None:
            return None
        return await self.resume_schedule(context, row.uuid, run_at)

    async def delete_self_schedule(self, context: TenantContext, key: str) -> bool:
        workspace_uuid, _, row = await self._self_task(context, key)
        if row is None:
            return False
        deleted = await self.repository.delete_task(workspace_uuid, row.uuid)
        if deleted:
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'delete', row)
        return deleted

    async def trigger_self_schedule(self, context: TenantContext, key: str) -> dict | None:
        workspace_uuid, _, row = await self._self_task(context, key)
        if row is None:
            return None
        return await self.trigger_schedule(context, row.uuid)

    async def preview_self_schedule(self, context: TenantContext, schedule_data: dict, count: int = 5) -> dict:
        _, installation_uuid = self._plugin_owner(context)
        data = self._plugin_schedule_data(
            installation_uuid, str(schedule_data.get('owner_key') or 'preview'), schedule_data
        )
        return await self.preview_schedule(context, data, count)

    async def pause_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        workspace_uuid = require_workspace_uuid(context)
        row = await self.repository.pause_task(workspace_uuid, schedule_uuid)
        if row is not None:
            await self._audit(workspace_uuid, 'pause', schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'pause', row)
        return self._schedule_view(context, row) if row is not None else None

    async def resume_schedule(
        self, context: TenantContext, schedule_uuid: str, run_at: dt.datetime | None = None
    ) -> dict | None:
        workspace_uuid = require_workspace_uuid(context)
        existing = await self.repository.get_task(workspace_uuid, schedule_uuid)
        if existing is None:
            return None
        self._guard_task(context, existing)
        if _value(existing, 'status') == 'archived':
            raise ValueError('archived schedules cannot be resumed')
        now = _utc_now()
        now_naive = _naive_utc(now)
        schedule_type = _value(existing, 'schedule_type')
        requested_run_at = _datetime(run_at)
        if requested_run_at is not None:
            if not isinstance(requested_run_at, dt.datetime):
                raise ValueError('run_at must be a datetime')
            requested_run_at = _naive_utc(requested_run_at)
            if requested_run_at <= now_naive:
                raise ValueError('run_at must be in the future')
        if schedule_type == 'once':
            due = requested_run_at if requested_run_at is not None else _datetime(_value(existing, 'run_at'))
            due = _naive_utc(due) if isinstance(due, dt.datetime) else due
            if due is None or due <= now_naive:
                raise ValueError('expired once schedules require a new run_at')
            kwargs: dict[str, Any] = {'next_run_at': due}
            if requested_run_at is not None:
                kwargs['run_at'] = requested_run_at
        else:
            next_run_at = self._spec_for_task(existing).next_task_run(_value(existing, 'owner_type'), now)
            if next_run_at is None:
                raise ValueError('schedule has no future occurrence')
            kwargs = {'next_run_at': next_run_at}
        row = await self.repository.resume_task(
            workspace_uuid, schedule_uuid, expected_version=_value(existing, 'schedule_version'), **kwargs
        )
        if row is not None:
            await self._audit(workspace_uuid, 'resume', schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'resume', row)
        return self._schedule_view(context, row) if row is not None else None

    async def archive_schedule(self, context: TenantContext, schedule_uuid: str) -> dict | None:
        workspace_uuid = require_workspace_uuid(context)
        row = await self.repository.archive_task(
            workspace_uuid,
            schedule_uuid,
            reason='user_archived',
            before_commit=self._file_change(context, retiring=True),
        )
        if row is not None:
            await self._audit(workspace_uuid, 'archive', schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'archive', row)
        return self._schedule_view(context, row) if row is not None else None

    async def delete_schedule(self, context: TenantContext, schedule_uuid: str) -> bool:
        workspace_uuid = require_workspace_uuid(context)
        existing = await self.repository.get_task(workspace_uuid, schedule_uuid)
        deleted = await self.repository.delete_task(
            workspace_uuid, schedule_uuid, before_commit=self._file_change(context, retiring=True)
        )
        if deleted:
            await self._audit(workspace_uuid, 'delete', schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'delete', existing)
        return deleted

    async def preview_schedule(self, context: TenantContext, schedule_data: dict, count: int = 5) -> dict:
        del context
        values = dict(schedule_data)
        values.setdefault('schedule_type', values.pop('type', None))
        if not values.get('schedule_type'):
            raise ValueError('schedule_type is required')
        spec_values = {
            'schedule_type': values['schedule_type'],
            'cron_expression': values.get('cron_expression', values.get('cron')),
            'interval_seconds': values.get('interval_seconds'),
            'run_at': _datetime(values.get('run_at')),
            'timezone': values.get('timezone', 'UTC'),
            'jitter_seconds': values.get('jitter_seconds', 0),
            'remaining_runs': values.get('remaining_runs'),
            'misfire_policy': values.get('misfire_policy', 'skip'),
            'timeout_seconds': values.get('timeout_seconds', 300),
        }
        spec = ScheduleSpec(**spec_values, task_uuid=values.get('uuid'))
        now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
        return {
            'next_runs': [item.isoformat() for item in spec.preview_next_runs(count, now=now)],
            'warning': spec.last_calculation_warning,
        }

    async def trigger_schedule(
        self, context: TenantContext, schedule_uuid: str, *, idempotency_key: str | None = None
    ) -> dict:
        workspace_uuid = require_workspace_uuid(context)
        task = await self.repository.get_task(workspace_uuid, schedule_uuid)
        if task is None:
            return None
        self._guard_task(context, task)
        author = self._agent_creator(context)
        if str(_value(task, 'created_by') or '').startswith('schedule:member:') and not (author or '').startswith(
            'schedule:member:'
        ):
            raise PermissionError('A member must trigger a member-authored Agent schedule')
        occurrence_key = None
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 128:
                raise ValueError('Expected an idempotency key of 1 to 128 characters')
            if not author:
                raise _ScheduleDenied('A stable caller identity is required for keyed triggers')
            scope = f'{workspace_uuid}\0{schedule_uuid}\0{author}\0{idempotency_key}'
            occurrence_key = 'manual:' + hashlib.sha256(scope.encode()).hexdigest()
        run = await self.repository.trigger_task(
            workspace_uuid,
            schedule_uuid,
            expected_version=_value(task, 'schedule_version'),
            occurrence_key=occurrence_key,
        )
        if _value(run, '_replayed', False):
            return _dump(run)
        if run is not None and _value(run, 'status') == 'running':
            scheduler = self.ap.scheduler_mgr
            if callable(getattr(scheduler, 'start_run', None)):
                # Manual triggers return immediately, progress is read from the run list.
                scheduler.start_run(run, task)
            else:
                result = await scheduler.execute_run(run, task)
                run = await self.repository.get_run(workspace_uuid, schedule_uuid, _value(run, 'uuid')) or run
                if _value(run, 'status') == 'running' and result is not None:
                    run = dict(_dump(run), status=_value(result, 'status', 'failed'))
        if run is not None:
            await self._audit(workspace_uuid, 'trigger', schedule_uuid, detail={'run_uuid': _value(run, 'uuid')})
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'trigger', task)
        return _dump(run) if run is not None else None

    async def list_runs(self, context: TenantContext, schedule_uuid: str, limit: int = 50) -> list[dict]:
        rows = await self.repository.list_runs(require_workspace_uuid(context), schedule_uuid, limit=limit)
        result = [_dump(row) for row in rows]
        runs = {item['agent_run_id'] for item in result if item.get('agent_run_id')}
        if runs:
            outputs = await self.ap.artifact_service.published_outputs(context, runs)
            for item in result:
                if keys := outputs.get(item.get('agent_run_id')):
                    item['output_artifact_ids'] = keys
        return result

    async def cancel_run(self, context: TenantContext, schedule_uuid: str, run_uuid: str) -> dict | None:
        method = getattr(self.repository, 'cancel_run', None)
        if not callable(method):
            return None
        row = method(require_workspace_uuid(context), schedule_uuid, run_uuid)
        row = await row if inspect.isawaitable(row) else row
        if row is not None:
            stop = getattr(getattr(self.ap, 'scheduler_mgr', None), 'cancel_run', None)
            if callable(stop):
                stop(run_uuid)
            await self._audit(
                require_workspace_uuid(context),
                'cancel_run',
                schedule_uuid,
                detail={'run_uuid': run_uuid},
            )
            workspace_uuid = require_workspace_uuid(context)
            task = await self.repository.get_task(workspace_uuid, schedule_uuid)
            schedule_usage.task_changed(self.ap, context, workspace_uuid, 'cancel_run', task)
        return _dump(row) if row is not None else None

    # Short names are convenient for direct callers and preserve the service
    # naming used by the Application API bindings.
    list = list_schedules
    get = get_schedule
    create = create_schedule
    update = update_schedule
    pause = pause_schedule
    resume = resume_schedule
    archive = archive_schedule
    delete = delete_schedule
    preview = preview_schedule
    trigger = trigger_schedule
    runs = list_runs
    run_cancel = cancel_run


__all__ = ['ScheduleService']
