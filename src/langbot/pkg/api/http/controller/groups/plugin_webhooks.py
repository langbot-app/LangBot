from __future__ import annotations

import base64
import binascii
import time
import traceback

import quart
from langbot_plugin.entities.io.errors import ActionCallTimeoutError

from .....plugin.webhook_ingress import (
    UNRESOLVED_INSTALLATION,
    WEBHOOK_ERROR_RESPONSES,
    WEBHOOK_NAME_PATTERN,
    WebhookAdmission,
    WebhookRateLimitError,
    safe_response_headers,
)
from .....utils import bounded_executor
from .. import group

# Mirrors ``langbot_plugin...components.webhook.WEBHOOK_MAX_BODY_BYTES``.
MAX_WEBHOOK_BODY_BYTES = 1024 * 1024

_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE']
# Browser session state and hop-by-hop details never reach plugin code.
_DROPPED_REQUEST_HEADERS = frozenset({'cookie', 'connection', 'keep-alive', 'transfer-encoding', 'upgrade'})


def _error(code: str):
    status, message = WEBHOOK_ERROR_RESPONSES.get(code, WEBHOOK_ERROR_RESPONSES['webhook_handler_failed'])
    return quart.jsonify({'error': message}), status


async def _read_body() -> bytes | None:
    request = quart.request
    if request.content_length is not None and request.content_length > MAX_WEBHOOK_BODY_BYTES:
        return None
    body = bytearray()
    async for chunk in request.body:
        body += chunk
        if len(body) > MAX_WEBHOOK_BODY_BYTES:
            return None
    return bytes(body)


@group.group_class('plugin_webhooks', '/plugins/webhooks')
class PluginWebhookRouterGroup(group.RouterGroup):
    """Public ingress for plugin ``Webhook`` components.

    ``/plugins/webhooks/<installation_uuid>/<webhook_name>[/<path>]`` mirrors
    the Bot webhook pattern (``/bots/<bot_uuid>``): the opaque installation
    UUID is the routing key and the plugin authenticates its caller.
    """

    async def initialize(self) -> None:
        self._admission = WebhookAdmission()
        self._rejections_logged: dict[tuple[str, str], float] = {}

        @self.route('/<installation_uuid>/<webhook_name>', methods=_METHODS, auth_type=group.AuthType.NONE)
        async def handle_webhook(installation_uuid: str, webhook_name: str):
            return await self._dispatch(installation_uuid, webhook_name, '')

        @self.route(
            '/<installation_uuid>/<webhook_name>/<path:sub_path>',
            methods=_METHODS,
            auth_type=group.AuthType.NONE,
        )
        async def handle_webhook_with_path(installation_uuid: str, webhook_name: str, sub_path: str):
            return await self._dispatch(installation_uuid, webhook_name, '/' + sub_path)

    def _log_rejected(self, installation: str, webhook_name: str, status: int, reason: str) -> None:
        """Log a request rejected before it reached a plugin, at most once a minute per key.

        These requests are not kept in the event log: a flood of guessed or
        oversized requests must not turn into database writes.
        """
        now = time.monotonic()
        key = (installation, reason)
        if now - self._rejections_logged.get(key, -60.0) < 60:
            return
        if len(self._rejections_logged) > 1024:
            self._rejections_logged.clear()
        self._rejections_logged[key] = now
        self.ap.logger.warning(
            f'Plugin webhook rejected installation={installation} webhook={webhook_name[:128]} '
            f'method={quart.request.method} status={status} reason={reason}'
        )

    async def _dispatch(self, installation_uuid: str, webhook_name: str, sub_path: str):
        if WEBHOOK_NAME_PATTERN.fullmatch(webhook_name) is None:
            return _error('webhook_not_found')
        connector = self.ap.plugin_connector
        resolved = connector.resolve_public_webhook(installation_uuid)
        if resolved is None:
            self._log_rejected(UNRESOLVED_INSTALLATION, webhook_name, 404, 'unknown_installation')
            return _error('webhook_not_found')
        normalized, known = resolved

        try:
            with self._admission.admit(normalized if known else UNRESOLVED_INSTALLATION):
                body = await _read_body()
                if body is None:
                    self._log_rejected(normalized, webhook_name, 413, 'body_too_large')
                    return quart.jsonify({'error': 'Request body too large'}), 413
                request = quart.request
                payload = {
                    'method': request.method.upper(),
                    'path': sub_path,
                    'query': dict(request.args.items(multi=True)),
                    'headers': {
                        key.lower(): value
                        for key, value in request.headers.items()
                        if key.lower() not in _DROPPED_REQUEST_HEADERS
                    },
                    'body_base64': base64.b64encode(body).decode('ascii'),
                    'remote_addr': request.remote_addr,
                }
                result = await connector.handle_public_webhook(normalized, webhook_name, payload)
        except WebhookRateLimitError:
            self._log_rejected(normalized, webhook_name, 429, 'rate_limited')
            response = quart.jsonify({'error': 'Too many webhook requests'})
            response.headers['Retry-After'] = '1'
            return response, 429
        except bounded_executor.BlockingWorkCapacityError as exc:
            return self.http_status(429, 'blocking_work_capacity_exceeded', str(exc))
        except (ActionCallTimeoutError, TimeoutError):
            return _error('webhook_timeout')
        except Exception:
            request_id = self.request_id()
            self.ap.logger.error(
                f'Plugin webhook dispatch error request_id={request_id} installation={normalized} '
                f'webhook={webhook_name}: {traceback.format_exc()}'
            )
            return self.internal_error_response(request_id)

        if result is None:
            self._log_rejected(normalized, webhook_name, 404, 'unknown_installation')
            return _error('webhook_not_found')
        if result.get('error'):
            return _error(str(result['error']))
        return self._plugin_response(result.get('response') or {})

    @staticmethod
    def _plugin_response(wire: dict):
        try:
            status = int(wire.get('status', 200))
            body = base64.b64decode(wire.get('body_base64') or '', validate=True)
            headers = safe_response_headers(wire.get('headers') or {})
        except (TypeError, ValueError, AttributeError, binascii.Error):
            return _error('webhook_handler_failed')
        if not 200 <= status <= 599 or len(body) > MAX_WEBHOOK_BODY_BYTES:
            return _error('webhook_handler_failed')
        return quart.Response(body, status=status, headers=headers)
