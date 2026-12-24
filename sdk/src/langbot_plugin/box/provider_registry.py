"""Box provider registration, selection and scoped resolution.

Registration is local to the deployment. Probes and startup consult the same
profile. A recovery receipt always uses its original provider, even if a
different provider is now configured for new sessions.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable

from . import e2b_recovery, opensandbox_managed
from .backend import (
    BaseSandboxBackend,
    DockerBackend,
    ManagedLifecycle,
    MeteredSandboxBackend,
)
from .errors import BoxAdmissionError, BoxBackendUnavailableError
from .host_backend import HostProcessBackend
from .models import BoxSpec, E2BConnectionConfig
from .nsjail_backend import NsjailBackend
from .opensandbox_backend import OpenSandboxBackend

if TYPE_CHECKING:
    from .runtime import BoxRuntime


def _e2b_backend(logger: logging.Logger, connection: E2BConnectionConfig | None = None):
    from .e2b_backend import E2BSandboxBackend

    return E2BSandboxBackend(logger, connection_config=connection)


def _optional_e2b(logger: logging.Logger) -> BaseSandboxBackend | None:
    try:
        return _e2b_backend(logger)
    except ImportError:
        logger.debug("e2b package not installed, E2B backend unavailable")
        return None


@dataclass(frozen=True, slots=True)
class ProviderProfile:
    """Static policy available before a provider is loaded or initialized."""

    name: str
    build: Callable[[logging.Logger], BaseSandboxBackend | None] | None = None
    local: bool = False
    probe_order: int | None = None
    workspace_factory: Callable | None = None
    recovery: Callable | None = None
    lifecycle: ManagedLifecycle = ManagedLifecycle()

    def limits(self, backend: BaseSandboxBackend | None) -> dict[str, bool]:
        # Preserve the discovery response for unconfigured providers. When
        # loaded, the actual execution host attests which limits it enforces.
        hard = self.local if backend is None else backend.supports_hard_resource_limits
        quota = (
            self.local or self.workspace_factory is not None
            if backend is None
            else backend.supports_durable_local_workspace
            or backend.handles_workspace_quota_natively
        )
        return {
            "timeout_sec": True,
            "idle_ttl_sec": True,
            "max_sessions": True,
            "cpus": hard,
            "memory_mb": hard,
            "pids_limit": hard,
            "workspace_quota_mb": quota,
            **(backend.resource_limits if backend is not None else {}),
        }


# Startup priority and the stable public discovery order are independent.
_BUILTINS = (
    ProviderProfile("docker", DockerBackend, local=True, probe_order=0),
    ProviderProfile("nsjail", NsjailBackend, local=True, probe_order=2),
    ProviderProfile(
        "e2b",
        _optional_e2b,
        probe_order=1,
        workspace_factory=_e2b_backend,
        recovery=e2b_recovery.owned_ids,
    ),
    ProviderProfile("host", HostProcessBackend),
    ProviderProfile(
        OpenSandboxBackend.name,
        recovery=opensandbox_managed.owned_ids,
        lifecycle=ManagedLifecycle(
            retains_units=True,
            uses_file_pool=True,
            retire_on_uncertain=True,
            replace_on_network_change=True,
            require_running_before_pause=True,
            supports_public_assistant=True,
        ),
    ),
)
_PROFILES = {profile.name: profile for profile in _BUILTINS}
_DEFAULT = ProviderProfile("")
OPTIONAL_BACKENDS = (OpenSandboxBackend,)


def profile_for(name: str | None) -> ProviderProfile:
    if not isinstance(name, str):
        return _DEFAULT
    return _PROFILES.get(name) or ProviderProfile(name)


class ProviderRegistry:
    def __init__(
        self,
        owner: BoxRuntime,
        supplied: list[BaseSandboxBackend | None] | None,
        session_ttl_sec: int,
    ):
        self._runtime = owner
        self._activated: set[str] = set()
        if supplied is None:
            supplied = [p.build(owner.logger) for p in _BUILTINS if p.build is not None]
            supplied.extend(
                factory(owner.logger, session_ttl_sec)
                for factory in OPTIONAL_BACKENDS
                if factory.configured()
            )
        self.backends = supplied

    def validate_config(self, config: dict) -> None:
        for backend in self.backends:
            if backend is None or backend.name not in config:
                continue
            settings = config[backend.name]
            if not isinstance(settings, dict):
                raise ValueError(f"box.{backend.name} must be an object")
            backend.validate_config(settings)

    def configure(self, config: dict, *, previous: dict | None = None) -> None:
        """Update loaded providers without running orphan cleanup again on reload."""
        rt = self._runtime
        for backend in self.backends:
            if backend is None:
                continue
            if backend.supports_artifact_cache_mount:
                backend.artifact_cache_parent = rt._docker_artifact_cache_parent()
            # An omitted section leaves this provider alone. An explicit
            # empty section restores the provider's own defaults.
            settings = config.get(backend.name)
            if settings is not None and (
                previous is None or previous.get(backend.name) != settings
            ):
                backend.configure(settings)
                rt._initialized_backends.discard(backend.name)

    def require_current(self, config: dict) -> None:
        # A delayed probe cannot repopulate caches cleared by an intervening INIT.
        if self._runtime._box_config is not config:
            raise BoxBackendUnavailableError(
                "Box provider configuration changed during selection"
            )

    def registered(self, name: str | None) -> BaseSandboxBackend | None:
        for backend in self.backends:
            if backend is not None and backend.name == name:
                return backend
        return None

    def probes(self):
        rt = self._runtime
        yield from sorted(
            (p for p in _BUILTINS if p.probe_order is not None),
            key=lambda p: p.probe_order,
        )
        for provider in OPTIONAL_BACKENDS:
            name = provider.name
            if rt.admission_required and rt.admission_policy.required_backend != name:
                continue
            if (
                self.registered(name) is not None
                or rt._box_config.get("backend") == name
            ):
                yield profile_for(name)

    def allows_workspace_connection(
        self, profile: ProviderProfile, connection: E2BConnectionConfig | None
    ) -> bool:
        policy = self._runtime.admission_policy
        return (
            profile.workspace_factory is not None
            and profile.name in policy.workspace_backends
            and connection is not None
            and policy.allows_workspace_endpoint(connection.api_url)
            and policy.allows_workspace_endpoint(connection.sandbox_url)
        )

    def restriction(
        self,
        name: str,
        connection: E2BConnectionConfig | None,
        credential_source: str = "workspace",
    ) -> str | None:
        rt = self._runtime
        if not rt.admission_required or name == rt.admission_policy.required_backend:
            return None
        profile = profile_for(name)
        policy = rt.admission_policy
        if (
            credential_source != "platform"
            and name in policy.workspace_backends
            and profile.workspace_factory
        ):
            if self.allows_workspace_connection(profile, connection):
                return None
            if connection is None:
                return "missing_credentials"
        return "policy_restricted"

    def validate_funding(self, spec: BoxSpec) -> None:
        backend = self.registered(spec.backend)
        metered = backend if isinstance(backend, MeteredSandboxBackend) else None
        platform = spec.credential_source == "platform"
        if (
            metered is not None
            and metered.requires_platform_account
            and self._runtime.admission_required != platform
        ):
            raise BoxAdmissionError(
                "Platform sandbox requires a versioned, ephemeral metered connection"
            )
        if platform:
            if (
                metered is None
                or spec.sandbox_config_revision is None
                or spec.durable_workspace is not None
            ):
                raise BoxAdmissionError(
                    "Platform usage requires a versioned, ephemeral metered connection"
                )
            metered.validate_platform_connection(spec)

    async def resolve(
        self,
        name: str | None,
        connection: E2BConnectionConfig | None,
        *,
        credential_source: str,
    ) -> BaseSandboxBackend:
        rt = self._runtime
        if name is None:
            backend = await self.default()
            if backend is None:
                raise BoxBackendUnavailableError(
                    "LangBot Box backend unavailable. Install and start Docker or "
                    "nsjail, configure E2B or OpenSandbox, or explicitly select the unsafe host backend."
                )
            return backend
        config = rt._box_config
        if self.restriction(name, connection, credential_source):
            raise BoxAdmissionError(
                "policy_restricted: Backend is restricted by managed sandbox policy"
            )
        if (
            connection is not None
            and (factory := profile_for(name).workspace_factory) is not None
        ):
            # Never cache a workspace connection on the deployment singleton.
            backend = factory(rt.logger, connection)
            backend.instance_id = rt.instance_id
            backend.event_counts = rt.backend_event_counts
            await backend.initialize()
            self.require_current(config)
            return backend
        async with rt._backend_lock:
            self.require_current(config)
            backend = self.registered(name)
            if backend is None:
                raise BoxBackendUnavailableError(f"Backend {name} is not registered")
            if name not in rt._initialized_backends:
                await backend.initialize()
                self.require_current(config)
                await self.activate(backend)
            return backend

    async def activate(self, backend: BaseSandboxBackend) -> None:
        rt = self._runtime
        config = rt._box_config
        backend.instance_id = rt.instance_id
        if rt._can_cleanup_orphans and backend.name not in self._activated:
            try:
                await backend.cleanup_orphaned_containers(rt.instance_id)
            except Exception as exc:
                rt.logger.warning(
                    "Box orphan cleanup failed for %s: %s", backend.name, exc
                )
            self._activated.add(backend.name)
        self.require_current(config)
        rt._initialized_backends.add(backend.name)

    def default_target(self) -> str:
        rt = self._runtime
        forced = (rt._box_config.get("backend") or "").strip()
        if not forced and rt.admission_required:
            return rt.admission_policy.required_backend
        return forced

    def invalidate_default(self, previous: str) -> None:
        # Live sessions own their backend, independent of the selection
        # cached for future allocations.
        rt = self._runtime
        current = rt._backend
        if current is not None and (
            not rt._sessions
            or current.name not in rt._initialized_backends
            or self.default_target() not in (previous, current.name)
        ):
            rt._backend = None

    async def default(self) -> BaseSandboxBackend | None:
        rt = self._runtime
        if rt._backend is None:
            async with rt._backend_lock:
                if rt._backend is None:
                    selected = await rt._select_backend()
                    if (
                        selected is not None
                        and selected.name not in rt._initialized_backends
                    ):
                        await self.activate(selected)
                    rt._backend = selected
        return rt._backend

    async def select(self) -> BaseSandboxBackend | None:
        config = self._runtime._box_config
        selected = await self._select_candidate()
        self.require_current(config)
        return selected

    async def _select_candidate(self) -> BaseSandboxBackend | None:
        rt = self._runtime
        forced = self.default_target()
        source = (
            "box.backend"
            if (rt._box_config.get("backend") or "").strip()
            else "box.admission.required_backend"
        )

        for backend in self.backends:
            if backend is None:
                continue
            if forced and forced != "local":
                if backend.name != forced:
                    continue
            elif (
                backend.explicit_only
                or getattr(backend, "unsafe_direct_execution", False)
                or (forced == "local" and not profile_for(backend.name).local)
            ):
                continue
            try:
                if backend.name not in rt._initialized_backends:
                    await backend.initialize()
                # Managed readiness must attest isolation with Workspace context.
                if rt.admission_required or await backend.is_available():
                    rt.logger.info(
                        "LangBot Box using backend: %s%s",
                        backend.name,
                        f" (forced via {source}={forced})" if forced else "",
                    )
                    return backend
            except Exception as exc:
                rt.logger.warning(
                    "LangBot Box backend %s probe failed: %s", backend.name, exc
                )
        if forced:
            rt.logger.error("LangBot Box backend unavailable (%s=%s)", source, forced)
        else:
            rt.logger.warning(
                "LangBot Box has no available sandbox backend. Unsafe host execution requires explicit selection."
            )
        return None
