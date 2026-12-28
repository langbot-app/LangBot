"""The storage contract for conversation payloads containing image references."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Text, JSON, cast
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.engine import Dialect
from sqlalchemy.sql.operators import OperatorType
from sqlalchemy.types import TypeDecorator


class MediaReferenceText(TypeDecorator[str]):
    """Keep the existing TEXT format while rejecting structured inline images.

    Writers must externalize retained images through MediaCache or redact
    metadata-only images before binding a value. Both ORM and Core writes use
    this contract; reads preserve historical values for incremental cleanup.
    Plain text remains valid for fields such as monitoring message content.
    """

    impl = Text
    cache_ok = True

    class comparator_factory(Text.Comparator):
        def operate(self, op, *other, **kw):
            from .resource_urls import ExpandedResourceURLs

            # ORM identity maps compare annotated copies of mapped columns.
            if other and isinstance(other[0], ColumnElement) and self.expr.shares_lineage(other[0]):
                return super().operate(op, *other, **kw)
            # CAS and textual filters compare the same expanded value readers see.
            return op(ExpandedResourceURLs(self.expr), *other, **kw)

    def process_bind_param(self, value: str | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        reject_internal_references(value)
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            return value

        # Defer image utility imports until validation of structured payloads.
        from ..utils.image import has_inline_images

        if has_inline_images(payload):
            raise ValueError(
                'Inline images cannot be persisted; use MediaCache.externalize_chain_dump() '
                'for retained content or MediaCache.redact_inline_images() for metadata'
            )
        return value

    def coerce_compared_value(self, op: OperatorType | None, value: Any) -> Text:
        # Legacy payloads must remain usable in searches and compare-and-swap updates.
        return self.impl

    def column_expression(self, column):
        from .resource_urls import ExpandedResourceURLs

        return ExpandedResourceURLs(column)


class MediaReferenceJSON(TypeDecorator):
    """Preserve native JSON API values while interning structured resource fields."""

    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None:
            reject_internal_references_in(value)
        return value

    def column_expression(self, column):
        from .resource_urls import ExpandedResourceJSON

        return ExpandedResourceJSON(cast(column, Text))


def reject_internal_references(value):
    """Only the transactional normalizer may introduce catalog references."""
    from .resource_urls import REFERENCE

    if REFERENCE.search(value):
        raise ValueError('Internal resource references cannot be supplied as conversation content')


def reject_internal_references_in(value):
    """The same check for a JSON value, without serializing it once more: payloads can be many megabytes."""
    if isinstance(value, str):
        reject_internal_references(value)
    elif isinstance(value, dict):
        for key, child in value.items():
            reject_internal_references_in(key)
            reject_internal_references_in(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            reject_internal_references_in(child)


# Register the catalog and its database hooks before engines are opened.
from . import resource_urls as _resource_urls  # noqa: E402,F401
