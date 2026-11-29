"""Secrets inside a workflow graph, masked so that the graph still works when sent back.

General redaction goes by key names, which in a graph are often plain data: a
setting is called something, a header has a name, an address holds variables.
"""

from __future__ import annotations

import copy
import re

from .secrets import SECRET_MASK, _is_sensitive_url_query_key, is_sensitive_key, is_url_key

_USERINFO = re.compile(r'^([a-z][a-z0-9+.-]*://)([^/@\s]+)@', re.I)
_QUERY = re.compile(r'([?&])([^=&#\s]+)=([^&#\s]*)')


def is_graph(value) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get('nodes'), list)
        and isinstance(value.get('edges'), list)
        and all(isinstance(node, dict) and 'type' in node and 'config' in node for node in value['nodes'])
    )


_TEMPLATE = re.compile(r'\{\{.*?\}\}|\{%.*?%\}', re.S)


def _literal(value) -> bool:
    """A value that is written out, rather than only read from variables."""
    if not isinstance(value, str) or not value:
        return False
    rest = _TEMPLATE.sub(' ', value)
    # "Bearer {{ settings.key }}" names a scheme; it holds no secret.
    return rest == value or re.search(r'[\w-]{8,}', rest) is not None


def _mask_url(value: str) -> str:
    value = _USERINFO.sub(lambda match: f'{match[1]}{SECRET_MASK}@', value)

    def query(match):
        if not _is_sensitive_url_query_key(match[2]) or not _literal(match[3]):
            return match[0]
        return f'{match[1]}{match[2]}={SECRET_MASK}'

    return _QUERY.sub(query, value)


def _mask(value, sensitive=False):
    if isinstance(value, dict):
        named = value.get('key')
        result = {}
        for key, item in value.items():
            if key == 'key' and isinstance(item, str):
                # The name of a setting, header or field.
                result[key] = item
            elif key == 'value' and value.get('type') == 'secret':
                result[key] = SECRET_MASK if item else item
            else:
                hidden = sensitive or is_sensitive_key(key)
                hidden = hidden or (key == 'value' and isinstance(named, str) and is_sensitive_key(named))
                if is_url_key(key) and isinstance(item, str) and not hidden:
                    result[key] = _mask_url(item)
                else:
                    result[key] = _mask(item, hidden)
        return result
    if isinstance(value, list):
        return [_mask(item, sensitive) for item in value]
    return SECRET_MASK if sensitive and _literal(value) else value


def redact_graph(graph: dict) -> dict:
    return _mask(copy.deepcopy(graph))


def _restore_url(new: str, old) -> str:
    if not isinstance(old, str):
        return new
    if _mask_url(old) == new:
        return old
    info = _USERINFO.match(old)
    if info:
        new = new.replace(f'{SECRET_MASK}@', f'{info[2]}@', 1)
    kept: dict[str, list[str]] = {}
    for match in _QUERY.finditer(old):
        kept.setdefault(match[2], []).append(match[3])

    def query(match):
        if match[3] == SECRET_MASK and kept.get(match[2]):
            return f'{match[1]}{match[2]}={kept[match[2]].pop(0)}'
        return match[0]

    return _QUERY.sub(query, new)


def _restore(new, old, url=False):
    if isinstance(new, dict):
        before = old if isinstance(old, dict) else {}
        return {key: _restore(item, before.get(key), is_url_key(key)) for key, item in new.items()}
    if isinstance(new, list):
        before = old if isinstance(old, list) else []
        named = {item['key']: item for item in before if isinstance(item, dict) and isinstance(item.get('key'), str)}
        return [
            _restore(
                item,
                named.get(item.get('key'))
                if isinstance(item, dict) and 'key' in item
                else before[index]
                if index < len(before)
                else None,
            )
            for index, item in enumerate(new)
        ]
    if isinstance(new, str) and SECRET_MASK in new:
        if new == SECRET_MASK:
            return old if isinstance(old, str) else new
        return _restore_url(new, old) if url else new
    return new


def restore_graph(graph: dict, stored: dict) -> dict:
    """Put back what was masked. Something masked that was never there stays visible as such."""
    graph = copy.deepcopy(graph)
    before = {node.get('id'): node for node in (stored or {}).get('nodes') or [] if isinstance(node, dict)}
    if isinstance(graph.get('nodes'), list):
        graph['nodes'] = [
            _restore(node, before.get(node.get('id'))) if isinstance(node, dict) else node for node in graph['nodes']
        ]
    return graph


def masked_leftovers(graph: dict) -> list[str]:
    """Ids of steps that still hold a masked value with nothing behind it."""

    def found(value, url=False):
        if isinstance(value, dict):
            return any(found(item, is_url_key(key)) for key, item in value.items())
        if isinstance(value, list):
            return any(found(item) for item in value)
        return isinstance(value, str) and (value == SECRET_MASK or (url and f'={SECRET_MASK}' in value))

    return [
        node.get('id')
        for node in (graph or {}).get('nodes') or []
        if isinstance(node, dict) and found(node.get('config'))
    ]
