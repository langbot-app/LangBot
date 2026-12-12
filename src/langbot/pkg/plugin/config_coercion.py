"""Coerce plugin ``spec.config`` values to the types declared in the manifest.

The WebUI dynamic form historically treated manifest types ``int`` and ``bool``
as unknown and saved them as strings. Plugins then crashed on comparisons such
as ``len(messages) > max_messages`` or treated the string ``"false"`` as true.

Scalar conversion reuses pipeline config coercion so ``integer`` / ``number`` /
``float`` / ``boolean`` follow one set of rules. Plugin manifests also use the
aliases ``int``, ``bool``, and ``number``. Values that cannot be converted are
left unchanged and a warning is logged, matching pipeline config coercion.
"""

from __future__ import annotations

import logging
from typing import Any

from langbot.pkg.pipeline.config_coercion import _coerce_value

logger = logging.getLogger(__name__)

# Manifest type (after strip/lower) -> pipeline coercion type.
_TYPE_ALIASES = {
    'int': 'integer',
    'integer': 'integer',
    'bool': 'boolean',
    'boolean': 'boolean',
    'float': 'float',
    'number': 'number',
}

_NUMERIC_TYPES = frozenset({'integer', 'number', 'float'})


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


def _coerce_field(value: Any, field_type: str) -> Any:
    canonical = _TYPE_ALIASES.get(field_type.strip().lower())
    if canonical is None or value is None:
        return value
    candidate = value.strip() if isinstance(value, str) else value
    # bool is an int subclass; do not turn True into 1 for a numeric field.
    if isinstance(candidate, bool) and canonical in _NUMERIC_TYPES:
        raise TypeError(f'cannot convert bool to {canonical}')
    return _coerce_value(candidate, canonical)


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
        except (TypeError, ValueError) as exc:
            logger.warning(
                'Failed to coerce plugin config %s (%r) to %s: %s',
                name,
                old_value,
                field_type,
                exc,
            )
            continue
        if new_value == old_value and type(new_value) is type(old_value):
            continue
        if updated is None:
            updated = dict(config)
        updated[name] = new_value
    return config if updated is None else updated
