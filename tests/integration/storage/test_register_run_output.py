"""Exercise the registered Host action against a real run lease and Artifact store."""
# ruff: noqa: F811

import asyncio
import base64
import datetime as dt
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from langbot_plugin.api.entities.builtin.runner.resources import AgentResources
from langbot_plugin.box.errors import BoxValidationError
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action

from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner import output_files
from langbot.pkg.agent.runner.session_registry import AgentRunSessionRegistry
from langbot.pkg.box.binding import run_context
from langbot.pkg.agent.runner.output_files import exported_message
from langbot.pkg.entity.persistence.agent_run import AgentRun
from langbot.pkg.plugin import agent_run_support, box_actions, input_attachment_actions
from tests.integration.storage.test_artifact_run_outputs import _end_run, _output_rows, _start_run
from tests.integration.storage.test_artifacts import artifact_replicas, persistence_case, replicas  # noqa: F401


pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def invoke_output(artifact_replicas, monkeypatch):
    case = artifact_replicas
    registry = AgentRunSessionRegistry()
    monkeypatch.setattr(agent_run_support, 'get_session_registry', lambda: registry)
    actions = {}

    class Handler:
        ap = case.a.app

        async def _require_plugin_action_context(self):
            return case.a.context, None

        @staticmethod
        def _execution_context(context):
            return context

        @staticmethod
        def action(name):
            def add(function):
                actions[name] = function
                return function

            return add

    box_actions.register(Handler())
    input_attachment_actions.register(Handler())

    async def start(*, granted=True, with_inputs=False):
        context = await _start_run(case)
        run_id = context.trigger_principal.run_id
        query = SimpleNamespace(_execution_context=case.a.context)
        grants = {
            'run_outputs': granted,
            'box': False,
            'input_attachments': with_inputs,
            'input_attachment_chunks': with_inputs,
        }
        await registry.register(
            run_id=run_id,
            runner_id='plugin:test/runner/default',
            query_id=None,
            plugin_identity='test/runner',
            resources=AgentResources().model_dump(mode='json'),
            available_apis=grants,
            execution_query=query,
            workspace_id=case.context.workspace_uuid,
        )

        async def invoke(action=Action.REGISTER_RUN_OUTPUT, **overrides):
            data = {'caller_plugin_identity': 'test/runner', 'run_id': run_id}
            if action == Action.REGISTER_RUN_OUTPUT:
                data.update(filename='output.txt', mime_type='text/plain', content_base64='YWJj', upload_id='one')
            return await actions[action]({**data, **overrides})

        async def call_action(action, data, timeout, **options):
            response = await actions[action]({**data, 'caller_plugin_identity': 'test/runner'})
            assert response.code == 0, response.message
            return response.data

        return SimpleNamespace(query=query, invoke=invoke, context=context, grants=grants, call_action=call_action)

    return case, start


async def test_binary_and_plugin_uploads_share_receipts(invoke_output):
    case, start = invoke_output
    run = await start()

    async def upload(content):
        return await output_files.register_output_bytes(
            case.a.app, run.query, run.context.trigger_principal.run_id, 'output.txt', content, 'text/plain', 'one'
        )

    raw, encoded = await asyncio.gather(upload(b'abc'), run.invoke())
    assert encoded.code == 0 and raw == encoded.data
    with pytest.raises(BoxValidationError, match='different output'):
        await upload(b'different')
    assert len(await _output_rows(case, run.context)) == 1


async def test_run_output_upload_retries_grants_and_expiry(invoke_output):
    case, start = invoke_output
    a, b, denied = await start(), await start(), await start(granted=False)
    assert (await denied.invoke()).code != 0
    assert (await a.invoke(caller_plugin_identity='other/plugin')).code != 0
    assert (await a.invoke(filename='../escape.txt')).code != 0
    assert (await a.invoke(upload_id='')).code != 0
    assert (await a.invoke(content_base64='bad?')).code != 0
    first, retry = await asyncio.gather(a.invoke(), a.invoke())
    assert first.code == 0 and first.data == retry.data
    file = first.data['file']
    assert file['source'] == 'tool_output' and file['lifecycle'] == 'temporary'
    assert file['id'] != file['artifact_id'] and 'path' not in file
    assert len(await _output_rows(case, a.context)) == 1
    for changes in ({'content_base64': 'YQ=='}, {'mime_type': 'text/csv'}, {'filename': 'different.txt'}):
        assert (await a.invoke(**changes)).code != 0
    other = (await b.invoke()).data['file']
    assert other['id'] != file['id']
    assert (await b.invoke(Action.READ_RUN_FILE, file_id=file['id'])).code != 0
    assert (await a.invoke(Action.READ_RUN_FILE, file_id=file['artifact_id'])).code != 0
    read = await a.invoke(Action.READ_RUN_FILE, file_id=file['id'])
    assert read.code == 0 and 'abc' in str(read.data['contents'])
    assert (await a.invoke(Action.COMMIT_RUN_FILES, file_ids=[file['id']])).code != 0
    chain = await exported_message(case.a.app, a.query, [file['id']], consume=True)
    assert chain[0].name == 'output.txt' and base64.b64decode(chain[0].base64) == b'abc'
    with pytest.raises(BoxValidationError, match='already been submitted'):
        await exported_message(case.a.app, a.query, [file['id']])
    async with case.a.app.persistence_mgr.tenant_uow(a.context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(AgentRun)
            .where(
                AgentRun.run_id == a.context.trigger_principal.run_id, AgentRun.workspace_id == a.context.workspace_uuid
            )
            .values(cancel_requested_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
        )
    assert (await a.invoke()).code != 0
    assert (await a.invoke(upload_id='cancelled')).code != 0
    await _end_run(case, a.context)
    assert (await a.invoke()).code != 0
    assert (await a.invoke(upload_id='two')).code != 0


async def test_upload_limits_and_run_finalization(invoke_output, monkeypatch):
    case, start = invoke_output
    run = await start()
    monkeypatch.setattr(output_files, 'MAX_ARTIFACT_BYTES', 2)
    assert (await run.invoke()).code != 0
    monkeypatch.setattr(output_files, 'MAX_ARTIFACT_BYTES', 3)
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_BYTES', 5)
    first = await run.invoke()
    assert first.code == 0
    assert (await run.invoke(upload_id='two')).code != 0
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_FILES', 1)
    assert (await run.invoke(upload_id='two', content_base64='')).code != 0
    assert (await run.invoke()).data == first.data

    late = await start()
    written, resume = asyncio.Event(), asyncio.Event()
    publish = case.a.app.artifact_service.create_run_output

    async def delayed(*args):
        result = await publish(*args)
        written.set()
        await resume.wait()
        return result

    monkeypatch.setattr(case.a.app.artifact_service, 'create_run_output', delayed)
    incoming = asyncio.create_task(late.invoke())
    await asyncio.wait_for(written.wait(), 5)
    run_context(late.query).close()
    resume.set()
    assert (await incoming).code != 0
    assert not run_context(late.query).outputs.exported
    assert (await late.invoke()).code != 0


async def test_cancelled_upload_response_can_retry_without_duplicate_asset(invoke_output, monkeypatch):
    case, start = invoke_output
    run = await start()
    stored, resume = asyncio.Event(), asyncio.Event()
    create = case.a.app.artifact_service.create_run_output

    async def delayed(*args):
        metadata = await create(*args)
        stored.set()
        await resume.wait()
        return metadata

    monkeypatch.setattr(case.a.app.artifact_service, 'create_run_output', delayed)
    upload = asyncio.create_task(run.invoke())
    await asyncio.wait_for(stored.wait(), timeout=5)
    upload.cancel()
    retry = asyncio.create_task(run.invoke())
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await upload
    recovered = await asyncio.wait_for(retry, timeout=5)
    assert recovered.code == 0
    rows = await _output_rows(case, run.context)
    assert [row['id'] for row in rows] == [recovered.data['file']['artifact_id']]


@pytest.mark.parametrize(
    'delivery',
    ['pipeline', 'explicit', 'adapter_lookup', 'source_lookup', 'reply_policy', 'delivery_reuse', 'sent_reuse'],
)
async def test_persisted_cancellation_fences_buffered_output_before_delivery(invoke_output, monkeypatch, delivery):
    from unittest.mock import AsyncMock, Mock
    from langbot.pkg.plugin import handler as handler_module
    from langbot.pkg.storage.artifacts import ArtifactError

    case, start = invoke_output
    run = await start()
    run_id = run.context.trigger_principal.run_id
    file_id = (await run.invoke()).data['file']['id']
    ready, resume = asyncio.Event(), asyncio.Event()
    original = case.a.app.artifact_service.read_run_output

    async def hold():
        ready.set()
        await resume.wait()

    async def gated_read(*args):
        result = await original(*args)
        if delivery in {'pipeline', 'explicit'}:
            await hold()
        return result

    monkeypatch.setattr(case.a.app.artifact_service, 'read_run_output', gated_read)
    adapter = SimpleNamespace(
        get_supported_apis=lambda: ['send_message'], send_message=AsyncMock(), reply_message=AsyncMock()
    )
    if delivery == 'sent_reuse':

        async def delayed_response(*args, **kwargs):
            await hold()
            return {'ok': True}

        adapter.send_message.side_effect = delayed_response
    if delivery == 'source_lookup':
        adapter.get_supported_apis = lambda: ['get_message', 'reply_message']

        async def load_source(**kwargs):
            await hold()
            return object()

        adapter.get_message = load_source
    if delivery == 'pipeline':
        outgoing = asyncio.create_task(exported_message(case.a.app, run.query, [file_id], consume=True))
    else:
        # Keep the real file reply handler, target resolution and adapter dispatch.
        # Freeze the platform grant exactly as an already approved run would.
        session = await agent_run_support.get_session_registry().get(run_id)
        session['authorization'].update(
            bot_id='bot',
            platform_context={
                'delivery': {
                    'surface': 'platform',
                    'reply_target': {'target_type': 'group', 'target_id': '1', 'message_id': 'm'},
                }
            },
            resources={
                'tools': [
                    {
                        'tool_name': 'event_reply',
                        'source': 'platform',
                        'source_id': 'event_reply',
                        'operations': ['call'],
                    }
                ]
            },
        )
        monkeypatch.setattr(handler_module, '_validate_run_authorization', AsyncMock(return_value=(session, None)))

        if delivery == 'reply_policy':

            async def prepare(chain):
                await hold()
                return chain

            session['reply_streams'] = SimpleNamespace(
                adapter=adapter,
                source=object(),
                prepare_reply=prepare,
                policy_query=SimpleNamespace(_message_policy=SimpleNamespace(quote_origin=False)),
            )

        async def get_bot(*args):
            if delivery in {'adapter_lookup', 'delivery_reuse'}:
                await hold()
            return SimpleNamespace(adapter=adapter)

        monkeypatch.setattr(case.a.app, 'platform_mgr', SimpleNamespace(get_bot_by_uuid=get_bot), raising=False)
        handler = handler_module.RuntimeConnectionHandler(Mock(), AsyncMock(return_value=True), case.a.app)
        monkeypatch.setattr(handler, '_require_plugin_action_context', AsyncMock(return_value=(case.a.context, None)))
        call = handler._raw_actions[Action.CALL_PLATFORM_API.value]
        outgoing = asyncio.create_task(
            call(
                {
                    'run_id': run_id,
                    'caller_plugin_identity': 'test/runner',
                    'action': 'send_message',
                    'context_tool': 'event_reply',
                    'params': {},
                    'file_ids': [file_id],
                }
            )
        )
    try:
        await asyncio.wait_for(ready.wait(), 5)
        if delivery in {'delivery_reuse', 'sent_reuse'}:
            other = await start()
            assert (await other.invoke()).code == 0
            previous = run_context(run.query)
            original_outputs = previous.outputs
            previous.release()
            run.query._box_run = run_context(other.query)
            resume.set()
            if delivery == 'sent_reuse':
                assert (await asyncio.wait_for(outgoing, 5)).code == 0
                adapter.send_message.assert_awaited_once()
                assert original_outputs.submitted == {file_id}
            else:
                with pytest.raises(BoxValidationError):
                    await asyncio.wait_for(outgoing, 5)
                adapter.send_message.assert_not_awaited()
                assert not original_outputs.submitted
            adapter.reply_message.assert_not_awaited()
            assert not run_context(other.query).outputs.submitted
            return
        async with case.a.app.persistence_mgr.tenant_uow(run.context.workspace_uuid) as uow:
            await uow.execute(
                sa.update(AgentRun)
                .where(AgentRun.workspace_id == run.context.workspace_uuid, AgentRun.run_id == run_id)
                .values(cancel_requested_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
            )
        resume.set()
        with pytest.raises(ArtifactError, match='active run lease'):
            await asyncio.wait_for(outgoing, 5)
        adapter.send_message.assert_not_awaited()
        adapter.reply_message.assert_not_awaited()
        assert file_id not in run_context(run.query).outputs.submitted
    finally:
        resume.set()
        await asyncio.gather(outgoing, return_exceptions=True)


@pytest.fixture
async def box_output(invoke_output):
    from unittest.mock import AsyncMock

    from langbot.pkg.box.runner import RunnerBoxService
    from tests.utils.box import bind_run, make_binding, make_selected_file

    case, start = invoke_output
    run = await start()
    run_id = run.context.trigger_principal.run_id
    state = run_context(run.query)
    bind_run(state, make_binding(run_id, 'box', {}, run_id))

    first, second = make_selected_file('output.txt', b'abc'), make_selected_file('report.txt', b'report')
    paths = [first['_outbox_path'], second['_outbox_path']]
    box = SimpleNamespace(
        ap=case.a.app,
        ATTACHMENT_MAX_FILES=20,
        ATTACHMENT_MAX_TOTAL_BYTES=50 * 1024 * 1024,
        collect_selected_files=AsyncMock(return_value=[first, second]),
        clear_selected_files=AsyncMock(side_effect=OSError('unavailable')),
    )
    return case, run, box, paths, RunnerBoxService(box)


async def test_cancelled_box_write_rolls_back_before_commit(box_output, monkeypatch):
    case, run, box, paths, api = box_output
    service = case.a.app.artifact_service
    create = service.create_run_output
    written, resume = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        metadata = await create(*args)
        written.set()
        await resume.wait()
        return metadata

    monkeypatch.setattr(service, 'create_run_output', delayed)
    export = asyncio.create_task(api.export_files(run.query, paths))
    try:
        await asyncio.wait_for(written.wait(), timeout=5)
        export.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(export, timeout=5)
    box.clear_selected_files.assert_not_awaited()
    assert not run_context(run.query).outputs.receipts
    assert not await _output_rows(case, run.context)


async def test_cancelled_box_registration_reuses_committed_batch(box_output, monkeypatch):
    """Cancelling a response after COMMIT must not lose receipts or consume the source."""
    from langbot.pkg.persistence.tenant_uow import TenantScopedAsyncSession

    case, run, box, paths, api = box_output
    committed, resume = asyncio.Event(), asyncio.Event()
    close = TenantScopedAsyncSession._close_owned_session

    async def delay_close(session, capability):
        await close(session, capability)
        if not committed.is_set():
            committed.set()
            await resume.wait()

    monkeypatch.setattr(TenantScopedAsyncSession, '_close_owned_session', delay_close)
    export = asyncio.create_task(api.export_files(run.query, paths))
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        before = await _output_rows(case, run.context)
        assert len(before) == len(paths)
        export.cancel()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(export, timeout=5)
    box.clear_selected_files.assert_not_awaited()
    receipts = dict(run_context(run.query).outputs.receipts)
    retry = await api.export_files(run.query, paths)
    box.clear_selected_files.assert_awaited_once()
    assert {row['id'] for row in await _output_rows(case, run.context)} == {row['id'] for row in before}
    assert set(retry['selected_ids']) == set(receipts.values())


async def test_batch_retry_preserves_selected_order_and_rechecks_lease(box_output):
    """Exercise both sources on one real ledger and store."""
    case, run, box, paths, api = box_output
    state = run_context(run.query)
    first, second = box.collect_selected_files.return_value
    box.collect_selected_files.return_value = [first, {**second, 'digest': '0' * 64}]
    with pytest.raises(BoxValidationError, match='does not match'):
        await api.export_files(run.query, paths)
    assert not await _output_rows(case, run.context)
    assert not state.outputs.receipts and not state.outputs.exported
    box.clear_selected_files.assert_not_awaited()

    box.collect_selected_files.return_value = [first, second]
    accepted = await api.export_files(run.query, paths)
    assert accepted['warning'] and len(accepted['selected_ids']) == 2
    box.collect_selected_files.return_value = [second, first]
    retry = await api.export_files(run.query, paths[::-1])
    assert retry['selected_ids'] == accepted['selected_ids'][::-1]
    # A local path and an upload ID identify distinct deliveries, even with identical bytes.
    uploaded = (await run.invoke()).data['file']
    assert uploaded['id'] not in accepted['selected_ids']
    chain = await exported_message(case.a.app, run.query, accepted['selected_ids'], consume=True)
    assert [base64.b64decode(item.base64) for item in chain] == [b'abc', b'report']
    again = await api.export_files(run.query, paths[::-1])
    assert not again['selected_ids'] and again['items'] == [uploaded]
    assert len(await _output_rows(case, run.context)) == 3
    await _end_run(case, run.context)
    from langbot.pkg.storage.artifacts import ArtifactError

    with pytest.raises(ArtifactError, match='active run lease'):
        await api.export_files(run.query, paths[::-1])
    assert box.clear_selected_files.await_count == 3


async def test_boxless_reconciliation_job_uses_existing_input_and_output_apis(invoke_output):
    # Only the job trigger and the transport are local stand-ins. Exercise real
    # SDK codecs, registered actions, run grants, persistence and release.
    from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
    from langbot_plugin.api.proxies.runner import RunnerAPIProxy

    class SalesFeed:
        def __init__(self):
            self.requests = []

        async def open_file_stream(self, key):
            self.requests.append(key)
            yield b'12'
            yield b'\n30\n'

    async def reconcile(api, sales, target):
        # An independent consumer knows only the SDK and the selected refs.
        first = await api.read_input_attachment_chunk(sales, 0, 2)
        rows = await api.read_input_attachment(sales)
        assert rows.data.startswith(first.data) and first.data == b'12'
        expected = await api.read_input_attachment(target)
        delta = sum(map(int, rows.data.splitlines())) - int(expected.data)
        return await api.register_run_output(
            'delta.txt', str(delta).encode(), mime_type='text/plain', upload_id='delta'
        )

    case, start = invoke_output
    service = case.a.app.artifact_service
    target = await service.create(case.context, 'target.txt', b'40', 'text/plain')
    job = await start(with_inputs=True)
    run_id = job.context.trigger_principal.run_id
    query = job.query
    query.adapter = SalesFeed()
    query.message_chain = MessageChain([File(id='sales', name='sales.txt'), File(id='unused', name='private.txt')])
    run_context(query).inputs.grant = InputGrant(case.context, frozenset([target['id']]))
    request = AgentInput(
        attachments=[
            InputAttachment(type='file', ref='att-1', name='sales.txt'),
            InputAttachment(type='file', ref=target['id'], name='target.txt'),
        ]
    )
    state = run_context(query)
    state.inputs.prepare(query, request)
    assert await state.inputs.bind(case.a.app, query, job.context)
    ctx = SimpleNamespace(
        run_id=run_id,
        context={'available_apis': job.grants},
        resources=AgentResources(),
        runtime=SimpleNamespace(deadline_at=None),
    )
    api = RunnerAPIProxy(ctx, job)
    try:
        assert not query.adapter.requests
        file = await reconcile(api, *(item.ref for item in request.attachments))
        assert file.name == 'delta.txt' and query.adapter.requests == ['sales']
        assert state.binding is None and len(await _output_rows(case, job.context)) == 1
        result = await exported_message(case.a.app, query, [file.id], consume=True)
        assert base64.b64decode(result[0].base64, validate=True) == b'2'
        assert (await job.invoke(Action.COMMIT_RUN_FILES, file_ids=[file.id])).code != 0
    finally:
        state.close()
        await state.inputs.drained.wait()
        await service.release_run_inputs(job.context)
        await service.expire_run_outputs(job.context)
        await _end_run(case, job.context)
        state.release()
    with pytest.raises(FileNotFoundError):
        await service.read_bound_run_inputs(job.context, [target['id']], max_bytes=100)
    assert query.adapter.requests == ['sales']
