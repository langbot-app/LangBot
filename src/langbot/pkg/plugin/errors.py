"""Shared plugin operation errors without runtime or application imports."""


class PluginRuntimeNotConnectedError(RuntimeError):
    """Raised when plugin runtime operations are requested before connection."""


class PluginConfigConflict(RuntimeError):
    """The saved installation or configuration changed since the editor read it."""


class PluginNotInstalledError(ValueError):
    """The plugin has no installation in the current Workspace."""


class PluginTombstonedError(ValueError):
    """The plugin remains installed but requires manual restoration."""


class PluginInstallationFailedError(RuntimeError):
    """Stable Runtime desired-state failure for one plugin installation."""

    def __init__(
        self,
        installation_uuid: str,
        error_code: str,
        message: str,
    ) -> None:
        self.installation_uuid = installation_uuid
        self.error_code = error_code
        self.runtime_message = message
        super().__init__(f'Plugin installation {installation_uuid} failed [{error_code}]: {message}')


class MarketplacePluginVersionNotFoundError(ValueError):
    """The requested release is not available from the marketplace."""
