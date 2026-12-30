from __future__ import annotations

import asyncio
import contextlib
import traceback
from collections import OrderedDict
from copy import copy
from functools import wraps
from typing import TYPE_CHECKING, TypeVar
from weakref import WeakValueDictionary

import sqlalchemy

from ...api.http.context import (
    ExecutionContext,
    PrincipalContext,
    PrincipalType,
    RequestContext,
)
from ...api.http.service.tenant import TenantContext, require_workspace_uuid
from ...core import app
from ...core.task_boundary import create_detached_task
from ...discover import engine
from ...entity.errors import provider as provider_errors
from ...entity.persistence import model as persistence_model
from ...workspace.entities import WorkspaceExecutionBinding
from ...workspace.errors import WorkspaceError, WorkspaceInvariantError, WorkspaceNotFoundError
from . import requester, token


_CacheKey = tuple[str, str, int, str]
if TYPE_CHECKING:
    _RuntimeModel = (
        requester.RuntimeLLMModel
        | requester.RuntimeEmbeddingModel
        | requester.RuntimeRerankModel
        | requester.RuntimeASRModel
        | requester.RuntimeTTSModel
    )
    _ModelChanges = dict[tuple[str, _CacheKey], _RuntimeModel | None]
_UNCACHED = object()

# Every attribute that makes up the swappable runtime cache state.
_RUNTIME_STATE_ATTRS = (
    'provider_dict',
    'llm_model_dict',
    'embedding_model_dict',
    'rerank_model_dict',
    'asr_model_dict',
    'tts_model_dict',
    '_scope_generations',
    '_provider_keys_by_scope',
    '_llm_keys_by_scope',
    '_embedding_keys_by_scope',
    '_rerank_keys_by_scope',
    '_asr_keys_by_scope',
    '_tts_keys_by_scope',
)
_MODEL_CACHE_ATTRS = ('llm_model_dict', 'embedding_model_dict', 'rerank_model_dict', 'asr_model_dict', 'tts_model_dict')
_ModelEntity = TypeVar(
    '_ModelEntity',
    persistence_model.LLMModel,
    persistence_model.EmbeddingModel,
    persistence_model.RerankModel,
)


def _requester_class_available(requester_cls: type) -> bool:
    """Requester classes that don't declare ``is_available`` are always usable."""
    is_available = getattr(requester_cls, 'is_available', None)
    return True if is_available is None else bool(is_available())


def _transaction_catalog(method):
    """Route catalog reads and writes to the creating transaction's private view."""

    @wraps(method)
    async def dispatch(self, context, *args, **kwargs):
        catalog = self
        if self._model_changes:
            self._publish_model_changes()
        if self._creation_views:
            session = self.ap.persistence_mgr.current_session()
            if session in self._creation_views:
                catalog = self._creation_views[session]
            elif session is None:
                await self._drain_committed_views(require_workspace_uuid(context))
        return await method(catalog, context, *args, **kwargs)

    return dispatch


class ModelManager:
    """Workspace-scoped runtime provider and model cache."""

    ap: app.Application

    provider_dict: dict[_CacheKey, requester.RuntimeProvider]
    llm_model_dict: dict[_CacheKey, requester.RuntimeLLMModel]
    embedding_model_dict: dict[_CacheKey, requester.RuntimeEmbeddingModel]
    rerank_model_dict: dict[_CacheKey, requester.RuntimeRerankModel]
    asr_model_dict: dict[_CacheKey, requester.RuntimeASRModel]
    tts_model_dict: dict[_CacheKey, requester.RuntimeTTSModel]

    requester_components: list[engine.Component]
    requester_dict: dict[str, type[requester.ProviderAPIRequester]]

    def __init__(self, ap: app.Application):
        self.ap = ap
        self.provider_dict = {}
        self.llm_model_dict = {}
        self.embedding_model_dict = {}
        self.rerank_model_dict = {}
        self.asr_model_dict = {}
        self.tts_model_dict = {}
        self.requester_components = []
        self.requester_dict = {}
        self._scope_generations: dict[tuple[str, str], int] = {}
        self._provider_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        self._llm_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        self._embedding_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        self._rerank_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        self._asr_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        self._tts_keys_by_scope: dict[tuple[str, str], set[_CacheKey]] = {}
        # Cache keys written or removed while a full reload is staging a new
        # cache; they are invalidated after the swap and lazily reloaded.
        self._reload_dirty: set[tuple[str, _CacheKey]] | None = None
        self._reload_lock = asyncio.Lock()
        self._workspace_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._workspace_dirty: dict[tuple[str, str], set[tuple[str, _CacheKey]]] = {}
        # Runtime providers a staging reload may adopt instead of rebuilding.
        self._reusable_providers: dict[_CacheKey, requester.RuntimeProvider] = {}

        self._model_changes: dict[object, tuple[asyncio.Future[None], _ModelChanges]] = {}
        self._creation_views: dict[object, ModelManager] = {}
        self._creation_tasks: dict[asyncio.Task[None], tuple[asyncio.Future[None], str]] = {}
        self._loaded_workspaces: OrderedDict[tuple[str, str], int] = OrderedDict()
        self.evictions_total = 0
        self.lazy_loads_total = 0

    @property
    def _cloud_runtime(self) -> bool:
        persistence = getattr(self.ap, 'persistence_mgr', None)
        return getattr(getattr(persistence, 'mode', None), 'value', None) == 'cloud_runtime'

    @property
    def loaded_workspaces(self) -> int:
        return len(self._loaded_workspaces) if self._cloud_runtime else len(self._scope_generations)

    def _record_workspace(self, context: ExecutionContext) -> list[requester.RuntimeProvider]:
        scope = (context.instance_uuid, context.workspace_uuid)
        config = self.ap.instance_config.data.get('system', {}).get('model_cache', {})
        limit = max(1, int(config.get('max_workspaces', 1000)))
        self._loaded_workspaces[scope] = context.placement_generation
        retired = []
        while len(self._loaded_workspaces) > limit:
            oldest, _ = self._loaded_workspaces.popitem(last=False)
            retired.extend(self._drop_scope(oldest))
            self.evictions_total += 1
        return retired

    async def ensure_workspace_loaded(self, context: TenantContext) -> ExecutionContext:
        """Fence every access, coalescing cold reads inside the caller's tenant boundary."""
        resolved = await self.resolve_execution_context(context)
        if not self._cloud_runtime:
            return resolved

        scope = (resolved.instance_uuid, resolved.workspace_uuid)
        if self._loaded_workspaces.get(scope) != resolved.placement_generation:
            async with self._workspace_locks.setdefault(resolved.workspace_uuid, asyncio.Lock()):
                # Closing the previous LRU victim may yield to another Workspace.
                while self._loaded_workspaces.get(scope) != resolved.placement_generation:
                    # Shared runtime objects must never retain the first caller's principal.
                    await self._stage_workspace(self._system_context(resolved))
                    self.lazy_loads_total += 1
        self._loaded_workspaces.move_to_end(scope)
        return resolved

    @staticmethod
    def _system_context(context: ExecutionContext) -> ExecutionContext:
        return ExecutionContext(
            instance_uuid=context.instance_uuid,
            workspace_uuid=context.workspace_uuid,
            placement_generation=context.placement_generation,
            trigger_principal=PrincipalContext(principal_type=PrincipalType.SYSTEM),
        )

    def _cache_name(self, cache: dict) -> str:
        for name in ('provider_dict', *_MODEL_CACHE_ATTRS):
            if cache is getattr(self, name):
                return name
        raise ValueError('Unknown model runtime cache')

    def _mark_reload_dirty(self, cache: dict, key: _CacheKey) -> None:
        if self._reload_dirty is not None:
            self._reload_dirty.add((self._cache_name(cache), key))
        dirty = self._workspace_dirty.get(key[:2])
        if dirty is not None:
            dirty.add((self._cache_name(cache), key))

    def _cache_index(self, cache: dict) -> dict[tuple[str, str], set[_CacheKey]]:
        if cache is self.provider_dict:
            return self._provider_keys_by_scope
        if cache is self.llm_model_dict:
            return self._llm_keys_by_scope
        if cache is self.embedding_model_dict:
            return self._embedding_keys_by_scope
        if cache is self.rerank_model_dict:
            return self._rerank_keys_by_scope
        if cache is self.asr_model_dict:
            return self._asr_keys_by_scope
        if cache is self.tts_model_dict:
            return self._tts_keys_by_scope
        raise ValueError('Unknown model runtime cache')

    def _cache_set(self, cache: dict, key: _CacheKey, value: object) -> None:
        self._mark_reload_dirty(cache, key)
        cache[key] = value
        self._cache_index(cache).setdefault(key[:2], set()).add(key)

    def _cache_pop(self, cache: dict, key: _CacheKey) -> object | None:
        self._mark_reload_dirty(cache, key)
        removed = cache.pop(key, None)
        scope = key[:2]
        index = self._cache_index(cache)
        keys = index.get(scope)
        if keys is not None:
            keys.discard(key)
            if not keys:
                index.pop(scope, None)
        if not any(
            scope in candidate
            for candidate in (
                self._provider_keys_by_scope,
                self._llm_keys_by_scope,
                self._embedding_keys_by_scope,
                self._rerank_keys_by_scope,
                self._asr_keys_by_scope,
                self._tts_keys_by_scope,
            )
        ):
            self._scope_generations.pop(scope, None)
        return removed

    def _observe_execution_context(
        self,
        context: ExecutionContext,
    ) -> tuple[requester.RuntimeProvider, ...]:
        """Prune superseded runtime objects when a Workspace generation advances."""

        scope = (context.instance_uuid, context.workspace_uuid)
        previous_generation = self._scope_generations.get(scope)
        if previous_generation is not None and context.placement_generation < previous_generation:
            raise WorkspaceInvariantError('Model runtime placement generation rolled back')
        if previous_generation == context.placement_generation:
            return ()
        retired = self._drop_scope(scope) if previous_generation is not None else []
        self._scope_generations[scope] = context.placement_generation
        return tuple(retired)

    def _drop_scope(self, scope: tuple[str, str], *, keep_position: bool = False) -> list[requester.RuntimeProvider]:
        retired = []
        for name in ('provider_dict', *_MODEL_CACHE_ATTRS):
            cache = getattr(self, name)
            for key in self._cache_index(cache).pop(scope, ()):
                removed = cache.pop(key, None)
                if name == 'provider_dict' and removed is not None:
                    retired.append(removed)
        self._scope_generations.pop(scope, None)
        if not keep_position:
            self._loaded_workspaces.pop(scope, None)
        return retired

    async def _close_runtime_providers(
        self,
        providers: tuple[requester.RuntimeProvider, ...] | list[requester.RuntimeProvider],
    ) -> None:
        """Close each retired requester once without blocking other cleanup."""

        seen: set[int] = set()
        for provider in providers:
            provider_id = id(provider)
            if provider_id in seen:
                continue
            seen.add(provider_id)
            try:
                await provider.requester.aclose()
            except Exception as exc:
                self.ap.logger.warning(
                    f'Failed to close model requester for provider {provider.provider_entity.uuid} ({type(exc).__name__})'
                )

    async def _observe_and_close_execution_context(
        self,
        context: ExecutionContext,
        *,
        retain_empty: bool = True,
    ) -> None:
        await self._close_runtime_providers(self._observe_execution_context(context))
        if not retain_empty:
            scope = (context.instance_uuid, context.workspace_uuid)
            if not any(
                scope in candidate
                for candidate in (
                    self._provider_keys_by_scope,
                    self._llm_keys_by_scope,
                    self._embedding_keys_by_scope,
                    self._rerank_keys_by_scope,
                    self._asr_keys_by_scope,
                    self._tts_keys_by_scope,
                )
            ):
                self._scope_generations.pop(scope, None)

    async def _drain_committed_views(self, workspace_uuid: str | None = None) -> None:
        # A caller can read immediately after leaving its UoW. Join publication,
        # but never wait for an open transaction or a different workspace.
        for task, (gate, workspace) in tuple(self._creation_tasks.items()):
            if gate.done() and (workspace_uuid is None or workspace == workspace_uuid):
                if not task.cancelled() and task is not asyncio.current_task():
                    await asyncio.shield(task)

    async def shutdown(self) -> None:
        """Release every requester owned by the model runtime cache."""

        # A transaction that is still open must not refill a closed manager.
        self._model_changes.clear()
        self._creation_views.clear()
        await self._drain_committed_views()
        self._loaded_workspaces.clear()
        providers = list(self.provider_dict.values())
        self.provider_dict = {}
        self.llm_model_dict = {}
        self.embedding_model_dict = {}
        self.rerank_model_dict = {}
        self.asr_model_dict = {}
        self.tts_model_dict = {}
        self._scope_generations = {}
        self._provider_keys_by_scope = {}
        self._llm_keys_by_scope = {}
        self._embedding_keys_by_scope = {}
        self._rerank_keys_by_scope = {}
        self._asr_keys_by_scope = {}
        self._tts_keys_by_scope = {}
        await self._close_runtime_providers(providers)

    @staticmethod
    def _get_litellm_provider_from_manifest(component: engine.Component | None) -> str | None:
        if component is None:
            return None

        spec = getattr(component, 'spec', None) or {}
        litellm_provider = None

        if isinstance(spec, dict):
            litellm_provider = spec.get('litellm_provider')
        else:
            getter = getattr(spec, 'get', None)
            if callable(getter):
                try:
                    litellm_provider = getter('litellm_provider')
                except Exception:
                    litellm_provider = None

        if isinstance(litellm_provider, str) and litellm_provider:
            return litellm_provider
        return None

    @staticmethod
    def _context_from_binding(
        binding: WorkspaceExecutionBinding,
        *,
        trigger_principal: PrincipalContext | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            instance_uuid=binding.instance_uuid,
            workspace_uuid=binding.workspace_uuid,
            placement_generation=binding.placement_generation,
            trigger_principal=trigger_principal,
        )

    @staticmethod
    def _cache_key(context: ExecutionContext, resource_uuid: str) -> _CacheKey:
        return (
            context.instance_uuid,
            context.workspace_uuid,
            context.placement_generation,
            resource_uuid,
        )

    @staticmethod
    def _ensure_same_scope(
        expected: ExecutionContext,
        actual: ExecutionContext,
        *,
        resource: str,
    ) -> None:
        if (
            actual.instance_uuid != expected.instance_uuid
            or actual.workspace_uuid != expected.workspace_uuid
            or actual.placement_generation != expected.placement_generation
        ):
            raise WorkspaceInvariantError(f'{resource} runtime belongs to another Workspace execution scope')

    @staticmethod
    def _ensure_entity_workspace(entity: object, context: ExecutionContext, *, resource: str) -> None:
        workspace_uuid = getattr(entity, 'workspace_uuid', None)
        if workspace_uuid != context.workspace_uuid:
            raise WorkspaceInvariantError(f'{resource} belongs to another Workspace')

    async def resolve_execution_context(self, context: TenantContext) -> ExecutionContext:
        """Resolve and fence-check an explicit tenant context for runtime access."""

        workspace_uuid = require_workspace_uuid(context)
        expected_generation = None
        supplied_instance_uuid = None
        trigger_principal = None

        if isinstance(context, (RequestContext, ExecutionContext)):
            expected_generation = context.placement_generation
            supplied_instance_uuid = context.instance_uuid
            trigger_principal = context.principal if isinstance(context, RequestContext) else context.trigger_principal

        binding = await self.ap.workspace_service.get_execution_binding(
            workspace_uuid,
            expected_generation=expected_generation,
        )
        if supplied_instance_uuid is not None and supplied_instance_uuid != binding.instance_uuid:
            raise WorkspaceInvariantError('Runtime context belongs to another LangBot instance')

        execution_context = self._context_from_binding(binding, trigger_principal=trigger_principal)
        scope = (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
        )
        if scope in self._scope_generations:
            await self._observe_and_close_execution_context(
                execution_context,
                retain_empty=False,
            )
        return execution_context

    async def initialize(self) -> None:
        self.requester_components = self.ap.discover.get_components_by_kind('LLMAPIRequester')

        requester_dict: dict[str, type[requester.ProviderAPIRequester]] = {}
        for component in self.requester_components:
            litellm_provider = self._get_litellm_provider_from_manifest(component)
            if litellm_provider:
                self.ap.logger.debug(
                    f'Skipping Python class loading for {component.metadata.name} '
                    f'(uses litellm_provider={litellm_provider})'
                )
                continue
            requester_dict[component.metadata.name] = component.get_python_component_class()

        self.requester_dict = requester_dict
        if self._cloud_runtime:
            self.ap.logger.info('Cloud runtime models will load on first Workspace access.')
            return
        await self.load_models_from_db()

        space_config = self.ap.instance_config.data.get('space', {})
        if space_config.get('disable_models_service', False):
            self.ap.logger.info('LangBot Space Models service is disabled, skipping sync.')
            return

        try:
            binding = await self.ap.workspace_service.get_local_execution_binding()
        except WorkspaceError as exc:
            self.ap.logger.info(f'Skipping LangBot Space model sync outside an OSS local Workspace: {exc}')
            return

        sync_context = self._context_from_binding(
            binding,
            trigger_principal=PrincipalContext(principal_type=PrincipalType.SYSTEM),
        )
        sync_timeout = space_config.get('models_sync_timeout')
        try:
            if sync_timeout:
                await asyncio.wait_for(
                    self.sync_new_models_from_space(sync_context),
                    timeout=float(sync_timeout),
                )
            else:
                await self.sync_new_models_from_space(sync_context)
        except asyncio.TimeoutError:
            self.ap.logger.warning(f'LangBot Space model sync timed out after {sync_timeout}s, skipping startup sync.')
        except Exception as exc:
            self.ap.logger.warning('Failed to sync new models from LangBot Space, model list may not be updated.')
            self.ap.logger.warning(f'  - Error: {exc}')

    async def load_models_from_db(self) -> None:
        """Reload every active projected Workspace without an empty-cache window.

        OSS preloads all models. An explicit Cloud reload publishes one
        Workspace at a time and respects the same limit as lazy reads.
        """

        async with self._reload_lock:
            self.ap.logger.info('Loading models from db...')
            if self._cloud_runtime:
                # Explicit maintenance reloads share the same bounded path as catalog updates.
                for binding in await self.ap.workspace_service.list_active_execution_bindings():
                    try:
                        await self.refresh_workspace_models(binding, force=True)
                    except Exception as exc:
                        self.ap.logger.error(
                            f'Failed to load models for Workspace {binding.workspace_uuid} ({type(exc).__name__})'
                        )
                return
            staging = ModelManager(self.ap)
            staging.requester_components = self.requester_components
            staging.requester_dict = self.requester_dict
            staging._reusable_providers = dict(self.provider_dict)
            self._reload_dirty = set()
            try:
                await staging._populate_from_db()
            except BaseException:
                adopted = {id(provider) for provider in self.provider_dict.values()}
                await self._close_runtime_providers([p for p in staging.provider_dict.values() if id(p) not in adopted])
                raise
            finally:
                dirty, self._reload_dirty = self._reload_dirty, None
            await self._adopt_runtime_state(staging, dirty or set())

    async def refresh_workspace_models(self, binding: WorkspaceExecutionBinding, *, force: bool = False) -> bool:
        """Refresh one committed catalog projection without clearing live entries during I/O."""
        context = self._context_from_binding(
            binding, trigger_principal=PrincipalContext(principal_type=PrincipalType.SYSTEM)
        )
        async with self._workspace_locks.setdefault(context.workspace_uuid, asyncio.Lock()):
            # A cold scope has no stale runtime state. A concurrent first load
            # finishes under this same lock before we decide whether to refresh.
            if (
                self._cloud_runtime
                and not force
                and (context.instance_uuid, context.workspace_uuid) not in self._loaded_workspaces
            ):
                return False
            return await self._stage_workspace(context)

    async def _stage_workspace(self, context: ExecutionContext) -> bool:
        scope = (context.instance_uuid, context.workspace_uuid)
        was_loaded = scope in self._loaded_workspaces
        staging = ModelManager(self.ap)
        staging.requester_components = self.requester_components
        staging.requester_dict = self.requester_dict
        staging._reusable_providers = {
            key: self.provider_dict[key] for key in self._provider_keys_by_scope.get(scope, ())
        }

        def new_providers() -> list[requester.RuntimeProvider]:
            return [
                provider
                for key, provider in staging.provider_dict.items()
                if provider is not staging._reusable_providers.get(key)
            ]

        dirty = self._workspace_dirty[scope] = set()
        try:
            async with self.ap.persistence_mgr.tenant_uow(context.workspace_uuid):
                await staging._load_workspace_models(context)
            if self._scope_generations.get(scope, 0) > context.placement_generation:
                raise WorkspaceInvariantError('Model runtime placement generation rolled back')
        except BaseException:
            await self._close_runtime_providers(new_providers())
            raise
        finally:
            del self._workspace_dirty[scope]

        retired = new_providers()
        if was_loaded and scope not in self._loaded_workspaces:
            # Eviction retired the borrowed providers while the tenant read was in flight.
            await self._close_runtime_providers(retired)
            return False

        # Replay newer local writes (including deletions) onto the private snapshot.
        # There is no await between reading the live keys and publishing all six indexes.
        for name, key in dirty:
            if key[2] != context.placement_generation:
                continue
            cache = getattr(staging, name)
            live = getattr(self, name).get(key)
            if live is None:
                staging._cache_pop(cache, key)
            else:
                staging._cache_set(cache, key, live)
        if dirty:
            for name in _MODEL_CACHE_ATTRS:
                cache = getattr(staging, name)
                for key, model in list(cache.items()):
                    provider = staging.provider_dict.get(self._cache_key(context, model.model_entity.provider_uuid))
                    if provider is None:
                        staging._cache_pop(cache, key)
                    else:
                        model.provider = provider

        # Preserve access order on background refreshes.
        retired.extend(self._drop_scope(scope, keep_position=True))
        for name in ('provider_dict', *_MODEL_CACHE_ATTRS):
            cache = getattr(self, name)
            cache.update(getattr(staging, name))
            self._cache_index(cache).update(staging._cache_index(getattr(staging, name)))
        if staging.provider_dict:
            self._scope_generations[scope] = context.placement_generation
        if self._cloud_runtime:
            retired.extend(self._record_workspace(context))
        live_ids = {id(provider) for provider in staging.provider_dict.values()}
        await self._close_runtime_providers([provider for provider in retired if id(provider) not in live_ids])
        return True

    async def _adopt_runtime_state(self, staging: ModelManager, dirty: set[tuple[str, _CacheKey]]) -> None:
        previous_providers = list(self.provider_dict.values())
        for name in _RUNTIME_STATE_ATTRS:
            setattr(self, name, getattr(staging, name))

        # Writes that raced with the staging read may be newer than the staged
        # rows. Drop those keys; the next lookup reloads them from the database.
        dropped_providers: list[requester.RuntimeProvider] = []
        for name, key in sorted(dirty, key=lambda item: item[0] != 'provider_dict'):
            if name == 'provider_dict':
                removed = self._cache_pop(self.provider_dict, key)
                if removed is not None:
                    dropped_providers.append(removed)
                scope, provider_uuid = key[:2], key[3]
                for model_name in _MODEL_CACHE_ATTRS:
                    cache = getattr(self, model_name)
                    for model_key in tuple(self._cache_index(cache).get(scope, ())):
                        model = cache.get(model_key)
                        if model is not None and model.provider.provider_entity.uuid == provider_uuid:
                            self._cache_pop(cache, model_key)
            else:
                self._cache_pop(getattr(self, name), key)

        live = {id(provider) for provider in self.provider_dict.values()}
        await self._close_runtime_providers([p for p in [*previous_providers, *dropped_providers] if id(p) not in live])

    @staticmethod
    def _provider_fingerprint(entity: object) -> tuple:
        return (
            getattr(entity, 'workspace_uuid', None),
            getattr(entity, 'name', None),
            getattr(entity, 'requester', None),
            getattr(entity, 'base_url', None),
            tuple(getattr(entity, 'api_keys', None) or ()),
        )

    async def _build_or_reuse_provider(
        self,
        context: ExecutionContext,
        provider_entity: persistence_model.ModelProvider,
    ) -> requester.RuntimeProvider:
        reusable = self._reusable_providers.get(self._cache_key(context, provider_entity.uuid))
        if reusable is not None and self._provider_fingerprint(reusable.provider_entity) == self._provider_fingerprint(
            provider_entity
        ):
            return reusable
        return await self._build_provider(context, provider_entity)

    async def _populate_from_db(self) -> None:
        contexts: dict[str, ExecutionContext] = {}

        async def context_for(workspace_uuid: str | None) -> ExecutionContext:
            if not workspace_uuid:
                raise WorkspaceInvariantError('Runtime model resource has no Workspace')
            cached = contexts.get(workspace_uuid)
            if cached is not None:
                return cached
            binding = await self.ap.workspace_service.get_execution_binding(workspace_uuid)
            resolved = self._context_from_binding(
                binding,
                trigger_principal=PrincipalContext(principal_type=PrincipalType.SYSTEM),
            )
            await self._observe_and_close_execution_context(resolved)
            contexts[workspace_uuid] = resolved
            return resolved

        providers_result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_model.ModelProvider)
        )
        for provider_entity in providers_result.all():
            try:
                context = await context_for(provider_entity.workspace_uuid)
                runtime_provider = await self._build_or_reuse_provider(context, provider_entity)
                self._cache_set(
                    self.provider_dict,
                    self._cache_key(context, provider_entity.uuid),
                    runtime_provider,
                )
            except provider_errors.RequesterNotFoundError as exc:
                self.ap.logger.warning(f'{exc}, skipping provider {provider_entity.uuid}')
            except Exception as exc:
                self.ap.logger.error(f'Failed to load provider {provider_entity.uuid}: {exc}\n{traceback.format_exc()}')

        await self._load_model_kind(
            persistence_model.LLMModel,
            self.llm_model_dict,
            self._build_llm_model,
            context_for,
        )
        await self._load_model_kind(
            persistence_model.EmbeddingModel,
            self.embedding_model_dict,
            self._build_embedding_model,
            context_for,
        )
        await self._load_model_kind(
            persistence_model.RerankModel,
            self.rerank_model_dict,
            self._build_rerank_model,
            context_for,
        )
        await self._load_model_kind(
            persistence_model.ASRModel,
            self.asr_model_dict,
            self._build_asr_model,
            context_for,
        )
        await self._load_model_kind(
            persistence_model.TTSModel,
            self.tts_model_dict,
            self._build_tts_model,
            context_for,
        )

    async def _load_model_kind(self, entity_type, cache: dict, builder, context_for) -> None:
        result = await self.ap.persistence_mgr.execute_async(sqlalchemy.select(entity_type))
        for model_entity in result.all():
            try:
                context = await context_for(model_entity.workspace_uuid)
                provider = self.provider_dict.get(self._cache_key(context, model_entity.provider_uuid))
                if provider is None:
                    self.ap.logger.warning(
                        f'Provider {model_entity.provider_uuid} not found for model {model_entity.uuid}'
                    )
                    continue
                runtime_model = builder(context, model_entity, provider)
                self._cache_set(
                    cache,
                    self._cache_key(context, model_entity.uuid),
                    runtime_model,
                )
            except Exception as exc:
                self.ap.logger.error(f'Failed to load model {model_entity.uuid}: {exc}\n{traceback.format_exc()}')

    async def _load_workspace_models(self, context: ExecutionContext) -> None:
        """Load one Workspace while its tenant transaction is active."""

        providers_result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_model.ModelProvider).where(
                persistence_model.ModelProvider.workspace_uuid == context.workspace_uuid
            )
        )
        provider_entities = providers_result.all()
        if provider_entities:
            # Empty Workspaces are the dominant SaaS registration case. Do
            # not retain one generation record per account until the
            # Workspace owns an actual runtime model resource.
            await self._observe_and_close_execution_context(context)
        for provider_entity in provider_entities:
            try:
                runtime_provider = await self._build_or_reuse_provider(context, provider_entity)
            except sqlalchemy.exc.SQLAlchemyError:
                raise
            except Exception as exc:
                self.ap.logger.warning(f'Skipping provider {provider_entity.uuid} ({type(exc).__name__})')
                continue
            self._cache_set(self.provider_dict, self._cache_key(context, provider_entity.uuid), runtime_provider)

        await self._load_workspace_model_kind(
            context,
            persistence_model.LLMModel,
            self.llm_model_dict,
            self._build_llm_model,
        )
        await self._load_workspace_model_kind(
            context,
            persistence_model.EmbeddingModel,
            self.embedding_model_dict,
            self._build_embedding_model,
        )
        await self._load_workspace_model_kind(
            context,
            persistence_model.RerankModel,
            self.rerank_model_dict,
            self._build_rerank_model,
        )
        await self._load_workspace_model_kind(
            context,
            persistence_model.ASRModel,
            self.asr_model_dict,
            self._build_asr_model,
        )
        await self._load_workspace_model_kind(
            context,
            persistence_model.TTSModel,
            self.tts_model_dict,
            self._build_tts_model,
        )

    async def _load_workspace_model_kind(self, context, entity_type, cache: dict, builder) -> None:
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(entity_type).where(entity_type.workspace_uuid == context.workspace_uuid)
        )
        for model_entity in result.all():
            provider = self.provider_dict.get(self._cache_key(context, model_entity.provider_uuid))
            if provider is None:
                self.ap.logger.warning(f'Skipping model {model_entity.uuid} (ProviderNotFoundError)')
                continue
            try:
                runtime_model = builder(context, model_entity, provider)
            except sqlalchemy.exc.SQLAlchemyError:
                raise
            except Exception as exc:
                self.ap.logger.warning(f'Skipping model {model_entity.uuid} ({type(exc).__name__})')
                continue
            self._cache_set(
                cache,
                self._cache_key(context, model_entity.uuid),
                runtime_model,
            )

    async def sync_new_models_from_space(self, context: ExecutionContext) -> None:
        """Sync legacy Space models for the explicitly selected OSS Workspace."""

        context = await self.resolve_execution_context(context)
        await self.ap.workspace_service.get_local_execution_binding(
            context.workspace_uuid,
            expected_generation=context.placement_generation,
        )
        space_model_provider_result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_model.ModelProvider).where(
                persistence_model.ModelProvider.workspace_uuid == context.workspace_uuid,
                persistence_model.ModelProvider.requester == 'space-chat-completions',
            )
        )
        space_model_provider = space_model_provider_result.first()
        if space_model_provider is None:
            raise provider_errors.ProviderNotFoundError('LangBot Models')

        space_models = await self.ap.space_service.get_models()
        existing_llm_models = {
            model['uuid']: model
            for model in await self.ap.llm_model_service.get_llm_models(context, include_secret=True)
        }
        existing_embedding_models = {
            model['uuid']: model
            for model in await self.ap.embedding_models_service.get_embedding_models(context, include_secret=True)
        }
        existing_rerank_models = {m['uuid']: m for m in await self.ap.rerank_models_service.get_rerank_models(context)}
        audio_services = {
            'tts': self.ap.tts_models_service,
            'asr': self.ap.asr_models_service,
        }
        existing_audio_models = {}
        for category, service in audio_services.items():
            if any(model.category == category for model in space_models):
                existing_audio_models[category] = {
                    model['uuid']: model for model in await getattr(service, f'get_{category}_models')(context)
                }

        created = 0
        updated = 0
        for space_model in space_models:
            if space_model.category == 'chat':
                existing = existing_llm_models.get(space_model.uuid)
                if existing is None:
                    await self.ap.llm_model_service.create_llm_model(
                        context,
                        {
                            'uuid': space_model.uuid,
                            'name': space_model.model_id,
                            'provider_uuid': space_model_provider.uuid,
                            'abilities': space_model.llm_abilities or [],
                            'extra_args': {},
                            'prefered_ranking': space_model.featured_order,
                        },
                        preserve_uuid=True,
                        auto_set_to_default_pipeline=False,
                    )
                    created += 1
                elif existing.get('provider_uuid') == space_model_provider.uuid:
                    desired = {
                        'name': space_model.model_id,
                        'provider_uuid': space_model_provider.uuid,
                        'abilities': space_model.llm_abilities or [],
                        'prefered_ranking': space_model.featured_order,
                    }
                    if (
                        existing.get('name') != desired['name']
                        or list(existing.get('abilities') or []) != list(desired['abilities'])
                        or existing.get('prefered_ranking') != desired['prefered_ranking']
                    ):
                        await self.ap.llm_model_service.update_llm_model(context, space_model.uuid, dict(desired))
                        updated += 1

            elif space_model.category == 'embedding':
                existing = existing_embedding_models.get(space_model.uuid)
                if existing is None:
                    await self.ap.embedding_models_service.create_embedding_model(
                        context,
                        {
                            'uuid': space_model.uuid,
                            'name': space_model.model_id,
                            'provider_uuid': space_model_provider.uuid,
                            'extra_args': {},
                            'prefered_ranking': space_model.featured_order,
                        },
                        preserve_uuid=True,
                    )
                    created += 1
                elif existing.get('provider_uuid') == space_model_provider.uuid:
                    desired = {
                        'name': space_model.model_id,
                        'provider_uuid': space_model_provider.uuid,
                        'prefered_ranking': space_model.featured_order,
                    }
                    if (
                        existing.get('name') != desired['name']
                        or existing.get('prefered_ranking') != desired['prefered_ranking']
                    ):
                        await self.ap.embedding_models_service.update_embedding_model(
                            context,
                            space_model.uuid,
                            dict(desired),
                        )
                        updated += 1

            elif space_model.category == 'rerank':
                existing = existing_rerank_models.get(space_model.uuid)
                if existing is None:
                    await self.ap.rerank_models_service.create_rerank_model(
                        context,
                        {
                            'uuid': space_model.uuid,
                            'name': space_model.model_id,
                            'provider_uuid': space_model_provider.uuid,
                            'extra_args': {},
                            'prefered_ranking': space_model.featured_order,
                        },
                        preserve_uuid=True,
                    )
                    created += 1
                elif existing.get('provider_uuid') == space_model_provider.uuid:
                    desired = {
                        'name': space_model.model_id,
                        'provider_uuid': space_model_provider.uuid,
                        'prefered_ranking': space_model.featured_order,
                    }
                    if (
                        existing.get('name') != desired['name']
                        or existing.get('prefered_ranking') != desired['prefered_ranking']
                    ):
                        await self.ap.rerank_models_service.update_rerank_model(
                            context, space_model.uuid, dict(desired)
                        )
                        updated += 1

            elif space_model.category in audio_services:
                category = space_model.category
                service = audio_services[category]
                existing = existing_audio_models[category].get(space_model.uuid)
                desired = {
                    'name': space_model.model_id,
                    'provider_uuid': space_model_provider.uuid,
                    'prefered_ranking': space_model.featured_order,
                }
                if existing is None:
                    extra_args = {}
                    if category == 'tts' and space_model.default_voice:
                        extra_args['voice'] = space_model.default_voice
                    await getattr(service, f'create_{category}_model')(
                        context,
                        {'uuid': space_model.uuid, **desired, 'extra_args': extra_args},
                        preserve_uuid=True,
                    )
                    created += 1
                elif existing.get('provider_uuid') == space_model_provider.uuid and any(
                    existing.get(key) != value for key, value in desired.items()
                ):
                    await getattr(service, f'update_{category}_model')(context, space_model.uuid, dict(desired))
                    updated += 1

        if created or updated:
            self.ap.logger.info(f'Synced models from LangBot Space: {created} added, {updated} updated.')

    async def init_temporary_runtime_llm_model(
        self,
        context: TenantContext,
        model_info: dict,
    ) -> requester.RuntimeLLMModel:
        execution_context = await self.resolve_execution_context(context)
        provider_info = {**model_info.get('provider', {}), 'workspace_uuid': execution_context.workspace_uuid}
        provider_uuid = model_info.get('provider_uuid') or provider_info.get('uuid')
        inline_codex = provider_info.get('requester') == 'openai-codex'
        provider_entity = persistence_model.ModelProvider(**provider_info)
        if provider_uuid:
            if provider_info.get('uuid') and provider_info['uuid'] != provider_uuid:
                raise ValueError('Conflicting provider identities')
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_model.ModelProvider).where(
                    persistence_model.ModelProvider.workspace_uuid == execution_context.workspace_uuid,
                    persistence_model.ModelProvider.uuid == provider_uuid,
                )
            )
            saved_provider = result.first()
            if saved_provider is None:
                if inline_codex or model_info.get('provider_uuid'):
                    raise WorkspaceNotFoundError('Provider not found')
            else:
                saved_provider = self._coerce_provider(saved_provider, execution_context)
                if saved_provider.requester == 'openai-codex':
                    # OAuth identity and transport configuration are server-owned.
                    provider_entity = saved_provider
                elif inline_codex:
                    raise ValueError('This provider does not use ChatGPT sign-in')
        elif inline_codex:
            raise WorkspaceNotFoundError('Provider not found')
        runtime_provider = await self._build_provider(execution_context, provider_entity)
        model_entity = persistence_model.LLMModel(
            workspace_uuid=execution_context.workspace_uuid,
            uuid=model_info.get('uuid', ''),
            name=model_info.get('name', ''),
            provider_uuid=runtime_provider.provider_entity.uuid,
            abilities=model_info.get('abilities', []),
            context_length=model_info.get('context_length'),
            reasoning_config=model_info.get('reasoning_config', {'level': 'provider_default'}),
            extra_args=model_info.get('extra_args', {}),
        )
        return self._build_llm_model(execution_context, model_entity, runtime_provider)

    async def init_temporary_runtime_embedding_model(
        self,
        context: TenantContext,
        model_info: dict,
    ) -> requester.RuntimeEmbeddingModel:
        execution_context = await self.resolve_execution_context(context)
        provider_info = {**model_info.get('provider', {}), 'workspace_uuid': execution_context.workspace_uuid}
        runtime_provider = await self._build_provider(
            execution_context,
            persistence_model.ModelProvider(**provider_info),
        )
        model_entity = persistence_model.EmbeddingModel(
            workspace_uuid=execution_context.workspace_uuid,
            uuid=model_info.get('uuid', ''),
            name=model_info.get('name', ''),
            provider_uuid=runtime_provider.provider_entity.uuid,
            extra_args=model_info.get('extra_args', {}),
        )
        return self._build_embedding_model(execution_context, model_entity, runtime_provider)

    async def init_temporary_runtime_rerank_model(
        self,
        context: TenantContext,
        model_info: dict,
    ) -> requester.RuntimeRerankModel:
        execution_context = await self.resolve_execution_context(context)
        provider_info = {**model_info.get('provider', {}), 'workspace_uuid': execution_context.workspace_uuid}
        runtime_provider = await self._build_provider(
            execution_context,
            persistence_model.ModelProvider(**provider_info),
        )
        model_entity = persistence_model.RerankModel(
            workspace_uuid=execution_context.workspace_uuid,
            uuid=model_info.get('uuid', ''),
            name=model_info.get('name', ''),
            provider_uuid=runtime_provider.provider_entity.uuid,
            extra_args=model_info.get('extra_args', {}),
        )
        return self._build_rerank_model(execution_context, model_entity, runtime_provider)

    async def init_temporary_runtime_asr_model(
        self,
        context: TenantContext,
        model_info: dict,
    ) -> requester.RuntimeASRModel:
        execution_context = await self.resolve_execution_context(context)
        provider_info = {**model_info.get('provider', {}), 'workspace_uuid': execution_context.workspace_uuid}
        provider_uuid = model_info.get('provider_uuid') or provider_info.get('uuid')
        provider_entity = persistence_model.ModelProvider(**provider_info)
        if provider_uuid and not provider_entity.requester:
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_model.ModelProvider).where(
                    persistence_model.ModelProvider.workspace_uuid == execution_context.workspace_uuid,
                    persistence_model.ModelProvider.uuid == provider_uuid,
                )
            )
            saved_provider = result.first()
            if saved_provider is not None:
                provider_entity = self._coerce_provider(saved_provider, execution_context)
            elif model_info.get('provider_uuid'):
                raise WorkspaceNotFoundError('Provider not found')
        runtime_provider = await self._build_provider(execution_context, provider_entity)
        model_entity = persistence_model.ASRModel(
            workspace_uuid=execution_context.workspace_uuid,
            uuid=model_info.get('uuid', ''),
            name=model_info.get('name', ''),
            provider_uuid=runtime_provider.provider_entity.uuid,
            extra_args=model_info.get('extra_args', {}),
        )
        return self._build_asr_model(execution_context, model_entity, runtime_provider)

    async def init_temporary_runtime_tts_model(
        self,
        context: TenantContext,
        model_info: dict,
    ) -> requester.RuntimeTTSModel:
        execution_context = await self.resolve_execution_context(context)
        provider_info = {**model_info.get('provider', {}), 'workspace_uuid': execution_context.workspace_uuid}
        provider_uuid = model_info.get('provider_uuid') or provider_info.get('uuid')
        provider_entity = persistence_model.ModelProvider(**provider_info)
        if provider_uuid and not provider_entity.requester:
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_model.ModelProvider).where(
                    persistence_model.ModelProvider.workspace_uuid == execution_context.workspace_uuid,
                    persistence_model.ModelProvider.uuid == provider_uuid,
                )
            )
            saved_provider = result.first()
            if saved_provider is not None:
                provider_entity = self._coerce_provider(saved_provider, execution_context)
            elif model_info.get('provider_uuid'):
                raise WorkspaceNotFoundError('Provider not found')
        runtime_provider = await self._build_provider(execution_context, provider_entity)
        model_entity = persistence_model.TTSModel(
            workspace_uuid=execution_context.workspace_uuid,
            uuid=model_info.get('uuid', ''),
            name=model_info.get('name', ''),
            provider_uuid=runtime_provider.provider_entity.uuid,
            extra_args=model_info.get('extra_args', {}),
        )
        return self._build_tts_model(execution_context, model_entity, runtime_provider)

    @staticmethod
    def _coerce_provider(
        provider_info: persistence_model.ModelProvider | sqlalchemy.Row | dict,
        context: ExecutionContext,
    ) -> persistence_model.ModelProvider:
        if isinstance(provider_info, sqlalchemy.Row):
            provider_entity = persistence_model.ModelProvider(**provider_info._mapping)
        elif isinstance(provider_info, dict):
            provider_entity = persistence_model.ModelProvider(
                **{**provider_info, 'workspace_uuid': context.workspace_uuid}
            )
        else:
            provider_entity = provider_info
        ModelManager._ensure_entity_workspace(provider_entity, context, resource='Provider')
        return provider_entity

    async def _build_provider(
        self,
        context: ExecutionContext,
        provider_info: persistence_model.ModelProvider | sqlalchemy.Row | dict,
    ) -> requester.RuntimeProvider:
        provider_entity = self._coerce_provider(provider_info, context)
        requester_manifest = self.get_available_requester_manifest_by_name(provider_entity.requester)
        litellm_provider = self._get_litellm_provider_from_manifest(requester_manifest)
        config = {
            'base_url': provider_entity.base_url,
            'requester_name': provider_entity.requester,
            'request_policy': self.ap.instance_config.data.get('llm_request_policy', {}),
        }

        if provider_entity.requester == 'openai-codex':
            config['provider_uuid'] = provider_entity.uuid
            config['workspace_uuid'] = context.workspace_uuid

        if litellm_provider:
            from .requesters import litellmchat

            config['custom_llm_provider'] = litellm_provider
            spec = requester_manifest.spec
            chat = spec.get('litellm_chat') if isinstance(spec, dict) else None
            if chat:
                default_url = next((item.get('default') for item in spec['config'] if item['name'] == 'base_url'), None)
                if default_url and (provider_entity.base_url or '').rstrip('/') == default_url.rstrip('/'):
                    config['litellm_chat'] = chat
            requester_inst = litellmchat.LiteLLMRequester(ap=self.ap, config=config)
            self.ap.logger.debug(
                f'Using LiteLLMRequester for {provider_entity.requester} '
                f'with custom_llm_provider={config["custom_llm_provider"]}'
            )
        else:
            if provider_entity.requester not in self.requester_dict:
                raise provider_errors.RequesterNotFoundError(provider_entity.requester)
            if not _requester_class_available(self.requester_dict[provider_entity.requester]):
                raise provider_errors.RequesterUnavailableError(provider_entity.requester)
            requester_inst = self.requester_dict[provider_entity.requester](ap=self.ap, config=config)

        await requester_inst.initialize()
        token_mgr = token.TokenManager(name=provider_entity.uuid, tokens=provider_entity.api_keys or [])
        return requester.RuntimeProvider(
            execution_context=context,
            provider_entity=provider_entity,
            token_mgr=token_mgr,
            requester=requester_inst,
        )

    async def load_provider(
        self,
        context: TenantContext,
        provider_info: persistence_model.ModelProvider | sqlalchemy.Row | dict,
    ) -> requester.RuntimeProvider:
        execution_context = await self.resolve_execution_context(context)
        return await self._build_provider(execution_context, provider_info)

    def _catalog_session(self) -> object | None:
        persistence = getattr(self.ap, 'persistence_mgr', None)
        current_session = getattr(type(persistence), 'current_session', None)
        return current_session(persistence) if callable(current_session) else None

    async def cache_provider(self, context: TenantContext, provider: requester.RuntimeProvider) -> None:
        execution_context = await self.resolve_execution_context(context)
        self._ensure_same_scope(execution_context, provider.execution_context, resource='Provider')
        self._ensure_entity_workspace(provider.provider_entity, execution_context, resource='Provider')
        session = self._catalog_session()
        if session is None:
            await self._replace_provider(execution_context, provider)
            return
        if session in self._creation_views:
            await self._creation_views[session]._replace_provider(execution_context, provider)
            return

        # Inline model creation needs this provider immediately. Keep its runtime and
        # any models bound to it private until the outer transaction finishes.
        view = ModelManager(self.ap)
        view.requester_components = self.requester_components
        view.requester_dict = self.requester_dict
        key = self._cache_key(execution_context, provider.provider_entity.uuid)
        view._reusable_providers[key] = provider
        try:
            await view._load_workspace_models(self._system_context(execution_context))
            if view.provider_dict.get(key) is not provider:
                raise provider_errors.ProviderNotFoundError(provider.provider_entity.uuid)
            if self._cloud_runtime:
                view._record_workspace(execution_context)
        except BaseException:
            await view._close_runtime_providers([*view.provider_dict.values(), provider])
            raise
        finally:
            view._reusable_providers.clear()

        # A new provider promotes the whole batch to a private catalog. Its
        # snapshot already includes all earlier model changes in the transaction.
        self._model_changes.pop(session, None)
        self._creation_views[session] = view
        persistence = self.ap.persistence_mgr
        gate = persistence.create_after_commit_gate()

        async def finish() -> None:
            try:
                try:
                    await gate
                except asyncio.CancelledError:
                    if gate.cancelled():
                        return
                    raise
                if session not in self._creation_views:
                    return
                # Read back the committed rows, including later edits or deletions.
                async with persistence.tenant_scope(execution_context.workspace_uuid):
                    binding = await self.ap.workspace_service.get_execution_binding(
                        execution_context.workspace_uuid, expected_generation=execution_context.placement_generation
                    )
                    await self.refresh_workspace_models(binding)
            except Exception:
                self.ap.logger.exception('Failed to refresh the committed model catalog')
            finally:
                self._creation_views.pop(session, None)
                await view.shutdown()

        # The private requester also needs cleanup on rollback, when the gate is cancelled.
        task = create_detached_task(finish(), workspace_uuid=execution_context.workspace_uuid)
        self._creation_tasks[task] = (gate, execution_context.workspace_uuid)
        task.add_done_callback(self._creation_tasks.pop)

    @_transaction_catalog
    async def get_provider_by_uuid(
        self,
        context: TenantContext,
        provider_uuid: str,
    ) -> requester.RuntimeProvider:
        execution_context = await self.ensure_workspace_loaded(context)
        provider = self.provider_dict.get(self._cache_key(execution_context, provider_uuid))
        if provider is None:
            raise ValueError(f'Model provider {provider_uuid} not found')
        self._ensure_same_scope(execution_context, provider.execution_context, resource='Provider')
        return provider

    @_transaction_catalog
    async def remove_provider(self, context: TenantContext, provider_uuid: str) -> None:
        execution_context = await self.resolve_execution_context(context)
        removed = self._cache_pop(
            self.provider_dict,
            self._cache_key(execution_context, provider_uuid),
        )
        if removed is not None:
            await self._close_runtime_providers([removed])

    @_transaction_catalog
    async def reload_provider(self, context: TenantContext, provider_uuid: str) -> None:
        execution_context = await self.resolve_execution_context(context)
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_model.ModelProvider).where(
                persistence_model.ModelProvider.workspace_uuid == execution_context.workspace_uuid,
                persistence_model.ModelProvider.uuid == provider_uuid,
            )
        )
        provider_entity = result.first()
        if provider_entity is None:
            raise provider_errors.ProviderNotFoundError(provider_uuid)

        new_provider = await self._build_provider(execution_context, provider_entity)
        await self._replace_provider(execution_context, new_provider)

    async def _replace_provider(
        self, execution_context: ExecutionContext, new_provider: requester.RuntimeProvider
    ) -> None:
        scope = (execution_context.instance_uuid, execution_context.workspace_uuid)
        if self._cloud_runtime and scope not in self._loaded_workspaces and scope not in self._workspace_dirty:
            # Cold writes are already persisted and will be read with the full scope.
            await self._close_runtime_providers([new_provider])
            return
        provider_uuid = new_provider.provider_entity.uuid
        for cache, index in (
            (self.llm_model_dict, self._llm_keys_by_scope),
            (self.embedding_model_dict, self._embedding_keys_by_scope),
            (self.rerank_model_dict, self._rerank_keys_by_scope),
            (self.asr_model_dict, self._asr_keys_by_scope),
            (self.tts_model_dict, self._tts_keys_by_scope),
        ):
            for key in tuple(index.get(scope, ())):
                model = cache.get(key)
                if model is not None and model.provider.provider_entity.uuid == provider_uuid:
                    model.provider = new_provider
        self._observe_execution_context(execution_context)
        provider_key = self._cache_key(execution_context, provider_uuid)
        old_provider = self.provider_dict.get(provider_key)
        self._cache_set(
            self.provider_dict,
            provider_key,
            new_provider,
        )
        if old_provider is not None and old_provider is not new_provider:
            await self._close_runtime_providers([old_provider])

    @staticmethod
    def _coerce_model(model_info: _ModelEntity | sqlalchemy.Row, entity_type: type[_ModelEntity]) -> _ModelEntity:
        if isinstance(model_info, sqlalchemy.Row):
            return entity_type(**model_info._mapping)
        return model_info

    def _validate_model_provider(
        self,
        context: ExecutionContext,
        model_entity: _ModelEntity,
        provider: requester.RuntimeProvider,
    ) -> None:
        self._ensure_entity_workspace(model_entity, context, resource='Model')
        self._ensure_same_scope(context, provider.execution_context, resource='Provider')
        if model_entity.provider_uuid != provider.provider_entity.uuid:
            raise WorkspaceInvariantError('Model references a different provider')

    def _build_llm_model(
        self,
        context: ExecutionContext,
        model_info: persistence_model.LLMModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeLLMModel:
        model_entity = self._coerce_model(model_info, persistence_model.LLMModel)
        self._validate_model_provider(context, model_entity, provider)
        return requester.RuntimeLLMModel(
            execution_context=context,
            model_entity=model_entity,
            provider=provider,
        )

    def _build_embedding_model(
        self,
        context: ExecutionContext,
        model_info: persistence_model.EmbeddingModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeEmbeddingModel:
        model_entity = self._coerce_model(model_info, persistence_model.EmbeddingModel)
        self._validate_model_provider(context, model_entity, provider)
        return requester.RuntimeEmbeddingModel(
            execution_context=context,
            model_entity=model_entity,
            provider=provider,
        )

    def _build_rerank_model(
        self,
        context: ExecutionContext,
        model_info: persistence_model.RerankModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeRerankModel:
        model_entity = self._coerce_model(model_info, persistence_model.RerankModel)
        self._validate_model_provider(context, model_entity, provider)
        return requester.RuntimeRerankModel(
            execution_context=context,
            model_entity=model_entity,
            provider=provider,
        )

    def _build_asr_model(
        self,
        context: ExecutionContext,
        model_info: persistence_model.ASRModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeASRModel:
        model_entity = self._coerce_model(model_info, persistence_model.ASRModel)
        self._validate_model_provider(context, model_entity, provider)
        return requester.RuntimeASRModel(
            execution_context=context,
            model_entity=model_entity,
            provider=provider,
        )

    def _build_tts_model(
        self,
        context: ExecutionContext,
        model_info: persistence_model.TTSModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeTTSModel:
        model_entity = self._coerce_model(model_info, persistence_model.TTSModel)
        self._validate_model_provider(context, model_entity, provider)
        return requester.RuntimeTTSModel(
            execution_context=context,
            model_entity=model_entity,
            provider=provider,
        )

    async def load_llm_model_with_provider(
        self,
        context: TenantContext,
        model_info: persistence_model.LLMModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeLLMModel:
        execution_context = await self.resolve_execution_context(context)
        return self._build_llm_model(execution_context, model_info, provider)

    async def load_embedding_model_with_provider(
        self,
        context: TenantContext,
        model_info: persistence_model.EmbeddingModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeEmbeddingModel:
        execution_context = await self.resolve_execution_context(context)
        return self._build_embedding_model(execution_context, model_info, provider)

    async def load_rerank_model_with_provider(
        self,
        context: TenantContext,
        model_info: persistence_model.RerankModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeRerankModel:
        execution_context = await self.resolve_execution_context(context)
        return self._build_rerank_model(execution_context, model_info, provider)

    async def load_asr_model_with_provider(
        self,
        context: TenantContext,
        model_info: persistence_model.ASRModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeASRModel:
        execution_context = await self.resolve_execution_context(context)
        return self._build_asr_model(execution_context, model_info, provider)

    async def load_tts_model_with_provider(
        self,
        context: TenantContext,
        model_info: persistence_model.TTSModel | sqlalchemy.Row,
        provider: requester.RuntimeProvider,
    ) -> requester.RuntimeTTSModel:
        execution_context = await self.resolve_execution_context(context)
        return self._build_tts_model(execution_context, model_info, provider)

    def _publish_model_changes(self, _completed: asyncio.Future[None] | None = None) -> None:
        # Commit gates schedule callbacks for the next loop turn. A reader can
        # arrive first, even with the only database connection already checked out.
        for session, (gate, changes) in tuple(self._model_changes.items()):
            if not gate.done():
                continue
            del self._model_changes[session]
            if gate.cancelled():
                continue
            for (cache_name, key), model in changes.items():
                cache = getattr(self, cache_name)
                if model is None:
                    self._cache_pop(cache, key)
                    continue
                provider = self.provider_dict.get((*key[:3], model.model_entity.provider_uuid))
                if provider is None:
                    # Do not revive an evicted scope. A miss will reload the saved row.
                    self._cache_pop(cache, key)
                    continue
                if provider is not model.provider:
                    # A concurrent edit may have retired the original requester.
                    model = copy(model)
                    model.provider = provider
                self._cache_set(cache, key, model)

    def _pending_models(self) -> _ModelChanges:
        entry = self._model_changes.get(self._catalog_session())
        return entry[1] if entry else {}

    def _read_model(self, cache_name: str, key: _CacheKey):
        # A pending deletion (None) must not fall back to a still-live cache entry.
        if self._model_changes:
            pending = self._pending_models()
            if (cache_name, key) in pending:
                return pending[cache_name, key]
        return getattr(self, cache_name).get(key, _UNCACHED)

    async def _write_model(
        self,
        context: TenantContext,
        cache_name: str,
        model_uuid: str,
        model: _RuntimeModel | None = None,
        resource: str = 'Model',
    ) -> None:
        if self._model_changes:
            self._publish_model_changes()
        session = self._catalog_session()
        if self._creation_views and session is None:
            await self._drain_committed_views(require_workspace_uuid(context))
        catalog = self._creation_views.get(session, self)
        if model is None:
            resolved = await catalog.resolve_execution_context(context)
        else:
            resolved = await catalog.ensure_workspace_loaded(context)
            catalog._ensure_same_scope(resolved, model.execution_context, resource=resource)
            catalog._observe_execution_context(resolved)
        key = catalog._cache_key(resolved, model_uuid)
        if session is not None and catalog is self:
            # An existing provider needs only a per-transaction set of model keys.
            # Do not rebuild a whole Workspace or borrow another connection.
            if session not in self._model_changes:
                gate = self.ap.persistence_mgr.create_after_commit_gate()
                self._model_changes[session] = (gate, {})
                gate.add_done_callback(self._publish_model_changes)
            _, changes = self._model_changes[session]
            changes[cache_name, key] = model
        elif model is None:
            catalog._cache_pop(getattr(catalog, cache_name), key)
        else:
            catalog._cache_set(getattr(catalog, cache_name), key, model)

    async def cache_llm_model(self, context: TenantContext, model: requester.RuntimeLLMModel) -> None:
        await self._write_model(context, 'llm_model_dict', model.model_entity.uuid, model, 'LLM model')

    async def cache_embedding_model(self, context: TenantContext, model: requester.RuntimeEmbeddingModel) -> None:
        await self._write_model(context, 'embedding_model_dict', model.model_entity.uuid, model, 'Embedding model')

    async def cache_rerank_model(self, context: TenantContext, model: requester.RuntimeRerankModel) -> None:
        await self._write_model(context, 'rerank_model_dict', model.model_entity.uuid, model, 'Rerank model')

    async def cache_asr_model(self, context: TenantContext, model: requester.RuntimeASRModel) -> None:
        await self._write_model(context, 'asr_model_dict', model.model_entity.uuid, model, 'ASR model')

    async def cache_tts_model(self, context: TenantContext, model: requester.RuntimeTTSModel) -> None:
        await self._write_model(context, 'tts_model_dict', model.model_entity.uuid, model, 'TTS model')

    @_transaction_catalog
    async def runtime_llm_models_for_workspace(self, context: TenantContext) -> dict[str, requester.RuntimeLLMModel]:
        """Return the complete runtime LLM index for one Workspace."""
        result = await self._live_llm_models(context)
        if self._model_changes:
            workspace_uuid = require_workspace_uuid(context)
            for (name, key), model in self._pending_models().items():
                if name != 'llm_model_dict' or key[1] != workspace_uuid:
                    continue
                if key[2] != self._scope_generations.get(key[:2]):
                    continue
                if model is None:
                    result.pop(key[3], None)
                else:
                    result[key[3]] = model
        return result

    async def _live_llm_models(self, context: TenantContext) -> dict[str, requester.RuntimeLLMModel]:
        if self._cloud_runtime:
            resolved = await self.ensure_workspace_loaded(context)
            scope = (resolved.instance_uuid, resolved.workspace_uuid)
            return {key[3]: self.llm_model_dict[key] for key in self._llm_keys_by_scope.get(scope, ())}
        workspace_uuid = require_workspace_uuid(context)
        result: dict[str, requester.RuntimeLLMModel] = {}
        generations: dict[str, int] = {}
        for scope, keys in self._llm_keys_by_scope.items():
            if scope[1] != workspace_uuid:
                continue
            for key in keys:
                runtime_model = self.llm_model_dict.get(key)
                if runtime_model is None:
                    continue
                model_uuid = runtime_model.model_entity.uuid
                if model_uuid in result and generations[model_uuid] >= key[2]:
                    continue
                result[model_uuid] = runtime_model
                generations[model_uuid] = key[2]
        return result

    @_transaction_catalog
    async def get_model_by_uuid(self, context: TenantContext, model_uuid: str) -> requester.RuntimeLLMModel:
        execution_context = await self.ensure_workspace_loaded(context)
        model = self._read_model('llm_model_dict', self._cache_key(execution_context, model_uuid))
        if model is _UNCACHED:
            model = await self._load_model_on_miss(
                execution_context, model_uuid, 'llm_model_dict', persistence_model.LLMModel, self._build_llm_model
            )
        if model is None:
            raise ValueError(f'LLM model {model_uuid} not found')
        self._ensure_same_scope(execution_context, model.execution_context, resource='LLM model')
        return model

    @_transaction_catalog
    async def get_embedding_model_by_uuid(
        self,
        context: TenantContext,
        model_uuid: str,
    ) -> requester.RuntimeEmbeddingModel:
        execution_context = await self.ensure_workspace_loaded(context)
        model = self._read_model('embedding_model_dict', self._cache_key(execution_context, model_uuid))
        if model is _UNCACHED:
            model = await self._load_model_on_miss(
                execution_context,
                model_uuid,
                'embedding_model_dict',
                persistence_model.EmbeddingModel,
                self._build_embedding_model,
            )
        if model is None:
            raise ValueError(f'Embedding model {model_uuid} not found')
        self._ensure_same_scope(execution_context, model.execution_context, resource='Embedding model')
        return model

    @_transaction_catalog
    async def get_rerank_model_by_uuid(
        self,
        context: TenantContext,
        model_uuid: str,
    ) -> requester.RuntimeRerankModel:
        execution_context = await self.ensure_workspace_loaded(context)
        model = self._read_model('rerank_model_dict', self._cache_key(execution_context, model_uuid))
        if model is _UNCACHED:
            model = await self._load_model_on_miss(
                execution_context,
                model_uuid,
                'rerank_model_dict',
                persistence_model.RerankModel,
                self._build_rerank_model,
            )
        if model is None:
            raise ValueError(f'Rerank model {model_uuid} not found')
        self._ensure_same_scope(execution_context, model.execution_context, resource='Rerank model')
        return model

    @_transaction_catalog
    async def get_asr_model_by_uuid(
        self,
        context: TenantContext,
        model_uuid: str,
    ) -> requester.RuntimeASRModel:
        execution_context = await self.ensure_workspace_loaded(context)
        model = self._read_model('asr_model_dict', self._cache_key(execution_context, model_uuid))
        if model is _UNCACHED:
            model = await self._load_model_on_miss(
                execution_context, model_uuid, 'asr_model_dict', persistence_model.ASRModel, self._build_asr_model
            )
        if model is None:
            raise ValueError(f'ASR model {model_uuid} not found')
        self._ensure_same_scope(execution_context, model.execution_context, resource='ASR model')
        return model

    @_transaction_catalog
    async def get_tts_model_by_uuid(
        self,
        context: TenantContext,
        model_uuid: str,
    ) -> requester.RuntimeTTSModel:
        execution_context = await self.ensure_workspace_loaded(context)
        model = self._read_model('tts_model_dict', self._cache_key(execution_context, model_uuid))
        if model is _UNCACHED:
            model = await self._load_model_on_miss(
                execution_context, model_uuid, 'tts_model_dict', persistence_model.TTSModel, self._build_tts_model
            )
        if model is None:
            raise ValueError(f'TTS model {model_uuid} not found')
        self._ensure_same_scope(execution_context, model.execution_context, resource='TTS model')
        return model

    def _workspace_read_scope(self, workspace_uuid: str):
        tenant_scope = getattr(self.ap.persistence_mgr, 'tenant_scope', None)
        if callable(tenant_scope):
            return tenant_scope(workspace_uuid)
        return contextlib.nullcontext()

    async def _load_model_on_miss(
        self,
        context: ExecutionContext,
        model_uuid: str,
        cache_name: str,
        entity_type: type,
        builder,
    ):
        """Load one persisted model whose runtime object is missing from the cache.

        The cache is an optimization, not the source of truth: a model can be
        missing because it was written on another replica, because a reload
        invalidated it, or because its Workspace failed to load at startup.
        """

        if not isinstance(model_uuid, str) or not model_uuid:
            return None
        try:
            async with self._workspace_read_scope(context.workspace_uuid):
                result = await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(entity_type).where(
                        entity_type.workspace_uuid == context.workspace_uuid,
                        entity_type.uuid == model_uuid,
                    )
                )
                model_entity = result.first()
                if model_entity is None:
                    return None
                if self._cloud_runtime:
                    # A replica added this model since the last complete snapshot.
                    # Publish the whole scope so eviction cannot strand an unindexed provider.
                    async with self._workspace_locks.setdefault(context.workspace_uuid, asyncio.Lock()):
                        key = self._cache_key(context, model_uuid)
                        if key not in getattr(self, cache_name):
                            await self._stage_workspace(self._system_context(context))
                        return getattr(self, cache_name).get(key)
                provider_key = self._cache_key(context, model_entity.provider_uuid)
                provider = self.provider_dict.get(provider_key)
                if provider is None:
                    provider_result = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.select(persistence_model.ModelProvider).where(
                            persistence_model.ModelProvider.workspace_uuid == context.workspace_uuid,
                            persistence_model.ModelProvider.uuid == model_entity.provider_uuid,
                        )
                    )
                    provider_entity = provider_result.first()
                    if provider_entity is None:
                        return None
                    built = await self._build_provider(context, provider_entity)
                    provider = self.provider_dict.get(provider_key)
                    if provider is None:
                        self._observe_execution_context(context)
                        self._cache_set(self.provider_dict, provider_key, built)
                        provider = built
                    else:
                        await self._close_runtime_providers([built])
            runtime_model = builder(context, model_entity, provider)
        except Exception as exc:
            self.ap.logger.warning(f'Failed to lazily load model {model_uuid} ({type(exc).__name__})')
            return None

        cache = getattr(self, cache_name)
        key = self._cache_key(context, model_uuid)
        existing = cache.get(key)
        if existing is not None:
            return existing
        self._observe_execution_context(context)
        self._cache_set(cache, key, runtime_model)
        self.ap.logger.info(f'Lazily loaded model {model_uuid} for Workspace {context.workspace_uuid}')
        return runtime_model

    async def remove_llm_model(self, context: TenantContext, model_uuid: str) -> None:
        await self._write_model(context, 'llm_model_dict', model_uuid)

    async def remove_embedding_model(self, context: TenantContext, model_uuid: str) -> None:
        await self._write_model(context, 'embedding_model_dict', model_uuid)

    async def remove_rerank_model(self, context: TenantContext, model_uuid: str) -> None:
        await self._write_model(context, 'rerank_model_dict', model_uuid)

    async def remove_asr_model(self, context: TenantContext, model_uuid: str) -> None:
        await self._write_model(context, 'asr_model_dict', model_uuid)

    async def remove_tts_model(self, context: TenantContext, model_uuid: str) -> None:
        await self._write_model(context, 'tts_model_dict', model_uuid)

    def is_requester_available(self, name: str) -> bool:
        """Whether providers using ``name`` can run in this deployment."""
        manifest = self.get_available_requester_manifest_by_name(name)
        if manifest is None:
            return False
        if self._get_litellm_provider_from_manifest(manifest):
            return True
        requester_cls = self.requester_dict.get(name)
        # A manifest without a loaded class keeps its previous behaviour (listed;
        # loading reports RequesterNotFoundError). Only hide requesters whose
        # class says its optional dependencies are missing.
        return requester_cls is None or _requester_class_available(requester_cls)

    def get_available_requesters_info(self, model_type: str) -> list[dict]:
        return [
            component.to_plain_dict()
            for component in self.requester_components
            if (not model_type or model_type in component.spec['support_type'])
            and self.is_requester_available(component.metadata.name)
        ]

    def get_available_requester_info_by_name(self, name: str) -> dict | None:
        for component in self.requester_components:
            if component.metadata.name == name:
                return component.to_plain_dict()
        return None

    def get_available_requester_manifest_by_name(self, name: str) -> engine.Component | None:
        for component in self.requester_components:
            if component.metadata.name == name:
                return component
        return None
