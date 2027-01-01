"""Unit tests for workspace assistant progressive disclosure meta tools."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, Mock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.api.application.api import ApplicationAPI
from langbot.pkg.api.http.authz import Permission, PermissionDeniedError
from langbot.pkg.api.http.context import (
    PrincipalContext,
    PrincipalType,
    RequestContext,
    WorkspaceContext,
)
from langbot.pkg.api.http.service.assistant import AssistantService
from langbot.pkg.api.http.service import assistant_disclosure
from langbot.pkg.api.http.service.assistant_disclosure import (
    build_system_prompt,
    format_domains_overview,
    is_write,
    workspace_call,
    workspace_describe,
    workspace_search,
)
from langbot.pkg.api.http.service.assistant_tools import (
    SANDBOX_TOOLS,
    TOOLS,
    tool_definitions,
    validate_proposal,
)
from langbot.pkg.operation_trace.service import WorkspaceSettingsService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.entity.persistence.assistant import AssistantConversation
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata


def make_context(manage: bool = True, audit: bool = False) -> RequestContext:
    permissions = {Permission.RESOURCE_VIEW.value, Permission.RUNTIME_OPERATE.value}
    if manage:
        permissions.add(Permission.RESOURCE_MANAGE.value)
    if audit:
        permissions.add(Permission.AUDIT_VIEW.value)
    return RequestContext(
        instance_uuid='test-instance',
        placement_generation=1,
        request_id='req-1',
        auth_type='user-token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
        workspace=WorkspaceContext('ws-1', None, 'developer', frozenset(permissions)),
    )


@pytest.fixture
def mock_app():
    @asynccontextmanager
    async def tenant_scope(workspace):
        yield

    copy_mock = AsyncMock(return_value='copied-pipeline-uuid')
    delete_mock = AsyncMock(return_value=None)
    get_pipelines_mock = AsyncMock(
        return_value=[
            {
                'uuid': 'pipe-1',
                'name': 'Main Pipeline',
                'description': 'Production pipeline',
            }
        ]
    )
    get_bots_mock = AsyncMock(return_value=[{'uuid': 'bot-1', 'name': 'Bot 1', 'pipeline_uuid': 'pipe-1'}])
    create_bot_mock = AsyncMock(return_value='created-bot-uuid')

    host = SimpleNamespace(
        persistence_mgr=SimpleNamespace(tenant_scope=tenant_scope),
        workspace_service=SimpleNamespace(
            get_execution_binding=AsyncMock(
                return_value=SimpleNamespace(instance_uuid='test-instance', placement_generation=1)
            )
        ),
        workspace_settings_service=SimpleNamespace(
            effective_level=AsyncMock(return_value=1),
            record=AsyncMock(),
        ),
        logger=Mock(),
        pipeline_service=SimpleNamespace(
            get_pipelines=get_pipelines_mock,
            copy_pipeline=copy_mock,
            delete_pipeline=delete_mock,
        ),
        bot_service=SimpleNamespace(
            get_bots=get_bots_mock,
            create_bot=create_bot_mock,
        ),
    )
    api = ApplicationAPI(host)
    host.application_api = api
    return host


# 1. 工具名不重复
def test_tool_names_not_duplicated():
    ctx = make_context(manage=True, audit=True)
    defs = tool_definitions(ctx, sandbox=True, attachments=True)
    names = [tool.name for tool in defs]

    assert len(names) == len(set(names)), f'Tool names contain duplicates: {names}'
    assert set(names) == set(TOOLS)
    assert set(TOOLS) == {
        'langbot_read_input_attachment',
        'workspace_search',
        'workspace_describe',
        'workspace_call',
        'present_setup_plan',
        'workflow_guide',
        'get_workflow',
        'start_workflow',
        'check_workflow',
        'save_workflow',
        'open_page',
        'web_search',
        'web_fetch',
        'repository_files',
        'assistant_skill_list',
        'assistant_skill_read',
        'assistant_todo',
        *SANDBOX_TOOLS,
    }
    assert SANDBOX_TOOLS.isdisjoint(tool.name for tool in tool_definitions(ctx))
    assert 'langbot_read_input_attachment' not in {tool.name for tool in tool_definitions(ctx)}


def test_attachment_read_requires_runtime_permission_even_with_a_valid_ref():
    ctx = SimpleNamespace(workspace=SimpleNamespace(permissions={Permission.RESOURCE_VIEW}))
    name = 'langbot_read_input_attachment'
    assert name not in {tool.name for tool in tool_definitions(ctx, attachments=True)}
    with pytest.raises(PermissionDeniedError):
        validate_proposal(None, ctx, name, {'ref': 'current'}, attachments={'current': {}})


def test_saving_a_workflow_is_always_confirmed():
    assert is_write('save_workflow', {}) is True
    assert not any(is_write(name, {}) for name in TOOLS if name != 'save_workflow')


# 2. 只有 view 权限的成员搜不到写操作
def test_view_only_member_cannot_search_write_operations(mock_app):
    view_ctx = make_context(manage=False)
    manage_ctx = make_context(manage=True)

    # View-only search
    view_ops = workspace_search(mock_app, view_ctx, limit=10)
    assert len(view_ops) > 0
    for op in view_ops:
        assert op['risk'] == 'read', f'Expected only read operations, found {op["id"]} with risk {op["risk"]}'

    # Specifically search for write operation
    copy_view = workspace_search(mock_app, view_ctx, query='copy')
    assert not any(op['id'] == 'pipeline.copy' for op in copy_view)

    # Manage search can find write operation
    copy_manage = workspace_search(mock_app, manage_ctx, query='copy')
    assert any(op['id'] == 'pipeline.copy' for op in copy_manage)
    copy_op = next(op for op in copy_manage if op['id'] == 'pipeline.copy')
    assert copy_op['risk'] == 'write'


def test_plugin_permission_operations_require_management_access(mock_app):
    view_ops = workspace_search(mock_app, make_context(manage=False), query='plugin.permissions')
    assert [op['id'] for op in view_ops] == ['plugin.permissions.get']
    manage_ops = workspace_search(mock_app, make_context(), query='plugin.permissions')
    assert {op['id'] for op in manage_ops} == {'plugin.permissions.get', 'plugin.permissions.update'}
    assert is_write('workspace_call', {'operation_id': 'plugin.permissions.update'})


@pytest.mark.asyncio
async def test_knowledge_document_disclosure_respects_grants_and_excludes_full_replacement(mock_app):
    viewer = make_context(manage=False)
    manager = make_context()
    reads = {'knowledge.document.get', 'knowledge.document.versions', 'knowledge.document.version'}
    writes = {'knowledge.document.create', 'knowledge.document.edit'}
    for ctx, expected in ((viewer, reads), (manager, reads | writes)):
        hits = workspace_search(mock_app, ctx, query='knowledge.document')
        assert {op['id'] for op in hits} == expected
        for op in hits:
            assert is_write('workspace_call', {'operation_id': op['id']}) == (op['id'] in writes)
    for ctx, op in (
        (viewer, 'knowledge.document.edit'),
        (manager, 'knowledge.document.save'),
        (manager, 'knowledge.document.restore'),
    ):
        denied = await workspace_call(mock_app, ctx, operation_id=op)
        assert not denied['ok'] and denied['error']['code'] == 'not_found'


@pytest.mark.asyncio
async def test_knowledge_document_truncation_preserves_version_and_creation_receipt(mock_app):
    ctx = make_context()
    source = {'file_id': 'doc-a', 'version': 3, 'markdown': '正文' * 10000}
    mock_app.knowledge_service = SimpleNamespace(
        read_document=AsyncMock(return_value=source), create_document=AsyncMock(return_value=source)
    )
    doc = await workspace_call(
        mock_app, ctx, operation_id='knowledge.document.get', arguments={'kb_uuid': 'kb-a', 'file_id': 'doc-a'}
    )
    assert doc['ok'] and doc['truncated']
    assert doc['result'] == {'file_id': 'doc-a', 'version': 3}
    assert 'offset 2000' in doc['hint']
    assert source['markdown'].startswith(doc['preview']) and len(doc['preview']) < len(source['markdown'])
    receipt = await workspace_call(
        mock_app,
        ctx,
        operation_id='knowledge.document.create',
        arguments={'kb_uuid': 'kb-a', 'name': 'guide.md', 'markdown': source['markdown']},
    )
    assert receipt['ok'] and receipt['result'] == {'file_id': 'doc-a', 'version': 3}
    assert receipt['url'] == '/home/knowledge?id=kb-a'


@pytest.mark.asyncio
async def test_created_bot_result_has_local_editor_link(mock_app):
    result = await workspace_call(
        mock_app,
        make_context(),
        operation_id='bot.create',
        arguments={'bot_data': {'name': 'Support', 'adapter': 'slack', 'adapter_config': {}}},
    )
    assert result['ok'] is True
    assert result['url'] == '/home/bots?id=created-bot-uuid'
    mock_app.bot_service.create_bot.assert_awaited_once()


# 3. 调用 exposure == 'none' 的操作返回 not_found
@pytest.mark.asyncio
async def test_calling_exposure_none_returns_not_found(mock_app):
    ctx = make_context(manage=True)

    # monitoring.export.query is exposure='none'
    res_export = await workspace_call(mock_app, ctx, operation_id='monitoring.export.query')
    assert res_export['ok'] is False
    assert res_export['error']['code'] == 'not_found'

    # workspace.list is out of scope (exposure='none')
    res_workspace = await workspace_call(mock_app, ctx, operation_id='workspace.list')
    assert res_workspace['ok'] is False
    assert res_workspace['error']['code'] == 'not_found'

    # Non-existent operation
    res_invalid = await workspace_call(mock_app, ctx, operation_id='non_existent.operation')
    assert res_invalid['ok'] is False
    assert res_invalid['error']['code'] == 'not_found'


# 4. 结果被截断
@pytest.mark.asyncio
async def test_workspace_call_truncation(mock_app):
    ctx = make_context(manage=True)
    # Inject large response (> 16000 chars)
    mock_app.pipeline_service.get_pipelines.return_value = [{'id': f'pipe-{i}', 'data': 'x' * 2000} for i in range(15)]

    res = await workspace_call(mock_app, ctx, operation_id='pipeline.list')
    assert res.get('truncated') is True
    assert 'preview' in res
    assert len(res['preview']) == 6000
    assert 'hint' in res
    conversation = {'messages': []}
    AssistantService._append_result(conversation, {'id': 'call-1'}, res)
    assert json.loads(conversation['messages'][0]['content']) == res


@pytest.mark.asyncio
async def test_large_discovery_catalogs_keep_structured_results(mock_app, monkeypatch):
    catalogs = {
        'adapter.list': [
            {
                'name': 'qqofficial-omni',
                'label': {'zh_Hans': 'QQ 官方 API', 'en_US': 'QQ Official API'},
                'description': {'zh_Hans': 'QQ' * 200},
                'config': [{'secret': 'x' * 20000}],
            }
        ],
        'plugin.list': {
            'plugins': [
                {
                    'manifest': {'manifest': {'metadata': {'author': 'team', 'name': 'RunnerDemo'}}},
                    'enabled': True,
                    'status': 'initialized',
                    'install_info': {'large': 'x' * 20000},
                    'components': [
                        {
                            'manifest': {
                                'manifest': {
                                    'kind': 'Runner',
                                    'metadata': {'name': 'default'},
                                    'spec': {'supported_event_patterns': ['group.member_joined']},
                                }
                            }
                        }
                    ],
                }
            ]
        },
        'agent.metadata': {
            'event_processors': [
                {'id': 'processor-1', 'supported_event_patterns': ['group.member_joined'], 'raw_manifest': 'x' * 20000}
            ],
            'runner_config': {
                'name': 'ai',
                'stages': [{'name': 'runner', 'config': [{'name': 'model', 'type': 'select', 'default': 'local'}]}],
            },
            'host_tools': [{'large': 'x' * 20000}],
            'kinds': [],
        },
    }
    for operation_id, catalog in catalogs.items():
        monkeypatch.setattr(
            assistant_disclosure,
            'granted_call',
            AsyncMock(return_value={'ok': True, 'result': catalog}),
        )
        result = await workspace_call(mock_app, make_context(), operation_id=operation_id)
        assert result['ok'] is True
        assert 'truncated' not in result
        assert len(json.dumps(result)) < 16000
        if operation_id == 'adapter.list':
            assert result['result'][0]['name'] == 'qqofficial-omni'
            assert 'config' not in result['result'][0]
        elif operation_id == 'plugin.list':
            assert result['result']['plugins'][0]['components'][0]['supported_event_patterns'] == [
                'group.member_joined'
            ]
        else:
            assert result['result']['event_processors'][0]['id'] == 'processor-1'
            assert result['result']['runner_config']['stages'][0]['config'][0]['name'] == 'model'


@pytest.mark.asyncio
async def test_marketplace_search_keeps_candidates_without_nested_truncation(mock_app, monkeypatch):
    languages = ('en_US', 'zh_Hans', 'zh_Hant', 'ja_JP', 'es_ES', 'ru_RU', 'th_TH', 'vi_VN', 'pt_BR', 'ko_KR')
    plugins = [
        {
            'plugin_id': f'author/plugin-{index}',
            'author': 'author',
            'name': f'plugin-{index}',
            'label': {language: f'Plugin {index}' for language in languages},
            'description': {language: 'A' * 500 for language in languages},
            'latest_version': '1.0.0',
            'components': {'KnowledgeEngine': 1},
            'runner_usages': [],
            'install_count': 100,
            'certification_status': 'issued',
            'repository': 'https://example.com/repo',
        }
        for index in range(10)
    ]
    monkeypatch.setattr(
        assistant_disclosure,
        'granted_call',
        AsyncMock(return_value={'ok': True, 'result': {'plugins': plugins, 'total': 10, 'page': 1}}),
    )

    result = await workspace_call(mock_app, make_context(), operation_id='plugin.marketplace.search')

    assert result['ok'] is True
    assert [item['plugin_id'] for item in result['result']['plugins']] == [plugin['plugin_id'] for plugin in plugins]
    assert result['result']['plugins'][0]['description'] == {'zh_Hans': 'A' * 240, 'en_US': 'A' * 240}
    assert 'repository' not in result['result']['plugins'][0]
    conversation = {'messages': []}
    AssistantService._append_result(conversation, {'id': 'call-1'}, result)
    stored = json.loads(conversation['messages'][0]['content'])
    assert stored['result']['total'] == 10
    assert len(stored['result']['plugins']) == 10
    assert 'truncated' not in stored


# 5. workspace_describe 功能测试
def test_workspace_describe(mock_app):
    ctx = make_context(manage=True)
    desc = workspace_describe(mock_app, ctx, operation_id='pipeline.copy')
    assert desc['id'] == 'pipeline.copy'
    assert desc['risk'] == 'write'
    assert 'input_schema' in desc
    assert 'properties' in desc['input_schema']
    assert 'pipeline_uuid' in desc['input_schema']['properties']

    # Exposure='none' should return error
    desc_hidden = workspace_describe(mock_app, ctx, operation_id='workspace.list')
    assert 'error' in desc_hidden


# 6. is_write 逻辑测试
def test_is_write_logic():
    assert not is_write('present_setup_plan')
    assert is_write('workspace_call', {'operation_id': 'pipeline.configure_local_agent'})
    assert not is_write('workspace_call', {'operation_id': 'monitoring.operation_logs'})

    # Meta search / describe
    assert is_write('workspace_search', {'query': 'test'}) is False
    assert is_write('workspace_describe', {'operation_id': 'pipeline.copy'}) is False

    # Meta call
    assert is_write('workspace_call', {'operation_id': 'pipeline.copy'}) is True
    assert is_write('workspace_call', {'operation_id': 'pipeline.delete'}) is True
    assert is_write('workspace_call', {'operation_id': 'pipeline.list'}) is False
    assert is_write('workspace_call', {'operation_id': 'bot.list'}) is False


# 7. 领域概览与 SYSTEM_PROMPT 测试 (≤1500 字符，无过时表述)
def test_domains_overview_and_system_prompt(mock_app):
    ctx = make_context(manage=True)
    prompt = build_system_prompt(mock_app, ctx)

    # Obsolete phrases removed
    assert 'Use only the provided management tools' not in prompt
    assert 'this experiment has no chat-test or upload tool yet' not in prompt

    # Progressive disclosure and dedicated tool guidance present
    assert 'workspace_search' in prompt and '"operation_id": "<id>", "arguments"' in prompt
    # Task playbooks and operation facts live in Skills and operation docs, not here (LANG-871).
    assert 'im-bot-setup' in prompt and 'pipeline.configure_local_agent' not in prompt
    assert 'list_resources' not in prompt
    assert len(assistant_disclosure.BASE_SYSTEM_PROMPT) < 10000
    assert 'Built-in Workspace Assistant Skills' in prompt
    assert 'langbot-plugin-dev' in prompt and 'langbot-mcp-ops' not in prompt and 'skill.github.preview' not in prompt
    assert 'assistant_skill_read' in prompt
    assert 'assistant_todo' in prompt
    # Where the catalog lives is maintainer knowledge (catalog README), not something users ask the assistant.
    assert 'assistant_skill_catalog' not in prompt

    # Overview length constraint
    from langbot.pkg.api.application.granted_operations import (
        domains,
        list_granted,
    )

    ops = list_granted(mock_app, ctx, consumer='assistant')
    domain_list = domains(ops)
    overview = format_domains_overview(domain_list, max_chars=1500)
    assert len(overview) <= 1500
    assert 'Available workspace capability domains:' in overview


# 8. 端到端审批和拒绝：workspace_call 写操作进入 approval，读操作直接执行，用户拒绝不执行
@pytest.fixture
async def assistant_env(tmp_path, mock_app):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path}/test_adj.db')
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

    mock_app.persistence_mgr.execute_async = execute

    provider = SimpleNamespace(invoke_llm=AsyncMock())
    model = SimpleNamespace(
        provider=provider,
        model_entity=SimpleNamespace(name='test-model', extra_args={}),
    )
    mock_app.space_service = SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'model'}))
    mock_app.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model))
    mock_app.logger = logging.getLogger('assistant-test')

    service = AssistantService(mock_app)
    yield service, mock_app, provider
    await engine.dispose()


@pytest.mark.asyncio
async def test_missing_search_metadata_does_not_interrupt_turn(assistant_env, caplog):
    service, app, provider = assistant_env
    await app.persistence_mgr.execute_async(sa.schema.DropTable(WorkspaceMetadata.__table__))
    provider.invoke_llm.return_value = Message(role='assistant', content='Hello')
    ctx = make_context(manage=True)
    conv = await service.create(ctx)
    result = await service.turn(ctx, conv['uuid'], 0, text='Hi')
    assert result['status'] == 'ready'
    assert 'Search settings unavailable for assistant prompt' in caplog.text


@pytest.mark.asyncio
async def test_workspace_call_write_approval_and_read_direct(assistant_env):
    service, app, provider = assistant_env
    ctx = make_context(manage=True)

    # 1. Write operation enters approval
    write_msg = Message.model_validate(
        {
            'role': 'assistant',
            'content': 'I will copy the pipeline.',
            'tool_calls': [
                {
                    'id': 'call-copy',
                    'type': 'function',
                    'function': {
                        'name': 'workspace_call',
                        'arguments': '{"operation_id": "pipeline.copy", "arguments": {"pipeline_uuid": "pipe-1"}}',
                    },
                }
            ],
        }
    )
    provider.invoke_llm.side_effect = [
        write_msg,
        Message(role='assistant', content='Copy complete'),
    ]

    conv = await service.create(ctx)
    res = await service.turn(ctx, conv['uuid'], 0, text='Copy pipeline')
    assert res['status'] == 'approval'
    app.pipeline_service.copy_pipeline.assert_not_awaited()

    # Verify public_view enrichment
    view = service.public_view(res)
    assert len(view['pending']) == 1
    pending_item = view['pending'][0]
    assert pending_item['name'] == 'workspace_call'
    assert pending_item['arguments']['operation_id'] == 'pipeline.copy'
    assert pending_item['operation']['id'] == 'pipeline.copy'
    assert pending_item['operation']['risk'] == 'write'
    assert pending_item['operation']['label']['zh_Hans'] == '复制聊天'

    # 2. User approves -> executes
    res_approve = await service.turn(ctx, conv['uuid'], 1, approved=True)
    assert res_approve['status'] == 'ready'
    app.pipeline_service.copy_pipeline.assert_awaited_once()

    # 3. Read operation executes directly without approval
    read_msg = Message.model_validate(
        {
            'role': 'assistant',
            'content': 'Listing pipelines.',
            'tool_calls': [
                {
                    'id': 'call-list',
                    'type': 'function',
                    'function': {
                        'name': 'workspace_call',
                        'arguments': '{"operation_id": "pipeline.list", "arguments": {}}',
                    },
                }
            ],
        }
    )
    provider.invoke_llm.side_effect = [
        read_msg,
        Message(role='assistant', content='Listed'),
    ]

    conv_read = await service.create(ctx)
    res_read = await service.turn(ctx, conv_read['uuid'], 0, text='List pipelines')
    assert res_read['status'] == 'ready'
    app.pipeline_service.get_pipelines.assert_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('approved', [False, True])
async def test_knowledge_edit_only_runs_after_approval_of_exact_passage(assistant_env, approved):
    service, app, provider = assistant_env
    ctx = make_context()
    app.knowledge_service = SimpleNamespace(edit_document=AsyncMock(return_value={'file_id': 'doc-a', 'version': 4}))
    change = {
        'kb_uuid': 'kb-a',
        'file_id': 'doc-a',
        'expected_version': 3,
        'old_text': 'Returns within 7 days.',
        'new_text': 'Returns within 14 days.',
    }
    proposal = {'operation_id': 'knowledge.document.edit', 'arguments': change}
    provider.invoke_llm.side_effect = [
        Message(
            role='assistant',
            content='Update the returns policy.',
            tool_calls=[
                {
                    'id': 'edit-policy',
                    'type': 'function',
                    'function': {'name': 'workspace_call', 'arguments': json.dumps(proposal)},
                }
            ],
        ),
        Message(role='assistant', content='Done.' if approved else 'Cancelled.'),
    ]
    conversation = await service.create(ctx)
    turn = await service.turn(ctx, conversation['uuid'], 0, text='Update the returns policy to 14 days.')
    assert turn['status'] == 'approval'
    pending = service.public_view(turn)['pending']
    assert len(pending) == 1 and pending[0]['arguments'] == proposal
    app.knowledge_service.edit_document.assert_not_awaited()
    turn = await service.turn(ctx, conversation['uuid'], 1, approved=approved)
    assert turn['status'] == 'ready'
    if approved:
        app.knowledge_service.edit_document.assert_awaited_once_with(ctx, **change)
    else:
        app.knowledge_service.edit_document.assert_not_awaited()


@pytest.mark.asyncio
async def test_workspace_call_user_decline_does_not_execute(assistant_env):
    service, app, provider = assistant_env
    ctx = make_context(manage=True)

    write_msg = Message.model_validate(
        {
            'role': 'assistant',
            'content': 'I will copy the pipeline.',
            'tool_calls': [
                {
                    'id': 'call-copy',
                    'type': 'function',
                    'function': {
                        'name': 'workspace_call',
                        'arguments': '{"operation_id": "pipeline.copy", "arguments": {"pipeline_uuid": "pipe-1"}}',
                    },
                }
            ],
        }
    )
    provider.invoke_llm.side_effect = [
        write_msg,
        Message(role='assistant', content='Understood, cancelled.'),
    ]

    conv = await service.create(ctx)
    res = await service.turn(ctx, conv['uuid'], 0, text='Copy pipeline')
    assert res['status'] == 'approval'

    # User declines
    res_decline = await service.turn(ctx, conv['uuid'], 1, approved=False)
    assert res_decline['status'] == 'ready'
    app.pipeline_service.copy_pipeline.assert_not_awaited()

    # Tool message reflects denial
    tool_msg = next(m for m in service.public_view(res_decline)['messages'] if m['role'] == 'tool')
    assert tool_msg['tool']['result']['status'] == 'denied'


async def test_plugin_list_requires_matching_workspace_before_read(mock_app):
    ctx = make_context()
    mock_app.plugin_connector = SimpleNamespace(
        require_workspace_context=AsyncMock(side_effect=ValueError('wrong workspace')), list_plugins=AsyncMock()
    )
    result = await workspace_call(mock_app, ctx, operation_id='plugin.list')
    assert not result['ok']
    mock_app.plugin_connector.require_workspace_context.assert_awaited_once_with(ctx)
    mock_app.plugin_connector.list_plugins.assert_not_awaited()


async def test_audit_log_filters_and_bounded_changes(mock_app):
    ctx = make_context(audit=True)
    op = 'monitoring.operation_logs'
    service = WorkspaceSettingsService(mock_app)
    row = {
        'actor_name': 'Sam',
        'action': 'update',
        'resource_id': 'pipeline-1',
        'integrity_ok': True,
        'detail': 'private forensics',
        'changes': [{'field': 'name', 'before': 'x' * 300, 'after': 'new'}] * 8,
    }
    service.query_logs = AsyncMock(
        return_value={
            'records': [row],
            'total': 5,
            'integrity_failed_count': 0,
            'chain_failed_count': 0,
            'tampered_count': 0,
        }
    )
    mock_app.workspace_settings_service = service
    filters = {'actor': 'user-1', 'action': 'update', 'resource_type': 'pipeline', 'search': 'rename'}
    denied = await workspace_call(mock_app, make_context(), operation_id=op)
    assert not denied['ok'] and denied['error']['code'] == 'not_found'
    service.query_logs.assert_not_awaited()
    result = await workspace_call(mock_app, ctx, operation_id=op, arguments={**filters, 'limit': 2})
    service.query_logs.assert_awaited_once_with(
        ctx.workspace_uuid,
        limit=2,
        search='rename',
        action='update',
        resource_type='pipeline',
        actor_account_uuid='user-1',
    )
    page = result['result']
    assert page['query'] == filters and page['returned'] == 1 and page['total'] == 5
    record = page['records'][0]
    assert (record['actor'], record['action'], record['resource_id'], record['integrity_ok']) == (
        'Sam',
        'update',
        'pipeline-1',
        True,
    )
    assert 'detail' not in record and len(record['changes']) == 6 and len(record['changes'][0]['before']) == 160


async def test_configure_local_agent_preserves_runner_settings_and_validates_bindings(mock_app):
    ctx = make_context()
    service = mock_app.pipeline_service = PipelineService(mock_app)
    runner = 'plugin:langbot-team/LocalAgent/default'
    ai = {
        'runner': {'id': runner, 'expire-time': 4},
        'runner_config': {
            runner: {'model': {'fallbacks': ['backup'], 'reasoning': {'level': 'low'}}},
            'other': {'keep': True},
        },
    }
    prefs = {'enable_all_plugins': False, 'plugins': []}
    service.get_pipeline = AsyncMock(return_value={'config': {'ai': ai}, 'extensions_preferences': prefs})
    service.update_pipeline = AsyncMock()
    mock_app.model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock())
    mock_app.knowledge_service = SimpleNamespace(get_knowledge_base=AsyncMock(return_value=None))
    args = {
        'pipeline_uuid': str(uuid4()),
        'model_uuid': str(uuid4()),
        'knowledge_base_uuids': [str(uuid4())],
        'system_prompt': 'Help.',
    }
    op = 'pipeline.configure_local_agent'
    missing = await workspace_call(mock_app, ctx, operation_id=op, arguments=args)
    assert missing['error']['code'] == 'resource_not_found'
    service.update_pipeline.assert_not_awaited()
    mock_app.knowledge_service.get_knowledge_base.return_value = {}
    result = await workspace_call(mock_app, ctx, operation_id=op, arguments=args)
    assert result['url'] == f'/home/pipelines?id={args["pipeline_uuid"]}'
    mock_app.model_mgr.get_model_by_uuid.assert_awaited_with(ctx, args['model_uuid'])
    mock_app.knowledge_service.get_knowledge_base.assert_awaited_with(ctx, args['knowledge_base_uuids'][0])
    update = service.update_pipeline.await_args.args[2]
    assert update['extensions_preferences']['plugins'] == [{'author': 'langbot-team', 'name': 'LocalAgent'}]
    assert update['config']['ai'] == {
        'runner': {'id': runner, 'expire-time': 4},
        'runner_config': {
            'other': {'keep': True},
            runner: {
                'model': {'primary': args['model_uuid'], 'fallbacks': ['backup'], 'reasoning': {'level': 'low'}},
                'prompt': [{'role': 'system', 'content': 'Help.'}],
                'knowledge-bases': args['knowledge_base_uuids'],
            },
        },
    }
