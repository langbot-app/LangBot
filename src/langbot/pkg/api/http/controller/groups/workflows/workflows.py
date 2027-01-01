from __future__ import annotations

import hmac

import quart

from .....application.contracts import ApplicationAPIException
from ....authz import Permission, has_permission
from ....context import RequestContext
from ... import group


@group.group_class('workflows', '/api/v1/workflows')
class WorkflowsRouterGroup(group.RouterGroup):
    async def _execute(self, context: RequestContext, operation: str, payload: dict) -> str:
        try:
            return self.success(data=await self.ap.application_api.execute(operation, context, payload))
        except ApplicationAPIException as exc:
            if exc.error.code == 'config_conflict':
                return self.http_status(409, exc.error.code, exc.error.message)
            return self.http_status(exc.error.status_code, -1, exc.error.message)

    @staticmethod
    def _include_secret(context: RequestContext) -> dict:
        return {'include_secret': has_permission(context, Permission.RESOURCE_MANAGE)}

    async def initialize(self) -> None:
        @self.route(
            '/hooks/<bot_uuid>/<workflow_uuid>/<secret>',
            methods=['POST'],
            auth_type=group.AuthType.NONE,
        )
        async def _(bot_uuid: str, workflow_uuid: str, secret: str) -> str:
            from ....service.workflow import WorkflowExecutionFailedError

            if (quart.request.content_length or 0) > 256 * 1024:
                return self.http_status(413, -1, 'Payload too large')
            payload = await quart.request.get_json(silent=True)
            if payload is None:
                payload = {}
            if not isinstance(payload, dict):
                return self.http_status(400, -1, 'The webhook body must be a JSON object')
            bot = next(
                (item for item in tuple(self.ap.platform_mgr.bots) if item.bot_entity.uuid == bot_uuid and item.enable),
                None,
            )
            if bot is None:
                return self.http_status(404, -1, 'Webhook not found')

            async def run():
                workflow = await self.ap.workflow_service.get_workflow(bot.execution_context, workflow_uuid)
                if not workflow:
                    return None
                trigger = next(
                    (
                        trigger
                        for trigger in workflow.get('triggers') or []
                        if trigger.get('type') == 'webhook'
                        and trigger.get('bot_uuid') == bot_uuid
                        and hmac.compare_digest(str(trigger.get('secret', '')), secret)
                    ),
                    None,
                )
                if trigger is None:
                    return None
                try:
                    execution_uuid, _ = await bot.run_triggered_workflow(
                        workflow, 'webhook', {'payload': payload}, start=trigger.get('start')
                    )
                    return {'execution_uuid': execution_uuid, 'status': 'completed'}
                except WorkflowExecutionFailedError as exc:
                    return {'execution_uuid': exc.execution_id, 'status': 'failed', 'error': exc.message}

            result = await bot._run_event_delivery(run)
            if result is None:
                return self.http_status(404, -1, 'Webhook not found')
            return self.success(data=result)

        @self.route(
            '',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            args = quart.request.args
            sort_by = args.get('sort_by', 'created_at')
            return await self._execute(
                request_context,
                'workflow.list',
                {
                    'sort_by': sort_by if sort_by in ('updated_at', 'name') else 'created_at',
                    'sort_order': 'ASC' if args.get('sort_order') == 'ASC' else 'DESC',
                },
            )

        @self.route(
            '',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            return await self._execute(
                request_context, 'workflow.create', {'workflow_data': await quart.request.json, 'include_secret': True}
            )

        @self.route(
            '/_/node-types',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            return await self._execute(request_context, 'workflow.options', {})

        @self.route(
            '/<workflow_uuid>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            return await self._execute(
                request_context,
                'workflow.get',
                {'workflow_uuid': workflow_uuid, **self._include_secret(request_context)},
            )

        @self.route(
            '/<workflow_uuid>',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            data = await quart.request.json
            expected = quart.request.headers.get('X-LangBot-Config-Revision')
            if expected is not None and isinstance(data, dict):
                data = {**data, 'config_revision': expected}
            return await self._execute(
                request_context,
                'workflow.update',
                {'workflow_uuid': workflow_uuid, 'workflow_data': data, 'include_secret': True},
            )

        @self.route(
            '/<workflow_uuid>',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            return await self._execute(request_context, 'workflow.delete', {'workflow_uuid': workflow_uuid})

        @self.route(
            '/<workflow_uuid>/copy',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            return await self._execute(
                request_context, 'workflow.copy', {'workflow_uuid': workflow_uuid, 'include_secret': True}
            )

        @self.route(
            '/<workflow_uuid>/executions',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            args = quart.request.args
            try:
                limit = min(max(int(args.get('limit', 50)), 1), 100)
                offset = max(int(args.get('offset', 0)), 0)
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            return await self._execute(
                request_context,
                'workflow.execution.list',
                {'workflow_uuid': workflow_uuid, 'limit': limit, 'offset': offset, 'status': args.get('status')},
            )

        @self.route(
            '/<workflow_uuid>/executions/<execution_uuid>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(workflow_uuid: str, execution_uuid: str, request_context: RequestContext) -> str:
            return await self._execute(
                request_context,
                'workflow.execution.get',
                {
                    'workflow_uuid': workflow_uuid,
                    'execution_uuid': execution_uuid,
                    **self._include_secret(request_context),
                },
            )

        @self.route(
            '/<workflow_uuid>/executions/<execution_uuid>/steps/<int:seq>/receipt',
            methods=['GET'],
            auth_type=group.AuthType.API_KEY,
            permission=Permission.RUNTIME_OPERATE,
        )
        async def _(workflow_uuid: str, execution_uuid: str, seq: int, request_context: RequestContext) -> str:
            return await self._execute(
                request_context,
                'workflow.dispatch.receipt',
                {'workflow_uuid': workflow_uuid, 'execution_uuid': execution_uuid, 'seq': seq},
            )

        @self.route(
            '/<workflow_uuid>/run',
            methods=['POST'],
            auth_type=group.AuthType.API_KEY,
            permission=Permission.RUNTIME_OPERATE,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict):
                return self.http_status(400, -1, 'The request body must be a JSON object')
            return await self._execute(request_context, 'workflow.run', {**payload, 'workflow_uuid': workflow_uuid})

        @self.route(
            '/<workflow_uuid>/test',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RUNTIME_OPERATE,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            payload = await quart.request.json
            if not isinstance(payload, dict):
                return self.http_status(400, -1, 'The request body must be a JSON object')
            keys = (
                'session_type',
                'graph',
                'triggers',
                'event',
                'start',
                'payload',
                'memory',
                'history',
                'session_id',
                'interactive',
                'answer',
            )
            return await self._execute(
                request_context,
                'workflow.test',
                {
                    'workflow_uuid': workflow_uuid,
                    'text': payload.get('text') or '',
                    **{key: payload[key] for key in keys if payload.get(key) is not None},
                    'simulate': payload.get('simulate', True) is not False,
                    **self._include_secret(request_context),
                },
            )

        @self.route(
            '/<workflow_uuid>/versions',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(workflow_uuid: str, request_context: RequestContext) -> str:
            return await self._execute(request_context, 'workflow.version.list', {'workflow_uuid': workflow_uuid})

        @self.route(
            '/<workflow_uuid>/versions/<int:version>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(workflow_uuid: str, version: int, request_context: RequestContext) -> str:
            return await self._execute(
                request_context, 'workflow.version.get', {'workflow_uuid': workflow_uuid, 'version': version}
            )

        @self.route(
            '/<workflow_uuid>/versions/<int:version>/restore',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(workflow_uuid: str, version: int, request_context: RequestContext) -> str:
            return await self._execute(
                request_context,
                'workflow.version.restore',
                {
                    'workflow_uuid': workflow_uuid,
                    'version': version,
                    'expected_revision': quart.request.headers.get('X-LangBot-Config-Revision'),
                },
            )

        async def body() -> dict | None:
            payload = await quart.request.get_json(silent=True)
            return payload if isinstance(payload, dict) else None

        @self.route(
            '/_/tables',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            return await self._execute(request_context, 'workflow.table.list', {})

        @self.route(
            '/_/tables',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            payload = await body()
            if payload is None:
                return self.http_status(400, -1, 'The request body must be a JSON object')
            return await self._execute(request_context, 'workflow.table.create', payload)

        @self.route(
            '/_/tables/<table_uuid>',
            methods=['GET', 'PUT', 'DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(table_uuid: str, request_context: RequestContext) -> str:
            method = quart.request.method
            if method == 'GET':
                return await self._execute(request_context, 'workflow.table.get', {'table_uuid': table_uuid})
            if method == 'DELETE':
                return await self._execute(request_context, 'workflow.table.delete', {'table_uuid': table_uuid})
            payload = await body()
            if payload is None:
                return self.http_status(400, -1, 'The request body must be a JSON object')
            return await self._execute(request_context, 'workflow.table.update', {**payload, 'table_uuid': table_uuid})

        @self.route(
            '/_/tables/<table_uuid>/rows/<action>',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(table_uuid: str, action: str, request_context: RequestContext) -> str:
            operation = {'query': 'list', 'add': 'add', 'update': 'update', 'delete': 'delete'}.get(action)
            payload = await body()
            if operation is None:
                return self.http_status(404, -1, 'Not found')
            if payload is None:
                return self.http_status(400, -1, 'The request body must be a JSON object')
            return await self._execute(
                request_context, f'workflow.table.row.{operation}', {**payload, 'table_uuid': table_uuid}
            )
