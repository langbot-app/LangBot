"""Coerce plugin ``spec.config`` values to the types declared in the manifest.

The WebUI dynamic form historically treated manifest types ``int`` and ``bool``
as unknown and saved them as strings. Plugins then crashed on comparisons such
as ``len(messages) > max_messages`` or treated the string ``"false"`` as true.

Only plain scalars are converted. ``int`` / ``integer`` accept integers and
integral values such as ``3.0``. ``float`` / ``number`` accept finite numbers.
``bool`` / ``boolean`` accept booleans and the strings ``true`` and ``false``.
Anything else, including containers, ``None``, non-finite floats, and
fractional integers, is left unchanged and a warning is logged with the field
name and target type only.
"""

from __future__ import annotations

import logging
import math
import re
from typing import Any

logger = logging.getLogger(__name__)

# Manifest type (after strip/lower) -> canonical scalar type.
_TYPE_ALIASES = {
    'int': 'integer',
    'integer': 'integer',
    'bool': 'boolean',
    'boolean': 'boolean',
    'float': 'float',
    'number': 'float',
}

# Plain decimals only. ``int("1_000")`` and ``int("0x10")`` are intentionally
# not accepted: a config string must not change meaning through Python's
# integer literal syntax.
_INTEGER_TEXT = re.compile(r'[+-]?(?:\d+|\d+\.0+)\Z')
_FLOAT_TEXT = re.compile(r'[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\Z')
_MAX_NUMERIC_TEXT = 10_000


def _unwrap_manifest(source: Any, depth: int = 0) -> dict[str, Any] | None:
    """Return the manifest mapping that owns ``spec``, if one is present.

    Accepts a raw manifest, the runtime wrapper ``{"manifest": <manifest>}``,
    or the stored ``install_info["_manifest"]`` value.
    """

    if not isinstance(source, dict) or depth > 4:
        return None
    spec = source.get('spec')
    if isinstance(spec, dict):
        return source
    nested = source.get('manifest')
    if isinstance(nested, dict):
        return _unwrap_manifest(nested, depth + 1)
    return None


def iter_plugin_config_fields(manifest: Any) -> list[tuple[str, str]]:
    """Return ``(name, type)`` pairs declared by ``spec.config``."""

    raw = _unwrap_manifest(manifest)
    if raw is None:
        return []
    spec = raw.get('spec')
    if not isinstance(spec, dict):
        return []
    fields = spec.get('config')
    if not isinstance(fields, list):
        return []
    declared: list[tuple[str, str]] = []
    for field in fields:
        if not isinstance(field, dict):
            continue
        name = field.get('name')
        field_type = field.get('type')
        if isinstance(name, str) and name and isinstance(field_type, str) and field_type.strip():
            declared.append((name, field_type))
    return declared


def _numeric_text(value: str) -> str:
    if len(value) > _MAX_NUMERIC_TEXT:
        raise ValueError
    return value


def _coerce_integer(value: Any) -> int:
    """Convert one integer field. ``bool`` is not an integer here."""

    if isinstance(value, bool):
        raise TypeError
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError
        return int(value)
    if isinstance(value, str):
        text = _numeric_text(value)
        if _INTEGER_TEXT.fullmatch(text) is None:
            raise ValueError
        return int(text.split('.', 1)[0])
    raise TypeError


def _coerce_float(value: Any) -> float:
    """Convert one float field. Non-finite results are rejected."""

    if isinstance(value, bool):
        raise TypeError
    if isinstance(value, (int, float)):
        converted = float(value)
        if not math.isfinite(converted):
            raise ValueError
        return converted
    if isinstance(value, str):
        text = _numeric_text(value)
        if _FLOAT_TEXT.fullmatch(text) is None:
            raise ValueError
        converted = float(text)
        if not math.isfinite(converted):
            raise ValueError
        return converted
    raise TypeError


def _coerce_bool(value: Any) -> bool:
    """Convert one boolean field. Only bool and ``true`` / ``false`` strings."""

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.lower()
        if lowered == 'true':
            return True
        if lowered == 'false':
            return False
    raise TypeError


def _coerce_field(value: Any, field_type: str) -> Any:
    canonical = _TYPE_ALIASES.get(field_type.strip().lower())
    if canonical is None:
        return value
    if isinstance(value, str):
        value = value.strip()
    if canonical == 'integer':
        return _coerce_integer(value)
    if canonical == 'float':
        return _coerce_float(value)
    if canonical == 'boolean':
        return _coerce_bool(value)
    return value


def coerce_plugin_config(config: Any, manifest: Any) -> Any:
    """Return ``config`` with scalar fields converted to their manifest types.

    Non-dict configs and fields with no numeric/bool declaration are returned
    unchanged. The input mapping is not mutated. A failed conversion keeps the
    original value.
    """

    if not isinstance(config, dict):
        return config
    fields = iter_plugin_config_fields(manifest)
    if not fields:
        return config

    updated: dict[str, Any] | None = None
    for name, field_type in fields:
        if name not in config:
            continue
        old_value = config[name]
        try:
            new_value = _coerce_field(old_value, field_type)
        except (TypeError, ValueError, OverflowError):
            logger.warning('Failed to coerce plugin config field %s to %s', name, field_type)
            continue
        if new_value == old_value and type(new_value) is type(old_value):
            continue
        if updated is None:
            updated = dict(config)
        updated[name] = new_value
    return config if updated is None else updated
