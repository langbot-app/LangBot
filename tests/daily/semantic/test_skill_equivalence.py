"""The same resource edit should reach agents through both publication APIs."""

from tempfile import TemporaryDirectory

from hypothesis import example, given, strategies as st
import pytest

from tests.daily.semantic import semantic_examples
from tests.daily.semantic.test_skill_sequences import OWNER, PATH, _agent_read, _catalog, _package

pytestmark = pytest.mark.daily_semantic


async def _edit(before, after, *, replace):
    with TemporaryDirectory() as root:
        async with _catalog(root, initialize=True) as service:
            first = await service.import_skill_zip(OWNER, file_bytes=_package(before), data={})
            revision = first['revision']
            assert await _agent_read(service, 'existing', start=True) == (revision, before)
            if replace:
                result = await service.publish_skill_package(OWNER, 'packet', _package(after), revision)
                current = result['skill']['revision']
            else:
                result = await service.write_skill_file(OWNER, 'packet', PATH, after, base_revision=revision)
                current = result['revision']
            assert (revision == current) == (before == after)
        async with _catalog(root) as reopened:
            assert await _agent_read(reopened, 'existing') == (revision, before)
            assert await _agent_read(reopened, 'new', start=True) == (current, after)
            package = await reopened.get_skill_package(OWNER, 'packet')
            assert package['revision'] == current
            return current, package['manifest'], package['content']


labels = st.text(alphabet='ab 说明😀\n', min_size=1, max_size=12)


@pytest.mark.contract('semantic_skill_edit_equivalence')
@semantic_examples
@given(before=labels, after=labels)
@example(before='ab', after='ba')
@example(before='说明', after='说明')
async def test_resource_edit_and_full_replacement_publish_the_same_agent_view(before, after):
    direct = await _edit(before, after, replace=False)
    assert await _edit(before, after, replace=True) == direct
