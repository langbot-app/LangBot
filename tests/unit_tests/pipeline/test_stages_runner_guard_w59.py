"""Behavioral guards for pipeline stages and runner-facing diagnostics."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import langbot_plugin.api.entities.builtin.provider.message as provider_message
from langbot.pkg.pipeline import entities
from langbot.pkg.pipeline.longtext.strategies.image import Text2ImageStrategy
from langbot.pkg.pipeline.longtext.longtext import LongTextProcessStage
from langbot.pkg.pipeline.preproc.preproc import PreProcessor
from langbot.pkg.provider.modelmgr.errors import RequesterError
from tests.factories import text_query


def _preprocessor(**application_attrs):
    logger = Mock()
    logger.debug = Mock()
    logger.warning = Mock()
    return PreProcessor(SimpleNamespace(logger=logger, **application_attrs))


@pytest.mark.parametrize(
    ('descriptor', 'uses_host_models', 'model', 'expected'),
    [
        (None, False, None, True),
        (SimpleNamespace(capabilities=SimpleNamespace(multimodal_input=False)), False, None, False),
        (SimpleNamespace(capabilities=SimpleNamespace(multimodal_input=True)), False, None, True),
        (
            SimpleNamespace(capabilities=SimpleNamespace(multimodal_input=True)),
            True,
            SimpleNamespace(model_entity=SimpleNamespace(abilities=['func_call'])),
            False,
        ),
        (
            SimpleNamespace(capabilities=SimpleNamespace(multimodal_input=True)),
            True,
            SimpleNamespace(model_entity=SimpleNamespace(abilities=['vision'])),
            True,
        ),
    ],
)
def test_preprocessor_image_policy_combines_runner_and_model_capabilities(
    descriptor, uses_host_models, model, expected
):
    preprocessor = _preprocessor()

    assert preprocessor._should_keep_image_inputs(descriptor, uses_host_models, model) is expected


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

    assert await preprocessor._resolve_fallback_models(
        query, ['__none__', 'model-ok', 'model-missing', '']
    ) == ['model-ok']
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
