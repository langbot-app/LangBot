import json

import quart
from pydantic import ValidationError
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from ....authz import Permission, has_permission
from ...service.feishu_push import PushError, check_signature, convert_feishu_message
from ...service.session_push import PushAdmission, SessionPushService
from ...service.session_push_inputs import CreateHook, EditHook, RotateHook
from .. import group
from .plugin_webhooks import _read_body


async def payload(schema, optional=False):
    data = {} if optional and not await quart.request.get_data() else await group.require_json_object()
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        raise BadRequest(str(exc.errors(include_input=False, include_url=False))) from None


@group.group_class('session_push', '/api/v1/platform/bots/<bot_uuid>/push-webhooks')
class PushManagement(group.RouterGroup):
    async def initialize(self):
        service = SessionPushService(self.ap)
        auth = group.AuthType.USER_TOKEN_OR_API_KEY
        manage = Permission.RESOURCE_MANAGE

        @self.route('', methods=['GET'], auth_type=auth, permission=Permission.RESOURCE_VIEW)
        async def list_hooks(bot_uuid, request_context):
            items = await service.list(
                request_context, bot_uuid, quart.request.args.get('session_id'), has_permission(request_context, manage)
            )
            return self.success(data={'items': items})

        @self.route('', methods=['POST'], auth_type=auth, permission=manage)
        async def create_hook(bot_uuid, request_context):
            return self.success(
                data=await service.create(request_context, bot_uuid, (await payload(CreateHook)).model_dump())
            )

        @self.route('/<hook_uuid>', methods=['PUT'], auth_type=auth, permission=manage)
        async def edit_hook(bot_uuid, hook_uuid, request_context):
            values = (await payload(EditHook)).model_dump(exclude_unset=True)
            return self.success(data=await service.change(request_context, bot_uuid, hook_uuid, values))

        @self.route('/<hook_uuid>/rotate', methods=['POST'], auth_type=auth, permission=manage)
        async def rotate(bot_uuid, hook_uuid, request_context):
            options = await payload(RotateHook, optional=True)
            return self.success(data=await service.rotate(request_context, bot_uuid, hook_uuid, options.reset_secret))

        @self.route('/<hook_uuid>', methods=['DELETE'], auth_type=auth, permission=manage)
        async def delete_hook(bot_uuid, hook_uuid, request_context):
            await service.delete(request_context, bot_uuid, hook_uuid)
            return self.success()

        @self.route('/<hook_uuid>/test', methods=['POST'], auth_type=auth, permission=manage)
        async def test_hook(bot_uuid, hook_uuid, request_context):
            return self.success(data=await service.test(request_context, bot_uuid, hook_uuid))


@group.group_class('session_push_ingress', '/open-apis/bot/v2/hook')
class PushIngress(group.RouterGroup):
    async def initialize(self):
        service = SessionPushService(self.ap)
        admission = PushAdmission()

        @self.route('/<token>', methods=['POST'], auth_type=group.AuthType.NONE)
        async def push(token):
            try:
                async with service.resolve_by_token(token) as (ctx, row):
                    admission.admit(token)
                    try:
                        chain, data = await self._read_message(row)
                    except PushError as exc:
                        await service.record_attempt(ctx, row, exc)
                        raise
                    await service.deliver(ctx, row, chain)
                return quart.jsonify(StatusCode=0, StatusMessage='success', code=0, data=data, msg='success')
            except PushError as exc:
                return quart.jsonify(code=exc.code, data={}, msg=str(exc))
            except Exception as exc:
                self.ap.logger.error('Push webhook delivery error: %s', type(exc).__name__)
                return quart.jsonify(code=11105, data={}, msg='Delivery unavailable')

    @staticmethod
    async def _read_message(row):
        try:
            raw = await _read_body()
            if raw is None:
                raise RequestEntityTooLarge()
            body = json.loads(raw)
        except RequestEntityTooLarge:
            raise PushError(9499, 'Request exceeds 1 MiB') from None
        except (ValueError, RecursionError):
            raise PushError(9499, 'Invalid JSON') from None
        if not isinstance(body, dict):
            raise PushError(9499, 'Expected JSON object')
        if row.secret:
            check_signature(body, row.secret)
        chain, data = convert_feishu_message(body)
        text = ''.join(part.get('text', '@all' if part['type'] == 'AtAll' else '') for part in chain)
        if row.keywords and not any(word in text for word in row.keywords):
            raise PushError(19024, 'Keyword not found')
        return chain, data
