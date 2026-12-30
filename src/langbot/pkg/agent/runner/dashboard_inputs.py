"""Connect Host-verified File components to the existing run-input contract."""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass, field, replace

from ...api.context import RequestContext
from ...storage.artifacts import MAX_ARTIFACT_BYTES, MAX_INPUT_FILES, READ_LEASE_SECONDS
from . import input_spool


@dataclass(frozen=True, slots=True, eq=False, weakref_slot=True)
class DashboardUpload:
    """A private admission. Copies share its pending snapshot."""

    context: RequestContext
    artifact_id: str
    name: str
    mime_type: str
    size: int
    digest: str
    handoff: str = ''
    pending: input_spool.PendingUpload = field(default_factory=input_spool.PendingUpload, init=False, repr=False)

    def require_scope(self, target):
        if (target.instance_uuid, target.workspace_uuid, target.placement_generation) != (
            self.context.instance_uuid,
            self.context.workspace_uuid,
            self.context.placement_generation,
        ):
            raise PermissionError('Dashboard document execution scope changed')

    def __deepcopy__(self, memo):
        return self


def admission_scope(context: RequestContext):
    """Aggregated messages may differ in request ID only."""
    return replace(context, request_id='')


async def read_dashboard_uploads(service, uploads):
    """Group admitted positions by sender, then bound each live set of bytes."""
    groups = {}
    for upload in dict.fromkeys(uploads):
        groups.setdefault(admission_scope(upload.context), []).append(upload)
    for group in groups.values():
        window, size = [], 0
        for upload in group:
            if window and (len(window) == MAX_INPUT_FILES or size + upload.size > MAX_ARTIFACT_BYTES):
                yield window, await _read_window(service, window)
                window, size = [], 0
            window.append(upload)
            size += upload.size
        if window:
            yield window, await _read_window(service, window)


async def _read_window(service, window):
    # Events may overlap and visit the same uploads in opposite order.
    async with AsyncExitStack() as locks:
        for upload in sorted(window, key=id):
            await locks.enter_async_context(upload.pending.lock)
        cached = {u.artifact_id: u.pending.data for u in window if u.pending.data is not None}
        results = await service.read_dashboard_uploads(
            window[0].context, [u.artifact_id for u in window], cached=cached
        )
        for upload in window:
            result = results[upload.artifact_id]
            if result['metadata']['digest'] != upload.digest or len(result['content']) != upload.size:
                raise ValueError('Dashboard document changed')
        for upload in window:
            upload.pending.remember(upload, results[upload.artifact_id]['content'], READ_LEASE_SECONDS)
        return results


def dashboard_upload(component) -> DashboardUpload | None:
    link = getattr(component, '_dashboard_upload', None)
    return link if isinstance(link, DashboardUpload) else None
