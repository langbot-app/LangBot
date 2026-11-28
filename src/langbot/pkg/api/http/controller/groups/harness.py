"""Registration and encrypted RPC endpoints for Harness."""

import asyncio
import hmac
import json
import os
import re

import quart

from .....harness.binding import HarnessBindings
from .....harness.oauth import HarnessOAuthService
from .....harness.rpc import HarnessRpc, RpcError
from .....harness.rotation import HarnessKeyRotation, RotationError
from .....harness.space import ATTEMPT_TTL, COOKIE, HarnessSpace
from ...authz import Permission
from ...context import PrincipalType, RequestContext
from .. import group


@group.group_class('harness', '/api/v1/harness')
class HarnessRouterGroup(group.RouterGroup):
    def _service(self):
        if not quart.request.is_secure:
            return None
        try:
            return HarnessBindings(self.ap)
        except ValueError:
            return None

    def _unavailable(self):
        return self.http_status(404, 'harness_registration_unavailable', 'Resource not found')

    def _enrollment_service(self):
        service = self._service()
        origin = quart.request.headers.get('Origin')
        return service if service is not None and (origin is None or origin == service.client_origin) else None

    async def initialize(self):
        rpc = HarnessRpc(self.ap)

        async def read_rpc_payload():
            limit = 40_960
            if (quart.request.content_length or 0) > limit:
                raise RpcError('invalid_request', 413)
            if not quart.request.is_json:
                raise RpcError('invalid_request')
            body = bytearray()
            try:
                async with asyncio.timeout(10):
                    async for chunk in quart.request.body:
                        if len(body) + len(chunk) > limit:
                            raise RpcError('invalid_request', 413)
                        body.extend(chunk)
            except TimeoutError:
                raise RpcError('invalid_request', 408) from None
            try:
                return json.loads(body)
            except (ValueError, RecursionError):
                raise RpcError('invalid_request') from None

        async def run_rpc(handler):
            try:
                if self._enrollment_service() is None:
                    raise RpcError('rpc_unavailable', 404)
                response = quart.jsonify(await handler(await read_rpc_payload()))
            except RpcError as exc:
                response = quart.jsonify({'code': str(exc)})
                response.status_code = exc.status
            response.headers['Cache-Control'] = 'no-store'
            return response

        device_fields = {'instance_uuid': 36, 'device_kid': 128, 'x25519_pub': 44, 'ed25519_pub': 44}

        def valid_device_payload(payload, limits, optional=()):
            return (
                isinstance(payload, dict)
                and set(payload) - set(optional) == set(limits)
                and all(isinstance(payload[k], str) and 0 < len(payload[k]) <= limit for k, limit in limits.items())
                and re.fullmatch(r'[A-Za-z0-9_-]+', payload['device_kid']) is not None
            )

        def space_service(*, browser=False):
            bindings = self._service() if browser else self._enrollment_service()
            if bindings is None or not bindings.space_enabled:
                return None
            if browser and quart.request.host_url.rstrip('/') != bindings.base_url:
                return None
            return HarnessSpace(self.ap, bindings)

        def local_enrollment_service():
            service = self._enrollment_service()
            return service if service is not None and not service.cloud else None

        async def space_response(handler):
            try:
                response = await handler()
            except RpcError as exc:
                response = self.fail(str(exc), 'Invalid request parameters')
                response.status_code = exc.status
            except ValueError as exc:
                code = str(exc)
                status = {
                    'invalid_instance': 409,
                    'invalid device key': 400,
                    'invalid_space_attempt': 401,
                    'space_account_not_linked': 403,
                    'workspace_forbidden': 403,
                    'space_exchange_failed': 502,
                }.get(code)
                if status is None:
                    raise
                response = self.fail(code, 'Space authorization did not complete')
                response.status_code = status
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Referrer-Policy'] = 'no-referrer'
            return response

        @self.route('/space/start', methods=['POST'], auth_type=group.AuthType.NONE)
        async def space_start():
            service = space_service()
            if service is None:
                return self._unavailable()

            async def start():
                payload = await read_rpc_payload()
                if not valid_device_payload(payload, device_fields):
                    raise RpcError('invalid_request')
                return self.success(await service.start(payload))

            return await space_response(start)

        @self.route('/space/authorize', methods=['GET'], auth_type=group.AuthType.NONE)
        async def space_authorize():
            service = space_service(browser=True)
            if service is None:
                return self._unavailable()

            async def launch():
                url, cookie = await service.launch(quart.request.args.get('launch'))
                response = quart.redirect(url, 303)
                response.set_cookie(COOKIE, cookie, secure=True, httponly=True, samesite='Lax', max_age=ATTEMPT_TTL)
                return response

            return await space_response(launch)

        @self.route('/space/callback', methods=['POST'], auth_type=group.AuthType.NONE)
        async def space_callback():
            service = space_service(browser=True)
            if service is None or quart.request.headers.get('Origin') != service.bindings.base_url:
                return self._unavailable()

            async def callback():
                payload = await read_rpc_payload()
                if not isinstance(payload, dict) or set(payload) != {'state', 'code'}:
                    raise RpcError('invalid_request')
                await service.complete(
                    state=payload['state'], cookie=quart.request.cookies.get(COOKIE), code=payload['code']
                )
                response = self.success()
                response.delete_cookie(COOKIE, secure=True, httponly=True, samesite='Lax')
                return response

            return await space_response(callback)

        @self.route('/space/poll', methods=['POST'], auth_type=group.AuthType.NONE)
        async def space_poll():
            service = space_service()
            if service is None:
                return self._unavailable()

            async def poll():
                payload = await read_rpc_payload()
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {'attempt_id', 'poll_token'}
                    or not isinstance(payload['attempt_id'], str)
                    or len(payload['attempt_id']) != 36
                ):
                    raise RpcError('invalid_request')
                return self.success(await service.poll(payload['attempt_id'], payload['poll_token']))

            return await space_response(poll)

        @self.route('/rpc/handshake', methods=['POST'], auth_type=group.AuthType.NONE)
        async def rpc_handshake():
            return await run_rpc(rpc.start)

        @self.route('/rpc', methods=['POST'], auth_type=group.AuthType.NONE)
        async def rpc_execute():
            return await run_rpc(rpc.execute)

        @self.route('/instance/key-rotation', methods=['POST'], auth_type=group.AuthType.NONE)
        async def rotate_keys():
            # Instance operators provision this separate secret on the host.
            # Workspace roles, API keys, account cookies and Harness grants do not authorize rotation.
            secret = os.environ.get('LANGBOT_HARNESS_ROTATION_TOKEN', '')
            supplied = quart.request.headers.get('Authorization', '')
            if (
                self._service() is None
                or len(secret) < 32
                or quart.request.headers.get('Origin') is not None
                or not hmac.compare_digest(supplied.encode(), f'Bearer {secret}'.encode())
            ):
                return self._unavailable()
            service = HarnessKeyRotation(self.ap)
            try:
                payload = await read_rpc_payload()
                if (
                    not isinstance(payload, dict)
                    or set(payload) != {'mode', 'kid'}
                    or payload['mode'] not in ('planned', 'emergency')
                    or not isinstance(payload['kid'], str)
                    or not 0 < len(payload['kid']) <= 128
                ):
                    raise RpcError('invalid_request')
                handler = service.plan if payload['mode'] == 'planned' else service.emergency
                response = quart.jsonify(await handler(payload['kid']))
            except RpcError as exc:
                response = quart.jsonify({'code': str(exc)})
                response.status_code = exc.status
            except RotationError as exc:
                response = quart.jsonify({'code': str(exc)})
                response.status_code = 409
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('/register', methods=['POST'], auth_type=group.AuthType.NONE)
        async def register():
            service = local_enrollment_service()
            if service is None:
                return self._unavailable()
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict) or set(payload) != {'token'}:
                return self.http_status(400, 'invalid_registration_payload', 'Invalid request parameters')
            result = await service.redeem(payload['token'])
            if result is None:
                return self.http_status(404, 'invalid_registration_link', 'Resource not found')
            response = quart.jsonify(result)
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('/instance', methods=['GET'], auth_type=group.AuthType.NONE)
        async def instance_metadata():
            service = self._enrollment_service()
            if service is None:
                return self._unavailable()
            response = self.success(data=service.instance_metadata())
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('/instance/password-enrollment', methods=['POST'], auth_type=group.AuthType.NONE)
        async def password_enrollment():
            if local_enrollment_service() is None:
                return self._unavailable()
            limits = {**device_fields, 'email': 320, 'password': 1024}
            try:
                payload = await read_rpc_payload()
                if not valid_device_payload(payload, limits, optional=('totp_code',)) or (
                    'totp_code' in payload
                    and (not isinstance(payload['totp_code'], str) or not 0 < len(payload['totp_code']) <= 32)
                ):
                    raise RpcError('invalid_request')
                response = self.success(data=await HarnessOAuthService(self.ap).begin_password_enrollment(payload))
            except RpcError as exc:
                response = self.fail(str(exc), 'Invalid request parameters')
                response.status_code = exc.status
            except ValueError as exc:
                code = str(exc)
                if code == 'invalid device key':
                    response = self.fail('invalid_device_key', 'Invalid request parameters')
                    response.status_code = 400
                elif code == 'invalid_instance':
                    response = self.fail(code, 'Instance identity does not match')
                    response.status_code = 409
                elif code in {'totp_required', 'totp_invalid_code', 'invalid_grant'}:
                    response = self.fail(code, 'Authentication did not complete')
                    response.status_code = 401
                else:
                    raise
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('/bindings/<binding_id>/workspaces', methods=['POST'], auth_type=group.AuthType.NONE)
        async def authorized_workspaces(binding_id):
            if local_enrollment_service() is None:
                return self._unavailable()
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict) or set(payload) - {'device_id', 'username', 'password', 'totp_code'}:
                return self.http_status(400, 'invalid_authorization_payload', 'Invalid request parameters')
            try:
                workspaces = await HarnessOAuthService(self.ap).list_authorized_workspaces(
                    str(binding_id),
                    payload.get('device_id'),
                    email=payload.get('username'),
                    password=payload.get('password'),
                    totp_code=payload.get('totp_code'),
                )
            except ValueError as exc:
                return self.http_status(401, str(exc), 'Invalid authentication credentials')
            response = self.success(data={'workspaces': workspaces})
            response.headers['Cache-Control'] = 'no-store'
            return response

        def management_service(ctx):
            return self._service() if ctx.principal.principal_type == PrincipalType.ACCOUNT else None

        @self.route('/registration-links', methods=['POST'], permission=Permission.HARNESS_MANAGE)
        async def issue(request_context: RequestContext):
            service = management_service(request_context)
            if service is None or service.cloud:
                return self._unavailable()
            payload = await quart.request.get_json(silent=True)
            label = payload.get('label') if isinstance(payload, dict) else None
            auth = payload.get('preferred_auth') if isinstance(payload, dict) else None
            if not isinstance(label, str) or not 0 < len(label.strip()) <= 100 or auth not in (None, 'local', 'space'):
                return self.http_status(400, 'invalid_registration_payload', 'Invalid request parameters')
            result = await service.issue(request_context, label=label.strip(), preferred_auth=auth)
            response = self.success(result)
            response.headers['Cache-Control'] = 'no-store'
            return response

        async def list_active(ctx, *, links):
            service = management_service(ctx)
            if service is None or (links and service.cloud):
                return self._unavailable()
            return self.success(await service.list_active(ctx, links=links))

        async def revoke(ctx, target_id, *, links):
            service = management_service(ctx)
            if (
                service is None
                or (links and service.cloud)
                or not await service.revoke(ctx, str(target_id), links=links)
            ):
                return self._unavailable()
            return self.success()

        @self.route('/registration-links', methods=['GET'], permission=Permission.HARNESS_MANAGE)
        async def list_links(request_context: RequestContext):
            return await list_active(request_context, links=True)

        @self.route('/registration-links/<uuid:link_id>', methods=['DELETE'], permission=Permission.HARNESS_MANAGE)
        async def revoke_link(request_context: RequestContext, link_id):
            return await revoke(request_context, link_id, links=True)

        @self.route('/bindings', methods=['GET'], permission=Permission.HARNESS_MANAGE)
        async def list_bindings(request_context: RequestContext):
            return await list_active(request_context, links=False)

        @self.route('/bindings/<uuid:binding_id>', methods=['DELETE'], permission=Permission.HARNESS_MANAGE)
        async def revoke_binding(request_context: RequestContext, binding_id):
            return await revoke(request_context, binding_id, links=False)

        @self.route('/bindings/<uuid:binding_id>/devices', methods=['POST'], auth_type=group.AuthType.NONE)
        async def register_device(binding_id):
            if local_enrollment_service() is None:
                return self._unavailable()
            payload = await quart.request.get_json(silent=True)
            if not isinstance(payload, dict):
                return self._unavailable()
            enrollment_token = payload.pop('enrollment_token', None)
            if not isinstance(enrollment_token, str) or len(enrollment_token) > 256:
                return self.http_status(401, 'invalid_device_enrollment', 'Invalid authentication credentials')
            try:
                result = await HarnessOAuthService(self.ap).register_device(str(binding_id), enrollment_token, payload)
            except ValueError:
                return self.http_status(400, 'invalid_device_key', 'Invalid request parameters')
            if result is None:
                return self.http_status(401, 'invalid_device_enrollment', 'Invalid authentication credentials')
            response = self.success(result)
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('/devices/<device_id>/revoke', methods=['POST'], auth_type=group.AuthType.NONE)
        async def revoke_device(device_id):
            """Revoke the calling device and evict its OAuth sessions."""
            authorization = quart.request.headers.get('Authorization', '')
            token = authorization[7:].strip() if authorization.startswith('Bearer ') else ''
            if not token:
                return self.http_status(401, 'invalid_harness_access_token', 'Invalid authentication credentials')
            try:
                from .....harness.auth import _oauth_context

                context, _ = await _oauth_context(self.ap, token)
                if context.harness_device_id != str(device_id):
                    return self.http_status(403, 'device_forbidden', 'Forbidden')
                revoked = await HarnessOAuthService(self.ap).revoke_device(str(device_id), context.account_uuid)
            except ValueError as exc:
                return self.http_status(401, str(exc), 'Invalid authentication credentials')
            if not revoked:
                return self.http_status(404, 'device_not_found', 'Resource not found')
            return self.success()

        @self.route('/oauth/token', methods=['POST'], auth_type=group.AuthType.NONE)
        async def token():
            # Do not read credentials or dispatch grants through the retired route.
            response = quart.jsonify({'error': 'encrypted_transport_required'})
            response.status_code = 415
            response.headers['Cache-Control'] = 'no-store'
            return response
