"""Search and follow indexed passages within a chat run's resolved knowledge grants."""

from __future__ import annotations

import asyncio
import logging

from pydantic import ValidationError

from ...api.application.execution import ReadKnowledgePassages
from ...pipeline.activity import activity_enabled, notify_activity
from ...rag.knowledge import vision
from ...telemetry import features


logger = logging.getLogger(__name__)


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{name} must be a non-empty string')
    return value.strip()


def _targets(parameters, allowed_kb_ids):
    allowed = dict.fromkeys(allowed_kb_ids)
    selected = []
    if 'kb_uuid' in parameters:
        selected.append(_text(parameters['kb_uuid'], 'kb_uuid'))
    if 'kb_uuids' in parameters:
        many = parameters['kb_uuids']
        if not isinstance(many, list) or (not many and not selected):
            raise ValueError('kb_uuids must be a non-empty list of knowledge base IDs')
        selected.extend(_text(item, 'kb_uuids item') for item in many)
    if not allowed or any(kb not in allowed for kb in selected):
        raise PermissionError('Knowledge base is not available in this run')
    return list(dict.fromkeys(selected)) if selected else list(allowed)


def _rank(hit):
    if isinstance(hit.get('distance'), (float, int)):
        return 0, hit['distance']
    if isinstance(hit.get('score'), (float, int)):
        return 1, -hit['score']
    return 2, 0


async def search(ap, execution, parameters, allowed_kb_ids, *, query=None):
    """Search selected bases in parallel, attributing each hit to its actual Host source."""
    if set(parameters) - {'action', 'kb_uuid', 'kb_uuids', 'query_text', 'top_k'}:
        raise ValueError('Search accepts query_text, kb_uuid or kb_uuids, and top_k')
    text = _text(parameters.get('query_text'), 'query_text')
    top_k = parameters.get('top_k', 5)
    if type(top_k) is not int or top_k <= 0:
        raise ValueError('top_k must be a positive integer')
    targets = _targets(parameters, allowed_kb_ids)
    settings = {'top_k': top_k, 'filters': {}}
    session = getattr(query, 'session', None)
    if session is not None:
        settings.update(
            session_name=f'{session.launcher_type.value}_{session.launcher_id}',
            bot_uuid=query.bot_uuid or '',
            sender_id=str(query.sender_id),
        )

    async def retrieve(kb_id):
        try:
            kb = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, kb_id)
            if kb is None:
                return [], 'Knowledge base not found'
            features.increment(ap, 'kb', 'retrievals', query=query)
            if activity_enabled(query, 'knowledge'):
                await notify_activity(
                    ap,
                    query,
                    'knowledge',
                    kb.get_name(),
                    source='plugin',
                    source_name=kb.get_knowledge_engine_plugin_id(),
                )
            entries = await kb.retrieve(execution, text, settings=dict(settings))
            hits = [entry.model_dump(mode='json') for entry in entries]
            for hit in hits:
                hit['metadata'] = {**(hit.get('metadata') or {}), 'knowledge_base_id': kb_id}
            return hits, None
        except Exception as exc:
            # Keep unrelated engines usable without exposing provider error text to the model.
            logger.warning('Knowledge base retrieval failed for %s (%s)', kb_id, type(exc).__name__)
            return [], 'Knowledge base retrieval failed'

    batches = await asyncio.gather(*(retrieve(kb) for kb in targets))
    results, failures = [], []
    for kb_id, (hits, error) in zip(targets, batches, strict=True):
        if error:
            failures.append({'kb_id': kb_id, 'error': error})
        results.extend(hits)
    results.sort(key=_rank)
    results = results[:top_k]
    if query is not None:
        for hit in results:
            vision.remember_hits(query, hit['metadata']['knowledge_base_id'], [hit])
    if failures:
        return {'results': results, 'failed_kbs': failures}
    return results or 'No relevant documents found.'


async def read_passages(ap, execution, parameters, allowed_kb_ids, *, query=None):
    """Read only published index rows, using the same selection contract as the Execution API."""
    kb_id = _text(parameters.get('kb_uuid'), 'kb_uuid')
    if kb_id not in allowed_kb_ids:
        raise PermissionError('Knowledge base is not available in this run')
    selection = {key: value for key, value in parameters.items() if key not in {'action', 'kb_uuid'}}
    if set(selection) - {'chunk_id', 'document_id', 'window', 'offset', 'limit', 'text_offset'}:
        raise ValueError('Read indexed passages from one knowledge base at a time')
    for key in ('chunk_id', 'document_id'):
        if key in selection:
            selection[key] = _text(selection[key], key)
    try:
        # The Host already owns the query. Only the selection is forwarded to the runtime.
        ReadKnowledgePassages(kb_id=kb_id, query_id=execution.query_uuid or '', **selection)
    except ValidationError as exc:
        raise ValueError(exc.errors(include_input=False)[0]['msg']) from exc
    kb = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, kb_id)
    if kb is None:
        raise ValueError('Knowledge base not found')
    page = await kb.read_passages(execution, **selection)
    vision.remember_page(query, kb_id, page)
    return page
