"""Observe saved model and provider changes through real Workflow Execution API calls."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.provider.message import Message
import pytest

from langbot.pkg.api.application import workflow_operations
from langbot.pkg.api.application.capabilities import CapabilityError
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.model import EmbeddingModelsService, RerankModelsService
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_provider_lifecycle import LocalRequester, _catalog, local_provider

pytestmark = pytest.mark.daily_semantic
CTX = ExecutionContext('local', 'shop', 1)
names = st.text(alphabet='abc123模型', min_size=1, max_size=8)


class RecordingRequester(LocalRequester):
    def record(self, model, payload):
        assert self not in self.ap.closed
        self.ap.calls.append((self.requester_cfg['base_url'], model.model_entity.name, payload))

    async def invoke_llm(self, model, messages, extra_args, **kwargs):
        self.record(model, (messages[0].content, extra_args))
        return Message(role='assistant', content='ok'), {'prompt_tokens': 3, 'completion_tokens': 2}

    async def invoke_embedding(self, model, input_text, **kwargs):
        self.record(model, input_text)
        return [[float(i)] for i in range(len(input_text))]

    async def invoke_rerank(self, model, query, documents, extra_args):
        self.record(model, (query, documents, extra_args))
        return [{'index': i, 'relevance_score': i} for i in range(len(documents))]


@asynccontextmanager
async def _workflow(*, path=None):
    async with _catalog({}, path=path) as ap:
        ap.calls = []
        ap.monitoring_service = SimpleNamespace(record_llm_call=AsyncMock(), record_embedding_call=AsyncMock())
        ap.model_mgr.requester_dict['local'] = RecordingRequester
        for provider in ('primary', 'backup'):
            await ap.model_mgr.reload_provider(CTX, provider)
        runtime = SimpleNamespace(execution_context=CTX, workflow_uuid='orders', run_id='run-1')
        workflow_operations.bind(ap, runtime)
        yield ap, runtime.api
        ap.logger.exception.assert_not_called()


async def _chat(ap, provider, name):
    return await ap.llm_model_service.create_llm_model(
        CTX, {'name': name, 'provider_uuid': provider}, auto_set_to_default_pipeline=False
    )


async def _ask(invoke, key, text):
    return await invoke(
        'invoke_llm',
        {'llm_model_uuid': key, 'messages': [{'role': 'user', 'content': text}], 'extra_args': {'temperature': 0}},
        {},
    )


@pytest.mark.contract('semantic_model_move')
@semantic_examples
@given(original=local_provider, edits=st.lists(names, min_size=1, max_size=3), prompt=names)
@example(original='primary', edits=['draft', 'final'], prompt='订单')
@example(original='backup', edits=['new'], prompt='a')
async def test_workflow_dispatch_and_usage_follow_only_a_committed_model_move(original, edits, prompt):
    target = 'backup' if original == 'primary' else 'primary'
    async with _workflow() as (ap, invoke):
        service = ap.llm_model_service
        key = await _chat(ap, original, 'old')

        async def check(provider, name, stored):
            row = await service.get_llm_model(CTX, key)
            assert (row['provider_uuid'], row['name']) == (provider, name)
            result = await _ask(invoke, key, prompt)
            assert result['message']['content'] == 'ok'
            assert ap.calls == [(f'https://{provider}.invalid', name, (prompt, {**stored, 'temperature': 0}))]
            ap.calls.clear()
            monitor = ap.monitoring_service.record_llm_call
            monitor.assert_awaited_once()
            receipt = monitor.await_args.kwargs
            assert (receipt['pipeline_id'], receipt['details']['workflow_run']) == ('orders', 'run-1')
            assert (receipt['model_name'], receipt['input_tokens'], receipt['output_tokens']) == (name, 3, 2)
            monitor.reset_mock()

        async def move(abort):
            async with ap.persistence_mgr.tenant_uow('shop'):
                for i, name in enumerate(edits):
                    await service.update_llm_model(
                        CTX, key, {'name': name, 'provider_uuid': target, 'extra_args': {'temperature': 1, 'seed': i}}
                    )
                if abort:
                    raise RuntimeError('cancel import')

        with pytest.raises(RuntimeError, match='cancel import'):
            await move(True)
        await check(original, 'old', {})
        await move(False)
        await check(target, edits[-1], {'seed': len(edits) - 1})


@pytest.mark.contract('semantic_model_retrieval')
@semantic_examples
@given(
    embedding=local_provider, rerank=local_provider, edited=local_provider, docs=st.lists(names, min_size=2, max_size=6)
)
@example(embedding='primary', rerank='backup', edited='backup', docs=['x', 'y'])
@example(embedding='backup', rerank='backup', edited='backup', docs=['a', 'b', 'a'])
async def test_endpoint_edit_reaches_attached_embedding_and_rerank_before_and_after_reload(
    embedding, rerank, edited, docs
):
    async with _workflow() as (ap, invoke):
        embed = await EmbeddingModelsService(ap).create_embedding_model(
            CTX, {'name': 'vector', 'provider_uuid': embedding}
        )
        rank = await RerankModelsService(ap).create_rerank_model(
            CTX, {'name': 'rank', 'provider_uuid': rerank, 'extra_args': {'profile': 'orders'}}
        )
        endpoints = {p: f'https://{p}.invalid' for p in ('primary', 'backup')}

        async def check():
            vectors = await invoke('invoke_embedding', {'embedding_model_uuid': embed, 'texts': docs}, {})
            assert vectors['vectors'] == [[i] for i in range(len(docs))]
            results = await invoke(
                'invoke_rerank', {'rerank_model_uuid': rank, 'query': docs[0], 'documents': docs, 'top_k': 1}, {}
            )
            assert [item['index'] for item in results['results']] == [len(docs) - 1]
            assert ap.calls == [
                (endpoints[embedding], 'vector', docs),
                (endpoints[rerank], 'rank', (docs[0], docs, {'profile': 'orders'})),
            ]
            ap.calls.clear()

        await check()
        endpoints[edited] = 'https://updated.invalid'
        await ap.provider_service.update_provider(CTX, edited, {'base_url': endpoints[edited]})
        await check()
        await ap.model_mgr.load_models_from_db()
        await check()


@pytest.mark.contract('semantic_model_retirement')
@semantic_examples
@given(provider=local_provider, name=names, prompt=names)
@example(provider='primary', name='gpt', prompt='hello')
async def test_reusing_a_display_name_does_not_resurrect_a_rolled_back_or_retired_workflow_target(
    provider, name, prompt
):
    other = 'backup' if provider == 'primary' else 'primary'
    async with _workflow() as (ap, invoke):
        with pytest.raises(RuntimeError, match='cancel import'):
            async with ap.persistence_mgr.tenant_uow('shop'):
                draft = await _chat(ap, provider, name)
                raise RuntimeError('cancel import')
        saved = await _chat(ap, provider, name)
        replacement = await _chat(ap, other, name)
        await ap.provider_service.delete_provider(CTX, provider, cascade=True)
        assert (await invoke('get_llm_models', {}, {}))['llm_models'] == [replacement]
        for missing in (draft, saved):
            with pytest.raises(CapabilityError, match='not found'):
                await _ask(invoke, missing, prompt)
        await _ask(invoke, replacement, prompt)
        assert ap.calls == [(f'https://{other}.invalid', name, (prompt, {'temperature': 0}))]
