"""Behavioral guards for pipeline stages and runner-facing diagnostics."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import langbot_plugin.api.entities.builtin.provider.message as provider_message
from langbot_plugin.api.entities.builtin.provider import session as provider_session
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.pipeline import entities
from langbot.pkg.pipeline.longtext.strategies.image import Text2ImageStrategy
from langbot.pkg.pipeline.longtext.longtext import LongTextProcessStage
from langbot.pkg.pipeline.preproc.preproc import PreProcessor
from langbot.pkg.provider.modelmgr.errors import RequesterError
from tests.factories import FakeApp, text_query


def _preprocessor(**application_attrs):
    logger = Mock()
    logger.debug = Mock()
    logger.warning = Mock()
    return PreProcessor(SimpleNamespace(logger=logger, **application_attrs))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('host_model', 'multimodal', 'keep_image'),
    [(False, None, True), (False, False, False), (False, True, True), (True, False, False), (True, True, False)],
)
async def test_preprocessor_history_respects_runner_protocol(host_model, multimodal, keep_image):
    app = FakeApp()
    query = text_query('follow up')
    original = provider_message.Message(
        role='user', content=[provider_message.ContentElement.from_image_url('https://example.com/image.png')]
    )
    conversation = SimpleNamespace(uuid=None, prompt=Mock(), messages=[original])
    conversation.prompt.copy.return_value = SimpleNamespace(messages=[])
    app.sess_mgr.get_conversation = AsyncMock(return_value=conversation)
    app.sess_mgr.get_session = AsyncMock(
        return_value=provider_session.Session(
            launcher_type=provider_session.LauncherTypes.PERSON,
            launcher_id=12345,
            sender_id=12345,
            bot_uuid=query.bot_uuid,
        )
    )
    app.model_mgr.get_model_by_uuid = AsyncMock(
        return_value=SimpleNamespace(model_entity=SimpleNamespace(uuid='model'))
    )
    descriptor = None
    if multimodal is not None:
        descriptor = RunnerDescriptor(
            id='plugin:test/runner/default',
            source='plugin',
            label={'en_US': 'Runner'},
            plugin_author='test',
            plugin_name='runner',
            runner_name='default',
            usages=['agent'],
            config_schema=[{'name': 'model', 'type': 'model-fallback-selector'}] if host_model else [],
            capabilities={'multimodal_input': multimodal, 'tool_calling': False, 'knowledge_retrieval': False},
        )
    app.runner_registry = SimpleNamespace(get=AsyncMock(return_value=descriptor))
    app.plugin_connector.emit_event = AsyncMock(side_effect=lambda event, _: SimpleNamespace(event=event))

    result = await PreProcessor(app).process(query, 'PreProcessor')

    assert result.result_type == entities.ResultType.CONTINUE
    history = result.new_query.messages[0]
    if keep_image:
        assert history.content == original.content
    else:
        assert isinstance(history.content, str) and 'reattach' in history.content
    assert conversation.messages[0].content[0].type == 'image_url'


def test_preprocessor_strips_only_image_history_elements():
    preprocessor = _preprocessor()
    text = provider_message.ContentElement.from_text('hello')
    image = provider_message.ContentElement.from_image_url('https://example.com/image.png')
    first = provider_message.Message(role='user', content=[text, image])
    second = provider_message.Message(role='assistant', content='plain history')
    query = SimpleNamespace(messages=[first, second])

    preprocessor._strip_images_from_history(query)

    assert query.messages[0].content == [text]
    assert query.messages[1].content == 'plain history'


@pytest.mark.asyncio
async def test_preprocessor_fallback_models_skip_sentinels_and_invalid_models():
    model_mgr = SimpleNamespace(get_model_by_uuid=AsyncMock(side_effect=[None, ValueError('missing')]))
    preprocessor = _preprocessor(model_mgr=model_mgr)
    query = text_query('hello')

    assert await preprocessor._resolve_fallback_models(query, ['__none__', 'model-ok', 'model-missing', '']) == [
        'model-ok'
    ]
    assert model_mgr.get_model_by_uuid.await_count == 2


@pytest.mark.parametrize(
    ('application', 'expected'),
    [
        (SimpleNamespace(), False),
        (SimpleNamespace(persistence_mgr=SimpleNamespace(get_db_engine=lambda: None)), True),
    ],
)
def test_preprocessor_detects_declared_database_engine_without_calling_it(application, expected):
    assert _preprocessor(**vars(application))._has_declared_db_engine() is expected


@pytest.mark.asyncio
async def test_longtext_stage_rewrites_only_the_last_response_chain():
    policy = SimpleNamespace(process_long_text=AsyncMock(return_value='rewritten'))
    app = SimpleNamespace(
        logger=SimpleNamespace(debug=Mock()),
        message_policy_mgr=SimpleNamespace(for_query=AsyncMock(return_value=policy)),
    )
    stage = LongTextProcessStage(app)
    query = text_query('hello')
    query.resp_message_chain = ['first', 'last']

    result = await stage.process(query, 'LongTextProcessStage')

    assert result.result_type == entities.ResultType.CONTINUE
    assert result.new_query is query
    assert query.resp_message_chain == ['first', 'rewritten']
    policy.process_long_text.assert_awaited_once_with(query, 'last')


def test_text_to_image_line_split_advances_at_exact_width_and_preserves_tabs():
    strategy = Text2ImageStrategy(SimpleNamespace(logger=Mock()))

    class Font:
        @staticmethod
        def getlength(text):
            return len(text)

    assert strategy._split_text_lines('ab\tcd', 4, Font()) == ['ab  ', '  cd']


def test_requester_error_as_dict_is_complete_and_does_not_include_message_body():
    error = RequesterError(
        'provider body should stay out of diagnostics',
        code='quota_exceeded',
        status_code=429,
        retryable=True,
        retry_after=3.5,
        request_id='request-1',
        phase='stream',
    )

    assert error.as_dict() == {
        'code': 'quota_exceeded',
        'status_code': 429,
        'retryable': True,
        'retry_after': 3.5,
        'request_id': 'request-1',
        'phase': 'stream',
    }
    assert 'provider body should stay out of diagnostics' not in error.as_dict().values()
