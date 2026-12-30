from __future__ import annotations


class SessionBusyError(RuntimeError):
    """A live turn or pending interaction still owns this conversation."""


class AdapterConfigurationError(ValueError):
    """Adapter startup needs an operator configuration change."""


class SafeAttachmentError(Exception):
    """An adapter download error whose message is safe to show to the Runner."""


class AdapterNotFoundError(Exception):
    def __init__(self, adapter_name: str):
        self.adapter_name = adapter_name

    def __str__(self):
        return f'Adapter {self.adapter_name} not found'
