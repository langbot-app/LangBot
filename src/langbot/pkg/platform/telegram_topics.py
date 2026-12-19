"""Shared Telegram routing for the legacy and Omni adapters.

Ordinary replies, including replies in General, can carry a message_thread_id.
Only actual topics and identifiable channel discussions use it for routing.
"""

from __future__ import annotations


def telegram_message(update):
    """Return the message an update is about, including an edit."""
    if update is None:
        return None
    effective = getattr(update, 'effective_message', None)
    if effective is not None:
        return effective
    return getattr(update, 'edited_message', None) or getattr(update, 'message', None)


def topic_thread_id(message) -> int | None:
    """Return the destination thread for a session, reply or button callback."""
    thread_id = getattr(message, 'message_thread_id', None)
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
        return None
    if getattr(message, 'is_topic_message', None) is True:
        return thread_id
    # The Bot API includes only the direct parent. A nested comment with no
    # visible channel post is indistinguishable from an ordinary group reply.
    if _is_channel_post(message) or _is_channel_post(getattr(message, 'reply_to_message', None)):
        return thread_id
    return None


def _is_channel_post(message) -> bool:
    # An anonymous administrator's sender_chat is the group itself.
    if getattr(message, 'is_automatic_forward', None) is True:
        return True
    sender = getattr(message, 'sender_chat', None)
    return getattr(sender, 'type', None) == 'channel'
