from __future__ import annotations

import types
import unittest

from langbot.pkg.platform.adapters.telegram.adapter import _topic_thread_id as adapter_topic_thread_id
from langbot.pkg.platform.adapters.telegram.interaction import interaction_event_from_update
from langbot.pkg.platform.sources.telegram import _topic_thread_id as source_topic_thread_id


class TestTelegramTopicThreadId(unittest.TestCase):
    def test_non_topic_reply_in_regular_group_is_ignored(self):
        message = types.SimpleNamespace(message_thread_id=42, is_topic_message=False)
        self.assertIsNone(adapter_topic_thread_id(message))
        self.assertIsNone(source_topic_thread_id(message))

    def test_missing_is_topic_message_is_ignored(self):
        message = types.SimpleNamespace(message_thread_id=42)
        self.assertIsNone(adapter_topic_thread_id(message))
        self.assertIsNone(source_topic_thread_id(message))

    def test_forum_topic_message_preserves_thread_id(self):
        message = types.SimpleNamespace(message_thread_id=99, is_topic_message=True)
        self.assertEqual(adapter_topic_thread_id(message), 99)
        self.assertEqual(source_topic_thread_id(message), 99)

    def test_interaction_callback_omits_thread_for_non_topic_reply(self):
        chat = types.SimpleNamespace(id=-1001234567890, type='supergroup')
        non_topic_msg = types.SimpleNamespace(chat=chat, message_thread_id=42, is_topic_message=False)
        topic_msg = types.SimpleNamespace(chat=chat, message_thread_id=99, is_topic_message=True)
        user = types.SimpleNamespace(id=777)

        non_topic_update = types.SimpleNamespace(
            callback_query=types.SimpleNamespace(message=non_topic_msg, from_user=user)
        )
        topic_update = types.SimpleNamespace(
            callback_query=types.SimpleNamespace(message=topic_msg, from_user=user)
        )

        non_topic_event = interaction_event_from_update(non_topic_update, {'callback_token': 'tok'})
        topic_event = interaction_event_from_update(topic_update, {'callback_token': 'tok'})

        self.assertEqual(non_topic_event.target_id, '-1001234567890')
        self.assertEqual(topic_event.target_id, '-1001234567890#99')


if __name__ == '__main__':
    unittest.main()
