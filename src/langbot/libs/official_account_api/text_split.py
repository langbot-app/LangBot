"""Split outgoing text into parts that WeChat accepts as one message."""

# WeChat takes texts of up to 2,048 bytes. The customer service API answers a longer one with
# errcode 45002. One byte less, because a text of exactly 2,048 bytes was reported to fail too.
MAX_TEXT_BYTES = 2047


def split_text(text: str) -> list[str]:
    """Split ``text`` into parts of at most ``MAX_TEXT_BYTES`` UTF-8 bytes.

    A part ends at a line break or a space when there is one in its second half, and otherwise
    between two characters. The separator that a part ends at is left out, and so are parts of
    whitespace alone, which WeChat does not accept.
    """
    parts = []
    # A character takes at least one byte, so the beginning of the text is enough to measure.
    while len(start := text[: MAX_TEXT_BYTES + 1].encode('utf-8')) > MAX_TEXT_BYTES:
        head = start[:MAX_TEXT_BYTES].decode('utf-8', errors='ignore')
        # The separator may be the character right after the part.
        window = text[: len(head) + 1]
        end = resume = len(head)
        for separator in ('\n', ' '):
            position = window.rfind(separator)
            if position > len(head) // 2:
                end, resume = position, position + 1
                break
        parts.append(text[:end])
        text = text[resume:]
    parts.append(text)
    return [part for part in parts if part.strip()] or parts[:1]
