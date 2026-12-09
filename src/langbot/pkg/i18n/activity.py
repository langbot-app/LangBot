"""Shared wording for Chat and workflow activity notices."""

from . import configurable_notice, t


def activity_notice(config: dict, activity: str, name: str, *, source: str = '', source_name: str = '') -> str:
    if activity == 'tool':
        text = configurable_notice(config, 'tool-call-hint', 'Agent is calling tool: {tools}', tools=name)
        if not str(config.get('tool-call-hint') or '').strip():
            text = '🛠️ ' + text
    else:
        text = configurable_notice(
            config, 'knowledge-retrieval-hint', 'Agent is searching knowledge base: {name}', name=name
        )
        if not str(config.get('knowledge-retrieval-hint') or '').strip():
            text = '🔍 ' + text
    if config.get('activity-show-source', False):
        labels = {
            'plugin': 'Plugin',
            'mcp': 'MCP',
            'native': 'Built-in',
            'builtin': 'Built-in',
            'skill': 'Skill',
            'platform': 'Platform',
            'knowledge': 'Knowledge base',
        }
        if source in labels:
            origin = t(labels[source])
            if source_name:
                origin += ': ' + source_name
            text += ' · ' + origin
    return text
