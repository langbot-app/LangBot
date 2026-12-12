"""Storage selection for newly initialized knowledge bases."""

from __future__ import annotations

from typing import TYPE_CHECKING

from langbot.pkg.i18n import t

if TYPE_CHECKING:
    from langbot.pkg.core.app import Application

LANGRAG_PLUGIN_ID = 'langbot-team/LangRAG'


def retrieval_mode(ap: Application, plugin_id: str, creation: dict, retrieval: dict, *, initialize: bool = True) -> str:
    # Other engines own their storage contracts, even when they have no embedding setting.
    if plugin_id != LANGRAG_PLUGIN_ID:
        return 'legacy'
    model = creation.get('embedding_model_uuid')
    if model is None or (isinstance(model, str) and not model.strip()):
        return 'full_text'
    if not isinstance(model, str):
        raise ValueError('Invalid embedding_model_uuid')
    if initialize and not ap.vector_db_mgr.enabled:
        raise ValueError(t('Vector storage is disabled. Enable a vector database or leave the embedding model empty.'))
    return 'vector' if retrieval.get('search_type') == 'vector' else 'hybrid'


def effective_retrieval_settings(mode: str, settings: dict) -> dict:
    """Expose the same defaults to the editor and the running engine."""
    if mode == 'full_text':
        return {**settings, 'search_type': 'full_text'}
    if mode in ('vector', 'hybrid'):
        return {'search_type': mode, **settings}
    return settings
