"""Decide which Telegram thread id stays on the session and on sends.

``message_thread_id`` is set in three different situations:

* a forum topic, or a topic in a private chat with topic mode, when
  ``is_topic_message`` is true;
* a comment under a channel post in the linked discussion group. The thread
  root is the post Telegram automatically forwarded into that group
  (``is_automatic_forward``, ``sender_chat.type == 'channel'``);
* any other reply thread, including a reply in an ordinary supergroup and a
  reply in a forum's General topic. Those ids are not topics. Passing them to
  ``sendMessage`` returns ``message thread not found``.

A nested comment replies to another comment. Bot API does not include
``reply_to_message`` on that parent, so the automatic forward is not visible.
That update cannot be told apart from a nested reply in an ordinary
supergroup, and keeping the id would bring that bug back. Nested comments
therefore stay on the group session.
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
    """Return the thread id to keep, or None when this is an ordinary reply."""
    if message is None:
        return None
    thread_id = _thread_id(message)
    if thread_id is None:
        return None
    if getattr(message, 'is_topic_message', None) is True:
        return thread_id
    if _is_discussion_comment(message):
        return thread_id
    return None


def _thread_id(message) -> int | None:
    thread_id = getattr(message, 'message_thread_id', None)
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
        return None
    return thread_id


def _is_discussion_comment(message) -> bool:
    """True when this message is a channel post or a direct comment on one.

    ``sender_chat`` of an anonymous group admin is the supergroup, not a
    channel. A manual forward uses ``forward_origin`` and is not treated as
    the discussion-group root.
    """
    if _is_automatic_channel_post(message):
        return True
    return _is_automatic_channel_post(getattr(message, 'reply_to_message', None))


def _is_automatic_channel_post(message) -> bool:
    if message is None:
        return False
    if getattr(message, 'is_automatic_forward', None) is True:
        return True
    sender = getattr(message, 'sender_chat', None)
    return getattr(sender, 'type', None) == 'channel'
