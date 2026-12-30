"""Follow Workspace search settings through the assistant's next model request."""

from collections import OrderedDict
from contextlib import asynccontextmanager
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from hypothesis import example, given, strategies as st
from langbot_plugin.api.entities.builtin.provider.message import Message
import pytest
import sqlalchemy as sa

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.application import ApplicationAPI, ApplicationAPIException, web_operations
from langbot.pkg.api.http.service.assistant import AssistantService
from langbot.pkg.cloud.model_catalog import LANGBOT_MODELS_PROVIDER_REQUESTER
from langbot.pkg.entity.persistence.assistant import AssistantConversation, AssistantTurn
from langbot.pkg.entity.persistence.metadata import WorkspaceMetadata
from langbot.pkg.entity.persistence.model import ModelProvider
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace, WorkspaceExecutionState
from langbot.pkg.workspace.service import WorkspaceService
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.daily.semantic.test_dialogs import OWNER
from tests.unit_tests.api.test_assistant_runs import call
from tests.unit_tests.api.test_web_operations import answers

pytestmark = pytest.mark.daily_semantic

PROVIDERS = st.sampled_from(['space', 'deepseek'])
QUERIES = st.text(alphabet=' A中📚é+', min_size=0, max_size=16).map(lambda text: 'Guide' + text)
ROUTES = {
    'space': 'https://space.example/v1/chat/completions',
    'deepseek': 'https://api.deepseek.com/v1/tools/search',
}


class _Search:
    """Keep an independent record of the provider, request and response order."""

    def __init__(self):
        self.calls = []
        self.status = 200

    def respond(self, request):
        provider = {url: name for name, url in ROUTES.items()}[str(request.url)]
        body = json.loads(request.content)
        if provider == 'space':
            body = json.loads(body['messages'][0]['content'])
        self.calls.append((provider, body['query'], body['count']))
        tag = f'{provider}-{len(self.calls)}'
        result = {'results': [{'title': tag, 'url': f'https://news.example/{tag}', 'summary': body['query']}]}
        if provider == 'space':
            result = {'choices': [{'message': {'content': json.dumps(result)}}]}
        return httpx.Response(self.status, json=result)


@asynccontextmanager
async def _workspace():
    tables = (
        Workspace,
        User,
        WorkspaceExecutionState,
        WorkspaceMetadata,
        ModelProvider,
        AssistantConversation,
        AssistantTurn,
    )
    async with storage(*tables) as db:
        workspace = OWNER.workspace_uuid
        await db.execute_async(
            sa.insert(Workspace).values(uuid=workspace, instance_uuid=OWNER.instance_uuid, name='Studio', slug='studio')
        )
        await db.execute_async(
            sa.insert(WorkspaceExecutionState).values(workspace_uuid=workspace, instance_uuid=OWNER.instance_uuid)
        )
        await db.execute_async(
            sa.insert(ModelProvider).values(
                uuid='gateway',
                workspace_uuid=workspace,
                name='Space',
                requester=LANGBOT_MODELS_PROVIDER_REQUESTER,
                base_url='https://space.example/v1',
                api_keys=['fixture-account'],
            )
        )
        model = SimpleNamespace(
            provider=SimpleNamespace(invoke_llm=AsyncMock()),
            model_entity=SimpleNamespace(name='fixture', abilities=['func_call'], extra_args={}),
        )
        ap = SimpleNamespace(
            instance_config=SimpleNamespace(data={'system': {'jwt': {'secret': 'local-search-test'}}}),
            persistence_mgr=db,
            logger=logging.getLogger(__name__),
            space_service=SimpleNamespace(get_recommended_assistant_model=AsyncMock(return_value={'uuid': 'fixture'})),
            model_mgr=SimpleNamespace(get_model_by_uuid=AsyncMock(return_value=model)),
        )
        ap.workspace_service = WorkspaceService(ap, instance_uuid=OWNER.instance_uuid)
        ap.application_api = ApplicationAPI(ap)
        remote = _Search()
        with pytest.MonkeyPatch.context() as patch:
            # The normal cache must live through all operations in one scenario, including probes.
            patch.setattr(web_operations, '_recent', {})
            patch.setattr(web_operations, '_searches', OrderedDict())
            answers(patch, web_operations, remote.respond)
            yield ap.application_api, AssistantService(ap), model.provider.invoke_llm, remote


async def _save(api, provider):
    search = {'provider': provider}
    if provider == 'deepseek':
        search['api_key'] = 'fixture-search'
    await api.execute('services.search.update', OWNER, {'services': {'search': search}})
    saved = await api.execute('services.search.get', OWNER, {})
    assert saved['services']['search']['provider'] == provider


async def _ask(assistant, invoke, query, count, switch=None):
    requests = []

    async def answer(**kwargs):
        requests.append(kwargs['messages'])
        if len(requests) == 1:
            if switch:
                await switch()
            return call('web_search', json.dumps({'query': query, 'count': count}))
        return Message(role='assistant', content='Done')

    invoke.side_effect = answer
    chat = await assistant.create(OWNER)
    result = await assistant.turn(OWNER, chat['uuid'], 0, text=query)
    assert result['status'] == 'ready', result['error']
    first, followup = requests
    tool = followup[-1]
    assert tool.role == 'tool' and tool.tool_call_id == 'call-1'
    saved = await assistant.get(OWNER, chat['uuid'])
    assert saved['messages'][-2]['content'] == tool.content
    return first[0].content, followup[0].content, json.loads(tool.content)


@pytest.mark.contract('semantic_search_switch')
@semantic_examples
@given(initial=PROVIDERS, query=QUERIES, count=st.integers(1, 10))
@example(initial='space', query='Guide 📚', count=1)
@example(initial='deepseek', query='Guide 中文', count=10)
async def test_mid_turn_provider_change_updates_both_the_result_and_the_next_search_notice(initial, query, count):
    target = 'deepseek' if initial == 'space' else 'space'
    async with _workspace() as (api, assistant, invoke, remote):
        await _save(api, initial)
        # A settings tab commits a change while the assistant waits for the first model response.
        first, later, body = await _ask(assistant, invoke, query, count, switch=lambda: _save(api, target))
        assert remote.calls == [(target, query, count)]
        assert body['results'][0]['title'] == f'{target}-1'
        notice = {'space': 'Web searches use Space', 'deepseek': 'Web searches use the configured DeepSeek'}
        assert notice[initial] in first
        assert notice[target] in later


@pytest.mark.contract('semantic_search_probe')
@semantic_examples
@given(provider=PROVIDERS, probes=st.lists(st.booleans(), min_size=1, max_size=4), warm=st.booleans())
@example(provider='space', probes=[False, True], warm=True)
@example(provider='deepseek', probes=[True, False], warm=False)
async def test_testing_the_saved_connection_neither_uses_nor_replaces_an_assistant_search(provider, probes, warm):
    async with _workspace() as (api, assistant, invoke, remote):
        await _save(api, provider)
        query = {'query': 'LangBot', 'count': 1}
        if warm:
            await api.execute('web.search', OWNER, query)
        for success in probes:
            remote.status = 200 if success else 503
            if success:
                assert await api.execute('services.search.test', OWNER, {}) == {'ok': True}
            else:
                with pytest.raises(ApplicationAPIException) as failed:
                    await api.execute('services.search.test', OWNER, {})
                assert failed.value.error.code == (
                    'web_search_unavailable' if provider == 'space' else 'web_search_provider_error'
                )
        remote.status = 200
        _, _, result = await _ask(assistant, invoke, 'LangBot', 1)
        assert result['results'][0]['title'] == f'{provider}-{1 if warm else len(probes) + 1}'
        assert await api.execute('web.search', OWNER, query) == result
        assert remote.calls == [(provider, 'LangBot', 1)] * (1 + len(probes))


@pytest.mark.contract('semantic_search_recovery')
@semantic_examples
@given(provider=PROVIDERS, query=QUERIES, status=st.sampled_from([429, 500, 502, 504]))
@example(provider='space', query='Guide', status=500)
@example(provider='deepseek', query='Guide', status=429)
async def test_an_http_error_with_a_partial_answer_is_not_published_or_cached(provider, query, status):
    async with _workspace() as (api, assistant, invoke, remote):
        await _save(api, provider)
        remote.status = status
        _, _, failed = await _ask(assistant, invoke, query, 1)
        expected = 'web_search_failed' if provider == 'space' else 'web_search_provider_error'
        assert failed.get('code') == expected and 'results' not in failed
        remote.status = 200
        _, _, success = await _ask(assistant, invoke, query, 1)
        assert success['results'][0]['title'] == f'{provider}-2'
        assert remote.calls == [(provider, query, 1)] * 2
