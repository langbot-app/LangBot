"""Split outgoing Discord text into messages that fit Discord's length limit.

Discord rejects any message whose ``content`` exceeds 2000 characters
(HTTP 400 ``In content: Must be 2000 or fewer in length``). Every send path of
the Discord adapter goes through :func:`split_discord_text` /
:func:`send_split` so long replies are delivered as several messages instead.
"""

from __future__ import annotations

import typing
import unicodedata

DISCORD_MESSAGE_LIMIT = 2000

_FENCE = '```'
_FENCE_CLOSE = '\n' + _FENCE
# Longer info strings are dropped when a fence is reopened in the next chunk.
_MAX_FENCE_INFO = 20


def _is_joiner(char: str) -> bool:
    """Characters that must stay attached to the preceding character."""
    return (
        unicodedata.combining(char) != 0
        or char in ('‍', '⃣')
        or '︀' <= char <= '️'
        or '\U0001f3fb' <= char <= '\U0001f3ff'  # skin tone modifiers
        or '\U000e0020' <= char <= '\U000e007f'  # emoji tag sequences
    )


def _is_regional_indicator(char: str) -> bool:
    return '\U0001f1e6' <= char <= '\U0001f1ff'


def _safe_hard_cut(text: str, cut: int, floor: int) -> int:
    """Move ``cut`` left to keep combining sequences and flag pairs intact."""
    pos = cut
    while pos > floor and pos < len(text) and (_is_joiner(text[pos]) or text[pos - 1] == '‍'):
        pos -= 1
    if pos > floor and 0xD800 <= ord(text[pos - 1]) <= 0xDBFF:
        # Lone high surrogate (only possible with malformed input); keep the pair together.
        pos -= 1
    if floor < pos < len(text) and _is_regional_indicator(text[pos]):
        # Regional indicators pair from the beginning of the run (UAX #29 GB12/GB13).
        start = pos
        while start > 0 and _is_regional_indicator(text[start - 1]):
            start -= 1
        if (pos - start) % 2:
            return pos - 1
    return pos if pos > floor else cut


def _open_fence(text: str) -> str | None:
    """Return the info string of an unclosed ``` fence at the end of ``text``."""
    info: str | None = None
    for line in text.split('\n'):
        stripped = line.strip()
        if not stripped.startswith(_FENCE):
            continue
        if info is None:
            if stripped.endswith(_FENCE) and stripped.strip('`'):
                # A one-line block such as ```pip install langbot``` opens and closes on this line.
                continue
            info = stripped[len(_FENCE) :].strip()
        elif stripped == _FENCE or stripped.rstrip('`') == '':
            info = None
    return info


def _find_cut(body: str, limit: int, floor: int) -> tuple[int, int]:
    """Return ``(end, resume)``: chunk is ``body[:end]``, the rest starts at ``resume``."""
    min_pos = max(floor, limit // 2)
    for separators in ('\n', (' ', '\t')):
        for pos in range(limit, min_pos - 1, -1):
            if pos < len(body) and body[pos] in separators:
                return pos, pos + 1
    cut = _safe_hard_cut(body, limit, floor)
    return cut, cut


def split_discord_text(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """Split ``text`` into chunks of at most ``limit`` characters.

    Splits prefer line breaks, then whitespace, and only then a hard cut that
    keeps combining marks / emoji sequences intact. A chunk that ends inside a
    fenced code block is closed with ``` and the fence (with its language) is
    reopened at the start of the next chunk. Whitespace-only chunks are dropped.
    """
    if limit <= len(_FENCE_CLOSE) + 1:
        raise ValueError('limit is too small')
    if len(text) <= limit:
        return [text] if text.strip() else []

    chunks: list[str] = []
    prefix = ''
    rest = text
    while rest:
        body = prefix + rest
        if len(body) <= limit:
            chunks.append(body)
            break
        floor = len(prefix) + 1
        end, resume = _find_cut(body, limit, floor)
        fence = _open_fence(body[:end])
        if fence is not None:
            end, resume = _find_cut(body, limit - len(_FENCE_CLOSE), floor)
            fence = _open_fence(body[:end])
        chunk = body[:end]
        if fence is not None:
            chunk = chunk.rstrip('\n') + _FENCE_CLOSE
            info = fence if len(fence) <= _MAX_FENCE_INFO else ''
            prefix = f'{_FENCE}{info}\n'
        else:
            prefix = ''
        chunks.append(chunk)
        rest = body[resume:]
        if prefix and not rest.strip():
            break
    return [chunk for chunk in chunks if chunk.strip()]


async def send_split(
    send: typing.Callable[..., typing.Awaitable[typing.Any]],
    content: str,
    *,
    files: list | None = None,
    first_kwargs: dict[str, typing.Any] | None = None,
    extra_kwargs: dict[str, typing.Any] | None = None,
) -> list[typing.Any]:
    """Send ``content`` through ``send(content=...)`` in Discord-sized chunks.

    ``first_kwargs`` (e.g. a reply reference) only go with the first chunk so
    only the first message quotes the origin; ``files`` go with the last chunk
    so attachments follow the full text. Returns the sent messages in order.
    """
    chunks = split_discord_text(content or '') or [content]
    sent = []
    for index, chunk in enumerate(chunks):
        kwargs: dict[str, typing.Any] = {'content': chunk}
        if index == 0 and first_kwargs:
            kwargs.update(first_kwargs)
        if index == len(chunks) - 1 and files:
            kwargs['files'] = files
        if extra_kwargs:
            kwargs.update(extra_kwargs)
        sent.append(await send(**kwargs))
    return sent
