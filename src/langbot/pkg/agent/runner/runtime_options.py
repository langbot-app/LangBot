"""The lbctl model catalog contains identifiers and verified model display names. Paths and provider settings stay local."""

from __future__ import annotations

import re

from ...entity.runtime_harness import HarnessSpec, builtin_harnesses

_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
_MODEL = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_+.,:/@~\[\]-]{0,159}')
_CLAUDE_DISPLAY = re.compile(r'[A-Za-z]{2,24} [0-9]{1,3}(?:\.[0-9]{1,3}){0,2}')


def supports_options(spec: HarnessSpec) -> bool:
    """Only the reviewed ACP launch templates may be started by a catalog request."""
    return spec.model_copy(update={'signature': None}) == builtin_harnesses().get(spec.id)


def _id(value: str, pattern=_NAME) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError('Invalid runtime option')
    if pattern is _MODEL and ('//' in value or '..' in value):
        raise ValueError('Invalid runtime model')
    return value


def selection(harness: str, value: dict, *, discovering: bool = False) -> dict[str, str]:
    """Normalize all-default values to the original run protocol and session identity."""
    names = ('provider', 'model') if discovering else ('provider', 'model', 'effort')
    if not isinstance(value, dict) or value.keys() - names:
        raise ValueError('Invalid runtime options')
    selected = {}
    for name in names:
        option = value.get(name, '')
        if option != '':
            selected[name] = _id(option, _MODEL if name == 'model' else _NAME)
    if 'provider' in selected and harness not in ('codex', 'opencode'):
        raise ValueError('Provider selection is unsupported for this harness')
    if harness == 'opencode' and 'provider' in selected:
        prefix = selected['provider'] + '/'
        model = selected.get('model', '')
        if (model or not discovering) and (not model.startswith(prefix) or model == prefix):
            raise ValueError('Expected an OpenCode model from the selected provider')
    return selected


def _list(values, limit):
    if values is None:
        return []
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError('Invalid runtime catalog')
    return values


def _current(value, pattern):
    """An unreadable selection must not invalidate the other field or its choices."""
    try:
        value = _id(value, pattern)
    except ValueError:
        return None
    lowered = value.lower()
    if lowered in {'auto', 'default', 'unknown', 'inherit'} or (value.startswith('__') and value.endswith('__')):
        return None
    if lowered.startswith(('lbr_', 'lbp_', 'lbd_', 'lbg_', 'sk-', 'sk_', 'ghp_', 'github_pat_', 'bearer')):
        return None
    return value


def catalog(raw: dict, *, harness: str = '', requested_model: str = '', provider: str = '') -> dict:
    """Project only public model settings, never arbitrary client-supplied metadata."""
    if not isinstance(raw, dict):
        raise ValueError('Invalid runtime catalog')
    models = []
    for item in _list(raw.get('models'), 512):
        if not isinstance(item, dict):
            raise ValueError('Invalid model option')
        model = {'id': _id(item.get('id'), _MODEL)}
        if item.get('provider', '') != '':
            model['provider'] = _id(item['provider'])
        if 'efforts' in item:
            model['efforts'] = [_id(v) for v in _list(item['efforts'], 16)]
        models.append(model)
    result = {
        'providers': [_id(v) for v in _list(raw.get('providers'), 64)],
        'models': models,
        'efforts': [_id(v) for v in _list(raw.get('efforts'), 16)],
    }

    # The current selection may exist even when the adapter cannot list choices.
    current = _current(raw.get('current_model'), _MODEL)
    effort = _current(raw.get('current_effort'), _NAME)
    # Kimi exposes the concrete model name separately from its environment selector.
    env_model = harness == 'kimi' and requested_model == '__kimi_env_model__'
    if requested_model and current and current != requested_model and not env_model:
        return result
    if harness == 'opencode' and provider and not (current and current.startswith(provider + '/')):
        return result
    # Claude's default may resolve to a versioned display name, never a selectable ID.
    if not current and harness == 'claude-code' and requested_model in ('', 'default'):
        current = _current(raw.get('current_model'), _CLAUDE_DISPLAY)
    if current:
        result['current_model'] = current
    if effort and not (harness == 'codex' and effort.lower() in {'ultra', 'persistent'}):
        result['current_effort'] = effort
    return result
