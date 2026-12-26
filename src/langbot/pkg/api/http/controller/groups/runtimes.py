"""Control and run-scoped data routes on the existing Core listener."""

from __future__ import annotations

import asyncio
import json

import quart

from .....agent.runner.runtime_gateway import gateway_for
from .....utils.bounded_executor import blocking_work_scope
from .. import group


def _bearer(headers):
    value = headers.get('Authorization', '')
    return value[7:] if value.startswith('Bearer ') and len(value) <= 4096 else ''


@group.group_class('runtimes', '/api/v1/runtimes')
class RuntimesRouterGroup(group.RouterGroup):
    async def initialize(self):
        gateway = gateway_for(self.ap)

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
                    peer = gateway.attach(identity, hello, send=socket.send, validate=validate)
                    await peer.send({'type': 'runtime.ready', 'version': 1})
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
