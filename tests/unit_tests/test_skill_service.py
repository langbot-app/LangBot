import io
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

import httpx
import pytest

from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.skill import SkillService
from langbot.pkg.skill.repository import SkillRepository


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
)


def _workspace_service():
    return SimpleNamespace(get_execution_binding=AsyncMock(return_value=_CONTEXT))


class TestSkillRepositoryBoundary:
    """Skill management and reads remain available without Box execution."""

    @staticmethod
    def _ap_with_repository():
        repository = SimpleNamespace(
            list_skills=AsyncMock(
                return_value=[
                    {
                        'name': 'x',
                        'instructions': 'Do work',
                        'metadata': {'license': 'Apache-2.0'},
                    }
                ]
            ),
            get_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Do work', 'revision': 'sha256:x'}),
            create_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Do work', 'revision': 'sha256:v1'}),
            update_skill=AsyncMock(return_value={'name': 'x', 'instructions': 'Updated', 'revision': 'sha256:v2'}),
            delete_skill=AsyncMock(),
            read_skill_file=AsyncMock(return_value={'path': 'a.txt', 'content': 'hello'}),
            write_skill_file=AsyncMock(return_value={'path': 'a.txt', 'revision': 'sha256:v3'}),
        )
        return SimpleNamespace(
            skill_mgr=SimpleNamespace(reload_skills=AsyncMock()),
            workspace_service=_workspace_service(),
            box_service=SimpleNamespace(available=False, enabled=False),
            skill_repository=repository,
        )

    @pytest.mark.asyncio
    async def test_list_and_read_work_when_box_disabled(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        assert await service.list_skills(_CONTEXT) == [
            {
                'name': 'x',
                'metadata': {'license': 'Apache-2.0'},
                'instructions': 'Do work',
            }
        ]
        assert await service.read_skill_file(_CONTEXT, 'x', 'a.txt') == {
            'path': 'a.txt',
            'content': 'hello',
        }
        ap.skill_repository.read_skill_file.assert_awaited_once_with(_CONTEXT, 'x', 'a.txt')

    @pytest.mark.asyncio
    async def test_create_update_and_write_work_when_box_disabled(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        await service.create_skill(_CONTEXT, {'name': 'x'})
        await service.update_skill(
            _CONTEXT,
            'x',
            {'instructions': 'Updated', 'base_revision': 'sha256:v1'},
        )
        await service.write_skill_file(
            _CONTEXT,
            'x',
            'a.txt',
            'hello',
            base_revision='sha256:v2',
        )

        ap.skill_repository.create_skill.assert_awaited_once_with(_CONTEXT, {'name': 'x'})
        ap.skill_repository.update_skill.assert_awaited_once_with(
            _CONTEXT,
            'x',
            {'instructions': 'Updated'},
            base_revision='sha256:v1',
        )
        ap.skill_repository.write_skill_file.assert_awaited_once_with(
            _CONTEXT,
            'x',
            'a.txt',
            'hello',
            base_revision='sha256:v2',
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize('payload', [None, [], 'x', 123])
    async def test_create_and_update_reject_non_object_payloads(self, payload):
        service = SkillService(self._ap_with_repository())

        with pytest.raises(ValueError, match='JSON object required'):
            await service.create_skill(_CONTEXT, payload)
        with pytest.raises(ValueError, match='JSON object required'):
            await service.update_skill(_CONTEXT, 'x', payload)

    @pytest.mark.asyncio
    async def test_get_skill_returns_repository_revision(self):
        ap = self._ap_with_repository()
        service = SkillService(ap)

        skill = await service.get_skill(_CONTEXT, 'x')

        assert skill['revision'] == 'sha256:x'
        ap.skill_repository.get_skill.assert_awaited_once_with(_CONTEXT, 'x')

    @pytest.mark.asyncio
    async def test_missing_repository_is_explicit(self):
        service = SkillService(
            SimpleNamespace(
                skill_mgr=SimpleNamespace(reload_skills=AsyncMock()),
                workspace_service=_workspace_service(),
            )
        )
        with pytest.raises(ValueError, match='repository is not initialised'):
            await service.create_skill(_CONTEXT, {'name': 'x'})


class TestGithubSkillArchiveLimits:
    @staticmethod
    def _service() -> SkillService:
        return SkillService(SimpleNamespace())

    @pytest.mark.asyncio
    async def test_download_rejects_declared_oversized_archive(self, monkeypatch):
        import langbot.pkg.api.http.service.skill as skill_module

        real_client = httpx.AsyncClient

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={'content-length': str(10 * 1024 * 1024 + 1)},
                content=b'',
                request=request,
            )

        monkeypatch.setattr(
            skill_module.httpx,
            'AsyncClient',
            lambda **_kwargs: real_client(transport=httpx.MockTransport(handler)),
        )

        with pytest.raises(ValueError, match='compressed size limit'):
            await self._service()._download_github_asset('https://codeload.github.com/o/r/zip/main')

    def test_copy_rejects_high_compression_ratio_before_extracting(self):
        source_buffer = io.BytesIO()
        with zipfile.ZipFile(source_buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('repo-main/skill/SKILL.md', b'---\nname: safe\n---\n')
            archive.writestr('repo-main/skill/bomb.bin', b'0' * (1024 * 1024))

        source_buffer.seek(0)
        target_buffer = io.BytesIO()
        with (
            zipfile.ZipFile(source_buffer, 'r') as source_zip,
            zipfile.ZipFile(target_buffer, 'w', zipfile.ZIP_DEFLATED) as target_zip,
        ):
            with pytest.raises(ValueError, match='compression-ratio limit'):
                self._service()._copy_github_skill_directory_to_zip(
                    source_zip,
                    target_zip,
                    'repo-main/skill',
                    'safe',
                )


@pytest.fixture
def upload_service(tmp_path):
    ap = SimpleNamespace(
        workspace_service=_workspace_service(),
        instance_config=SimpleNamespace(data={'skills': {'root': str(tmp_path / 'skills')}}),
    )
    ap.skill_repository = SkillRepository(ap)
    return SkillService(ap)


def _skill_zip(manifest, *resources):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr(zipfile.ZipInfo('sample/SKILL.md'), manifest)
        for name, content in resources:
            archive.writestr(zipfile.ZipInfo(name), content)
    return buffer.getvalue()


def _manifest(description):
    return f'---\nname: sample\ndescription: {description}\n---\n\nRead the guide.'


@pytest.mark.asyncio
async def test_zip_upload_previews_then_publishes_at_description_limit(upload_service):
    description = 'x' * 1024
    archive = _skill_zip(_manifest(description), ('sample/guide.txt', 'Verified resource.'))
    upload = {'filename': 'bundle.zip', 'file_bytes': archive}

    preview = await upload_service.preview_install_from_zip_upload(_CONTEXT, **upload)
    assert [(item['name'], item['description']) for item in preview] == [('sample', description)]
    assert await upload_service.list_skills(_CONTEXT) == []

    installed = await upload_service.install_from_zip_upload(_CONTEXT, **upload)
    assert [(item['name'], item['instructions']) for item in installed] == [('sample', 'Read the guide.')]
    current = await upload_service.get_skill(_CONTEXT, 'sample')
    assert current['description'] == description
    assert current['revision'] == installed[0]['revision']
    resource = await upload_service.read_skill_file(_CONTEXT, 'sample', 'guide.txt')
    assert resource['content'] == 'Verified resource.'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('archive', 'reason'),
    [
        pytest.param(b'plain text', r'valid \.zip archive', id='malformed-archive'),
        pytest.param(_skill_zip(b'\xff'), 'not valid UTF-8', id='non-utf8-manifest'),
        pytest.param(_skill_zip('---\n- sample\n---\nBody.'), 'must declare a frontmatter name', id='yaml-sequence'),
        pytest.param(_skill_zip(_manifest('x' * 1025)), 'description cannot exceed 1024', id='description-over-limit'),
        pytest.param(_skill_zip(_manifest('Sample'), ('../', b'')), 'unsafe path', id='parent-directory'),
        pytest.param(
            _skill_zip(_manifest('Sample'), ('sample/guide.txt', 'one'), ('sample/./guide.txt', 'two')),
            'duplicate path',
            id='duplicate-destination',
        ),
    ],
)
async def test_invalid_zip_is_rejected_by_preview_and_install(upload_service, archive, reason):
    upload = {'filename': 'bundle.zip', 'file_bytes': archive}
    for operation in (upload_service.preview_install_from_zip_upload, upload_service.install_from_zip_upload):
        with pytest.raises(ValueError, match=reason):
            await operation(_CONTEXT, **upload)
        assert await upload_service.list_skills(_CONTEXT) == []
