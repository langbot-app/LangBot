"""Compact call signatures of workspace operations, generated from their input schemas.

The assistant reaches most operations through workspace_call. A signature in every
search result and every argument error lets the model call an operation right after
finding it, without a describe round trip. Signatures are derived, never written by
hand, so a new operation is covered the moment it is registered.
"""

from __future__ import annotations

import json
from typing import Any

MAX_CHARS = 600
_DEPTH = 2


def _resolve(schema: dict, root: dict) -> dict:
    ref = schema.get('$ref')
    if isinstance(ref, str) and ref.startswith('#/$defs/'):
        return (root.get('$defs') or {}).get(ref.split('/')[-1], {})
    return schema


def _nullable(schema: dict) -> tuple[dict, bool]:
    """The non-null branch of `X | None`, and whether null was allowed."""
    options = schema.get('anyOf')
    if isinstance(options, list):
        rest = [item for item in options if item.get('type') != 'null']
        if len(rest) == 1 and len(rest) < len(options):
            return rest[0], True
    return schema, False


def _type(schema: dict, root: dict, depth: int) -> str:
    schema, _ = _nullable(_resolve(schema, root))
    schema = _resolve(schema, root)
    if 'enum' in schema:
        return '|'.join(json.dumps(value, ensure_ascii=False) for value in schema['enum'][:8])
    if 'const' in schema:
        return json.dumps(schema['const'], ensure_ascii=False)
    options = schema.get('anyOf') or schema.get('oneOf')
    if isinstance(options, list):
        return '|'.join(_type(item, root, depth) for item in options[:4])
    kind = schema.get('type')
    if kind == 'array':
        return f'[{_type(schema.get("items") or {}, root, depth)}]'
    if kind == 'object' or 'properties' in schema:
        if depth <= 0 or not schema.get('properties'):
            return 'object'
        return '{' + _fields(schema, root, depth - 1) + (', ...' if schema.get('additionalProperties') else '') + '}'
    return kind if isinstance(kind, str) else 'any'


def _fields(schema: dict, root: dict, depth: int) -> str:
    required = set(schema.get('required') or [])
    parts = []
    for name, prop in (schema.get('properties') or {}).items():
        mark = '' if name in required else '?'
        parts.append(f'{name}{mark}: {_type(prop, root, depth)}')
    return ', '.join(parts)


def signature(operation_id: str, input_schema: dict[str, Any] | None) -> str:
    """`bot.create(bot_data: {name: string, adapter: string, adapter_config: object, ...})`; `?` marks optional."""
    schema = input_schema if isinstance(input_schema, dict) else {}
    text = f'{operation_id}({_fields(schema, schema, _DEPTH)})'
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 4] + ' ...)'
    return text


def call_example(operation_id: str) -> str:
    return json.dumps({'operation_id': operation_id, 'arguments': {'...': '...'}})
