"""Publish, retry and retire Markdown through the real Core, LangRAG and SQLite FTS5."""

import asyncio
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.knowledge_documents import DocumentConflict, DocumentIndexError
from langbot.pkg.entity.persistence.rag import KnowledgeFileVersion, KnowledgeTextChunk
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.knowledge_storage import EDITOR, KB, RUN, library, paragraph, source
from tests.daily.semantic.test_index_restart import _hits
from tests.daily.semantic.test_library_lifecycle import _attach_catalog

pytestmark = pytest.mark.daily_semantic
editions = st.lists(st.integers(0, 3), max_size=4)


@dataclass(frozen=True)
class Publication:
    version: int = 0
    pending: str | None = None
    previous: str = 'start'

    def enabled(self, size):
        if self.version:
            yield Step('save')
            yield Step('lose index reply')
            yield Step('delete')
            if self.version > 1:
                yield Step('restore')
        else:
            yield Step('create')
        if self.pending:
            yield Step(self.pending)
        if self.previous not in ('start', 'restart'):
            yield Step('restart')

    def advance(self, step):
        version, pending = self.version, self.pending
        if step.action in ('save', 'restore', 'create', 'delete'):
            version = 0 if step.action == 'delete' else version + 1
            if pending:
                pending = 'stale retry'
        elif step.action == 'lose index reply':
            pending = 'retry'
        elif step.action in ('retry', 'stale retry'):
            if step.action == 'retry':
                version += 1
            pending = None
        return Publication(version, pending, step.action)


class IndexHistory(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Publication()
        self.versions = []
        self.key = self.pending = None
        self.citations = {}
        self.resources = ExitStack()
        try:
            self.path = Path(self.resources.enter_context(TemporaryDirectory())) / 'library.db'
            self.loop = self.resources.enter_context(asyncio.Runner())
            self._open()
        except BaseException:
            self.resources.close()
            raise

    def _open(self):
        self.library = library(self.path)
        self.service, self.runtime = self.loop.run(self.library.__aenter__())
        _attach_catalog(self.service)

    def teardown(self):
        with self.resources:
            self.loop.run(self.library.__aexit__(None, None, None))

    @rule(data=st.data())
    def transition(self, data):
        step = data.draw(st.sampled_from(tuple(self.state.enabled(1))))
        tags = data.draw(editions) if step.action in ('create', 'save', 'lose index reply') else []
        self.apply(step, tags)

    def apply(self, step, tags):
        assert step in self.state.enabled(1)
        if step.action == 'restart':
            self.loop.run(self.library.__aexit__(None, None, None))
            self._open()
        else:
            self.loop.run(self._publish(step.action, tags))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _publish(self, action, tags):
        version = len(self.versions)
        if action == 'create':
            self.key = (await self.service.create_document(EDITOR, KB, 'Guide', source(tags)))['file_id']
        elif action == 'save':
            await self.service.save_document(EDITOR, KB, self.key, version, source(tags))
        elif action == 'restore':
            await self.service.restore_document_version(EDITOR, KB, self.key, version - 1, expected_version=version)
            tags = self.versions[-2]
        elif action == 'delete':
            await self.service.delete_file(EDITOR, KB, self.key)
            self.versions.clear()
            self.key = None
            return
        elif action == 'lose index reply':
            # Force a non-empty, new passage and lose the reply after the worker writes it.
            tags = [f'draft{version}', *tags]
            connector = self.service.ap.plugin_connector
            ingest = connector.call_rag_ingest

            async def lose(*args):
                result = await ingest(*args)
                assert result['status'] == 'completed'
                raise TimeoutError('lost reply')

            with patch.object(connector, 'call_rag_ingest', lose), pytest.raises(DocumentIndexError) as failure:
                await self.service.save_document(EDITOR, KB, self.key, version, source(tags))
            assert isinstance(failure.value.__cause__, TimeoutError)
            self.pending = (self.key, version, tags)
            return
        else:
            # A retry belongs to the original version even after a restart or same-name recreation.
            key, expected, tags = self.pending
            self.pending = None
            if action == 'stale retry':
                with pytest.raises(DocumentConflict if self.key == key else WorkspaceNotFoundError):
                    await self.service.save_document(EDITOR, KB, key, expected, source(tags))
                return
            assert action == 'retry' and (key, expected) == (self.key, version)
            await self.service.save_document(EDITOR, KB, key, expected, source(tags))
        self.versions.append(tags)

    @invariant()
    def revisions_and_search_match(self):
        assert self.state.version == len(self.versions)
        self.loop.run(self._check())

    async def _check(self):
        tags = self.versions[-1] if self.versions else []
        visible = await _hits(self.service, {self.key: tags} if self.key else {})
        if self.state.previous in ('restart', 'lose index reply', 'stale retry'):
            assert visible == self.citations
        self.citations = visible
        db = self.service.ap.persistence_mgr
        stored = await db.execute_async(sa.select(KnowledgeTextChunk.document_id, KnowledgeTextChunk.chunk_id))
        assert sorted(stored.all()) == sorted((self.key, key) for key in visible.values())
        revision = KnowledgeFileVersion
        rows = await db.execute_async(sa.select(revision.file_id, revision.version, revision.markdown))
        assert sorted(rows.all()) == [(self.key, i, source(v)) for i, v in enumerate(self.versions, 1)][-3:]
        files = await self.service.get_files_by_knowledge_base(EDITOR, KB)
        assert [(f['uuid'], f['status'], f['document_version']) for f in files] == (
            [(self.key, 'completed', self.state.version)] if self.key else []
        )
        if self.key:
            page = await self.runtime.read_passages(RUN, document_id=self.key, limit=10)
            assert [(p['chunk_id'], p['text'].strip()) for p in page['items']] == [
                (visible[self.key, i], paragraph(value)) for i, value in enumerate(tags)
            ]


def replay(path):
    observed = []
    history = IndexHistory(observed.append)
    try:
        history.revisions_and_search_match()
        for i, step in enumerate(path):
            history.apply(step, [i % 3, 0])
            history.revisions_and_search_match()
    finally:
        history.teardown()
    return observed


@pytest.mark.contract('semantic_index_history')
@guided(
    'index',
    initial=Publication(),
    replay=replay,
    regression=tuple(Step(action) for action in ('create', 'lose index reply', 'restart', 'retry', 'delete', 'create')),
)
class TestIndexHistory(IndexHistory.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
