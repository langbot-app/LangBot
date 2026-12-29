"""Operator policy for sandbox profiles, probes and persistent storage.

A Runtime can report missing capabilities. It cannot grant a writable root
filesystem, relax a locked profile or select a different storage provider.
"""

from __future__ import annotations

from dataclasses import dataclass

from langbot_plugin.box import client as box_client
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.box.models import BoxHostMountMode, BoxSpec

BIND_MOUNT_BACKENDS = ('docker', 'nsjail')
WORKSPACE_FILE_LIMIT = getattr(box_client, 'WORKSPACE_FILE_LIMIT', 1024 * 1024)


@dataclass(frozen=True)
class WorkspaceStorage:
    """Core knows the deployment contract. The Runtime owns data and mount operations."""

    label: str
    feature: str | None = None
    sdk_flag: str | None = None
    agent_mount: str | None = None
    volume_backend: str | None = None
    managed_pool: bool = False
    mounted: bool = False
    portable_snapshots: bool = False

    def require_backend(self, backend: str | None) -> None:
        if self.managed_pool:
            if backend != 'opensandbox':
                raise BoxValidationError('The managed file pool requires the platform OpenSandbox backend')
            return
        selected = _VOLUME_BACKENDS.get(backend)
        if self.volume_backend and selected is not self:
            raise BoxValidationError(f'{self.label} volume configuration mismatch')
        if selected and selected is not self:
            raise BoxValidationError(f'{selected.label} volume configuration mismatch')
        if self.mounted and backend not in BIND_MOUNT_BACKENDS:
            raise BoxValidationError(
                f'{self.label} assistant workspaces require a Docker or nsjail Box Runtime on Linux'
            )

    def compatible_client(self, client) -> bool:
        return not self.sdk_flag or getattr(client, self.sdk_flag, False) is True

    def supports_checkpoints(self, backend: str | None, features=None) -> bool:
        if self.managed_pool:
            return backend == 'opensandbox' and (features is None or 'managed_workspace_checkpoints' in features)
        return self.portable_snapshots and backend in BIND_MOUNT_BACKENDS

    async def describe(self, client, action, name: str) -> dict:
        if self.managed_pool:
            if name != 'assistant':
                raise BoxValidationError('Only the assistant can access its managed file lease')
            return await client.managed_assistant_files(action)
        return await client.get_durable_workspace(name, action_context=action)

    async def remove(self, client, action, spec, *, idle: bool) -> bool:
        """Leave managed lease expiry to Box. Only an explicit reset may stop live compute."""
        if self.managed_pool:
            if idle:
                return not (await self.describe(client, action, 'assistant'))['exists']
            await client.managed_assistant_files(action, reset=True)
            return True
        if idle or self.mounted or self.volume_backend:
            return await client.delete_durable_workspace(spec, action_context=action, only_if_asleep=idle)
        await client.delete_durable_workspace(spec, action_context=action)
        return True

    def mismatch(self, features) -> str | None:
        # A Runtime advertising two stores cannot safely identify the current owner.
        for storage in _STORAGE.values():
            if storage is not self and storage.feature and storage.feature in features:
                return f'Box Runtime uses {storage.label} but Core selected {self.label} storage'
        return None

    def check_assistant(self, backend: dict, features, *, network: bool) -> None:
        self.require_backend(backend.get('name'))
        if self.volume_backend:
            if self.feature not in features:
                raise BoxValidationError(f'{self.label} volume configuration mismatch')
            if not network and not (backend.get('capabilities') or {}).get('network_off'):
                raise BoxValidationError(f'{self.label} requires network access')


if hasattr(box_client, 'workspace_profiles'):
    _STORAGE = {name: WorkspaceStorage(**profile) for name, profile in box_client.workspace_profiles().items()}
else:
    # SDK 0.7.38 predates provider discovery. Preserve its existing mount and mismatch checks.
    _STORAGE = {
        'local': WorkspaceStorage('local', portable_snapshots=True),
        'juicefs': WorkspaceStorage(
            'JuiceFS', 'juicefs_workspace', 'supports_juicefs_workspace', 'juicefs_auto_mount', mounted=True
        ),
        'opensandbox': WorkspaceStorage('OpenSandbox', 'opensandbox_workspace', volume_backend='opensandbox'),
    }
_VOLUME_BACKENDS = {store.volume_backend: store for store in _STORAGE.values() if store.volume_backend}
# Never selectable by the self-hosted provider setting or a request.
_MANAGED_FILES = WorkspaceStorage('Managed file pool', managed_pool=True)
AGENT_BACKENDS = (*BIND_MOUNT_BACKENDS, *_VOLUME_BACKENDS)


def workspace_storage(config: dict, *, managed=False) -> WorkspaceStorage:
    if managed:
        return _MANAGED_FILES
    return _STORAGE[config.get('workspace_storage', {}).get('provider', 'local')]


def agent_storage_matches(backend: str, provider: str, features=None) -> bool:
    storage = _STORAGE.get(provider)
    if not storage or backend not in AGENT_BACKENDS:
        return False
    try:
        storage.require_backend(backend)
    except BoxValidationError:
        return False
    if features is None:
        return True
    return (
        'agent_workspace_turn' in features
        and not storage.mismatch(features)
        and (not storage.feature or storage.feature in features)
        and (not storage.agent_mount or storage.agent_mount in features)
    )


def validate_workspace_config(config: dict, *, multi_workspace: bool) -> None:
    opensandbox = config.get('opensandbox', {})
    if (
        not isinstance(opensandbox, dict)
        or opensandbox.keys() - {'allow_writable_rootfs'}
        or type(opensandbox.get('allow_writable_rootfs', False)) is not bool
    ):
        raise BoxValidationError('Invalid box.opensandbox settings')
    storage = config.get('workspace_storage', {})
    if (
        not isinstance(storage, dict)
        or storage.keys() - {'provider'}
        or not isinstance(storage.get('provider', 'local'), str)
        or storage.get('provider', 'local') not in _STORAGE
    ):
        raise BoxValidationError('box.workspace_storage accepts only provider: ' + ', '.join(_STORAGE))
    policy = workspace_storage(config)
    if policy.volume_backend:
        if (
            config.get('backend') != policy.volume_backend
            or (config.get('admission') or {}).get('required')
            or config.get('assistant_workspace_checkpoints')
            or (
                (config.get('local') or {}).get('profile') != 'network_extended'
                and not opensandbox.get('allow_writable_rootfs')
            )
            or (config.get('local') or {}).get('profile') == 'offline_readonly'
        ):
            raise BoxValidationError(
                'OpenSandbox storage requires self-hosted OpenSandbox, a writable root filesystem and no checkpoints'
            )
    elif config.get('agent_workspaces', {}).get('enabled') and config.get('backend') in _VOLUME_BACKENDS:
        raise BoxValidationError('Agent workspaces on OpenSandbox require workspace_storage.provider=opensandbox')
    if policy.mounted:
        admission = config.get('admission') or {}
        if multi_workspace or admission.get('required'):
            raise BoxValidationError(f'{policy.label} requires a self-hosted Box without managed admission')
        if config.get('backend', 'local') not in ('local', *BIND_MOUNT_BACKENDS):
            raise BoxValidationError(f'{policy.label} requires a Docker or nsjail Box Runtime on Linux')
        if config.get('assistant_workspace_checkpoints'):
            raise BoxValidationError(f'{policy.label} cannot be combined with box.assistant_workspace_checkpoints')


class OpenSandboxPlatform:
    billing_version = 2
    independently_funded = credential_sources = frozenset({'platform'})
    label = 'OpenSandbox'
    platform_only = True

    @staticmethod
    def bind(payload: dict, snapshot) -> None:
        payload['platform_connection_id'] = snapshot.connection_id


# Advertising the wire version alone cannot opt a provider into Cloud billing.
PLATFORM_BACKENDS = {'opensandbox': OpenSandboxPlatform}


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

    @staticmethod
    def apply_limits(spec: BoxSpec, profile, caps: dict) -> BoxSpec:
        # Inherited defaults must respect explicit administrator ceilings too.
        updates = {}
        for key, cap_value in caps.items():
            field = 'workspace_max_sessions' if key == 'max_sessions' else key
            if spec.backend == 'e2b' and key not in (
                'timeout_sec',
                'max_sessions',
                'idle_ttl_sec',
                'workspace_quota_mb',
            ):
                continue
            raw = getattr(spec, field)
            if spec.credential_source == 'platform' and key in ('cpus', 'memory_mb') and raw > cap_value:
                # A smaller allocation would no longer match the signed price revision.
                raise BoxValidationError(f'Platform sandbox allocation exceeds the deployment {key} limit')
            if key in profile.locked and raw is not None and raw > cap_value:
                raise BoxValidationError('Deployment profile exceeds workspace limit caps')
            updates[field] = min(raw, cap_value) if raw is not None and raw > 0 else cap_value
        if spec.backend == 'e2b' and spec.host_path_mode == BoxHostMountMode.READ_WRITE:
            # Network transfers own writable E2B data; a host mirror resurrects deleted files.
            updates.update(host_path=None, host_path_mode=BoxHostMountMode.NONE)

        return spec.model_copy(update=updates)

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
