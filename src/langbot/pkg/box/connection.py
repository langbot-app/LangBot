from __future__ import annotations

import asyncio
import collections
import contextlib
from typing import TYPE_CHECKING

from langbot_plugin.box.errors import BoxRuntimeUnavailableError, BoxValidationError

from .config import get_box_config
from .connector import BoxRuntimeConnector

if TYPE_CHECKING:
    from .service import BoxService


class BoxConnectionCoordinator:
    def __init__(self, box: BoxService):
        self._box = box

    async def initialize(self):
        box = self._box
        box._runtime_backend_info = None
        box._managed_process_capabilities.clear()
        box._runtime_max_sessions = None
        if not box._enabled:
            # Disabled by config: do NOT connect to a remote runtime, do NOT
            # fork a stdio subprocess. Every consumer of box_service should
            # gate on ``available`` and degrade gracefully.
            box._available = False
            box._connector_error = 'Box runtime is disabled in config (box.enabled = false)'
            box.ap.logger.info(
                'Box runtime disabled by config; sandbox features (exec/read/write/edit, '
                'stdio MCP, executable package scripts) will be unavailable.'
            )
            return
        epoch = box._connection_epoch
        try:
            if box._runtime_connector is not None:
                await box._runtime_connector.initialize()
            else:
                await box.client.initialize()
            await box._verify_cloud_runtime()
            # EOF can be handled between the handshake and this task resuming.
            # Only a successful reconnect may restore availability after that.
            if box._closing:
                return
            if epoch != box._connection_epoch and not box._available:
                raise BoxRuntimeUnavailableError('Disconnected from Box runtime during initialization')
            box._available = True
            box._connector_error = ''
            await box._sync_runtime_max_sessions(box.workspace_limit_defaults().get('max_sessions'))
            if getattr(box.ap, 'cloud_usage_reporter', None) is not None and box._usage_report_task is None:
                box._usage_report_task = asyncio.create_task(box._usage_report_loop())
            box.ap.logger.info(f'LangBot Box runtime initialized: profile={box.profile.name}')
        except Exception as exc:
            from langbot_plugin.box import errors as sdk_box_errors

            compatibility_error = getattr(sdk_box_errors, 'BoxRuntimeCompatibilityError', None)
            if compatibility_error is not None and (
                isinstance(exc, compatibility_error) or isinstance(exc.__cause__, compatibility_error)
            ):
                if box._cloud_managed:
                    await box._abort_failed_cloud_initialization()
                raise
            box.ap.logger.warning(f'LangBot Box runtime unavailable, sandbox features disabled: {exc}')
            box._available = False
            box._connector_error = str(exc)
            if box._cloud_managed:
                await box._abort_failed_cloud_initialization()
                raise

    async def abort_failed_cloud_initialization(self) -> None:
        """Close a connected Cloud transport before propagating readiness failure.

        Connector initialization starts control and heartbeat tasks before Core
        performs the stricter Cloud readiness challenge. If that challenge
        fails, startup must remain fail-closed without leaving those tasks free
        to schedule reconnect work while the application loop is unwinding.
        """
        box = self._box

        box._closing = True
        box._available = False
        reconnect_task = box._reconnect_task
        box._reconnect_task = None
        box._reconnecting = False
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)

        connector = box._runtime_connector
        if connector is None:
            return
        connector.runtime_disconnect_callback = None
        try:
            await connector.aclose()
        except Exception:
            # Cleanup failure must not replace the readiness error which caused
            # Cloud startup to fail closed.
            box.ap.logger.exception('Failed to close Box runtime after Cloud readiness validation failed')

    async def on_runtime_disconnect(self, connector: BoxRuntimeConnector) -> None:
        """Called by the connector when the Box runtime connection drops.

        Spawns a background reconnection loop so the caller is not blocked.
        Skipped entirely when Box is disabled by config — that path should
        never have connected in the first place.
        """
        box = self._box
        if not box._enabled or box._closing:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if loop.is_closed():
            return
        box._connection_epoch += 1
        box._pending_disconnect = True
        box._available = False
        box._runtime_backend_info = None
        box._managed_process_capabilities.clear()
        box._runtime_max_sessions = None
        box._connector_error = 'Disconnected from Box runtime'
        if box._reconnect_task is not None and not box._reconnect_task.done():
            return
        box._reconnecting = True
        box.ap.logger.warning('Box runtime disconnected, sandbox features temporarily disabled.')
        reconnect = box._reconnect_loop(connector)
        try:
            box._reconnect_task = loop.create_task(reconnect)
        except RuntimeError:
            # The loop may begin closing between get_running_loop() and task
            # creation. Explicitly close the coroutine so shutdown emits no
            # "coroutine was never awaited" warning.
            reconnect.close()
            box._reconnecting = False
            box._reconnect_task = None

    async def reconnect_loop(self, connector: BoxRuntimeConnector) -> None:
        """Retry reconnection with exponential backoff (3s → 60s max)."""
        from . import service as _service_mod

        box = self._box
        delay = 3
        max_delay = 60
        immediate_retries = 0
        try:
            while not box._closing:
                box.ap.logger.info(f'Attempting to reconnect to Box runtime in {delay}s...')
                await _service_mod.asyncio.sleep(delay)
                box._pending_disconnect = False
                epoch = box._connection_epoch
                try:
                    await connector.reconnect()
                    if not box._pending_disconnect:
                        await box._verify_cloud_runtime()
                    if not box._pending_disconnect:
                        await box._sync_runtime_max_sessions(box.workspace_limit_defaults().get('max_sessions'))
                    if box._pending_disconnect or epoch != box._connection_epoch:
                        if immediate_retries < 1:
                            immediate_retries += 1
                            delay = 0
                        else:
                            delay = min(delay * 2 or 3, max_delay)
                        continue
                    box._available = True
                    box._connector_error = ''
                    box.ap.logger.info('Box runtime reconnected, sandbox features restored.')
                    return
                except Exception as exc:
                    box._connector_error = str(exc)
                    box.ap.logger.warning(f'Box runtime reconnection failed: {exc}')
                    delay = min(delay * 2 or 3, max_delay)
                    immediate_retries = 0
        finally:
            box._reconnecting = False
            box._reconnect_task = None

    async def verify_cloud_runtime(self) -> None:
        box = self._box
        if not box._cloud_managed:
            return
        assert box._admission_policy is not None
        expected_backend = box._admission_policy.required_backend
        backend_info = await box.client.get_backend_info()
        if (
            not isinstance(backend_info, dict)
            or backend_info.get('name') != expected_backend
            or backend_info.get('available') is not True
            or not isinstance(backend_info.get('readiness'), dict)
            or backend_info['readiness'].get('mode') != 'grant_enforced'
        ):
            raise BoxValidationError(f'Cloud Box {expected_backend} isolation readiness failed')
        box._billing.configure(backend_info)

    async def shutdown(self):
        box = self._box
        if box._closing:
            return
        box._closing = True
        box._connection_epoch += 1
        box._runtime_backend_info = None
        reconnect_task = box._reconnect_task
        box._reconnect_task = None
        if reconnect_task is not None and reconnect_task is not asyncio.current_task():
            reconnect_task.cancel()
            await asyncio.gather(reconnect_task, return_exceptions=True)
        usage_task = box._usage_report_task
        box._usage_report_task = None
        if usage_task is not None and usage_task is not asyncio.current_task():
            usage_task.cancel()
            await asyncio.gather(usage_task, return_exceptions=True)
        if box._available and box._billing.ready:
            try:
                await box.client.finalize_usage()
            except Exception as exc:
                box.ap.logger.warning(f'Cloud sandbox finalization failed ({type(exc).__name__})')
            try:
                async with asyncio.timeout(15):
                    await box.flush_cloud_sandbox_usage()
            except Exception as exc:
                box.ap.logger.warning(f'Unconfirmed sandbox usage retained for retry ({type(exc).__name__})')
        box._available = False
        # The runtime may already be offline. A failed best-effort SHUTDOWN RPC
        # must not prevent us from cancelling transports and reaping children.
        with contextlib.suppress(Exception):
            await box.client.shutdown()
        if box._runtime_connector is not None:
            await box._runtime_connector.aclose()

    def dispose(self):
        box = self._box
        loop = getattr(box.ap, 'event_loop', None)
        if loop is not None and not loop.is_closed() and (box._shutdown_task is None or box._shutdown_task.done()):
            box._shutdown_task = loop.create_task(box.shutdown())
        elif box._runtime_connector is not None:
            box._runtime_connector.dispose()

    async def sync_runtime_max_sessions(self, desired_max_sessions: int | None) -> None:
        box = self._box
        if box._cloud_managed or not desired_max_sessions:
            return
        epoch = box._connection_epoch
        async with box._sync_max_sessions_lock:
            reconnecting = asyncio.current_task() is box._reconnect_task
            if epoch != box._connection_epoch or (not box._available and not reconnecting):
                return
            init_fn = getattr(box.client, 'init', None)
            if not callable(init_fn):
                return
            config = get_box_config(box.ap)
            if not config.get('allow_workspace_capacity_expansion', True):
                return
            base_limits = dict(config.get('limits') or {})
            raw_base_max = base_limits.get('max_sessions', 64)
            base_max = (
                raw_base_max
                if isinstance(raw_base_max, int) and not isinstance(raw_base_max, bool) and raw_base_max >= 1
                else 64
            )
            effective_max = max(base_max, desired_max_sessions)
            if box._runtime_max_sessions is not None and effective_max <= box._runtime_max_sessions:
                return
            if box._runtime_max_sessions is None and effective_max <= base_max:
                return
            updated_limits = {**base_limits, 'max_sessions': effective_max}
            await init_fn({'limits': updated_limits})
            if epoch != box._connection_epoch:
                return
            box._runtime_max_sessions = effective_max
            if box._runtime_connector is not None:
                box._runtime_connector.update_max_sessions(effective_max)

    def sync_runtime_backend_info(self, backend_info: object) -> None:
        box = self._box
        if isinstance(backend_info, dict) and backend_info.get('available') is True and backend_info.get('name'):
            box._runtime_backend_info = dict(backend_info)
        elif isinstance(backend_info, dict) and backend_info.get('available') is False:
            box._runtime_backend_info = None

    def can_reuse_runtime_backend_status(self, selected: str, backend_info: object) -> bool:
        box = self._box
        if not isinstance(backend_info, dict):
            return False
        if backend_info.get('name') != selected or not isinstance(backend_info.get('available'), bool):
            return False
        if box._cloud_managed:
            return box._admission_policy is not None and selected == box._admission_policy.required_backend
        return box._backend_policy.can_reuse_default_probe(selected, backend_info)

    def runtime_readiness_url(self) -> str | None:
        """HTTP readiness URL of an external Box Runtime, or None for stdio."""
        box = self._box

        connector = box._runtime_connector
        if connector is None or not box._enabled or not connector.uses_websocket():
            return None
        return f'{connector.ws_relay_base_url.rstrip("/")}/readyz'

    def runtime_ops_summary(self) -> dict:
        """Instance-level Core view of Box for the Cloud ops channel, without tenant data."""
        box = self._box

        error_types = collections.Counter(str(error.get('type') or 'unknown') for error in box._recent_errors)
        backend_info = box._runtime_backend_info or {}
        return {
            'enabled': box._enabled,
            'available': box._available,
            'reconnecting': box._reconnecting,
            'connector_error': box._connector_error[:200] if box._connector_error else None,
            'managed_admission_required': box._cloud_managed,
            'admission_required_backend': (
                box._admission_policy.required_backend if box._admission_policy is not None else None
            ),
            'profile': getattr(box.profile, 'name', None),
            'runtime_backend': backend_info.get('name'),
            'runtime_max_sessions': box._runtime_max_sessions,
            'metering_ready': box._billing.ready,
            'usage_reporting': dict(box._usage_stats),
            'recent_errors': {
                'buffered': len(box._recent_errors),
                'by_type': dict(error_types),
            },
        }

    async def get_backend_status(self) -> dict:
        """Return instance-level backend readiness without tenant resource data."""
        box = self._box

        if not box._available:
            return {'available': False, 'enabled': box._enabled, 'connector_error': box._connector_error}
        epoch = box._connection_epoch
        backend = await box.client.get_backend_info()
        async with box._runtime_backend_info_lock:
            if epoch != box._connection_epoch:
                return {'available': False, 'enabled': box._enabled, 'connector_error': box._connector_error}
            box._sync_runtime_backend_info(backend)
        return {'available': bool(backend.get('available', False)), 'enabled': box._enabled, 'backend': backend}
