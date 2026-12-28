"""Management of the workspace assistant: its sandbox and the records of its conversations."""

from __future__ import annotations

import datetime
from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from langbot_plugin.box.errors import BoxError

from ..authz import Permission
from ..context import PrincipalType
from .contracts import Input, Operation


class Empty(Input):
    pass


class SandboxSettings(Input):
    enabled: bool | None = None
    network: bool | None = None


class SandboxVersions(Input):
    action: Literal['list', 'files', 'read', 'retain', 'fork', 'switch', 'rollback', 'drop', 'cancel', 'load']
    expected_revision: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    version: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')
    branch: str | None = Field(default=None, pattern=r'^[a-z][a-z0-9-]{0,31}$')
    keep: int | None = Field(default=None, ge=1, le=16)
    path: str | None = Field(default=None, min_length=1, max_length=4096)
    offset: int | None = Field(default=None, ge=0, le=16384)
    roots: list[Annotated[str, Field(min_length=1, max_length=255)]] | None = Field(default=None, max_length=128)

    @model_validator(mode='after')
    def check_arguments(self):
        required = {
            'list': set(),
            'files': {'version'},
            'read': {'version', 'path'},
            'retain': {'expected_revision', 'keep'},
            'fork': {'expected_revision', 'branch', 'version'},
            'switch': {'expected_revision', 'branch'},
            'rollback': {'expected_revision', 'version'},
            'drop': {'expected_revision', 'branch'},
            'cancel': {'expected_revision'},
            'load': {'expected_revision', 'roots'},
        }[self.action]
        supplied = set(self.model_dump(exclude_none=True)) - {'action'}
        if self.action == 'files':
            supplied.discard('offset')
        if supplied != required:
            raise ValueError(f'Invalid arguments for {self.action}')
        return self


class RecordSettings(Input):
    #: Days to keep assistant conversations and their turn records; 0 keeps them.
    retention_days: int


class RecordExport(Input):
    #: ISO 8601 bounds on when a turn started; without a zone they are UTC.
    since: str | None = None
    until: str | None = None
    #: The `next` of the previous page.
    after: str | None = None
    limit: int = 100


def _instant(value: str | None) -> datetime.datetime | None:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as exc:
        raise ValueError(f'Invalid time: {value}') from exc


async def sandbox_get(ap, context, payload) -> dict[str, Any]:
    return await ap.box_service.assistant.describe(context)


async def sandbox_update(ap, context, payload) -> dict[str, Any]:
    return await ap.box_service.assistant.update(context, **payload.model_dump())


async def sandbox_reset(ap, context, payload) -> dict[str, Any]:
    try:
        return await ap.box_service.assistant.reset(context)
    except BoxError as exc:
        raise ValueError(str(exc)) from exc


async def sandbox_checkpoint(ap, context, payload):
    try:
        return await ap.box_service.assistant.checkpoint(context)
    except BoxError as exc:
        raise ValueError(str(exc)) from exc


async def sandbox_restore(ap, context, payload):
    try:
        return await ap.box_service.assistant.checkpoint(context, restore=True)
    except BoxError as exc:
        raise ValueError(str(exc)) from exc


async def sandbox_versions(ap, context, payload):
    try:
        return await ap.box_service.assistant.versions(context, payload)
    except BoxError as exc:
        raise ValueError(str(exc)) from exc


def _records(ap):
    from ..http.service.assistant_records import shared_records

    return shared_records(ap)


async def records_settings_get(ap, context, payload) -> dict[str, Any]:
    return await _records(ap).settings(context)


async def records_settings_update(ap, context, payload) -> dict[str, Any]:
    from ..http.service.assistant_records import RecordsError

    try:
        return await _records(ap).update_settings(context, payload.retention_days)
    except RecordsError as exc:
        raise ValueError(exc.code) from exc


async def records_export(ap, context, payload) -> dict[str, Any]:
    from ..http.service.assistant_records import RecordsError

    try:
        return await _records(ap).export(
            context,
            since=_instant(payload.since),
            until=_instant(payload.until),
            after=payload.after,
            limit=payload.limit,
        )
    except RecordsError as exc:
        raise ValueError(exc.code) from exc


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
            'assistant.records.settings.get',
            Permission.RESOURCE_VIEW,
            records_settings_get,
            Empty,
            dict[str, Any],
            principals=account,
        ),
        Operation(
            'assistant.records.settings.update',
            Permission.WORKSPACE_UPDATE,
            records_settings_update,
            RecordSettings,
            dict[str, Any],
            True,
            principals=account,
        ),
        Operation(
            'assistant.records.export',
            Permission.WORKSPACE_UPDATE,
            records_export,
            RecordExport,
            dict[str, Any],
            principals=account,
        ),
        Operation(
            'assistant.sandbox.checkpoint',
            Permission.WORKSPACE_UPDATE,
            sandbox_checkpoint,
            Empty,
            dict[str, Any],
            True,
            principals=account,
        ),
        Operation(
            'assistant.sandbox.restore',
            Permission.WORKSPACE_UPDATE,
            sandbox_restore,
            Empty,
            dict[str, Any],
            True,
            principals=account,
        ),
        Operation(
            'assistant.sandbox.versions',
            Permission.WORKSPACE_UPDATE,
            sandbox_versions,
            SandboxVersions,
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
