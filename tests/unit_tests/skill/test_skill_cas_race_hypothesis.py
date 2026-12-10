"""Check publication histories at the SQLite compare-and-swap boundary."""

import asyncio
from itertools import count
from contextlib import asynccontextmanager

from hypothesis import given, HealthCheck, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest

from langbot.pkg.skill.repository import SkillRepository, SkillRevisionConflictError, SkillRevisionNotFoundError
from tests.unit_tests.storage import test_content_store as content
from tests.unit_tests.storage import test_skill_draft_replacement as drafts


storage = content.storage
repository = drafts.repository
A = drafts.CONTEXT
B = content.context(content.OTHER)


@asynccontextmanager
async def pending_publication(repo, monkeypatch, revision):
    validated = asyncio.Event()
    proceed = asyncio.Event()
    publish = repo._database._publish

    async def wait_for_commit(*args):
        validated.set()
        await proceed.wait()
        return await publish(*args)

    monkeypatch.setattr(repo._database, '_publish', wait_for_commit)
    async with asyncio.TaskGroup() as tasks:

        async def attempt():
            try:
                return await repo.import_skill_zip(A, drafts.draft('pending'), {}, base_revision=revision)
            except SkillRevisionConflictError as conflict:
                return conflict

        writer = tasks.create_task(attempt())
        try:
            await asyncio.wait_for(validated.wait(), timeout=10)
            yield writer, proceed
        finally:
            proceed.set()


@pytest.mark.asyncio
@pytest.mark.parametrize('schedule', ['publish-first', 'delete-first', 'publish-then-delete'])
async def test_committed_history_at_publish_boundary(repository, storage, monkeypatch, schedule):
    other = SkillRepository(storage.ap)
    base = (await repository.import_skill_zip(A, drafts.draft('base'), {}))['revision']
    foreign = (await other.import_skill_zip(B, drafts.draft('foreign'), {}))['revision']
    async with pending_publication(repository, monkeypatch, base) as (writer, proceed):
        if schedule == 'publish-first':
            winner = await other.import_skill_zip(A, drafts.draft('winner'), {}, base_revision=base)
        elif schedule == 'delete-first':
            await other.delete_skill(A, 'packet')
        proceed.set()
        result = await writer
        if schedule == 'publish-then-delete':
            assert result['revision'] != base
            await other.delete_skill(A, 'packet')
            retained = await other.read_skill_resource(
                A, 'packet', 'references/current.txt', expected_revision=result['revision']
            )
            assert retained['content'] == 'pending'
        else:
            assert isinstance(result, SkillRevisionConflictError)
    current = await other.get_skill(A, 'packet')
    if schedule == 'publish-first':
        assert current['revision'] == winner['revision']
        assert (await other.read_skill_resource(A, 'packet', 'references/current.txt'))['content'] == 'winner'
    else:
        assert current is None
    assert (await other.read_skill_resource(A, 'packet', 'references/current.txt', expected_revision=base))[
        'content'
    ] == 'base'
    assert (await other.get_skill(B, 'packet'))['revision'] == foreign
    for context, revision in ((B, base), (A, foreign)):
        with pytest.raises(SkillRevisionNotFoundError):
            await other.get_skill(context, 'packet', revision=revision)


@pytest.fixture
async def populated(repository):
    await repository.import_skill_zip(A, drafts.draft('preserved'), {})
    return repository


@pytest.mark.asyncio
@scaled_settings(max_examples=20, suppress_health_check=[HealthCheck.function_scoped_fixture], deadline=None)
@given(
    component=st.text(alphabet='abc雪012', min_size=1, max_size=12), prefix=st.sampled_from(['../', '/', 'dir/../../'])
)
async def test_invalid_names_and_resource_paths_preserve_publication(populated, component, prefix):
    # All examples use the same read-only publication.
    invalid = prefix + component
    with pytest.raises(ValueError, match='Skill name'):
        await populated.delete_skill(A, invalid)
    with pytest.raises(ValueError, match='skill package root'):
        await populated.read_skill_resource(A, 'packet', invalid)
    assert (await populated.read_skill_resource(A, 'packet', 'references/current.txt'))['content'] == 'preserved'


@pytest.fixture
def skill_names():
    return (f'trace-{i}' for i in count())


@pytest.mark.asyncio
@scaled_settings(max_examples=16, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(
    actions=st.lists(st.tuples(st.booleans(), st.sampled_from(['publish', 'stale', 'delete'])), min_size=2, max_size=8)
)
async def test_workspace_revision_sequences(repository, skill_names, actions):
    # A fresh name gives each example an empty registry and version history in both workspaces.
    name = next(skill_names)
    current = {}
    for i, (use_b, action) in enumerate(actions):
        context = B if use_b else A
        if action == 'publish':
            base = current.get(context.workspace_uuid)
            result = await repository.import_skill_zip(context, drafts.draft(str(i), name=name), {}, base_revision=base)
            assert result['revision'] != base
            current[context.workspace_uuid] = result['revision']
        elif action == 'stale':
            with pytest.raises(SkillRevisionConflictError):
                await repository.import_skill_zip(
                    context, drafts.draft(str(i), name=name), {}, base_revision='sha256:' + '0' * 64
                )
        elif context.workspace_uuid in current:
            await repository.delete_skill(context, name)
            del current[context.workspace_uuid]
        else:
            with pytest.raises(ValueError, match='not found'):
                await repository.delete_skill(context, name)
        for workspace in (A, B):
            row = await repository.get_skill(workspace, name)
            assert (row['revision'] if row else None) == current.get(workspace.workspace_uuid)
