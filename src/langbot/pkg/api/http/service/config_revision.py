"""Conditional writes for workspace configuration editors."""


class ConfigConflict(Exception):
    """The editor's snapshot is no longer current."""
