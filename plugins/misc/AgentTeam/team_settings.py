"""Resolve collaboration preferences at read time without widening any Host grants."""

from langbot_plugin.api.entities import permissions

SWITCHES = ('wake_comments', 'notify_chat')
LANGUAGES = ('en', 'zh', 'ja')
FIELDS = (*SWITCHES, 'notice_language')


def settings(raw):
    def integer(key, default, low, high):
        value = raw.get(key)
        return value if type(value) is int and low <= value <= high else default

    language = raw.get('notice_language', 'en')
    resolve_sources = getattr(permissions, 'delegated_tool_sources', None)
    return {
        'defaults': {
            **{key: raw.get(key) is True for key in SWITCHES},
            'notice_language': language if language in LANGUAGES else 'en',
        },
        'wide': raw.get('wide', True) is True,
        'color_mode': 'neutral' if raw.get('color_mode') == 'neutral' else 'status',
        'max_concurrent': integer('max_concurrent', 8, 1, 8),
        'max_calls': integer('max_calls', 16, 1, 32),
        'max_revisions': integer('max_revisions', 1, 0, 3),
        'delegated_plugin_tools': resolve_sources(raw.get('delegated_plugin_tools', [])) if resolve_sources else {},
    }


def edits(body, previous):
    explicit = body.get('overrides', previous)
    if not isinstance(explicit, dict) or explicit.keys() - set(FIELDS):
        raise ValueError('Invalid team defaults.')
    if any(type(explicit[key]) is not bool for key in SWITCHES if key in explicit):
        raise ValueError('Expected a boolean team preference.')
    if 'notice_language' in explicit and explicit['notice_language'] not in LANGUAGES:
        raise ValueError('Invalid notification language.')
    return dict(explicit)


def resolve(team, config):
    team.update({**config['defaults'], **team['overrides']})


def encode(board):
    data = {key: value for key, value in board.items() if key not in ('settings', 'unavailable')}
    data['teams'] = [{k: v for k, v in team.items() if k not in FIELDS} for team in board['teams']]
    return data
