"""Cloud compute admission and delivery. Space owns prices and credit mutations."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from langbot_plugin.box.errors import BoxAdmissionError, BoxError
from langbot_plugin.box.models import BoxSpec

from .backend_policy import PLATFORM_BACKENDS

if TYPE_CHECKING:
    from ..cloud.sandbox_config import CloudSandboxConfigSnapshot, CloudUsageReporter

_PAGE_SIZE = 200
_ATTRIBUTES = (
    'backend',
    'credential_source',
    'cpus',
    'memory_mb',
    'sandbox_id',
    'session_id',
    'session_generation',
    'cumulative_active_ms',
    'template',
    'window_index',
    'started_at',
    'ended_at',
    'sandbox_config_revision',
)


def _usage_event(record: dict) -> dict | None:
    if record.get('credential_source') != 'platform' or not record.get('workspace_uuid') or not record.get('event_id'):
        return None
    return {
        'event_id': record['event_id'],
        'workspace_uuid': record['workspace_uuid'],
        'metric': 'sandbox.compute_seconds',
        'quantity': record['duration_seconds'],
        'occurred_at': record['ended_at'],
        'attributes': {key: record[key] for key in _ATTRIBUTES if record.get(key) is not None},
    }


class SandboxBilling:
    """One verified Box connection, one cursor into its durable usage outbox."""

    def __init__(self, ap, client):
        self.ap = ap
        self.client = client
        self.ready = False
        self.backend: str | None = None
        self._offset = 0
        self._flush_lock = asyncio.Lock()

    def configure(self, backend: dict) -> None:
        provider = PLATFORM_BACKENDS.get(backend.get('name'))
        version = backend.get('sandbox_billing_version')
        self.backend = backend.get('name')
        self.ready = (
            provider is not None
            and type(version) is int
            and provider.billing_version == version
            and 'sandbox_config_revision' in BoxSpec.model_fields
            and (version == 1 or 'platform_connection_id' in BoxSpec.model_fields)
            and getattr(self.ap, 'cloud_usage_reporter', None) is not None
        )

    def snapshot(self) -> CloudSandboxConfigSnapshot | None:
        service = getattr(self.ap, 'cloud_sandbox_config_service', None)
        getter = getattr(service, 'get_config', None)
        return getter() if callable(getter) else None

    def offer(self, backend: str | None) -> CloudSandboxConfigSnapshot | None:
        if backend not in PLATFORM_BACKENDS:
            return None
        snapshot = self.snapshot()
        return snapshot if snapshot is not None and snapshot.backend == backend and snapshot.is_ready() else None

    async def require_balance(self, workspace_uuid: str, snapshot: CloudSandboxConfigSnapshot | None) -> None:
        if not self.ready or snapshot is None or snapshot.backend != self.backend:
            raise BoxAdmissionError('Cloud sandbox usage reporting is unavailable')
        try:
            credits = await self.ap.cloud_sandbox_config_service.get_balance(workspace_uuid)
        except Exception as exc:
            raise BoxAdmissionError('Cloud sandbox balance is unavailable') from exc
        if type(credits) is not int:
            raise BoxAdmissionError('Cloud sandbox balance is unavailable')
        if credits < snapshot.min_balance_credits:
            raise BoxAdmissionError('Insufficient credits to start cloud sandbox')

    def bind(self, payload: dict, snapshot: CloudSandboxConfigSnapshot | None) -> None:
        provider = PLATFORM_BACKENDS.get(payload.get('backend'))
        current = self.snapshot()
        if (
            provider is None
            or snapshot is None
            or current is None
            or snapshot.backend != payload['backend']
            or current.backend != snapshot.backend
            or current.revision != snapshot.revision
            or current.connection_id != snapshot.connection_id
            or not current.is_ready()
        ):
            raise BoxAdmissionError('Platform sandbox configuration changed; retry acquisition')
        payload['credential_source'] = 'platform'
        payload['sandbox_config_revision'] = snapshot.revision
        payload['cpus'], payload['memory_mb'] = snapshot.normalize_fixed_ratio_resources()
        provider.bind(payload, snapshot)

    async def _deliver(self, reporter: CloudUsageReporter, events: list[dict]) -> int:
        try:
            receipt = await reporter.report_usage_events(events)
        except Exception as exc:
            # Only split explicit rejections. Retrying every row on a transport outage
            # would amplify load and delay recovery.
            if not getattr(exc, 'batch_rejected', False):
                raise
            if len(events) == 1:
                self.ap.logger.warning(
                    f'Space rejected sandbox usage event {events[0]["event_id"]}; retained for retry'
                )
                return 0
            mid = len(events) // 2
            first = await self._deliver(reporter, events[:mid])
            return first + await self._deliver(reporter, events[mid:])
        accepted = receipt.get('accepted') if isinstance(receipt, dict) else None
        if type(accepted) is not int or accepted != len(events):
            raise BoxError('Space did not confirm the entire sandbox usage batch')
        return await self.client.ack_usage_records([event['event_id'] for event in events])

    async def flush(self) -> int:
        """Keep unconfirmed records durable without blocking later Workspaces."""
        reporter = getattr(self.ap, 'cloud_usage_reporter', None)
        if reporter is None or not self.ready:
            return 0
        async with self._flush_lock:
            total = 0
            for _ in range(20):
                records = await self.client.peek_usage_records(limit=_PAGE_SIZE, offset=self._offset)
                events = []
                for record in records:
                    event = _usage_event(record)
                    if event is None:
                        self.ap.logger.warning('Invalid sandbox usage record retained for investigation')
                    else:
                        events.append(event)
                acked = await self._deliver(reporter, events) if events else 0
                total += acked
                self._offset += len(records) - acked
                if len(records) < _PAGE_SIZE:
                    self._offset = 0
                    break
            return total
