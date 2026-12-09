"""Embedding retry budgets must survive LiteLLM's SDK client setup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
from openai import AsyncOpenAI
from openai._base_client import get_platform
import pytest

from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.requesters import litellmchat
from tests.unit_tests.provider.test_litellmchat import MockRuntimeEmbeddingModel


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'config,model_args,call_args,retries,num_retries',
    [
        ({}, {}, {}, 0, 0),
        ({'num_retries': 3}, {}, {}, 3, 3),
        ({'max_retries': 2}, {}, {}, 2, 0),
        ({'num_retries': 3}, {'num_retries': 1}, {'num_retries': 0}, 0, 0),
        ({'max_retries': 4}, {'max_retries': 2}, {'max_retries': 0, 'num_retries': 0}, 0, 0),
        ({}, {}, {'max_retries': 2, 'num_retries': 1}, 2, 1),
    ],
)
async def test_embedding_forwards_retry_budget(monkeypatch, config, model_args, call_args, retries, num_retries):
    adapter = litellmchat.LiteLLMRequester(Mock(), {'base_url': 'https://example.test/v1', **config})
    model = MockRuntimeEmbeddingModel()
    model.model_entity.extra_args = model_args
    sdk = SimpleNamespace(max_retries=retries, embeddings=object(), post=object())
    factory = Mock(return_value=sdk)
    monkeypatch.setattr(litellmchat.OpenAIChatCompletion, 'get_openai_client', factory)
    response = SimpleNamespace(data=[{'embedding': [0.1, 0.2]}], usage={'prompt_tokens': 2, 'total_tokens': 2})
    embedding = AsyncMock(return_value=response)
    monkeypatch.setattr(litellmchat, 'aembedding', embedding)

    vectors, usage = await adapter.invoke_embedding(model, ['hello'], call_args)

    assert vectors == [[0.1, 0.2]]
    assert usage['prompt_tokens'] == 2
    assert factory.call_args.kwargs['max_retries'] == retries
    assert factory.call_args.kwargs['api_key'] == 'test-key'
    assert factory.call_args.kwargs['api_base'] == 'https://example.test/v1'
    args = embedding.call_args.kwargs
    assert args['num_retries'] == num_retries
    if 'max_retries' in call_args:
        assert args['max_retries'] == call_args['max_retries']
    assert args['input'] == ['hello']
    # The real LiteLLM adapter assigns its default (2) even for explicit zero.
    args['client'].max_retries = 2
    assert sdk.max_retries == retries
    assert args['client'].embeddings is sdk.embeddings
    assert args['client'].post is sdk.post


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['ollama_chat', 'cohere'])
async def test_other_embedding_providers_keep_native_client(monkeypatch, provider):
    adapter = litellmchat.LiteLLMRequester(Mock(), {'custom_llm_provider': provider})
    model = MockRuntimeEmbeddingModel('embed-model')
    client = object()
    embedding = AsyncMock(return_value=SimpleNamespace(data=[], usage=None))
    monkeypatch.setattr(litellmchat, 'aembedding', embedding)
    factory = Mock(side_effect=AssertionError('Other providers must keep their own transport'))
    monkeypatch.setattr(litellmchat.OpenAIChatCompletion, 'get_openai_client', factory)

    await adapter.invoke_embedding(model, ['hello'], {'client': client, 'max_retries': 0, 'num_retries': 0})

    args = embedding.call_args.kwargs
    assert args['client'] is client
    assert args['model'] == f'{"ollama" if provider == "ollama_chat" else provider}/embed-model'
    assert args['max_retries'] == args['num_retries'] == 0


@pytest.mark.asyncio
async def test_azure_embedding_override_keeps_native_client(monkeypatch):
    adapter = litellmchat.LiteLLMRequester(Mock(), {'custom_llm_provider': 'openai'})
    embedding = AsyncMock(return_value=SimpleNamespace(data=[], usage=None))
    monkeypatch.setattr(litellmchat, 'aembedding', embedding)
    client = object()

    await adapter.invoke_embedding(MockRuntimeEmbeddingModel(), ['hello'], extra_args={'azure': True, 'client': client})

    assert embedding.await_args.kwargs['azure'] is True
    assert embedding.await_args.kwargs['client'] is client


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [200, 429, 503])
@pytest.mark.parametrize('encoding_format', [None, 'float'])
async def test_real_litellm_embedding_adapter_preserves_zero_sdk_retries(monkeypatch, status, encoding_format):
    attempts = []

    async def handle(request):
        attempts.append(request)
        return httpx.Response(
            status,
            json=(
                {'object': 'list', 'data': [{'index': 0, 'object': 'embedding', 'embedding': [0.1]}], 'model': 'embed'}
                if status == 200
                else {'error': {'message': 'injected failure', 'type': 'server_error'}}
            ),
        )

    # Bypass only LiteLLM's executor dispatch (which needs sandbox-forbidden
    # event-loop sockets). Run its real embedding adapter and real OpenAI SDK.
    async def embedding(**args):
        # Prewarm only SDK platform detection; leave retry and HTTP code real.
        args['client']._client._platform = get_platform()
        return await litellmchat.OpenAIChatCompletion().embedding(
            model='embed',
            input=args['input'],
            timeout=1,
            logging_obj=Mock(model_call_details={}, litellm_params={}),
            model_response=litellmchat.litellm.EmbeddingResponse(),
            optional_params={'encoding_format': encoding_format} if encoding_format else {},
            api_key=args['api_key'],
            client=args['client'],
            aembedding=True,
            max_retries=args['max_retries'],
        )

    monkeypatch.setattr(litellmchat, 'aembedding', embedding)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
        async with AsyncOpenAI(api_key='test', http_client=http_client, max_retries=5) as sdk:
            # SDK platform detection otherwise dispatches to a thread, whose
            # event-loop wakeup is blocked in this sandbox.
            sdk._platform = get_platform()
            adapter = litellmchat.LiteLLMRequester(Mock(), {'custom_llm_provider': 'openai'})
            model = MockRuntimeEmbeddingModel()
            args = {'client': sdk, 'max_retries': 0, 'num_retries': 0}
            if status == 200:
                vectors, _ = await adapter.invoke_embedding(model, ['hello'], args)
                assert vectors == [[0.1]]
            else:
                with pytest.raises(RequesterError):
                    await adapter.invoke_embedding(model, ['hello'], args)
            assert sdk.max_retries == 5
    assert len(attempts) == 1
