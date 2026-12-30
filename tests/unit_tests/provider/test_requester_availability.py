"""Requesters whose optional dependencies are missing must not be offered or persisted."""

from __future__ import annotations

import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from langbot.pkg.api.http.service.provider import ModelProviderService
from langbot.pkg.entity.errors import provider as provider_errors
from langbot.pkg.provider.modelmgr.modelmgr import ModelManager
from langbot.pkg.provider.modelmgr.requesters.chromaembed import ChromaEmbedding
from langbot.pkg.provider.modelmgr.requesters.seekdbembed import SeekDBEmbedding

WORKSPACE_UUID = 'workspace-a'


class _AvailableRequester:
    @classmethod
    def is_available(cls) -> bool:
        return True


class _UnavailableRequester:
    @classmethod
    def is_available(cls) -> bool:
        return False


def _component(name: str, support_type: list[str], *, litellm_provider: str | None = None):
    spec = {'support_type': support_type}
    if litellm_provider:
        spec['litellm_provider'] = litellm_provider
    return SimpleNamespace(
        metadata=SimpleNamespace(name=name),
        spec=spec,
        to_plain_dict=lambda: {'name': name},
    )


def _manager() -> ModelManager:
    manager = ModelManager(SimpleNamespace())
    manager.requester_components = [
        _component('openai-chat-completions', ['llm', 'text-embedding']),
        _component('litellm-route', ['llm'], litellm_provider='openai'),
        _component('seekdb-embedding', ['text-embedding']),
    ]
    manager.requester_dict = {
        'openai-chat-completions': _AvailableRequester,
        'seekdb-embedding': _UnavailableRequester,
    }
    return manager


def _missing(*modules: str):
    real_find_spec = importlib.util.find_spec

    def find_spec(name, *args, **kwargs):
        if name in modules:
            return None
        return real_find_spec(name, *args, **kwargs)

    return find_spec


def test_local_embedding_requesters_need_their_optional_modules(monkeypatch):
    monkeypatch.setattr(importlib.util, 'find_spec', _missing('pyseekdb', 'onnxruntime'))

    assert SeekDBEmbedding.is_available() is False
    assert ChromaEmbedding.is_available() is False


def test_requester_with_installed_modules_is_available(monkeypatch):
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name, *a, **k: object())

    assert SeekDBEmbedding.is_available() is True
    assert ChromaEmbedding.is_available() is True


def test_requester_list_hides_unavailable_requesters():
    manager = _manager()

    names = [item['name'] for item in manager.get_available_requesters_info('')]
    embedding_names = [item['name'] for item in manager.get_available_requesters_info('text-embedding')]

    assert names == ['openai-chat-completions', 'litellm-route']
    assert embedding_names == ['openai-chat-completions']
    assert manager.is_requester_available('seekdb-embedding') is False
    assert manager.is_requester_available('missing') is False


@pytest.mark.asyncio
async def test_existing_unavailable_provider_is_skipped_without_traceback():
    manager = _manager()
    manager.ap = SimpleNamespace(instance_config=SimpleNamespace(data={}))
    entity = SimpleNamespace(
        uuid='provider-1',
        workspace_uuid=WORKSPACE_UUID,
        requester='seekdb-embedding',
        base_url='',
        api_keys=[],
    )
    manager._coerce_provider = lambda provider, context: provider

    with pytest.raises(provider_errors.RequesterUnavailableError) as exc_info:
        await manager._build_provider(SimpleNamespace(workspace_uuid=WORKSPACE_UUID), entity)

    # Workspace loading catches RequesterNotFoundError and logs one warning line.
    assert isinstance(exc_info.value, provider_errors.RequesterNotFoundError)
    assert 'not available in this deployment' in str(exc_info.value)


def _service(manager: ModelManager) -> tuple[ModelProviderService, SimpleNamespace]:
    manager.load_provider = AsyncMock()
    manager.cache_provider = AsyncMock()
    ap = SimpleNamespace(
        model_mgr=manager,
        persistence_mgr=SimpleNamespace(execute_async=AsyncMock()),
    )
    return ModelProviderService(ap), ap


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('requester', 'message'),
    [
        ('seekdb-embedding', 'not available in this deployment'),
        ('seekdb', 'not available in this deployment'),
    ],
)
async def test_create_provider_rejects_unusable_requester_before_insert(requester, message):
    service, ap = _service(_manager())

    with pytest.raises(ValueError, match=message):
        await service.create_provider(
            WORKSPACE_UUID,
            {'name': 'Embeddings', 'requester': requester, 'base_url': '', 'api_keys': []},
        )

    ap.persistence_mgr.execute_async.assert_not_awaited()
    ap.model_mgr.load_provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_provider_rejects_switch_to_unavailable_requester():
    service, ap = _service(_manager())
    service._assert_provider_mutable = AsyncMock()
    service.get_provider = AsyncMock(
        return_value={
            'uuid': 'provider-1',
            'name': 'Embeddings',
            'requester': 'openai-chat-completions',
            'base_url': 'https://example.com/v1',
            'api_keys': ['key'],
        }
    )

    with pytest.raises(ValueError, match='not available in this deployment'):
        await service.update_provider(WORKSPACE_UUID, 'provider-1', {'requester': 'seekdb-embedding'})

    ap.persistence_mgr.execute_async.assert_not_awaited()
