"""Secrets inside a workflow graph, masked so that the graph still works when sent back.

General redaction goes by key names, which in a graph are often plain data: a
setting is called something, a header has a name, an address holds variables.
"""

from __future__ import annotations

import copy
import re

from .secrets import SECRET_MASK, _is_sensitive_url_query_key, _normalize_key, is_sensitive_key, is_url_key

_USERINFO = re.compile(r'^([a-z][a-z0-9+.-]*://)([^/@\s]+)@', re.I)
# These run over whole steps, so each is bounded: a long value must not stall the event loop.
_QUERY = re.compile(r'([?&])([^=&#\s?]{1,128})=((?:\{\{(?:(?!\{\{).)*?\}\}|[^&#\s])*)')


def is_graph(value) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get('nodes'), list)
        and isinstance(value.get('edges'), list)
        and all(isinstance(node, dict) and 'type' in node and 'config' in node for node in value['nodes'])
    )


_TEMPLATE = re.compile(r'\{\{(?:(?!\{\{).)*?\}\}|\{%(?:(?!\{%).)*?%\}', re.S)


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


_USERINFO_ANYWHERE = re.compile(r'://([^/@\s"\']{1,512})@')
# name=value, "name": "value", name: value … inside a request body, code or prose.
_ASSIGNMENT = re.compile(
    r"""(?<![\w-])(?P<name>[A-Za-z_][\w-]{0,127})["']?\s{0,8}\]?\s{0,8}[:=]\s{0,8}"""
    r"""(?:"(?P<double>[^"\n]*)"|'(?P<single>[^'\n]*)'|(?P<bare>(?:\{\{(?:(?!\{\{).)*?\}\}|[^\s"'&,;{}()\[\]])+))"""
)
# Names that are as often plain data ("sort by key", a stock code) as credentials.
_AMBIGUOUS = frozenset({'key', 'keys', 'code'})
# OAuth fields that say what a token is, not what it reads.
_TOKEN_KINDS = {
    'token_type': {'bearer', 'basic', 'mac', 'dpop', 'jwt'},
    'token_type_hint': {'access_token', 'refresh_token'},
}


def _token_kind(name: str, value: str) -> bool:
    return value.strip().lower() in _TOKEN_KINDS.get(_normalize_key(name), ())


def _text_credentials(text: str, *, strict: bool, quoted: bool):
    """(name, severity) of credentials written next to their name inside a text."""
    if any(re.search(r'\w', match[1]) for match in _USERINFO_ANYWHERE.finditer(_TEMPLATE.sub('', text))):
        yield 'url user', 'block'
    for match in _QUERY.finditer(text):
        if _is_sensitive_url_query_key(match[2]) and _literal(match[3]) and not _token_kind(match[2], match[3]):
            yield match[2], 'block' if strict and match[2].lower() != 'code' else 'warn'
    for match in _ASSIGNMENT.finditer(text):
        name = match['name']
        value = match['double'] or match['single'] or ('' if quoted else match['bare'])
        if not _literal(value) or not is_sensitive_key(name) or _token_kind(name, value):
            continue
        yield name, 'block' if strict and name.lower() not in _AMBIGUOUS else 'warn'


def credential_literals(graph: dict):
    """(path, name, severity) of every credential a graph spells out, found by field names.

    ``block`` is a credential for sure; ``warn`` may be ordinary data.
    """

    def walk(value, path, kind, sensitive=''):
        if isinstance(value, dict):
            named = value.get('key') if isinstance(value.get('key'), str) else ''
            for key, item in value.items():
                # Usually the name of a header, field or setting; alone in a request body it may be a key.
                if key == 'key' and isinstance(item, str):
                    if kind == 'http' and 'value' not in value and _literal(item):
                        yield f'{path}.key', 'key', 'warn'
                    continue
                name = sensitive or (named if key == 'value' and is_sensitive_key(named) else '')
                name = name or (key if is_sensitive_key(key) else '')
                yield from walk(item, f'{path}.{key}', kind, name)
        elif isinstance(value, list):
            for index, item in enumerate(value):
                yield from walk(item, f'{path}[{index}]', kind, sensitive)
        elif isinstance(value, str) and value:
            if sensitive:
                if _literal(value) and not _token_kind(sensitive, value):
                    yield path, sensitive, 'block'
                return
            field = path.rsplit('.', 1)[-1]
            http = kind == 'http' and not path.endswith('.method')
            # Prose and code name things without giving them away; only quoted values count there.
            yield from (
                (path, name, severity)
                for name, severity in _text_credentials(
                    value,
                    strict=http or is_url_key(field) or (kind == 'code' and field == 'code'),
                    quoted=not (http and '.body' in path),
                )
            )

    for index, node in enumerate(graph.get('nodes') or []):
        yield from walk(node.get('config'), f'graph.nodes[{index}].config', node.get('type'))
    for index, item in enumerate(graph.get('settings') or []):
        yield from walk(item, f'graph.settings[{index}]', 'setting')
