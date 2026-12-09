"""Workspace-owned sandbox selection and server-only E2B credentials."""

from __future__ import annotations

import json
import uuid

import pydantic
from langbot_plugin.box.errors import BoxValidationError

from ..persistence.workspace_metadata import (
    delete_workspace_metadata,
    get_workspace_metadata_map,
    upsert_workspace_metadata,
)

BACKEND_KEY = 'sandbox_backend'
E2B_KEY = 'sandbox_e2b'
LIMITS_KEY = 'sandbox_limits'
SKILL_ROUTES_KEY = 'sandbox_stateless_skills'
SELECTABLE_BACKENDS = ('docker', 'e2b', 'nsjail')


async def get_settings(ap, workspace_uuid: str) -> dict:
    if getattr(ap, 'persistence_mgr', None) is None:
        return {'backend': None, 'e2b': None, 'limits': None}
    async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
        values = await get_workspace_metadata_map(
            uow, workspace_uuid, (BACKEND_KEY, E2B_KEY, LIMITS_KEY, SKILL_ROUTES_KEY)
        )
    result = {
        'backend': values.get(BACKEND_KEY),
        'e2b': json.loads(values[E2B_KEY]) if values.get(E2B_KEY) else None,
        'limits': json.loads(values[LIMITS_KEY]) if values.get(LIMITS_KEY) else None,
    }
    if values.get(SKILL_ROUTES_KEY):
        result['skill_routes'] = json.loads(values[SKILL_ROUTES_KEY])
    return result


async def get_backend(ap, workspace_uuid: str) -> str | None:
    return (await get_settings(ap, workspace_uuid))['backend']


async def set_backend(
    ap,
    workspace_uuid: str,
    backend: str,
    *,
    e2b_config: dict | None = None,
    limits: dict | None = None,
    skill_routes: dict[str, str] | None = None,
) -> None:
    values = {BACKEND_KEY: backend}
    if skill_routes is not None:
        values[SKILL_ROUTES_KEY] = json.dumps(skill_routes or {})
    existing = await get_settings(ap, workspace_uuid) if (e2b_config is not None or limits is not None) else None
    if e2b_config is not None:
        current = existing['e2b'] if existing is not None else None
        entry = (
            current
            if current and current['config'] == e2b_config
            else {'config': e2b_config, 'revision': uuid.uuid4().hex}
        )
        values[E2B_KEY] = json.dumps(entry)
    if limits is not None:
        current = existing['limits'] if existing is not None else None
        entry = current if current and current['config'] == limits else {'config': limits, 'revision': uuid.uuid4().hex}
        values[LIMITS_KEY] = json.dumps(entry)
    try:
        async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            for key, value in values.items():
                await upsert_workspace_metadata(uow, workspace_uuid, key, value, target=ap.persistence_mgr)
    except Exception:
        # Database errors can include the private credential payload in SQL parameters.
        raise BoxValidationError('Sandbox settings could not be stored') from None


async def reset_settings(ap, workspace_uuid: str) -> None:
    try:
        async with ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            await delete_workspace_metadata(uow, workspace_uuid, (BACKEND_KEY, E2B_KEY, LIMITS_KEY, SKILL_ROUTES_KEY))
    except Exception:
        raise BoxValidationError('Sandbox settings could not be reset') from None


class WorkspaceLimits(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra='forbid', strict=True)
    timeout_sec: int | None = pydantic.Field(default=None, ge=1)
    idle_ttl_sec: int | None = pydantic.Field(default=None, ge=1, le=86400)
    max_sessions: int | None = pydantic.Field(default=None, ge=1, le=1024)
    cpus: float | None = pydantic.Field(default=None, gt=0, allow_inf_nan=False)
    memory_mb: int | None = pydantic.Field(default=None, ge=32)
    pids_limit: int | None = pydantic.Field(default=None, ge=1)
    workspace_quota_mb: int | None = pydantic.Field(default=None, ge=1)
