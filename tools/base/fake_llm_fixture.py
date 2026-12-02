"""Evaluate ordered, request-local chat rules from a mock LLM fixture."""

import json
import re


def content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ''.join(map(content_text, content))
    if isinstance(content, dict):
        for key in ('text', 'content', 'message', 'error', 'value'):
            if content.get(key) is not None:
                return content_text(content[key])
        return json.dumps(content, ensure_ascii=False)
    return ''


def select_fixture_message(body, fixture, config, request_id):
    messages = body.get('messages', [])
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        raise ValueError('messages must be an array of objects')
    latest = next((m.get('content') for m in reversed(messages) if m.get('role') == 'user'), '')
    current = content_text(latest)
    parts = []
    for message in messages:
        parts.append(content_text(message.get('content')))
        for call in message.get('tool_calls') or []:
            function = call.get('function') or call
            parts.append(f'{function.get("name", "")} {function.get("arguments", "")}')
    history = '\n'.join(filter(None, parts))
    tools = {(tool.get('function') or tool).get('name') for tool in body.get('tools') or []}
    variables = {'request_id': request_id}
    for key, capture in fixture.get('captures', {}).items():
        found = re.search(capture['pattern'], current)
        variables[key] = found[1] if found else capture['default']

    def expand_pattern(pattern):
        for key, value in variables.items():
            pattern = pattern.replace('{' + key + '}', re.escape(value))
        return pattern

    def matches(conditions):
        for field, source in (('history', history), ('current', current), ('trigger', current or history)):
            if any(not re.search(expand_pattern(pattern), source) for pattern in conditions.get(field, [])):
                return False
        return tools.issuperset(conditions.get('tools', [])) and not any(
            re.search(expand_pattern(pattern), history) for pattern in conditions.get('absent', [])
        )

    for rule in fixture['rules']:
        if not matches(rule['match']):
            continue
        if calls := rule.get('tool_calls'):
            return {
                'role': 'assistant',
                'content': '',
                'tool_calls': [
                    {
                        'id': call['id'].format_map(variables),
                        'type': 'function',
                        'function': {
                            'name': call['name'],
                            'arguments': json.dumps(
                                {
                                    key: value.format_map(variables) if isinstance(value, str) else value
                                    for key, value in call['arguments'].items()
                                },
                                ensure_ascii=False,
                                separators=(',', ':'),
                            ),
                        },
                    }
                    for call in calls
                ],
            }
        if summary := rule.get('summary'):
            refs = [label for label, pattern in summary['references'].items() if re.search(pattern, history)]
            content = summary['template'].format(references='\n'.join(f'- {label}' for label in refs or ['(none)']))
        else:
            missing = [label for needle, label in rule.get('required', {}).items() if needle not in history]
            content = (
                rule['missing_prefix'] + '_' + '_'.join(missing) if missing else rule['content'].format_map(variables)
            )
        return {'role': 'assistant', 'content': content}

    content = config['response_text']
    if config['dynamic_response']:
        if isinstance(latest, list):
            current = '\n'.join(
                part if isinstance(part, str) else str(part.get('text') or '') if isinstance(part, dict) else ''
                for part in latest
            )
        for fallback in fixture.get('fallback_patterns', []):
            if found := re.search(fallback['pattern'], current):
                content = found[1].strip().rstrip(fallback.get('strip_suffix', ''))
                break
    return {'role': 'assistant', 'content': content}
