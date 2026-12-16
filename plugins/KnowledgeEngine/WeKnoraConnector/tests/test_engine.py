from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from components.knowledge_engine.engine import WeKnoraConnector, _normalize_base_url
from components.shared_state import AmbiguousMutationError, FencedKnowledgeBaseError
from langbot_plugin.api.entities.builtin.rag import RetrievalContext

CONFIG = {'api_base_url': 'https://weknora.test', 'api_key': 'fixture', 'knowledge_base_id': 'kb-1'}


@pytest.fixture
def fixture():
    engine = WeKnoraConnector()
    storage, requests, responses = {}, [], []
    engine.plugin = SimpleNamespace(
        get_plugin_storage_keys=AsyncMock(side_effect=lambda: list(storage)),
        set_plugin_storage=AsyncMock(side_effect=storage.__setitem__),
        delete_plugin_storage=AsyncMock(side_effect=storage.__delitem__),
        get_plugin_storage=AsyncMock(side_effect=storage.__getitem__),
        get_knowledge_file_stream=AsyncMock(return_value=b'hello'),
    )

    def respond(request):
        requests.append(request)
        assert request.headers['X-API-Key'] == 'fixture'
        status, data = responses.pop(0)
        return httpx.Response(status, json={'success': status == 200, 'data': data})

    @asynccontextmanager
    async def client():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as session:
            yield session

    engine.http_client = client
    context = SimpleNamespace(creation_settings=CONFIG, knowledge_base_id='host',
        file_object=SimpleNamespace(storage_path='file', metadata=SimpleNamespace(document_id='local', filename='a.txt')))
    return engine, requests, responses, context


@pytest.mark.parametrize('url', ['https://EXAMPLE.test:443/proxy/', 'https://example.test/proxy/api/v1/'])
def test_normalize(url):
    assert _normalize_base_url(url) == 'https://example.test/proxy/api/v1'


@pytest.mark.asyncio
async def test_validate(fixture):
    engine, requests, responses, _ = fixture
    responses.append((404, None))
    with pytest.raises(ValueError, match='Cannot validate.*404'):
        await engine.on_knowledge_base_create('host', CONFIG)
    assert await engine._load_config('host') is None
    assert requests[0].url.path == '/api/v1/knowledge-bases/kb-1'


@pytest.mark.asyncio
async def test_retrieve(fixture):
    import json
    engine, requests, responses, _ = fixture
    responses.append((200, [{'id': 'chunk', 'knowledge_id': 'up', 'knowledge_filename': 'a.txt',
                             'content': 'marker', 'score': 0.75, 'chunk_index': 0}]))
    result = await engine.retrieve(RetrievalContext(query='hello', creation_settings=CONFIG, retrieval_settings={'match_count': 40}))
    assert json.loads(requests[0].content) == {'query_text': 'hello', 'match_count': 30}
    hit, = result.results
    assert hit.content[0].text == 'marker' and hit.score == .75 and hit.distance == .25
    assert hit.metadata['document_id'] == 'up' and hit.metadata['source'] == 'a.txt' and hit.metadata['chunk_index'] == 0


@pytest.mark.asyncio
async def test_ingest_delete(fixture):
    engine, requests, responses, context = fixture
    responses.append((200, {'id': 'up', 'parse_status': 'pending'}))
    result = await engine.ingest(context)
    assert result.document_id == 'up' and result.metadata == {'parse_status': 'pending'}
    assert b'name="fileName"' in requests[0].content and b'hello' in requests[0].content
    assert not await engine.delete_document('other', 'up')
    assert not await engine.delete_document('host', 'foreign')
    responses.extend([(200, {}), (404, None)])
    assert await engine.delete_document('host', 'up')
    assert [request.method for request in requests] == ['POST', 'DELETE', 'GET']
    assert not await engine.delete_document('host', 'local')


@pytest.mark.asyncio
async def test_fence_and_local_cleanup(fixture):
    engine, requests, responses, context = fixture
    responses.append((200, {}))
    with pytest.raises(AmbiguousMutationError):
        await engine.ingest(context)
    with pytest.raises(FencedKnowledgeBaseError):
        await engine.ingest(context)
    await engine.on_knowledge_base_delete('host')
    assert await engine._load_document('host', 'local') is None
    assert len(requests) == 1
