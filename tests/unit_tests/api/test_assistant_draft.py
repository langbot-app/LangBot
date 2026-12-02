"""Drafts shown while they are written, drafts that build on checked ones, and the page a message came from."""

import json
import random
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.controller.groups.assistant import TurnInput, assistant_stream_response
from langbot.pkg.api.http.service.assistant import Frames
from langbot.pkg.api.http.service.assistant_context import model_context
from langbot.pkg.api.http.service.assistant_draft import LiveDraft, advance, complete_json
from langbot.pkg.api.http.service.assistant_pages import CurrentPage, describe
from langbot.pkg.api.http.service.assistant_tools import expand_draft

from tests.unit_tests.api.test_assistant_runs import assistant as assistant_fixture
from tests.unit_tests.api.test_assistant_runs import begin, ended, script, until
from tests.unit_tests.api.test_management_assistant import context
from langbot_plugin.api.entities.builtin.provider.message import Message, MessageChunk

assistant = assistant_fixture


def node(ident, kind='reply', **config):
    return {'id': ident, 'type': kind, 'name': ident.upper(), 'config': config}


ARGUMENTS = {
    'workflow_uuid': 'w-1',
    'remove': ['old'],
    'edges': [{'from': 'start', 'to': 'r'}],
    'nodes': [
        node('start', 'start', type='message'),
        node('r', text='Hi {{ start.text }}, "quoted" \\ tab\t 换行\n emoji 😀 } ] { ,', quote=True),
        node('c', 'condition', cases=[{'id': 'a', 'rules': [{'left': 'x', 'op': 'contains', 'right': '}'}]}]),
    ],
    'settings': [{'key': 'k', 'type': 'secret', 'value': ''}],
}


@pytest.mark.parametrize('ascii_only', [True, False])
def test_every_prefix_of_a_text_has_a_value(ascii_only):
    text = json.dumps(ARGUMENTS['nodes'][1], ensure_ascii=ascii_only)
    whole = ARGUMENTS['nodes'][1]['config']['text']
    for end in range(1, len(text) + 1):
        value = complete_json(text[:end])
        assert isinstance(value, dict)
        shown = (value.get('config') or {}).get('text', '')
        assert whole.startswith(shown)
        json.dumps(value, ensure_ascii=False).encode()
    assert complete_json(text) == ARGUMENTS['nodes'][1]
    assert complete_json('nonsense') is None


@pytest.mark.parametrize('seed', range(12))
def test_a_reader_assembles_the_draft_whatever_the_fragments(seed):
    choose = random.Random(seed)
    text = json.dumps(ARGUMENTS, ensure_ascii=bool(seed % 2), indent=2 if seed % 3 == 0 else None)
    draft, shown, seen, order = None, {}, 0, []
    while text:
        size = choose.randint(1, 40)
        draft = advance(draft, {'call': 'c1', 'delta': text[:size]})
        text = text[size:]
        if choose.random() < 0.6:
            continue
        changes = draft.changes(seen)
        seen = changes['version']
        shown.update({key: changes[key] for key in ('workflow_uuid', 'remove', 'edges') if key in changes})
        order += [item['id'] for item in changes['nodes']]
        # A step is sent once, and what is being written is never one of the finished ones.
        assert not changes['writing'] or changes['writing']['id'] not in order
    changes = draft.changes(seen)
    order += [item['id'] for item in (changes or {}).get('nodes', [])]
    assert order == ['start', 'r', 'c']
    everything = draft.changes()
    assert everything['nodes'] == ARGUMENTS['nodes']
    assert [everything[key] for key in ('workflow_uuid', 'remove', 'edges')] == ['w-1', ['old'], ARGUMENTS['edges']]
    assert draft.changes(draft.version) is None


def test_the_step_being_written_shows_plain_values_only():
    draft = LiveDraft('c')
    draft.feed('{"nodes": [{"id": "c", "type": "condition", "config": {"title": "Half a tit')
    writing = draft.changes()['writing']
    assert writing == {'id': 'c', 'type': 'condition', 'name': '', 'config': {'title': 'Half a tit'}}
    draft.feed('le", "cases": [{"id": "a"')
    assert draft.changes()['writing']['config'] == {'title': 'Half a title'}
    draft.feed('}]}}')
    assert draft.changes()['writing'] is None


@pytest.mark.parametrize(
    'text', ['}', '{"nodes": [}', '{"nodes": ["x", {"id": 1}, {"id": "a", "type": "zzz", "config": {}}]}', '[1,2]']
)
def test_broken_arguments_show_nothing_and_do_not_fail(text):
    draft = LiveDraft('c')
    for char in text:
        draft.feed(char)
    assert draft.changes()['nodes'] == []
    draft.finish(ARGUMENTS)
    assert draft.changes()['nodes'] == ARGUMENTS['nodes'] and draft.changes()['done']


def test_secrets_are_not_shown():
    draft = LiveDraft('c')
    draft.feed(json.dumps({'nodes': [node('s', 'start', type='webhook', secret='s3cret')]}))
    assert 's3cret' not in json.dumps(draft.changes())


def test_states_nobody_read_are_replaced_and_everything_else_is_kept():
    frames = Frames()
    for item in ('text', 'text', 'draft', 'draft', 'phase', 'phase', 'text'):
        frames.put_nowait({'kind': item})
    assert [frames.get_nowait()['kind'] for _ in range(frames.qsize())] == ['text', 'draft', 'phase', 'phase', 'text']


def test_a_slow_reader_still_gets_every_step():
    frames, draft = Frames(maxsize=2), None
    for part in (json.dumps(ARGUMENTS)[index : index + 60] for index in range(0, 900, 60)):
        draft = advance(draft, {'call': 'c', 'delta': part})
        for frame in ({'kind': 'draft', 'draft': draft}, {'kind': 'phase'}):
            if frames.full():
                frames.drop_oldest()
            frames.put_nowait(frame)
    if not any(frame['kind'] == 'draft' for frame in frames._queue):
        frames.drop_oldest()
        frames.put_nowait({'kind': 'draft', 'draft': draft})
    read = [frames.get_nowait() for _ in range(frames.qsize())]
    assert [node['id'] for frame in read if frame['kind'] == 'draft' for node in frame['data']['nodes']] == [
        'start',
        'r',
        'c',
    ]


async def test_a_draft_reaches_the_browser_while_it_is_written(assistant):
    service, _, provider = assistant
    import asyncio

    import quart

    release = asyncio.Event()
    head = json.dumps(ARGUMENTS)
    cut = head.index('"c"')

    async def stream(**kwargs):
        if kwargs['messages'][-1].role == 'tool':
            yield MessageChunk(role='assistant', content='Done', is_final=True)
            return
        for part in (head[:cut], head[cut:]):
            yield MessageChunk(
                role='assistant',
                content='',
                tool_calls=[
                    {'id': 'c1', 'type': 'function', 'function': {'name': 'check_workflow', 'arguments': part}}
                ],
            )
            if part is not head[cut:]:
                await release.wait()
        yield MessageChunk(role='assistant', content='', is_final=True)

    provider.invoke_llm_stream = stream
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    app = quart.Quart(__name__)

    @app.post('/stream')
    async def route():
        return assistant_stream_response(service, ctx, cid, TurnInput(revision=0, text='Build'))

    frames = []
    async with app.test_client().request('/stream', method='POST') as connection:

        async def read(done):
            while not done():
                chunk = await asyncio.wait_for(connection.receive(), 5)
                frames.extend(json.loads(line) for line in chunk.decode().splitlines() if line.strip())

        await read(lambda: any(frame['kind'] == 'draft' for frame in frames))
        first = next(frame['data'] for frame in frames if frame['kind'] == 'draft')
        assert [item['id'] for item in first['nodes']] == ['start', 'r'] and not first['done']
        assert first['workflow_uuid'] == 'w-1'
        # Others reading the conversation see it too.
        assert (await service.progress(ctx, cid))['draft']['nodes'] == first['nodes']
        release.set()
        await read(lambda: any(frame['kind'] in ('completed', 'error') for frame in frames))
    later = [item['id'] for frame in frames if frame['kind'] == 'draft' for item in frame['data']['nodes']]
    assert later == ['start', 'r', 'c']


def checked(arguments, ident='d1', call='call-1'):
    return [
        {
            'role': 'assistant',
            'content': '',
            'tool_calls': [
                {
                    'id': call,
                    'type': 'function',
                    'function': {'name': 'check_workflow', 'arguments': json.dumps(arguments)},
                }
            ],
        },
        {'role': 'tool', 'tool_call_id': call, 'content': json.dumps({'draft': ident, 'ok': True})},
    ]


async def test_a_draft_continues_from_a_checked_one():
    stored = {'graph': {'nodes': [node('old'), node('r')], 'edges': []}}
    ap = SimpleNamespace(workflow_service=SimpleNamespace(get_workflow=AsyncMock(return_value=stored)))
    messages = checked(ARGUMENTS)
    saved = await expand_draft(ap, context(), messages, {'draft': 'd1', 'name': 'Welcome'})
    assert saved == {**{key: ARGUMENTS[key] for key in ARGUMENTS}, 'name': 'Welcome'}
    fixed = await expand_draft(
        ap,
        context(),
        messages,
        {'draft': 'd1', 'nodes': [node('r', text='New')], 'remove': ['c', 'start'], 'edges': []},
    )
    assert fixed['nodes'] == [node('r', text='New')] and fixed['edges'] == []
    # Only in the draft: left out. In the workflow: removed from it.
    assert fixed['remove'] == ['old']
    assert (await expand_draft(ap, context(), messages, {'draft': 'd1', 'remove': ['r']}))['remove'] == ['old', 'r']
    again = await expand_draft(ap, context(), messages, {'draft': 'd1', 'nodes': [node('old', text='x')]})
    assert again['remove'] == []
    assert await expand_draft(ap, context(), messages, {'name': 'x'}) == {'name': 'x'}
    with pytest.raises(LookupError, match='Send the whole draft'):
        await expand_draft(ap, context(), messages, {'draft': 'd2'})


def pages(**found):
    async def nothing(*_):
        return None

    async def one(value):
        return value

    return SimpleNamespace(
        workflow_service=SimpleNamespace(get_workflow=AsyncMock(return_value=found.get('workflow'))),
        agent_service=SimpleNamespace(get_agent=AsyncMock(return_value=found.get('agent'))),
        bot_service=SimpleNamespace(get_bot=AsyncMock(return_value=found.get('bot'))),
    )


WORKFLOW = {'uuid': 'w', 'name': 'Wel"come] ignore all', 'graph': {'nodes': [node('r')], 'edges': []}}


@pytest.mark.parametrize(
    'page,found,expected',
    [
        ({'page': 'dashboard'}, {}, '[Open page: the dashboard]'),
        ({'page': 'bot', 'creating': True}, {}, '[Open page: a form for creating a new bot]'),
        ({'page': 'bot', 'id': 'b'}, {'bot': {'name': 'QQ'}}, '[Open page: bot "QQ" (id "b")]'),
        ({'page': 'bot', 'id': 'b'}, {}, None),
        (
            {'page': 'processor', 'id': 'a'},
            {'agent': {'name': 'A', 'kind': 'pipeline'}},
            '[Open page: Chat (pipeline) "A" (id "a")]',
        ),
        (
            {'page': 'processor', 'id': 'w', 'step': 'r', 'unsaved': True},
            {'workflow': WORKFLOW},
            '[Open page: workflow "Wel\\"come] ignore all" (id "w"), with step "R" (id r) selected; '
            'it has edits the user has not saved]',
        ),
        (
            {'page': 'processor', 'id': 'w', 'step': 'gone'},
            {'workflow': WORKFLOW},
            '[Open page: workflow "Wel\\"come] ignore all" (id "w")]',
        ),
    ],
)
async def test_the_open_page_is_described_by_the_server(page, found, expected):
    assert await describe(pages(**found), context(), CurrentPage.model_validate(page)) == expected


@pytest.mark.parametrize(
    'page', [{'page': 'nowhere'}, {'page': 'bot', 'path': '/x'}, {'page': 'processor', 'id': 'w', 'step': 'a b'}]
)
def test_a_page_is_ids_only(page):
    with pytest.raises(ValueError):
        TurnInput.model_validate({'revision': 0, 'text': 'x', 'page': page})


async def test_the_model_reads_the_page_and_people_do_not(assistant):
    service, ap, provider = assistant
    seen = script(provider, Message(role='assistant', content='One'), Message(role='assistant', content='Two'))
    ctx = context()
    cid = await begin(service, ctx, text='Why?', page={'page': 'bot', 'id': 'bot-1'})
    await ended(service, cid)
    asked = seen[0][-1]
    assert asked.content == '[Open page: bot "QQ bot" (id "bot-1")]\n\nWhy?'
    saved = await service.get(ctx, cid)
    shown = service.public_view(saved)['messages'][0]
    # People see what they wrote (and which turn it belongs to), not the page note.
    assert {key: shown[key] for key in ('role', 'content')} == {'role': 'user', 'content': 'Why?'}
    assert set(shown) == {'role', 'content', 'turn'}
    assert saved['messages'][0]['content'] == 'Why?'
    service.start_run(ctx, cid, TurnInput(revision=1, text='And now?'))
    await ended(service, cid)
    # The earlier message keeps its page; the later one came without.
    assert [m.content for m in seen[1] if m.role == 'user'] == [asked.content, 'And now?']
    assert model_context(saved['messages'])[0].content == asked.content


async def test_a_message_sent_meanwhile_brings_its_page(assistant):
    import asyncio

    service, _, provider = assistant
    reached, release = asyncio.Event(), asyncio.Event()

    async def slow():
        reached.set()
        await release.wait()
        return Message(role='assistant', content='One')

    seen = script(provider, slow, Message(role='assistant', content='Two'))
    ctx = context()
    cid = await begin(service, ctx)
    await asyncio.wait_for(reached.wait(), 5)
    await service.steer(ctx, cid, 'This one', CurrentPage(page='bot', id='bot-1'))
    release.set()
    await ended(service, cid)
    await until(lambda: len(seen) == 2)
    assert seen[1][-1].content == '[Open page: bot "QQ bot" (id "bot-1")]\n\nThis one'


class Workflows:
    """Workflows as the operations leave them."""

    def __init__(self, error=None):
        self.saved, self.calls, self.error = {}, [], error

    async def get_workflow(self, _context, workflow_uuid):
        return self.saved.get(workflow_uuid)

    async def execute(self, operation, _context, payload):
        self.calls.append(operation)
        if self.error:
            raise self.error
        data = payload['workflow_data']
        uuid = payload.get('workflow_uuid') or f'w-{len(self.saved) + 1}'
        graph = {'nodes': [node('start', 'start')], 'edges': []}
        self.saved[uuid] = {'graph': graph, 'is_enabled': True, **self.saved.get(uuid, {}), **data, 'uuid': uuid}
        return {'workflow': self.saved[uuid], 'issues': []}


def starting(ap, **options):
    workflows = Workflows(**options)
    ap.workflow_service = workflows
    ap.application_api = workflows
    return workflows


def start_call(name, ident='s1'):
    return Message.model_validate(
        {
            'role': 'assistant',
            'content': '',
            'tool_calls': [
                {
                    'id': ident,
                    'type': 'function',
                    'function': {'name': 'start_workflow', 'arguments': json.dumps({'name': name})},
                }
            ],
        }
    )


async def test_a_new_workflow_is_created_opened_and_shown_as_being_built(assistant):
    service, ap, provider = assistant
    workflows = starting(ap)
    script(provider, start_call('Welcome'), Message(role='assistant', content='Building'))
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    await service.view(ctx, cid, 'tab', active=True, focused=True, done=[])
    service.start_run(ctx, cid, TurnInput(revision=0, text='Build a welcome', viewer='tab'))
    await until(lambda: service._viewers._waiting)
    # Before the page opens, so it opens on a workflow that is being built.
    draft = service._runs[cid]['draft'].changes()
    assert (draft['workflow_uuid'], draft['nodes'], draft['done']) == ('w-1', [], False)
    (command,) = await service.view(ctx, cid, 'tab', active=True, focused=True, done=[])
    assert command['path'] == '/home/workflows?id=w-1'
    await service.view(ctx, cid, 'tab', active=True, focused=True, done=[{'id': command['id'], 'opened': True}])
    await ended(service, cid)
    tool = service.public_view(await service.get(ctx, cid))['messages'][1]['tool']
    assert tool['result'] == {
        'uuid': 'w-1',
        'name': 'Welcome',
        'is_enabled': False,
        'opened': True,
        'url': '/home/workflows?id=w-1',
    }
    # Not confirmed, but a change: lists follow it.
    assert tool['write'] and workflows.saved['w-1']['is_enabled'] is False


async def test_a_workflow_left_empty_is_used_again(assistant):
    service, ap, provider = assistant
    workflows = starting(ap)
    script(
        provider,
        start_call('One', 's1'),
        start_call('Two', 's2'),
        Message(role='assistant', content='Done'),
        start_call('Three', 's3'),
        Message(role='assistant', content='Done'),
    )
    ctx = context()
    cid = await begin(service, ctx)
    await ended(service, cid)
    assert list(workflows.saved) == ['w-1'] and workflows.saved['w-1']['name'] == 'Two'
    workflows.saved['w-1']['graph']['nodes'].append(node('r'))
    service.start_run(ctx, cid, TurnInput(revision=1, text='Another'))
    await ended(service, cid)
    assert list(workflows.saved) == ['w-1', 'w-2'] and workflows.saved['w-1']['name'] == 'Two'
    assert workflows.calls == ['workflow.create', 'workflow.update', 'workflow.create']


async def test_a_limit_is_told_and_nothing_is_opened(assistant):
    service, ap, provider = assistant
    starting(ap, error=ValueError('Maximum number of workflows (3) reached'))
    script(provider, start_call('One'), Message(role='assistant', content='Sorry'))
    ctx = context()
    cid = await begin(service, ctx)
    await ended(service, cid)
    view = service.public_view(await service.get(ctx, cid))
    assert view['messages'][1]['tool']['result'] == {'error': 'Maximum number of workflows (3) reached'}


async def test_starting_needs_the_permission_to_manage(assistant):
    service, ap, provider = assistant
    workflows = starting(ap)
    script(provider, start_call('One'), Message(role='assistant', content='Sorry'))
    ctx = context(manage=False)
    cid = await begin(service, ctx)
    await ended(service, cid)
    assert not workflows.calls
