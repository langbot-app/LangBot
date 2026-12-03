"""Multica Agent plugin entry point."""

from __future__ import annotations

import time
import typing

from langbot_plugin.api.definition.plugin import BasePlugin
from pkg.i18n import DEFAULT_LANGUAGE, normalize_language

if typing.TYPE_CHECKING:
    from pkg.multica_client import AsyncMulticaClient

# A renamed issue prefix is picked up after this long.
WORKSPACE_TTL = 600.0
# The same issue is not shown again in the same group for this long. This also stops
# two bots with this plugin from answering each other's cards forever.
ISSUE_COOLDOWN = 300.0


def installation_scope(binding) -> str:
    """Process-cache scope of one installation; dedicated workers have no binding."""
    if binding is None:
        return "dedicated"
    return f"{binding.instance_uuid}:{binding.workspace_uuid}:{binding.installation_uuid}"


class TTLCache:
    """Small monotonic-clock TTL map; expired entries are dropped on every write."""

    def __init__(self, ttl: float):
        self.ttl = ttl
        self._items: dict[tuple, tuple[float, typing.Any]] = {}

    def get(self, key: tuple) -> typing.Any:
        expires, value = self._items.get(key, (0.0, None))
        return value if expires > time.monotonic() else None

    def set(self, key: tuple, value: typing.Any) -> None:
        now = time.monotonic()
        self._items = {k: item for k, item in self._items.items() if item[0] > now}
        self._items[key] = (now + self.ttl, value)

    def pop(self, key: tuple) -> None:
        self._items.pop(key, None)


class _InstallationCache:
    def __init__(self):
        self.workspaces = TTLCache(WORKSPACE_TTL)
        self.shown = TTLCache(ISSUE_COOLDOWN)


class MulticaAgentPlugin(BasePlugin):
    """Multica Agent plugin."""

    def __init__(self):
        super().__init__()
        # Keyed by installation, released in on_installation_revoked().
        self._caches: dict[str, _InstallationCache] = {}

    async def initialize(self) -> None:
        """Initialize the plugin."""
        pass

    async def on_installation_revoked(self, binding) -> None:
        self._caches.pop(installation_scope(binding), None)

    def get_language(self) -> str:
        """Language configured for the current invocation.

        Read on every call, never cached in initialize(): in the shared runtime one
        object graph serves every installation, so installation config is only
        resolvable per invocation.
        """
        return normalize_language(self.get_config().get("language") or DEFAULT_LANGUAGE)

    def _cache(self) -> _InstallationCache:
        return self._caches.setdefault(installation_scope(self.get_installation_binding()), _InstallationCache())

    async def get_issue_workspace(self, client: AsyncMulticaClient) -> dict[str, str]:
        """``{"prefix", "slug"}`` of the client's workspace, cached per installation."""
        cache = self._cache().workspaces
        key = (client.server_url, client.workspace_id)
        workspace = cache.get(key)
        if workspace is None:
            workspace = await client.get_workspace()
            cache.set(key, workspace)
        return workspace

    def claim_issue(self, key: tuple) -> bool:
        """Reserve showing an issue in a group; False while it is cooling down."""
        shown = self._cache().shown
        if shown.get(key):
            return False
        shown.set(key, True)
        return True

    def release_issue(self, key: tuple) -> None:
        self._cache().shown.pop(key)
