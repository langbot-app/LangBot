"""Agent API contracts against real workspace data and an offline runner boundary."""

from __future__ import annotations

import datetime as dt
import logging
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.errors import RunnerNotFoundError
from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOL_DEFINITIONS
from langbot.pkg.api.application.contracts import ApplicationAPIException
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.agent import AgentService
from langbot.pkg.api.http.service.bot import BotService
from langbot.pkg.api.http.service.model import LLMModelsService
from langbot.pkg.api.http.service.pipeline import PipelineService
from langbot.pkg.entity.persistence.agent import Agent
from langbot.pkg.entity.persistence.agent_run import AgentRun, AgentRunEvent
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.pipeline import LegacyPipeline
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.pipeline.pipelinemgr import PipelineManager
from langbot.pkg.storage.artifacts import ArtifactService
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


pytestmark = pytest.mark.asyncio
A, B = 'workspace-a', 'workspace-b'
RUNNER = 'plugin:test/runner/default'
OTHER = 'plugin:test/other/default'
WELCOME = 'plugin:test/welcome/default'
REQUEST = RequestContext(
    instance_uuid='instance-test',
    placement_generation=1,
    request_id='req-1',
    auth_type='jwt',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='account-test'),
    workspace=WorkspaceContext(A, 'member', 'owner', frozenset()),
)


def descriptor(runner_id, usage='agent', **fields):
    return RunnerDescriptor(
        id=runner_id,
        source='plugin',
        plugin_author='test',
        plugin_name=runner_id.split('/')[1],
        runner_name='default',
        label={'en_US': runner_id},
        usages=[usage],
        **fields,
    )


class Runners:
    def __init__(self):
        self.installed = {
            RUNNER: descriptor(
                RUNNER,
                config_schema=[{'name': 'temperature', 'default': 0.2}, {'name': 'optional'}],
            ),
            OTHER: descriptor(OTHER),
            WELCOME: descriptor(
                WELCOME,
                'event',
                supported_event_patterns=['group.member_joined'],
                config_schema=[{'name': 'greeting', 'required': True}],
            ),
        }

    async def get(self, context, runner_id):
        if runner_id not in self.installed:
            raise RunnerNotFoundError(runner_id)
        return self.installed[runner_id]

    async def list_runners(self, context, *, usage='agent', **kwargs):
        return [runner for runner in self.installed.values() if usage in runner.usages]


@pytest.fixture
async def service():
    async def binding(workspace_uuid, *, expected_generation):
        return ExecutionContext(REQUEST.instance_uuid, workspace_uuid, expected_generation)

    engine = create_async_engine('sqlite+aiosqlite://')
    try:
        async with engine.begin() as conn:
            for model in (Agent, LegacyPipeline, Bot, PluginSetting, AgentRun, AgentRunEvent):
                await conn.run_sync(model.__table__.create)
        app = SimpleNamespace(
            logger=logging.getLogger(__name__),
            runner_registry=Runners(),
            instance_config=SimpleNamespace(data={}),
            ver_mgr=SimpleNamespace(get_current_version=lambda: '1.0.0'),
            workspace_service=SimpleNamespace(get_execution_binding=binding),
            sess_mgr=SimpleNamespace(session_list=[]),
        )
        app.persistence_mgr = PersistenceManager(app)
        app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
        app.pipeline_mgr = PipelineManager(app)
        app.pipeline_mgr.stage_dict = {}  # Exercise publication without running platform or model stages.
        app.pipeline_service = PipelineService(app)
        app.bot_service = BotService(app)
        app.llm_model_service = LLMModelsService(app)
        yield AgentService(app)
    finally:
        await engine.dispose()


def config(runner=RUNNER, **settings):
    return {'runner': {'id': runner}, 'runner_config': {runner: {}} if runner else {}, **settings}


async def create(service, workspace=A, **fields):
    result = await service.create_agent(workspace, fields)
    assert result['kind'] == fields.get('kind', 'agent')
    return result['uuid']


async def test_form_metadata_describes_runners_and_available_tools(service):
    app = service.ap
    app.pipeline_config_meta_ai = {'name': 'ai', 'stages': [{'name': 'runner'}]}
    app.pipeline_config_meta_output = {'name': 'output'}
    app.pipeline_config_meta_speech = {'name': 'speech'}

    async def catalog(context, *, include_skill_authoring=False, include_mcp_resource_tools=False):
        tools = [{'name': 'weather', 'source': 'mcp', 'source_name': 'weather-server'}]
        if include_skill_authoring:
            tools.append({'name': 'author'})
        if include_mcp_resource_tools:
            tools.append({'name': 'read'})
        return tools

    app.tool_mgr = SimpleNamespace(get_resolved_tool_catalog=catalog)
    metadata = await service.get_agent_metadata(REQUEST)
    assert [item['id'] for item in metadata['event_processors']] == [WELCOME]
    assert metadata['runner_config'] == app.pipeline_config_meta_ai
    assert 'activity' not in metadata
    tools = {tool['name'] for tool in metadata['platform_tools']}
    assert 'event_reply' in tools and 'call_platform_api' not in tools
    assert {tool['name'] for tool in metadata['host_tools']} == {'weather', 'author', 'read'}
    assert {k['name']: (k['supported_event_patterns'], k['message_only']) for k in metadata['kinds']} == {
        'agent': (['*'], False),
        'pipeline': (['message.received'], True),
        'event_processor': (['*'], False),
        'command_processor': (['message.received'], True),
    }


async def test_agent_and_pipeline_share_a_workspace_catalog_but_keep_separate_details(service):
    key = await create(service, name='Support', supported_event_patterns=['group.*'])
    pipeline = await create(
        service, REQUEST, kind='pipeline', name='Chat', description='Legacy', emoji='P', runner_id=OTHER
    )
    await create(service, B, name='Hidden')
    await create(service, ExecutionContext(REQUEST.instance_uuid, B, 1), kind='pipeline', name='Hidden chat')
    # Use distinct timestamps, regardless of the database clock precision.
    db = service.ap.persistence_mgr
    await db.execute_async(sa.update(Agent).where(Agent.uuid == key).values(updated_at=dt.datetime(2025, 1, 1)))
    await db.execute_async(
        sa.update(LegacyPipeline).where(LegacyPipeline.uuid == pipeline).values(updated_at=dt.datetime(2025, 1, 2))
    )
    items = await service.get_agents(A)
    assert [row['uuid'] for row in items] == [pipeline, key]
    assert all('config' not in row for row in items)
    assert items[0]['capability'] == {'supported_event_patterns': ['message.received'], 'message_only': True}
    assert items[1]['capability'] == {'supported_event_patterns': ['group.*'], 'message_only': False}
    assert (await service.get_agent(A, key))['kind'] == 'agent'
    chat = await service.get_agent(A, pipeline)
    assert (chat['kind'], chat['component_ref'], chat['name'], chat['description'], chat['emoji']) == (
        'pipeline',
        'pipeline',
        'Chat',
        'Legacy',
        'P',
    )
    assert 'enabled' not in chat and chat['config']['ai']['runner']['id'] == OTHER
    await service.update_agent(REQUEST, pipeline, {'name': 'Renamed'})
    assert (await service.ap.pipeline_service.get_pipeline(A, pipeline))['name'] == 'Renamed'
    runtime = await service.ap.pipeline_mgr.get_pipeline_by_uuid(REQUEST, pipeline)
    assert runtime.pipeline_entity.name == 'Renamed'
    await service.delete_agent(REQUEST, pipeline)
    assert await service.ap.pipeline_mgr.get_pipeline_by_uuid(REQUEST, pipeline) is None
    assert await service.get_agent(A, pipeline) is None
    assert (await service.get_agent(A, key))['name'] == 'Support'


async def test_edits_and_removal_only_affect_the_selected_unbound_agent(service):
    keep = await create(service, name='Keep')
    key = await create(service, name='Target')
    assert await service.get_agent(B, key) is None
    with pytest.raises(ValueError, match='not found'):
        await service.update_agent(B, key, {'name': 'Foreign'})
    with pytest.raises(WorkspaceNotFoundError):
        await service.delete_agent(B, key)
    assert (await service.get_agent(A, key))['name'] == 'Target'
    await service.update_agent(A, key, {'name': 'Updated'})
    db = service.ap.persistence_mgr
    await db.execute_async(
        sa.insert(Bot).values(
            uuid='bot',
            workspace_uuid=A,
            name='Support',
            description='',
            adapter='test',
            adapter_config={},
            event_bindings=[{'event_pattern': 'message.received', 'target_type': 'agent', 'target_uuid': key}],
        )
    )
    with pytest.raises(ApplicationAPIException) as exc:
        await service.delete_agent(A, key)
    assert exc.value.error.code == 'resource_in_use'
    assert (await service.get_agent(A, key))['name'] == 'Updated'
    await db.execute_async(sa.update(Bot).where(Bot.uuid == 'bot').values(event_bindings=[]))
    await service.delete_agent(A, key)
    assert await service.get_agent(A, key) is None
    remaining = await service.get_agents(A)
    assert [(item['uuid'], item['name']) for item in remaining] == [(keep, 'Keep')]


async def test_runner_defaults_and_immutable_identity_survive_edits(service):
    key = await create(service, name='Support', component_ref=OTHER)
    initial = await service.get_agent(A, key)
    assert initial['component_ref'] == RUNNER
    assert initial['supported_event_patterns'] == ['*'] and 'enabled' not in initial
    assert initial['config']['runner'] == {'id': RUNNER, 'expire-time': 0}
    assert initial['config']['runner_config'] == {RUNNER: {'temperature': 0.2}}
    tools = initial['config']['allowed_platform_tools']
    assert set(tools) == {tool.name for tool in PLATFORM_TOOL_DEFINITIONS if tool.scope == 'platform'}
    assert 'platform_send_message' in tools and not any(tool.startswith('event_') for tool in tools)

    # A stale reference is repaired from configuration, never copied from the caller.
    await service.ap.persistence_mgr.execute_async(
        sa.update(Agent).where(Agent.uuid == key).values(component_ref='stale')
    )
    await service.update_agent(A, key, {'component_ref': OTHER})
    assert (await service.get_agent(A, key))['component_ref'] == RUNNER
    await service.update_agent(
        A,
        key,
        {
            'uuid': 'ignored',
            'workspace_uuid': B,
            'kind': 'pipeline',
            'name': 'Renamed',
            'created_at': '2000-01-01',
            'updated_at': '2000-01-01',
            'capability': {'message_only': True},
            'component_ref': RUNNER,
            'config': config(OTHER),
            'supported_event_patterns': [],
        },
    )
    changed = await service.get_agent(A, key)
    assert (changed['name'], changed['kind'], changed['created_at']) == ('Renamed', 'agent', initial['created_at'])
    assert changed['component_ref'] == changed['config']['runner']['id'] == OTHER
    assert changed['capability'] == {'supported_event_patterns': [], 'message_only': False}
    await service.update_agent(A, key, {'component_ref': RUNNER, 'config': config('')})
    assert (await service.get_agent(A, key))['component_ref'] is None


async def test_empty_runner_tools_and_event_scope_are_not_replaced_with_defaults(service):
    key = await create(
        service, component_ref=OTHER, config=config('', allowed_platform_tools=[]), supported_event_patterns=[]
    )
    stored = await service.get_agent(A, key)
    assert stored['component_ref'] is None
    assert stored['config']['allowed_platform_tools'] == []
    assert stored['capability']['supported_event_patterns'] == []


async def test_tools_and_skills_survive_unrelated_edits_until_explicitly_replaced(service):
    key = await create(service, config=config(allowed_skills=['triage']))
    original = (await service.get_agent(A, key))['config']
    assert 'allowed_tools' not in original and 'excluded_tools' not in original
    for selection in (
        {'excluded_tools': ['skip']},
        {'allowed_tools': ['selected']},
        {'allowed_tools': []},
        {'excluded_tools': []},
    ):
        await service.update_agent(A, key, {'config': config(**selection)})
        await service.update_agent(A, key, {'config': config()})
        saved = (await service.get_agent(A, key))['config']
        assert {k: saved[k] for k in ('allowed_tools', 'excluded_tools') if k in saved} == selection
        assert saved.get('allowed_skills') == ['triage']
    for selection in ([], None):
        await service.update_agent(A, key, {'config': config(allowed_skills=selection)})
        assert (await service.get_agent(A, key))['config']['allowed_skills'] == selection


@pytest.mark.parametrize(
    'invalid, error',
    [
        (None, 'Agent config'),
        ([], 'Agent config'),
        ({'runner': {'id': RUNNER}}, 'runner_config'),
        ({'runner': {'id': 123}, 'runner_config': {}}, 'runner.id'),
        (config(runner_config={RUNNER: ['invalid']}), 'runner_config'),
        (config(runner_config={}), 'runner_config'),
        (config(allowed_tools=[], excluded_tools=[]), 'excluded_tools'),
        (config(excluded_tools=None), 'excluded_tools'),
        (config(excluded_tools='skip'), 'excluded_tools'),
        (config(excluded_tools=[False]), 'excluded_tools'),
        (config(excluded_tools=[' skip']), 'excluded_tools'),
    ],
)
async def test_invalid_configuration_is_never_persisted(service, invalid, error):
    key = await create(service)
    before = await service.get_agent(A, key)
    with pytest.raises(ValueError, match=error):
        await service.create_agent(A, {'config': invalid})
    with pytest.raises(ValueError, match=error):
        await service.update_agent(A, key, {'config': invalid, 'name': 'Invalid'})
    assert await service.get_agent(A, key) == before
    assert [item['uuid'] for item in await service.get_agents(A)] == [key]


@pytest.mark.parametrize('invalid', [0, None, 'false'])
@pytest.mark.parametrize('field', ['enable-all-tools', 'mcp-resource-agent-read-enabled', 'mcp-resources'])
async def test_runner_flags_require_booleans(service, field, invalid):
    value = [{'uri': 'file:///README.md', 'enabled': invalid}] if field == 'mcp-resources' else invalid
    with pytest.raises(ValueError, match=f'{field}.*boolean'):
        await service.create_agent(A, {'config': config(runner_config={RUNNER: {field: value}})})
    assert await service.get_agents(A) == []


@pytest.mark.parametrize('draft', [None, WELCOME])
async def test_event_draft_is_inactive_until_configured_then_uses_installed_scope(service, draft):
    key = await create(service, kind='event_processor', component_ref=draft, supported_event_patterns=['*'])
    initial = await service.get_agent(A, key)
    assert initial['component_ref'] == draft and initial['supported_event_patterns'] == []
    if not draft:
        assert initial['config'] == {}
    await service.update_agent(
        A, key, {'component_ref': WELCOME, 'parameters': {'greeting': 'Hello'}, 'supported_event_patterns': ['*']}
    )
    service.ap.runner_registry.installed.pop(WELCOME)
    await service.update_agent(A, key, {'name': 'Offline'})
    stored = await service.get_agent(A, key)
    assert stored['name'] == 'Offline' and stored['component_ref'] == WELCOME
    assert stored['config']['runner_config'] == {WELCOME: {'greeting': 'Hello'}}
    assert stored['supported_event_patterns'] == ['group.member_joined']


async def test_only_an_installed_event_component_with_required_parameters_can_subscribe(service):
    for ref, error in [
        ('invalid:a/b/c', 'Select an installed'),
        (RUNNER, 'supported events'),
        (WELCOME, 'Required processor parameter'),
    ]:
        with pytest.raises(ValueError, match=error):
            await service.create_agent(A, {'kind': 'event_processor', 'component_ref': ref, 'parameters': {}})
    assert await service.get_agents(A) == []
    key = await create(
        service,
        kind='event_processor',
        component_ref=WELCOME,
        parameters={'greeting': 'Hello'},
        supported_event_patterns=['*'],
    )
    stored = await service.get_agent(A, key)
    assert stored['config']['runner_config'] == {WELCOME: {'greeting': 'Hello'}}
    assert stored['supported_event_patterns'] == ['group.member_joined']


async def test_run_history_follows_the_agent_across_runner_changes_and_fences_other_traces(service):
    key = await create(service)
    other = await create(service)
    processor = await create(service, kind='event_processor')
    db = service.ap.persistence_mgr
    for run_id, agent, binding, workspace in [
        ('old', None, f'agent_{key}_{RUNNER}', A),
        ('debug', None, f'debug:{key}:{RUNNER}', A),
        ('stable', key, 'new-binding', A),
        ('other', None, f'agent_{other}_{RUNNER}', A),
        ('other-debug', None, f'debug:{other}:{RUNNER}', A),
        ('conflicting', other, f'agent_{key}_{RUNNER}', A),
        ('foreign', key, f'agent_{key}_{RUNNER}', B),
        ('wrong-kind', None, f'event_processor:{key}', A),
        ('processor', None, f'event_processor:{processor}', A),
        ('foreign-processor', None, f'event_processor:{processor}', B),
    ]:
        await db.execute_async(
            sa.insert(AgentRun).values(
                run_id=run_id,
                binding_id=binding,
                workspace_id=workspace,
                agent_id=agent,
                runner_id=RUNNER,
                status='completed',
            )
        )
        if run_id in {'old', 'debug', 'stable', 'processor'}:
            for sequence in (1, 2):
                await db.execute_async(
                    sa.insert(AgentRunEvent).values(run_id=run_id, sequence=sequence, type='processor.log')
                )

    await service.update_agent(A, key, {'config': config(OTHER)})
    page = await service.get_processor_runs(A, key)
    assert [r['run_id'] for r in page['items']] == ['stable', 'debug', 'old']
    older = await service.get_processor_runs(A, key, before_id=page['items'][1]['id'])
    assert older['total'] == 3 and [r['run_id'] for r in older['items']] == ['old']
    for run in ['old', 'debug', 'stable', 'processor']:
        owner = processor if run == 'processor' else key
        trace = await service.get_processor_run_events(A, owner, run, after_sequence=1)
        assert trace['run']['run_id'] == run
        assert [(e['run_id'], e['sequence']) for e in trace['items']] == [(run, 2)]

    for run in ['other', 'other-debug', 'conflicting', 'foreign', 'wrong-kind']:
        with pytest.raises(ValueError, match='Processor run not found'):
            await service.get_processor_run_events(A, key, run)
    for run in ['wrong-kind', 'foreign-processor']:
        with pytest.raises(ValueError, match='Processor run not found'):
            await service.get_processor_run_events(A, processor, run)


@pytest.mark.parametrize('streaming', [False, True])
async def test_debug_delivers_only_public_events_with_the_persisted_runner_policy(service, streaming):
    key = await create(
        service,
        config=config(
            allowed_platform_tools=['platform_get_user_info'],
            event_tool_permissions={'message.*': ['event_reply'], 'group.member.joined': ['event_get_actor']},
            allowed_tools=['exec', 'weather'],
            allowed_skills=['triage'],
        ),
    )
    visible = [
        {'type': kind, 'data': {'tool_name': 'exec'}, 'sequence': number}
        for number, kind in enumerate(
            [
                'tool.call.started',
                'tool.call.completed',
                'message.delta',
                'message.completed',
                'processor.log',
                'run.completed',
            ],
            1,
        )
    ]
    received = []

    async def observe(data):
        received.append(data)

    async def run(event, binding, adapter_context):
        assert binding.delivery_policy.enable_streaming is streaming
        assert binding.delivery_policy.enable_reply is False
        assert binding.runner_id == RUNNER and binding.agent_id == key
        assert event.workspace_id == adapter_context['_execution_context'].workspace_uuid == A
        assert event.delivery.platform_capabilities['debug_mock'] is True
        assert 'send_message' in event.delivery.platform_capabilities['supported_apis']
        assert event.delivery.reply_target['target_id'] == 'debug-group'
        assert event.data == {'member_id': 'user-1'}
        policy = binding.resource_policy
        assert set(policy.allowed_platform_tool_names) == {
            'platform_get_user_info',
            'event_reply',
            'event_get_actor',
            'event_get_group',
            'event_get_group_member',
        }
        assert not policy.allow_all_tools and policy.allowed_tool_names == ['exec', 'weather']
        assert policy.allowed_skill_names == ['triage']
        for result in visible:
            await adapter_context['_result_observer']({**result, 'private_context': 'hidden'})
        await adapter_context['_result_observer']({'type': 'state.updated', 'data': {'private': True}})
        assert received == (visible if streaming else [])
        yield SimpleNamespace(role='assistant', content='answer', all_content=None)

    service.ap.agent_run_orchestrator = SimpleNamespace(run=run)
    result = await service.debug_agent(
        REQUEST,
        key,
        {
            'event_type': 'group.member.joined',
            'text': 'Member joined',
            'conversation_id': 'session',
            'data': {'member_id': 'user-1'},
        },
        on_result=observe if streaming else None,
    )
    assert received == (visible if streaming else [])
    assert result['execution_events'] == ([] if streaming else visible)
    assert result['conversation_id'] == 'session' and result['event_type'] == 'group.member.joined'
    assert result['final_text'] == 'answer'
    assert result['outputs'] == [{'kind': 'SimpleNamespace', 'role': 'assistant', 'text': 'answer'}]


@pytest.mark.parametrize(
    'event_type, group_id, target',
    [
        ('message.received', None, 'user-42'),
        ('message.reaction', '群组-42', '群组-42'),
        ('group.member_joined', None, 'debug-group'),
        ('bot.invited_to_group', None, 'debug-group'),
        ('friend.request_received', None, 'user-42'),
        ('custom.probe', '群组-42', '群组-42'),
    ],
)
async def test_debug_maps_actor_and_delivery_target_without_live_platform_calls(service, event_type, group_id, target):
    key = await create(service)
    data = {'member_id': 'user-42', 'member_name': '测试用户🙂', 'nested': {'value': [1, 2]}}
    if group_id:
        data['group_id'] = group_id

    async def run(event, binding, adapter_context):
        assert event.data == data and event.actor.actor_name == '测试用户🙂'
        assert event.delivery.reply_target['target_id'] == target
        capabilities = event.delivery.platform_capabilities
        assert 'delete_message' not in capabilities['supported_apis']
        assert capabilities['mock_options']['errors'] == {'event_reply': 'denied'}
        assert event.bot_id is None and not binding.delivery_policy.enable_reply
        yield SimpleNamespace(role='assistant', content='seen', all_content=None)

    service.ap.agent_run_orchestrator = SimpleNamespace(run=run)
    result = await service.debug_agent(
        REQUEST,
        key,
        {
            'event_type': event_type,
            'data': data,
            'text': 'probe',
            'mock': {'errors': {'event_reply': 'denied'}, 'unsupported_apis': ['delete_message']},
        },
    )
    assert result['final_text'] == 'seen'


async def test_debug_artifacts_are_authorized_for_the_real_sender_without_reading_bytes(service):
    key = await create(service)
    ref = 'art_' + 'a' * 32

    async def metadata(context, ids, **kwargs):
        assert context is REQUEST and ids == [ref]
        return [{'id': ref, 'name': 'report.pdf', 'mime_type': 'application/pdf', 'size': 50}]

    async def run(event, binding, adapter_context):
        grant = adapter_context['_input_grant']
        assert grant.sender is REQUEST and grant.ids == frozenset({ref})
        assert not hasattr(adapter_context['_query'], '_input_artifact_ids')
        (attachment,) = event.input.attachments
        assert attachment.ref == ref and attachment.content is None and attachment.url is None
        assert all(item.type == 'text' for item in event.input.contents)
        yield SimpleNamespace(role='assistant', content='read later', all_content=None)

    service.ap.artifact_service = SimpleNamespace(input_metadata=metadata)
    service.ap.agent_run_orchestrator = SimpleNamespace(run=run)
    result = await service.debug_agent(
        REQUEST,
        key,
        {'text': 'read report', 'artifact_ids': [ref], 'actor': {'actor_type': 'user', 'actor_id': 'spoofed-owner'}},
    )
    assert result['final_text'] == 'read later'


@pytest.mark.parametrize(
    'payload',
    [
        {'event_type': ''},
        {'data': []},
        {'data': None},
        {'data': False},
        {'mock': []},
        {'mock': {'errors': {'event_reply': None}}},
        {'actor': []},
        *[{'artifact_ids': value} for value in (None, '', {}, 'art_bad', ['same', 'same'], [None], ['x'] * 21)],
    ],
)
async def test_debug_rejects_invalid_envelopes_before_execution(service, payload):
    key = await create(service)
    service.ap.artifact_service = ArtifactService(service.ap)
    with pytest.raises(ValueError, match='artifact_ids' if 'artifact_ids' in payload else None):
        await service.debug_agent(REQUEST, key, payload)


async def test_debug_enforces_the_saved_event_scope(service):
    key = await create(service, supported_event_patterns=['message.*'])
    with pytest.raises(ValueError, match='does not support'):
        await service.debug_agent(REQUEST, key, {'event_type': 'group.member.joined'})
