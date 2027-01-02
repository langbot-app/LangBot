"""One ordered media list drives model contents, attachments and reads by ref."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction

from langbot.pkg.agent.runner import input_media
from langbot.pkg.agent.runner.run_context import run_context

IMAGE_URL = 'https://wework.qpic.cn/image.jpg'
IMAGE_BASE64 = 'data:image/jpeg;base64,/9j/AAAA'
REPORT_BASE64 = base64.b64encode(b'%PDF report').decode()


def _chain(*components):
    return platform_message.MessageChain(list(components))


def _texts(contents):
    return [(item.type, item.text) for item in contents]


@pytest.mark.parametrize(
    'include_other_text, expected', [(True, 'Please review: [Chat history]'), (False, 'Please review: ')]
)
def test_empty_forward_preserves_placeholder_when_other_text_enabled(include_other_text, expected):
    chain = _chain(platform_message.Plain(text='Please review: '), platform_message.Forward(node_list=[]))
    rendered = input_media.render_input(chain, include_quotes=True, include_other_text=include_other_text)

    assert rendered.text == expected
    assert rendered.plain_text == expected
    assert rendered.media == []
    if include_other_text:
        from langbot.pkg.platform.botmgr import RuntimeBot

        assert RuntimeBot._build_agent_input(SimpleNamespace(message_chain=chain)).text == expected


def test_forwarded_messages_keep_speakers_order_and_attachment_refs():
    forwarded = platform_message.Forward(
        node_list=[
            platform_message.ForwardMessageNode(
                sender_name='Alice',
                message_chain=_chain(
                    platform_message.Plain(text='Approve PO-2608'),
                    platform_message.Image(url=IMAGE_URL),
                ),
            ),
            platform_message.ForwardMessageNode(
                sender_id='manager-2',
                message_chain=_chain(
                    platform_message.Plain(text='Approved'),
                    platform_message.File(name='order.pdf', base64=REPORT_BASE64),
                ),
            ),
        ]
    )
    rendered = input_media.render_input(_chain(forwarded), include_quotes=False)
    assert rendered.text == (
        '[forwarded message from Alice]\nApprove PO-2608[attachment att-1: image]\n[/forwarded message]'
        '[forwarded message from manager-2]\nApproved[attachment att-2: file order.pdf]\n[/forwarded message]'
    )
    assert [item.ref for item in rendered.media] == ['att-1', 'att-2']
    assert 'Approve PO-2608' in rendered.plain_text
    assert 'Approved' in rendered.plain_text
    from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter
    from langbot.pkg.platform.botmgr import RuntimeBot

    chain = _chain(forwarded)
    pipeline_input = QueryEntryAdapter._build_input(SimpleNamespace(user_message=None, message_chain=chain))
    event_input = RuntimeBot._build_agent_input(SimpleNamespace(message_chain=chain))
    assert pipeline_input.text == rendered.text
    assert event_input.text == rendered.text
    assert [item.ref for item in pipeline_input.attachments] == ['att-1', 'att-2']
    assert [item.ref for item in event_input.attachments] == ['att-1', 'att-2']


def test_forward_in_quote_obeys_quote_setting():
    forwarded = platform_message.Forward(
        node_list=[
            platform_message.ForwardMessageNode(
                sender_name='Alice',
                message_chain=_chain(platform_message.Plain(text='forwarded')),
            )
        ]
    )
    quote = platform_message.Quote(origin=_chain(forwarded))
    assert 'forwarded' not in input_media.render_input(_chain(quote), include_quotes=False).text
    rendered = input_media.render_input(_chain(quote), include_quotes=True)
    assert 'forwarded' in rendered.text
    assert rendered.plain_text == ''


def test_markers_place_each_media_and_attachments_are_metadata_only():
    rendered = input_media.render_input(
        _chain(
            platform_message.Plain(text='compare '),
            platform_message.Image(url=IMAGE_URL, base64=IMAGE_BASE64),
            platform_message.Plain(text=' with '),
            platform_message.File(name='report.pdf', base64=REPORT_BASE64, size=11),
        ),
        include_quotes=True,
    )

    assert rendered.text == 'compare [attachment att-1: image] with [attachment att-2: file report.pdf]'
    assert [item.type for item in rendered.contents] == ['text', 'text', 'text', 'text']
    assert rendered.plain_text == 'compare [Image] with '
    assert rendered.attachments() == [
        {
            'ref': 'att-1',
            'type': 'image',
            'source': 'message',
            'name': None,
            'mime_type': 'image/jpeg',
            'size': None,
            'id': None,
            'url': IMAGE_URL,
        },
        {
            'ref': 'att-2',
            'type': 'file',
            'source': 'message',
            'name': 'report.pdf',
            'mime_type': 'application/pdf',
            'size': 11,
            'id': None,
            'url': None,
        },
    ]


def test_quoted_media_are_wrapped_and_marked_as_quote():
    quote = platform_message.Quote(
        sender_id='alice',
        origin=_chain(platform_message.Plain(text='see this'), platform_message.Image(url=IMAGE_URL)),
    )
    chain = _chain(quote, platform_message.Plain(text='what is it?'))

    rendered = input_media.render_input(chain, include_quotes=True)

    assert rendered.text == (
        '[quoted message from alice]\nsee this[attachment att-1: image]\n[/quoted message]what is it?'
    )
    assert [item.origin for item in rendered.media] == ['quote']
    assert rendered.attachments()[0]['source'] == 'quote'
    # Quoted text stays out of the pipeline's plain user_message_text variable.
    assert rendered.plain_text == 'what is it?'
    assert input_media.render_input(chain, include_quotes=False).media == []


def test_empty_quote_and_text_only_models_render_without_payloads():
    rendered = input_media.render_input(
        _chain(
            platform_message.Quote(origin=_chain()),
            platform_message.Image(url=IMAGE_URL, base64=IMAGE_BASE64),
        ),
        include_quotes=True,
    )

    assert _texts(rendered.contents) == [('text', '[attachment att-1: image]')]
    assert rendered.plain_text == '[Image]'
    assert [item.ref for item in rendered.media] == ['att-1']


def test_event_first_input_hands_payloads_to_the_run_registry_only():
    from langbot.pkg.platform.botmgr import RuntimeBot

    event = SimpleNamespace(
        message_chain=_chain(
            platform_message.Plain(text='look'),
            platform_message.Image(base64=IMAGE_BASE64),
        )
    )
    agent_input = RuntimeBot._build_agent_input(event)

    assert agent_input.text == 'look[attachment att-1: image]'
    assert agent_input.attachments[0].content == IMAGE_BASE64
    assert all(item.type == 'text' for item in agent_input.contents)

    # Event runs execute against a text-only chain; the envelope payload is registered by ref.
    query = SimpleNamespace(message_chain=_chain(platform_message.Plain(text=agent_input.text)))
    run_context(query).inputs.prepare(query, agent_input)

    assert agent_input.attachments[0].ref == 'att-1'
    assert agent_input.attachments[0].content is None
    assert run_context(query).inputs.files(query)['att-1'].base64 == IMAGE_BASE64


@pytest.mark.asyncio
async def test_id_only_media_resolve_through_the_adapter_file_url(monkeypatch):
    downloads = []

    async def download(url, max_bytes, emit):
        downloads.append(url)
        await emit(b'file')
        return 'application/pdf'

    monkeypatch.setattr(input_media, '_download', download)
    adapter = SimpleNamespace(get_file_url=AsyncMock(return_value='https://files.example/media-1'))

    resolved = await input_media.read_component_bytes(platform_message.File(id='media-1'), adapter=adapter)

    assert resolved == (b'file', 'application/pdf')
    adapter.get_file_url.assert_awaited_once_with('media-1')
    assert downloads == ['https://files.example/media-1']
    assert await input_media.read_component_bytes(platform_message.File(id='media-1')) is None


class _Handler:
    def __init__(self):
        self.actions = {}
        self.ap = SimpleNamespace(logger=SimpleNamespace(debug=lambda *args, **kwargs: None))

    def action(self, name):
        def register(func):
            self.actions[name] = func
            return func

        return register

    async def _require_plugin_action_context(self):
        return SimpleNamespace(), None


@pytest.fixture
def read_action(monkeypatch):
    from langbot.pkg.plugin import input_attachment_actions

    query = SimpleNamespace(
        message_chain=_chain(
            platform_message.File(name='report.pdf', base64=REPORT_BASE64),
            platform_message.Image(url='https://example.invalid/i.png'),
        )
    )
    authorized = AsyncMock(return_value=({'run_id': 'run-1'}, None))
    monkeypatch.setattr(input_attachment_actions, '_validate_agent_run_session', authorized)
    monkeypatch.setattr(input_attachment_actions, '_resolve_action_query', lambda *args: query)
    h = _Handler()
    input_attachment_actions.register(h)
    yield h.actions[PluginToRuntimeAction.READ_INPUT_ATTACHMENT], query, authorized
    run_context(query).inputs.close()


@pytest.mark.asyncio
async def test_read_action_returns_bytes_of_the_runs_own_media(read_action):
    action, query, authorized = read_action

    response = await action({'run_id': 'run-1', 'ref': 'att-1', 'caller_plugin_identity': 'p'})

    assert response.code == 0
    assert response.data == {
        'ref': 'att-1',
        'name': 'report.pdf',
        'mime_type': 'application/octet-stream',
        'size': len(b'%PDF report'),
        'content': REPORT_BASE64,
    }
    assert authorized.await_args.kwargs['api_capability'] == 'input_attachments'
    assert run_context(query).inputs.read_bytes == len(b'%PDF report')

    unknown = await action({'run_id': 'run-1', 'ref': 'att-9'})
    assert unknown.code != 0 and 'Unknown input attachment' in unknown.message


@pytest.mark.asyncio
async def test_read_action_enforces_the_run_budget(read_action):
    action, query, _ = read_action
    run_context(query).inputs.read_bytes = input_media.MAX_RUN_READ_BYTES

    response = await action({'run_id': 'run-1', 'ref': 'att-1'})

    assert response.code != 0 and 'budget' in response.message


def test_steering_items_do_not_expose_refs_of_another_input():
    from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator

    event = SimpleNamespace(
        event_id='e',
        event_type='message.received',
        event_time=None,
        source='platform',
        source_event_type='message.received',
        raw_ref=None,
        data={},
        conversation_id='c',
        thread_id=None,
        bot_id='b',
        workspace_id='w',
        actor=None,
        subject=None,
        input=AgentInput(text='x', attachments=[InputAttachment(ref='att-1', type='image', url=IMAGE_URL)]),
    )

    item = AgentRunOrchestrator._build_steering_item(object(), event, 'run', 'runner')

    assert item['input']['attachments'][0]['ref'] is None
    assert item['input']['attachments'][0]['url'] == IMAGE_URL


def test_artifact_markers_preserve_order_and_metadata_without_inline_content():
    agent_input = AgentInput(text='compare')
    input_media.append_artifacts(
        agent_input,
        [
            {'id': 'img', 'mime_type': 'image/png', 'name': 'first.png', 'size': 7},
            {'id': 'doc', 'mime_type': 'text/plain', 'name': 'second.txt', 'size': 11},
        ],
    )
    assert _texts(agent_input.contents) == [
        ('text', '[attachment img: image first.png]'),
        ('text', '[attachment doc: file second.txt]'),
    ]
    assert [(a.ref, a.type, a.size) for a in agent_input.attachments] == [('img', 'image', 7), ('doc', 'file', 11)]
    assert all(a.source == 'artifact' and not (a.url or a.path or a.content) for a in agent_input.attachments)


@pytest.mark.parametrize('include_quotes', [False, True])
def test_query_fallback_uses_the_admitted_quote_policy(include_quotes):
    from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter

    query = SimpleNamespace(
        pipeline_config={'trigger': {'misc': {'combine-quote-message': include_quotes}}},
        message_chain=_chain(
            platform_message.Quote(
                origin=_chain(
                    platform_message.Plain(text='quoted text'),
                    platform_message.File(name='old.pdf', base64=REPORT_BASE64),
                )
            ),
            platform_message.File(name='current.pdf', base64=REPORT_BASE64),
        ),
    )
    result = QueryEntryAdapter._build_input(query)
    assert ('quoted text' in result.to_text()) == include_quotes
    names = ['old.pdf', 'current.pdf'] if include_quotes else ['current.pdf']
    assert [item.name for item in result.attachments] == names
    assert [item.name for item in input_media.media_by_ref(query).values()] == names


@pytest.mark.parametrize('lookup_first', [False, True])
def test_query_input_survives_steering_and_file_lookup_until_replaced(lookup_first):
    from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter

    query = SimpleNamespace(
        user_message=None,
        message_chain=_chain(platform_message.Plain(text='continue'), platform_message.File(name='report.pdf')),
    )
    if lookup_first:
        assert list(input_media.media_by_ref(query)) == ['att-1']
    first = QueryEntryAdapter._build_input(query)
    assert first.to_text().startswith('continue')
    assert [(a.ref, a.name) for a in first.attachments] == [('att-1', 'report.pdf')]
    query.message_chain = _chain(platform_message.Plain(text='unadmitted'), platform_message.File(name='other.pdf'))
    assert QueryEntryAdapter._build_input(query) == first
    query.user_message = SimpleNamespace(content='rewritten')
    assert QueryEntryAdapter._build_input(query).to_text() == 'rewritten'
    query.user_message = SimpleNamespace(content=[])
    assert not QueryEntryAdapter._build_input(query).to_text()
    query.user_message = None
    assert not QueryEntryAdapter._build_input(query).to_text()
    input_media.remember_media(query, [])
    filtered = QueryEntryAdapter._build_input(query)
    assert not filtered.to_text() and not filtered.contents and not filtered.attachments


def test_empty_prompt_does_not_reopen_an_already_filtered_query():
    from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter

    query = SimpleNamespace(message_chain=_chain(platform_message.File(name='removed.pdf', base64=REPORT_BASE64)))
    input_media.remember_media(query, [])
    result = QueryEntryAdapter._build_input(query)
    assert not result.attachments and not result.contents
    assert not input_media.media_by_ref(query)


@pytest.mark.asyncio
async def test_attachment_action_uses_only_the_query_bound_by_the_host(monkeypatch):
    from langbot.pkg.plugin import input_attachment_actions
    from langbot.pkg.api.context import ExecutionContext

    handler = _Handler()
    ctx = ExecutionContext(instance_uuid='i', workspace_uuid='w', placement_generation=1)
    handler._require_plugin_action_context = AsyncMock(return_value=(ctx, None))
    query = SimpleNamespace(message_chain=_chain(platform_message.File(name='approved.pdf', base64=REPORT_BASE64)))
    handler.ap.query_pool = SimpleNamespace(cached_queries={('w', 'host-selected'): query})
    session = {'run_id': 'live', 'query_id': None}
    monkeypatch.setattr(
        input_attachment_actions, '_validate_agent_run_session', AsyncMock(return_value=(session, None))
    )
    input_attachment_actions.register(handler)
    read = handler.actions[PluginToRuntimeAction.READ_INPUT_ATTACHMENT]
    request = {'run_id': 'live', 'query_id': 'host-selected', 'ref': 'att-1'}
    refused = await read(request)
    assert refused.code != 0 and 'expired' in refused.message
    assert not hasattr(query, '_agent_run_session')
    session['query_id'] = 'host-selected'
    accepted = await read(dict(request, query_id='ignored'))
    assert accepted.code == 0 and accepted.data['content'] == REPORT_BASE64
    run_context(query).inputs.close()
