"""Installation-scoped diagnostics with bounded, redacted retrieval batches."""
import asyncio
from collections import deque
from contextvars import copy_context
import json
import logging
import time

from components.shared_state import FenceStateUnavailableError, SerialState
from .telemetry import LangRAGTelemetry, hash_text

logger = logging.getLogger(__name__)

KEY = 'langrag.telemetry.v1'
MAX_BYTES = 192 * 1024
MAX_EVENTS = 100
FLUSH_INTERVAL = 1.0
SHARED_BATCH_SIZE = 16


def _storage_not_dispatched(exc):
    # The first storage read may be wrapped while loading persisted fences.
    if isinstance(exc, FenceStateUnavailableError):
        exc = exc.__cause__
    data = getattr(exc, 'data', None)
    return isinstance(data, dict) and data.get('error_code') == 'plugin_storage_host_disconnected'


def _restore_search_stages(event):
    # Older records used the SDK method name even for lexical and hybrid
    # searches. Relabel the snapshot only, without rewriting stored history.
    mode = event.get('search_type')
    settings = event.get('retrieval_settings') or {}
    if mode in ('vector', 'mixed'):
        if settings.get('search_type') != 'auto':
            return
        # Before per-attempt timing, the vector duration included the failed hybrid call.
        stage = 'vector_fallback_total'
    else:
        stage = mode + '_search' if mode in ('full_text', 'hybrid') else 'search'
    if mode == 'full_text':
        settings.pop('vector_weight', None)
    timings = event.get('stage_durations_ms') or {}
    for prefix in ('', 'rewrite_'):
        old = prefix + 'vector_search'
        if old not in timings or prefix + 'hybrid_failed' in timings:
            continue
        timings[prefix + stage] = timings.pop(old)
        for span in event.get('trace_spans') or []:
            if span.get('name') == old:
                span['name'] = prefix + stage
                if span.get('span_id') == f"{event.get('trace_id')}:{old}":
                    span['span_id'] = f"{event['trace_id']}:{prefix}{stage}"


class InstallationTelemetry:
    start_timer = staticmethod(LangRAGTelemetry.start_timer)
    elapsed_ms = staticmethod(LangRAGTelemetry.elapsed_ms)
    new_trace_id = staticmethod(LangRAGTelemetry.new_trace_id)
    correlation_summary = staticmethod(LangRAGTelemetry.correlation_summary)

    def __init__(self, plugin, *, supports_revocation=False):
        self.plugin = plugin
        self._state = SerialState()
        self._pending = {}
        self._batch_in_request = supports_revocation
        self._flushing = set()
        self._dedicated_context = None
        self._writer = None

    async def _transaction(self, operation):
        # Telemetry is installation-scoped, not knowledge-base-scoped.
        return await self._state.run(self.plugin, None, operation)

    async def initialize(self):
        # Only a dedicated worker has a permanent connection binding. Use its
        # initialization context, never an escaped retrieval or Runner scope.
        handler = getattr(self.plugin, 'plugin_runtime_handler', None)
        bound = getattr(handler, 'bound_action_context', None)
        if bound is not None:
            self._batch_in_request = False
            if bound == self._binding():
                self._dedicated_context = copy_context()

    def _binding(self):
        getter = getattr(self.plugin, 'get_installation_binding', None)
        return getter() if getter is not None else None

    def release_binding(self, binding):
        self._pending.pop(binding, None)
        self._state.release_binding(binding)

    async def _events(self):
        events = []
        if KEY in await self.plugin.get_plugin_storage_keys():
            raw = await self.plugin.get_plugin_storage(KEY)
            if len(raw) > MAX_BYTES:
                raise ValueError('Telemetry snapshot too large')
            events = json.loads(raw)
            if not isinstance(events, list) or len(events) > MAX_EVENTS:
                raise ValueError('Invalid telemetry snapshot')
        for event in events:
            if not isinstance(event, dict) or not event.get('operation'):
                raise ValueError('Invalid telemetry event')
        return events

    @staticmethod
    def _replay(events):
        store = LangRAGTelemetry(max_history_events=MAX_EVENTS)
        for event in events:
            store._record_event(event, persist=False)
        store._loaded_event_count = len(events)
        return store

    async def _persist(self, events):
        events = events[-MAX_EVENTS:]
        while True:
            raw = json.dumps(events, ensure_ascii=False).encode()
            if len(raw) <= MAX_BYTES:
                break
            events.pop(0)
        try:
            await self.plugin.set_plugin_storage(KEY, raw)
            return events
        except BaseException as exc:
            if _storage_not_dispatched(exc):
                # The Runtime rejected this write before it could reach Core.
                raise
            # An interrupted (caller cancelled) or failed durable write leaves the
            # stored history unknown, so this diagnostic state fails closed from
            # here on. The marker stays in process: persisting it under the
            # installation-wide identity would fence every knowledge base of the
            # installation, including the ones this telemetry must never block.
            self._state.mark_fenced(self.plugin, None)
            if isinstance(exc, Exception):
                logger.warning('Could not persist LangRAG telemetry', exc_info=True)
            raise

    async def _merge(self, binding, event=None):
        """Read and commit under the same installation lock as clear and snapshot."""
        events = await self._events()
        pending = self._pending.pop(binding, ())
        if not pending and event is None:
            return events
        events.extend(pending)
        if event is not None:
            events.append(event)
        return await self._persist(events)

    async def _flush(self, binding, event=None):
        async def record():
            if event is not None or binding in self._pending:
                await self._merge(binding, event)
        await self._transaction(record)

    async def _drain(self, binding):
        try:
            while binding in self._pending:
                await asyncio.sleep(FLUSH_INTERVAL)
                await self._flush(binding)
        except Exception as exc:
            if not _storage_not_dispatched(exc):
                logger.warning('Could not flush LangRAG retrieval diagnostics', exc_info=True)
        finally:
            self._writer = None

    def _can_write_in_background(self, binding):
        if self._dedicated_context is None:
            return False
        try:
            return self._dedicated_context.run(self._binding) == binding
        except RuntimeError:
            # Pre-0.7.30 SDKs revoke even dedicated initialize() calls.
            self._dedicated_context = None
            return False

    async def _record(self, method, kwargs):
        # Buffer only the compact event, never the request object or raw kwargs.
        store = LangRAGTelemetry(max_history_events=1)
        getattr(store, method)(**kwargs)
        if not store._events:
            return
        event = store._events[0]
        binding = self._binding()
        if method != 'record_retrieval' or binding is None:
            return await self._flush(binding, event)

        background = self._can_write_in_background(binding)
        if not background and not self._batch_in_request:
            return await self._flush(binding, event)
        batch = self._pending.setdefault(binding, deque(maxlen=MAX_EVENTS))
        batch.append(event)
        if background:
            if self._writer is None:
                self._writer = self._dedicated_context.run(asyncio.create_task, self._drain(binding))
        elif binding not in self._flushing and (
            len(batch) >= SHARED_BATCH_SIZE or time.time() - batch[0]['recorded_at_unix'] >= FLUSH_INTERVAL
        ):
            # Only one live invocation per shared slot waits for Host storage.
            self._flushing.add(binding)
            try:
                await self._flush(binding)
            finally:
                self._flushing.discard(binding)

    async def record_ingest(self, **kwargs):
        await self._record('record_ingest', kwargs)

    async def record_retrieval(self, **kwargs):
        await self._record('record_retrieval', kwargs)

    async def record_embedding_batch(self, **kwargs):
        await self._record('record_embedding_batch', kwargs)

    async def record_delete(self, **kwargs):
        await self._record('record_delete', kwargs)

    async def _filter_events(self, events, scope):
        # Older embedding batches only carry a collection id, which can differ
        # from the knowledge base id for legacy collections.
        owners = {
            e['collection_id']: e['knowledge_base_id_hash'] for e in events
            if e.get('collection_id') and e.get('knowledge_base_id_hash')
        }
        for event in events:
            if not event.get('knowledge_base_id_hash'):
                cid = event.get('collection_id')
                event['knowledge_base_id_hash'] = owners.get(cid) or hash_text(cid)
        keys = {e['knowledge_base_id_hash'] for e in events}
        directory = {}
        names_unavailable = False
        try:
            bases = await self.plugin.list_knowledge_bases()
        except Exception:
            logger.warning('Cannot resolve knowledge base names for diagnostics')
            names_unavailable = True
            # Never widen "current" to include deleted bases on directory failure.
            if scope != 'current':
                directory = {key: key for key in keys if key}
        else:
            for base in bases:
                key = hash_text(base['uuid'])
                if key in keys:
                    directory[key] = base['name']
        if scope == 'current':
            events = [e for e in events if e['knowledge_base_id_hash'] in directory]
        elif scope != 'all':
            events = [e for e in events if e['knowledge_base_id_hash'] == scope]
        return events, directory, names_unavailable

    async def snapshot(self, scope=None):
        binding = self._binding()
        events = await self._transaction(lambda: self._merge(binding))
        # Resolve names only for the Page, never on the ingest or query path.
        if scope is not None:
            events, directory, names_unavailable = await self._filter_events(events, scope)
        for event in events:
            if event['operation'] == 'retrieval':
                _restore_search_stages(event)
        store = self._replay(events)
        result = store.snapshot()
        if scope is not None:
            result.update(scope=scope, knowledge_bases=directory, names_unavailable=names_unavailable)
            # Keep the unfiltered API schema for existing collectors. Scoped
            # exports should not imply there was an embedding stage.
            if 'embedding_batch.total' not in result['counters']:
                result['averages'].pop('embedding_batch.duration_ms', None)
                for window in result['windows'].values():
                    window.pop('embedding_batch', None)
        result['persistence'] = {
            'enabled': True, 'path': 'sdk:plugin-storage',
            'loaded_events': store._loaded_event_count,
            'history_events': len(store._events), 'error': None,
        }
        result['alerts'] = [a for a in result['alerts'] if a['code'] != 'persistence_disabled']
        result['health'] = 'unknown' if scope == 'current' and names_unavailable else store._health(result['alerts'])
        return result

    async def prometheus(self, scope=None):
        snapshot = await self.snapshot(scope)
        if scope == 'current' and snapshot['names_unavailable']:
            raise RuntimeError('Cannot determine the current knowledge bases. Retry after refreshing the directory.')
        return LangRAGTelemetry().prometheus(snapshot)

    async def clear(self):
        async def clear():
            self._pending.pop(self._binding(), None)
            try:
                await self.plugin.set_plugin_storage(KEY, b'[]')
            except BaseException as exc:
                # A clear that did not land cannot acknowledge deletion, so this
                # diagnostic state refuses further work from here on.
                self._state.mark_fenced(self.plugin, None)
                if isinstance(exc, Exception):
                    logger.warning('Could not clear LangRAG telemetry', exc_info=True)
                raise
        await self._transaction(clear)
