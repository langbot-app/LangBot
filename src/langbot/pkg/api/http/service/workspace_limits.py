"""Resolve resource limits at the Workspace service boundary."""

from ....cloud.entitlements import EntitlementSnapshot, EntitlementUnavailableError

LIMIT_KEYS = {
    'max_bots': 'bots.max',
    'max_pipelines': 'pipelines.max',
    'max_extensions': 'plugins.max',
    'max_knowledge_bases': 'knowledge_bases.max',
}

MEMBER_LIMIT_KEY = 'members.max'


def member_limit(snapshot: EntitlementSnapshot) -> int:
    """Return the member seat limit, or -1 when the plan does not cap members.

    The Cloud control plane treats an absent or non-positive ``members.max``
    as unlimited, so Core mirrors that contract instead of the ``-1`` sentinel
    used by the other resource limits.
    """

    value = snapshot.limits.get(MEMBER_LIMIT_KEY)
    return value if value is not None and value > 0 else -1


def entitlement_limitation(snapshot: EntitlementSnapshot) -> dict[str, int]:
    """Project one entitlement snapshot into the WebUI ``limitation`` shape."""

    limitation = {config_key: snapshot.limit(limit_key) for config_key, limit_key in LIMIT_KEYS.items()}
    limitation['max_members'] = member_limit(snapshot)
    return limitation


async def workspace_limits(ap, workspace_uuid: str, *, minimum_revision: int = 0) -> dict[str, int]:
    if getattr(getattr(ap, 'deployment', None), 'mode', None) != 'cloud':
        return dict(ap.instance_config.data.get('system', {}).get('limitation', {}))
    resolver = getattr(ap, 'entitlement_resolver', None)
    if resolver is None:
        raise EntitlementUnavailableError('Workspace entitlement resolver is unavailable')
    snapshot = await resolver.resolve(workspace_uuid, minimum_revision=minimum_revision)
    return entitlement_limitation(snapshot)


async def _processor_count(service, context, kind: str) -> int:
    rows = await (service.get_pipelines(context) if kind == 'pipeline' else service.get_workflows(context))
    return len(rows)


async def ensure_processor_capacity(ap, context, workspace_uuid: str, kind: str, service) -> None:
    """Raise ``ValueError`` when one more pipeline or workflow exceeds the quota.

    ``service`` is the calling Pipeline/Workflow service, which counts its own
    kind. Cloud plans sell a single processor quota (``pipelines.max``) that
    covers pipelines and workflows together, so both kinds count against it.
    Self-hosted instances keep separate ``max_pipelines`` and ``max_workflows``.
    """

    limitation = await workspace_limits(ap, workspace_uuid)
    if getattr(getattr(ap, 'deployment', None), 'mode', None) == 'cloud':
        limit = limitation.get('max_pipelines', -1)
        if limit < 0:
            return
        other_kind = 'workflow' if kind == 'pipeline' else 'pipeline'
        other = getattr(ap, f'{other_kind}_service', None)
        if other is None:
            raise RuntimeError(f'{other_kind} service is unavailable for the processor quota')
        count = await _processor_count(service, context, kind) + await _processor_count(other, context, other_kind)
        if count >= limit:
            raise ValueError(f'Maximum number of processors ({limit}) reached')
        return

    limit = limitation.get('max_pipelines' if kind == 'pipeline' else 'max_workflows', -1)
    if limit >= 0 and await _processor_count(service, context, kind) >= limit:
        raise ValueError(f'Maximum number of {kind}s ({limit}) reached')
