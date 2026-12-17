from __future__ import annotations

from langbot_plugin.api.definition.plugin import BasePlugin


class XmasHat(BasePlugin):
    """Stateless: every value is read from this invocation's config."""

    async def initialize(self) -> None:
        pass
