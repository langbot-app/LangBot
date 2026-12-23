"""Access rules for launcher ids that name a topic or comment thread.

Ordinary supergroup replies are not stored as ``{chat}#{thread}``. A real
topic or linked channel comment thread still is, and a rule for the chat
covers every such sub-session of that chat. Parent expansion applies only
when the suffix is a positive ASCII integer.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from langbot.pkg.message_policy import schema
from langbot.pkg.message_policy.runtime import MessagePolicyRuntime

GROUP_ID = '-1001234567890'
THREAD_ID = '12345'
OTHER_THREAD_ID = '42'
TOPIC_ID = f'{GROUP_ID}#{THREAD_ID}'
OTHER_TOPIC = f'{GROUP_ID}#{OTHER_THREAD_ID}'
OTHER_GROUP_ID = '42'
PERSON_ID = '42'
SENDER_ID = '42'


def _runtime(mode: str, entries: list[str]) -> MessagePolicyRuntime:
    policy = schema.neutral_policy()
    policy['trigger']['access-control'] = {'mode': mode, 'blacklist': [], 'whitelist': []}
    policy['trigger']['access-control'][mode] = entries
    return MessagePolicyRuntime(SimpleNamespace(logger=Mock()), policy)


@pytest.mark.parametrize(
    ('mode', 'entries', 'launcher_type', 'launcher_id', 'sender_id', 'allowed'),
    [
        ('whitelist', [f'group_{GROUP_ID}'], 'group', TOPIC_ID, SENDER_ID, True),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', OTHER_TOPIC, SENDER_ID, True),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', GROUP_ID, SENDER_ID, True),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', f'{OTHER_GROUP_ID}#{THREAD_ID}', SENDER_ID, False),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', OTHER_GROUP_ID, SENDER_ID, False),
        ('blacklist', [f'group_{GROUP_ID}'], 'group', TOPIC_ID, SENDER_ID, False),
        ('blacklist', [f'group_{GROUP_ID}'], 'group', OTHER_TOPIC, SENDER_ID, False),
        ('blacklist', [f'group_{GROUP_ID}'], 'group', GROUP_ID, SENDER_ID, False),
        ('blacklist', [f'group_{GROUP_ID}'], 'group', f'{OTHER_GROUP_ID}#{OTHER_THREAD_ID}', SENDER_ID, True),
        ('whitelist', [f'group_{TOPIC_ID}'], 'group', TOPIC_ID, SENDER_ID, True),
        ('whitelist', [f'group_{TOPIC_ID}'], 'group', OTHER_TOPIC, SENDER_ID, False),
        ('whitelist', [f'group_{TOPIC_ID}'], 'group', GROUP_ID, SENDER_ID, False),
        ('blacklist', [f'group_{TOPIC_ID}'], 'group', TOPIC_ID, SENDER_ID, False),
        ('blacklist', [f'group_{TOPIC_ID}'], 'group', OTHER_TOPIC, SENDER_ID, True),
        ('blacklist', [f'group_{TOPIC_ID}'], 'group', GROUP_ID, SENDER_ID, True),
        # Same list, same mode: the chat entry already covers every topic.
        ('whitelist', [f'group_{GROUP_ID}', f'group_{TOPIC_ID}'], 'group', OTHER_TOPIC, SENDER_ID, True),
        ('blacklist', [f'group_{GROUP_ID}', f'group_{TOPIC_ID}'], 'group', OTHER_TOPIC, SENDER_ID, False),
        ('whitelist', ['group_*'], 'group', TOPIC_ID, SENDER_ID, True),
        ('blacklist', ['group_*'], 'group', TOPIC_ID, SENDER_ID, False),
        ('whitelist', ['person_*'], 'group', TOPIC_ID, SENDER_ID, False),
        ('whitelist', ['person_*'], 'person', f'{PERSON_ID}#{THREAD_ID}', PERSON_ID, True),
        ('whitelist', [f'*_{GROUP_ID}'], 'group', TOPIC_ID, SENDER_ID, True),
        ('blacklist', [f'*_{GROUP_ID}'], 'group', TOPIC_ID, SENDER_ID, False),
        ('whitelist', [f'*_{SENDER_ID}'], 'group', TOPIC_ID, SENDER_ID, True),
        ('whitelist', [f'*_{THREAD_ID}'], 'group', TOPIC_ID, SENDER_ID, False),
        ('whitelist', [f'person_{PERSON_ID}'], 'person', f'{PERSON_ID}#{THREAD_ID}', PERSON_ID, True),
        (
            'whitelist',
            [f'person_{PERSON_ID}#{THREAD_ID}'],
            'person',
            f'{PERSON_ID}#{OTHER_THREAD_ID}',
            PERSON_ID,
            False,
        ),
        ('whitelist', [f'person_{PERSON_ID}#{THREAD_ID}'], 'person', PERSON_ID, PERSON_ID, False),
        ('blacklist', [f'person_{PERSON_ID}'], 'person', f'{PERSON_ID}#{THREAD_ID}', '12345', False),
        ('whitelist', ['group_-100'], 'group', TOPIC_ID, SENDER_ID, False),
        ('whitelist', ['group_oc_chat'], 'group', 'oc_chat_omt_topic', SENDER_ID, False),
        ('whitelist', ['group_42'], 'group', 42, 12345, True),
        ('whitelist', ['*_12345'], 'group', 42, 12345, True),
        ('blacklist', ['person_42'], 'person', 42, 12345, False),
        # Custom session ids that contain '#' are not Telegram topic suffixes.
        ('whitelist', ['group_tenant'], 'group', 'tenant#orders', SENDER_ID, False),
        ('blacklist', ['group_tenant'], 'group', 'tenant#orders', SENDER_ID, True),
        ('whitelist', ['group_tenant#orders'], 'group', 'tenant#orders', SENDER_ID, True),
        ('whitelist', ['*_tenant'], 'group', 'tenant#orders', SENDER_ID, False),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', f'{GROUP_ID}#', SENDER_ID, False),
        ('whitelist', [f'group_{GROUP_ID}#'], 'group', f'{GROUP_ID}#', SENDER_ID, True),
        ('whitelist', ['group_42'], 'group', f'#{THREAD_ID}', SENDER_ID, False),
        ('whitelist', [f'group_#{THREAD_ID}'], 'group', f'#{THREAD_ID}', SENDER_ID, True),
        ('whitelist', ['group_a'], 'group', 'a#b#c', SENDER_ID, False),
        ('whitelist', ['group_a#b#c'], 'group', 'a#b#c', SENDER_ID, True),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', f'{GROUP_ID}#1#2', SENDER_ID, False),
        ('whitelist', [f'group_{GROUP_ID}#1#2'], 'group', f'{GROUP_ID}#1#2', SENDER_ID, True),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', f'{GROUP_ID}#0', SENDER_ID, False),
        ('whitelist', [f'group_{GROUP_ID}'], 'group', f'{GROUP_ID}#-1', SENDER_ID, False),
    ],
)
def test_topic_session_access_rules(mode, entries, launcher_type, launcher_id, sender_id, allowed):
    verdict = _runtime(mode, entries).check_access(launcher_type, launcher_id, sender_id)

    assert verdict.allowed is allowed
    if not allowed:
        assert verdict.console_notice == f'Ignore message according to access control: {launcher_type}_{launcher_id}'
    else:
        assert verdict.console_notice == ''


@pytest.mark.parametrize(
    ('launcher_id', 'base_id'),
    [
        (TOPIC_ID, GROUP_ID),
        (f'{PERSON_ID}#{THREAD_ID}', PERSON_ID),
        (GROUP_ID, None),
        (f'#{THREAD_ID}', None),
        (f'{GROUP_ID}#', None),
        ('a#b#c', None),
        (f'{GROUP_ID}#1#2', None),
        ('tenant#orders', None),
        (f'{GROUP_ID}#0', None),
    ],
)
def test_session_id_parent_expansion(launcher_id, base_id):
    full_id, expanded = MessagePolicyRuntime._session_ids(launcher_id)

    assert full_id == str(launcher_id)
    assert expanded == base_id
