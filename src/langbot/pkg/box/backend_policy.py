"""Operator policy for sandbox profiles, probes and persistent storage.

A Runtime can report missing capabilities. It cannot grant a writable root
filesystem, relax a locked profile or select a different storage provider.
"""

from __future__ import annotations

from dataclasses import dataclass

from langbot_plugin.box.errors import BoxValidationError

BIND_MOUNT_BACKENDS = ('docker', 'nsjail')
AGENT_BACKENDS = (*BIND_MOUNT_BACKENDS, 'opensandbox')


def _volume_matches(backend, provider, features) -> bool:
    expected = provider == 'opensandbox'
    return (backend == 'opensandbox') == expected and (
        features is None or ('opensandbox_workspace' in features) == expected
    )


def require_volume_binding(backend, provider, features=None) -> bool:
    """Return whether the provider owns the volume, rejecting mismatches before reset."""
    if not _volume_matches(backend, provider, features):
        raise BoxValidationError('OpenSandbox volume configuration mismatch')
    return provider == 'opensandbox'


def check_assistant_storage(backend: dict, provider: str, features, *, network: bool) -> None:
    volume = require_volume_binding(backend.get('name'), provider, features)
    if volume and not network and not (backend.get('capabilities') or {}).get('network_off'):
        raise BoxValidationError('OpenSandbox requires network access')


def agent_storage_matches(backend: str, provider: str, features=None) -> bool:
    if backend not in AGENT_BACKENDS or provider not in ('local', 'juicefs', 'opensandbox'):
        return False
    if not _volume_matches(backend, provider, features):
        return False
    if features is None:
        return True
    return (
        'agent_workspace_turn' in features
        and ('juicefs_workspace' in features) == (provider == 'juicefs')
        and (provider != 'juicefs' or 'juicefs_auto_mount' in features)
    )


@dataclass(frozen=True)
class BackendPolicy:
    writable_opensandbox: bool

    @classmethod
    def from_config(cls, config: dict) -> BackendPolicy:
        return cls(config.get('opensandbox', {}).get('allow_writable_rootfs') is True)

    def apply_defaults(self, payload: dict, profile, custom_image: str | None) -> None:
        if payload.get('backend') == 'opensandbox':
            # Image selection belongs to the trusted Runtime account.
            if self.writable_opensandbox and 'read_only_rootfs' not in profile.locked:
                payload.setdefault('read_only_rootfs', False)
            if profile.network.value == 'off':
                payload['network'] = 'off'
        elif custom_image:
            payload.setdefault('image', custom_image)

    def check_profile(self, item: dict, profile) -> dict:
        if item.get('name') != 'opensandbox' or not item.get('available'):
            return item
        if profile.name != 'network_extended' and (
            not self.writable_opensandbox or 'read_only_rootfs' in profile.locked
        ):
            return dict(item, available=False, reason='opensandbox_profile')
        if profile.network.value == 'off' and not (item.get('capabilities') or {}).get('network_off'):
            return dict(item, available=False, reason='opensandbox_offline')
        return item

    @staticmethod
    def can_reuse_default_probe(backend: str, status: dict) -> bool:
        if backend == 'opensandbox':
            # A default-account probe says nothing about workspace credentials.
            return status.get('workspace_scoped') is False and 'capabilities' in status
        return backend == 'docker'
