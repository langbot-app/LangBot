"""Matrix @-mention detection for Element pills, m.mentions and plain MXIDs (LANG-881).

``pkg/platform/sources/`` is frozen; Rock approved this one fix there.
"""

import nio
import pytest

from langbot.pkg.platform.sources.matrix import MatrixMessageConverter
import langbot_plugin.api.entities.builtin.platform.message as pm

BOT = '@helper:example.org'


def message(body, **content):
    return nio.RoomMessageText.from_dict(
        {
            'type': 'm.room.message',
            'event_id': '$1',
            'sender': '@mia:example.org',
            'origin_server_ts': 1,
            'content': {'msgtype': 'm.text', 'body': body, **content},
        }
    )


def summary(chain):
    return [(type(item).__name__, item.target if isinstance(item, pm.At) else item.text) for item in chain]


@pytest.mark.parametrize(
    ('event', 'expected'),
    [
        (
            message(
                'Maker Club Helper: /signup Mia',
                format='org.matrix.custom.html',
                formatted_body='<a href="https://matrix.to/#/@helper:example.org">Maker Club Helper</a>: /signup Mia',
                **{'m.mentions': {'user_ids': [BOT]}},
            ),
            [('At', BOT), ('Plain', '/signup Mia')],
        ),
        (
            message(
                'Maker Club Helper: hi',
                format='org.matrix.custom.html',
                formatted_body='<a href="https://matrix.to/#/%40helper%3Aexample.org">Maker Club Helper</a>: hi',
            ),
            [('At', BOT), ('Plain', 'hi')],
        ),
        (message('hello there', **{'m.mentions': {'user_ids': [BOT]}}), [('At', BOT), ('Plain', 'hello there')]),
        (message('@helper:example.org hello'), [('At', BOT), ('Plain', 'hello')]),
        (
            message('just chatting', **{'m.mentions': {'user_ids': ['@someone:example.org']}}),
            [('Plain', 'just chatting')],
        ),
    ],
    ids=['element-pill', 'encoded-pill-link', 'm-mentions-only', 'mxid-in-body', 'not-mentioned'],
)
async def test_mentions_become_at_and_the_pill_name_is_removed(event, expected):
    assert summary(await MatrixMessageConverter.target2yiri(event, None, BOT)) == expected
