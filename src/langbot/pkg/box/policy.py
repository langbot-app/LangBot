from __future__ import annotations

import enum
import ipaddress
import os
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

import pydantic
from langbot_plugin.box.errors import (
    BoxAdmissionError,
    BoxError,
    BoxRuntimeUnavailableError,
    BoxValidationError,
)
from langbot_plugin.box.models import (
    BUILTIN_PROFILES,
    BoxProfile,
)

from ..api.http.service.tenant import TenantContext, require_workspace_uuid
from .backend_policy import PLATFORM_BACKENDS
from .config import get_box_config, get_raw_box_config

if TYPE_CHECKING:
    from langbot_plugin.box.models import BoxSpec, E2BConnectionConfig

    from ..cloud.sandbox_config import CloudSandboxConfigSnapshot
    from .service import BoxService


def _box_spec():
    """Resolve BoxSpec through service so tests patching service.BoxSpec apply."""
    from . import service

    return service.BoxSpec


_INT_ADAPTER = pydantic.TypeAdapter(int)
_WORKSPACE_LIMIT_KEYS = (
    'timeout_sec',
    'idle_ttl_sec',
    'max_sessions',
    'cpus',
    'memory_mb',
    'pids_limit',
    'workspace_quota_mb',
)


@dataclass(frozen=True, slots=True)
class WorkspaceSandboxSelection(Mapping):
    backend: str | None
    credential_source: Literal['workspace', 'deployment', 'platform', 'none']
    settings_revision: str | None
    e2b_config: Mapping | None = field(repr=False)
    limits: Mapping
    platform_config: CloudSandboxConfigSnapshot | None = field(default=None, repr=False)

    def __getitem__(self, key):
        if key == 'backend':
            return self.backend
        if key == 'e2b':
            if self.e2b_config is None:
                return {}
            return {'revision': self.settings_revision, 'config': dict(self.e2b_config)}
        if key == 'limits':
            return {**self.limits, 'config': dict(self.limits['config'])} if self.limits else {}
        raise KeyError(key)

    def __iter__(self):
        return iter(('backend', 'e2b', 'limits'))

    def __len__(self):
        return 3


class BoxPolicyManager:
    def __init__(self, box: BoxService):
        self._box = box

    def managed_policy_payload(
        self,
        context: TenantContext,
        spec_payload: dict,
        *,
        trusted_artifact_mounts: list[dict] | None = None,
        workspace_credentials: bool = False,
        managed_assistant: bool = False,
    ) -> dict:
        """Reject tenant-owned policy fields and apply the Cloud hard policy.

        ``workspace_credentials`` marks a Cloud E2B sandbox that runs on the
        Workspace's own (BYO) E2B account. Those sandboxes keep the instance
        Box profile defaults for network and resources (the ``default`` profile
        allows network access); session, mount, timeout and quota policy still
        apply.
        """
        box = self._box

        payload = dict(spec_payload)
        if payload.get('local_mounts'):
            raise BoxAdmissionError('Local host mounts are not supported')
        if payload.get('artifact_mounts'):
            raise BoxAdmissionError('Runtime artifact mounts must be composed by the Host')
        if payload.get('host_path') or payload.get('extra_mounts'):
            raise BoxAdmissionError('Host filesystem mounts are not supported')
        if trusted_artifact_mounts:
            from langbot_plugin.box.models import BoxArtifactMountSpec

            payload['artifact_mounts'] = [
                BoxArtifactMountSpec.model_validate(mount).model_dump(mode='json') for mount in trusted_artifact_mounts
            ]
        if not box._cloud_managed:
            payload.pop('credential_source', None)
            payload.pop('sandbox_config_revision', None)
            payload.pop('platform_connection_id', None)
            return payload
        policy = box._admission_policy
        if policy is None:
            raise BoxAdmissionError('Cloud Box sandbox admission policy is unavailable')

        forged_fields = {
            'plan',
            'subscription',
            'managed_sandbox',
            'entitlement',
            'entitlement_revision',
            'max_sessions',
            'max_managed_processes',
            'backend',
            'credential_source',
            'sandbox_config_revision',
            'platform_connection_id',
            'managed_assistant',
        }
        submitted_forged_fields = sorted(forged_fields.intersection(payload))
        if submitted_forged_fields:
            raise BoxAdmissionError(
                'Managed sandbox policy fields are host-controlled: ' + ', '.join(submitted_forged_fields)
            )

        submitted_session_id = str(payload.get('session_id', '') or '').strip()
        if (
            policy.required_backend == 'opensandbox'
            and not workspace_credentials
            and submitted_session_id == 'assistant'
        ):
            if not managed_assistant:
                raise BoxAdmissionError('The assistant session is reserved')
            payload['managed_assistant'] = True
        byo = workspace_credentials and 'e2b' in policy.workspace_backends
        submitted_network = str(getattr(payload.get('network'), 'value', payload.get('network', 'off')) or 'off')
        public = (
            managed_assistant
            and box.assistant_public_network
            and submitted_session_id == 'assistant'
            and submitted_network == 'on'
        )
        if submitted_network != 'off' and not byo and not public:
            raise BoxAdmissionError('Managed sandbox network access is disabled')
        submitted_mount_path = str(payload.get('mount_path', '/workspace') or '/workspace')
        if submitted_mount_path != '/workspace':
            raise BoxAdmissionError('Managed sandbox mount_path is runtime-owned')

        timeout = payload.get('timeout_sec', policy.max_timeout_sec)
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            raise BoxValidationError('timeout_sec must be an integer')
        payload.update(
            {
                'session_id': submitted_session_id or policy.logical_session_id,
                'host_path': None,
                'mount_path': '/workspace',
                'extra_mounts': [],
                'persistent': True,
                'timeout_sec': min(timeout, policy.max_timeout_sec),
                'workspace_quota_mb': policy.workspace_quota_mb,
            }
        )
        if not byo:
            payload.update(
                {
                    'network': 'on' if public else 'off',
                    'cpus': policy.cpus,
                    'memory_mb': policy.memory_mb,
                    'pids_limit': policy.pids_limit,
                    'read_only_rootfs': policy.read_only_rootfs,
                }
            )
        return payload

    def build_spec(self, spec_payload: dict, *, max_timeout_sec: int | None = None) -> BoxSpec:
        box = self._box
        spec_payload = dict(spec_payload)
        if spec_payload.get('host_path') or spec_payload.get('extra_mounts') or spec_payload.get('local_mounts'):
            raise BoxValidationError('Host filesystem mounts are not supported')
        spec_payload.setdefault('env', {})
        if box.default_env:
            merged_env = dict(box.default_env)
            merged_env.update(spec_payload.get('env') or {})
            spec_payload['env'] = merged_env

        configured_defaults = box.configured_workspace_limit_defaults()
        caps = box.workspace_limit_caps()
        if (configured_defaults or caps) and 'backend' not in _box_spec().model_fields:
            raise BoxValidationError('Workspace sandbox limits require an upgraded Box SDK and Runtime')

        if not box._cloud_managed:
            for key, value in configured_defaults.items():
                if key in box.profile.locked:
                    continue
                if key == 'max_sessions':
                    spec_payload.setdefault('workspace_max_sessions', value)
                elif key == 'workspace_quota_mb':
                    if spec_payload.get('workspace_quota_mb') in (None, ''):
                        spec_payload['workspace_quota_mb'] = value
                else:
                    spec_payload.setdefault(key, value)

        if spec_payload.get('workspace_quota_mb') in (None, '') and box.workspace_quota_mb is not None:
            spec_payload['workspace_quota_mb'] = box.workspace_quota_mb

        box._backend_policy.apply_defaults(spec_payload, box.profile, box.custom_image)

        effective_max_timeout = max(
            box.profile.max_timeout_sec,
            configured_defaults.get('timeout_sec') or 0,
            max_timeout_sec or 0,
        )
        box._apply_profile(spec_payload, max_timeout_sec=effective_max_timeout)
        try:
            spec = _box_spec().model_validate(spec_payload)
        except pydantic.ValidationError as exc:
            first_error = exc.errors()[0]
            raise BoxValidationError(first_error.get('msg', 'invalid box arguments')) from None

        return box._backend_policy.apply_limits(spec, box.profile, caps)

    async def resolve_workspace_selection(self, context: TenantContext) -> WorkspaceSandboxSelection:
        box = self._box
        from .settings import get_settings

        timing_started = time.perf_counter()
        saved = await get_settings(box.ap, require_workspace_uuid(context))
        settings_ms = (time.perf_counter() - timing_started) * 1000
        if 'backend' not in _box_spec().model_fields:
            if any(saved.values()):
                raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
            return box._selection(None, {}, {})
        backend = box._admission_policy.required_backend if box._admission_policy else saved['backend']
        backend_info_ms = 0.0
        backend_cache_hit = False
        if backend is None and box._available:
            epoch = box._connection_epoch
            async with box._runtime_backend_info_lock:
                if epoch != box._connection_epoch:
                    raise BoxRuntimeUnavailableError('Box runtime disconnected during backend selection')
                if box._runtime_backend_info is None:
                    backend_started = time.perf_counter()
                    backend_info = await box.client.get_backend_info()
                    backend_info_ms = (time.perf_counter() - backend_started) * 1000
                    if epoch != box._connection_epoch or not box._available:
                        raise BoxRuntimeUnavailableError('Box runtime disconnected during backend selection')
                    box._sync_runtime_backend_info(backend_info)
                else:
                    backend_info = box._runtime_backend_info
                    backend_cache_hit = True
            backend = backend_info.get('name')
        box.ap.logger.info(
            'box_selection_timing '
            f'workspace_uuid={require_workspace_uuid(context)} '
            f'settings_ms={settings_ms:.3f} backend_info_ms={backend_info_ms:.3f} '
            f'backend_cache_hit={backend_cache_hit} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return box._saved_selection(backend, saved)

    def requires_platform_choice(self, backend, saved: dict) -> bool:
        # A deployment switch must not silently turn a Workspace's own
        # provider account into a charge against the Workspace owner.
        box = self._box
        provider = PLATFORM_BACKENDS.get(backend)
        return bool(
            box._cloud_managed
            and provider is not None
            and provider.platform_only
            and saved.get('backend') != backend
            and saved.get('e2b_source') != 'platform'
            and (saved.get('e2b') or saved.get('e2b_source') == 'workspace')
        )

    def saved_selection(self, backend, saved: dict) -> WorkspaceSandboxSelection:
        box = self._box
        if box._uses_workspace_e2b(saved):
            backend = 'e2b'
        if box._requires_platform_choice(backend, saved):
            raise BoxAdmissionError('Select the platform sandbox in Workspace settings before using paid compute')
        e2b = None if saved.get('e2b_source') == 'platform' else saved.get('e2b')
        return box._selection(backend, e2b, saved.get('limits'))

    def selection(self, backend, e2b, limits) -> WorkspaceSandboxSelection:
        box = self._box
        source = 'none'
        platform = None
        config = None
        revision = None
        if backend == 'e2b' and e2b:
            model = box._validate_workspace_e2b(e2b['config'])
            config = MappingProxyType(model.model_dump())
            revision = e2b['revision']
            source = 'workspace'
        elif box._cloud_managed and (platform := box._billing.offer(backend)) is not None:
            source = 'platform'
        elif backend == 'e2b' and str(box._deployment_e2b_config().get('api_key') or '').strip():
            source = 'deployment'
        limits = {**limits, 'config': MappingProxyType(dict(limits['config']))} if limits else {}
        return WorkspaceSandboxSelection(backend, source, revision, config, MappingProxyType(limits), platform)

    async def execution_selection(self, context, backend, e2b, limits) -> WorkspaceSandboxSelection:
        # Cloud must admit and execute using the current server-owned settings.
        box = self._box
        if box._cloud_managed:
            return await box.resolve_workspace_selection(context)
        if backend is None or limits is None or (backend == 'e2b' and e2b is None):
            saved = await box.resolve_workspace_selection(context)
            backend = backend or saved['backend']
            e2b = saved['e2b'] if e2b is None else e2b
            limits = saved.get('limits', {}) if limits is None else limits
        return box._selection(backend, e2b, limits)

    async def resolve_workspace_backend(self, context: TenantContext) -> str | None:
        box = self._box
        return (await box.resolve_workspace_selection(context))['backend']

    def deployment_e2b_config(self) -> dict:
        box = self._box
        config = get_box_config(box.ap).get('e2b') or {}
        return {
            'api_url': os.getenv('E2B_API_URL') or config.get('api_url', ''),
            'sandbox_url': os.getenv('E2B_SANDBOX_URL') or config.get('sandbox_url', ''),
            'api_key': os.getenv('E2B_API_KEY') or config.get('api_key', ''),
            'template': config.get('template') or 'base',
        }

    @property
    def allows_workspace_e2b(self) -> bool:
        box = self._box
        return (
            box._cloud_managed
            and box._admission_policy is not None
            and 'e2b' in box._admission_policy.workspace_backends
        )

    def uses_workspace_e2b(self, saved: dict) -> bool:
        box = self._box
        return bool(
            box.allows_workspace_e2b
            and saved.get('backend') == 'e2b'
            and saved.get('e2b')
            and saved.get('e2b_source') != 'platform'
        )

    @staticmethod
    def reject_disallowed_cloud_e2b_endpoint(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != 'https':
            raise BoxValidationError('Cloud E2B endpoints require HTTPS')
        try:
            host = (parts.hostname or '').encode('idna').decode('ascii').lower().rstrip('.')
        except UnicodeError:
            raise BoxValidationError('Invalid E2B endpoint hostname') from None
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            labels = host.split('.')
            # A numeric final label may be interpreted as a non-canonical IP address.
            public = (
                len(labels) > 1
                and not host.endswith(('.localhost', '.local', '.internal', '.svc'))
                and not re.fullmatch(r'(?:0x[0-9a-f]+|[0-9]+)', labels[-1])
                and all(re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', label) for label in labels)
            )
        else:
            if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
                addr = addr.ipv4_mapped
            public = addr.is_global and not addr.is_multicast and not addr.is_reserved
        if not public:
            raise BoxValidationError('E2B endpoints cannot target local, private, or cluster-internal addresses')

    async def prepare_e2b_config(self, context: TenantContext, draft: dict) -> E2BConnectionConfig:
        box = self._box
        from .settings import get_settings

        if 'backend' not in _box_spec().model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        if box._cloud_managed and not box.allows_workspace_e2b:
            raise BoxValidationError('Custom E2B configuration is restricted by platform policy')
        if not isinstance(draft, dict) or set(draft) - {'api_url', 'sandbox_url', 'api_key', 'template'}:
            raise BoxValidationError('Invalid E2B connection configuration')
        entry = (await get_settings(box.ap, context.workspace_uuid))['e2b']
        from langbot_plugin.box.models import DEFAULT_E2B_API_URL, DEFAULT_E2B_SANDBOX_URL

        if entry:
            current = entry['config']
            config = {**current, **draft}
        else:
            if box._cloud_managed:
                # Never inherit platform-managed deployment credentials into a tenant workspace draft.
                current = {
                    'api_url': DEFAULT_E2B_API_URL,
                    'sandbox_url': DEFAULT_E2B_SANDBOX_URL,
                    'api_key': '',
                    'template': 'base',
                }
            else:
                dep = box._deployment_e2b_config()
                current = {
                    'api_url': dep.get('api_url') or DEFAULT_E2B_API_URL,
                    'sandbox_url': dep.get('sandbox_url') or DEFAULT_E2B_SANDBOX_URL,
                    'api_key': dep.get('api_key', ''),
                    'template': dep.get('template') or 'base',
                }
            config = {**current}
            for key in ('api_url', 'sandbox_url', 'template'):
                if isinstance(draft.get(key), str) and draft[key].strip():
                    config[key] = draft[key].strip()
            if 'api_key' in draft:
                config['api_key'] = draft['api_key']
        if not draft.get('api_key'):
            if any(
                str(config.get(key, '')).strip().rstrip('/') != str(current.get(key, '')).strip().rstrip('/')
                for key in ('api_url', 'sandbox_url')
            ):
                raise BoxValidationError('A new API key is required when E2B addresses change')
            config['api_key'] = current.get('api_key', '')
        return box._validate_workspace_e2b(config)

    def validate_workspace_e2b(self, config: dict) -> E2BConnectionConfig:
        box = self._box
        from langbot_plugin.box.models import E2BConnectionConfig

        try:
            model = E2BConnectionConfig.model_validate(config)
        except (pydantic.ValidationError, ValueError):
            raise BoxValidationError('Provide valid E2B API URL, sandbox URL and API key') from None
        if box._cloud_managed:
            if not model.api_key.strip():
                raise BoxValidationError('Provide a valid E2B API key')
            box._reject_disallowed_cloud_e2b_endpoint(model.api_url)
            box._reject_disallowed_cloud_e2b_endpoint(model.sandbox_url)
            if not all(
                box._admission_policy.allows_workspace_endpoint(url) for url in (model.api_url, model.sandbox_url)
            ):
                raise BoxValidationError('This E2B endpoint requires operator approval')
        return model

    def configured_workspace_limit_defaults(self) -> dict:
        box = self._box
        config = get_box_config(box.ap)
        from .settings import WorkspaceLimits

        try:
            return WorkspaceLimits.model_validate(config.get('workspace_limit_defaults') or {}).model_dump(
                exclude_none=True
            )
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid deployment workspace limit defaults') from None

    def workspace_limit_caps(self) -> dict:
        box = self._box
        config = get_box_config(box.ap)
        from .settings import WorkspaceLimits

        try:
            caps = WorkspaceLimits.model_validate(config.get('workspace_limit_caps') or {}).model_dump(
                exclude_none=True
            )
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid deployment workspace limit caps') from None
        if not box._cloud_managed and not config.get('allow_workspace_capacity_expansion', True):
            node_limit = (config.get('limits') or {}).get('max_sessions', 64)
            if type(node_limit) is not int or node_limit < 1:
                raise BoxValidationError('Invalid box.limits.max_sessions')
            caps['max_sessions'] = min(node_limit, caps.get('max_sessions', node_limit))
        if box._cloud_managed and box._admission_policy is not None:
            ceiling = min(box._admission_policy.max_timeout_sec, box.profile.max_timeout_sec)
            if 'timeout_sec' in box.profile.locked:
                ceiling = min(ceiling, box.profile.timeout_sec)
            caps['timeout_sec'] = min(ceiling, caps.get('timeout_sec', ceiling))
        return caps

    def workspace_limit_defaults(self, *, session_ttl_sec: int | None = None) -> dict:
        box = self._box
        caps = box.workspace_limit_caps()
        effective_ttl = session_ttl_sec if (isinstance(session_ttl_sec, int) and session_ttl_sec > 0) else 300
        if box._cloud_managed and box._admission_policy is not None:
            policy = box._admission_policy
            quota = policy.workspace_quota_mb if policy.workspace_quota_mb > 0 else None
            defaults = {
                'timeout_sec': policy.max_timeout_sec,
                'idle_ttl_sec': effective_ttl,
                'max_sessions': policy.max_sessions,
                'cpus': policy.cpus,
                'memory_mb': policy.memory_mb,
                'pids_limit': policy.pids_limit,
                'workspace_quota_mb': quota,
            }
        else:
            config = get_box_config(box.ap)
            raw_max_sessions = (config.get('limits') or {}).get('max_sessions', 64)
            base_max_sessions = (
                raw_max_sessions
                if isinstance(raw_max_sessions, int)
                and not isinstance(raw_max_sessions, bool)
                and raw_max_sessions >= 1
                else 64
            )
            raw_quota = box.workspace_quota_mb if box.workspace_quota_mb is not None else box.profile.workspace_quota_mb
            quota = raw_quota if (isinstance(raw_quota, int) and raw_quota > 0) else None
            defaults = {
                'timeout_sec': box.profile.timeout_sec,
                'idle_ttl_sec': effective_ttl,
                'max_sessions': base_max_sessions,
                'cpus': box.profile.cpus,
                'memory_mb': box.profile.memory_mb,
                'pids_limit': box.profile.pids_limit,
                'workspace_quota_mb': quota,
            }
            for key, value in box.configured_workspace_limit_defaults().items():
                if key not in box.profile.locked:
                    defaults[key] = value
        for key, cap_value in caps.items():
            current = defaults.get(key)
            defaults[key] = min(current, cap_value) if current is not None else cap_value
        return defaults

    def limit_capabilities(self, item: dict) -> dict:
        box = self._box
        capabilities = dict(item.get('limit_capabilities') or {})
        if box._cloud_managed:
            managed = dict.fromkeys(_WORKSPACE_LIMIT_KEYS, False)
            managed['timeout_sec'] = (
                box._admission_policy is not None
                and item.get('name')
                in (box._admission_policy.required_backend, *box._admission_policy.workspace_backends)
                and capabilities.get('timeout_sec') is True
                and 'timeout_sec' not in box.profile.locked
            )
            return managed
        for key in getattr(box.profile, 'locked', ()):
            capabilities[key] = False
        capabilities['workspace_quota_mb'] = (
            capabilities.get('workspace_quota_mb') is True and 'workspace_quota_mb' not in box.profile.locked
        )
        return capabilities

    def prepare_limits(self, limits: dict, backend: str, settings: dict) -> dict:
        box = self._box
        from .settings import WorkspaceLimits

        try:
            values = WorkspaceLimits.model_validate(limits).model_dump(exclude_none=True)
        except pydantic.ValidationError:
            raise BoxValidationError('Invalid workspace sandbox limits') from None
        item = next((item for item in settings['backends'] if item['name'] == backend), {})
        capabilities = item.get('limit_capabilities') or {}
        caps = box.workspace_limit_caps()
        for key, value in values.items():
            if not capabilities.get(key):
                raise BoxValidationError(f'{key} is not supported by this backend or deployment policy')
            if key in caps and value > caps[key]:
                raise BoxValidationError(f'{key} exceeds the deployment limit')
        return values

    @staticmethod
    def apply_workspace_limits(payload: dict, entry: dict) -> dict:
        payload = dict(payload)
        values = entry.get('config', {})
        for key, value in values.items():
            if key == 'timeout_sec':
                try:
                    requested = _INT_ADAPTER.validate_python(payload.get(key, value))
                except pydantic.ValidationError:
                    raise BoxValidationError('timeout_sec must be an integer') from None
                payload[key] = min(requested, value)
            else:
                payload['workspace_max_sessions' if key == 'max_sessions' else key] = value
        return payload

    def check_backend_profile(self, item: dict) -> dict:
        box = self._box
        return box._backend_policy.check_profile(item, box.profile)

    async def get_workspace_backend_settings(
        self,
        context: TenantContext,
        *,
        refresh: bool = False,
        e2b_draft: dict | None = None,
        e2b_model: E2BConnectionConfig | None = None,
        e2b_source: Literal['platform', 'workspace'] | None = None,
        validate_e2b_template: bool = False,
    ) -> dict:
        box = self._box
        from .settings import get_settings

        await box._validated_execution_context(context)
        if 'backend' not in _box_spec().model_fields:
            raise BoxValidationError('Workspace sandbox settings require an upgraded Box SDK and Runtime')
        saved = await get_settings(box.ap, context.workspace_uuid)
        entry = saved['e2b'] if not box._cloud_managed or box.allows_workspace_e2b else None
        if e2b_source == 'platform':
            raise BoxValidationError('Platform E2B is no longer available; select OpenSandbox')
        model = (
            e2b_model
            if e2b_model is not None
            else await box._prepare_e2b_config(context, e2b_draft)
            if e2b_draft is not None
            else box._validate_workspace_e2b(entry['config'])
            if entry
            else None
        )
        if model is not None:
            private = model.model_dump()
        elif box._cloud_managed:
            private = {}
        else:
            private = box._deployment_e2b_config()
        public = {key: private.get(key, '') for key in ('api_url', 'sandbox_url', 'template')}
        public.update(
            api_key_configured=bool(private.get('api_key')),
            source='workspace' if (entry or model is not None) else 'deployment',
        )
        backends = []
        if box._available:
            options = {'refresh': refresh, 'validate_e2b_template': validate_e2b_template}
            if getattr(box.client, 'supports_workspace_probes', False) is True:
                options['workspace_uuid'] = context.workspace_uuid
            if model is not None:
                options['e2b_config'] = model
            backends = await box.client.get_backends(**options)
            box._record_managed_process_capabilities(backends)
            backends = [
                dict(box._check_backend_profile(item), limit_capabilities=box._limit_capabilities(item))
                for item in backends
            ]
            if box._cloud_managed:
                backends = [
                    dict(item, available=False, reason='policy_restricted')
                    if item['name']
                    not in (box._admission_policy.required_backend, *box._admission_policy.workspace_backends)
                    else item
                    for item in backends
                ]
        effective = saved['backend'] or ((await box.client.get_backend_info()).get('name') if box._available else None)
        session_ttl_sec: int | None = None
        if box._available:
            try:
                runtime_status = await box.client.get_status(action_context=box._action_context(context))
                raw_ttl = runtime_status.get('session_ttl_sec') if isinstance(runtime_status, dict) else None
                if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool) and raw_ttl > 0:
                    session_ttl_sec = raw_ttl
            except Exception:
                pass
        result = {
            'backend': saved['backend'],
            'effective_backend': effective,
            'platform_sandbox': None,
            'backends': backends,
            'enabled': box._enabled,
            'e2b': public,
            'e2b_configurable': not box._cloud_managed or box.allows_workspace_e2b,
            'limits': (saved.get('limits') or {}).get('config', {}),
            'limit_defaults': box.workspace_limit_defaults(session_ttl_sec=session_ttl_sec),
            'limit_caps': box.workspace_limit_caps(),
        }
        if box._cloud_managed and box._admission_policy is not None:
            required = box._admission_policy.required_backend
            result['effective_backend'] = 'e2b' if box._uses_workspace_e2b(saved) else required
            platform_cfg = box._billing.snapshot()
            if platform_cfg is not None and platform_cfg.backend == required == 'opensandbox':
                summary = platform_cfg.public_summary()
                if box._requires_platform_choice(required, saved):
                    summary['requires_confirmation'] = True
                result['platform_sandbox'] = summary
        return result

    async def test_workspace_backend(self, context: TenantContext, backend: str) -> dict:
        """Check the selected image via the authenticated, quota-bound execution path."""
        box = self._box
        if box._cloud_managed:
            raise BoxValidationError('This deployment does not allow workspace execution probes')
        settings = await box.get_workspace_backend_settings(context, refresh=True)
        item = next((row for row in settings['backends'] if row['name'] == backend), None)
        if not item or not item['available'] or not (item.get('capabilities') or {}).get('execution_probe'):
            raise BoxValidationError('The selected sandbox backend is unavailable')
        marker = uuid.uuid4().hex
        start = time.monotonic()
        try:
            result = await box.execute_in_context(
                context,
                {'cmd': 'printf ' + marker, 'timeout_sec': 8},
                selected_backend=backend,
                ephemeral=True,
                require_cleanup=True,
            )
            ok = result.ok and result.stdout == marker and result.backend_name == backend
        except BoxError:
            ok = False
        item['probe'] = {'ok': ok, 'duration_ms': int((time.monotonic() - start) * 1000)}
        if not ok:
            item.update(available=False, reason='probe_failed')
        return settings

    async def set_workspace_backend(
        self,
        context: TenantContext,
        backend: str,
        *,
        e2b_draft: dict | None = None,
        e2b_source: Literal['platform', 'workspace'] | None = None,
        limits: dict | None = None,
    ) -> dict:
        box = self._box
        from .settings import SELECTABLE_BACKENDS, get_settings, set_backend

        if backend not in SELECTABLE_BACKENDS:
            raise BoxValidationError('Unsupported sandbox backend')
        provider = PLATFORM_BACKENDS.get(backend)
        if box._cloud_managed and provider and provider.platform_only:
            if e2b_source is not None or e2b_draft is not None:
                raise BoxValidationError('Platform sandbox does not accept workspace credentials')
            if not box._billing.ready or box._billing.offer(backend) is None:
                raise BoxValidationError('Platform sandbox is not available')
        model = None
        e2b_to_save: dict | None = None
        persisted_source: Literal['platform', 'workspace'] | None = e2b_source
        check_source: Literal['platform', 'workspace'] | None = e2b_source
        if backend == 'e2b':
            if e2b_source == 'platform':
                raise BoxValidationError('Platform E2B is no longer available; select OpenSandbox')
            elif e2b_draft is not None:
                model = await box._prepare_e2b_config(context, e2b_draft)
                e2b_to_save = model.model_dump()
                check_source = 'workspace'
                persisted_source = 'workspace'
            elif e2b_source == 'workspace' or box._cloud_managed:
                saved = await get_settings(box.ap, context.workspace_uuid)
                entry = saved.get('e2b')
                if not entry:
                    raise BoxValidationError('E2B credentials are required')
                model = box._validate_workspace_e2b(entry['config'])
                check_source = 'workspace'
                persisted_source = 'workspace'
        elif e2b_draft is not None:
            model = await box._prepare_e2b_config(context, e2b_draft)
            e2b_to_save = model.model_dump()
        settings = await box.get_workspace_backend_settings(
            context, refresh=True, e2b_model=model, e2b_source=check_source
        )
        if not any(item['name'] == backend and item['available'] for item in settings['backends']):
            raise BoxValidationError('The selected sandbox backend is unavailable')
        values = limits if limits is not None else settings.get('limits', {})
        checked_limits = box._prepare_limits(values, backend, settings)
        await set_backend(
            box.ap,
            context.workspace_uuid,
            backend,
            e2b_config=e2b_to_save,
            e2b_source=persisted_source,
            limits=checked_limits if limits is not None else None,
        )
        await box._sync_runtime_max_sessions(checked_limits.get('max_sessions'))
        return await box.get_workspace_backend_settings(context)

    async def reset_workspace_backend(self, context: TenantContext) -> dict:
        box = self._box
        from .settings import reset_settings

        await box._validated_execution_context(context)
        await reset_settings(box.ap, context.workspace_uuid)
        return {'reset': True}

    def workspace_backend_payload(self, payload: dict, selection: WorkspaceSandboxSelection) -> dict:
        box = self._box
        payload = box._apply_workspace_limits(payload, selection.limits)
        payload.pop('e2b_config', None)
        backend = selection.backend
        if backend is not None:
            payload['backend'] = backend
        if selection.credential_source == 'platform':
            box._billing.bind(payload, selection.platform_config)
        elif backend == 'e2b':
            config = selection.e2b_config
            if config is not None:
                payload['e2b_config'] = dict(config)
            payload['image'] = (config or box._deployment_e2b_config()).get('template') or 'base'
            payload['credential_source'] = 'workspace' if selection.credential_source == 'workspace' else 'local'
        if box._cloud_managed:
            return payload

        if selection.limits.get('config'):
            marker = '-limits-' + selection.limits['revision']
            if marker not in payload['session_id']:
                payload['session_id'] += marker
        if backend is not None:
            suffix = '-backend-' + backend
            if selection.settings_revision:
                suffix += '-' + selection.settings_revision
            if not payload['session_id'].endswith(suffix):
                payload['session_id'] += suffix
        return payload

    def local_config(self) -> dict:
        """Return ``box.local`` from instance config.

        Environment overrides are applied uniformly by
        ``LoadConfigStage._apply_env_overrides_to_config`` before this is read,
        so no box-specific env parsing happens here.
        """
        box = self._box
        return dict(get_raw_box_config(box.ap).get('local') or {})

    def load_enabled(self) -> bool:
        """Read ``box.enabled`` (top-level, not ``box.local.*``). Default True
        — disabling is opt-in. Accepts bool, ``'true'``/``'false'`` strings,
        and the standard env-overridden truthy values that
        ``LoadConfigStage._apply_env_overrides_to_config`` produces."""
        box = self._box
        raw = get_box_config(box.ap).get('enabled', True)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() not in ('false', '0', 'no', 'off', '')

    def load_custom_image(self) -> str | None:
        box = self._box
        raw = str(box._local_config().get('image', '') or '').strip()
        return raw or None

    def load_workspace_quota_mb(self) -> int | None:
        box = self._box
        raw_value = box._local_config().get('workspace_quota_mb')
        if raw_value in (None, ''):
            return None
        try:
            value = _INT_ADAPTER.validate_python(raw_value)
        except pydantic.ValidationError as exc:
            raise BoxValidationError('workspace_quota_mb must be an integer greater than or equal to 0') from exc
        if value < 0:
            raise BoxValidationError('workspace_quota_mb must be greater than or equal to 0')
        return value

    def load_default_env(self) -> dict[str, str]:
        """Return ``box.local.env`` as operator-provided sandbox defaults.

        These values are merged into every Box exec payload so sandbox commands
        can read settings such as a service base URL. A per-call ``env`` supplied
        by the agent or caller overrides the matching defaults. Non-dict configs
        and non-string keys or values are ignored.

        The setting is instance-wide, so it is disabled in multi-workspace
        deployments to keep operator values from reaching every tenant's sandbox.
        """
        box = self._box
        raw_env = box._local_config().get('env')
        if not isinstance(raw_env, dict):
            return {}
        if box._cloud_managed:
            if raw_env:
                box.ap.logger.warning('box.local.env is ignored in multi-workspace deployments.')
            return {}

        env: dict[str, str] = {}
        for key, value in raw_env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            normalized_key = key.strip()
            if not normalized_key:
                continue
            env[normalized_key] = value
        return env

    def load_profile(self) -> BoxProfile:
        box = self._box
        profile_name = str(box._local_config().get('profile', 'default')).strip() or 'default'

        profile = BUILTIN_PROFILES.get(profile_name)
        if profile is None:
            available = ', '.join(sorted(BUILTIN_PROFILES))
            raise BoxValidationError(f"unknown box profile '{profile_name}', available profiles: {available}")
        return profile

    def apply_profile(self, params: dict, *, max_timeout_sec: int | None = None):
        """Merge profile defaults into *params* in-place, enforce locked fields and clamp timeout."""
        box = self._box
        profile = box.profile
        _PROFILE_FIELDS = (
            'image',
            'network',
            'timeout_sec',
            'host_path_mode',
            'cpus',
            'memory_mb',
            'pids_limit',
            'read_only_rootfs',
            'workspace_quota_mb',
        )

        for field in _PROFILE_FIELDS:
            profile_value = getattr(profile, field)
            raw_value = profile_value.value if isinstance(profile_value, enum.Enum) else profile_value

            if field in profile.locked:
                params[field] = raw_value
            elif field not in params:
                params[field] = raw_value

        timeout = params.get('timeout_sec')
        try:
            normalized_timeout = _INT_ADAPTER.validate_python(timeout)
        except pydantic.ValidationError:
            return

        timeout_ceiling = (
            profile.max_timeout_sec
            if 'timeout_sec' in profile.locked or max_timeout_sec is None
            else max(profile.max_timeout_sec, max_timeout_sec)
        )
        if normalized_timeout > timeout_ceiling:
            params['timeout_sec'] = timeout_ceiling
