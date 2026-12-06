"""The bot operation docs must keep naming every route filter field and operator (LANG-881)."""

import pytest

from langbot.pkg.api.application.operation_docs import OPERATION_DOCS, ROUTE_FILTER_GUIDE
from langbot.pkg.platform.botmgr import ROUTE_FILTER_OPERATORS, ROUTE_VIRTUAL_FIELDS, RuntimeBot


@pytest.mark.parametrize('operation', ['bot.create', 'bot.update', 'bot.routes.preview'])
def test_bot_write_and_preview_docs_carry_the_route_filter_guide(operation):
    assert ROUTE_FILTER_GUIDE in OPERATION_DOCS[operation].description


def test_guide_covers_every_virtual_field_and_operator():
    for name in (*ROUTE_VIRTUAL_FIELDS, *ROUTE_FILTER_OPERATORS):
        assert name in ROUTE_FILTER_GUIDE, name
    assert 'group_bypass_respond_rules' in ROUTE_FILTER_GUIDE


def test_virtual_fields_are_what_augmentation_produces():
    data = RuntimeBot._augment_event_data(
        {'message_chain': [{'type': 'Plain', 'text': 'hi'}], 'group': None}, bot_account_id='bot'
    )
    assert set(ROUTE_VIRTUAL_FIELDS) <= set(data)
    assert set(ROUTE_VIRTUAL_FIELDS) <= set(RuntimeBot.route_filter_fields('message.received'))


def test_guide_names_only_real_message_fields():
    fields = set(RuntimeBot.route_filter_fields('message.received'))
    for name in ('chat_id', 'sender', 'group', 'message_chain'):
        assert name in fields and name in ROUTE_FILTER_GUIDE
    assert RuntimeBot.unknown_filter_fields({'event_pattern': 'message.received', 'filters': [{'field': 'text'}]}) == [
        'text'
    ]
