"""Control and run-scoped data routes on the existing Core listener."""

from __future__ import annotations

import asyncio
import json

import quart

from .....agent.runner.runtime_gateway import gateway_for
from .....utils.bounded_executor import blocking_work_scope
from ...authz import Permission, has_permission
from .....agent.runner.runtime_access import account
from ...service.runtime_device import RuntimeDevices
from ...service.runtime_pairing import RuntimePairing
from .. import group


def _bearer(headers):
    value = headers.get('Authorization', '')
    return value[7:] if value.startswith('Bearer ') and len(value) <= 4096 else ''


@group.group_class('runtimes', '/api/v1/runtimes')
class RuntimesRouterGroup(group.RouterGroup):
    async def initialize(self):
        gateway = gateway_for(self.ap)
        pairing = RuntimePairing(self.ap)
        setup = RuntimeDevices(pairing)

        def private(data):
            response = self.success(data=data)
            response.headers['Cache-Control'] = 'no-store'
            return response

        @self.route('', methods=['GET'], permission=Permission.RESOURCE_VIEW)
        async def devices(request_context):
            return private(
                {
                    'items': await pairing.devices(request_context, gateway),
                    'can_pair': bool(
                        account(request_context) and has_permission(request_context, Permission.RUNTIME_OPERATE)
                    ),
                }
            )

        @self.route('/device/start', methods=['POST'], auth_type=group.AuthType.NONE)
        async def device_start():
            body = await group.require_json_object()
            try:
                return private(setup.start(quart.request.remote_addr, body))
            except BlockingIOError:
                return self.http_status(429, 'rate_limited', 'Too many pending connections')
            except ValueError:
                return self.http_status(400, 'invalid_runtime', 'Invalid runtime settings')

        @self.route('/device/inspect', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def device_inspect(request_context):
            body = await group.require_json_object()
            try:
                return private(setup.inspect(request_context, body))
            except ValueError:
                return self.http_status(400, 'invalid_device', 'Invalid or expired connection link')

        @self.route('/device/confirm', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def device_confirm(request_context):
            body = await group.require_json_object()
            try:
                return private(await setup.confirm(request_context, body))
            except ValueError:
                return self.http_status(400, 'invalid_device', 'Invalid or expired connection request')

        @self.route('/device/poll', methods=['POST'], auth_type=group.AuthType.NONE)
        async def device_poll():
            body = await group.require_json_object()
            try:
                return private(await setup.poll(body))
            except ValueError:
                return self.http_status(400, 'invalid_device', 'Invalid device code')

        @self.route('/pair', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def invite(request_context):
            body = await group.require_json_object()
            try:
                return private(await pairing.issue(request_context, body))
            except ValueError:
                return self.http_status(400, 'invalid_runtime', 'Invalid runtime settings')

        @self.route('/<runtime_id>/options', methods=['POST'], permission=Permission.RUNTIME_OPERATE)
        async def runtime_options(runtime_id, request_context):
            body = await group.require_json_object()
            try:
                result = await pairing.options(request_context, runtime_id, body, gateway)
            except ValueError:
                return self.http_status(400, 'invalid_runtime', 'Invalid runtime settings')
            except BlockingIOError:
                return self.http_status(429, 'rate_limited', 'Runtime busy')
            except TimeoutError:
                return self.http_status(504, 'runner.timeout', 'Runner timed out')
            except (PermissionError, ConnectionError):
                return self.http_status(503, 'runtime_unavailable', 'Runtime options unavailable')
            if result is None:
                return self.http_status(404, 'not_found', 'Runtime not found')
            return private(result)

        @self.route('/<runtime_id>', methods=['PATCH'], permission=Permission.RUNTIME_OPERATE)
        async def edit(runtime_id, request_context):
            body = await group.require_json_object()
            try:
                changed = await pairing.edit(request_context, runtime_id, body)
            except ValueError:
                return self.http_status(400, 'invalid_runtime', 'Invalid runtime settings')
            if changed is None:
                return self.http_status(409, 'runtime_in_use', 'Remove runtime bindings before making it private')
            if not changed:
                return self.http_status(404, 'not_found', 'Paired runtime not found')
            return self.success()

        @self.route('/pair/exchange', methods=['POST'], auth_type=group.AuthType.NONE)
        async def exchange():
            result = await pairing.exchange(_bearer(quart.request.headers))
            if result is None:
                return self.http_status(403, 'permission_denied', 'Invalid or expired pairing code')
            return private(result)

        @self.route('/pair/<runtime_id>', methods=['DELETE'], permission=Permission.RUNTIME_OPERATE)
        async def cancel_invite(runtime_id, request_context):
            await pairing.revoke(request_context, runtime_id, pending=True)
            return self.success()

        @self.route('/<runtime_id>', methods=['DELETE'], permission=Permission.RUNTIME_OPERATE)
        async def revoke(runtime_id, request_context):
            if not await pairing.revoke(request_context, runtime_id):
                return self.http_status(404, 'not_found', 'Paired runtime not found')
            await gateway.revoke_machine(request_context, runtime_id)
            return self.success()

        @self.quart_app.websocket(self.path + '/ws')
        async def connect_runtime():
            socket = quart.websocket._get_current_object()
            peer = None
            try:
                async with asyncio.timeout(10):
                    identity, validate = await self.ap.apikey_service.authenticate_runtime(_bearer(socket.headers))
                    if socket.headers.get('X-Workspace-Id', identity.workspace_uuid) != identity.workspace_uuid:
                        raise PermissionError('Workspace mismatch')
                    raw = await socket.receive()
                    if not isinstance(raw, str) or len(raw) > 16384:
                        raise ValueError('Invalid runtime registration')
                    hello = json.loads(raw)
                    if not isinstance(hello, dict):
                        raise ValueError('Invalid runtime registration')
                    peer = await gateway.attach(
                        identity, hello, send=socket.send, validate=validate, close=socket.close
                    )
                    await gateway.revalidate(peer)
                    await pairing.register(identity, peer)
                    await peer.send({'type': 'runtime.ready', 'version': 1})
                    peer.ready = True
                while not peer.closed:
                    async with asyncio.timeout(75):
                        await gateway.receive(peer, await socket.receive())
            except PermissionError:
                await socket.close(1008)
            except (ValueError, RecursionError):
                await socket.close(1002)
            except TimeoutError:
                await socket.close(1001)
            except Exception as exc:
                # No headers, payload or authentication exceptions in the log.
                self.ap.logger.warning(f'Runtime connection failed: {type(exc).__name__}')
                await socket.close(1011)
            finally:
                if peer is not None:
                    gateway.detach(peer)
                    if peer.ready:
                        try:
                            await pairing.disconnected(identity, peer)
                        except Exception as exc:
                            self.ap.logger.warning(f'Runtime last-seen update failed: {type(exc).__name__}')

        @self.route('/runs/<run_id>/<operation>', methods=['POST'], auth_type=group.AuthType.NONE)
        async def runtime_operation(run_id, operation):
            headers = quart.request.headers
            try:
                async with gateway.callback(run_id, _bearer(headers), headers.get('X-Workspace-Id')) as session:
                    workspace = session['workspace_id']
                    with blocking_work_scope(workspace):
                        async with self.ap.persistence_mgr.tenant_scope(workspace):
                            from .. import runtime_assets

                            return await runtime_assets.dispatch(self.ap, run_id, operation, session)
            except PermissionError:
                return self.http_status(403, 'permission_denied', 'Permission denied')
            except TimeoutError:
                return self.http_status(408, 'runner.timeout', 'Runner timed out')
