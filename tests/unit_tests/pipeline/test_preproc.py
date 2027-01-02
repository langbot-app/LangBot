"""Check the Pipeline handoff to the Runner with real sessions and SDK messages."""

import logging
from types import SimpleNamespace

import pytest
from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.api.entities.builtin.provider.message import ContentElement, Message
from langbot_plugin.api.entities.context import EventContext

from langbot.pkg.agent.runner.query_entry_adapter import QueryEntryAdapter
from langbot.pkg.agent.runner.registry import RunnerRegistry
from langbot.pkg.entity.persistence.model import LLMModel, ModelProvider
from langbot.pkg.pipeline.entities import ResultType
from langbot.pkg.pipeline.preproc.preproc import PreProcessor
from langbot.pkg.provider.modelmgr.requester import RuntimeLLMModel, RuntimeProvider
from langbot.pkg.provider.session.sessionmgr import SessionManager
from tests.factories import empty_query, group_text_query, text_query


pytestmark = pytest.mark.asyncio
RUNNER_ID = 'plugin:langbot-team/LocalAgent/default'


class PluginRuntime:
    is_enable_plugin = True

    async def require_workspace_context(self, context):
        return context

    async def list_runners(self, bound_plugins):
        return [
            {
                'plugin_author': 'langbot-team',
                'plugin_name': 'LocalAgent',
                'runner_name': 'default',
                'manifest': {
                    'id': RUNNER_ID,
                    'name': 'default',
                    'label': {'en_US': 'Local Agent'},
                    'usages': ['agent'],
                    'config_schema': [
                        {'name': 'model', 'type': 'model-fallback-selector'},
                        {'name': 'prompt', 'type': 'prompt-editor', 'default': []},
                        {'name': 'knowledge-bases', 'type': 'knowledge-base-multi-selector'},
                    ],
                    'capabilities': {'tool_calling': True, 'multimodal_input': True, 'knowledge_retrieval': True},
                },
            }
        ]

    async def emit_event(self, event, bound_plugins):
        return EventContext.from_event(event)


@pytest.fixture
def stage():
    async def lookup(context, model_uuid):
        if model_uuid not in {'test-model-uuid', 'vision', 'text'}:
            raise ValueError('Unknown model')
        provider = ModelProvider(uuid='offline', workspace_uuid='test-workspace')
        model = LLMModel(uuid=model_uuid, workspace_uuid='test-workspace', provider_uuid='offline')
        return RuntimeLLMModel(context, model, RuntimeProvider(context, provider, token_mgr=None, requester=None))

    async def tools(context, bound_plugins, bound_mcp_servers, **kwargs):
        return [
            {'name': 'exec', 'source': 'builtin'},
            {'name': 'plugin_tool', 'source': 'plugin', 'source_id': 'test/plugin'},
            {'name': 'mcp_tool', 'source': 'mcp', 'source_id': 'test-mcp'},
        ]

    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        instance_config=SimpleNamespace(data={'concurrency': {'session': 1}}),
        plugin_connector=PluginRuntime(),
        model_mgr=SimpleNamespace(get_model_by_uuid=lookup),
        tool_mgr=SimpleNamespace(get_resolved_tool_catalog=tools),
    )
    app.sess_mgr = SessionManager(app)
    app.runner_registry = RunnerRegistry(app)
    return PreProcessor(app)


async def process(stage, query):
    query.adapter = None  # No platform transport is needed for the Runner handoff.
    result = await stage.process(query, 'PreProcessor')
    assert result.result_type == ResultType.CONTINUE
    assert result.new_query.user_message.role == 'user'
    return result.new_query


async def test_returned_plugin_prompt_edits_are_applied(stage):
    query = text_query('hello')
    config = query.pipeline_config['ai']['runner_config'][RUNNER_ID]
    config['knowledge-bases'] = ['kb-memory', 'kb-docs']
    config['prompt'] = [{'role': 'system', 'content': 'original'}]

    async def edit_prompts(event, bound_plugins):
        assert event.event_name == 'PromptPreProcessing'
        assert query.variables['_knowledge_base_uuids'] == ['kb-memory', 'kb-docs']
        query.variables['_knowledge_base_uuids'].remove('kb-memory')
        ctx = EventContext.model_validate(EventContext.from_event(event).model_dump())
        ctx.event.default_prompt = [Message(role='system', content='plugin system prompt')]
        ctx.event.prompt = [Message(role='assistant', content='plugin history')]
        return ctx

    stage.ap.plugin_connector.emit_event = edit_prompts
    prepared = await process(stage, query)
    assert [m.content for m in prepared.prompt.messages] == ['plugin system prompt']
    assert [m.content for m in prepared.messages] == ['plugin history']
    assert prepared.session.using_conversation.prompt.messages[0].content == 'original'
    assert prepared.variables['_host_configured_knowledge_base_uuids'] == ['kb-memory', 'kb-docs']
    policy = QueryEntryAdapter.config_to_agent_config(prepared, RUNNER_ID).resource_policy
    assert policy.allowed_kb_uuids == ['kb-docs']


async def test_private_follow_up_preserves_conversation_and_sender_variables(stage):
    first = await process(stage, text_query('hello', sender_id=67890))
    first.session.using_conversation.uuid = 'conv-123'
    follow_up = await process(stage, text_query('again', sender_id=67890))
    assert follow_up.user_message.content == [ContentElement.from_text('again')]
    expected = {
        'launcher_type': 'person',
        'launcher_id': 67890,
        'sender_id': 67890,
        'session_id': 'person_67890',
        'conversation_id': 'conv-123',
        'msg_create_time': 1609459200,
        'group_name': '',
        'sender_name': 'TestUser',
        'user_message_text': 'again',
    }
    assert {key: follow_up.variables[key] for key in expected} == expected
    assert QueryEntryAdapter.query_to_event(follow_up).conversation_id == 'conv-123'


async def test_group_turns_share_history_and_capacity_but_keep_their_senders(stage):
    first = group_text_query('hello', sender_id=12345)
    second = group_text_query('again', sender_id=67890)
    for query in (first, second):
        query.pipeline_config['ai']['runner']['group-context'] = 'group'
    previous = await process(stage, first)
    previous.session.using_conversation.messages.append(Message(role='assistant', content='prior reply'))
    # The controller holds this single slot while the stage prepares the turn.
    scheduled = stage.ap.sess_mgr.get_scheduling_session(second)
    async with scheduled._semaphore:
        current = await process(stage, second)
        assert current.session._semaphore.locked()
    assert not current.session._semaphore.locked()
    assert previous.session.sender_id == scheduled.sender_id == 12345
    assert current.session.sender_id == current.variables['sender_id'] == 67890
    assert current.session.bot_uuid == current.bot_uuid
    assert current.session.workspace_uuid == 'test-workspace'
    assert current.variables['group_name'] == 'TestGroup'
    assert current.variables['sender_name'] == 'TestUser'
    assert [m.content for m in current.messages] == ['prior reply']
    assert QueryEntryAdapter.query_to_event(current).actor.actor_id == '67890'


async def test_mismatched_cached_workspace_never_reaches_prompt_plugins(stage):
    query = group_text_query('hello')
    session = await stage.ap.sess_mgr.get_session(query)
    session.workspace_uuid = 'other-workspace'

    async def unexpected_prompt(event, bound_plugins):
        pytest.fail('A foreign session reached a plugin')

    stage.ap.plugin_connector.emit_event = unexpected_prompt
    with pytest.raises(ValueError, match='Execution scope mismatch'):
        await stage.process(query, 'PreProcessor')


async def test_empty_message_continues(stage):
    prepared = await process(stage, empty_query())
    assert prepared.user_message.content == []


@pytest.mark.parametrize(
    'model, text, image',
    [
        ('vision', 'look', {'base64': 'data:image/png;base64,AAAA'}),
        ('vision', 'look', {'url': 'https://cdn.example/image.png'}),
        ('text', 'describe', {'url': 'https://cdn.example/image.png'}),
        ('text', '', {'base64': 'data:image/png;base64,AAAA'}),
    ],
)
async def test_image_placeholder_points_to_runner_attachment(stage, model, text, image):
    query = text_query(text) if text else empty_query()
    query.message_chain.append(platform_message.Image(**image))
    query.pipeline_config['ai']['runner_config'][RUNNER_ID]['model']['primary'] = model
    prepared = await process(stage, query)
    assert prepared.use_llm_model_uuid == model
    assert prepared.variables['user_message_text'] == f'{text}[Image]'
    expected = [ContentElement.from_text(text)] if text else []
    expected.append(ContentElement.from_text('[attachment att-1: image]'))
    assert prepared.user_message.content == expected
    runner_input = QueryEntryAdapter.query_to_event(prepared).input
    assert runner_input.text == f'{text}[attachment att-1: image]'
    (attachment,) = runner_input.attachments
    assert attachment.ref == 'att-1'
    assert attachment.content is None
    if 'url' in image:
        assert attachment.url == image['url']
    else:
        assert attachment.mime_type == 'image/png'


async def test_runner_grants_only_available_models_in_fallback_order(stage):
    query = text_query('hello')
    query.pipeline_config['ai']['runner_config'][RUNNER_ID]['model'] = {
        'primary': 'test-model-uuid',
        'fallbacks': ['vision', 'missing', 'text'],
    }
    prepared = await process(stage, query)
    assert prepared.use_llm_model_uuid == 'test-model-uuid'
    policy = QueryEntryAdapter.config_to_agent_config(prepared, RUNNER_ID).resource_policy
    assert policy.allowed_model_uuids == ['test-model-uuid', 'vision', 'text']


async def test_history_projection_preserves_text_and_does_not_mutate_the_original(stage):
    first = await process(stage, text_query('hello'))
    text = ContentElement.from_text('question')
    image = ContentElement.from_image_base64('data:image/png;base64,AAAA')
    original = Message(role='user', content=[text, image])
    first.session.using_conversation.messages.append(original)

    follow_up = await process(stage, text_query('again'))
    assert follow_up.messages[0].content == [text]
    assert original.content == [text, image]


async def test_primary_grants_only_the_selected_implementation(stage):
    query = text_query('hello')
    config = query.pipeline_config['ai']['runner_config'][RUNNER_ID]
    config['enable-all-tools'] = False
    config['tools'] = ['plugin_tool']
    prepared = await process(stage, query)
    assert [tool.name for tool in prepared.use_funcs] == ['plugin_tool']
    policy = QueryEntryAdapter.config_to_agent_config(prepared, RUNNER_ID).resource_policy
    assert policy.allowed_tool_names == ['plugin_tool']
    assert policy.allowed_tool_sources == {'plugin_tool': {'source': 'plugin', 'source_id': 'test/plugin'}}


@pytest.mark.parametrize('combine_quote', [False, True])
async def test_preprocessor_accepts_slack_thread_quote_with_empty_origin(stage, combine_quote):
    from langbot.libs.slack_api.slackevent import SlackEvent
    from langbot.pkg.platform.adapters.slack.message_converter import SlackMessageConverter

    query = group_text_query('reply')
    query.pipeline_config['ai']['runner_config'][RUNNER_ID]['model']['primary'] = 'text'
    query.pipeline_config['trigger']['misc']['combine-quote-message'] = combine_quote
    query.message_chain = await SlackMessageConverter.target2yiri(
        SlackEvent(
            {
                'event': {
                    'type': 'message',
                    'channel_type': 'channel',
                    'channel': 'C-1',
                    'ts': '2.2',
                    'thread_ts': '1.1',
                    'text': 'reply',
                }
            }
        )
    )
    (quote,) = [part for part in query.message_chain if isinstance(part, platform_message.Quote)]
    assert not quote.origin
    prepared = await process(stage, query)
    assert prepared.user_message.content == [ContentElement.from_text('reply')]
    assert prepared.variables['user_message_text'] == 'reply'


@pytest.mark.parametrize(
    ('face_kwargs', 'expected'),
    [
        ({'face_id': 300, 'face_name': '胖三斤'}, '[表情]胖三斤'),
        # OneBot may send zero for an unknown rock-paper-scissors result.
        ({'face_type': 'rps', 'face_id': 0, 'face_name': '猜拳'}, '[表情]猜拳'),
    ],
)
async def test_face_component_is_visible_to_preprocessor_model_text(stage, face_kwargs, expected):
    query = text_query('hello')
    query.message_chain.append(platform_message.Face(**face_kwargs))
    prepared = await process(stage, query)
    assert prepared.user_message.content == [ContentElement.from_text('hello'), ContentElement.from_text(expected)]
