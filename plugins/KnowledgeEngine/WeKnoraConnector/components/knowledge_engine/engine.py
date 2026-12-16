import asyncio
import json
from urllib.parse import quote

import httpx
from components.shared_state import AmbiguousMutationError, ConfigStore, serialized
from langbot_plugin.api.definition.components.knowledge_engine import KnowledgeEngine, KnowledgeEngineCapability
from langbot_plugin.api.entities.builtin.provider.message import ContentElement
from langbot_plugin.api.entities.builtin.rag import (
    DocumentStatus, IngestionContext, IngestionResult, RetrievalContext, RetrievalResponse, RetrievalResultEntry,
)


_KEYWORD_QUERY_BUG = 'Unsupported query shape'


def _normalize_base_url(value):
    url = httpx.URL(value.strip())
    if url.scheme not in ('http', 'https') or not url.host or url.query or url.fragment or url.userinfo:
        raise ValueError('Expected an HTTP(S) WeKnora API base URL without credentials, query or fragment')
    path = url.path.rstrip('/')
    return str(url.copy_with(path=path if path.endswith('/api/v1') else path + '/api/v1'))


def _target(config):
    base = _normalize_base_url(config.get('api_base_url', 'http://localhost:8080/api/v1'))
    kb = config.get('knowledge_base_id', '').strip()
    if not kb or not config.get('api_key') or kb in ('.', '..') or '/' in kb:
        raise ValueError('A WeKnora API key and knowledge base ID are required')
    return base, f'{base}/knowledge-bases/{quote(kb, safe="")}', {'X-API-Key': config['api_key']}


def _response(response):
    response.raise_for_status()
    body = response.json()
    if body.get('success') is not True:
        raise ValueError('WeKnora did not confirm success')
    return body.get('data')


class WeKnoraConnector(ConfigStore, KnowledgeEngine):
    @classmethod
    def get_capabilities(cls):
        return [KnowledgeEngineCapability.DOC_INGESTION, KnowledgeEngineCapability.DOC_PARSING]

    @serialized
    async def on_knowledge_base_create(self, kb_id: str, config: dict) -> None:
        _, target, headers = _target(config)
        try:
            async with self.http_client() as client:
                data = _response(await client.get(target, headers=headers, timeout=15))
            if not isinstance(data, dict) or data.get('id') != config['knowledge_base_id'].strip():
                raise ValueError('WeKnora returned a different knowledge base')
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError(f'Cannot validate WeKnora knowledge base; check URL, API key and KB ID: {exc}') from exc
        await self._save_config(kb_id, config)

    @serialized(allow_fenced=True)
    async def on_knowledge_base_delete(self, kb_id: str) -> None:
        for key in await self.plugin.get_plugin_storage_keys():
            if key.startswith('ke.document.v1.') and json.loads(await self.plugin.get_plugin_storage(key))['kb_id'] == kb_id:
                await self.plugin.delete_plugin_storage(key)
        await self._save_config(kb_id, None)
        await self._state.clear_fence(self.plugin, kb_id)

    async def retrieve(self, context: RetrievalContext) -> RetrievalResponse:
        _, target, headers = _target(context.creation_settings)
        settings = context.retrieval_settings
        params = {key: settings[key] for key in ('keyword_threshold', 'vector_threshold', 'disable_vector_match',
                  'disable_keywords_match') if key in settings}
        if params.get('disable_keywords_match') and params.get('disable_vector_match'):
            raise ValueError('At least one search mode must be enabled')
        params.update(query_text=context.query, match_count=max(1, min(30, int(settings.get('match_count', 5)))))
        async with self.http_client() as client:
            response = await client.post(target + '/hybrid-search', json=params, headers=headers, timeout=30)
            if (response.status_code >= 500 and not params.get('disable_keywords_match')
                    and not params.get('disable_vector_match') and _KEYWORD_QUERY_BUG in response.text):
                # WeKnora <= 0.9.1 on ParadeDB fails the whole hybrid search when its keyword
                # query hits "Unsupported query shape". Retry vector-only; keep the original
                # error when that finds nothing, so keyword-only knowledge bases still fail loudly.
                fallback = await client.post(target + '/hybrid-search', headers=headers, timeout=30,
                                             json={**params, 'disable_keywords_match': True})
                if fallback.status_code == 200 and _response(fallback):
                    response = fallback
            hits = _response(response)
        results = []
        for hit in hits or []:
            score = hit.get('score')
            results.append(RetrievalResultEntry(
                id=hit['id'], content=[ContentElement.from_text(hit['content'])], score=score, distance=1-(score or 0),
                metadata={**{key: hit.get(key) for key in ('knowledge_id', 'knowledge_title', 'knowledge_filename', 'chunk_index')},
                          'document_id': hit['knowledge_id'], 'source': hit.get('knowledge_title') or hit.get('knowledge_filename')},
            ))
        return RetrievalResponse(results=results, total_found=len(results))

    @serialized
    async def ingest(self, context: IngestionContext) -> IngestionResult:
        kb_id = context.knowledge_base_id
        _, target, headers = _target(context.creation_settings)
        file = context.file_object
        doc_id = file.metadata.document_id
        if await self._load_document(kb_id, doc_id) is not None:
            raise RuntimeError('Existing upload intent; reconcile before retry')
        content = await self.plugin.get_knowledge_file_stream(file.storage_path)
        await self._save_config(kb_id, context.creation_settings)
        record = {'target': target, 'upstream_id': '', 'status': 'pending'}
        await self._save_document(kb_id, doc_id, record)

        async def upload():
            async with self.http_client() as client:
                data = _response(await client.post(target + '/knowledge/file', headers=headers,
                    files={'file': (file.metadata.filename, content)}, data={'fileName': file.metadata.filename}, timeout=60))
            if not isinstance(data, dict) or not isinstance(data.get('id'), str) or not data['id']:
                raise AmbiguousMutationError('WeKnora upload omitted the document ID; reconcile before retry')
            await self._save_document(kb_id, doc_id, {**record, 'upstream_id': data['id'], 'status': 'created'})
            return IngestionResult(document_id=data['id'], status=DocumentStatus.PROCESSING,
                                   metadata={'parse_status': data.get('parse_status')})

        return await self._state.dispatched(self.plugin, kb_id, upload, 'WeKnora upload outcome unknown')

    @serialized
    async def delete_document(self, kb_id: str, document_id: str) -> bool:
        mapping = await self._load_document(kb_id, document_id)
        if not mapping or mapping['status'] != 'created' or not mapping['upstream_id']:
            return False
        base, target, headers = _target(await self._load_config(kb_id))
        if mapping['target'] != target:
            raise RuntimeError('WeKnora target changed; reconcile before deletion')
        url = f"{base}/knowledge/{quote(mapping['upstream_id'], safe='')}"

        async def delete():
            async with self.http_client() as client:
                _response(await client.delete(url, headers=headers))
                for _ in range(20):
                    try:
                        response = await client.get(url, headers=headers)
                        if response.status_code != 404:
                            _response(response)
                    except (httpx.HTTPError, ValueError) as exc:
                        raise AmbiguousMutationError('Cannot confirm WeKnora document removal') from exc
                    if response.status_code == 404:
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise AmbiguousMutationError('WeKnora has not confirmed document removal')
            await self._save_document(kb_id, mapping['host_document_id'], {**mapping, 'status': 'deleted'})
            return True

        return await self._state.dispatched(self.plugin, kb_id, delete, 'WeKnora delete outcome unknown')
