import quart
from langbot.pkg.command.catalog import builtin_commands

from .....application import ApplicationAPIException
from ....authz import Permission, has_permission
from ....context import RequestContext
from ......i18n import t
from ....service.bot_errors import BotApplyError, bot_error_message
from ... import group


@group.group_class('bots', '/api/v1/platform/bots')
class BotsRouterGroup(group.RouterGroup):
    def _apply_error_response(self, exc: BotApplyError):
        request_id = self.request_id()
        logger = getattr(self.ap, 'logger', self.quart_app.logger)
        logger.error(f'Bot configuration apply failed request_id={request_id} bot_uuid={exc.bot_uuid}', exc_info=True)
        return quart.jsonify(
            code='bot_apply_failed', msg=str(exc), data={'uuid': exc.bot_uuid}, request_id=request_id
        ), 400

    async def initialize(self) -> None:
        @self.route(
            '/_/upgrade-checks',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def list_upgrade_checks(request_context: RequestContext):
            return self.success(data=await self.ap.bot_service.list_upgrade_checks(request_context))

        @self.route(
            '/_/upgrade-checks/confirm-all',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def confirm_all(request_context: RequestContext):
            return self.success(data=await self.ap.bot_service.confirm_upgrade_checks(request_context, None))

        @self.route(
            '/_/upgrade-checks/confirm',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def confirm_check(request_context: RequestContext):
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict) or not isinstance(payload.get('id'), str):
                return self.http_status(400, 'invalid_upgrade_check', 'invalid_upgrade_check')
            try:
                return self.success(
                    data=await self.ap.bot_service.confirm_upgrade_checks(request_context, payload['id'])
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

        @self.route(
            '/_/upgrade-checks/action',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upgrade_action(request_context: RequestContext):
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict) or not all(isinstance(payload.get(key), str) for key in ('id', 'action')):
                return self.http_status(400, 'invalid_upgrade_check', 'invalid_upgrade_check')
            try:
                return self.success(
                    data=await self.ap.bot_service.apply_upgrade_action(
                        request_context, payload['id'], payload['action']
                    )
                )
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

        @self.route(
            '/<bot_uuid>/upgrade-checks/promote-route-policy',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def promote_route_policy(bot_uuid: str, request_context: RequestContext):
            try:
                return self.success(data=await self.ap.bot_service.promote_route_policy(request_context, bot_uuid))
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

        @self.route(
            '/_/builtin-commands',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def list_builtin_commands(request_context: RequestContext):
            return self.success(data={'commands': builtin_commands()})

        @self.route(
            '',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            include_secret = has_permission(request_context, Permission.RESOURCE_MANAGE)
            return self.success(
                data={
                    'bots': await self.ap.bot_service.get_bots(
                        request_context,
                        include_secret=include_secret,
                    )
                }
            )

        @self.route(
            '',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            json_data = await quart.request.json
            if not isinstance(json_data, dict):
                return self.http_status(400, 'invalid_bot_config', 'Bot configuration must be an object')
            try:
                bot_uuid = await self.ap.bot_service.create_bot(request_context, json_data)
            except BotApplyError as exc:
                return self._apply_error_response(exc)
            except ValueError as exc:
                return self.http_status(400, 'invalid_bot_config', bot_error_message(exc, json_data))
            return self.success(data={'uuid': bot_uuid})

        @self.route(
            '/_/message-policy/metadata',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            return self.success(data=self.ap.bot_service.get_message_policy_metadata())

        @self.route(
            '/<bot_uuid>/plugin-registrations',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            result = await self.ap.bot_service.get_plugin_registrations(
                request_context,
                bot_uuid,
                quart.request.args.get('route_id'),
                include_disabled=quart.request.args.get('include_disabled') in {'1', 'true'},
            )
            if result is None:
                return self.http_status(404, -1, 'bot not found')
            return self.success(data=result)

        @self.route(
            '/<bot_uuid>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            include_secret = has_permission(request_context, Permission.RESOURCE_MANAGE)
            bot = await self.ap.bot_service.get_runtime_bot_info(
                request_context,
                bot_uuid,
                include_secret=include_secret,
            )
            if bot is None:
                return self.http_status(404, -1, 'bot not found')
            return self.success(data={'bot': bot})

        @self.route(
            '/<bot_uuid>',
            methods=['PUT', 'DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            if quart.request.method == 'PUT':
                json_data = await quart.request.json
                if not isinstance(json_data, dict):
                    return self.http_status(400, 'invalid_bot_config', 'Bot configuration must be an object')
                try:
                    await self.ap.bot_service.update_bot(request_context, bot_uuid, json_data)
                except ApplicationAPIException as exc:
                    return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)
                except BotApplyError as exc:
                    return self._apply_error_response(exc)
                except ValueError as exc:
                    return self.http_status(400, 'invalid_bot_config', bot_error_message(exc, json_data))
            else:
                await self.ap.bot_service.delete_bot(request_context, bot_uuid)
            return self.success()

        @self.route(
            '/<bot_uuid>/upgrade-line',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def upgrade_line(bot_uuid: str, request_context: RequestContext):
            payload = await quart.request.get_json(silent=True)
            if (
                not isinstance(payload, dict)
                or set(payload) != {'expected_updated_at'}
                or not isinstance(payload['expected_updated_at'], str)
                or not 1 <= len(payload['expected_updated_at']) <= 40
            ):
                return self.http_status(400, 'invalid_input', t('The bot revision is required to upgrade LINE.'))
            try:
                result = await self.ap.application_api.execute(
                    'bot.line.upgrade', request_context, {'bot_uuid': bot_uuid, **payload}
                )
            except ApplicationAPIException as exc:
                return quart.jsonify(
                    code=exc.error.code, msg=exc.error.message, data=exc.error.details or {}
                ), exc.error.status_code
            return self.success(data=result)

        @self.route(
            '/<bot_uuid>/logs',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await group.require_json_object()
            from_index = json_data.get('from_index', -1)
            max_count = json_data.get('max_count', 10)
            logs, total_count = await self.ap.bot_service.list_event_logs(
                request_context, bot_uuid, from_index, max_count
            )
            return self.success(data={'logs': logs, 'total_count': total_count})

        @self.route(
            '/<bot_uuid>/event-routes/status',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            return self.success(data=await self.ap.bot_service.list_event_route_statuses(request_context, bot_uuid))

        async def _dry_run_event_route(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await quart.request.json
            if not isinstance(json_data, dict):
                return self.http_status(400, -1, 'invalid request body')

            result = await self.ap.bot_service.dry_run_event_route(
                request_context,
                bot_uuid=bot_uuid,
                event_type=json_data.get('event_type'),
                event_data=json_data.get('event_data', json_data.get('payload')),
                context=json_data.get('context'),
                event_bindings=json_data.get('event_bindings'),
            )
            return self.success(data=result)

        self.route(
            '/<bot_uuid>/event-routes/dry-run',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )(_dry_run_event_route)
        # Backward-compatible alias for early local clients/tests created before
        # the product route naming was settled.
        self.route(
            '/<bot_uuid>/event_route/dry_run',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )(_dry_run_event_route)

        @self.route(
            '/<bot_uuid>/send_message',
            methods=['POST'],
            auth_type=group.AuthType.API_KEY,
            permission=Permission.RUNTIME_OPERATE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await quart.request.json
            target_type = json_data.get('target_type')
            target_id = json_data.get('target_id')
            message_chain_data = json_data.get('message_chain')

            if not target_type:
                return self.http_status(400, -1, 'target_type is required')
            if not target_id:
                return self.http_status(400, -1, 'target_id is required')
            if not message_chain_data:
                return self.http_status(400, -1, 'message_chain is required')
            if target_type not in ['person', 'group']:
                return self.http_status(400, -1, 'target_type must be either "person" or "group"')

            await self.ap.bot_service.send_message(
                request_context,
                bot_uuid,
                target_type,
                target_id,
                message_chain_data,
            )
            return self.success(data={'sent': True})

        @self.route(
            '/<bot_uuid>/test-inbound',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await quart.request.get_json(silent=True) or {}
            try:
                result = await self.ap.bot_service.send_http_bot_test_message(
                    request_context,
                    bot_uuid,
                    str(json_data.get('message') or ''),
                )
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            return self.success(data=result)

        @self.route(
            '/<bot_uuid>/platform-api',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await quart.request.get_json(silent=True)
            if not isinstance(json_data, dict) or not isinstance(json_data.get('action'), str):
                return self.http_status(400, 'invalid_input', 'action is required')
            params = json_data.get('params') or {}
            if not isinstance(params, dict):
                return self.http_status(400, 'invalid_input', 'params must be an object')
            try:
                result = await self.ap.application_api.execute(
                    'bot.platform_api.call',
                    request_context,
                    {'bot_uuid': bot_uuid, 'action': json_data['action'], 'params': params},
                )
            except ApplicationAPIException as exc:
                return quart.jsonify(
                    code=exc.error.code, msg=exc.error.message, data=exc.error.details or {}
                ), exc.error.status_code
            return self.success(data=result)

        @self.route(
            '/<bot_uuid>/admins',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            admins = await self.ap.bot_service.get_bot_admins(request_context, bot_uuid)
            return self.success(data={'admins': admins})

        @self.route(
            '/<bot_uuid>/admins',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await group.require_json_object()
            launcher_type = json_data.get('launcher_type', '').strip()
            launcher_id = str(json_data.get('launcher_id', '')).strip()
            if not launcher_type or not launcher_id:
                return self.http_status(400, -1, 'launcher_type and launcher_id are required')
            try:
                admin_id = await self.ap.bot_service.add_bot_admin(
                    request_context, bot_uuid, launcher_type, launcher_id
                )
                return self.success(data={'id': admin_id})
            except ValueError as e:
                return self.http_status(400, -1, str(e))
            except ApplicationAPIException as exc:
                return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

        @self.route(
            '/<bot_uuid>/admins/<int:admin_id>',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, admin_id: int, request_context: RequestContext) -> str:
            await self.ap.bot_service.delete_bot_admin(request_context, bot_uuid, admin_id)
            return self.success()

        @self.route(
            '/<bot_uuid>/group-filter-migration',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            try:
                result = await self.ap.bot_service.preview_group_filter_migration(request_context, bot_uuid)
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            return self.success(data=result)

        @self.route(
            '/<bot_uuid>/group-filter-migration',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(bot_uuid: str, request_context: RequestContext) -> str:
            json_data = await quart.request.get_json(silent=True) or {}
            disable_pipeline_at_bot = bool(json_data.get('disable_pipeline_at_bot', True))
            try:
                result = await self.ap.bot_service.apply_group_filter_migration(
                    request_context, bot_uuid, disable_pipeline_at_bot=disable_pipeline_at_bot
                )
            except BotApplyError as exc:
                return self._apply_error_response(exc)
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            return self.success(data=result)
