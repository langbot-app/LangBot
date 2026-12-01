"""Provider rotation, error disclosure and LiteLLM response regressions."""

import asyncio
import json
import os
import traceback
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langbot_plugin.api.entities.builtin.provider.message import Message

from langbot.pkg.entity.persistence import model as entities
from langbot.pkg.provider.modelmgr.errors import RequesterError
from langbot.pkg.provider.modelmgr.request_policy import CallState, RequestPolicy, current_call
from langbot.pkg.provider.modelmgr.requester import STREAM_USAGE_QUERY_VARIABLE
from langbot.pkg.workspace.errors import WorkspaceInvariantError
from tests.unit_tests.provider.conftest import TEST_EXECUTION_CONTEXT, _make_mock_result
from tests.unit_tests.provider.test_model_runtime_reload import _binding, _context

# LiteLLM may fetch model prices on its first import. Use its bundled catalog.
with patch.dict(os.environ, {'LITELLM_LOCAL_MODEL_COST_MAP': 'True'}):
    import litellm

    from langbot.pkg.provider.modelmgr.requesters import litellmchat
    from tests.unit_tests.provider.test_litellmchat import MockRuntimeModel

SENSITIVE = 'synthetic-private-marker'


def _provider(context, key, uuid='shared'):
    return entities.ModelProvider(
        workspace_uuid=context.workspace_uuid, uuid=uuid, requester='fake-requester', api_keys=[key]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(('kind', 'entity'), [('asr', entities.ASRModel), ('tts', entities.TTSModel)])
async def test_audio_reload_rotates_only_target_provider(fake_requester_registry, kind, entity):
    mgr = fake_requester_registry
    await mgr.initialize()
    mgr.ap.workspace_service.get_execution_binding = AsyncMock(side_effect=lambda ws, **kw: _binding(ws))
    models = []
    for ws, provider_id, key in [('a', 'shared', 'old'), ('a', 'other', 'other-key'), ('b', 'shared', 'b-key')]:
        context = _context(ws)
        provider = await mgr.load_provider(context, _provider(context, key, provider_id))
        await mgr.cache_provider(context, provider)
        row = entity(workspace_uuid=ws, uuid=provider_id, provider_uuid=provider_id)
        model = await getattr(mgr, f'load_{kind}_model_with_provider')(context, row, provider)
        await getattr(mgr, f'cache_{kind}_model')(context, model)
        models.append(model)

    context = _context('a')
    old_close = AsyncMock()
    models[0].provider.requester.aclose = old_close
    saved = _make_mock_result(first_item=_provider(context, 'new'))
    mgr.ap.persistence_mgr.execute_async = AsyncMock(return_value=saved)
    await mgr.reload_provider(context, 'shared')

    assert (await getattr(mgr, f'get_{kind}_model_by_uuid')(context, 'shared')).provider is (
        await mgr.get_provider_by_uuid(context, 'shared')
    )
    assert [m.provider.token_mgr.get_token() for m in models] == ['new', 'other-key', 'b-key']
    old_close.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_reload_fenced_during_build_cannot_rebind_a_new_generation(fake_requester_registry, monkeypatch):
    mgr = fake_requester_registry
    await mgr.initialize()
    old = _context('a')
    binding = _binding(old.workspace_uuid, 2)
    new = mgr._context_from_binding(binding)
    mgr.ap.workspace_service.get_execution_binding = AsyncMock(return_value=_binding(old.workspace_uuid))
    mgr.ap.persistence_mgr.execute_async = AsyncMock(return_value=_make_mock_result(first_item=_provider(old, 'old')))
    build = mgr._build_provider
    discarded_close = AsyncMock()

    async def build_during_placement_change(context, entity):
        stale = await build(context, entity)
        stale.requester.aclose = discarded_close
        mgr.ap.workspace_service.get_execution_binding.return_value = binding
        live = await build(new, _provider(new, 'new'))
        await mgr.cache_provider(new, live)
        model = entities.LLMModel(workspace_uuid=new.workspace_uuid, uuid='chat', provider_uuid='shared')
        await mgr.cache_llm_model(new, await mgr.load_llm_model_with_provider(new, model, live))
        return stale

    monkeypatch.setattr(mgr, '_build_provider', build_during_placement_change)
    with pytest.raises(WorkspaceInvariantError):
        await mgr.reload_provider(old, 'shared')
    assert (await mgr.get_model_by_uuid(new, 'chat')).provider.token_mgr.get_token() == 'new'
    discarded_close.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize('cloud', [False, True])
async def test_model_load_logs_keep_identity_and_omit_raw_diagnostics(fake_requester_registry, monkeypatch, cloud):
    mgr = fake_requester_registry
    context = TEST_EXECUTION_CONTEXT
    good = _provider(context, 'good')
    bad = _provider(context, 'bad', 'broken-provider')
    row = entities.LLMModel(workspace_uuid=context.workspace_uuid, uuid='broken-model', provider_uuid=good.uuid)

    async def execute(query):
        table = query.column_descriptions[0]['entity']
        return _make_mock_result({entities.ModelProvider: [good, bad], entities.LLMModel: [row]}.get(table, []))

    build = type(mgr)._build_provider

    async def build_provider(self, context, entity):
        if entity.uuid == bad.uuid:
            raise ValueError(SENSITIVE)
        return await build(self, context, entity)

    monkeypatch.setattr(type(mgr), '_build_provider', build_provider)
    monkeypatch.setattr(type(mgr), '_build_llm_model', Mock(side_effect=ValueError(SENSITIVE)))
    mgr.ap.persistence_mgr.execute_async = execute
    if cloud:
        mgr.ap.persistence_mgr.mode = SimpleNamespace(value='cloud_runtime')
        mgr.ap.persistence_mgr.tenant_uow = lambda ws: nullcontext()
        mgr.ap.workspace_service.list_active_execution_bindings = AsyncMock(return_value=[context])
    await mgr.initialize()
    logged = str(mgr.ap.logger.error.call_args_list)
    assert bad.uuid in logged and row.uuid in logged and 'ValueError' in logged
    assert SENSITIVE not in logged


@pytest.mark.asyncio
async def test_close_lazy_load_and_space_sync_diagnostics(fake_requester_registry):
    mgr = fake_requester_registry
    context = TEST_EXECUTION_CONTEXT
    mgr.ap.instance_config.data['space']['disable_models_service'] = False
    mgr.sync_new_models_from_space = AsyncMock(side_effect=ValueError(SENSITIVE))
    await mgr.initialize()
    provider = await mgr.load_provider(context, _provider(context, 'unused'))
    provider.requester.aclose = AsyncMock(side_effect=ValueError(SENSITIVE))
    await mgr.cache_provider(context, provider)
    await mgr.remove_provider(context, 'shared')
    mgr.ap.persistence_mgr.execute_async = AsyncMock(side_effect=ValueError(SENSITIVE))
    with pytest.raises(ValueError, match='absent not found'):
        await mgr.get_model_by_uuid(context, 'absent')
    logged = str(mgr.ap.logger.warning.call_args_list)
    assert 'shared' in logged and 'absent' in logged and 'Space' in logged
    assert SENSITIVE not in logged


@pytest.fixture
def adapter():
    return litellmchat.LiteLLMRequester(Mock(), {'base_url': 'https://provider.invalid/v1'})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('method', 'failure', 'diagnostic'),
    [
        ('scan', 'status', '418'),
        ('scan', 'timeout', 'timeout'),
        ('scan', 'connection', 'ConnectError'),
        ('rerank', 'status', '418'),
        ('rerank', 'connection', 'Connection failed'),
    ],
)
async def test_direct_http_errors_are_safe_to_render(adapter, monkeypatch, method, failure, diagnostic):
    def handle(request):
        assert request.headers['authorization'] == f'Bearer {SENSITIVE}'
        if failure == 'status':
            return httpx.Response(418, text=SENSITIVE)
        if failure == 'timeout':
            raise httpx.ReadTimeout(SENSITIVE, request=request)
        raise httpx.ConnectError(SENSITIVE, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kwargs: client)
    adapter.requester_cfg['base_url'] += f'?fixture={SENSITIVE}'
    with pytest.raises(RequesterError) as caught:
        if method == 'scan':
            await adapter.scan_models(SENSITIVE)
        else:
            await adapter.invoke_rerank(MockRuntimeModel(api_key=SENSITIVE), 'query', ['document'])
    assert diagnostic in str(caught.value)
    assert SENSITIVE not in ''.join(traceback.format_exception(caught.value))
    assert client.is_closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('error_type', 'status', 'code', 'retryable'),
    [('insufficient_user_quota', 403, 'quota_exceeded', False), ({}, 503, 'internal_error', True)],
)
async def test_gateway_error_classification_survives_malformed_json(
    adapter, monkeypatch, error_type, status, code, retryable
):
    error = litellm.APIError(status_code=status, message=SENSITIVE, llm_provider='openai', model='m')
    error.body = {'error': {'type': error_type}}
    monkeypatch.setattr(litellmchat, 'acompletion', AsyncMock(side_effect=error))
    with pytest.raises(RequesterError) as caught:
        await adapter.invoke_llm(None, MockRuntimeModel(), [])
    assert (caught.value.code, caught.value.status_code, caught.value.retryable) == (code, status, retryable)
    assert SENSITIVE not in ''.join(traceback.format_exception(caught.value))


def test_mapped_sdk_error_preserves_retry_metadata_without_printing_upstream(adapter):
    error = litellm.RateLimitError(SENSITIVE, llm_provider='openai', model='m')
    with pytest.raises(RequesterError) as caught:
        adapter._handle_litellm_error(error)
    assert caught.value.code == 'rate_limit' and caught.value.retryable
    assert SENSITIVE not in ''.join(traceback.format_exception(caught.value))


@pytest.mark.asyncio
@pytest.mark.parametrize('as_object', [False, True])
async def test_nonstream_tool_arguments_round_trip(adapter, monkeypatch, as_object):
    value = {'city': '杭州', 'flags': [False, None]}
    wire = json.dumps(value, ensure_ascii=False, indent=2)
    function = {'name': 'lookup', 'arguments': value if as_object else wire}
    call = {'id': 'provider-call', 'type': 'function', 'function': function}
    message = Mock(model_dump=Mock(return_value={'tool_calls': [call]}))
    response = SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)
    monkeypatch.setattr(litellmchat, 'acompletion', AsyncMock(return_value=response))
    result, usage = await adapter.invoke_llm(None, MockRuntimeModel(), [])
    (parsed,) = result.tool_calls
    assert parsed.id == 'provider-call' and parsed.function.name == 'lookup'
    assert json.loads(parsed.function.arguments) == value
    if not as_object:
        assert parsed.function.arguments == wire
    assert usage is None


def test_reasoning_replay_preserves_source_message(adapter):
    message = Message(
        role='assistant',
        content='<think>reason</think>answer',
        provider_specific_fields={'reasoning_content': 'reason', 'signature': 'signed', 'finish_reason': 'stop'},
    )
    original = message.model_dump()
    (replayed,) = adapter._convert_messages([message], reasoning_family='deepseek')
    assert replayed == {
        'role': 'assistant',
        'content': 'answer',
        'reasoning_content': 'reason',
        'provider_specific_fields': {'signature': 'signed'},
    }
    assert message.model_dump() == original


def test_interleaved_stream_calls_keep_arguments_and_signatures(adapter):
    state = {}
    signature = {'thought_signature': 'signature-a'}
    initial = [
        {
            'index': 0,
            'id': 'a',
            'function': {'name': 'first', 'arguments': '{"ok":'},
            'provider_specific_fields': signature,
        },
        {'index': 1, 'function': {'name': 'second', 'arguments': {'ok': False}}},
    ]
    first, second = adapter._normalize_stream_tool_calls(initial, state)
    assert second['id'] == 'call_1' and json.loads(second['function']['arguments']) == {'ok': False}
    continuation = {'index': 0, 'function': {'arguments': 'true}', 'provider_specific_fields': None}}
    (part,) = adapter._normalize_stream_tool_calls([continuation], state)
    assert part['id'] == first['id'] == 'a'
    assert json.loads(first['function']['arguments'] + part['function']['arguments']) == {'ok': True}
    assert part['provider_specific_fields'] == signature
    continuation['provider_specific_fields'] = None
    assert adapter._normalize_stream_tool_calls([continuation], state)[0]['provider_specific_fields'] == signature


@pytest.mark.asyncio
async def test_stream_null_final_delta_preserves_finish_and_late_usage(adapter, monkeypatch):
    usage = Mock(model_dump=Mock(return_value={'prompt_tokens': 4, 'completion_tokens': '3'}))

    async def chunks():
        yield SimpleNamespace(choices=[SimpleNamespace(delta={'content': 'answer'})])
        yield SimpleNamespace(choices=[SimpleNamespace(delta=None, finish_reason='length')])
        yield SimpleNamespace(choices=[], usage=usage)

    monkeypatch.setattr(litellmchat, 'acompletion', AsyncMock(return_value=chunks()))
    query = SimpleNamespace(variables=None)
    state = CallState(RequestPolicy())
    token = current_call.set(state)
    try:
        body, final = [chunk async for chunk in adapter.invoke_llm_stream(query, MockRuntimeModel(), [])]
    finally:
        current_call.reset(token)
    assert body.content == 'answer' and not body.is_final
    assert final.is_final and final.provider_specific_fields['finish_reason'] == 'length'
    assert (
        state.usage
        == query.variables[STREAM_USAGE_QUERY_VARIABLE]
        == {
            'prompt_tokens': 4,
            'completion_tokens': 3,
            'total_tokens': 7,
        }
    )
    usage.model_dump.assert_called_once_with()
    query.variables[STREAM_USAGE_QUERY_VARIABLE]['total_tokens'] = 0
    assert state.usage['total_tokens'] == 7


@pytest.mark.parametrize('invalid', [True, -5, float('inf')])
def test_malformed_usage_cannot_reduce_token_totals_or_fail_the_request(adapter, invalid):
    assert adapter._normalize_usage({'prompt_tokens': invalid, 'completion_tokens': 8, 'total_tokens': invalid}) == {
        'prompt_tokens': 0,
        'completion_tokens': 8,
        'total_tokens': 8,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_stream_failure_after_content_releases_response(adapter, monkeypatch, cancel):
    failure = asyncio.CancelledError() if cancel else RequesterError('deadline', code='timeout', phase='stream_idle')

    class Response:
        aclose = AsyncMock()

        async def __aiter__(self):
            yield SimpleNamespace(choices=[SimpleNamespace(delta={'content': 'partial'})])
            raise failure

    response = Response()
    monkeypatch.setattr(litellmchat, 'acompletion', AsyncMock(return_value=response))
    stream = adapter.invoke_llm_stream(None, MockRuntimeModel(), [])
    assert (await anext(stream)).content == 'partial'
    with pytest.raises(type(failure)) as caught:
        await anext(stream)
    assert caught.value is failure
    response.aclose.assert_awaited_once_with()
