"""Connect Host-verified File components to the existing run-input contract."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial

from ...api.context import RequestContext
from ...storage.artifacts import READ_LEASE_SECONDS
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

    def __deepcopy__(self, memo):
        return self


async def read_dashboard_upload(service, upload: DashboardUpload):
    return await upload.pending.read(upload, service, READ_LEASE_SECONDS)


def dashboard_upload(component) -> DashboardUpload | None:
    link = getattr(component, '_dashboard_upload', None)
    return link if isinstance(link, DashboardUpload) else None


def bound_input(query, ref: str, component) -> DashboardUpload | str | None:
    """Dashboard refs are opaque. Only explicit Host bindings can use an asset ID as a ref."""
    if ref in getattr(query, '_input_artifact_ids', ()):
        return ref
    return dashboard_upload(component)


async def read_bound_input(query, service, context, source: DashboardUpload | str, limit: int):
    asset = source if isinstance(source, str) else source.artifact_id
    read = partial(service.read_bound_run_input, context, asset, max_bytes=limit)
    return await input_spool.spool_for(query).read_upload(asset, read)


async def bind_run_inputs(ap, query, run_context) -> bool:
    """Bind one authorized union after the ledger starts. Never trust wire refs."""
    from ...box.runner import input_files

    ids = set(getattr(query, '_input_artifact_ids', ()))
    uploads = {u for file in input_files(query).values() if (u := dashboard_upload(file))}
    if not ids and not uploads:
        return False
    context = getattr(query, '_input_artifact_context', None) if ids else next(iter(uploads)).context
    if not isinstance(context, RequestContext):
        raise PermissionError('Input binding requires the original authenticated sender')
    # Aggregated messages may have different request IDs. All other
    # authority and placement fields must match the original sender.
    if any(replace(u.context, request_id=context.request_id) != context for u in uploads):
        raise PermissionError('Input binding requires the same sender and execution scope')
    ids.update(u.artifact_id for u in uploads)
    target = input_spool.spool_for(query) if uploads else None
    options = {'handoffs': {u.handoff for u in uploads}} if uploads else {}
    await ap.artifact_service.bind_run_inputs(context, run_context, sorted(ids), **options)
    # A late grant can only transfer to the original run.
    for upload in uploads:
        upload.pending.transfer(target, upload.artifact_id)
    return True
