"""Adapt older Box providers that only implement the private service hooks."""

from __future__ import annotations

from inspect import getattr_static
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .service import BoxService


def negotiated(client, feature: str, method: str) -> bool:
    """A newer peer may advertise a feature unknown to the installed SDK."""
    capabilities = getattr(client, 'capabilities', None)
    return (
        isinstance(capabilities, (set, frozenset))
        and feature in capabilities
        and callable(getattr(client, method, None))
    )


def _legacy_alias(name):
    """Read live overrides without manufacturing attributes on proxy objects."""

    def resolve(self):
        if getattr_static(self._box, name, None) is None:
            return getattr(self._box, '_' + name)
        return getattr(self._box, name)

    return property(resolve)


class _LegacyBoxAPI:
    def __init__(self, box):
        self._box = box

    action_context = _legacy_alias('action_context')
    workspace_backend_payload = _legacy_alias('workspace_backend_payload')
    apply_workspace_limits = _legacy_alias('apply_workspace_limits')
    ATTACHMENT_MAX_BYTES = _legacy_alias('ATTACHMENT_MAX_BYTES')
    ATTACHMENT_MAX_FILES = _legacy_alias('ATTACHMENT_MAX_FILES')
    ATTACHMENT_MAX_TOTAL_BYTES = _legacy_alias('ATTACHMENT_MAX_TOTAL_BYTES')


def box_api(box) -> BoxService | _LegacyBoxAPI:
    if hasattr(type(box), 'action_context') and hasattr(type(box), 'ATTACHMENT_MAX_BYTES'):
        return box
    return _LegacyBoxAPI(box)
