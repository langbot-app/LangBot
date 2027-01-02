"""Bounded private JSON pages must never become attachments or transferable outputs."""

import asyncio
from contextlib import asynccontextmanager, nullcontext
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langbot.pkg.agent.runner.errors import RunValidationError

from langbot.pkg.agent.runner import output_files, runtime_results
from langbot.pkg.api.context import ExecutionContext
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.storage.artifacts import ArtifactError

pytestmark = pytest.mark.asyncio


class Store:
    def __init__(self):
        self.rows = {}
        self.reads = 0

    async def create_run_output(self, context, name, content, mime):
        key = 'art_' + str(len(self.rows))
        self.rows[context.trigger_principal.run_id, key] = content
        return {
            'id': key,
            'digest': hashlib.sha256(content).hexdigest(),
            'size': len(content),
            'name': name,
            'mime_type': mime,
        }

    async def authorize_run_outputs(self, context, keys):
        for key in keys:
            if (context.trigger_principal.run_id, key) not in self.rows:
                raise FileNotFoundError

    async def read_run_output(self, context, key):
        self.reads += 1
        await self.authorize_run_outputs(context, [key])
        return {'content': self.rows[context.trigger_principal.run_id, key]}


@pytest.fixture
def runtime():
    store = Store()
    ap = SimpleNamespace(
        artifact_service=store, persistence_mgr=SimpleNamespace(tenant_uow=lambda tenant: nullcontext())
    )
    sessions = []
    for run_id in ('first', 'second'):
        query = SimpleNamespace()
        RunContext.start(query, run_id, ExecutionContext('instance', 'workspace', 1))
        auth = {'available_apis': {'run_outputs': True}}
        sessions.append({'execution_query': query, 'run_id': run_id, 'authorization': auth})
    try:
        yield ap, *sessions
    finally:
        for session in sessions:
            run_context(session['execution_query']).release()


async def test_generic_source_expiry_after_commit_prevents_a_late_receipt(runtime):
    ap, session, _ = runtime
    query = session['execution_query']
    active = True

    @asynccontextmanager
    async def expire_during_commit(workspace_uuid):
        nonlocal active
        yield
        active = False

    ap.persistence_mgr.tenant_uow = expire_during_commit
    ap.artifact_service.expire_run_outputs = AsyncMock()
    item = output_files.OutputFile('a.txt', b'a', 'text/plain', 'File', hashlib.sha256(b'a').hexdigest())
    async with output_files.locked_outputs(query, run_id=session['run_id'], create=True) as outputs:
        with pytest.raises(RunValidationError, match='access has ended'):
            await outputs.register_batch(ap, query, [item], source_is_current=lambda: active)
        assert not outputs.exported and not outputs.receipts
    ap.artifact_service.expire_run_outputs.assert_awaited_once_with(output_files.run_artifact_context(query))
    assert run_context(query).box is None


@pytest.mark.parametrize('operation', ['workspace.call', 'tool.call'])
async def test_pages_recover_unicode_and_error_without_exposing_file_handles(runtime, operation, caplog):
    ap, session, other = runtime
    value = {
        'ok': False,
        'result': {'items': ['中文🌍 / "private payload"'] * 1600, 'next_cursor': 'cursor'},
        'error': {'code': 'partial', 'message': 'incomplete'},
    }
    saved = await runtime_results.fit(ap, session, operation, {}, value)
    ref = saved['result_ref']
    assert saved['reason'] == 'saved' and saved['read_with'] == 'result.read'
    assert not saved['ok'] and saved['next_cursor'] == 'cursor' and saved['error'] == value['error']
    assert 'art_0' not in json.dumps(saved) and len(saved['preview'].encode()) <= 1024
    query = session['execution_query']
    outputs = output_files.outputs_for(query)
    assert run_context(query).box is None
    assert not outputs.exported and not outputs.receipts
    with pytest.raises(RunValidationError):
        await output_files.commit_run_files(ap, query, [ref])
    with pytest.raises(RunValidationError):
        await output_files.exported_message(ap, query, [ref])
    await runtime_results.fit(ap, other, operation, {}, value)
    with pytest.raises(FileNotFoundError):
        await runtime_results.read(ap, other, {'result_ref': ref})
    with pytest.raises(FileNotFoundError):
        await runtime_results.read(ap, session, {'result_ref': 'art_0'})
    text = ''
    while True:
        page = await runtime_results.read(ap, session, {'result_ref': ref, 'offset': len(text), 'limit': 300})
        assert 0 < len(page['text']) <= 300
        text += page['text']
        if page['next_offset'] is None:
            break
        assert page['next_offset'] == len(text)
    assert json.loads(text) == value
    assert outputs.result_cache is None and ap.artifact_service.reads == 1
    assert 'private payload' not in caplog.text


async def test_cache_checks_current_lease_and_shared_read_quota(runtime):
    ap, session, _ = runtime
    saved = await runtime_results.fit(ap, session, 'tool.call', {}, {'result': 'private' * 10000})
    request = {'result_ref': saved['result_ref']}
    await runtime_results.read(ap, session, request)
    outputs = output_files.outputs_for(session['execution_query'])
    assert 'private' not in repr(outputs)
    ap.artifact_service.authorize_run_outputs = AsyncMock(
        side_effect=ArtifactError('artifact_run_not_active', 'revoked', 403)
    )
    with pytest.raises(ArtifactError, match='revoked'):
        await runtime_results.read(ap, session, request)
    outputs.read_content_bytes = output_files.MAX_RUN_OUTPUT_BYTES
    with pytest.raises(RunValidationError, match='budget'):
        await runtime_results.read(ap, session, request)
    session['authorization']['available_apis']['run_outputs'] = False
    with pytest.raises(PermissionError):
        await runtime_results.read(ap, session, request)


async def test_small_and_unsavable_results(runtime, monkeypatch, caplog):
    ap, session, _ = runtime
    small = {'result': {'text': 'small'}}
    assert await runtime_results.fit(ap, session, 'tool.call', {}, small) is small
    large = {'result': 'x' * (runtime_results.INLINE_BYTES + 1)}

    async def check(reason):
        response = await runtime_results.fit(ap, session, 'tool.call', {}, large)
        assert response['reason'] == reason and 'result_ref' not in response
        assert len(json.dumps(response)) < runtime_results.INLINE_BYTES

    with monkeypatch.context() as patch:
        patch.setitem(session['authorization']['available_apis'], 'run_outputs', False)
        await check('authorization_required')
    with monkeypatch.context() as patch:
        patch.setattr(runtime_results, 'MAX_ARTIFACT_BYTES', runtime_results.INLINE_BYTES)
        await check('artifact_size_limit')
    assert not ap.artifact_service.rows
    ap.artifact_service.create_run_output = AsyncMock(side_effect=RuntimeError('sensitive failure'))
    await check('artifact_unavailable_or_denied')
    assert 'sensitive failure' not in caplog.text
    ap.artifact_service.create_run_output.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await runtime_results.fit(ap, session, 'tool.call', {}, large)


async def test_result_shares_registration_quota_and_rejects_bad_ranges_before_read(runtime, monkeypatch):
    ap, session, _ = runtime
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_FILES', 1)
    large = {'result': 'x' * (runtime_results.INLINE_BYTES + 1)}
    saved = await runtime_results.fit(ap, session, 'tool.call', {}, large)
    with pytest.raises(RunValidationError, match='limit'):
        await output_files.register_output_bytes(
            ap, session['execution_query'], 'first', 'report.txt', b'data', 'text/plain', 'upload'
        )
    same = await asyncio.gather(*(runtime_results.fit(ap, session, 'tool.call', {}, large) for _ in range(4)))
    assert all(item['result_ref'] == saved['result_ref'] for item in same)
    assert len(ap.artifact_service.rows) == 1
    more = await runtime_results.fit(ap, session, 'tool.call', {}, {'result': large['result'] + 'y'})
    assert more['reason'] == 'run_output_limit_or_closed' and 'result_ref' not in more
    for field in ({'offset': -1}, {'limit': 0}, {'limit': 16385}, {'limit': True}, {'run_id': 'other'}):
        with pytest.raises(ValueError):
            await runtime_results.read(ap, session, {'result_ref': saved['result_ref'], **field})
    assert ap.artifact_service.reads == 0
    run_context(session['execution_query']).close()
    with pytest.raises(RunValidationError):
        await runtime_results.read(ap, session, {'result_ref': saved['result_ref']})
