import base64
import hashlib
import io
import zipfile
from types import SimpleNamespace

import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.skill.repository import SkillRepository, SkillRevisionConflictError, SkillRevisionListingUnavailable
from langbot_plugin.skill_store import SkillRevisionMismatchError


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


async def _binding(workspace_uuid, *, expected_generation):
    return SimpleNamespace(
        instance_uuid=_CONTEXT.instance_uuid,
        workspace_uuid=workspace_uuid,
        placement_generation=expected_generation,
    )


def _repository(tmp_path) -> SkillRepository:
    app = SimpleNamespace(
        workspace_service=SimpleNamespace(
            get_execution_binding=_binding,
        ),
        instance_config=SimpleNamespace(
            data={
                'skills': {'root': str(tmp_path / 'skill-store')},
                'box': {
                    'enabled': False,
                    'local': {
                        'host_root': str(tmp_path / 'box'),
                    },
                },
            }
        ),
    )
    return SkillRepository(app)


def test_repository_prefers_standalone_skill_root(tmp_path):
    repository = _repository(tmp_path)

    assert repository._store.root == str((tmp_path / 'skill-store').resolve())


def test_database_repository_requires_publication_capabilities(tmp_path, monkeypatch):
    from langbot_plugin.skill_store import SkillStore

    monkeypatch.delattr(SkillStore, 'restore_skill_publication', raising=False)
    app = SimpleNamespace(
        instance_config=SimpleNamespace(
            data={
                'skills': {'persistence': 'database', 'root': str(tmp_path / 'cache')},
            }
        )
    )
    with pytest.raises(ValueError, match='requires a compatible SDK'):
        SkillRepository(app)
    assert not (tmp_path / 'cache').exists()


def test_repository_locks_are_workspace_scoped(tmp_path):
    repository = _repository(tmp_path)

    first = repository._workspace_lock('workspace-a')
    assert repository._workspace_lock('workspace-a') is first
    assert repository._workspace_lock('workspace-b') is not first


@pytest.mark.asyncio
async def test_filesystem_retained_revision_listing_is_unavailable(tmp_path):
    repository = _repository(tmp_path)
    with pytest.raises(SkillRevisionListingUnavailable) as error:
        await repository.list_retained_revisions(_CONTEXT, 'demo', 25, None)
    assert error.value.error_code == 'skill_revision_listing_unavailable'
    assert error.value.status_code == 501
    assert not (tmp_path / 'skill-store').exists()


@pytest.mark.asyncio
async def test_filesystem_metadata_keeps_one_export_for_archive_reuse(tmp_path, monkeypatch):
    from langbot_plugin.skill_store import SkillStore

    repository = _repository(tmp_path)
    created = await repository.create_skill(_CONTEXT, {'name': 'packet', 'instructions': 'Retain archive bytes.'})
    export = SkillStore.export_skill_publication
    calls = []

    def counted_export(store, *args, **kwargs):
        calls.append((args, kwargs))
        return export(store, *args, **kwargs)

    monkeypatch.setattr(SkillStore, 'export_skill_publication', counted_export)
    package = await repository.get_skill_package(_CONTEXT, 'packet', created['revision'], metadata_only=True)
    assert len(calls) == 1
    assert package['content']
    assert package['size'] == len(package['content'])
    assert package['sha256'] == hashlib.sha256(package['content']).hexdigest()


def test_repository_defaults_to_data_skills_and_ignores_deprecated_box_local(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = SimpleNamespace(
        workspace_service=SimpleNamespace(get_execution_binding=_binding),
        instance_config=SimpleNamespace(
            data={
                'box': {
                    'local': {
                        'host_root': str(tmp_path / 'box'),
                        'skills_root': 'legacy-skills',
                    }
                }
            }
        ),
    )

    repository = SkillRepository(app)

    assert repository._store.root == str((tmp_path / 'data' / 'skills').resolve())


@pytest.mark.asyncio
async def test_repository_crud_and_reads_do_not_require_box(tmp_path):
    repository = _repository(tmp_path)

    created = await repository.create_skill(
        _CONTEXT,
        {
            'name': 'docs-only',
            'display_name': 'Docs only',
            'description': 'Read-only guidance',
            'instructions': 'Read references/guide.md.',
        },
    )
    await repository.write_skill_file(
        _CONTEXT,
        'docs-only',
        'references/guide.md',
        '# Guide\n\nNo execution needed.',
        base_revision=created['revision'],
    )

    skill = await repository.get_skill(_CONTEXT, 'docs-only', snapshot=True)
    assert skill is not None
    assert skill['revision'].startswith('sha256:')
    assert [item['name'] for item in await repository.list_skills(_CONTEXT)] == ['docs-only']

    listed = await repository.list_skill_resources(
        _CONTEXT,
        'docs-only',
        'references',
        expected_revision=skill['revision'],
    )
    assert listed['entries'][0]['path'] == 'references/guide.md'
    assert listed['entries'][0]['mime_type'] == 'text/markdown'

    resource = await repository.read_skill_resource(
        _CONTEXT,
        'docs-only',
        'references/guide.md',
        expected_revision=skill['revision'],
    )
    assert resource['content'].startswith('# Guide')
    assert resource['revision'] == skill['revision']


@pytest.mark.asyncio
async def test_repository_rejects_traversal_and_conflicting_update(tmp_path):
    repository = _repository(tmp_path)
    created = await repository.create_skill(
        _CONTEXT,
        {'name': 'safe', 'description': 'Safe', 'instructions': 'Use the reference.'},
    )
    first = await repository.write_skill_file(
        _CONTEXT,
        'safe',
        'reference.md',
        'first',
        base_revision=created['revision'],
    )
    skill = await repository.get_skill(_CONTEXT, 'safe', snapshot=True)
    assert skill is not None

    with pytest.raises(ValueError, match='stay within'):
        await repository.read_skill_resource(_CONTEXT, 'safe', '../secret.txt')

    second = await repository.write_skill_file(
        _CONTEXT,
        'safe',
        'reference.md',
        'second',
        base_revision=first['revision'],
    )
    pinned = await repository.read_skill_resource(
        _CONTEXT,
        'safe',
        'reference.md',
        expected_revision=skill['revision'],
    )
    assert pinned['content'] == 'first'
    with pytest.raises(SkillRevisionConflictError, match='changed since'):
        await repository.update_skill(
            _CONTEXT,
            'safe',
            {'instructions': 'stale'},
            base_revision=first['revision'],
        )
    assert second['revision'] != first['revision']


@pytest.mark.asyncio
async def test_repository_scopes_skills_by_workspace(tmp_path):
    repository = _repository(tmp_path)
    other_context = ExecutionContext(
        instance_uuid='instance-a',
        workspace_uuid='workspace-b',
        placement_generation=1,
    )

    await repository.create_skill(_CONTEXT, {'name': 'private', 'instructions': 'A'})

    assert [skill['name'] for skill in await repository.list_skills(_CONTEXT)] == ['private']
    assert await repository.list_skills(other_context) == []


@pytest.mark.asyncio
async def test_repository_rejects_stale_workspace_placement(tmp_path):
    repository = _repository(tmp_path)

    async def stale_binding(workspace_uuid, *, expected_generation):
        return SimpleNamespace(
            instance_uuid=_CONTEXT.instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=expected_generation + 1,
        )

    repository.ap.workspace_service.get_execution_binding = stale_binding
    with pytest.raises(ValueError, match='stale Workspace placement'):
        await repository.list_skills(_CONTEXT)


@pytest.mark.asyncio
async def test_repository_imports_only_from_the_fenced_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    repository = _repository(tmp_path)
    namespace = repository._namespace(_CONTEXT)
    source = tmp_path / 'data' / 'box' / 'default' / 'tenants' / namespace / 'draft'
    source.mkdir(parents=True)
    (source / 'SKILL.md').write_text(
        '---\nname: draft\ndescription: Draft skill\n---\n\nFollow the guide.',
        encoding='utf-8',
    )
    (source / 'guide.md').write_text('Imported resource', encoding='utf-8')

    scanned = await repository.scan_skill_directory(_CONTEXT, str(source))
    imported = await repository.import_skill_directory(
        _CONTEXT,
        str(source),
        {
            'name': scanned['name'],
            'display_name': scanned['display_name'],
            'description': scanned['description'],
            'instructions': scanned['instructions'],
        },
    )

    assert imported['name'] == 'draft'
    resource = await repository.read_skill_file(_CONTEXT, 'draft', 'guide.md')
    assert resource['content'] == 'Imported resource'

    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'SKILL.md').write_text('Outside', encoding='utf-8')
    with pytest.raises(ValueError, match='trusted source root'):
        await repository.scan_skill_directory(_CONTEXT, str(outside))


@pytest.mark.asyncio
async def test_existing_run_keeps_v1_while_new_run_resolves_v2(tmp_path):
    from langbot.pkg.provider.tools.loaders import skill as skill_loader

    repository = _repository(tmp_path)
    created = await repository.create_skill(
        _CONTEXT,
        {'name': 'runner', 'instructions': 'Run scripts/main.py'},
    )
    v1_write = await repository.write_skill_file(
        _CONTEXT,
        'runner',
        'scripts/main.py',
        "print('v1')",
        base_revision=created['revision'],
    )
    v1 = await repository.get_skill(_CONTEXT, 'runner', snapshot=True)
    old_run = SimpleNamespace(variables={})
    skill_loader.register_activated_skill(old_run, v1)

    await repository.write_skill_file(
        _CONTEXT,
        'runner',
        'scripts/main.py',
        "print('v2')",
        base_revision=v1_write['revision'],
    )
    v2 = await repository.get_skill(_CONTEXT, 'runner', snapshot=True)
    new_run = SimpleNamespace(variables={})
    skill_loader.register_activated_skill(new_run, v2)

    old_resource = await repository.read_skill_resource(
        _CONTEXT,
        'runner',
        'scripts/main.py',
        expected_revision=v1['revision'],
    )
    new_resource = await repository.read_skill_resource(
        _CONTEXT,
        'runner',
        'scripts/main.py',
        expected_revision=v2['revision'],
    )
    old_activated = skill_loader.get_activated_skills(old_run)['runner']
    new_activated = skill_loader.get_activated_skills(new_run)['runner']

    assert old_resource['content'] == "print('v1')"
    assert new_resource['content'] == "print('v2')"
    assert old_activated['revision'] == v1['revision']
    assert new_activated['revision'] == v2['revision']
    assert old_activated['revision'] != new_activated['revision']


@pytest.mark.asyncio
async def test_deleted_skill_can_restore_exact_recoverable_run_revision(tmp_path):
    repository = _repository(tmp_path)
    published = await repository.create_skill(
        _CONTEXT,
        {'name': 'recoverable', 'instructions': 'Pinned instructions'},
    )
    await repository.delete_skill(_CONTEXT, 'recoverable')
    restored = await repository.get_skill(_CONTEXT, 'recoverable', snapshot=True, revision=published['revision'])
    assert restored['revision'] == published['revision']
    assert restored['instructions'] == 'Pinned instructions'


_PNG = (
    b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89'
    b'\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82'
)


def _zip_files(files: dict[str, bytes | str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data.encode('utf-8') if isinstance(data, str) else data)
    return buf.getvalue()


async def _package_with_binary(repository, tmp_path) -> tuple[str, str]:
    """Publish a skill holding a real PNG and a PDF, return (revision, skill)."""

    archive = _zip_files(
        {
            'SKILL.md': '---\nname: media\ndescription: d\n---\n\nUse the assets.\n',
            'assets/diagram.png': _PNG,
            'assets/spec.pdf': b'%PDF-1.4\n%%EOF\n',
        }
    )
    skill = await repository.import_skill_zip(
        _CONTEXT,
        archive,
        {'name': 'media', 'description': 'd'},
    )
    return skill['revision'], skill


@pytest.mark.asyncio
async def test_binary_resources_are_read_only_when_generated(tmp_path):
    """The UTF-8 gap from #2775: reading a PNG must not be a UTF-8 error."""

    repository = _repository(tmp_path)
    revision, _ = await _package_with_binary(repository, tmp_path)

    with pytest.raises(ValueError, match='not valid UTF-8'):
        await repository._call(_CONTEXT, 'read_skill_resource', 'media', 'assets/diagram.png')

    resource = await repository.read_skill_resource(
        _CONTEXT,
        'media',
        'assets/diagram.png',
        expected_revision=revision,
    )

    assert resource['encoding'] == 'base64'
    assert base64.b64decode(resource['content']) == _PNG
    assert resource['size'] == len(_PNG)
    assert resource['mime_type'] == 'image/png'
    assert resource['revision'] == revision
    assert resource['sha256'] == hashlib.sha256(_PNG).hexdigest()


@pytest.mark.asyncio
async def test_binary_resource_requires_activation_and_pins_revision(tmp_path):
    repository = _repository(tmp_path)
    first_revision, _ = await _package_with_binary(repository, tmp_path)

    with pytest.raises(SkillRevisionMismatchError):
        await repository.read_skill_resource(
            _CONTEXT,
            'media',
            'assets/diagram.png',
            expected_revision='sha256:not-a-revision',
        )

    # A later publication must not change the bytes an existing run resolves.
    updated_archive = _zip_files(
        {
            'SKILL.md': '---\nname: media\ndescription: d\n---\n\nUse the assets.\n',
            'assets/diagram.png': _PNG + b'tail',
        }
    )
    updated = await repository.import_skill_zip(
        _CONTEXT,
        updated_archive,
        {'name': 'media', 'description': 'd'},
        base_revision=first_revision,
    )

    pinned = await repository.read_skill_resource(
        _CONTEXT,
        'media',
        'assets/diagram.png',
        expected_revision=first_revision,
    )
    current = await repository.read_skill_resource(
        _CONTEXT,
        'media',
        'assets/diagram.png',
        expected_revision=updated['revision'],
    )

    assert base64.b64decode(pinned['content']) == _PNG
    assert base64.b64decode(current['content']) == _PNG + b'tail'


@pytest.mark.asyncio
async def test_binary_resource_rejects_escape_missing_and_oversized(tmp_path):
    repository = _repository(tmp_path)
    revision, _ = await _package_with_binary(repository, tmp_path)

    with pytest.raises(ValueError, match='stay within'):
        await repository.read_skill_resource(
            _CONTEXT,
            'media',
            '../secret.png',
            expected_revision=revision,
        )
    with pytest.raises(ValueError, match='not found'):
        await repository.read_skill_resource(
            _CONTEXT,
            'media',
            'assets/missing.png',
            expected_revision=revision,
        )
    with pytest.raises(ValueError, match='read limit'):
        await repository.read_skill_resource_bytes(
            _CONTEXT,
            'media',
            'assets/diagram.png',
            expected_revision=revision,
            max_bytes=4,
        )


@pytest.mark.asyncio
async def test_text_resources_keep_the_string_contract(tmp_path):
    repository = _repository(tmp_path)
    revision, _ = await _package_with_binary(repository, tmp_path)

    text = await repository.read_skill_resource(
        _CONTEXT,
        'media',
        'SKILL.md',
        expected_revision=revision,
    )

    assert text['content'].startswith('---')
    assert 'encoding' not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('resource_path', 'body'),
    [
        ('assets/cfg.yaml', 'name: cfg\nport: 8080\n'),
        # Python 3.12 reports "application/yaml" for .yaml while the classifier
        # listed only the older "application/x-yaml".
        ('LICENSE', 'Apache License\nVersion 2.0\n'),
        # No extension and no mime type at all.
        ('Makefile', 'test:\n\tpytest -q\n'),
        ('Dockerfile', 'FROM python:3.12\n'),
        # An extension that lies: text bytes under a binary-ish name.
        ('assets/data.png', 'just text, not a png\n'),
    ],
)
async def test_text_with_unknown_or_wrong_mime_stays_text(tmp_path, resource_path, body):
    """Decode as text first; only fall back to base64 when the bytes are not UTF-8.

    Guessing from the extension alone mis-delivered YAML on 3.12 and anything
    without a known mime type, handing back base64 for plain text.
    """

    repository = _repository(tmp_path)
    archive = _zip_files(
        {
            'SKILL.md': '---\nname: mixed\ndescription: d\n---\n',
            resource_path: body,
        }
    )
    skill = await repository.import_skill_zip(_CONTEXT, archive, {'name': 'mixed', 'description': 'd'})

    resource = await repository.read_skill_resource(
        _CONTEXT,
        'mixed',
        resource_path,
        expected_revision=skill['revision'],
    )

    assert 'encoding' not in resource
    assert resource['content'] == body


@pytest.mark.asyncio
async def test_real_binary_still_falls_back_to_base64(tmp_path):
    """The text-first attempt must not turn a real PNG into mojibake."""

    repository = _repository(tmp_path)
    revision, _ = await _package_with_binary(repository, tmp_path)

    resource = await repository.read_skill_resource(
        _CONTEXT,
        'media',
        'assets/diagram.png',
        expected_revision=revision,
    )

    assert resource['encoding'] == 'base64'
    assert base64.b64decode(resource['content']) == _PNG


@pytest.mark.asyncio
async def test_binary_read_holds_the_placement_fence(tmp_path):
    """A stale placement must not serve bytes the text path would refuse."""

    repository = _repository(tmp_path)
    revision, _ = await _package_with_binary(repository, tmp_path)

    async def stale_binding(workspace_uuid, *, expected_generation):
        return SimpleNamespace(
            instance_uuid=_CONTEXT.instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=expected_generation + 1,
        )

    repository.ap.workspace_service.get_execution_binding = stale_binding

    with pytest.raises(ValueError, match='stale Workspace placement'):
        await repository.read_skill_resource(_CONTEXT, 'media', 'assets/diagram.png', expected_revision=revision)
    with pytest.raises(ValueError, match='stale Workspace placement'):
        await repository.read_skill_resource_bytes(_CONTEXT, 'media', 'assets/diagram.png', expected_revision=revision)


@pytest.mark.asyncio
async def test_extensionless_and_yaml_files_stay_text(tmp_path):
    """Formatting by extension alone misclassifies real text (#2775 review).

    `LICENSE` has no mime type at all and Python answers `application/yaml`
    where the code's table says `application/x-yaml`; both must still reach the
    UTF-8 path instead of becoming base64.
    """

    repository = _repository(tmp_path)
    archive = _zip_files(
        {
            'SKILL.md': '---\nname: txt\ndescription: d\n---\n',
            'LICENSE': 'MIT License\n',
            'assets/cfg.yaml': 'a: 1\n',
        }
    )
    skill = await repository.import_skill_zip(_CONTEXT, archive, {'name': 'txt', 'description': 'd'})

    for path, expected in (('LICENSE', 'MIT License\n'), ('assets/cfg.yaml', 'a: 1\n')):
        resource = await repository.read_skill_resource(_CONTEXT, 'txt', path, expected_revision=skill['revision'])
        assert 'encoding' not in resource, path
        assert resource['content'] == expected, path
