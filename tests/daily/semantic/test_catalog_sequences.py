"""Generate model import histories against a durable catalog and a live workflow."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.api.application.capabilities import CapabilityError
from langbot.pkg.api.http.service.model import EmbeddingModelsService, RerankModelsService
from langbot.pkg.entity.dto.space_model import SpaceModel
from langbot.pkg.entity.persistence.model import ModelProvider
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_model_dispatch import CTX, RecordingRequester, _ask, _workflow

pytestmark = pytest.mark.daily_semantic
PROVIDERS = ('primary', 'backup')
# Imports preserve IDs. Reuse both names and retired IDs to expose stale entries.
KEYS = tuple(str(UUID(int=i)) for i in (1, 2, 3))
specs = st.tuples(st.sampled_from(PROVIDERS), st.sampled_from(('chat', 'mini', '客服')))


@dataclass(frozen=True)
class Change:
    key: str
    value: tuple[str, str] | None


class AbortImport(Exception):
    pass


@dataclass(frozen=True)
class CatalogState:
    live: frozenset[int] = frozenset()
    pending: Step | None = None
    previous: str = 'start'

    def enabled(self, size):
        if self.previous not in ('start', 'restart'):
            yield Step('restart')
        if self.live:
            yield Step('change endpoint', min(self.live))
        if self.pending:
            yield Step('retry', self.pending.slot)
        for key in range(size):
            for action in ('edit', 'delete') if key in self.live else ('create',):
                yield Step(action, key)
                yield Step('rollback ' + action, key)

    def advance(self, step):
        live, pending = self.live, self.pending
        action, key = step
        if action.startswith('rollback '):
            pending = Step(action.removeprefix('rollback '), key)
        elif action not in ('restart', 'change endpoint'):
            change = pending if action == 'retry' else step
            live = live - {key} if change.action == 'delete' else live | {key}
            if pending and pending.slot == key:
                pending = None
        return CatalogState(live, pending, action)


class Catalog(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.saved = {}
        self.pending: Change | None = None
        self.urls = {p: f'https://{p}.invalid' for p in PROVIDERS}
        self.previous = 'start'
        self.resources = ExitStack()
        try:
            self.path = Path(self.resources.enter_context(TemporaryDirectory())) / 'catalog.db'
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open()
        except BaseException:
            self.resources.close()
            raise

    def _open(self):
        self.catalog = _workflow(path=self.path)
        self.ap, self.invoke = self.loop.run(self.catalog.__aenter__())

    def teardown(self):
        with self.resources:
            self.loop.run(self.catalog.__aexit__(None, None, None))

    def _record(self, action):
        self.record(f'{self.previous} -> {action}')
        self.previous = action

    async def _write(self, change, abort):
        service = self.ap.llm_model_service
        async with self.ap.persistence_mgr.tenant_uow('shop'):
            if change.value is None:
                await service.delete_llm_model(CTX, change.key)
            else:
                provider, name = change.value
                fields = {'provider_uuid': provider, 'name': name}
                if change.key in self.saved:
                    await service.update_llm_model(CTX, change.key, fields)
                else:
                    key = await service.create_llm_model(
                        CTX, {'uuid': change.key, **fields}, preserve_uuid=True, auto_set_to_default_pipeline=False
                    )
                    assert key == change.key
            if abort:
                raise AbortImport

    def _apply(self, change, action, abort):
        if abort:
            with pytest.raises(AbortImport):
                self.loop.run(self._write(change, True))
            self.pending = change
            self._record(f'rollback {action}')
            return
        self.loop.run(self._write(change, False))
        if change.value is None:
            del self.saved[change.key]
        else:
            self.saved[change.key] = change.value
        # A later commit on this key supersedes the failed import.
        if self.pending and self.pending.key == change.key:
            self.pending = None
        self._record(action)

    @precondition(lambda self: len(self.saved) < len(KEYS))
    @rule(data=st.data(), spec=specs, abort=st.booleans())
    def create(self, data, spec, abort):
        key = data.draw(st.sampled_from([k for k in KEYS if k not in self.saved]))
        self._apply(Change(key, spec), 'create', abort)

    @precondition(lambda self: bool(self.saved))
    @rule(data=st.data(), spec=specs, abort=st.booleans())
    def edit(self, data, spec, abort):
        key = data.draw(st.sampled_from(sorted(self.saved)))
        self._apply(Change(key, spec), 'edit', abort)

    @precondition(lambda self: bool(self.saved))
    @rule(data=st.data(), abort=st.booleans())
    def delete(self, data, abort):
        key = data.draw(st.sampled_from(sorted(self.saved)))
        self._apply(Change(key, None), 'delete', abort)

    @precondition(lambda self: self.pending is not None)
    @rule()
    def retry(self):
        self._apply(self.pending, 'retry', False)

    @precondition(lambda self: bool(self.saved))
    @rule(data=st.data())
    def change_endpoint(self, data):
        provider = data.draw(st.sampled_from(sorted({p for p, _ in self.saved.values()})))
        self._switch(provider)

    def _switch(self, provider):
        host = provider if 'next-' in self.urls[provider] else f'next-{provider}'
        url = f'https://{host}.invalid'
        self.loop.run(self.ap.provider_service.update_provider(CTX, provider, {'base_url': url}))
        self.urls[provider] = url
        self._record('change endpoint')

    @precondition(lambda self: self.previous not in ('start', 'restart'))
    @rule()
    def restart(self):
        self.loop.run(self.catalog.__aexit__(None, None, None))
        self._open()
        self._record('restart')

    @invariant()
    def storage_and_dispatch_agree(self):
        self.loop.run(self._check())

    async def _check(self):
        rows = await self.ap.llm_model_service.get_llm_models(CTX)
        assert len(rows) == len(self.saved)
        assert all('abilities' not in row and 'llm_abilities' not in row for row in rows)
        assert {r['uuid']: (r['provider_uuid'], r['name']) for r in rows} == self.saved
        available = await self.invoke('get_llm_models', {}, {})
        assert sorted(available['llm_models']) == sorted(self.saved)
        monitor = self.ap.monitoring_service.record_llm_call
        for key in KEYS:
            if key not in self.saved:
                with pytest.raises(CapabilityError, match='not found'):
                    await _ask(self.invoke, key, 'ping')
                assert not self.ap.calls
                continue
            provider, name = self.saved[key]
            monitor.reset_mock()
            answer = await _ask(self.invoke, key, 'ping')
            assert answer['message']['content'] == 'ok'
            assert self.ap.calls == [(self.urls[provider], name, ('ping', {'temperature': 0}))]
            self.ap.calls.clear()
            monitor.assert_awaited_once()
            assert monitor.await_args.kwargs['model_name'] == name

    def follow(self, step, index):
        """Resolve a planned slot against the live reference model, then use the same actions."""
        action, slot = step
        if action == 'restart':
            assert self.previous not in ('start', 'restart')
            self.restart()
            return
        key = KEYS[slot]
        if action == 'retry':
            assert self.pending and self.pending.key == key
            self.retry()
        elif action == 'change endpoint':
            self._switch(self.saved[key][0])
        else:
            verb = action.removeprefix('rollback ')
            assert verb in ('create', 'edit', 'delete')
            assert (key in self.saved) == (verb != 'create')
            value = None if verb == 'delete' else (PROVIDERS[index % 2], f'chat-{index}')
            self._apply(Change(key, value), verb, action != verb)


def replay(path):
    observed = []
    state = Catalog(observed.append)
    try:
        state.storage_and_dispatch_agree()
        for index, step in enumerate(path):
            state.follow(step, index)
            state.storage_and_dispatch_agree()
    finally:
        state.teardown()
    return observed


@pytest.mark.contract('semantic_workflow_model_history')
@guided(
    'catalog',
    initial=CatalogState(),
    size=len(KEYS),
    replay=replay,
    regression=(Step('rollback create', 0),),  # #4193
    budget=32,
)
class TestCatalogHistory(Catalog.TestCase):
    settings = settings(semantic_examples, stateful_step_count=10)


@pytest.mark.contract('semantic_workflow_model_history')
async def test_import_keeps_default_and_dispatches_by_preserved_id_after_restart(tmp_path):
    path = tmp_path / 'import.db'
    async with _workflow(path=path) as (ap, _):
        service = ap.llm_model_service
        original = await service.create_llm_model(
            CTX, {'name': 'original', 'provider_uuid': 'primary'}, auto_set_to_default_pipeline=False
        )
        await service.set_starred_model(CTX, original)
        assert await service.get_default_model(CTX) == original
        imported = await service.create_llm_model(
            CTX,
            {
                'name': 'imported',
                'uuid': KEYS[0],
                'provider_uuid': 'backup',
                'abilities': ['vision', 'reasoning'],
                'llm_abilities': ['func_call'],
                'context_length': 32000,
            },
            preserve_uuid=True,
            auto_set_to_default_pipeline=False,
        )
        assert imported == KEYS[0]
        assert await service.get_default_model(CTX) == original

    async with _workflow(path=path) as (ap, invoke):
        assert await ap.llm_model_service.get_default_model(CTX) == original
        saved = await ap.llm_model_service.get_llm_model(CTX, KEYS[0])
        assert saved['context_length'] == 32000 and saved['provider_uuid'] == 'backup'
        assert not {'abilities', 'llm_abilities'} & saved.keys()
        await _ask(invoke, original, 'first')
        await _ask(invoke, KEYS[0], 'second')
        assert [(url, name) for url, name, _ in ap.calls] == [
            ('https://primary.invalid', 'original'),
            ('https://backup.invalid', 'imported'),
        ]


@pytest.mark.contract('semantic_workflow_model_history')
async def test_space_chat_reopens_without_rewriting_local_settings(tmp_path):
    path = tmp_path / 'space.db'
    requester = 'space-chat-completions'
    key = KEYS[0]
    settings = {'context_length': 24576, 'extra_args': {'temperature': 0.2}}
    for index, (legacy, name) in enumerate([(True, 'alias'), (False, 'alias'), (True, 'renamed'), (False, 'renamed')]):
        async with _workflow(path=path) as (ap, invoke):
            ap.workspace_service.get_local_execution_binding = ap.workspace_service.get_execution_binding
            ap.embedding_models_service = EmbeddingModelsService(ap)
            ap.rerank_models_service = RerankModelsService(ap)
            ap.tts_models_service = ap.asr_models_service = None
            ap.model_mgr.requester_dict[requester] = RecordingRequester
            if index == 0:
                await ap.persistence_mgr.execute_async(
                    sa.update(ModelProvider).where(ModelProvider.uuid == 'primary').values(requester=requester)
                )
            await ap.model_mgr.reload_provider(CTX, 'primary')
            item = dict(uuid=key, model_id=name, category='chat', provider='custom', status='active', featured_order=7)
            if legacy:
                item.update(abilities=['vision'], llm_abilities=['func_call'])
            ap.space_service = SimpleNamespace(get_models=AsyncMock(return_value=[SpaceModel.model_validate(item)]))
            service = ap.llm_model_service
            with (
                patch.object(service, 'create_llm_model', wraps=service.create_llm_model) as create,
                patch.object(service, 'update_llm_model', wraps=service.update_llm_model) as update,
            ):
                await ap.model_mgr.sync_new_models_from_space(CTX)
                await ap.model_mgr.sync_new_models_from_space(CTX)
                assert create.await_count == int(index == 0)
                assert update.await_count == int(index == 2)
            if index == 0:
                await service.update_llm_model(CTX, key, dict(settings))
                await service.set_starred_model(CTX, key)
            (saved,) = await service.get_llm_models(CTX)
            assert saved['uuid'] == key and saved['name'] == name and saved['provider_uuid'] == 'primary'
            assert {k: saved[k] for k in settings} == settings
            assert not {'abilities', 'llm_abilities'} & saved.keys()
            assert await service.get_default_model(CTX) == key
            await _ask(invoke, key, 'check')
            assert [(url, model) for url, model, _ in ap.calls] == [('https://primary.invalid', name)]
