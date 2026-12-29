"""Check Skill publication and selection against the original resource bytes."""

import base64
import hashlib
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import zipfile

from hypothesis import example, given, strategies as st
import pytest

from langbot.pkg.api.http.service.skill import SkillService
from langbot.pkg.skill.repository import SkillRevisionNotFoundError
from tests.daily.semantic import semantic_examples
from tests.unit_tests.api.test_skill_package_publish import CONTEXT
from tests.unit_tests.test_skill_repository import _repository, _zip_files

pytestmark = pytest.mark.daily_semantic


def _entry(name='packet'):
    return f'---\nname: {name}\ndescription: Resource lookup\n---\nRead the attached files.\n'


def _assert_resources(package, expected):
    with zipfile.ZipFile(io.BytesIO(package['content'])) as archive:
        assert sorted(archive.namelist()) == sorted(['SKILL.md', *expected])
        assert {path: archive.read(path) for path in expected} == expected


trees = st.dictionaries(
    st.sampled_from(['assets/one.bin', 'references/one.bin', 'assets/data/表.txt', 'references/index.md']),
    st.binary(max_size=48),
)


@pytest.mark.contract('semantic_skill_preview')
@semantic_examples
@given(before=trees, after=trees)
@example(
    before={'assets/one.bin': b'ab', 'references/one.bin': b'old', 'references/index.md': b''},
    after={'assets/one.bin': b'ba', 'assets/data/表.txt': b'new', 'references/index.md': b''},
)
@example(before={}, after={})
async def test_discarded_preview_never_enters_history_and_next_plan_matches_the_file_diff(before, after):
    with TemporaryDirectory() as root:
        repo = _repository(Path(root))
        repo.ap.skill_repository = repo
        service = SkillService(repo.ap)
        initial = await repo.import_skill_zip(CONTEXT, _zip_files({'SKILL.md': _entry(), **before}), {})
        base = initial['revision']

        # The user abandons a preview, then prepares another edit against the original.
        abandoned = _zip_files({'SKILL.md': _entry(), 'assets/discarded.bin': b'draft'})
        draft = await service.preview_skill_package(CONTEXT, 'packet', abandoned, base)
        assert draft['dry_run']
        with pytest.raises(SkillRevisionNotFoundError):
            await repo.get_skill(CONTEXT, 'packet', revision=draft['proposed_revision'])
        _assert_resources(await service.get_skill_package(CONTEXT, 'packet'), before)

        candidate = _zip_files({'SKILL.md': _entry(), **after})
        plan = await service.preview_skill_package(CONTEXT, 'packet', candidate, base)
        assert plan['changes'] == {
            'added': sorted(path for path in after if path not in before),
            'modified': sorted(path for path in after if path in before and before[path] != after[path]),
            'deleted': sorted(path for path in before if path not in after),
        }
        assert (plan['proposed_revision'] == base) == (before == after)
        published = await service.publish_skill_package(CONTEXT, 'packet', candidate, base)
        assert not published['dry_run']
        assert published['skill']['revision'] == plan['proposed_revision']
        _assert_resources(await service.get_skill_package(CONTEXT, 'packet'), after)


@pytest.mark.contract('semantic_skill_history')
@semantic_examples
@given(payload=st.binary(max_size=64), versions=st.lists(st.integers(0, 4), min_size=1, max_size=5))
@example(payload=b'\x00\xff', versions=[2, 0, 2, 1])
async def test_reopening_and_republishing_old_packages_preserves_every_pinned_resource(payload, versions):
    with TemporaryDirectory() as root:
        repo = _repository(Path(root))
        history = {}
        base = None
        for version in [0, 1, *versions]:
            # Same paths and lengths across versions, with text and binary suffixes deliberately reversed.
            resources = {
                'assets/item.txt': b'\xff' + bytes([version]) + payload,
                'references/item.bin': f'第{version}版'.encode(),
            }
            archive = _zip_files({'SKILL.md': _entry(), **resources})
            skill = await repo.import_skill_zip(CONTEXT, archive, {}, base_revision=base)
            base = skill['revision']
            if version in history:
                assert base == history[version][0]
            history[version] = (base, resources)

        assert len({revision for revision, _ in history.values()}) == len(history)
        reopened = _repository(Path(root))
        assert (await reopened.get_skill(CONTEXT, 'packet'))['revision'] == base
        for revision, resources in history.values():
            package = await reopened.get_skill_package(CONTEXT, 'packet', revision)
            assert package['revision'] == revision
            _assert_resources(package, resources)
            for path, expected in resources.items():
                resource = await reopened.read_skill_resource(CONTEXT, 'packet', path, expected_revision=revision)
                assert resource['revision'] == revision
                if path.endswith('.txt'):
                    assert resource['encoding'] == 'base64'
                    assert base64.b64decode(resource['content'], validate=True) == expected
                    assert resource['sha256'] == hashlib.sha256(expected).hexdigest()
                else:
                    assert resource['content'] == expected.decode()


sources = {'docs/alpha': 'alpha', 'docs/beta': 'beta', 'tools/alpha-kit': 'alpha-kit', 'tools/delta': 'delta'}
source = st.sampled_from(list(sources))


@pytest.mark.contract('semantic_skill_selection')
@semantic_examples
@given(selected=st.lists(source, max_size=6), legacy=source, payload=st.binary(max_size=32))
@example(selected=['tools/delta', 'docs/beta', 'tools/delta'], legacy='docs/alpha', payload=b'')
async def test_multi_skill_archive_installs_only_selected_sources_once_in_request_order(selected, legacy, payload):
    members = {}
    for path, name in sources.items():
        members[f'release/{path}/SKILL.md'] = _entry(name)
        members[f'release/{path}/assets/item.bin'] = name.encode() + payload
    bundle = _zip_files(members)
    with TemporaryDirectory() as root:
        repo = _repository(Path(root))
        previews = await repo.preview_skill_zip(CONTEXT, bundle, 'release.zip')
        assert {item['source_path']: item['name'] for item in previews} == sources
        assert await repo.list_skills(CONTEXT) == []
        installed = await repo.install_skill_zip(
            CONTEXT, bundle, 'release.zip', source_paths=[f'/{path}/' for path in selected], source_path=legacy
        )
        expected = [sources[path] for path in dict.fromkeys([*selected, legacy])]
        assert [item['name'] for item in installed] == expected
        assert sorted(item['name'] for item in await repo.list_skills(CONTEXT)) == sorted(expected)
        for name in expected:
            package = await repo.get_skill_package(CONTEXT, name)
            _assert_resources(package, {'assets/item.bin': name.encode() + payload})
