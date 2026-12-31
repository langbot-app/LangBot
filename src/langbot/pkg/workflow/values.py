"""Plain-language value handling shared by conditions, constants and transforms."""

import json
import math
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

import regex

TRUE_WORDS = {
    'true',
    'yes',
    'y',
    'on',
    '1',
    '是',
    '对',
    '真',
    'はい',
    'sí',
    'si',
    'да',
    'ใช่',
    'có',
    'đúng',
    'sim',
    '예',
    '네',
}
FALSE_WORDS = {
    'false',
    'no',
    'n',
    'off',
    '0',
    '否',
    '不',
    '假',
    'いいえ',
    'нет',
    'ไม่',
    'ไม่ใช่',
    'không',
    'não',
    '아니요',
    '아니오',
    '',
    'null',
    'none',
}


# How yes and no read in the workspace's message language.
YES_NO = {
    'en_US': ('Yes', 'No'),
    'zh_Hans': ('是', '否'),
    'zh_Hant': ('是', '否'),
    'ja_JP': ('はい', 'いいえ'),
    'es_ES': ('Sí', 'No'),
    'ru_RU': ('Да', 'Нет'),
    'th_TH': ('ใช่', 'ไม่'),
    'vi_VN': ('Có', 'Không'),
    'pt_BR': ('Sim', 'Não'),
    'ko_KR': ('예', '아니요'),
}


# Looked up without a model: the things people leave in a chat.
PATTERNS = {
    'phone': r'(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d(?:[-\s]?\d{4}){2}(?!\d)|(?<!\d)0\d{2,3}-\d{7,8}(?!\d)|\+\d[\d\s-]{6,16}\d',
    'email': r'[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}',
    # Punctuation after a link belongs to the sentence, and so does a bracket the link did not open.
    # ``(?1)`` is the bracketed part again, for brackets in brackets.
    'url': r'https?://(?:[^\s<>"\'，。；！？、）】》()]|(\((?>[^\s<>"\'，。；！？、）】》()]+|(?1))*+\))|\()+(?<![.,;:!?(])',
    # 1,234,567 is one number, as ``number`` reads it.
    'number': r'(?<![\d.])-?(?:\d{1,3}(?:,\d{3})+(?!,?\d)|\d+)(?:\.\d+)?',
    'date': r'\d{4}[-/.年]\d{1,2}[-/.月]\d{1,2}日?',
}


def yes_no(value):
    """True or False for anything that reads as yes or no; None when it does not."""
    if value is None:
        return False
    if isinstance(value, (bool, int, float)):
        return bool(value)
    if isinstance(value, str):
        word = value.strip().casefold()
        return True if word in TRUE_WORDS else False if word in FALSE_WORDS else None
    return bool(value) if isinstance(value, (list, dict)) else None


def number(value):
    """The number a value reads as, or None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        value = value.strip().replace(',', '')
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(result):
        return None
    return int(result) if result.is_integer() and abs(result) < 2**53 else result


def text(value, words=None):
    """How a value reads inside a sentence; ``words`` are the workspace's yes and no."""
    if value is None:
        return ''
    if isinstance(value, bool):
        return words[0 if value else 1] if words else json.dumps(value)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def is_empty(value):
    # "No" and 0 are answers, not missing ones.
    return value is None or (isinstance(value, (str, list, dict)) and not value)


def same(left, right):
    """Equality the way people read it: yes is yes, 1 is 1.0, text is exact."""
    if isinstance(left, bool) or isinstance(right, bool):
        return yes_no(left) is not None and yes_no(left) == yes_no(right)
    if any(isinstance(side, (int, float)) for side in (left, right)):
        a, b = number(left), number(right)
        return a is not None and a == b
    return text(left) == text(right)


def convert(kind, value, words=None):
    if kind == 'number':
        result = number(value)
        if result is None:
            raise ValueError(f'"{text(value)}" is not a number')
        return result
    if kind == 'boolean':
        result = yes_no(value)
        if result is None:
            raise ValueError(f'"{text(value)}" is neither yes nor no')
        return result
    return text(value, words)


def _rounded(value):
    value = round(value, 10)
    return int(value) if float(value).is_integer() else value


def _round_half_up(value, digits):
    """Round as people do, 2.5 to 3 and 1.005 to 1.01; ``round`` gives 2 and 1.0."""
    exact = Decimal(str(value))
    if exact.as_tuple().exponent >= -digits:
        return value
    return type(value)(exact.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def transform(config, now=None, words=None):
    """Turn one value into another; every mode is a single readable operation."""
    mode, value = config.get('mode'), config.get('input')
    if mode == 'map':
        for row in config.get('rows') or []:
            if same(value, row.get('from')) or text(value, words) == text(row.get('from')):
                return row.get('to', '')
        fallback = config.get('fallback')
        return value if fallback in (None, '') else fallback
    if mode == 'default':
        return config.get('fallback', '') if is_empty(value) else value
    if mode == 'replace':
        found = text(config.get('find'))
        return text(value, words).replace(found, text(config.get('with'))) if found else text(value, words)
    if mode == 'find':
        source = text(value, words)
        pattern = config.get('pattern') if config.get('kind') == 'custom' else PATTERNS.get(config.get('kind'))
        if not pattern:
            raise ValueError('Choose what to find')
        if len(source) > 100_000:
            raise ValueError('This text is too long to search')
        try:
            found = [match.group(0).strip() for match in regex.finditer(pattern, source, timeout=0.5)]
        except (regex.error, TimeoutError) as exc:
            raise ValueError('This pattern cannot be used') from exc
        found = list(dict.fromkeys(found))
        return found if config.get('all') in (True, 'true') else found[0] if found else ''
    if mode in ('upper', 'lower', 'trim'):
        return getattr(text(value, words), {'trim': 'strip'}.get(mode, mode))()
    if mode == 'split':
        separator = config.get('separator') or '\n'
        return [part.strip() for part in text(value, words).split(separator) if part.strip()]
    if mode == 'join':
        items = value if isinstance(value, list) else [] if is_empty(value) else [value]
        separator = config.get('separator')
        return ('\n' if separator in (None, '') else separator).join(text(item, words) for item in items)
    if mode == 'item':
        if not isinstance(value, list):
            raise ValueError('Only a list has items to pick')
        position = number(config.get('position') or 1)
        if not isinstance(position, int) or position == 0:
            raise ValueError('The position must be a whole number other than 0')
        index = position - 1 if position > 0 else position
        return value[index] if -len(value) <= index < len(value) else None
    if mode == 'count':
        return len(value) if isinstance(value, (list, dict)) else len(text(value))
    if mode == 'number':
        return convert('number', value)
    if mode == 'round':
        digits = number(config.get('digits') or 0)
        return _rounded(_round_half_up(convert('number', value), int(digits)))
    if mode == 'calc':
        left, right, op = convert('number', value), convert('number', config.get('by')), config.get('op', 'add')
        if op == 'divide' and right == 0:
            raise ValueError('Cannot divide by zero')
        return _rounded(
            {
                'add': lambda: left + right,
                'subtract': lambda: left - right,
                'multiply': lambda: left * right,
                'divide': lambda: left / right,
            }[op]()
        )
    if mode == 'date':
        return (now or datetime.now(timezone.utc)).strftime(config.get('format') or '%Y-%m-%d %H:%M')
    if mode == 'parse_json':
        try:
            return json.loads(text(value))
        except ValueError as exc:
            raise ValueError('This text is not valid JSON') from exc
    raise ValueError('Unknown conversion')
