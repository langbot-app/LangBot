"""Signed Space-owned Cloud sandbox endpoint configuration and usage reporting."""

from __future__ import annotations

import asyncio
import datetime as dt
import math
import time
from collections.abc import Mapping, Sequence
from typing import Any, Literal, Protocol, runtime_checkable

import pydantic


class CloudSandboxConfigSnapshot(pydantic.BaseModel):
    instance_uuid: str
    revision: int = pydantic.Field(ge=1)
    backend: Literal['e2b', 'opensandbox'] = 'e2b'
    # A signed binding to the operator-installed connection. No OpenSandbox
    # endpoint or key crosses the Core-to-Box RPC.
    connection_id: str = pydantic.Field(default='', repr=False, pattern=r'^(?:[0-9a-f]{64})?$')
    enabled: bool = False
    api_url: str = ''
    sandbox_url: str = ''
    api_key: pydantic.SecretStr = pydantic.Field(default=pydantic.SecretStr(''), repr=False)
    default_template: str = 'base'
    default_cpus: float = 1.0
    min_cpus: float = 0.5
    max_cpus: float = 4.0
    memory_mb_per_vcpu: int = 2048
    credits_per_vcpu_second: int = 10
    credits_per_gib_second: int = 5
    min_charge_seconds: int = pydantic.Field(default=10, ge=0, le=60)
    min_balance_credits: int = pydantic.Field(default=5000, ge=0)
    display_name: str = ''
    display_description: str = ''
    display_notice: str = ''
    billing_rules_url: str = ''
    generated_at: dt.datetime | None = None

    @pydantic.model_validator(mode='after')
    def validate_resources(self) -> CloudSandboxConfigSnapshot:
        if not 0.25 <= self.min_cpus <= self.default_cpus <= self.max_cpus <= 64:
            raise ValueError('Invalid platform sandbox CPU range')
        if not 256 <= self.memory_mb_per_vcpu <= 16384:
            raise ValueError('Invalid platform sandbox memory ratio')
        return self

    def is_ready(self) -> bool:
        if self.backend == 'opensandbox':
            return bool(self.enabled and self.connection_id and self.default_cpus.is_integer())
        return bool(
            self.enabled
            and self.api_url.strip()
            and self.sandbox_url.strip()
            and self.api_key.get_secret_value().strip()
        )

    def normalize_fixed_ratio_resources(self, requested_cpus: float | None = None) -> tuple[float, int]:
        """Clamp CPUs within configured bounds and derive RAM using fixed ratio."""
        cpus = self.default_cpus if requested_cpus is None or requested_cpus <= 0 else float(requested_cpus)
        if not math.isfinite(cpus):
            cpus = self.default_cpus
        min_cpus = max(0.25, float(self.min_cpus))
        max_cpus = max(min_cpus, float(self.max_cpus))
        cpus = max(min_cpus, min(max_cpus, cpus))
        ratio_mb = max(256, int(self.memory_mb_per_vcpu))
        memory_mb = max(256, math.floor(cpus * ratio_mb + 0.5))
        return cpus, memory_mb

    def public_summary(self) -> dict[str, Any]:
        """Non-sensitive metadata safe to return in Workspace sandbox settings."""
        rules_url = self.billing_rules_url.strip()
        if not (rules_url.startswith('https://') or rules_url.startswith('http://')):
            rules_url = ''
        return {
            'backend': self.backend,
            'enabled': self.enabled,
            'ready': self.is_ready(),
            'revision': self.revision,
            'default_template': self.default_template if self.backend == 'e2b' else '',
            'default_cpus': self.default_cpus,
            'min_cpus': self.min_cpus,
            'max_cpus': self.max_cpus,
            'memory_mb_per_vcpu': self.memory_mb_per_vcpu,
            'credits_per_vcpu_second': self.credits_per_vcpu_second,
            'credits_per_gib_second': self.credits_per_gib_second,
            'min_charge_seconds': self.min_charge_seconds,
            'min_balance_credits': self.min_balance_credits,
            'display_name': self.display_name.strip(),
            'display_description': self.display_description.strip(),
            'display_notice': self.display_notice.strip(),
            'billing_rules_url': rules_url,
        }


@runtime_checkable
class CloudSandboxConfigProvider(Protocol):
    async def fetch_sandbox_balance(self, instance_uuid: str, workspace_uuid: str) -> int:
        """Read the signed current owner balance in ledger credits."""
        ...

    async def fetch_sandbox_config(self, instance_uuid: str) -> CloudSandboxConfigSnapshot:
        """Fetch and verify the platform Cloud sandbox config snapshot."""
        ...


@runtime_checkable
class CloudUsageReporter(Protocol):
    async def report_usage_events(self, events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        """Report Workspace metering usage events to Space control plane."""
        ...


class CloudSandboxConfigSyncService:
    """Periodically sync Space-owned Cloud sandbox config and pricing."""

    def __init__(
        self,
        ap: Any,
        provider: CloudSandboxConfigProvider,
        instance_uuid: str,
        *,
        sync_interval_seconds: float = 60.0,
    ) -> None:
        if not isinstance(provider, CloudSandboxConfigProvider):
            raise TypeError('Cloud sandbox config sync requires a CloudSandboxConfigProvider')
        if sync_interval_seconds < 10:
            raise ValueError('Cloud sandbox config sync interval must be at least 10 seconds')
        self.ap = ap
        self.provider = provider
        self.instance_uuid = instance_uuid
        self.sync_interval_seconds = float(sync_interval_seconds)
        self._config: CloudSandboxConfigSnapshot | None = None
        self._valid_until = 0.0

    def get_config(self) -> CloudSandboxConfigSnapshot | None:
        return self._config if time.monotonic() < self._valid_until else None

    async def get_balance(self, workspace_uuid: str) -> int:
        return await self.provider.fetch_sandbox_balance(self.instance_uuid, workspace_uuid)

    async def initialize(self) -> None:
        try:
            await self.sync_once()
        except Exception as exc:
            # Sandbox config sync must not block Core startup if Space does not
            # yet serve /sandbox/config or is transiently unreachable.
            self.ap.logger.warning(f'Initial Cloud sandbox config sync skipped ({type(exc).__name__})')

    async def sync_once(self) -> CloudSandboxConfigSnapshot:
        snapshot = await self.provider.fetch_sandbox_config(self.instance_uuid)
        if snapshot.instance_uuid != self.instance_uuid:
            raise ValueError('Signed sandbox config targets another LangBot instance')
        if self._config is not None and snapshot.revision < self._config.revision:
            raise ValueError('Cloud sandbox configuration revision rolled back')
        # Allow one missed poll, never extend the signed snapshot's five-minute lifetime.
        lifetime = min(300.0, 2 * self.sync_interval_seconds)
        if snapshot.generated_at is not None:
            age = (dt.datetime.now(dt.timezone.utc) - snapshot.generated_at).total_seconds()
            lifetime = min(lifetime, 300.0 - age)
            if lifetime <= 0:
                raise ValueError('Expired Cloud sandbox configuration')
        self._valid_until = time.monotonic() + lifetime
        self._config = snapshot
        return snapshot

    async def run(self) -> None:
        while True:
            await asyncio.sleep(self.sync_interval_seconds)
            try:
                await self.sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.ap.logger.warning(f'Cloud sandbox config synchronization failed ({type(exc).__name__})')
