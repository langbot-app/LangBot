"""Run-scoped platform tool contracts at the Host action and IM adapter boundaries."""

from __future__ import annotations

import asyncio
import copy
import logging
import re
import socket
import time
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from langbot_plugin.api.entities.builtin.platform import entities, events, message
from langbot_plugin.api.entities.builtin.runner.interaction import (
    InteractionDeliveryCapabilities,
    InteractionHandle,
    InteractionRequest,
)
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.errors import ActionCallError
from langbot_plugin.runtime.io.connections.stdio import StdioConnection
from langbot_plugin.runtime.io.handler import Handler
from langbot_plugin.runtime.security import PLUGIN_FILE_STORAGE_DIR_ENV

from langbot.pkg.core.app import Application
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.agent.runner.execution_context import build_execution_query
from langbot.pkg.agent.runner.host_models import AgentBinding, AgentEventEnvelope
from langbot.pkg.agent.runner.orchestrator import AgentRunOrchestrator
from langbot.pkg.agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME, REMINDER_API, freeze_platform_context
from langbot.pkg.agent.runner.registry import RunnerRegistry
from langbot.pkg.agent.runner.session_registry import get_session_registry
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.entity.persistence.base import Base
from langbot.pkg.entity.persistence.bot import Bot
from langbot.pkg.entity.persistence.plugin import PluginSetting
from langbot.pkg.persistence.databases.sqlite import SQLiteDatabaseManager
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.platform.botmgr import PlatformManager, RuntimeBot
from langbot.pkg.plugin.connector import PluginRuntimeConnector
from langbot.pkg.plugin.handler import RuntimeConnectionHandler
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot.pkg.workspace.service import WorkspaceService


pytestmark = [pytest.mark.integration, pytest.mark.contract('agent_platform_tools')]
module_loop = pytest.mark.asyncio(loop_scope='module')

RUNNER = RunnerDescriptor(
    id='plugin:test/recorder/default',
    source='plugin',
    label={'en_US': 'Boundary runner'},
    plugin_author='test',
    plugin_name='recorder',
    runner_name='default',
    usages=['agent'],
    capabilities={'tool_calling': True, 'interactions': True},
    permissions={'tools': ['detail', 'call'], 'interactions': ['request']},
)
BOT = 'recording-bot'
EVENT_GROUP = {'group_id': 'origin-group'}
EVENT_MEMBER = {**EVENT_GROUP, 'user_id': 'actor'}
GROUP = {'group_id': 'other-group'}
MEMBER = {**GROUP, 'user_id': 'other-member'}
CHAT = {'chat_type': 'private', 'chat_id': 'other-chat', 'message_id': 'other-message'}
TARGET = {'target_type': 'group', 'target_id': 'origin-group'}
CARD = {'title': 'Continue?', 'actions': [{'id': 'yes', 'label': 'Yes'}], 'expires_in_seconds': 60}


def chain(text):
    return message.MessageChain([message.Plain(text=text)])


# The adapter returns SDK objects, lists, receipts and void results, just like an IM integration.
USER = entities.User(id='returned-user', nickname='Ada')
ROOM = entities.UserGroup(id='returned-group', name='Research')
MEMBERSHIP = entities.UserGroupMember(group_id=ROOM.id, user=USER, role='admin')
MESSAGE = events.MessageReceivedEvent(
    message_id='other-message',
    chat_id='other-chat',
    sender=USER,
    message_chain=chain('original'),
    source_platform_object={'adapter_only': True},
)
RECEIPT = {'message_id': 'sent-42'}
USER_JSON = USER.model_dump(mode='json')
ROOM_JSON = ROOM.model_dump(mode='json')
MEMBER_JSON = MEMBERSHIP.model_dump(mode='json')
MESSAGE_JSON = MESSAGE.model_dump(mode='json', exclude={'source_platform_object'})


def record_method(name, result=None):
    async def method(self, **kwargs):
        self.calls.append((name, kwargs))
        return copy.deepcopy(result)

    return method


class _RecordingPlatformAdapter:
    def __init__(self):
        self.apis = set()
        self.calls = []
        self.delivered = asyncio.Event()

    def get_supported_apis(self):
        return sorted(self.apis)

    def get_interaction_capabilities(self):
        if 'send_interaction' in self.apis:
            return InteractionDeliveryCapabilities(action_styles=['default', 'primary', 'danger'])
        return InteractionDeliveryCapabilities()

    async def send_message(self, target_type, target_id, message):
        self.calls.append(('send_message', dict(target_type=target_type, target_id=target_id, message=message)))
        self.delivered.set()
        return dict(RECEIPT)

    async def send_interaction(self, target_type, target_id, request, callback_token, reply_to=None):
        self.calls.append(
            (
                'send_interaction',
                dict(
                    target_type=target_type,
                    target_id=target_id,
                    request=request,
                    callback_token=callback_token,
                    reply_to=reply_to,
                ),
            )
        )
        self.delivered.set()
        return InteractionHandle(message_id='card-message')

    get_message = record_method('get_message', MESSAGE)
    delete_message = record_method('delete_message')
    get_group_info = record_method('get_group_info', ROOM)
    get_group_list = record_method('get_group_list', [ROOM])
    get_group_member_list = record_method('get_group_member_list', [MEMBERSHIP])
    get_group_member_info = record_method('get_group_member_info', MEMBERSHIP)
    set_group_name = record_method('set_group_name')
    mute_member = record_method('mute_member')
    unmute_member = record_method('unmute_member')
    kick_member = record_method('kick_member')
    leave_group = record_method('leave_group')
    get_user_info = record_method('get_user_info', USER)
    get_friend_list = record_method('get_friend_list', [USER])
    approve_friend_request = record_method('approve_friend_request')
    approve_group_invite = record_method('approve_group_invite')


@dataclass(frozen=True)
class Case:
    parameters: dict
    method: str
    kwargs: dict
    result: object = None
    event: str = 'message.received'


CASES = {
    'event_reply': Case({'text': '  reply  '}, 'send_message', {**TARGET, 'message': chain('reply')}, RECEIPT),
    'event_delete_message': Case(
        {}, 'delete_message', {'chat_type': 'group', 'chat_id': 'origin-group', 'message_id': 'origin-message'}
    ),
    'event_get_actor': Case({}, 'get_user_info', {'user_id': 'actor'}, USER_JSON),
    'event_get_group': Case({}, 'get_group_info', EVENT_GROUP, ROOM_JSON),
    'event_get_group_member': Case({}, 'get_group_member_info', EVENT_MEMBER, MEMBER_JSON),
    'event_mute_member': Case({'duration': 73}, 'mute_member', {**EVENT_MEMBER, 'duration': 73}),
    'event_unmute_member': Case({}, 'unmute_member', EVENT_MEMBER),
    'event_kick_member': Case({}, 'kick_member', EVENT_MEMBER),
    'event_respond_friend_request': Case(
        {'approve': True, 'remark': 'colleague'},
        'approve_friend_request',
        {'request_id': 'im-request', 'approve': True, 'remark': 'colleague'},
        event='friend.request_received',
    ),
    'event_respond_group_invite': Case(
        {'approve': True},
        'approve_group_invite',
        {'request_id': 'im-request', 'approve': True},
        event='bot.invited_to_group',
    ),
    'platform_send_message': Case(
        {'target_type': 'person', 'target_id': ' other-user ', 'text': '  hello  '},
        'send_message',
        {'target_type': 'person', 'target_id': 'other-user', 'message': chain('hello')},
        RECEIPT,
    ),
    'platform_get_message': Case(CHAT, 'get_message', CHAT, MESSAGE_JSON),
    'platform_delete_message': Case(CHAT, 'delete_message', CHAT),
    'platform_get_group_info': Case(GROUP, 'get_group_info', GROUP, ROOM_JSON),
    'platform_get_group_list': Case({'_call': 'list groups'}, 'get_group_list', {}, [ROOM_JSON]),
    'platform_get_group_member_list': Case(GROUP, 'get_group_member_list', GROUP, [MEMBER_JSON]),
    'platform_get_group_member_info': Case(MEMBER, 'get_group_member_info', MEMBER, MEMBER_JSON),
    'platform_set_group_name': Case({**GROUP, 'name': 'New name'}, 'set_group_name', {**GROUP, 'name': 'New name'}),
    'platform_mute_member': Case({**MEMBER, 'duration': 97}, 'mute_member', {**MEMBER, 'duration': 97}),
    'platform_unmute_member': Case(MEMBER, 'unmute_member', MEMBER),
    'platform_kick_member': Case(MEMBER, 'kick_member', MEMBER),
    'platform_leave_group': Case(GROUP, 'leave_group', GROUP),
    'platform_get_user_info': Case({'user_id': 'other-user'}, 'get_user_info', {'user_id': 'other-user'}, USER_JSON),
    'platform_get_friend_list': Case({}, 'get_friend_list', {}, [USER_JSON]),
}
CARD_TOOL = 'request_interaction'
TOOL_NAMES = [*CASES, CARD_TOOL]


def test_all_platform_tools_have_boundary_cases():
    assert len(TOOL_NAMES) == 25
    # Reminder tools call no adapter: they run Unified API operations (tests/unit_tests/schedule/test_reminders.py).
    adapter_tools = {name for name, tool in PLATFORM_TOOLS_BY_NAME.items() if tool.api != REMINDER_API}
    assert set(TOOL_NAMES) == adapter_tools


@pytest_asyncio.fixture(scope='module', loop_scope='module')
async def host(tmp_path_factory):
    root = tmp_path_factory.mktemp('platform-host')
    ap = Application()
    ap.logger = logging.getLogger(__name__)
    ap.instance_config = SimpleNamespace(
        data={'database': {'sqlite': {'path': str(root / 'host.db')}}, 'plugin': {'enable': False}}
    )
    ap.persistence_mgr = PersistenceManager(ap)
    ap.persistence_mgr.db = SQLiteDatabaseManager(ap)
    async with AsyncExitStack() as cleanup:
        cleanup.push_async_callback(ap.persistence_mgr.shutdown)
        await ap.persistence_mgr.db.initialize()
        async with ap.persistence_mgr.get_db_engine().begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        ap.workspace_service = WorkspaceService(ap, instance_uuid='test-instance')
        workspace = await ap.workspace_service.ensure_singleton_workspace()
        placement = await ap.workspace_service.get_execution_binding(workspace.uuid)
        context = ExecutionContext(
            instance_uuid=placement.instance_uuid,
            workspace_uuid=workspace.uuid,
            placement_generation=placement.placement_generation,
        )
        installation = InstallationBinding(
            instance_uuid=context.instance_uuid,
            workspace_uuid=context.workspace_uuid,
            placement_generation=context.placement_generation,
            installation_uuid=str(uuid4()),
            artifact_digest='a' * 64,
            runtime_revision=1,
        )
        # Keep installation grants constant when varying the narrower per-run allowlist.
        permissions = {'workspace_operations': [], 'capabilities': ['bot.message.send', 'bot.platform_api']}
        async with ap.persistence_mgr.tenant_uow(workspace.uuid) as uow:
            uow.session.add(
                PluginSetting(
                    workspace_uuid=workspace.uuid,
                    plugin_author=RUNNER.plugin_author,
                    plugin_name=RUNNER.plugin_name,
                    installation_uuid=installation.installation_uuid,
                    artifact_digest=installation.artifact_digest,
                    runtime_revision=1,
                    permission_declaration=permissions,
                    permission_grants=permissions,
                    permission_snapshot=permissions,
                )
            )

        ap.plugin_connector = PluginRuntimeConnector(ap, None)
        ap.platform_mgr = PlatformManager(ap)
        ap.agent_run_orchestrator = AgentRunOrchestrator(ap, RunnerRegistry(ap))
        ap.tool_mgr = ToolManager(ap)
        await ap.tool_mgr.initialize()
        cleanup.push_async_callback(ap.tool_mgr.shutdown)

        # A local socket pair carries real SDK action envelopes without a listening port or Runtime process.
        left, right = socket.socketpair()
        host_io = StdioConnection(*await asyncio.open_connection(sock=left))
        runner_io = StdioConnection(*await asyncio.open_connection(sock=right))
        with pytest.MonkeyPatch.context() as env:
            env.setenv(PLUGIN_FILE_STORAGE_DIR_ENV, str(root / 'host-files'))
            handler = RuntimeConnectionHandler(host_io, None, ap)
        ap.plugin_connector.handler = handler
        handler.register_installation_binding(
            installation, plugin_author=RUNNER.plugin_author, plugin_name=RUNNER.plugin_name
        )
        runner = Handler(runner_io, file_storage_dir=root / 'runner-files')
        runner.bind_action_context(installation)
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(handler.run())
            tasks.create_task(runner.run())
            try:
                yield ap, context, runner
            finally:
                await runner.close()
                await handler.close()


@asynccontextmanager
async def platform_run(host, name, *, grant=True, apis=None):
    ap, context, runner = host
    case = CASES.get(name)
    adapter = _RecordingPlatformAdapter()
    adapter.apis = {case.method if case else 'send_interaction'} if apis is None else set(apis)
    bot = Bot(uuid=BOT, workspace_uuid=context.workspace_uuid, adapter='recording', enable=True)
    ap.platform_mgr.bots = [RuntimeBot(ap, bot, adapter, ap.logger, context)]
    event = AgentEventEnvelope(
        event_id='host-event',
        event_type=case.event if case else 'message.received',
        workspace_id=context.workspace_uuid,
        bot_id=BOT,
        source='platform',
        actor={'actor_type': 'user', 'actor_id': 'actor'},
        input={'text': 'test'},
        delivery={
            'surface': 'im',
            'reply_target': {**TARGET, **EVENT_GROUP, 'message_id': 'origin-message'},
            'platform_capabilities': {'supported_apis': adapter.get_supported_apis()},
            'interactions': adapter.get_interaction_capabilities(),
        },
        data={'request_id': 'im-request'},
    )
    binding = AgentBinding(
        binding_id='binding',
        runner_id=RUNNER.id,
        processor_id='agent',
        resource_policy={'allowed_platform_tool_names': [name] if grant else []},
        delivery_policy={'enable_interactions': True},
    )
    resources = await ap.agent_run_orchestrator.resource_builder.build_resources_from_binding(
        context, event, binding, RUNNER
    )
    registry = get_session_registry()
    run_id = str(uuid4())
    await registry.register(
        run_id,
        RUNNER.id,
        None,
        RUNNER.get_plugin_id(),
        resources,
        workspace_id=event.workspace_id,
        bot_id=event.bot_id,
        platform_context=freeze_platform_context(event),
        execution_query=build_execution_query(event, [], context),
        binding_id=binding.binding_id,
        processor_type=binding.processor_type,
        processor_id=binding.processor_id,
        interactions_enabled=binding.delivery_policy.enable_interactions,
        interactions_authorized='request' in RUNNER.permissions.interactions,
    )

    async def action(operation, **payload):
        return await runner.call_action(operation, {'run_id': run_id, 'tool_name': name, **payload})

    try:
        yield resources, adapter, action
    finally:
        await registry.unregister(run_id)


async def check_catalog_and_detail(resources, name, action):
    definition = PLATFORM_TOOLS_BY_NAME[name]
    assert resources['platform_capabilities']['authorized_tools'] == [name]
    assert resources['platform_capabilities']['unavailable_tools'] == []
    (tool,) = resources['tools']
    assert (tool['tool_name'], tool['source'], tool['source_id']) == (name, 'platform', name)
    assert tool['operations'] == ['detail', 'call']
    assert tool['parameters'] == definition.parameters
    detail = (await action(Action.GET_TOOL_DETAIL))['tool']
    assert detail['name'] == name
    assert detail['description'] == tool['description'] == definition.description['en_US']
    assert detail['description'].strip()
    assert detail['parameters'] == definition.parameters


@module_loop
@pytest.mark.parametrize(
    ('name', 'case'),
    [
        *(pytest.param(name, case, id=name) for name, case in CASES.items()),
        pytest.param(
            'event_respond_friend_request',
            Case(
                {'approve': False, 'remark': 'declined'},
                'approve_friend_request',
                {'request_id': 'im-request', 'approve': False, 'remark': 'declined'},
            ),
            id='event_respond_friend_request-reject',
        ),
        pytest.param(
            'event_respond_group_invite',
            Case({'approve': False}, 'approve_group_invite', {'request_id': 'im-request', 'approve': False}),
            id='event_respond_group_invite-reject',
        ),
    ],
)
async def test_tool_boundary(host, name, case):
    async with platform_run(host, name) as (resources, adapter, action):
        await check_catalog_and_detail(resources, name, action)
        assert await action(Action.CALL_TOOL, parameters=case.parameters) == {'result': case.result}
        assert adapter.calls == [(case.method, case.kwargs)]


@module_loop
@pytest.mark.parametrize('method', ['send_interaction', 'send_message'])
async def test_interaction_boundary(host, method):
    ap, context, _ = host
    interactions = ap.agent_run_orchestrator.interaction_manager
    async with platform_run(host, CARD_TOOL, apis=[method]) as (resources, adapter, action):
        await check_catalog_and_detail(resources, CARD_TOOL, action)
        started = int(time.time())
        native = method == 'send_interaction'
        async with asyncio.TaskGroup() as tasks:
            call = tasks.create_task(action(Action.CALL_TOOL, parameters=CARD))
            async with asyncio.timeout(5):
                await adapter.delivered.wait()
            scope = dict(bot_id=BOT, conversation_id='group_origin-group', actor_id='actor')
            if native:
                ((observed_method, kwargs),) = adapter.calls
                request, token = kwargs['request'], kwargs['callback_token']
                assert isinstance(request, InteractionRequest)
                assert isinstance(token, str) and token
                assert re.fullmatch(r'card-[0-9a-f]{32}', request.interaction_id)
                assert started + 60 <= request.expires_at <= int(time.time()) + 60
                expected = InteractionRequest(
                    interaction_id=request.interaction_id,
                    title='Continue?',
                    actions=[{'id': 'yes', 'label': 'Yes', 'style': 'default'}],
                    expires_at=request.expires_at,
                    fallback_text='Continue?\nActions: Yes',
                )
                assert (observed_method, kwargs) == (
                    'send_interaction',
                    {**TARGET, 'request': expected, 'callback_token': token, 'reply_to': 'origin-message'},
                )
                record = await interactions.consume_callback(
                    callback_token=token, submission={'action_ref': 0}, **scope
                )
                assert interactions.wake_waiter(record, 'actor')
            else:
                assert adapter.calls == [
                    ('send_message', {**TARGET, 'message': chain('Continue?\nActions: Yes\n1 Yes')})
                ]
                assert await interactions.consume_text_message(workspace_id=context.workspace_uuid, text='1', **scope)
        response = call.result()
        submission = response['result']['submission']
        assert re.fullmatch(r'card-[0-9a-f]{32}', submission['interaction_id'])
        assert started <= submission['submitted_at'] <= int(time.time())
        if native:
            assert submission['interaction_id'] == request.interaction_id
        assert response == {
            'result': {
                'status': 'submitted',
                'deadline_at': None,
                'submission': {
                    'interaction_id': submission['interaction_id'],
                    'action_id': 'yes',
                    'label': None if native else 'Yes',
                    'values': {},
                    'submitted_at': submission['submitted_at'],
                },
                'degraded': []
                if native
                else [
                    {'path': 'actions[0].style', 'reason': 'unsupported_style', 'applied': 'default'},
                    {'path': 'platform', 'reason': 'unsupported_structure', 'applied': 'text_fallback'},
                ],
            }
        }
        assert len(adapter.calls) == 1


@module_loop
@pytest.mark.parametrize('name', TOOL_NAMES)
@pytest.mark.parametrize('mode', ['ungranted', 'unsupported', 'capability_removed'])
async def test_refused_calls_have_no_side_effects(host, name, mode):
    async with platform_run(host, name, grant=mode != 'ungranted', apis=[] if mode == 'unsupported' else None) as (
        resources,
        adapter,
        action,
    ):
        unsupported = f'Platform API {PLATFORM_TOOLS_BY_NAME[name].api} is no longer supported'
        if mode == 'capability_removed':
            await check_catalog_and_detail(resources, name, action)
            adapter.apis.clear()
            reason = unsupported
        else:
            assert resources['tools'] == []
            capabilities = resources['platform_capabilities']
            assert capabilities['authorized_tools'] == []
            assert capabilities['unavailable_tools'] == (
                [{'name': name, 'reason': 'adapter_api_unsupported'}] if mode == 'unsupported' else []
            )
            reason = rf'(?:tool {name} is not authorized|Tool not found: {name})'
            if mode == 'unsupported':
                reason = f'{reason}|{unsupported}'
        parameters = CARD if name == CARD_TOOL else CASES[name].parameters
        with pytest.raises(ActionCallError, match=reason):
            await action(Action.CALL_TOOL, parameters=parameters)
        assert adapter.calls == []
