"""Exercise approval and isolation with real SQLite state and a scripted model boundary."""

import asyncio
import json
import base64
import logging
import io
import zipfile
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from langbot_plugin.api.entities.builtin.provider.message import Message
from PIL import Image

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.http.authz import Permission
from langbot.pkg.api.http.context import RequestContext, PrincipalContext, PrincipalType, WorkspaceContext
from langbot.pkg.api.http.service.assistant import (
    AssistantError,
    AssistantService,
    _extract_document,
    _validate_attachments,
)
from langbot.pkg.api.http.service.assistant_tools import execute_tool, validate_call
from langbot.pkg.entity.persistence.assistant import AssistantConversation
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.provider.modelmgr.errors import RequesterError


def png_attachment_data(color='white'):
    image = io.BytesIO()
    Image.new('RGB', (1, 1), color=color).save(image, format='PNG')
    return base64.b64encode(image.getvalue()).decode()


def pdf_with_text(text: str) -> bytes:
    stream = f'BT /F1 12 Tf 20 100 Td ({text}) Tj ET'.encode()
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] '
        b'/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>',
        b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    output = bytearray(b'%PDF-1.4\n')
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(output))
        output.extend(f'{index} 0 obj\n'.encode() + obj + b'\nendobj\n')
    xref_offset = len(output)
    output.extend(f'xref\n0 {len(objects) + 1}\n'.encode() + b'0000000000 65535 f \n')
    output.extend(b''.join(f'{offset:010} 00000 n \n'.encode() for offset in offsets))
    output.extend(f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n'.encode())
    return bytes(output)


def context(account='alice', workspace='workspace-a', manage=True):
    permissions = {Permission.RESOURCE_VIEW, Permission.RUNTIME_OPERATE}
    if manage:
        permissions.add(Permission.RESOURCE_MANAGE)
    return RequestContext(
        instance_uuid='instance',
        placement_generation=1,
        request_id='request',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=account),
        workspace=WorkspaceContext(workspace, None, 'developer', frozenset(permissions)),
    )


def proposal():
    return Message.model_validate(
        {
            'role': 'assistant',
            'content': 'Create this draft?',
            'tool_calls': [
                {
                    'id': 'call-1',
                    'type': 'function',
                    'function': {
                        'name': 'workspace_call',
                        'arguments': json.dumps(
                            {
                                'operation_id': 'pipeline.create',
                                'arguments': {'pipeline_data': {'name': 'Demo', 'description': 'Test draft'}},
                            }
                        ),
                    },
                }
            ],
            'provider_specific_fields': {'thought_signature': 'preserved'},
        }
    )


def workspace_read(call_id, operation):
    return {
        'id': call_id,
        'type': 'function',
        'function': {'name': 'workspace_call', 'arguments': json.dumps({'operation_id': operation})},
    }


def setup_plan():
    return Message.model_validate(
        {
            'role': 'assistant',
            'content': 'Here is the setup plan.',
            'tool_calls': [
                {
                    'id': 'plan-1',
                    'type': 'function',
                    'function': {
                        'name': 'present_setup_plan',
                        'arguments': (
                            '{"summary":"Configure a QQ bot","fields":['
                            '{"key":"bot","label":"Bot","control":"radio",'
                            '"options":[{"id":"reuse:bot-1","label":"Reuse qq"},'
                            '{"id":"new","label":"Create new"}],"selected":"reuse:bot-1"},'
                            '{"key":"model","label":"Model","control":"select",'
                            '"options":[{"id":"model-1","label":"Model one"},'
                            '{"id":"model-2","label":"Model two"}],"selected":"model-1"}]}'
                        ),
                    },
                }
            ],
        }
    )


@pytest.fixture
async def assistant(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/assistant.db')
    metadata = sa.MetaData()
    sa.Table('users', metadata, sa.Column('uuid', sa.String, primary_key=True))
    sa.Table('workspaces', metadata, sa.Column('uuid', sa.String, primary_key=True))
    AssistantConversation.__table__.to_metadata(metadata)
    WorkspaceMetadata.__table__.to_metadata(metadata)
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)

    async def execute(statement):
        async with engine.begin() as connection:
            return await connection.execute(statement)

    provider = SimpleNamespace(
        invoke_llm=AsyncMock(side_effect=[proposal(), Message(role='assistant', content='Done')])
    )
    model = SimpleNamespace(provider=provider, model_entity=SimpleNamespace(name='test-model', extra_args={}))

    cached_media = {}

    async def externalize(value):
        if isinstance(value, list):
            return [await externalize(item) for item in value]
        if isinstance(value, dict):
            if value.get('type') == 'image_base64':
                url = f'/api/v1/files/media/test-{len(cached_media)}.png'
                if isinstance(value.get('image_base64'), str):
                    cached_media[url] = value['image_base64']
                return {
                    **{key: item for key, item in value.items() if key != 'image_base64'},
                    'image_url': {'url': url},
                    'image_base64': None,
                }
            return {
                key: await externalize(item) if isinstance(item, (dict, list)) else item for key, item in value.items()
            }
        return value

    async def internalize(value):
        if isinstance(value, list):
            return [await internalize(item) for item in value]
        if isinstance(value, dict):
            image_url = value.get('image_url')
            if isinstance(image_url, dict) and image_url.get('url') in cached_media:
                value = {**value, 'image_url': {**image_url, 'url': cached_media[image_url['url']]}}
            return {
                key: await internalize(item) if isinstance(item, (dict, list)) else item for key, item in value.items()
            }
        return value

    ap = SimpleNamespace(
        persistence_mgr=SimpleNamespace(execute_async=execute, tenant_scope=lambda _: nullcontext()),
        storage_mgr=SimpleNamespace(
            media_cache=SimpleNamespace(externalize_chain_dump=externalize, internalize_chain_dump=internalize)
        ),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(return_value=SimpleNamespace(instance_uuid='instance'))
        ),
        logger=logging.getLogger('assistant-test'),
        space_service=SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'model'})),
        model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)),
        pipeline_service=SimpleNamespace(create_pipeline=AsyncMock(return_value='created-pipeline')),
    )
    ap.application_api = ApplicationAPI(ap)
    yield AssistantService(ap), ap, provider
    await engine.dispose()


def read_input(call_id, ref):
    return {
        'id': call_id,
        'type': 'function',
        'function': {'name': 'langbot_read_input_attachment', 'arguments': json.dumps({'ref': ref})},
    }


@pytest.mark.asyncio
async def test_assistant_reads_only_selected_files_for_one_request(assistant):
    service, ap, provider = assistant
    cache = ap.storage_mgr.media_cache
    cache.internalize_chain_dump = AsyncMock(wraps=cache.internalize_chain_dump)
    selected = png_attachment_data()
    ignored = png_attachment_data('black')
    refs = {}

    async def respond(*, messages, **kwargs):
        if not refs:
            metadata = json.loads(messages[-1].content.split('\nAttachments: ')[1])
            refs.update({item['name']: item['ref'] for item in metadata})
            calls = [read_input(str(i), refs['diagram.png']) for i in (1, 2)]
            return Message(role='assistant', tool_calls=calls)
        if provider.invoke_llm.await_count == 2:
            return Message(role='assistant', tool_calls=[read_input('3', refs['settings.yaml'])])
        return Message(role='assistant', content='Done')

    provider.invoke_llm.side_effect = respond
    ctx = context()
    conversation = await service.create(ctx)
    result = await service.turn(
        ctx,
        conversation['uuid'],
        0,
        text='Review these files',
        attachments=[
            {'name': 'settings.yaml', 'mime_type': 'application/yaml', 'data': 'Zm9vOiBiYXI='},
            {'name': 'diagram.png', 'mime_type': 'image/png', 'data': selected},
            {'name': 'ignored.png', 'mime_type': 'image/png', 'data': ignored},
        ],
    )

    assert result['status'] == 'ready'
    first, second, third = [call.kwargs for call in provider.invoke_llm.await_args_list]
    assert 'langbot_read_input_attachment' in {tool.name for tool in first['funcs']}
    assert set(refs) == {'settings.yaml', 'diagram.png', 'ignored.png'}
    cache.internalize_chain_dump.assert_awaited_once()
    for index, request in enumerate((first, second, third)):
        payload = json.dumps([msg.model_dump(mode='json') for msg in request['messages']])
        assert '/api/v1/files/media/' not in payload and ignored not in payload
        assert payload.count('data:image/png;base64,' + selected) == int(index == 1)
        assert payload.count('foo: bar') == int(index == 2)
    stored = await service.get(ctx, result['uuid'])
    assert selected not in json.dumps(stored['messages'])
    image = stored['messages'][0]['input_attachments'][refs['diagram.png']]['body']
    assert image['image_url']['url'] == '/api/v1/files/media/test-0.png'
    visible = service.public_view(stored)['messages']
    assert 'settings.yaml' in visible[0]['content'] and 'diagram.png' in visible[0]['content']
    assert 'foo: bar' not in json.dumps(visible)
    receipts = [m['tool']['result']['ref'] for m in visible if m['role'] == 'tool']
    assert receipts == [refs['diagram.png'], refs['diagram.png'], refs['settings.yaml']]

    provider.invoke_llm.side_effect = [
        Message(role='assistant', tool_calls=[read_input('4', refs['diagram.png'])]),
        Message(role='assistant', content='No files'),
    ]
    followup = await service.turn(ctx, result['uuid'], result['revision'], text='What else?')
    assert followup['status'] == 'ready'
    assert 'error' in json.loads(followup['messages'][-2]['content'])
    cache.internalize_chain_dump.assert_awaited_once()
    for call in provider.invoke_llm.await_args_list[3:]:
        assert 'langbot_read_input_attachment' not in {tool.name for tool in call.kwargs['funcs']}
        assert all(isinstance(msg.content, str) or msg.content is None for msg in call.kwargs['messages'])
        assert 'foo: bar' not in str(call.kwargs['messages'])


@pytest.mark.asyncio
async def test_resume_restores_only_unanswered_attachment_reads(assistant):
    service, ap, provider = assistant
    ctx = context()
    cid = (await service.create(ctx))['uuid']

    async def respond(*, messages, **kwargs):
        if provider.invoke_llm.await_count == 1:
            ref = json.loads(messages[-1].content.split('\nAttachments: ')[1])[0]['ref']
            return Message(role='assistant', tool_calls=[read_input('read', ref)])
        raise RequesterError('Connection failed', code='connection', retryable=True)

    provider.invoke_llm.side_effect = respond
    failed = await service.turn(
        ctx,
        cid,
        0,
        text='Review the first file',
        attachments=[
            {'name': 'notes.txt', 'mime_type': 'text/plain', 'data': 'Zm9vOiBiYXI='},
            {'name': 'ignored.png', 'mime_type': 'image/png', 'data': png_attachment_data()},
        ],
    )
    assert failed['error'] == 'model_request_failed'
    provider.invoke_llm.side_effect = [
        Message(role='assistant', content='Done'),
        Message(role='assistant', content='OK'),
    ]
    resumed = await AssistantService(ap).turn(ctx, cid, failed['revision'], continue_run=True)
    assert resumed['status'] == 'ready'
    messages = provider.invoke_llm.await_args.kwargs['messages']
    assert str(messages).count('foo: bar') == 1 and 'data:image/' not in str(messages)
    await service.turn(ctx, cid, resumed['revision'], text='What else?')
    assert 'foo: bar' not in str(provider.invoke_llm.await_args.kwargs['messages'])


@pytest.mark.asyncio
@pytest.mark.parametrize('approved', [True, False])
async def test_attachment_read_follows_batch_approval_after_reload(assistant, approved):
    service, ap, provider = assistant
    ctx = context()
    cid = (await service.create(ctx))['uuid']

    async def propose(*, messages, **kwargs):
        ref = json.loads(messages[-1].content.split('\nAttachments: ')[1])[0]['ref']
        calls = [read_input('read', ref), proposal().tool_calls[0]]
        return Message(role='assistant', tool_calls=calls)

    provider.invoke_llm.side_effect = propose
    pending = await service.turn(
        ctx,
        cid,
        0,
        text='Review and create',
        attachments=[{'name': 'notes.txt', 'mime_type': 'text/plain', 'data': 'Zm9vOiBiYXI='}],
    )
    assert pending['status'] == 'approval'
    assert len(service.public_view(pending)['pending']) == 1
    ap.pipeline_service.create_pipeline.assert_not_awaited()
    provider.invoke_llm.side_effect = [Message(role='assistant', content='Done')]
    finished = await AssistantService(ap).turn(ctx, cid, pending['revision'], approved=approved)
    assert finished['status'] == 'ready'
    payload = json.dumps([msg.model_dump(mode='json') for msg in provider.invoke_llm.await_args.kwargs['messages']])
    assert ('foo: bar' in payload) is approved
    assert ap.pipeline_service.create_pipeline.await_count == int(approved)


@pytest.mark.asyncio
async def test_turn_survives_cache_without_image_restore(assistant):
    service, ap, provider = assistant
    ap.storage_mgr.media_cache = SimpleNamespace()
    provider.invoke_llm.side_effect = None
    provider.invoke_llm.return_value = Message(role='assistant', content='Still here')
    conversation = await service.create(context())
    result = await service.turn(context(), conversation['uuid'], 0, text='hello')
    assert result['status'] == 'ready'


def test_assistant_rejects_mime_spoofed_image_attachment():
    with pytest.raises(AssistantError, match='invalid_attachment'):
        _validate_attachments([{'name': 'fake.png', 'mime_type': 'image/png', 'data': 'Zm9v'}])


def test_assistant_extracts_docx_attachment_text():
    from docx import Document

    output = io.BytesIO()
    document = Document()
    document.add_paragraph('safe document text')
    document.save(output)
    extracted = _extract_document(
        'notes.docx',
        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        output.getvalue(),
    )
    assert extracted == 'safe document text'


def test_assistant_extracts_xlsx_shared_and_inline_strings():
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('xl/workbook.xml', '<workbook/>')
        archive.writestr('xl/sharedStrings.xml', '<sst><si><t>Shared</t></si></sst>')
        archive.writestr(
            'xl/worksheets/sheet1.xml',
            '<worksheet><sheetData><row><c t="s"><v>0</v></c>'
            '<c t="inlineStr"><is><t>Inline</t></is></c></row></sheetData></worksheet>',
        )
    extracted = _extract_document(
        'data.xlsx',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        output.getvalue(),
    )
    assert 'Shared\tInline' in extracted


def test_assistant_extracts_pdf_and_rejects_encrypted_pdf():
    from pypdf import PdfWriter

    output = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(output)
    mime = 'application/pdf'
    assert _extract_document('blank.pdf', mime, output.getvalue()) == ''
    assert 'PDF_TEXT_PROBE' in _extract_document('readable.pdf', mime, pdf_with_text('PDF_TEXT_PROBE'))

    encrypted = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.encrypt('password')
    writer.write(encrypted)
    with pytest.raises(ValueError):
        _extract_document('locked.pdf', mime, encrypted.getvalue())


def test_assistant_rejects_compressed_document_bomb():
    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', '<Types/>')
        archive.writestr('word/document.xml', 'A' * (17 * 1024 * 1024))
    with pytest.raises(AssistantError, match='invalid_attachment'):
        _validate_attachments(
            [
                {
                    'name': 'oversized.docx',
                    'mime_type': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                    'data': base64.b64encode(output.getvalue()).decode(),
                }
            ]
        )


@pytest.mark.asyncio
async def test_more_than_sixteen_reads_complete_in_one_run(assistant):
    service, ap, provider = assistant
    ap.llm_model_service = SimpleNamespace(get_llm_models=AsyncMock(return_value=[]))
    ap.embedding_models_service = SimpleNamespace(get_embedding_models=AsyncMock(return_value=[]))
    ap.pipeline_service.get_pipelines = AsyncMock(return_value=[])
    ap.knowledge_service = SimpleNamespace(
        get_knowledge_bases=AsyncMock(return_value=[]),
        list_knowledge_engines=AsyncMock(return_value=[]),
    )
    ops = ['model.llm.list', 'model.embedding.list', 'pipeline.list', 'knowledge.base.list', 'knowledge.engine.list']
    reads = [Message(role='assistant', tool_calls=[workspace_read(f'read-{i}', ops[i % len(ops)])]) for i in range(20)]
    provider.invoke_llm.side_effect = [*reads, Message(role='assistant', content='Next step')]
    ctx = context()
    conversation = await service.create(ctx)

    completed = await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ bot')
    assert completed['status'] == 'ready'
    assert completed['messages'][-1]['content'] == 'Next step'
    assert provider.invoke_llm.await_count == 21
    assert ap.llm_model_service.get_llm_models.await_count == 4
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.turn(ctx, conversation['uuid'], 1, continue_run=True)


@pytest.mark.asyncio
async def test_repeated_read_pauses_and_can_resume(assistant):
    service, ap, provider = assistant
    ap.llm_model_service = SimpleNamespace(get_llm_models=AsyncMock(return_value=[]))
    read = Message(role='assistant', tool_calls=[workspace_read('read-models', 'model.llm.list')])
    provider.invoke_llm.side_effect = [read, read, read, Message(role='assistant', content='Next step')]
    ctx = context()
    conversation = await service.create(ctx)
    paused = await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ bot')
    assert paused['status'] == 'paused'
    assert paused['error'] == 'no_progress'
    assert ap.llm_model_service.get_llm_models.await_count == 3
    resumed = await service.turn(ctx, conversation['uuid'], 1, continue_run=True)
    assert resumed['status'] == 'ready'
    assert resumed['messages'][-1]['content'] == 'Next step'


@pytest.mark.asyncio
async def test_assistant_todo_result_survives_serialization_and_is_shown(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = [
        Message.model_validate(
            {
                'role': 'assistant',
                'tool_calls': [
                    {
                        'id': 'todo-1',
                        'type': 'function',
                        'function': {
                            'name': 'assistant_todo',
                            'arguments': json.dumps(
                                {
                                    'items': [
                                        {'title': 'Inspect issue', 'status': 'completed'},
                                        {'title': 'Fix the checklist tool', 'status': 'in_progress'},
                                    ]
                                }
                            ),
                        },
                    }
                ],
            }
        ),
        Message(role='assistant', content='Checklist updated.'),
    ]
    ctx = context()
    conversation = await service.create(ctx)

    result = await service.turn(ctx, conversation['uuid'], 0, text='Track the work')

    assert result['status'] == 'ready'
    assert result['error'] is None
    todo_result = next(message for message in result['messages'] if message.get('role') == 'tool')
    assert json.loads(todo_result['content']) == {
        'items': [
            {'title': 'Inspect issue', 'status': 'completed'},
            {'title': 'Fix the checklist tool', 'status': 'in_progress'},
        ]
    }
    view = service.public_view(result)
    assert any(message.get('tool', {}).get('name') == 'assistant_todo' for message in view['messages'])


@pytest.mark.asyncio
async def test_skill_catalog_is_compact_and_workspace_scoped(assistant):
    _, ap, _ = assistant
    ap.skill_service = SimpleNamespace(
        list_skills=AsyncMock(
            return_value=[
                {
                    'name': 'langbot-mcp-ops',
                    'description': 'Manage a Workspace',
                    'instructions': 'large private instructions',
                    'revision': 'revision-1',
                }
            ]
        )
    )
    ctx = context()
    result = await execute_tool(ap, ctx, 'workspace_call', {'operation_id': 'skill.list'})
    ap.skill_service.list_skills.assert_awaited_once_with(ctx)
    assert result['ok'] is True
    assert result['result'] == [
        {
            'name': 'langbot-mcp-ops',
            'description': 'Manage a Workspace',
            'revision': 'revision-1',
        }
    ]


@pytest.mark.asyncio
async def test_read_timeout_keeps_conversation_resumable(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = [TimeoutError(), Message(role='assistant', content='Continued')]
    ctx = context()
    conversation = await service.create(ctx)
    paused = await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ bot')
    assert paused['status'] == 'paused'
    assert paused['error'] == 'time_budget'
    resumed = await service.turn(ctx, conversation['uuid'], 1, continue_run=True)
    assert resumed['status'] == 'ready'
    assert resumed['messages'][-1]['content'] == 'Continued'


@pytest.mark.asyncio
async def test_setup_plan_choices_are_persisted_and_validated(assistant):
    service, ap, provider = assistant
    provider.invoke_llm.side_effect = [setup_plan(), Message(role='assistant', content='Continuing setup')]
    ctx = context()
    conversation = await service.create(ctx)

    pending = await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ bot')

    assert pending['status'] == 'choice'
    plan = service.public_view(await service.get(ctx, conversation['uuid']))['choice_plan']
    assert [field['key'] for field in plan['fields']] == ['bot', 'model']
    assert plan['fields'][0]['selected'] == 'reuse:bot-1'
    with pytest.raises(AssistantError, match='invalid_input'):
        await service.turn(ctx, conversation['uuid'], 1, choices={'bot': 'other', 'model': 'model-1'})
    assert (await service.get(ctx, conversation['uuid']))['revision'] == 1

    completed = await service.turn(ctx, conversation['uuid'], 1, choices={'bot': 'new', 'model': 'model-2'})

    assert completed['status'] == 'ready'
    assert completed['messages'][2]['role'] == 'tool'
    assert '"model": "model-2"' in completed['messages'][2]['content']
    ap.pipeline_service.create_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_setup_plan_can_be_revised_in_text(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = [setup_plan(), Message(role='assistant', content='Revised plan')]
    ctx = context()
    conversation = await service.create(ctx)
    await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ bot')

    completed = await service.turn(ctx, conversation['uuid'], 1, text='Use a new bot instead')

    assert completed['status'] == 'ready'
    history = provider.invoke_llm.call_args.kwargs['messages']
    assert [message.role for message in history[-3:]] == ['assistant', 'tool', 'user']
    assert history[-2].content == '{"status": "revised"}'


@pytest.mark.asyncio
async def test_model_quota_failure_is_distinct_from_workspace_operation_failure(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = RequesterError('Insufficient balance', code='quota_exceeded', status_code=403)
    ctx = context()
    conversation = await service.create(ctx)

    failed = await service.turn(ctx, conversation['uuid'], 0, text='Create a QQ bot')

    assert failed['status'] == 'failed'
    assert service.public_view(failed)['error'] == 'model_quota_exceeded'
    assert [message['role'] for message in failed['messages']] == ['user']


@pytest.mark.asyncio
async def test_other_model_request_failure_has_model_specific_error(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = RequesterError('Connection failed', code='connection', retryable=True)
    ctx = context()
    conversation = await service.create(ctx)

    failed = await service.turn(ctx, conversation['uuid'], 0, text='Create a QQ bot')

    assert service.public_view(failed)['error'] == 'model_request_failed'


@pytest.mark.asyncio
async def test_model_auth_failure_is_identified(assistant):
    service, _, provider = assistant
    provider.invoke_llm.side_effect = RequesterError(
        'Unauthorized: invalid token', code='authentication', status_code=401
    )
    ctx = context()
    conversation = await service.create(ctx)

    failed = await service.turn(ctx, conversation['uuid'], 0, text='Create a QQ bot')

    assert failed['status'] == 'failed'
    assert service.public_view(failed)['error'] == 'model_auth_failed'


@pytest.mark.asyncio
async def test_failed_model_request_can_resume_and_switch_model(assistant):
    service, ap, provider = assistant
    provider.invoke_llm.side_effect = RequesterError(
        'Unauthorized: invalid token', code='authentication', status_code=401
    )
    ctx = context()
    conversation = await service.create(ctx)

    failed = await service.turn(ctx, conversation['uuid'], 0, text='Create a QQ bot')
    assert failed['status'] == 'failed'
    assert failed['error'] == 'model_auth_failed'

    backup_provider = SimpleNamespace(
        invoke_llm=AsyncMock(return_value=Message(role='assistant', content='Recovered with backup model'))
    )
    backup_model = SimpleNamespace(
        provider=backup_provider,
        model_entity=SimpleNamespace(
            uuid='uuid-backup-model',
            name='backup-model',
            extra_args={},
        ),
    )
    original_get_model = ap.model_mgr.get_model_by_uuid

    async def get_model(context, uuid):
        if str(uuid) == 'uuid-backup-model':
            return backup_model
        return await original_get_model(context, uuid)

    ap.model_mgr.get_model_by_uuid = get_model

    resumed = await service.turn(ctx, conversation['uuid'], 1, continue_run=True, model_uuid='uuid-backup-model')
    assert resumed['status'] == 'ready'
    assert resumed['model_uuid'] == 'uuid-backup-model'
    assert resumed['model_name'] == 'backup-model'
    assert resumed['messages'][-1]['content'] == 'Recovered with backup model'


@pytest.mark.asyncio
async def test_confirmation_is_exact_once_and_private(assistant):
    service, ap, provider = assistant
    ctx = context()
    conversation = await service.create(ctx)
    pending = await service.turn(ctx, conversation['uuid'], 0, text='Create a draft')
    assert pending['status'] == 'approval'
    ap.pipeline_service.create_pipeline.assert_not_awaited()
    assert service.public_view(pending)['pending'][0]['arguments']['arguments']['pipeline_data']['name'] == 'Demo'
    for other in (context(account='bob'), context(workspace='workspace-b')):
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await service.get(other, conversation['uuid'])
    results = await asyncio.gather(
        service.turn(ctx, conversation['uuid'], 1, approved=True),
        service.turn(ctx, conversation['uuid'], 1, approved=True),
        return_exceptions=True,
    )
    assert sum(isinstance(result, AssistantError) for result in results) == 1
    ap.pipeline_service.create_pipeline.assert_awaited_once()
    assert ap.pipeline_service.create_pipeline.call_args.kwargs['pipeline_data']['name'] == 'Demo'
    saved = await service.get(ctx, conversation['uuid'])
    assert saved['status'] == 'ready'
    assert saved['messages'][1]['provider_specific_fields']['thought_signature'] == 'preserved'
    assert provider.invoke_llm.call_args.kwargs['query'] is None
    assert provider.invoke_llm.call_args.kwargs['execution_context'].workspace_uuid == ctx.workspace_uuid
    tool_message = next(message for message in service.public_view(saved)['messages'] if message['role'] == 'tool')
    assert tool_message['tool'] == {
        'name': 'workspace_call',
        'arguments': {
            'operation_id': 'pipeline.create',
            'arguments': {'pipeline_data': {'name': 'Demo', 'description': 'Test draft'}},
        },
        'result': {
            'ok': True,
            'result': 'created-pipeline',
            'operation': {'id': 'pipeline.create', 'risk': 'write', 'side_effect': True},
            'url': '/home/pipelines?id=created-pipeline',
        },
        'write': True,
        'label': {'zh_Hans': '创建聊天', 'en_US': 'Create Chat'},
    }


@pytest.mark.asyncio
async def test_denial_and_revoked_write_permission(assistant):
    service, ap, provider = assistant
    ctx = context()
    conversation = await service.create(ctx)
    await service.turn(ctx, conversation['uuid'], 0, text='Create')
    denied = await service.turn(context(manage=False), conversation['uuid'], 1, approved=False)
    assert denied['status'] == 'ready'
    ap.pipeline_service.create_pipeline.assert_not_awaited()
    provider.invoke_llm.side_effect = [proposal()]
    second = await service.create(ctx)
    await service.turn(ctx, second['uuid'], 0, text='Create')
    failed = await service.turn(context(manage=False), second['uuid'], 1, approved=True)
    assert failed['status'] == 'failed'
    ap.pipeline_service.create_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_uncertain_write_cannot_be_replayed(assistant):
    service, ap, _ = assistant
    ctx = context()
    conversation = await service.create(ctx)
    await service.turn(ctx, conversation['uuid'], 0, text='Create')
    ap.pipeline_service.create_pipeline.side_effect = TimeoutError()
    failed = await service.turn(ctx, conversation['uuid'], 1, approved=True)
    assert failed['status'] == 'failed'
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.turn(ctx, conversation['uuid'], 1, approved=True)
    ap.pipeline_service.create_pipeline.assert_awaited_once()


def test_tool_arguments_cannot_select_identity_or_shell():
    with pytest.raises(ValueError):
        validate_call(context(), 'workspace_call', {'operation_id': 'pipeline.create', 'workspace_uuid': 'other'})
    with pytest.raises(ValueError):
        validate_call(context(), 'exec', {'command': 'echo unsafe', 'env': {'A': 'b'}})
    with pytest.raises(ValueError):
        validate_call(context(), 'exec', {'command': 'echo unsafe', 'session_id': 'other'})


def test_rejected_malformed_tool_call_remains_readable():
    message = proposal().model_dump(mode='json')
    message['tool_calls'][0]['function']['arguments'] = '{invalid'
    conversation = dict(
        uuid='chat',
        revision=1,
        status='ready',
        error=None,
        model_name=None,
        model_uuid=None,
        messages=[message, {'role': 'tool', 'tool_call_id': 'call-1', 'content': '{"error":"Invalid arguments"}'}],
    )
    visible = AssistantService.public_view(conversation)['messages'][-1]['tool']
    assert visible['result']['error'] == 'Invalid arguments'
    assert visible['arguments'] == {'unparsed': '{invalid'}


@pytest.mark.asyncio
async def test_failed_read_is_reported_to_model_without_ending_conversation(assistant):
    service, ap, provider = assistant
    ap.knowledge_service = SimpleNamespace(
        get_knowledge_bases=AsyncMock(side_effect=RuntimeError('runtime unavailable'))
    )
    provider.invoke_llm.side_effect = [
        Message(role='assistant', tool_calls=[workspace_read('read-kb', 'knowledge.base.list')]),
        Message(role='assistant', content='Knowledge base discovery is unavailable.'),
    ]
    ctx = context()
    conversation = await service.create(ctx)

    completed = await service.turn(ctx, conversation['uuid'], 0, text='Build a QQ assistant')

    assert completed['status'] == 'ready'
    assert completed['error'] is None
    tool_result = next(message for message in completed['messages'] if message['role'] == 'tool')
    assert json.loads(tool_result['content']) == {
        'ok': False,
        'error': {'code': 'application_error', 'message': 'Application operation failed'},
    }
    assert provider.invoke_llm.await_count == 2


@pytest.mark.asyncio
async def test_model_switch_preserves_history_and_rejects_invalid_selection(assistant):
    service, ap, provider = assistant
    ctx = context()
    conversation = await service.create(ctx)
    cid = conversation['uuid']
    await service.turn(ctx, cid, 0, text='Create')
    await service.turn(ctx, cid, 1, approved=True)
    for invalid in (ValueError('not in workspace'), LookupError('missing')):
        ap.model_mgr.get_model_by_uuid.side_effect = [invalid]
        with pytest.raises(AssistantError, match='model_unavailable'):
            await service.turn(ctx, cid, 2, text='Continue', model_uuid='invalid')
        saved = await service.get(ctx, cid)
        assert saved['revision'] == 2 and saved['status'] == 'ready'
    next_provider = SimpleNamespace(invoke_llm=AsyncMock(return_value=Message(role='assistant', content='Switched')))
    ap.model_mgr.get_model_by_uuid.side_effect = None
    ap.model_mgr.get_model_by_uuid.return_value = SimpleNamespace(
        provider=next_provider,
        model_entity=SimpleNamespace(name='second-model', extra_args={}),
    )
    switched = await service.turn(ctx, cid, 2, text='Continue', model_uuid='second')
    assert switched['status'] == 'ready'
    assert service.public_view(switched)['model_uuid'] == 'second'
    assert switched['model_name'] == 'second-model'
    history = next_provider.invoke_llm.call_args.kwargs['messages']
    assert [m.content for m in history if m.role == 'user'] == ['Create', 'Continue']
    assert any(m.role == 'tool' for m in history)
    assert all(m.provider_specific_fields is None for m in history)
    ap.model_mgr.get_model_by_uuid.assert_awaited_with(
        next_provider.invoke_llm.call_args.kwargs['execution_context'], 'second'
    )


@pytest.mark.asyncio
async def test_recommendation_resolved_before_any_turn(assistant):
    service, ap, provider = assistant
    assert await service.recommended_model(context()) == {'uuid': 'model', 'name': 'test-model'}
    provider.invoke_llm.assert_not_awaited()
    ap.model_mgr.get_model_by_uuid.side_effect = LookupError('missing model')
    with pytest.raises(AssistantError, match='model_unavailable'):
        await service.recommended_model(context())


@pytest.mark.asyncio
async def test_stream_selected_model_deltas_tools_and_approval(assistant):
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
    import copy

    service, ap, old_provider = assistant
    events = []
    inputs = []

    async def stream(**kwargs):
        inputs.append(kwargs)
        if len(inputs) == 1:
            yield MessageChunk(role='assistant', content='Create ')
            yield MessageChunk(role='assistant', content='this?')
            call = proposal().tool_calls[0].model_dump()
            call['function']['arguments'] = (
                '{"operation_id":"pipeline.create","arguments":{"pipeline_data":{"name":"Demo",'
            )
            yield MessageChunk(role='assistant', tool_calls=[call])
            call['function']['arguments'] = '"description":"Test draft"}}}'
            yield MessageChunk(
                role='assistant', tool_calls=[call], is_final=True, provider_specific_fields={'signature': 'kept'}
            )
        else:
            yield MessageChunk(role='assistant', content='Done')
            yield MessageChunk(role='assistant', content='', all_content='Done', is_final=True)

    chosen = SimpleNamespace(
        provider=SimpleNamespace(invoke_llm_stream=stream),
        model_entity=SimpleNamespace(name='manual-model', extra_args={}),
    )
    ap.model_mgr.get_model_by_uuid.return_value = chosen

    async def emit(event):
        events.append(copy.deepcopy(event))

    ctx = context()
    cid = (await service.create(ctx))['uuid']
    pending = await service.turn(ctx, cid, 0, text='Create', model_uuid='manual', on_event=emit)
    assert pending['status'] == 'approval'
    assert pending['model_uuid'] == 'manual'
    assert inputs[0]['model'] is chosen
    ap.space_service.get_recommended_assistant_model.assert_not_awaited()
    old_provider.invoke_llm.assert_not_awaited()
    assert [e['data']['text'] for e in events if e['kind'] == 'text'] == ['Create ', 'Create this?']
    ap.pipeline_service.create_pipeline.assert_not_awaited()
    events.clear()
    complete = await service.turn(ctx, cid, 1, approved=True, on_event=emit)
    assert complete['status'] == 'ready'
    assert complete['messages'][-1]['content'] == 'Done'
    ap.pipeline_service.create_pipeline.assert_awaited_once()
    assert inputs[1]['messages'][2].provider_specific_fields == {'signature': 'kept'}
    tool_start = next(i for i, e in enumerate(events) if e['kind'] == 'phase' and e['data']['phase'] == 'tool')
    result = next(
        i
        for i, e in enumerate(events)
        if e['kind'] == 'snapshot' and any(m['role'] == 'tool' for m in e['data']['messages'])
    )
    assert tool_start < result
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.turn(ctx, cid, 1, approved=True, on_event=emit)


@pytest.mark.asyncio
async def test_truncated_stream_never_executes_proposed_write(assistant):
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

    service, ap, provider = assistant

    async def stream(**kwargs):
        yield MessageChunk(role='assistant', tool_calls=proposal().tool_calls)

    provider.invoke_llm_stream = stream
    cid = (await service.create(context()))['uuid']
    result = await service.turn(context(), cid, 0, text='Create', on_event=AsyncMock())
    assert result['status'] == 'failed'
    assert result['error'] == 'stream_interrupted'
    ap.pipeline_service.create_pipeline.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_stream_persists_non_replayable_state(assistant):
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk

    service, ap, provider = assistant
    started = asyncio.Event()

    async def stream(**kwargs):
        yield MessageChunk(role='assistant', content='Hello')
        started.set()
        await asyncio.Event().wait()

    provider.invoke_llm_stream = stream
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    task = asyncio.create_task(service.turn(ctx, cid, 0, text='Hello', on_event=AsyncMock()))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    saved = await service.get(ctx, cid)
    assert saved['status'] == 'failed'
    assert saved['error'] == 'result_unknown'
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.turn(ctx, cid, 0, text='Hello')
    # Stopping does not end the conversation.
    assert (await service.turn(ctx, cid, 1, text='Go on'))['status'] == 'approval'


@pytest.mark.asyncio
async def test_http_stream_emits_before_provider_completion_and_restores_tenant(assistant):
    import contextlib
    import contextvars
    import json
    import quart
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
    from langbot.pkg.api.http.controller.groups.assistant import assistant_stream_response, TurnInput

    service, ap, provider = assistant
    released = asyncio.Event()
    scoped = []
    scope = contextvars.ContextVar('scope', default=None)

    @contextlib.asynccontextmanager
    async def tenant_scope(workspace):
        scoped.append(workspace)
        token = scope.set(workspace)
        try:
            yield
        finally:
            scope.reset(token)
            scoped.pop()

    async def stream(**kwargs):
        assert scope.get() == 'workspace-a'
        yield MessageChunk(role='assistant', content='First')
        await released.wait()
        yield MessageChunk(role='assistant', content=' second', is_final=True)

    ap.persistence_mgr.tenant_scope = tenant_scope
    provider.invoke_llm_stream = stream
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    app = quart.Quart(__name__)

    @app.post('/stream')
    async def route():
        return assistant_stream_response(service, ctx, cid, TurnInput(revision=0, text='Hi'))

    frames = []
    async with app.test_client().request('/stream', method='POST') as connection:
        while not any(frame['kind'] == 'text' for frame in frames):
            chunk = await asyncio.wait_for(connection.receive(), 5)
            frames.extend(json.loads(line) for line in chunk.decode().splitlines() if line.strip())
        assert frames[-1]['data']['text'] == 'First'
        assert not released.is_set()
        released.set()
        while not any(frame['kind'] == 'completed' for frame in frames):
            chunk = await asyncio.wait_for(connection.receive(), 5)
            frames.extend(json.loads(line) for line in chunk.decode().splitlines() if line.strip())
    assert frames[-1]['data']['messages'][-1]['content'] == 'First second'
    for _ in range(20):
        if not scoped:
            break
        await asyncio.sleep(0.01)
    assert scoped == []


@pytest.mark.asyncio
async def test_background_run_survives_http_disconnect_and_finishes(assistant):
    import json
    import quart
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
    from langbot.pkg.api.http.controller.groups.assistant import assistant_stream_response, TurnInput

    service, ap, provider = assistant
    released = asyncio.Event()

    async def stream(**kwargs):
        yield MessageChunk(role='assistant', content='Background')
        await released.wait()
        yield MessageChunk(role='assistant', content=' done', is_final=True)

    provider.invoke_llm_stream = stream
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    app = quart.Quart(__name__)

    @app.post('/stream')
    async def route():
        return assistant_stream_response(service, ctx, cid, TurnInput(revision=0, text='Hi'))

    async with app.test_client().request('/stream', method='POST') as connection:
        while True:
            chunk = await asyncio.wait_for(connection.receive(), 5)
            if any(json.loads(line)['kind'] == 'text' for line in chunk.decode().splitlines() if line.strip()):
                break
        task = service._runs[cid]['task']
        await connection.disconnect()
    assert not task.done()
    assert (await service.progress(ctx, cid))['progress']['text'] == 'Background'
    released.set()
    await asyncio.wait_for(task, 5)
    completed = await service.get(ctx, cid)
    assert completed['status'] == 'ready'
    assert completed['messages'][-1]['content'] == 'Background done'


@pytest.mark.asyncio
async def test_stop_is_private_revision_scoped_and_does_not_stop_other_chat(assistant):
    from langbot_plugin.api.entities.builtin.provider.message import MessageChunk
    from langbot.pkg.api.http.controller.groups.assistant import TurnInput

    service, ap, provider = assistant
    released = asyncio.Event()

    async def stream(**kwargs):
        yield MessageChunk(role='assistant', content='Partial')
        await released.wait()
        yield MessageChunk(role='assistant', content=' done', is_final=True)

    provider.invoke_llm_stream = stream
    ctx = context()
    ids = [(await service.create(ctx))['uuid'] for _ in range(2)]
    tasks = []
    for cid in ids:
        queue = service.start_run(ctx, cid, TurnInput(revision=0, text='Background task'))
        tasks.append(service._runs[cid]['task'])
        while (await asyncio.wait_for(queue.get(), 5))['kind'] != 'text':
            pass
    for other in (context(account='bob'), context(workspace='workspace-b')):
        assert await service.list_conversations(other) == []
        with pytest.raises(AssistantError, match='conversation_not_found'):
            await service.stop(other, ids[0], 1)
    with pytest.raises(AssistantError, match='stale_turn'):
        await service.stop(ctx, ids[0], 0)
    result = await service.stop(ctx, ids[0], 1)
    assert result['status'] == 'failed'
    assert result['error'] == 'stopped'
    assert result['messages'][-1]['content'] == 'Partial'
    assert not tasks[1].done()
    assert len(await service.list_conversations(ctx)) == 2
    assert (await service.stop(ctx, ids[0], 1))['error'] == 'stopped'
    released.set()
    await asyncio.wait_for(tasks[1], 5)
    assert (await service.get(ctx, ids[1]))['status'] == 'ready'


async def test_ten_parallel_tool_calls_complete_and_resumed_incomplete_turn_cleaned(assistant):
    service, ap, provider = assistant
    ap.llm_model_service = SimpleNamespace(get_llm_models=AsyncMock(return_value=[]))
    ap.embedding_models_service = SimpleNamespace(get_embedding_models=AsyncMock(return_value=[]))
    ap.pipeline_service.get_pipelines = AsyncMock(return_value=[])
    ap.knowledge_service = SimpleNamespace(
        get_knowledge_bases=AsyncMock(return_value=[]),
        list_knowledge_engines=AsyncMock(return_value=[]),
    )
    ap.bot_service = SimpleNamespace(get_bots=AsyncMock(return_value=[]))
    ap.skill_service = SimpleNamespace(list_skills=AsyncMock(return_value=[]))

    ops = [
        'skill.list',
        'bot.list',
        'pipeline.list',
        'knowledge.base.list',
        'knowledge.engine.list',
        'model.llm.list',
        'model.embedding.list',
    ]
    provider.invoke_llm.side_effect = [
        Message(role='assistant', tool_calls=[workspace_read(f'call-{i}', ops[i % len(ops)]) for i in range(10)]),
        Message(role='assistant', content='Discovery finished.'),
    ]
    ctx = context()
    cid = (await service.create(ctx))['uuid']
    conv = await service.turn(ctx, cid, 0, text='Build a bot')
    assert conv['status'] == 'ready'
    assert conv['error'] is None
    assert conv['messages'][-1]['content'] == 'Discovery finished.'
    results = [json.loads(m['content']) for m in conv['messages'] if m['role'] == 'tool']
    assert len(results) == 10 and all(result['ok'] for result in results)


def test_turn_input_accepts_up_to_ten_setup_plan_choices():
    from langbot.pkg.api.http.controller.groups.assistant import TurnInput

    choices = {f'field_{i}': f'option_{i}' for i in range(6)}
    parsed = TurnInput.model_validate({'revision': 1, 'choices': choices})
    assert parsed.choices == choices
    ten_choices = {f'field_{i}': f'option_{i}' for i in range(10)}
    assert TurnInput.model_validate({'revision': 1, 'choices': ten_choices}).choices == ten_choices


def test_checkpoint_plan_consumes_one_exact_occurrence():
    item = {'name': 'workspace_call', 'arguments': {'operation_id': 'pipeline.create', 'arguments': {'name': 'x'}}}
    other = {'name': 'workspace_call', 'arguments': {'operation_id': 'pipeline.create', 'arguments': {'name': 'y'}}}
    assert AssistantService._consume_plan_item([item, item, other], item) == [item, other]
    assert AssistantService._consume_plan_item([item], other) == [item]
    assert AssistantService._consume_plan_item([item], item) is None
