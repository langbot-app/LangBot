"""Reminders of one chat as Unified API operations.

They are run-scoped: a running Agent or Chat acts on the conversation of its
own run, which the Host froze, and can name no other. Members manage existing
reminders of any chat but create none.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field

from ..authz import Permission
from ..context import PrincipalType
from .contracts import ApplicationAPIError, ApplicationAPIException, Input, Operation

RUN_OPERATIONS = frozenset({'schedule.reminder.create', 'schedule.reminder.list', 'schedule.reminder.cancel'})


class ReminderCreate(Input):
    instruction: str = Field(min_length=1, max_length=2000)
    at: str | None = None
    after: str | None = None
    every_minutes: int | None = Field(default=None, ge=1, le=525600)
    cron: str | None = None
    timezone: str | None = None
    user_request_excerpt: str | None = Field(default=None, max_length=200)
    allow_skip: bool = True
    max_fires: int | None = Field(default=None, ge=1, le=100000)
    expires_at: str | None = None


class ReminderList(Input):
    bot_uuid: str | None = None
    conversation_id: str | None = None


class ReminderCancel(Input):
    reminder_id: str = Field(min_length=3, max_length=64)


def _service(ap):
    from ..http.service.schedule_reminder import ReminderService

    return ReminderService(ap)


def _in_run(context) -> bool:
    return context.principal.principal_type == PrincipalType.PROCESSOR


async def _scope(ap, context):
    principal = context.principal
    return await _service(ap).scope_for_run(
        context.workspace_uuid, principal.run_id, processor_uuid=principal.processor_uuid
    )


def _guard(handler):
    async def run(ap, context, payload):
        from ..http.service.schedule_reminder import ReminderDenied

        try:
            return await handler(ap, context, payload)
        except ReminderDenied as exc:
            raise ApplicationAPIException(ApplicationAPIError('reminder_denied', str(exc), 403)) from exc
        except ValueError as exc:
            raise ApplicationAPIException(ApplicationAPIError('invalid_input', str(exc), 400)) from exc

    return run


@_guard
async def create(ap, context, payload: ReminderCreate) -> dict[str, Any]:
    scope = await _scope(ap, context)
    result = {'reminder': await _service(ap).create(scope, **payload.model_dump())}
    delivery = await _delivery(ap, context, scope.bot_uuid)
    if delivery is not None:
        # The model tells the user when the platform may not let the reminder through.
        result['delivery'] = delivery
    return result


async def _delivery(ap, context, bot_uuid: str) -> dict[str, Any] | None:
    from ...platform.proactive import proactive_summary

    try:
        bot = await ap.platform_mgr.get_bot_by_uuid(context, bot_uuid)
    except Exception:
        return None
    if bot is None:
        return None
    summary = proactive_summary(getattr(bot.bot_entity, 'adapter', None))
    if summary['level'] != 'limited':
        return None
    return {
        'proactive_messages': 'limited',
        'notes': summary['notes'],
        'advice': 'Tell the user briefly that this platform may not deliver the reminder outside these limits.',
    }


@_guard
async def list_reminders(ap, context, payload: ReminderList) -> dict[str, Any]:
    if _in_run(context):
        if payload.bot_uuid is not None or payload.conversation_id is not None:
            raise ValueError('A run can only list the reminders of its own chat')
        return {'reminders': await _service(ap).list(await _scope(ap, context))}
    return {
        'reminders': await _service(ap).list_for_workspace(
            context.workspace_uuid, payload.bot_uuid, payload.conversation_id
        )
    }


@_guard
async def cancel(ap, context, payload: ReminderCancel) -> dict[str, Any]:
    if _in_run(context):
        return {'cancelled': await _service(ap).cancel(await _scope(ap, context), payload.reminder_id)}
    from ..http.service.schedule_usage import by

    return {
        'cancelled': await _service(ap).cancel_for_workspace(
            context.workspace_uuid, payload.reminder_id, by=by(context)
        )
    }


def operations() -> list[Operation]:
    members = frozenset(
        {PrincipalType.ACCOUNT, PrincipalType.API_KEY, PrincipalType.SUPPORT_ADMIN, PrincipalType.PROCESSOR}
    )
    return [
        Operation(
            'schedule.reminder.create',
            Permission.RESOURCE_MANAGE,
            create,
            ReminderCreate,
            dict,
            True,
            principals=frozenset({PrincipalType.PROCESSOR}),
            authorization_order='permission_first',
        ),
        Operation(
            'schedule.reminder.list',
            Permission.RESOURCE_VIEW,
            list_reminders,
            ReminderList,
            dict,
            principals=members,
            authorization_order='permission_first',
        ),
        Operation(
            'schedule.reminder.cancel',
            Permission.RESOURCE_MANAGE,
            cancel,
            ReminderCancel,
            dict,
            True,
            principals=members,
            authorization_order='permission_first',
        ),
    ]


__all__ = ['RUN_OPERATIONS', 'operations']
