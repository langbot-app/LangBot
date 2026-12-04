"""Record assertion evidence and interpret shared CLI/HTTP response contracts."""

import base64
from datetime import datetime, timezone
import json


def _timestamp(value, field):
    if value is None:
        return None
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str) and value.strip():
        try:
            timestamp = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        except ValueError as exc:
            raise ValueError(f'{field} must be an ISO-8601 timestamp') from exc
    else:
        raise ValueError(f'{field} must be a non-empty UTC timestamp')
    if timestamp.tzinfo is None:
        raise ValueError(f'{field} must include a UTC offset')
    return timestamp.astimezone(timezone.utc).isoformat()


def _validate_pattern(pattern):
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError('expected anomaly pattern must be non-empty')
    pattern = pattern.strip()
    parts = pattern.split('|', 4)
    if len(parts) != 5:
        raise ValueError('expected anomaly pattern must have service|module|func|exc|msg fields')
    service, resource, _func, _exc, message = parts
    if not service or not resource:
        raise ValueError('expected anomaly pattern requires service and module fields')
    if any(character in '*?[' for character in service + resource):
        raise ValueError('expected anomaly pattern cannot wildcard service or module fields')
    if not message.strip():
        raise ValueError('expected anomaly pattern requires a message field')
    if set(message) <= {'*', '?', '[', ']'}:
        raise ValueError('expected anomaly pattern message cannot be only wildcards')
    return pattern


def declare_expected_log_anomaly(
    suite,
    row,
    *,
    pattern,
    max_count,
    reason,
    case=None,
    not_before=None,
    not_after=None,
):
    """Persist one bounded expected log rule and attach it to its case row."""
    pattern = _validate_pattern(pattern)
    if isinstance(max_count, bool) or not isinstance(max_count, int) or max_count <= 0:
        raise ValueError('expected anomaly max_count must be a positive integer')
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError('expected anomaly reason must be non-empty')
    if not isinstance(case, str) or not case.strip():
        raise ValueError('expected anomaly case must be a non-empty string')
    if not_before is None or not_after is None:
        raise ValueError('expected anomaly requires not_before and not_after')
    rule = {
        'pattern': pattern,
        'max_count': max_count,
        'case': case.strip(),
        'reason': reason.strip(),
    }
    before = _timestamp(not_before, 'expected anomaly not_before')
    after = _timestamp(not_after, 'expected anomaly not_after')
    if before is not None:
        rule['not_before'] = before
    if after is not None:
        rule['not_after'] = after
    if before is not None and after is not None and before > after:
        raise ValueError('expected anomaly not_before is after not_after')

    rules = getattr(suite, '_expected_log_anomalies', None)
    if rules is None:
        path = getattr(suite, 'output', None)
        path = path / 'expected-log-anomalies.json' if path is not None else None
        rules = json.loads(path.read_text(encoding='utf-8')) if path is not None and path.is_file() else []
    if not isinstance(rules, list):
        raise ValueError('expected-log-anomalies.json must contain a list')
    rules.append(rule)
    suite._expected_log_anomalies = rules
    suite.write('expected-log-anomalies.json', rules)
    row.setdefault('expected_log_anomalies', []).append(rule)
    return rule


def checked(row, name, action):
    """Record an evaluated assertion; transport failures leave it unverified."""
    assertions = row.setdefault('assertions', {})
    try:
        result = action()
    except ValueError:
        assertions[name] = 'failed'
        raise
    assertions[name] = 'passed'
    return result


def check_response(data, expected, forbidden=()):
    text = json.dumps(data, ensure_ascii=False)
    if expected not in text:
        raise ValueError('Response does not contain the expected business result')
    if any(value in text for value in forbidden):
        raise ValueError('Response contains forbidden content')


def check_attachment(data, expected):
    replies = data.get('replies')
    if not isinstance(replies, list) or any(
        not isinstance(reply, dict)
        or not isinstance(reply.get('message_chain'), list)
        or any(not isinstance(part, dict) for part in reply['message_chain'])
        for reply in replies
    ):
        raise ValueError('Malformed file delivery response')
    attachments = [part for reply in replies for part in reply.get('message_chain', []) if part.get('type') == 'File']
    if len(attachments) != 1 or attachments[0].get('name') != expected['name']:
        raise ValueError('Expected exactly one file attachment with the configured name')
    encoded = attachments[0].get('base64')
    if not isinstance(encoded, str):
        raise ValueError('Attachment must contain base64 bytes')
    content = base64.b64decode(encoded, validate=True)
    if content != expected['text'].encode('utf-8'):
        raise ValueError('Exported attachment bytes differ from the expected fixture')
    return {'name': expected['name'], 'bytes': len(content), 'content_matched': True}


def check_fields(data, expected):
    for path, value in expected.items():
        actual = data
        try:
            for key in path.split('.'):
                actual = actual[int(key)] if isinstance(actual, list) else actual[key]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ValueError(f'Response field {path} is missing or malformed') from exc
        if actual != value:
            raise ValueError(f'Response field {path} differs from the expected value')
    return expected
