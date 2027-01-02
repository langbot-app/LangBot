from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio
import base64
import json
import threading

import pytest
from langbot_plugin.api.entities.builtin.platform.message import File, MessageChain
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from langbot.pkg.agent.runner.errors import RunValidationError
from langbot.pkg.agent.runner.run_inputs import InputGrant
from langbot.pkg.agent.runner import output_files
from langbot.pkg.storage.artifact_reader import read_artifact_content
from langbot.pkg.agent.runner.run_context import RunContext, run_context
from langbot.pkg.box.binding import BoxContext
from langbot.pkg.box.service import BoxService
from langbot.pkg.agent.runner.output_files import exported_message
from langbot.pkg.box.runner import RunnerBoxService
from langbot.pkg.entity.shared_sandbox import SharedSandbox
from tests.utils.artifact_store import seed_run, _artifact_store  # noqa: F401 -- fixture
from tests.utils.box import bind_run
from tests.utils.box import make_app, make_binding, make_selected_file, BOX_CONTEXT as _CONTEXT


def service():
    sessions = {}

    async def create(context, spec, **kwargs):
        sessions.setdefault(
            spec['session_id'],
            {**spec, 'session_generation': f'gen-{spec["session_id"]}', 'backend_name': kwargs.get('selected_backend')},
        )
        return sessions[spec['session_id']]

    box = SimpleNamespace(
        ap=SimpleNamespace(),
        resolve_workspace_selection=AsyncMock(return_value={'backend': None, 'e2b': {}}),
        enabled=True,
        managed_admission_required=False,
        ATTACHMENT_MAX_TOTAL_BYTES=1000000,
        clear_selected_files=AsyncMock(return_value=None),
        ATTACHMENT_MAX_FILES=100,
        create_session=AsyncMock(side_effect=create),
        require_workspace_sandbox=AsyncMock(side_effect=lambda context: context),
        action_context=lambda context: context,
        client=SimpleNamespace(
            get_sessions=AsyncMock(side_effect=lambda **kw: list(sessions.values())),
            get_session=AsyncMock(side_effect=lambda sid, **kw: sessions.get(sid)),
        ),
    )
    return RunnerBoxService(box)


@pytest.mark.asyncio
async def test_acquire_reuses_key_and_bind_is_explicit_and_run_scoped():
    api = service()
    first, second = await asyncio.gather(
        api.acquire('workspace', {'reuse_key': 'global'}),
        api.acquire('workspace', {'reuse_key': 'global'}),
    )
    assert first == second
    q1, q2 = SimpleNamespace(variables={}), SimpleNamespace(variables={})
    a = await api.bind('workspace', q1, 'run-a', first['id'])
    b = await api.bind('workspace', q2, 'run-b', first['id'])
    assert a['box_id'] == b['box_id']
    assert a['outbox'] != b['outbox']
    different = await api.acquire('workspace', {'reuse_key': 'other'})
    with pytest.raises(BoxValidationError, match='cannot change'):
        await api.bind('workspace', q1, 'run-a', different['id'])
    with pytest.raises(BoxValidationError, match='not found'):
        await api.bind('workspace', SimpleNamespace(), 'run-c', 'foreign-box')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['session_generation', 'backend_name', 'sandbox_config_revision', 'workspace'])
async def test_bind_checks_run_receipt_with_point_lookup_and_keeps_legacy_wire_shape(change):
    api = service()
    query = SimpleNamespace()
    item = {'session_id': 'runner-current', 'session_generation': 'g1', 'backend_name': 'docker'}
    api.box.create_session.side_effect = None
    api.box.create_session.return_value = dict(item)
    acquired = await api.acquire('ws', {'reuse_key': 'example'}, query)
    assert acquired == {'id': 'runner-current', 'status': 'idle'}
    if change != 'workspace':
        item[change] = 2 if change == 'sandbox_config_revision' else 'replacement'
    api.box.client.get_session = AsyncMock(return_value=item)
    with pytest.raises(BoxValidationError, match='no longer available'):
        await api.bind('other' if change == 'workspace' else 'ws', query, 'run', acquired['id'])
    assert run_context(query).box.binding is None
    api.box.client.get_sessions.assert_not_awaited()
    api.box.client.get_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_acquire_reply_cannot_repopulate_a_reused_query():
    api = service()
    query = SimpleNamespace()

    async def create(*args, **kwargs):
        query._run_context = RunContext()
        return {'session_id': 'runner-current', 'session_generation': 'g1'}

    api.box.create_session.side_effect = create
    with pytest.raises(BoxValidationError, match='ended'):
        await api.acquire('workspace', {'reuse_key': 'example'}, query)
    assert run_context(query).box is None


@pytest.mark.asyncio
async def test_bind_propagates_point_lookup_failure_without_falling_back_to_listing():
    api = service()
    api.box.client.get_session = AsyncMock(side_effect=ConnectionError('offline'))
    with pytest.raises(ConnectionError, match='offline'):
        await api.bind('workspace', SimpleNamespace(), 'run', 'box')
    api.box.client.get_sessions.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrent_binding_cannot_switch_boxes():
    api = service()
    a = await api.acquire('ws', {'reuse_key': 'a'})
    b = await api.acquire('ws', {'reuse_key': 'b'})
    q = SimpleNamespace(variables={})
    results = await asyncio.gather(
        api.bind('ws', q, 'run', a['id']), api.bind('ws', q, 'run', b['id']), return_exceptions=True
    )
    assert sum(isinstance(r, BoxValidationError) for r in results) == 1


@pytest.mark.asyncio
async def test_plugin_cannot_supply_mount_or_limit_overrides():
    api = service()
    for field in ('host_path', 'extra_mounts', 'mounts', 'local_mounts', 'max_sessions', 'memory_mb', 'session_id'):
        with pytest.raises(BoxValidationError):
            await api.acquire('ws', {'reuse_key': 'global', 'options': {field: '/etc'}})
    api.box.create_session.assert_not_called()
    api.box.managed_admission_required = True
    await api.acquire('ws', {'reuse_key': 'other'})
    assert api.box.create_session.await_args.args[1]['session_id'].startswith('runner-')


@pytest.mark.asyncio
async def test_selective_import_is_idempotent_and_separates_duplicate_names():
    api = service()
    q = SimpleNamespace(
        message_chain=MessageChain(
            [
                File(name='same.txt', base64=base64.b64encode(b'a').decode()),
                File(name='same.txt', base64=base64.b64encode(b'b').decode()),
            ]
        ),
        _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run')),
    )

    async def materialize(query, key, component):
        assert query is q
        assert component is q.message_chain[int(key[-1]) - 1]
        scope = run_context(query).box.binding.input_scope(key)
        return {'name': component.name, 'type': 'File', 'size': 1, 'path': f'/workspace/inbox/{scope}/same.txt'}

    api.box.materialize_inbound_attachment = AsyncMock(side_effect=materialize)
    a = await api.import_attachments(q, ['att-2'])
    b = await api.import_attachments(q, None)
    assert a['items'][0] == b['items'][1]
    assert b['items'][0]['path'] != b['items'][1]['path']
    assert api.box.materialize_inbound_attachment.await_count == 2
    with pytest.raises(BoxValidationError, match='Unknown'):
        await api.import_attachments(q, ['foreign-file'])


@pytest.mark.asyncio
async def test_export_does_not_send_and_references_cannot_cross_runs_or_repeat(artifact_store):
    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('answer.txt', b'answer')])
    result = await api.export_files(q, ['/workspace/a'])
    file = result['items'][0]
    assert 'base64' not in file and file['size'] == 6
    other = SimpleNamespace(_run_context=bind_run(RunContext(), make_binding('other-run', 'box', {}, 'other-run')))
    with pytest.raises(RunValidationError):
        await exported_message(api.box.ap, other, [file['id']])
    chain = await exported_message(api.box.ap, q, [file['id']], consume=True)
    assert chain[0].name == 'answer.txt'
    with pytest.raises(RunValidationError, match='already'):
        await exported_message(api.box.ap, q, [file['id']])


@pytest.mark.asyncio
async def test_status_preserves_unknown_capacity_and_connection_failure():
    api = service()
    api.box.get_status = AsyncMock(return_value={'available': False, 'connector_error': 'offline'})
    result = await api.status('ws')
    assert result['remaining'] is None and result['limit'] is None
    assert result['available'] is False


def test_event_attachments_preserved_without_eager_io_or_host_path_access():
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    q = SimpleNamespace(message_chain=MessageChain([]))
    value = AgentInput(attachments=[InputAttachment(type='file', name='a.txt', content='YQ==', path='/etc/passwd')])
    run_context(q).inputs.prepare(q, value)
    # The envelope payload moves into the run registry; the Runner gets a ref only.
    assert value.attachments[0].content is None
    assert value.attachments[0].ref == 'att-1'
    assert value.attachments[0].path is None
    assert run_context(q).inputs.files(q)['att-1'].base64 == 'YQ=='
    assert not run_context(q).inputs.files(q)['att-1'].path
    image = AgentInput(contents=[ContentElement.from_image_url('https://example.invalid/image.png')])
    image_query = SimpleNamespace(message_chain=MessageChain([]))
    run_context(image_query).inputs.prepare(image_query, image)
    assert image.attachments[0].url is None
    assert image.contents[0].text == '[attachment att-1: image]'
    assert run_context(image_query).inputs.files(image_query)['att-1'].url == 'https://example.invalid/image.png'


def test_platform_media_keep_rendered_refs_and_never_carry_bytes():
    from langbot_plugin.api.entities.builtin.platform.message import Image
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput
    from langbot.pkg.agent.runner.input_media import remember_media, render_input

    image = Image(url='https://example.invalid/i.png', base64='data:image/png;base64,YQ==')
    report = File(name='report.pdf', base64='Yg==')
    query = SimpleNamespace(message_chain=MessageChain([image, report]))
    rendered = render_input(query.message_chain, include_quotes=True)
    remember_media(query, rendered.media)
    value = AgentInput(contents=rendered.contents, attachments=rendered.attachments(include_content=True))

    run_context(query).inputs.prepare(query, value)

    assert [(item.ref, item.type, item.content) for item in value.attachments] == [
        ('att-1', 'image', None),
        ('att-2', 'file', None),
    ]
    assert run_context(query).inputs.files(query) == {'att-1': image, 'att-2': report}
    assert all(item.type == 'text' for item in value.contents)
    assert all(item.url is None and item.path is None for item in value.attachments)


def test_repeated_prepare_keeps_envelope_registrations():
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput, InputAttachment

    images = ['data:image/png;base64,YQ==', 'data:image/png;base64,Yg==']
    query = SimpleNamespace(message_chain=MessageChain([]))
    value = AgentInput(attachments=[InputAttachment(type='image', content=image) for image in images])
    run_context(query).inputs.prepare(query, value)
    value = AgentInput.model_validate(value.model_dump())
    value.attachments.reverse()
    for _ in range(3):
        run_context(query).inputs.prepare(query, value)
        assert [run_context(query).inputs.files(query)[item.ref].base64 for item in value.attachments] == images[::-1]
        assert all(item.content is None for item in value.attachments)

    other_query = SimpleNamespace(message_chain=MessageChain([]))
    run_context(other_query).inputs.prepare(other_query, value)
    assert all(not item.base64 for item in run_context(other_query).inputs.files(other_query).values())


def test_contents_only_files_keep_distinct_sources_behind_markers():
    from langbot_plugin.api.entities.builtin.runner.input import AgentInput
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement

    query = SimpleNamespace(message_chain=MessageChain([]))
    value = AgentInput(
        contents=[
            ContentElement.from_file_url('https://files.example/one', 'report.pdf'),
            ContentElement.from_file_url('https://files.example/two', 'report.pdf'),
        ]
    )
    run_context(query).inputs.prepare(query, value)
    assert [item.ref for item in value.attachments] == ['att-1', 'att-2']
    assert [item.text for item in value.contents] == [
        '[attachment att-1: file report.pdf]',
        '[attachment att-2: file report.pdf]',
    ]
    assert [item.url for item in run_context(query).inputs.files(query).values()] == [
        'https://files.example/one',
        'https://files.example/two',
    ]
    assert all(item.url is None and item.content is None for item in value.attachments)


@pytest.mark.asyncio
async def test_image_export_delivers_data_url_and_enforces_total_bytes(artifact_store):
    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('a.png', b'a')])
    result = await api.export_files(q, ['/workspace/a'])
    assert result['items'][0]['size'] == 1
    # Retrying unchanged content reuses the accepted ID; new content consumes budget.
    assert await api.export_files(q, ['/workspace/a']) == result
    chain = await exported_message(api.box.ap, q, [result['items'][0]['id']])
    assert chain[0].base64 == 'data:image/png;base64,YQ=='
    api.box.collect_selected_files.return_value[0] = make_selected_file('a.png', b'b')
    api.box.ATTACHMENT_MAX_TOTAL_BYTES = 1
    with pytest.raises(BoxValidationError, match='byte limit'):
        await api.export_files(q, ['/workspace/a'])


@pytest.mark.asyncio
async def test_cleanup_retry_preserves_ids_and_never_redelivers_consumed_files(artifact_store):
    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    # A best-effort cleanup can leave the same files in the outbox.
    api.box.collect_selected_files = AsyncMock(
        return_value=[
            make_selected_file('a/same.txt', b'a'),
            make_selected_file('b/same.txt', b'a'),
            make_selected_file('empty.txt', b''),
        ]
    )
    first = await api.export_files(q, ['/workspace/a'])
    assert len(first['items']) == 3
    assert all('_outbox_path' not in item for item in first['items'])
    assert await api.export_files(q, ['/workspace/a']) == first
    api.box.collect_selected_files.return_value.reverse()
    reordered = await api.export_files(q, ['/workspace/a'])
    assert reordered['items'] == first['items']
    assert reordered['selected_ids'] == [item['id'] for item in reversed(first['items'])]
    api.box.collect_selected_files.return_value.reverse()
    confirmed, uncertain, empty = first['selected_ids']
    await exported_message(api.box.ap, q, [confirmed, empty], consume=True)
    outputs = output_files.outputs_for(q)
    outputs.unconfirmed.add(uncertain)
    assert outputs.submitted == {confirmed, empty}
    with pytest.raises(RunValidationError, match='unconfirmed'):
        await exported_message(api.box.ap, q, [uncertain])
    assert await api.export_files(q, ['/workspace/a']) == {'items': [], 'selected_ids': [], 'warning': None}
    assert len(run_context(q).outputs.exported) == 3
    api.box.collect_selected_files.return_value[0] = make_selected_file('a/same.txt', b'b')
    changed = await api.export_files(q, ['/workspace/a'])
    assert len(changed['items']) == 1
    assert changed['items'][0]['id'] not in {item['id'] for item in first['items']}


@pytest.mark.asyncio
async def test_run_quota_failure_is_atomic_and_reports_remaining_budget(artifact_store):
    from langbot.pkg.box.export_errors import BoxExportError

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    api.box.ATTACHMENT_MAX_TOTAL_BYTES = 2
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('a.txt', b'a')])
    await api.export_files(q, ['/workspace/a'])
    api.box.collect_selected_files.return_value = [
        make_selected_file('b.txt', b'b'),
        make_selected_file('c.txt', b'c'),
    ]
    with pytest.raises(BoxExportError) as caught:
        await api.export_files(q, ['/workspace/a'])
    assert caught.value.error.details['limit'] == 2
    assert caught.value.error.details['actual'] == 3
    assert caught.value.error.details['remaining'] == 1
    assert caught.value.error.details['sandbox_paths'] == ['/workspace/b.txt']
    assert len(run_context(q).outputs.exported) == len(run_context(q).outputs.receipts) == 1
    api.box.clear_selected_files.assert_awaited_once()


@pytest.mark.asyncio
async def test_new_task_cannot_bind_a_box_from_an_old_e2b_configuration():
    api = service()
    old_config = {
        'config': {
            'api_url': 'http://old.test',
            'sandbox_url': 'http://old-sandbox.test',
            'api_key': 'old-private',
            'template': 'base',
        },
        'revision': 'old',
    }
    new_config = {'config': {**old_config['config'], 'api_key': 'new-private'}, 'revision': 'new'}
    api.box.client.get_session = AsyncMock(
        return_value={'session_id': 'runner-backend-e2b-old', 'backend_name': 'e2b', 'session_generation': 'gen-e2b'}
    )
    previous = SimpleNamespace(
        variables={}, _run_context=RunContext(box=BoxContext(backend='e2b', e2b_config=old_config))
    )
    current = SimpleNamespace(
        variables={}, _run_context=RunContext(box=BoxContext(backend='e2b', e2b_config=new_config))
    )
    await api.bind('workspace', previous, 'old-run', 'runner-backend-e2b-old')
    assert run_context(previous).box.binding.spec['e2b_config']['api_key'] == 'old-private'
    with pytest.raises(BoxValidationError, match='task E2B configuration'):
        await api.bind('workspace', current, 'new-run', 'runner-backend-e2b-old')


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['error', 'cancel'])
async def test_output_asset_batch_failure_preserves_all_sources_and_registry(artifact_store, monkeypatch, failure):
    import sqlalchemy as sa
    from langbot.pkg.entity.persistence.artifact import Artifact
    from langbot.pkg.entity.persistence.content import ContentObject

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    api.box.collect_selected_files = AsyncMock(
        return_value=[
            make_selected_file('one.txt', b'a'),
            make_selected_file('two.txt', b'b'),
        ]
    )
    create = api.box.ap.artifact_service.create_run_output
    second_started = asyncio.Event()
    calls = 0

    async def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            second_started.set()
            if failure == 'cancel':
                await asyncio.Event().wait()
            raise RuntimeError('second asset unavailable')
        return await create(*args)

    monkeypatch.setattr(api.box.ap.artifact_service, 'create_run_output', fail_second)
    operation = asyncio.create_task(api.export_files(q, ['/workspace/one.txt', '/workspace/two.txt']))
    if failure == 'cancel':
        await second_started.wait()
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation
    else:
        with pytest.raises(RuntimeError, match='second asset unavailable'):
            await operation
    assert not run_context(q).outputs.exported and not run_context(q).outputs.receipts
    api.box.clear_selected_files.assert_not_awaited()
    async with api.box.ap.persistence_mgr.tenant_uow(_CONTEXT.workspace_uuid) as uow:
        assert (await uow.execute(sa.select(sa.func.count()).select_from(Artifact))).scalar_one() == 0
        assert (await uow.execute(sa.select(sa.func.count()).select_from(ContentObject))).scalar_one() == 0


@pytest.mark.asyncio
async def test_submitted_file_can_be_read_and_committed_without_redelivery(artifact_store):
    from langbot.pkg.agent.runner.output_files import run_artifact_context

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    import uuid
    import sqlalchemy as sa
    from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
    from langbot.pkg.entity.persistence.agent import Agent
    from langbot.pkg.entity.persistence.apikey import ApiKey

    manager_id, producer_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with api.box.ap.persistence_mgr.tenant_uow(_CONTEXT.workspace_uuid) as uow:
        await uow.execute(
            sa.insert(ApiKey).values(
                uuid=manager_id,
                workspace_uuid=_CONTEXT.workspace_uuid,
                name='test-manager',
                key_hash=uuid.uuid4().hex,
                scopes=['resource.view', 'resource.manage'],
            )
        )
        await uow.execute(
            sa.insert(Agent).values(
                uuid=producer_id,
                workspace_uuid=_CONTEXT.workspace_uuid,
                name='published-producer',
                kind='agent',
            )
        )
    manager = RequestContext(
        instance_uuid=_CONTEXT.instance_uuid,
        placement_generation=1,
        request_id='publish-test',
        auth_type='api-key',
        principal=PrincipalContext(PrincipalType.API_KEY, api_key_uuid=manager_id),
        workspace=WorkspaceContext(
            _CONTEXT.workspace_uuid, None, None, frozenset({'resource.view', 'resource.manage'})
        ),
    )
    q._output_publication = await api.box.ap.artifact_publication_service.set(manager, 'agent', producer_id, True)

    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('answer.txt', b'answer')])
    item = (await api.export_files(q, ['/workspace/answer.txt']))['items'][0]
    assert item['artifact_id'].startswith('art_') and item['id'] != item['artifact_id']
    assert 'base64' not in run_context(q).outputs.exported[item['id']]
    message = await exported_message(api.box.ap, q, [item['id']], consume=True)
    assert base64.b64decode(message[0].base64) == b'answer'
    content = await output_files.read_run_file(api.box.ap, q, item['id'])
    import json

    assert json.loads(content['contents'][0]['text'])['text'] == 'answer'
    committed = (await output_files.commit_run_files(api.box.ap, q, [item['id']]))['items'][0]
    assert committed['id'] == item['id'] and committed['artifact_id'] == item['artifact_id']
    assert committed['lifecycle'] == 'persistent' and committed['expires_at'] is None
    assert await api.box.ap.artifact_service.expire_run_outputs(run_artifact_context(q)) == 0
    assert (await output_files.read_run_file(api.box.ap, q, item['id'])) == content
    with pytest.raises(RunValidationError, match='already been submitted'):
        await exported_message(api.box.ap, q, [item['id']])


@pytest.mark.asyncio
async def test_repeated_run_file_reads_share_a_cumulative_content_budget(artifact_store):
    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    api.box.ATTACHMENT_MAX_TOTAL_BYTES = 1024
    q = SimpleNamespace(
        _execution_context=_CONTEXT, _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    )
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('answer.txt', b'answer')])
    item = (await api.export_files(q, ['/workspace/answer.txt']))['items'][0]
    first = await output_files.read_run_file(
        api.box.ap, q, item['id'], max_total_bytes=api.box.ATTACHMENT_MAX_TOTAL_BYTES
    )
    assert first['contents']
    for _ in range(8):
        try:
            await output_files.read_run_file(
                api.box.ap, q, item['id'], max_total_bytes=api.box.ATTACHMENT_MAX_TOTAL_BYTES
            )
        except RunValidationError as exc:
            assert 'budget is exhausted' in str(exc)
            break
    else:
        pytest.fail('Repeated successful reads exceeded the configured per-run return budget')


@pytest.mark.asyncio
async def test_export_commit_return_after_finalization_expires_without_accepting_handles(artifact_store, monkeypatch):
    from contextlib import asynccontextmanager
    import sqlalchemy as sa
    from langbot.pkg.agent.runner.output_files import run_artifact_context
    from langbot.pkg.entity.persistence.artifact import Artifact
    import datetime as dt

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    binding = make_binding('run', 'box', {}, 'run')
    query = SimpleNamespace(_execution_context=_CONTEXT, _run_context=bind_run(RunContext(), binding))
    context = run_artifact_context(query)
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('late.txt', b'a')])
    manager = api.box.ap.persistence_mgr
    actual_uow = manager.tenant_uow
    closed = False

    @asynccontextmanager
    async def close_after_commit(workspace_uuid):
        nonlocal closed
        outer = manager.current_session() is None
        async with actual_uow(workspace_uuid) as uow:
            yield uow
        if outer and not closed:
            async with actual_uow(workspace_uuid) as probe:
                has_output = (await probe.execute(sa.select(Artifact.id))).first() is not None
            if has_output:
                closed = True
                run_context(query).close()
                run_context(query).box.binding = None

    monkeypatch.setattr(manager, 'tenant_uow', close_after_commit)
    with pytest.raises(BoxValidationError, match='access has ended'):
        await api.export_files(query, ['/workspace/late.txt'])
    assert not run_context(query).outputs.exported and not run_context(query).outputs.receipts
    api.box.clear_selected_files.assert_not_awaited()
    async with actual_uow(context.workspace_uuid) as uow:
        expires_at = (await uow.execute(sa.select(Artifact.expires_at))).scalar_one()
    assert expires_at <= dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_export_finishing_source_cleanup_after_run_close_expires_accepted_files(artifact_store):
    from langbot.pkg.agent.runner.output_files import run_artifact_context
    import datetime as dt
    import sqlalchemy as sa
    from langbot.pkg.entity.persistence.artifact import Artifact

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    binding = make_binding('run', 'box', {}, 'run')
    query = SimpleNamespace(_execution_context=_CONTEXT, _run_context=bind_run(RunContext(), binding))
    context = run_artifact_context(query)
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('accepted.txt', b'a')])

    async def close_during_cleanup(*args):
        run_context(query).close()
        run_context(query).box.binding = None

    api.box.clear_selected_files = AsyncMock(side_effect=close_during_cleanup)
    with pytest.raises(BoxValidationError, match='access has ended'):
        await api.export_files(query, ['/workspace/accepted.txt'])
    api.box.clear_selected_files.assert_awaited_once()
    assert len(run_context(query).outputs.exported) == 1
    artifact_id = next(iter(run_context(query).outputs.exported.values()))['artifact_id']
    async with api.box.ap.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        expires_at = (await uow.execute(sa.select(Artifact.expires_at).where(Artifact.id == artifact_id))).scalar_one()
    assert expires_at <= dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_bound_upload_import_uses_authorized_bytes_and_preserves_initial_descriptor(artifact_store):
    from langbot.pkg.agent.runner.output_files import run_artifact_context
    from tests.utils.artifact_store import named_key_context

    box = BoxService(make_app(Mock()), client=Mock())
    box._available = True
    box.client.upload_file = AsyncMock()
    api = RunnerBoxService(box)
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    manager = await named_key_context(api.box.ap, _CONTEXT)
    asset = await api.box.ap.artifact_service.create(manager, 'uploaded.txt', b'bound upload', 'text/plain')
    original = File(name='uploaded.txt')
    query = SimpleNamespace(
        _execution_context=_CONTEXT,
        _run_context=bind_run(RunContext(), make_binding('run', 'box', {}, 'run')),
    )
    run_context(query).inputs.grant = InputGrant(manager, frozenset({asset['id']}))
    run_context(query).inputs.register(query, {asset['id']: original})
    api.box.ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
    await api.box.ap.artifact_service.bind_run_inputs(manager, run_artifact_context(query), [asset['id']])

    first = await api.import_attachments(query, [asset['id']])
    assert await api.import_attachments(query, [asset['id']]) == first
    box.client.upload_file.assert_awaited_once()
    assert box.client.upload_file.await_args.args == ('box', first['items'][0]['path'], b'bound upload')
    assert not hasattr(query, 'message_chain')
    assert not original.base64 and not original.url and not original.path
    await seed_run(api.box.ap, _CONTEXT, 'foreign-run')
    foreign = SimpleNamespace(
        _execution_context=_CONTEXT,
        _run_context=bind_run(RunContext(), make_binding('foreign-run', 'box', {}, 'foreign-run')),
    )
    run_context(foreign).inputs.grant = run_context(query).inputs.grant
    run_context(foreign).inputs.register(foreign, dict(run_context(query).inputs.files(query)))
    with pytest.raises(FileNotFoundError):
        await api.import_attachments(foreign, [asset['id']])
    other_asset = await api.box.ap.artifact_service.create(manager, 'unbound.txt', b'unbound', 'text/plain')
    run_context(query).inputs.grant = InputGrant(manager, frozenset({asset['id'], other_asset['id']}))
    run_context(query).inputs.register(query, {other_asset['id']: File(name='unbound.txt')})
    with pytest.raises(FileNotFoundError):
        await api.import_attachments(query, [other_asset['id']])
    box.client.upload_file.assert_awaited_once()


@pytest.mark.parametrize('local_first', [False, True])
@pytest.mark.asyncio
async def test_box_and_runner_outputs_share_handles_lock_and_budget(artifact_store, local_first, monkeypatch):
    from langbot.pkg.agent.runner import output_files

    api = service()
    await artifact_store(api.box.ap, _CONTEXT)
    await seed_run(api.box.ap, _CONTEXT, 'run')
    query = SimpleNamespace(_execution_context=_CONTEXT, variables={})
    session = await api.acquire(_CONTEXT, {'reuse_key': 'global'})

    async def upload(key):
        return (
            await output_files.register_run_output(api.box.ap, query, 'run', 'remote.txt', 'YQ==', 'text/plain', key)
        )['file']

    if local_first:
        remote = await upload('remote')
        assert run_context(query).box is None
        registered = run_context(query).outputs
    await api.bind(_CONTEXT, query, 'run', session['id'])
    if local_first:
        assert run_context(query).outputs is registered
    if not local_first:
        remote = await upload('remote')
    api.box.collect_selected_files = AsyncMock(return_value=[make_selected_file('box.txt', b'b')])
    result = await api.export_files(query, ['/workspace/box.txt'])
    box_file = next(row for row in result['items'] if row['name'] == 'box.txt')
    assert result['selected_ids'] == [box_file['id']]
    assert [item['id'] for item in result['items']] == [remote['id'], box_file['id']]
    assert output_files.outputs_for(query).lock is run_context(query).outputs.lock
    assert remote['id'] in run_context(query).outputs.exported
    assert box_file['id'] in run_context(query).outputs.exported
    chain = await exported_message(api.box.ap, query, [box_file['id'], remote['id']], consume=True)
    assert [item.name for item in chain] == ['box.txt', 'remote.txt']
    monkeypatch.setattr(output_files, 'MAX_RUN_OUTPUT_BYTES', 2)
    with pytest.raises(RunValidationError, match='limit'):
        await upload('another')
    assert (await upload('remote'))['id'] == remote['id']


@pytest.mark.parametrize(
    ('auto', 'target', 'tools', 'publication', 'expected'),
    [
        (False, {}, [], None, False),
        (True, {}, [], None, False),
        (False, {'target_id': 'g', 'target_type': 'group'}, [], None, False),
        (True, {'target_id': 'g', 'target_type': 'group'}, [], None, True),
        (False, {}, [{'tool_name': 'event_reply', 'tool_type': 'platform'}], None, False),
        (
            False,
            {'target_id': 'g', 'target_type': 'group'},
            [{'tool_name': 'event_reply', 'tool_type': 'plugin'}],
            None,
            False,
        ),
        (
            False,
            {'target_id': 'g', 'target_type': 'group'},
            [{'tool_name': 'event_reply', 'tool_type': 'platform', 'operations': ['read']}],
            None,
            False,
        ),
        (
            False,
            {'target_id': 'g', 'target_type': 'group'},
            [{'tool_name': 'event_reply', 'tool_type': 'platform', 'operations': ['call']}],
            None,
            True,
        ),
        (False, {}, [], {'producer_id': 'a'}, True),
    ],
)
def test_local_output_grant_requires_a_delivery_destination(auto, target, tools, publication, expected):
    from langbot.pkg.agent.runner.output_files import can_register_outputs

    assert can_register_outputs({'automatic_reply': auto, 'reply_target': target}, tools, publication) is expected


def test_boxless_output_registry_must_match_the_active_run_without_an_explicit_id():
    from langbot.pkg.agent.runner.output_files import RunOutputs, outputs_for

    stale = RunOutputs('old-run')
    query = SimpleNamespace(_run_context=RunContext(run_id='current-run', outputs=stale))
    with pytest.raises(RunValidationError, match='does not belong'):
        outputs_for(query)
    assert run_context(query).outputs is stale
    assert run_context(query).box is None


def test_guard_rejects_registry_replacement_even_for_the_same_run_id():
    from langbot.pkg.box.binding import BoxRunGuard

    state = bind_run(RunContext(), make_binding('run', 'box', {}, 'run'))
    query = SimpleNamespace(_run_context=state)
    original = state.outputs
    guard = BoxRunGuard(query)
    assert not hasattr(state.box.binding, 'outputs')
    state.outputs = output_files.RunOutputs('run')
    with pytest.raises(BoxValidationError):
        guard.check()
    with pytest.raises(RunValidationError):
        original.require_current(query)


def test_guard_rejects_replaced_box_even_if_the_binding_is_unchanged():
    from langbot.pkg.box.binding import BoxRunGuard

    binding = make_binding('run', 'box', {}, 'run')
    state = bind_run(RunContext(), binding)
    query = SimpleNamespace(_run_context=state)
    guard = BoxRunGuard(query)
    state.box = BoxContext(binding=binding)
    with pytest.raises(BoxValidationError, match='active run'):
        guard.check()
    assert not guard.is_current()


@pytest.mark.asyncio
async def test_scheduled_box_requires_its_own_acquisition_and_generation():
    api = service()
    api.box.get_status = AsyncMock(return_value={'available': True})
    task = 'scheduled-' + 'a' * 64
    first = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=task)))
    second = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=task)))
    other = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared='scheduled-' + 'b' * 64)))
    ordinary = await api.acquire('ws', {'reuse_key': task})
    assert (await api.status('ws', first))['required_reuse_key'] == task
    with pytest.raises(BoxValidationError):
        await api.acquire('ws', {'reuse_key': 'global'}, first)
    box = await api.acquire('ws', {'reuse_key': task}, first)
    assert box != ordinary
    assert [item['session_id'] for item in await api.sessions('ws')] == [ordinary['id']]
    assert [item['session_id'] for item in await api.sessions('ws', first)] == [box['id']]
    assert not await api.sessions('ws', other)
    for query, candidate in [(other, box), (second, box), (SimpleNamespace(), box), (first, ordinary)]:
        with pytest.raises(BoxValidationError, match='not found'):
            await api.bind('ws', query, 'run', candidate['id'])
    assert await api.acquire('ws', {'reuse_key': task}, second) == box
    a = await api.bind('ws', first, 'order', box['id'])
    b = await api.bind('ws', second, 'finance', box['id'])
    assert a['box_id'] == b['box_id'] and a['outbox'] != b['outbox']
    stale = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=task)))
    run_context(stale).box.receipts[box['id']] = replace(run_context(first).box.binding.handle, generation='expired')
    with pytest.raises(BoxValidationError, match='not found'):
        await api.bind('ws', stale, 'stale', box['id'])


@pytest.mark.asyncio
async def test_global_only_policy_never_merges_scoped_tasks():
    api = service()
    api.box.managed_admission_required = True
    api.box.get_status = AsyncMock(return_value={'available': True})
    api.box.custom_session_scope = AsyncMock(return_value=False)
    assert (await api.status('ws'))['required_reuse_key'] == 'global'
    scope = 'scheduled-' + 'c' * 64
    query = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=scope)))
    with pytest.raises(BoxValidationError, match='Isolated'):
        await api.status('ws', query)
    with pytest.raises(BoxValidationError, match='Isolated'):
        await api.acquire('ws', {'reuse_key': scope}, query)
    api.box.create_session.assert_not_called()


@pytest.mark.asyncio
async def test_shared_workflow_box_pins_generation_and_requires_each_runner_to_acquire():
    api = service()
    api.box.get_status = AsyncMock(return_value={'available': True})
    shared = SharedSandbox.for_workflow('ws', 'run')
    first = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=shared)))
    second = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=shared)))
    key = (await api.status('ws', first))['required_reuse_key']
    assert key == shared.scope
    with pytest.raises(BoxValidationError, match='own sandbox scope'):
        await api.acquire('ws', {'reuse_key': 'global'}, first)
    handle = await api.acquire('ws', {'reuse_key': key}, first)
    assert shared.receipt == (handle['id'], f'gen-{key}')
    assert not await api.sessions('ws', second)
    assert not await api.sessions('ws')
    with pytest.raises(BoxValidationError, match='not found'):
        await api.bind('ws', second, 'two', handle['id'])
    assert await api.acquire('ws', {'reuse_key': key}, second) == handle
    assert api.box.create_session.await_args.args[1]['expected_session_generation'] == shared.receipt[1]
    await api.bind('ws', second, 'two', handle['id'])
    # An incompatible Runtime must not silently swap a session even if its logical ID matches.
    api.box.create_session = AsyncMock(return_value={'session_id': handle['id'], 'session_generation': 'new'})
    third = SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=shared)))
    with pytest.raises(BoxSessionNotFoundError, match='expired'):
        await api.acquire('ws', {'reuse_key': key}, third)
    assert not await api.sessions('ws', third)
    assert shared.receipt == (handle['id'], f'gen-{key}')


@pytest.mark.asyncio
async def test_shared_workflow_box_rejects_invalid_or_conflicting_scopes_before_rpc():
    api = service()
    shared = SharedSandbox.for_workflow('ws', 'run')
    for query in (
        SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=SharedSandbox.for_workflow('other', 'run')))),
        SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=shared, agent_turn=object()))),
        SimpleNamespace(_run_context=RunContext(box=BoxContext(shared=shared.scope))),
        SimpleNamespace(_run_context=RunContext(box=BoxContext(shared='scheduled-unsafe'))),
    ):
        with pytest.raises(BoxValidationError):
            await api.acquire('ws', {'reuse_key': shared.scope}, query)
        with pytest.raises(BoxValidationError):
            await api.sessions('ws', query)
        with pytest.raises(BoxValidationError):
            await api.bind('ws', query, 'invocation', shared.scope)
    api.box.create_session.assert_not_awaited()
    api.box.client.get_sessions.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['text', 'image', 'delivery', 'budget'])
async def test_large_output_yields_to_event_loop(operation, monkeypatch):
    from langbot.pkg.storage import artifact_reader

    loop = asyncio.get_running_loop()
    owner = threading.get_ident()
    heartbeat = threading.Event()
    module, name = {
        'text': (artifact_reader, '_read_content'),
        'image': (artifact_reader, '_read_content'),
        'delivery': (output_files, '_encode_attachment'),
        'budget': (output_files, '_content_bytes'),
    }[operation]
    worker = getattr(module, name)

    def check_responsiveness(*args, **kwargs):
        # A fast executor future can already be done when awaited. Keep the
        # worker in flight until the loop has answered its own callback.
        assert threading.get_ident() != owner
        heartbeat.clear()
        loop.call_soon_threadsafe(heartbeat.set)
        result = worker(*args, **kwargs)
        assert heartbeat.wait(timeout=5), 'Event loop did not respond while the worker was running'
        return result

    monkeypatch.setattr(module, name, check_responsiveness)
    if operation == 'text':
        data = '猫'.encode() * 1024**2
        result = await read_artifact_content(data, {}, offset=1)
        assert heartbeat.is_set()
        window = json.loads(result[0]['text'])
        assert window['text'] == '猫' * 8192
        assert window['total_chars'] == 1024**2
        return

    data = b'\x89PNG\r\n\x1a\n' + bytes(3 * 1024**2)
    meta = {'name': '猫".png', 'mime_type': 'image/png', 'size': len(data)}
    url = 'data:image/png;base64,' + base64.b64encode(data).decode('ascii')
    outputs = output_files.RunOutputs('run', exported={'item': {**meta, 'type': 'Image', 'artifact_id': 'x'}})
    query = SimpleNamespace(_execution_context=_CONTEXT, _run_context=RunContext(outputs=outputs))
    source = AsyncMock(return_value={'content': data, 'metadata': meta})
    ap = SimpleNamespace(artifact_service=SimpleNamespace(read_run_output=source))

    if operation == 'image':
        result = await read_artifact_content(data, meta)
        assert result[1]['image_base64'] == url
    elif operation == 'delivery':
        message = await exported_message(ap, query, ['item'])
        assert message[0].base64 == url
    else:
        expected = [
            {'type': 'text', 'text': json.dumps({'artifact': meta, 'mode': 'image'}, ensure_ascii=False)},
            {'type': 'image_base64', 'image_base64': url},
        ]
        size = len(json.dumps(expected, ensure_ascii=False).encode())

        def measure(value, **kwargs):
            assert threading.get_ident() != owner
            serialized = json.dumps(value, **kwargs)
            assert len(serialized) < 1024
            return serialized

        monkeypatch.setattr(output_files, 'json', SimpleNamespace(dumps=measure))
        with pytest.raises(RunValidationError, match='budget'):
            await output_files.read_run_file(ap, query, 'item', max_total_bytes=size - 1)
        assert outputs.read_content_bytes == 0
        result = await output_files.read_run_file(ap, query, 'item', max_total_bytes=size)
        assert result == {'contents': expected}
        assert outputs.read_content_bytes == size
    assert heartbeat.is_set()


@pytest.mark.asyncio
async def test_stale_selection_cannot_change_new_run_or_allocate_resources():
    api = service()
    query = SimpleNamespace()

    async def replace_run(context):
        query._run_context = RunContext(box=BoxContext(backend='docker', limits={'revision': 'new'}, e2b_config={}))
        return {'backend': 'e2b', 'limits': {'revision': 'old'}, 'e2b': {'revision': 'old'}}

    api.box.resolve_workspace_selection.side_effect = replace_run
    with pytest.raises(BoxValidationError, match='ended'):
        await api.acquire('ws', {'reuse_key': 'demo'}, query)
    assert run_context(query).box.limits == {'revision': 'new'}
    assert run_context(query).box.e2b_config == {}
    api.box.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_acquisition_already_closed_does_not_reinstall_empty_receipts():
    api = service()
    query = SimpleNamespace()
    run_context(query).close()
    assert run_context(query).box is None
    with pytest.raises(BoxValidationError, match='ended'):
        await api.acquire('ws', {'reuse_key': 'demo'}, query)
    assert run_context(query).box is None
    api.box.resolve_workspace_selection.assert_not_awaited()


@pytest.mark.asyncio
async def test_queued_acquire_uses_the_confirmed_managed_generation():
    from langbot.pkg.box.managed_turn import ManagedBoxTurn

    api = service()
    api.box.managed_admission_required = True
    query = SimpleNamespace(_run_context=RunContext(box=BoxContext(managed_turn=ManagedBoxTurn('run', _CONTEXT))))
    started, proceed = asyncio.Event(), asyncio.Event()
    create = api.box.create_session.side_effect

    async def delayed(context, spec, **kwargs):
        started.set()
        await proceed.wait()
        return await create(context, spec, **kwargs)

    api.box.create_session.side_effect = delayed

    async def acquire():
        return await api.acquire('ws', {'reuse_key': 'global'}, query)

    first = asyncio.create_task(acquire())
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(acquire())
    await asyncio.sleep(0)
    proceed.set()
    assert await first == await second
    assert api.box.create_session.await_args.args[1].get('expected_session_generation') == 'gen-global'
    await run_context(query).box.managed_turn.finish(api.box.client)


@pytest.mark.asyncio
async def test_open_serializes_binding_and_rejects_a_losing_key_before_allocation():
    api = service()
    query = SimpleNamespace()
    state = RunContext.start(query, 'run', _CONTEXT, box=BoxContext(backend='docker'))
    entered, proceed = asyncio.Event(), asyncio.Event()
    create = api.box.create_session.side_effect

    async def delayed(*args, **kwargs):
        entered.set()
        await proceed.wait()
        return await create(*args, **kwargs)

    api.box.create_session.side_effect = delayed
    first = asyncio.create_task(api.open(_CONTEXT, query, 'run', {'reuse_key': 'first'}))
    await asyncio.wait_for(entered.wait(), timeout=3)
    second = asyncio.create_task(api.open(_CONTEXT, query, 'run', {'reuse_key': 'second'}))
    explicit = asyncio.create_task(api.bind(_CONTEXT, query, 'run', 'somewhere-else'))
    await asyncio.sleep(0)
    assert not second.done() and not explicit.done()
    proceed.set()
    result = await first
    for losing in (second, explicit):
        with pytest.raises(BoxValidationError, match='cannot change'):
            await losing
    assert await api.open(_CONTEXT, query, 'run', {'reuse_key': 'first'}) == result
    assert state.box.receipts[result['box_id']] is state.box.binding.handle
    assert state.outputs is output_files.outputs_for(query)
    api.box.create_session.assert_awaited_once()
    api.box.client.get_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_closed_open_cannot_obtain_the_reused_query_binding():
    api = service()
    query = SimpleNamespace()
    old = RunContext.start(query, 'old', _CONTEXT)
    pending = asyncio.Event()
    release = asyncio.Event()
    get_session = api.box.client.get_session.side_effect

    async def delayed(sid, **kwargs):
        pending.set()
        await release.wait()
        return get_session(sid, **kwargs)

    api.box.client.get_session.side_effect = delayed
    task = asyncio.create_task(api.open(_CONTEXT, query, 'old', {'reuse_key': 'key'}))
    await asyncio.wait_for(pending.wait(), timeout=3)
    original_box = old.box
    assert original_box is not None
    old.close()
    assert old.box is original_box
    with pytest.raises(RunValidationError, match='active'):
        RunContext.start(query, 'new', _CONTEXT)
    old.release()
    new = RunContext.start(query, 'new', _CONTEXT)
    release.set()
    with pytest.raises(BoxValidationError, match='ended'):
        await task
    assert new.box is None and new.outputs is None
    assert old.box is None
    assert original_box.binding is None and not original_box.receipts
    with pytest.raises(BoxValidationError, match='ended'):
        await api.open(_CONTEXT, query, 'old', {'reuse_key': 'key'})
    assert new.box is None
    api.box.create_session.assert_awaited_once()


@pytest.mark.asyncio
async def test_open_rejects_replaced_session_between_creation_and_binding():
    api = service()
    query = SimpleNamespace()
    state = RunContext.start(query, 'run', _CONTEXT)
    api.box.client.get_session.side_effect = lambda sid, **kw: {'session_id': sid, 'session_generation': 'replaced'}
    with pytest.raises(BoxValidationError, match='no longer available'):
        await api.open(_CONTEXT, query, 'run', {'reuse_key': 'key'})
    assert state.box.binding is None and state.outputs is None
    assert len(state.box.receipts) == 1


def test_run_attaches_one_box_only_on_demand_and_never_after_release():
    from langbot.pkg.box.binding import binding_for

    query = SimpleNamespace(_execution_context=_CONTEXT)
    run = RunContext.start(query, None, _CONTEXT)
    with pytest.raises(RunValidationError):
        run.ensure_box()
    run.activate('first')
    inputs = run.inputs
    outputs = output_files.outputs_for(query, run_id='first', create=True)
    with pytest.raises(BoxValidationError, match='bind a Box'):
        binding_for(query)
    assert run.box is None

    attached = run.ensure_box()
    assert isinstance(attached, BoxContext)
    assert run_context(query).ensure_box() is attached
    assert run.inputs is inputs and run.outputs is outputs
    run.release()
    successor = RunContext.start(query, 'second', _CONTEXT)
    with pytest.raises(RunValidationError, match='ended'):
        run.ensure_box()
    assert run.box is None and successor.box is None
    second = successor.ensure_box()
    assert second is not attached and second.binding_lock is not attached.binding_lock
    assert successor.outputs is None and successor.inputs is not inputs
    successor.release()


@pytest.mark.asyncio
@pytest.mark.parametrize('replaced', [False, True])
async def test_concurrent_box_setup_belongs_to_one_run(replaced):
    api = service()
    api.box.get_status = AsyncMock(return_value={'available': True})
    query = SimpleNamespace(_execution_context=_CONTEXT)
    run = RunContext.start(query, 'first', _CONTEXT)
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def setup(box):
        assert box is run.box
        entered.set()
        await proceed.wait()

    prepare = AsyncMock(side_effect=setup)
    run.box_setup = prepare
    assert run.box is None
    first = asyncio.create_task(api.status(_CONTEXT, query))
    await asyncio.wait_for(entered.wait(), timeout=3)
    second = asyncio.create_task(api.status(_CONTEXT, query))
    await asyncio.sleep(0)
    api.box.get_status.assert_not_awaited()
    if replaced:
        run.release()
        successor = RunContext.start(query, 'second', _CONTEXT)
    proceed.set()
    if replaced:
        for pending in (first, second):
            with pytest.raises(BoxValidationError, match='ended'):
                await pending
        api.box.get_status.assert_not_awaited()
        assert run.box is None and successor.box is None
    else:
        results = await asyncio.gather(first, second)
        assert all(result['available'] for result in results)
        assert api.box.get_status.await_count == 2
        assert run.box.binding is None
    assert run.box_setup is None
    prepare.assert_awaited_once()
    api.box.create_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_context_owns_selection_receipts_and_outputs_until_close():
    import copy
    from langbot.pkg.box.binding import binding_for

    api = service()
    query = SimpleNamespace(_execution_context=_CONTEXT)
    state = RunContext.start(query, 'first', _CONTEXT, box=BoxContext(backend='docker'))
    await api.open(_CONTEXT, query, 'first', {'reuse_key': 'shared'})
    child = copy.copy(query)
    assert run_context(child) is state and binding_for(child) is state.box.binding
    assert set(vars(query)) == {'_execution_context', '_run_context'}
    with pytest.raises(RunValidationError, match='active'):
        RunContext.start(query, 'second', _CONTEXT)
    attached = state.box
    state.close()
    assert state.outputs.closed and state.closing
    assert state.box is attached and not attached.receipts
    with pytest.raises(BoxValidationError, match='ended'):
        binding_for(child)
    state.release()
    next_run = RunContext.start(query, 'second', _CONTEXT)
    assert run_context(child) is state and run_context(query) is next_run
    assert state.box is None and state.outputs is None
    assert attached.binding is None and attached.e2b_config is None
    assert next_run.box is None and not next_run.closing


@pytest.mark.asyncio
@pytest.mark.parametrize('request_name', ['sessions', 'status'])
async def test_discovery_cannot_follow_reusable_query(request_name):
    api = service()
    query = SimpleNamespace(_execution_context=_CONTEXT)
    original = RunContext.start(query, 'old', _CONTEXT, box=BoxContext(shared='scheduled-' + 'a' * 64))

    async def replace_query(*args, **kwargs):
        original.release()
        RunContext.start(query, 'new', _CONTEXT)
        if request_name == 'status':
            return {'available': True}
        return [{'session_id': 'runner-unrelated', 'session_generation': 'g2'}]

    api.box.client.get_sessions = AsyncMock(side_effect=replace_query)
    api.box.get_status = AsyncMock(side_effect=replace_query)
    with pytest.raises(BoxValidationError):
        await getattr(api, request_name)(_CONTEXT, query)
    assert run_context(query).run_id == 'new'


@pytest.mark.asyncio
async def test_queued_export_cannot_follow_reusable_query():
    api = service()
    query = SimpleNamespace(_execution_context=_CONTEXT)
    previous = RunContext.start(query, 'old', _CONTEXT)
    bind_run(previous, make_binding('old', 'box-a', {}, 'old'))
    api.box.collect_selected_files = AsyncMock(side_effect=BoxValidationError('should not be called'))
    async with previous.outputs.lock:
        task = asyncio.create_task(api.export_files(query, ['/workspace/report']))
        await asyncio.sleep(0)
        previous.release()
        current = RunContext.start(query, 'new', _CONTEXT)
        bind_run(current, make_binding('new', 'box-b', {}, 'new'))
    with pytest.raises(BoxValidationError):
        await task
    api.box.collect_selected_files.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['read', 'message'])
async def test_late_old_output_is_not_returned_after_close(operation):
    api = service()
    query = SimpleNamespace(_execution_context=_CONTEXT)
    previous = RunContext.start(query, 'old', _CONTEXT)
    files = output_files.outputs_for(query, run_id='old', create=True)
    files.exported['out'] = {'artifact_id': 'asset', 'name': 'report.txt', 'type': 'File'}

    async def delayed(context, key):
        assert context.trigger_principal.run_id == 'old'
        previous.release()
        RunContext.start(query, 'new', _CONTEXT)
        return {'content': b'old output', 'metadata': {'name': 'report.txt', 'mime_type': 'text/plain'}}

    api.box.ap.artifact_service = SimpleNamespace(read_run_output=delayed)
    with pytest.raises(RunValidationError):
        if operation == 'read':
            await output_files.read_run_file(api.box.ap, query, 'out')
        else:
            await exported_message(api.box.ap, query, ['out'])
    assert not files.read_content_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize('operation', ['read', 'commit', 'delivery'])
async def test_queued_old_output_does_not_operate_on_the_next_run(operation):
    api = service()
    storage = api.box.ap.artifact_service = SimpleNamespace(
        read_run_output=AsyncMock(side_effect=AssertionError('unexpected read')),
        commit_run_outputs=AsyncMock(side_effect=AssertionError('unexpected commit')),
    )
    query = SimpleNamespace(_execution_context=_CONTEXT)
    previous = RunContext.start(query, 'old', _CONTEXT)
    outputs = output_files.outputs_for(query, run_id='old', create=True)

    # A queued action must not be allowed to use a future registry's file IDs.
    async def deliver():
        async with output_files.locked_outputs(query, run_id='old'):
            await exported_message(api.box.ap, query, ['future'], consume=True)

    async with outputs.lock:
        if operation == 'delivery':
            request = deliver()
        elif operation == 'read':
            request = output_files.read_run_file(api.box.ap, query, 'future')
        else:
            request = output_files.commit_run_files(api.box.ap, query, ['future'])
        pending = asyncio.create_task(request)
        await asyncio.sleep(0)
        previous.release()
        RunContext.start(query, 'new', _CONTEXT)
        replacement = output_files.outputs_for(query, run_id='new', create=True)
        replacement.exported['future'] = {'artifact_id': 'new-artifact'}
    with pytest.raises(RunValidationError):
        await pending
    storage.read_run_output.assert_not_awaited()
    storage.commit_run_outputs.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('network', ['off', 'on'])
async def test_managed_box_discovery_only_lists_sessions_the_runner_can_bind(network):
    api = service()
    api.box.managed_admission_required = True
    sessions = [
        {'session_id': name, 'backend_name': 'opensandbox', 'network': mode, 'session_generation': 'one'}
        for name, mode in (('assistant', network), ('runner-public', 'on'), ('global', 'off'))
    ]
    api.box.client.get_sessions = AsyncMock(return_value=sessions)
    api.box.client.get_session.side_effect = lambda sid, **kw: next(s for s in sessions if s['session_id'] == sid)
    query = SimpleNamespace(_execution_context=_CONTEXT)
    for sid in ('assistant', 'runner-public'):
        with pytest.raises(BoxValidationError, match='Box not found'):
            await api.bind(_CONTEXT, query, 'run', sid)
    assert [item['session_id'] for item in await api.sessions(_CONTEXT, query)] == ['global']
    assert [item['session_id'] for item in await api.sessions(_CONTEXT)] == ['global']


@pytest.mark.asyncio
@pytest.mark.parametrize('names', [['b', 'a'], ['a'], ['a', 'a']])
async def test_box_rejects_reordered_or_incomplete_snapshot_results(names):
    from langbot_plugin.box.file_rpc import checked_record
    from tests.utils.box import make_query

    box = BoxService(make_app(Mock()), client=Mock())
    box._available = True
    box.require_workspace_sandbox = AsyncMock(return_value=_CONTEXT)
    box._transfers.cleanup_file_batch = AsyncMock()
    box.client.download_file = AsyncMock()

    async def respond(*args, file_request, **kwargs):
        files = [
            {'index': 'ab'.index(name), 'filename': name * 32 + '.bin', 'size': 1, 'sha256': '0' * 64} for name in names
        ]
        receipt = checked_record(file_request, {'ok': True, 'op': 'snapshot', 'files': files})
        return SimpleNamespace(ok=True, file_result=receipt)

    box._execute_spec_payload_result = respond
    with pytest.raises(BoxValidationError, match='box.export.invalid_response'):
        await box.collect_selected_files(make_query(), ['/workspace/a', '/workspace/b'])
    box.client.download_file.assert_not_awaited()
    box._transfers.cleanup_file_batch.assert_awaited_once()
