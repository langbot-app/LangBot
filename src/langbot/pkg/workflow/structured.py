"""Ask a model for named fields and read its answer, however it wraps the JSON."""

import json

from .values import number, yes_no


def _wanted(field):
    kind = field.get('type') or 'text'
    if kind == 'choice':
        return 'one of ' + json.dumps(options(field), ensure_ascii=False)
    if kind == 'number':
        low, high = number(field.get('min')), number(field.get('max'))
        limits = [f'at least {low}' if low is not None else '', f'at most {high}' if high is not None else '']
        return ', '.join(['a number', *(limit for limit in limits if limit)])
    return {'boolean': 'true or false', 'list': 'an array of strings'}.get(kind, 'a string')


def options(field) -> list[str]:
    raw = field.get('options')
    values = raw if isinstance(raw, list) else str(raw or '').replace('，', ',').split(',')
    return [str(value).strip() for value in values if str(value).strip()]


def instructions(fields) -> str:
    """What to answer, in the words every model follows best."""
    lines = [
        f'- {json.dumps(field["key"], ensure_ascii=False)}: {_wanted(field)}'
        + (f'. {field["description"]}' if field.get('description') else '')
        for field in fields
    ]
    return (
        'Answer with one JSON object and nothing else. Its keys are exactly:\n'
        + '\n'.join(lines)
        + '\nUse null for anything that was not said; never make values up.'
    )


def read_object(text) -> dict | None:
    """The first JSON object in an answer, with or without code fences and prose around it."""
    decoder = json.JSONDecoder()
    text = text or ''
    start = text.find('{')
    while start >= 0:
        try:
            value, _ = decoder.raw_decode(text[start:])
        except ValueError:
            value = None
        if isinstance(value, dict):
            return value
        start = text.find('{', start + 1)
    return None


def _convert(field, value):
    kind = field.get('type') or 'text'
    if value is None or value == '':
        return None
    if kind == 'number':
        value = number(value)
        low, high = number(field.get('min')), number(field.get('max'))
        if value is not None and low is not None:
            value = max(low, value)
        if value is not None and high is not None:
            value = min(high, value)
        return value
    if kind == 'boolean':
        return yes_no(value)
    if kind == 'choice':
        wanted = str(value).strip().casefold()
        return next((item for item in options(field) if item.casefold() == wanted), None)
    if kind == 'list':
        items = value if isinstance(value, list) else [value]
        return [item if isinstance(item, str) else json.dumps(item, ensure_ascii=False) for item in items]
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def parse(text, fields) -> dict:
    """Fields read from an answer, plus ``ok`` when everything required is there."""
    values = read_object(text)
    if values is None:
        raise ValueError('The model did not answer with the fields this step asked for')
    result = {}
    for field in fields:
        key = field['key']
        result[key] = _convert(field, values.get(key))
    # Without any field marked, all of them count.
    needed = [field for field in fields if field.get('required')] or fields
    missing = [field['key'] for field in needed if result[field['key']] in (None, '', [])]
    return {**result, 'ok': not missing}
