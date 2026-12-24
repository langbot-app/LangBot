"""Session-name conventions shared by Core policy, bindings and workflow receipts.

Only Core appends deployment revisions. Runtime still owns tenant namespacing and generations.
"""

from collections.abc import Mapping

_LIMITS = '-limits-'
_BACKEND = '-backend-'


def matches_logical_id(session_id: str, logical_id: str) -> bool:
    return session_id == logical_id or session_id.startswith((logical_id + _LIMITS, logical_id + _BACKEND))


def has_limits_revision(session_id: str, revision: str) -> bool:
    # The limits revision is complete at the end or immediately before the backend.
    marker = _LIMITS + revision
    return session_id.endswith(marker) or marker + _BACKEND in session_id


def backend_suffix(backend: str, revision: str | None = None) -> str:
    return _BACKEND + backend + ('-' + revision if revision else '')


def workspace_session_id(
    session_id: str, *, backend: str | None, limits: Mapping, settings_revision: str | None = None
) -> str:
    """Preserve the deployed spelling when a bound session passes through policy again."""
    if limits.get('config') and not has_limits_revision(session_id, limits['revision']):
        session_id += _LIMITS + limits['revision']
    if backend is not None:
        suffix = backend_suffix(backend, settings_revision)
        if not session_id.endswith(suffix):
            session_id += suffix
    return session_id
