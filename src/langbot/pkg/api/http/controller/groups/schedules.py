"""HTTP routes for scheduled task administration."""

from __future__ import annotations

import quart

from ...authz import Permission
from ...context import RequestContext
from .....persistence.repositories.schedule import ScheduleChanged
from .. import group


@group.group_class('schedules', '/api/v1/schedules')
class SchedulesRouterGroup(group.RouterGroup):
    async def initialize(self) -> None:
        service = self.ap.schedule_service

        auth = group.AuthType.USER_TOKEN_OR_API_KEY

        async def guarded(call, *, require_task=False):
            """Invalid input is the caller's error (400), not a server failure."""
            try:
                data = await call
                if require_task and data is None:
                    return self.http_status(404, 'not_found', 'Schedule not found')
                return self.success(data=data)
            except PermissionError as exc:
                return self.http_status(403, 'permission_denied', str(exc))
            except ScheduleChanged as exc:
                return self.http_status(409, 'config_conflict', str(exc))
            except ValueError as exc:
                return self.http_status(400, 'invalid_input', str(exc))

        @self.route('', methods=['GET'], auth_type=auth, permission=Permission.RESOURCE_VIEW)
        async def list_schedules(request_context: RequestContext):
            args = quart.request.args
            result = await service.list_schedules(
                request_context,
                status=args.get('status'),
                owner_type=args.get('owner_type'),
                action_type=args.get('action_type'),
                include_archived=args.get('include_archived', '').lower() == 'true',
            )
            return self.success(data={'schedules': result})

        @self.route('', methods=['POST'], auth_type=auth, permission=Permission.RESOURCE_MANAGE)
        async def create_schedule(request_context: RequestContext):
            return await guarded(service.create_schedule(request_context, await quart.request.get_json()))

        @self.route('/preview', methods=['POST'], auth_type=auth, permission=Permission.RESOURCE_VIEW)
        async def preview_schedule(request_context: RequestContext):
            payload = await quart.request.get_json() or {}
            return await guarded(service.preview_schedule(request_context, payload, int(payload.get('count', 5))))

        @self.route('/<schedule_uuid>', methods=['GET'], auth_type=auth, permission=Permission.RESOURCE_VIEW)
        async def get_schedule(schedule_uuid: str, request_context: RequestContext):
            return self.success(data=await service.get_schedule(request_context, schedule_uuid))

        @self.route('/<schedule_uuid>', methods=['PUT'], auth_type=auth, permission=Permission.RESOURCE_MANAGE)
        async def update_schedule(schedule_uuid: str, request_context: RequestContext):
            expected = quart.request.headers.get('X-LangBot-Config-Revision')
            options = {'expected_revision': expected} if expected is not None else {}
            return await guarded(
                service.update_schedule(request_context, schedule_uuid, await quart.request.get_json(), **options),
                require_task=True,
            )

        @self.route('/<schedule_uuid>', methods=['DELETE'], auth_type=auth, permission=Permission.RESOURCE_MANAGE)
        async def delete_schedule(schedule_uuid: str, request_context: RequestContext):
            return self.success(data={'deleted': await service.delete_schedule(request_context, schedule_uuid)})

        for action, method in (
            ('pause', service.pause_schedule),
            ('resume', service.resume_schedule),
            ('archive', service.archive_schedule),
            ('trigger', service.trigger_schedule),
        ):

            async def action_route(schedule_uuid: str, request_context: RequestContext, _method=method, _action=action):
                payload = await quart.request.get_json(silent=True) or {}
                if _action == 'trigger':
                    return await guarded(
                        _method(
                            request_context, schedule_uuid, idempotency_key=quart.request.headers.get('Idempotency-Key')
                        )
                    )
                if _action == 'resume':
                    return await guarded(_method(request_context, schedule_uuid, payload.get('run_at')))
                return await guarded(_method(request_context, schedule_uuid))

            self.route(
                f'/<schedule_uuid>/{action}', methods=['POST'], auth_type=auth, permission=Permission.RESOURCE_MANAGE
            )(action_route)

        @self.route('/<schedule_uuid>/runs', methods=['GET'], auth_type=auth, permission=Permission.RESOURCE_VIEW)
        async def runs(schedule_uuid: str, request_context: RequestContext):
            return self.success(data={'runs': await service.list_runs(request_context, schedule_uuid)})

        @self.route(
            '/<schedule_uuid>/runs/<run_uuid>/cancel',
            methods=['POST'],
            auth_type=auth,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def cancel_run(schedule_uuid: str, run_uuid: str, request_context: RequestContext):
            return self.success(data=await service.cancel_run(request_context, schedule_uuid, run_uuid))
