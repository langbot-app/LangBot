"""Interleave real draft edits with a plugin response at a deterministic point."""

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.api.http.service.config_revision import ConfigConflict
from tests.daily.semantic import semantic_examples
from tests.utils.knowledge_service import CONTEXT, ENGINE, knowledge_service

pytestmark = pytest.mark.daily_semantic


@pytest.mark.contract('semantic_knowledge_revisions')
@semantic_examples
@given(during_validation=st.booleans(), edits=st.lists(st.tuples(st.integers(1, 20), st.booleans()), max_size=4))
@example(during_validation=True, edits=[(5, True)])
@example(during_validation=False, edits=[(7, True), (3, False)])
@example(during_validation=False, edits=[])
async def test_late_engine_initialization_cannot_overwrite_a_newer_draft_edit(during_validation, edits):
    async with knowledge_service() as service:
        connector = service.ap.plugin_connector
        draft = await service.create_knowledge_base(
            CONTEXT,
            {
                'name': 'Draft',
                'defer_initialization': True,
                'knowledge_engine_plugin_id': ENGINE,
                'retrieval_settings': {'limit': 1},
            },
        )
        original = await service.get_knowledge_base(CONTEXT, draft)
        revisions = []

        async def edit_in_other_tab():
            for index, (limit, retain) in enumerate(edits):
                current = await service.get_knowledge_base(CONTEXT, draft)
                data = {'name': f'Edit {index}', 'retrieval_settings': {'limit': limit}, 'retain_originals': retain}
                revision = await service.update_knowledge_base(
                    CONTEXT, draft, data, expected_revision=current['config_revision']
                )
                revisions.append(revision)

        # Both plugin calls can complete after the user saved a different edit.
        async def schema(plugin_id):
            if during_validation:
                await edit_in_other_tab()
            return {}

        starts = []

        async def initialize(plugin_id, kb_id, config):
            starts.append(kb_id)
            if not during_validation:
                await edit_in_other_tab()
            raise RuntimeError('engine unavailable')

        connector.get_rag_creation_schema = schema
        connector.rag_on_kb_create = initialize
        attempt = {'initialize_engine': True, 'name': 'Starting', 'retrieval_settings': {'limit': 50}}
        conflict = during_validation and bool(edits)
        with pytest.raises(ConfigConflict if conflict else RuntimeError) as failure:
            await service.update_knowledge_base(CONTEXT, draft, attempt, expected_revision=original['config_revision'])
        if conflict:
            assert not starts
        else:
            assert starts == [draft]
            assert str(failure.value) == 'engine unavailable'

        stored = await service.get_knowledge_base(CONTEXT, draft)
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
        del connector.get_rag_creation_schema
        del connector.rag_on_kb_create
        retry = {key: stored[key] for key in ('name', 'retrieval_settings', 'retain_originals')}
        revision = await service.update_knowledge_base(
            CONTEXT, draft, {**retry, 'initialize_engine': True}, expected_revision=stored['config_revision']
        )
        assert connector.created == [(ENGINE, draft, {})]
        ready = await service.get_knowledge_base(CONTEXT, draft)
        assert ready['initialized'] is True and ready['config_revision'] == revision
        assert {key: ready[key] for key in retry} == retry
