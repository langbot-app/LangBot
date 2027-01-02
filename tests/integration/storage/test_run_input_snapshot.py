"""Registered Runner input actions with a mutable platform source and real Artifact storage."""

import asyncio
import base64
from collections import Counter
import json
import uuid

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain

from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.agent.runner import input_media, input_spool
from tests.integration.storage.test_artifact_run_inputs import _run_context
from tests.integration.storage.test_input_artifact_actions import (
    _count,
    artifact_replicas,  # noqa: F401
    input_actions,  # noqa: F401
    persistence_case,  # noqa: F401
    replicas,  # noqa: F401
)
from tests.utils.artifact_store import seed_run

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_BODY = b'First platform version'


class _Source:
    def __init__(self):
        self.files = {'first': _BODY, 'second': b'Different file'}
        self.attempts = Counter()
        self.completed = Counter()
        self.fail = False

    async def open_file_stream(self, key):
        self.attempts[key] += 1
        if key not in self.files:
            raise FileNotFoundError('Expired')
        payload = self.files[key]
        yield payload[:3]
        await asyncio.sleep(0)
        if self.fail:
            raise OSError('Stream interrupted')
        yield payload[3:]
        self.completed[key] += 1


@pytest.fixture
async def actions(input_actions):  # noqa: F811
    x = input_actions
    x.query.adapter = _Source()
    x.query.message_chain = MessageChain([File(id=key, name='same.txt') for key in x.query.adapter.files])
    try:
        yield x
    finally:
        run_context(x.query).inputs.close()
        await x.registry.unregister(x.run_id)


async def _read(x, kind, *, offset=0, length=4, ref='att-1'):
    args = {**x.arguments, 'ref': ref}
    if kind == 'render':
        result = await x.render(args)
        assert result.code == 0, result.message
        return json.loads(result.data['contents'][0]['text'])['text'].encode()
    if kind == 'chunk':
        args.update(offset=offset, length=length)
    result = await x.raw(args)
    assert result.code == 0, result.message
    if kind == 'chunk':
        assert result.data['offset'] == offset
    return base64.b64decode(result.data['content'], validate=True)


@pytest.mark.parametrize('first', ['whole', 'chunk', 'render'])
async def test_all_consumers_see_first_complete_version(actions, first):
    x = actions
    source = x.query.adapter
    assert await _read(x, first) == (_BODY[:4] if first == 'chunk' else _BODY)
    assert await _count(x.case) == int(first == 'render')
    source.files['first'] = b'A replacement version'
    assert await _read(x, 'render') == _BODY
    del source.files['first']
    assert await _read(x, 'whole') == _BODY
    assert await _read(x, 'chunk', offset=6) == _BODY[6:10]
    assert await _read(x, 'render') == _BODY
    assert source.attempts == source.completed == {'first': 1}
    assert await _count(x.case) == 1


async def test_parallel_readers_share_one_source_and_one_materialization(actions):
    x = actions
    values = await asyncio.gather(
        _read(x, 'chunk', offset=5),
        _read(x, 'whole'),
        _read(x, 'render'),
        _read(x, 'render'),
        _read(x, 'chunk', offset=1, length=8),
    )
    assert values == [_BODY[5:9], _BODY, _BODY, _BODY, _BODY[1:9]]
    assert x.query.adapter.attempts == x.query.adapter.completed == {'first': 1}
    assert await _count(x.case) == 1


async def test_partial_failure_is_retryable_and_same_names_do_not_collide(actions):
    x = actions
    source = x.query.adapter
    source.fail = True
    assert (await x.raw({**x.arguments, 'offset': 0})).code != 0
    assert not source.completed and await _count(x.case) == 0
    source.fail = False
    source.files['first'] = b'Retry payload'
    assert await _read(x, 'whole') == b'Retry payload'
    assert await _read(x, 'chunk') == b'Retr'
    assert await _read(x, 'render', ref='att-2') == b'Different file'
    assert await _read(x, 'whole', ref='att-2') == b'Different file'
    assert source.attempts == {'first': 2, 'second': 1}
    assert source.completed == {'first': 1, 'second': 1}


async def test_snapshot_does_not_share_whole_and_chunk_read_allowances(actions, monkeypatch):
    x = actions
    monkeypatch.setattr(input_media, 'MAX_RUN_READ_BYTES', len(_BODY))
    monkeypatch.setattr(input_spool, 'MAX_RUN_CHUNK_BYTES', 5)
    assert await _read(x, 'chunk') == _BODY[:4]
    assert await _read(x, 'whole') == _BODY
    assert (await x.raw(x.arguments)).code != 0
    assert (await x.raw({**x.arguments, 'offset': 4, 'length': 2})).code != 0
    assert await _read(x, 'chunk', offset=4, length=1) == _BODY[4:5]
    assert x.query.adapter.attempts == {'first': 1}
    assert await _count(x.case) == 0


async def test_cached_bytes_still_require_the_original_session_and_plugin(actions):
    x = actions
    assert await _read(x, 'whole') == _BODY
    assert (await x.raw({**x.arguments, 'caller_plugin_identity': 'unrelated/plugin'})).code != 0
    other = str(uuid.uuid4())
    await x.register(other)
    try:
        # The registry fixture deliberately associates the same Query with another run.
        refused = await x.raw({**x.arguments, 'run_id': other, 'offset': 0})
        assert refused.code != 0
    finally:
        await x.registry.unregister(other)
    assert x.query.adapter.attempts == {'first': 1}


async def test_bound_asset_rechecks_authorization_without_platform_fallback(actions, monkeypatch):
    x = actions
    context = _run_context(x.case, x.run_id)
    app = x.case.a.app
    await seed_run(app, context, x.run_id)
    asset = await app.artifact_service.create(x.case.context, 'same.txt', _BODY, 'text/plain')
    ref = asset['id']
    await app.artifact_service.bind_run_inputs(x.case.context, context, [ref])
    run_context(x.query).inputs.grant = InputGrant(x.case.context, frozenset({ref}))
    request = {**x.arguments, 'ref': ref, 'offset': 0, 'length': 1}
    cached = []
    original = app.artifact_service.read_bound_run_inputs

    async def read(*args, **kwargs):
        cached.append(kwargs['cached'].get(ref))
        return await original(*args, **kwargs)

    monkeypatch.setattr(app.artifact_service, 'read_bound_run_inputs', read)
    # Bound uploads are returned as a single complete chunk, unlike platform streams.
    assert await _read(x, 'chunk', ref=ref, length=1) == _BODY
    assert await _read(x, 'render', ref=ref) == _BODY
    assert cached == [None, _BODY]
    assert (await x.raw({**request, 'offset': 1})).code != 0
    await app.artifact_service.release_run_inputs(context)
    with pytest.raises(FileNotFoundError):
        await x.raw(request)
    assert await _count(x.case) == 1
    assert not x.query.adapter.attempts
