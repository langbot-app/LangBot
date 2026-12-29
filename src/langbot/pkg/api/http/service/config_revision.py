"""Conditional writes for workspace configuration editors."""


class ConfigConflict(Exception):
    """The editor's snapshot is no longer current."""

    code = 'config_conflict'
    status_code = 409

    def __init__(self):
        super().__init__('Settings changed. Reload before saving again.')
