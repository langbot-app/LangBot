"""Explicit file export diagnostics, run limits, and path validation."""

from dataclasses import replace
import asyncio
import hashlib
import json
from unittest.mock import AsyncMock, Mock

import pytest

from langbot.pkg.box.binding import BoxRunGuard, run_context
from langbot.pkg.box.export_errors import BoxExportError, script_export_error
from langbot.pkg.box.runner import RunnerBoxService, binding_for
from langbot.pkg.box.service import BoxService
from langbot_plugin.box.client import BoxRuntimeClient
from langbot_plugin.box.errors import (
    BoxError,
    BoxSessionNotFoundError,
    BoxSessionRetiredByTimeoutError,
    BoxValidationError,
)
from langbot_plugin.box.file_batches import guest_spec
from langbot_plugin.box.file_rpc import operation_result
from langbot_plugin.box.models import BoxExecutionResult, BoxExecutionStatus
from tests.utils.box import BOX_CONTEXT as _CONTEXT, make_app, make_query
from tests.utils.artifact_store import _artifact_store, seed_run  # noqa: F401 -- fixture


@pytest.fixture
async def env(tmp_path, artifact_store):
    app = make_app(Mock())
    await artifact_store(app, _CONTEXT)
    box = BoxService(app, client=Mock(spec=BoxRuntimeClient))
    box._available = True
    workspace = tmp_path / 'sandbox-root'
    query = make_query()
    binding = binding_for(query)
    binding.handle = replace(binding.handle, generation='g1')
    await seed_run(app, _CONTEXT, binding.run_id)
    object.__setattr__(query, '_execution_context', _CONTEXT)
    outbox = workspace / 'outbox' / query.query_uuid
    outbox.mkdir(parents=True)

    def sandbox_path(host_path) -> str:
        rel = host_path.relative_to(workspace).as_posix()
        return f'/workspace/{rel}'

    async def download_file(session_id, path, *, action_context=None, expected_session_generation=None):
        assert path.startswith('/workspace/')
        return (workspace / path.removeprefix('/workspace/')).read_bytes()

    async def execute_script(spec, request, *, action_context):
        assert not spec.cmd
        spec = guest_spec(spec, request)
        assert action_context.workspace_uuid == _CONTEXT.workspace_uuid
        assert action_context.instance_uuid == _CONTEXT.instance_uuid
        assert action_context.placement_generation == _CONTEXT.placement_generation
        cmd = spec.cmd.replace('/workspace', str(workspace))
        process = await asyncio.create_subprocess_exec(
            '/bin/sh',
            '-c',
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
        return operation_result(
            request,
            BoxExecutionResult(
                session_id=spec.session_id,
                backend_name='test',
                status=BoxExecutionStatus.COMPLETED,
                exit_code=process.returncode,
                stdout=stdout.decode().replace(str(workspace), '/workspace'),
                stderr=stderr.decode().replace(str(workspace), '/workspace'),
                duration_ms=1,
            ),
        )

    box.client.download_file = AsyncMock(side_effect=download_file)
    box.client.execute_file_operation = AsyncMock(side_effect=execute_script)
    return box, query, outbox, sandbox_path


def result(stdout='[]', exit_code=0):
    return BoxExecutionResult(
        session_id='box-test',
        backend_name='test',
        status=BoxExecutionStatus.COMPLETED,
        exit_code=exit_code,
        stdout=stdout,
        duration_ms=1,
    )


def _snapshot_entries(names: list[str], snapshot_root: str, payload: bytes = b'a') -> list[dict]:
    digest = hashlib.sha256(payload).hexdigest()
    return [
        {
            'index': index,
            'name': name,
            'snapshot_path': f'{snapshot_root}/{index:032x}.bin',
            'size': len(payload),
            'sha256': digest,
        }
        for index, name in enumerate(names)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', ['files', 'bytes'])
async def test_run_limit_failure_preserves_files_and_export_references_for_retry(env, monkeypatch, limit):
    box, query, outbox, sandbox_path = env
    api = RunnerBoxService(box)
    binding = binding_for(query)
    (outbox / 'one').write_bytes(b'ab')
    (outbox / 'two').write_bytes(b'cd')
    if limit == 'files':
        binding.exported.update({f'existing-{i}': {'size': 1} for i in range(99)})
    else:
        monkeypatch.setattr(box, 'ATTACHMENT_MAX_TOTAL_BYTES', 5)
        binding.exported['existing'] = {'size': 2}
    before = dict(binding.exported)
    with pytest.raises(BoxValidationError):
        await api.export_files(query, [sandbox_path(p) for p in outbox.iterdir()])
    assert binding.exported == before
    assert (outbox / 'one').read_bytes() == b'ab'
    assert (outbox / 'two').read_bytes() == b'cd'

    # After the caller reduces its output, it can retry without duplicate IDs.
    (outbox / 'two').unlink()
    exported = await api.export_files(query, [sandbox_path(p) for p in outbox.iterdir()])
    assert len(binding.exported) == len(before) + 1
    assert any(item['name'] == 'one' for item in exported['items'] if 'name' in item)
    assert list(outbox.iterdir()) == []


@pytest.mark.asyncio
async def test_unavailable_box_does_not_turn_runner_export_into_empty_cleanup(env):
    box, query, outbox, sandbox_path = env
    box._available = False
    (outbox / 'answer.txt').write_bytes(b'keep')
    with pytest.raises(BoxError, match='not available'):
        await RunnerBoxService(box).export_files(query, [sandbox_path(outbox / 'answer.txt')])
    assert (outbox / 'answer.txt').read_bytes() == b'keep'


@pytest.mark.asyncio
@pytest.mark.parametrize('state', ['recovered', 'pending', 'mixed', 'retired', 'missing', 'unpinned', 'other_run'])
async def test_export_cleanup_never_follows_a_timeout_successor(env, state):
    service, query, outbox, sandbox_path = env
    binding = binding_for(query)
    original = 'g1'
    binding.handle = replace(binding.handle, generation=original)
    source = outbox / 'a.txt'
    source.write_bytes(b'a')
    items = await service.collect_selected_files(query, [sandbox_path(source)])
    assert items[0]['_session_generation'] == original
    assert service.client.download_file.await_args.kwargs['expected_session_generation'] == original
    assert [
        call.args[0].expected_session_generation for call in service.client.execute_file_operation.await_args_list
    ] == ['g1', 'g1']
    if state == 'recovered':
        binding.recovered_generations[original] = 'g2'
        binding.handle = replace(binding.handle, generation='g2')
    elif state == 'pending':
        binding.timed_out_reset = True
    elif state == 'other_run':
        items[0]['_io_scope'] = 'another-run'
    elif state == 'unpinned':
        items[0].pop('_session_generation')
    elif state == 'mixed':
        items.append({**items[0], '_session_generation': 'g2'})
    error = (
        BoxSessionRetiredByTimeoutError('retired', retired_generation=original)
        if state == 'retired'
        else BoxSessionNotFoundError('gone')
    )
    service.client.execute_file_operation = AsyncMock(side_effect=error)
    service._recover_timed_out_binding = AsyncMock()
    warning = await service.clear_selected_files(query, items)
    assert warning == 'Files accepted, but cleanup failed; do not repeat delivery.'
    service._recover_timed_out_binding.assert_not_awaited()
    if state in ('retired', 'missing'):
        service.client.execute_file_operation.assert_awaited_once()
        assert service.client.execute_file_operation.await_args.args[0].expected_session_generation == original
    else:
        service.client.execute_file_operation.assert_not_awaited()


def test_untrusted_script_error_is_not_classified_as_a_quota_failure():
    payload = 'LANGBOT_OUTBOX_LIMIT:' + json.dumps({'kind': 'file_count', 'limit': 20, 'actual': 21, 'path': 'a.txt'})
    assert script_export_error(payload, 73, {'file_count': 20}) is not None
    assert script_export_error(payload, 1, {'file_count': 20}) is None
    assert script_export_error(payload, 73, {'file_count': 10}) is None
    assert script_export_error(payload.replace('a.txt', '../a'), 73, {'file_count': 20}) is None


@pytest.mark.asyncio
async def test_selected_file_quota_reports_absolute_sandbox_path_and_retains_batch(env, monkeypatch):
    box, query, outbox, sandbox_path = env
    (outbox / 'answer.txt').write_bytes(b'1234')
    (outbox / 'keep.txt').write_bytes(b'unselected')
    monkeypatch.setattr(box, 'ATTACHMENT_MAX_BYTES', 3)
    path = sandbox_path(outbox / 'answer.txt')
    with pytest.raises(BoxExportError) as caught:
        await box.collect_selected_files(query, [path])
    details = caught.value.error.details
    assert details['limit_type'] == 'file_bytes'
    assert details['limit'] == 3 and details['actual'] == 4
    assert details['sandbox_paths'] == [path] and details['relative_paths'] == []
    assert details['files_retained'] is True
    assert (outbox / 'answer.txt').read_bytes() == b'1234'
    assert (outbox / 'keep.txt').read_bytes() == b'unselected'


@pytest.mark.asyncio
@pytest.mark.parametrize('backend', ['e2b', 'docker'])
async def test_selected_export_network_snapshot_preserves_requested_paths_across_backends(env, backend):
    box, query, _, _ = env
    paths = ['/workspace/outbox/answer.txt', '/tmp/other.txt', '/home/user/workspace/direct.txt']
    names = ['/home/user/workspace/outbox/answer.txt', *paths[1:]] if backend == 'e2b' else paths
    requests = []

    async def execute_side_effect(spec, request, *, action_context=None):
        assert not spec.cmd
        requests.append(request)
        if request.op == 'snapshot':
            snapshot_root = request.root
            if backend == 'e2b':
                snapshot_root = snapshot_root.replace('/workspace', '/home/user/workspace', 1)
            reply = result(json.dumps(_snapshot_entries(names, snapshot_root)))
            reply.backend_name = backend
            return operation_result(request, reply)
        return operation_result(request, result())

    box.client.execute_file_operation = AsyncMock(side_effect=execute_side_effect)
    box.client.download_file = AsyncMock(return_value=b'a')
    items = await box.collect_selected_files(query, paths)
    assert [item['_outbox_path'] for item in items] == paths
    assert [item['content'] for item in items] == [b'a'] * 3
    await box.clear_selected_files(query, items)
    assert [r.op for r in requests] == ['snapshot', 'discard_snapshot', 'delete_matching']
    assert requests[0].snapshot_id == requests[1].snapshot_id
    assert list(requests[2].digests) == paths
    box.client.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'mutate',
    [
        lambda entries: entries[:-1],  # missing entry
        lambda entries: [*entries, dict(entries[0], index=1)],  # extra entry
        lambda entries: [dict(entries[0], index=1)],  # wrong index
        lambda entries: [
            dict(
                entries[0],
                snapshot_path='/workspace/.langbot-snapshots/q/.langbot-export-deadbeef/00000000000000000000000000000000.bin',
            )
        ],  # wrong root dir
        lambda entries: [
            dict(entries[0], snapshot_path=entries[0]['snapshot_path'].rsplit('/', 1)[0] + '/not-a-hex-name.bin')
        ],  # invalid filename
        lambda entries: [dict(entries[0], sha256='0' * 64)],  # digest mismatch
        lambda entries: [dict(entries[0], size=99)],  # size mismatch
    ],
)
async def test_selected_export_rejects_invalid_network_snapshot_metadata(env, mutate):
    box, query, _, _ = env
    paths = ['/workspace/a.txt']

    async def execute_side_effect(spec, request, *, action_context=None):
        if request.op == 'snapshot':
            entries = mutate(_snapshot_entries(paths, request.root))
            return operation_result(request, result(json.dumps(entries)))
        return operation_result(request, result())

    box.client.execute_file_operation = AsyncMock(side_effect=execute_side_effect)
    box.client.download_file = AsyncMock(return_value=b'a')
    with pytest.raises(BoxExportError):
        await box.collect_selected_files(query, paths)


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['draft', 'snapshot', 'upload'])
async def test_transfer_rejects_query_rebound_during_placement(operation):
    box = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    box._available = True
    query = make_query()

    async def rebind(context):
        run_context(query).binding = run_context(make_query(43)).binding
        return context

    box.require_workspace_sandbox = rebind
    box.client.download_file = AsyncMock(return_value=b'old content')
    box.client.upload_file = AsyncMock()
    box._transfers.file_metadata = AsyncMock(return_value=[])
    box._cleanup_file_batch = AsyncMock()
    with pytest.raises(BoxValidationError):
        if operation == 'draft':
            await box.export_skill_draft(query, '/workspace/draft')
        elif operation == 'snapshot':
            await box._read_selected_files_network(query, ['/workspace/report'])
        else:
            await box._transfers.write_files_network(BoxRunGuard(query), '/workspace/inbox/r', [('a', b'a')])
    box.client.download_file.assert_not_awaited()
    box.client.upload_file.assert_not_awaited()
    box._transfers.file_metadata.assert_not_awaited()
    box._cleanup_file_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_upload_stops_after_run_closes_between_files():
    box = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    box._available = True
    query = make_query()

    async def close(*args, **kwargs):
        run_context(query).binding.outputs.closed = True

    box.client.upload_file = AsyncMock(side_effect=close)
    box._cleanup_file_batch = AsyncMock()
    with pytest.raises(BoxValidationError):
        await box._transfers.write_files_network(BoxRunGuard(query), '/workspace/inbox/r', [('a', b'a'), ('b', b'b')])
    box.client.upload_file.assert_awaited_once()
    box._cleanup_file_batch.assert_not_awaited()


@pytest.mark.asyncio
async def test_inbound_media_does_not_follow_query_to_a_new_run():
    from langbot_plugin.api.entities.builtin.platform import message

    box = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    box._available = True
    query = make_query()
    query.message_chain = message.MessageChain([message.Image(base64='aW1n')])

    async def read(*args):
        run_context(query).binding = run_context(make_query(43)).binding
        return b'old content', 'image/png'

    box._component_to_bytes = read
    box.client.upload_file = AsyncMock()
    with pytest.raises(BoxValidationError):
        await box.materialize_inbound_attachments(query)
    box.client.upload_file.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['binding', 'generation'])
async def test_runner_import_stops_if_target_changes_during_media_read(change, monkeypatch):
    from langbot.pkg.agent.runner import input_media
    from langbot_plugin.api.entities.builtin.platform.message import File

    box = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    box._available = True
    query = make_query()
    state = run_context(query)
    binding = state.binding
    state.inputs.components = {'ref': File(name='before.txt')}
    original_chain = query.message_chain = []

    async def switch_target(*_, **kwargs):
        if change == 'binding':
            state.binding = run_context(make_query(43)).binding
        else:
            binding.handle = replace(binding.handle, generation='unexpected')
        return b'old content', 'text/plain'

    source = AsyncMock(side_effect=switch_target)
    monkeypatch.setattr(input_media, 'read_component_bytes', source)
    box.client.upload_file = AsyncMock()
    with pytest.raises(BoxValidationError if change == 'binding' else BoxSessionNotFoundError):
        await RunnerBoxService(box).import_attachments(query, ['ref'])
    box.client.upload_file.assert_not_awaited()
    source.assert_awaited_once()
    assert not binding.imported and not binding.input_digests
    state.release()
    assert query.message_chain is original_chain


@pytest.mark.asyncio
@pytest.mark.parametrize('when', ['placement', 'download'])
async def test_skill_draft_cannot_follow_a_replacement_generation(when):
    box = BoxService(make_app(Mock()), client=Mock(spec=BoxRuntimeClient))
    query = make_query()
    binding = binding_for(query)
    binding.handle = replace(binding.handle, generation='g1')

    async def placement(context):
        if when == 'placement':
            binding.handle = replace(binding.handle, generation='g2')
        return context

    async def download(*args, expected_session_generation, **kwargs):
        assert expected_session_generation == 'g1'
        binding.handle = replace(binding.handle, generation='g2')
        return b'stale draft'

    box.require_workspace_sandbox = placement
    box.client.download_file = AsyncMock(side_effect=download)
    with pytest.raises(BoxSessionNotFoundError):
        await box.export_skill_draft(query, '/workspace/draft')
    assert box.client.download_file.await_count == int(when == 'download')
