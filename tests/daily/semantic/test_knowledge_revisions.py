"""Interleave real draft edits with a plugin response at a deterministic point."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from hypothesis import example, given, strategies as st
import pytest
import sqlalchemy as sa

from langbot.pkg.api.http.service.config_revision import ConfigConflict
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.entity.persistence.rag import KnowledgeBase
from langbot.pkg.rag.knowledge.kbmgr import RAGManager
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.storage import storage
from tests.unit_tests.api.service.test_knowledge_service import CONTEXT, _app

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_knowledge_revisions')
@semantic_examples
@given(during_validation=st.booleans(), edits=st.lists(st.tuples(st.integers(1, 20), st.booleans()), max_size=4))
@example(during_validation=True, edits=[(5, True)])
@example(during_validation=False, edits=[(7, True), (3, False)])
@example(during_validation=False, edits=[])
async def test_late_engine_initialization_cannot_overwrite_a_newer_draft_edit(during_validation, edits):
    async with storage(KnowledgeBase) as manager:
        app = _app()
        app.persistence_mgr = manager
        app.rag_mgr.get_knowledge_base_details = RAGManager(app).get_knowledge_base_details
        service = KnowledgeService(app)
        await manager.execute_async(
            sa.insert(KnowledgeBase).values(
                uuid='draft',
                workspace_uuid=CONTEXT.workspace_uuid,
                name='Draft',
                initialized=False,
                knowledge_engine_plugin_id='author/engine',
                creation_settings={},
                retrieval_settings={'limit': 1},
            )
        )
        original = await service.get_knowledge_base(CONTEXT, 'draft')
        revisions = []

        async def edit_in_other_tab():
            for index, (limit, retain) in enumerate(edits):
                current = await service.get_knowledge_base(CONTEXT, 'draft')
                data = {'name': f'Edit {index}', 'retrieval_settings': {'limit': limit}, 'retain_originals': retain}
                revision = await service.update_knowledge_base(
                    CONTEXT, 'draft', data, expected_revision=current['config_revision']
                )
                revisions.append(revision)

        # Both plugin calls can complete after the user saved a different edit.
        async def schema(plugin_id):
            if during_validation:
                await edit_in_other_tab()
            return {}

        async def initialize(context):
            if not during_validation:
                await edit_in_other_tab()
            raise RuntimeError('engine unavailable')

        app.plugin_connector.get_rag_creation_schema.side_effect = schema
        engine = SimpleNamespace(_on_kb_create=AsyncMock(side_effect=initialize))
        app.rag_mgr.load_knowledge_base.return_value = engine
        attempt = {'initialize_engine': True, 'name': 'Starting', 'retrieval_settings': {'limit': 50}}
        conflict = during_validation and bool(edits)
        with pytest.raises(ConfigConflict if conflict else RuntimeError) as failure:
            await service.update_knowledge_base(
                CONTEXT, 'draft', attempt, expected_revision=original['config_revision']
            )
        if conflict:
            engine._on_kb_create.assert_not_awaited()
        else:
            assert str(failure.value) == 'engine unavailable'

        stored = await service.get_knowledge_base(CONTEXT, 'draft')
        assert stored['config_revision'] != original['config_revision']
        assert stored['initialized'] is False
        if conflict:
            assert stored['config_revision'] == revisions[-1]
        else:
            assert stored['config_revision'] not in revisions
        if edits:
            assert len(revisions) == len(edits)
            assert stored['name'] == f'Edit {len(edits) - 1}'
            assert stored['retrieval_settings'] == {'limit': edits[-1][0]}
            assert stored['retain_originals'] == edits[-1][1]
        else:
            # Without an intervening write, failed initialization must undo its own changes.
            assert stored['name'] == 'Draft'
            assert stored['retrieval_settings'] == {'limit': 1}

        # Reopen the draft and submit the retained fields. A retry must initialize the engine.
        app.plugin_connector.get_rag_creation_schema.side_effect = None
        app.plugin_connector.get_rag_creation_schema.return_value = {}
        engine._on_kb_create.reset_mock()
        engine._on_kb_create.side_effect = None
        retry = {key: stored[key] for key in ('name', 'retrieval_settings', 'retain_originals')}
        revision = await service.update_knowledge_base(
            CONTEXT, 'draft', {**retry, 'initialize_engine': True}, expected_revision=stored['config_revision']
        )
        engine._on_kb_create.assert_awaited_once()
        ready = await service.get_knowledge_base(CONTEXT, 'draft')
        assert ready['initialized'] is True and ready['config_revision'] == revision
        assert {key: ready[key] for key in retry} == retry
