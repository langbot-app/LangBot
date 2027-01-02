from __future__ import annotations

from langbot_plugin.api.definition.plugin import BasePlugin

from pricing import DEFAULT_SOURCE, SOURCES, Catalog


class ModelBudget(BasePlugin):
    """Estimate model costs from public price lists, without an LLM call."""

    def __init__(self) -> None:
        super().__init__()
        # Public price lists only, so one cache can serve every installation.
        self.catalog = Catalog()

    def get_source(self) -> str:
        """Price source configured for the current invocation."""
        source = self.get_config().get('source')
        return source if source in SOURCES else DEFAULT_SOURCE
