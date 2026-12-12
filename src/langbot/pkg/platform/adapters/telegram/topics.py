"""Distinguish a forum topic from a reply thread.

Telegram sets ``message_thread_id`` on two different kinds of message:

* a topic, when ``is_topic_message`` is true: a forum-supergroup topic, or a
  topic in a private chat with a bot that has forum topic mode enabled;
* a reply thread in an ordinary supergroup, where the id is the root message
  and ``is_topic_message`` is false or absent.

Only a topic is its own session. Send methods accept ``message_thread_id``
for forum supergroups and private chats with topic mode only, so a reply in
a normal group must not forward that field. Quoting still uses
``reply_to_message_id``.
"""

from __future__ import annotations


def topic_thread_id(message) -> int | None:
    """Return the topic id, or None when this message is not in a topic."""
    if message is None or getattr(message, 'is_topic_message', None) is not True:
        return None
    thread_id = getattr(message, 'message_thread_id', None)
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
        return None
    return thread_id
