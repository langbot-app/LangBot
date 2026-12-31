"""Versioned, transport-independent application operation contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter

from ..authz import Permission
from ..context import PrincipalType, RequestContext


class Input(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid', revalidate_instances='always')


@dataclass(frozen=True, slots=True)
class ApplicationAPIError:
    code: str
    message: str
    status_code: int = 400
    details: dict | None = None


class ApplicationAPIException(Exception):
    def __init__(self, error: ApplicationAPIError | str):
        if isinstance(error, str):
            error = ApplicationAPIError('application_error', error)
        self.error = error
        super().__init__(error.message)


AuthorizationOrder = Literal['principal_first', 'permission_first']


@dataclass(frozen=True, slots=True)
class Operation:
    operation_id: str
    permission: Permission
    handler: Callable[[Any, RequestContext, Input], Awaitable[Any]]
    input_type: type[Input]
    output_type: Any
    side_effect: bool = False
    version: str = '1'
    principals: frozenset[PrincipalType] | None = None
    streaming: bool = False
    # Host policy is internal to registration and never part of the public catalog.
    success_audit: Literal['framework', 'handler'] = field(default='framework', kw_only=True)
    authorization_order: AuthorizationOrder = field(default='principal_first', kw_only=True)
    # New private operations must not invalidate previously accepted domain wildcards.
    include_in_plugin_wildcard: bool = field(default=True, kw_only=True)

    def as_dict(self) -> dict:
        from .operation_docs import get_operation_doc

        doc = get_operation_doc(self.operation_id, side_effect=self.side_effect)
        return {
            'id': self.operation_id,
            'version': self.version,
            'scope': 'workspace',
            'permission': self.permission.value,
            'side_effect': self.side_effect,
            'streaming': self.streaming,
            'principals': sorted(self.principals) if self.principals is not None else None,
            'input_schema': self.input_type.model_json_schema(),
            'output_schema': TypeAdapter(self.output_type).json_schema(),
            'domain': doc.domain,
            'label': doc.label,
            'summary': doc.summary,
            'description': doc.description,
            'risk': doc.risk,
            'exposure': doc.exposure,
        }
