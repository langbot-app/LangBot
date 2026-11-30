"""Management of the sandbox the workspace assistant uses; running commands is its tools' business."""

from __future__ import annotations

from typing import Any

from langbot_plugin.box.errors import BoxError

from ..authz import Permission
from ..context import PrincipalType
from .contracts import Input, Operation


class Empty(Input):
    pass


class SandboxSettings(Input):
    enabled: bool | None = None
    network: bool | None = None


async def sandbox_get(ap, context, payload) -> dict[str, Any]:
    return await ap.box_service.assistant.describe(context)


async def sandbox_update(ap, context, payload) -> dict[str, Any]:
    return await ap.box_service.assistant.update(context, **payload.model_dump())


async def sandbox_reset(ap, context, payload) -> dict[str, Any]:
    try:
        return await ap.box_service.assistant.reset(context)
    except BoxError as exc:
        raise ValueError(str(exc)) from exc


def operations() -> list[Operation]:
    account = frozenset({PrincipalType.ACCOUNT})
    return [
        Operation(
            'assistant.sandbox.get', Permission.RUNTIME_OPERATE, sandbox_get, Empty, dict[str, Any], principals=account
        ),
        Operation(
            'assistant.sandbox.update',
            Permission.WORKSPACE_UPDATE,
            sandbox_update,
            SandboxSettings,
            dict[str, Any],
            True,
            principals=account,
        ),
        Operation(
            'assistant.sandbox.reset',
            Permission.WORKSPACE_UPDATE,
            sandbox_reset,
            Empty,
            dict[str, Any],
            True,
            principals=account,
        ),
    ]
