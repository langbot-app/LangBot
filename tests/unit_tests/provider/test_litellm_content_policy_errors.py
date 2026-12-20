"""Provider content-review refusals map to a clear, non-retryable error (LANG-1129)."""

from __future__ import annotations

from unittest.mock import Mock

import litellm
import pytest

from langbot.pkg.i18n import language_scope
from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.requesters.litellmchat import LiteLLMRequester
from tests.unit_tests.provider.test_litellm_quota_errors import _serve, _stream_error

CONTENT_POLICY_MESSAGE = "The model provider's content review blocked this input."

# Body returned by the LangBot Models gateway when the upstream audit refuses an input.
AUDIT_BODY = {
    'error': {
        'message': 'The current input was flagged by the content audit. Please revise it and try again. '
        '(request id: 20261217153118550745128hMuRw0OY)',
        'type': 'content_policy_violation',
        'param': '',
        'code': None,
    }
}


@pytest.mark.asyncio
@pytest.mark.parametrize('leased_handler', [False, True])
async def test_gateway_content_audit_refusal_is_reported_as_content_policy(monkeypatch, leased_handler):
    monkeypatch.setenv('NO_PROXY', '127.0.0.1,localhost')
    if leased_handler:
        monkeypatch.setenv('EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER', 'true')
    runner, base_url = await _serve(400, AUDIT_BODY)
    try:
        error = await _stream_error(base_url, 'k')
    finally:
        await runner.cleanup()

    assert error.code == 'content_policy'
    assert error.status_code == 400
    assert not error.retryable
    assert CONTENT_POLICY_MESSAGE in str(error)
    assert 'Invalid request parameters' not in str(error)
    # Upstream diagnostics are classified, never shown verbatim.
    assert 'request id' not in str(error)


def test_content_policy_message_follows_workspace_language():
    adapter = LiteLLMRequester(Mock(), {})
    exc = litellm.BadRequestError(message='flagged by the content audit', llm_provider='openai', model='m')
    with language_scope('zh_Hans'):
        with pytest.raises(RequesterError) as caught:
            adapter._handle_litellm_error(exc)
    assert caught.value.code == 'content_policy'
    assert '内容审核拦截' in str(caught.value)


def test_litellm_content_policy_exception_is_recognized():
    adapter = LiteLLMRequester(Mock(), {})
    exc = litellm.ContentPolicyViolationError(message='refused', llm_provider='openai', model='m')
    with pytest.raises(RequesterError) as caught:
        adapter._handle_litellm_error(exc)
    assert caught.value.code == 'content_policy'


def test_plain_bad_request_and_outages_are_not_content_policy():
    adapter = LiteLLMRequester(Mock(), {})
    with pytest.raises(RequesterError) as caught:
        adapter._handle_litellm_error(
            litellm.BadRequestError(message='messages: field required', llm_provider='openai', model='m')
        )
    assert caught.value.code == 'bad_request'

    # Free-text matches never turn a server outage into a non-retryable refusal.
    outage = litellm.InternalServerError(message='content filter service down', llm_provider='openai', model='m')
    with pytest.raises(RequesterError) as caught:
        adapter._handle_litellm_error(outage)
    assert caught.value.code == 'internal_error'
    assert caught.value.retryable
