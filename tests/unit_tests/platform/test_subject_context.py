from langbot_plugin.api.entities.builtin.platform.events import FeedbackReceivedEvent
from langbot.pkg.platform.botmgr import RuntimeBot


def test_feedback_event_is_its_own_subject_not_the_rated_message():
    event = FeedbackReceivedEvent(feedback_id='fb-42', feedback_type=2, message_id='msg-7')

    subject = RuntimeBot._infer_subject_context(event)

    assert subject.subject_type == 'feedback'
    assert subject.subject_id == 'fb-42'
    assert subject.data['message_id'] == 'msg-7'


def test_feedback_event_without_message_id_keeps_feedback_subject():
    event = FeedbackReceivedEvent(feedback_id='fb-9', feedback_type=1)

    subject = RuntimeBot._infer_subject_context(event)

    assert subject.subject_type == 'feedback'
    assert subject.subject_id == 'fb-9'
