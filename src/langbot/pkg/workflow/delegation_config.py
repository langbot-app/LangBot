"""Static, Workspace-owned selection for Workflow dispatch and result collection."""

from __future__ import annotations

from ..storage.artifact_references import MAX_INPUT_FILES


class DelegationConfigError(ValueError):
    """Field error safe to show without the configured IDs or filenames."""

    def __init__(self, field: str, code: str = 'invalid_delegation'):
        self.field = field
        self.code = code
        super().__init__(f'{field}: {code}')


def _fields(config, allowed):
    if not isinstance(config, dict) or config.keys() - allowed:
        raise DelegationConfigError('config')


def _literal(value, key):
    if value is None or value == '':
        raise DelegationConfigError(key, 'required_missing')
    if (
        not isinstance(value, str)
        or len(value) > 255
        or not value.isprintable()
        or value != value.strip()
        or any(token in value for token in ('{{', '{%', '{#', '*', '?'))
    ):
        raise DelegationConfigError(key)
    return value


def _lines(config, key, *, files=False):
    raw = config.get(key, '')
    if not isinstance(raw, str):
        raise DelegationConfigError(key)
    # Accept editor line endings. Embedded control characters cannot create new grants.
    lines = [line for line in raw.replace('\r\n', '\n').split('\n') if line]
    if not lines and not files:
        raise DelegationConfigError(key, 'required_missing')
    if len(lines) > (MAX_INPUT_FILES if files else 256) or len(set(lines)) != len(lines):
        raise DelegationConfigError(key)
    for line in lines:
        _literal(line, key)
        if files and (line in ('.', '..') or '/' in line or '\\' in line):
            raise DelegationConfigError(key)
        if key == 'allowed_chats':
            kind, _, ident = line.partition(':')
            if kind not in ('group', 'person') or not ident or ident.strip() != ident:
                raise DelegationConfigError(key)
    return lines


def parse_dispatch(config: dict) -> dict:
    """Only the instruction accepts template syntax. Never render the other fields."""
    _fields(
        config, {'target_uuid', 'bot_uuid', 'allowed_chats', 'allowed_senders', 'ttl_seconds', 'text', 'input_files'}
    )
    ttl = config.get('ttl_seconds', 300)
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        raise DelegationConfigError('ttl_seconds', 'out_of_range')
    text = config.get('text', '')
    if not isinstance(text, str) or len(text) > 20_000:
        raise DelegationConfigError('text')
    return {
        'target_uuid': _literal(config.get('target_uuid'), 'target_uuid'),
        'bot_uuid': _literal(config.get('bot_uuid'), 'bot_uuid'),
        'allowed_chats': _lines(config, 'allowed_chats'),
        'allowed_senders': _lines(config, 'allowed_senders'),
        'input_files': _lines(config, 'input_files', files=True),
        'ttl_seconds': ttl,
        'text': text,
    }


def parse_receipt(config: dict) -> dict:
    """A graph points at a dispatch step, never an externally supplied request or Run ID."""
    _fields(config, {'dispatch_id', 'action', 'reply_files'})
    action = config.get('action', 'wait')
    if action not in ('wait', 'check', 'cancel'):
        raise DelegationConfigError('action')
    names = _lines(config, 'reply_files', files=True)
    if names and action != 'wait':
        raise DelegationConfigError('reply_files')
    return {
        'dispatch_id': _literal(config.get('dispatch_id'), 'dispatch_id'),
        'action': action,
        'reply_files': names,
    }
