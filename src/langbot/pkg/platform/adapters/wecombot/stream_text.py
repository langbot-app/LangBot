"""Render multi-round reasoning as one WeCom thinking section."""

import re


_PARTIAL_THINK_TAG_PATTERN = re.compile(
    r'<(?:/?t(?:h(?:i(?:n(?:k)?)?)?)?|/?)$',
    re.IGNORECASE,
)
_THINK_TOKEN_PATTERN = re.compile(r'(</?think\s*>)', re.IGNORECASE)
_THINK_OPEN_PATTERN = re.compile(r'<think\s*>', re.IGNORECASE)
_THINK_CLOSE_PATTERN = re.compile(r'</think\s*>', re.IGNORECASE)


def format_stream_text(content: str) -> str:
    if content.strip().lower() in {'<', '<t', '<th', '<thi', '<thin', '<think'}:
        return ''
    if '<think' not in content.lower() and '</think' not in content.lower():
        return content
    # Every invocation receives the full snapshot, so split tags may simply
    # wait for the next snapshot instead of leaking into the visible answer.
    content = _PARTIAL_THINK_TAG_PATTERN.sub('', content)
    tokens = _THINK_TOKEN_PATTERN.split(content)
    thoughts: list[str] = []
    answers: list[str] = []
    thinking = False
    for token in tokens:
        if _THINK_OPEN_PATTERN.fullmatch(token):
            thinking = True
        elif _THINK_CLOSE_PATTERN.fullmatch(token):
            thinking = False
        elif token.strip():
            (thoughts if thinking else answers).append(token.strip())
    if not thoughts:
        return '\n\n'.join(answers)
    reasoning = '\n\n'.join(thoughts)
    answer = '\n\n'.join(answers)
    if thinking and not answer:
        return f'<think>\n{reasoning}'
    return f'<think>\n{reasoning}\n</think>' + (f'\n\n{answer}' if answer else '')
