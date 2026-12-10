import json
import re
import secrets
from typing import Annotated, Literal

import quart
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge

from .....entity.persistence.webhook import SessionPushWebhook as Hook
from .....i18n import t
from .....utils.bounded_executor import blocking_work_scope
from ....authz import Permission, has_permission
from ....context import ExecutionContext
from ...service.feishu_push import PushError, check_signature, convert_feishu_message
from ...service.session_push import PushAdmission, SessionPushService, new_token
from .. import group
from .plugin_webhooks import _read_body

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class CreateHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: Name
    target_type: Literal['person', 'group']
    target_id: Name
    session_id: str | None = None
    secret_enabled: bool = False
    keywords: list[Name] = Field(default_factory=list)


class EditHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: Name = Field(default='')
    enabled: bool = True
    secret_enabled: bool = False
    keywords: list[Name] = Field(default_factory=list)


class RotateHook(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    reset_secret: bool = False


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
            values = {'token': new_token()}
            if options.reset_secret:
                row = await service.get(request_context, bot_uuid, hook_uuid)
                if row.secret:
                    values['secret'] = secrets.token_urlsafe(24)
            return self.success(data=await service.change(request_context, bot_uuid, hook_uuid, values))

        @self.route('/<hook_uuid>', methods=['DELETE'], auth_type=auth, permission=manage)
        async def delete_hook(bot_uuid, hook_uuid, request_context):
            await service.delete(request_context, bot_uuid, hook_uuid)
            return self.success()

        @self.route('/<hook_uuid>/test', methods=['POST'], auth_type=auth, permission=manage)
        async def test_hook(bot_uuid, hook_uuid, request_context):
            row = await service.get(request_context, bot_uuid, hook_uuid)
            if not row.enabled:
                return self.success(data={'ok': False, 'error': 'Webhook disabled'})
            try:
                await service.deliver(
                    ExecutionContext.from_request(request_context, bot_uuid=bot_uuid),
                    row,
                    [{'type': 'Plain', 'text': t('LangBot push test')}],
                )
            except PushError as exc:
                return self.success(data={'ok': False, 'error': str(exc)})
            return self.success(data={'ok': True})


@group.group_class('session_push_ingress', '/open-apis/bot/v2/hook')
class PushIngress(group.RouterGroup):
    async def initialize(self):
        service = SessionPushService(self.ap)
        admission = PushAdmission()

        @self.route('/<token>', methods=['POST'], auth_type=group.AuthType.NONE)
        async def push(token):
            try:
                if not re.fullmatch(r'[A-Za-z0-9_-]{32}', token):
                    raise PushError(19001, 'Invalid or disabled token')
                async with self.ap.persistence_mgr.push_token_uow(token):
                    route = (
                        await service.execute(
                            sa.select(Hook.workspace_uuid, Hook.bot_uuid).where(
                                Hook.token == token, Hook.enabled.is_(True)
                            )
                        )
                    ).first()
                if not route:
                    raise PushError(19001, 'Invalid or disabled token')
                binding = await self.ap.workspace_service.get_execution_binding(route.workspace_uuid)
                ctx = ExecutionContext(
                    binding.instance_uuid, binding.workspace_uuid, binding.placement_generation, bot_uuid=route.bot_uuid
                )
                with blocking_work_scope(ctx.workspace_uuid):
                    async with self.ap.persistence_mgr.tenant_scope(ctx.workspace_uuid):
                        row = (
                            await service.execute(
                                sa.select(Hook).where(
                                    service.scope(ctx, route.bot_uuid), Hook.token == token, Hook.enabled.is_(True)
                                )
                            )
                        ).first()
                        if not row:
                            raise PushError(19001, 'Invalid or disabled token')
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
