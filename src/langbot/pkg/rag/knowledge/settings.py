"""Select storage once, when the knowledge engine is initialized."""

from __future__ import annotations

from langbot.pkg.i18n import t


LANGRAG_PLUGIN_ID = 'langbot-team/LangRAG'


def wants_full_text(plugin_id: str, creation: dict) -> bool:
    if plugin_id != LANGRAG_PLUGIN_ID:
        return False
    model = creation.get('embedding_model_uuid')
    return model is None or (isinstance(model, str) and not model.strip())


def require_full_text_support(schema: dict | list | None) -> None:
    """Older LangRAG versions always embed on ingestion, even for keyword queries."""
    fields = schema.get('schema') if isinstance(schema, dict) else schema
    if not isinstance(fields, list) or not any(
        isinstance(item, dict) and item.get('name') == 'embedding_model_uuid' and item.get('required') is False
        for item in fields
    ):
        raise ValueError(t('Cannot confirm text-only support. Check the installed LangRAG plugin and retry.'))


def retrieval_mode(ap, plugin_id: str, creation: dict) -> str:
    """Only LangRAG opts into Host full-text storage. Other engines own their schema."""
    if plugin_id != LANGRAG_PLUGIN_ID:
        return 'legacy'
    if wants_full_text(plugin_id, creation):
        if getattr(ap.persistence_mgr, 'knowledge_full_text_available', True) is False:
            raise ValueError(t('Full-text knowledge bases require SQLite with FTS5 support.'))
        return 'full_text'
    if not isinstance(creation.get('embedding_model_uuid'), str):
        raise ValueError('Invalid embedding_model_uuid')
    if not ap.vector_db_mgr.enabled:
        raise ValueError(t('Vector storage is disabled. Enable a vector database or leave the embedding model empty.'))
    # Existing "vector" bases have no SQL copy. Never hydrate or rebuild their
    # vectors from an empty text store. Only new dual-index bases use "hybrid".
    return 'vector' if getattr(ap.persistence_mgr, 'knowledge_full_text_available', True) is False else 'hybrid'


def effective_retrieval_settings(mode: str, settings: dict) -> dict:
    if mode == 'full_text':
        return {**settings, 'search_type': 'full_text'}
    if mode == 'hybrid':
        return {'search_type': 'hybrid', **settings}
    return settings
