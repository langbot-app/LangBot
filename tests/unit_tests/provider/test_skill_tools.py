"""Unit tests for SkillManager cache, Skill path helpers, SkillToolLoader, and NativeToolLoader skill paths."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from types import SimpleNamespace
from typing import Any

import pytest

from langbot.pkg.agent.runner.run_context import run_context
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.provider.tools.loaders.native import NativeToolLoader
from langbot.pkg.provider.tools.loaders.skill import (
    ACTIVATED_SKILLS_KEY,
    PIPELINE_BOUND_SKILLS_KEY,
    build_skill_session_id,
    get_visible_skills,
    register_activated_skill,
    resolve_virtual_skill_path,
    wrap_skill_command_with_python_env,
)
from langbot.pkg.provider.tools.loaders.skill_authoring import (
    ACTIVATE_SKILL_TOOL_NAME,
    REGISTER_SKILL_TOOL_NAME,
    SkillToolLoader,
)
from langbot.pkg.provider.tools.toolmgr import ToolManager
from langbot.pkg.skill.manager import SkillManager
from langbot.pkg.telemetry import trace as telemetry_trace
from langbot_plugin.box.errors import BoxValidationError
from tests.unit_tests.telemetry.test_trace import make_counters
from tests.utils.box import bind_run, make_binding


_CONTEXT = ExecutionContext(
    instance_uuid='instance-a',
    workspace_uuid='workspace-a',
    placement_generation=1,
    query_uuid='query-a',
)


def _make_query(*, variables: dict[str, Any] | None = None, **kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(
        query_id=kwargs.pop('query_id', 'query-a'),
        query_uuid=kwargs.pop('query_uuid', 'query-a'),
        instance_uuid=kwargs.pop('instance_uuid', _CONTEXT.instance_uuid),
        workspace_uuid=kwargs.pop('workspace_uuid', _CONTEXT.workspace_uuid),
        placement_generation=kwargs.pop('placement_generation', _CONTEXT.placement_generation),
        variables={} if variables is None else variables,
        **kwargs,
    )


def _make_bound_query(**kwargs: Any) -> SimpleNamespace:
    query = _make_query(**kwargs)
    bind_run(run_context(query), make_binding('run-a', 'skill-box', {}, 'run-a'))
    return query


def _make_skill_data(
    name: str = 'test-skill',
    instructions: str = 'Do something',
    package_root: str = '',
    entry_file: str = 'SKILL.md',
    **kwargs: Any,
) -> dict[str, Any]:
    return {
        'name': name,
        'display_name': kwargs.pop('display_name', name),
        'description': kwargs.pop('description', f'Description of {name}'),
        'instructions': instructions,
        'package_root': package_root,
        'manifest_path': kwargs.pop('manifest_path', ''),
        'entry_file': entry_file,
        'revision': kwargs.pop('revision', 'sha256:' + '1' * 64),
        **kwargs,
    }


class _InMemorySkillRepository:
    def __init__(
        self,
        skills: list[dict[str, Any]] | None = None,
        *,
        get_sequence: list[dict[str, Any] | None] | None = None,
        resources: dict[str, Any] | None = None,
        file_contents: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self.skills = list(skills or [])
        self._get_sequence = list(get_sequence) if get_sequence is not None else None
        self.resources = resources if resources is not None else {'entries': [], 'truncated': False}
        self.file_contents = dict(file_contents or {})
        self.list_calls: list[ExecutionContext] = []
        self.resource_list_calls: list[tuple[ExecutionContext, str, str, str | None]] = []
        self.resource_read_calls: list[tuple[ExecutionContext, str, str, str | None, int | None]] = []

    async def list_skills(self, context: ExecutionContext) -> list[dict[str, Any]]:
        self.list_calls.append(context)
        return [dict(item) for item in self.skills]

    async def get_skill(
        self,
        context: ExecutionContext,
        name: str,
        *,
        snapshot: bool = False,
        revision: str | None = None,
    ) -> dict[str, Any] | None:
        if self._get_sequence is not None:
            return dict(self._get_sequence.pop(0))
        for item in self.skills:
            if item['name'] == name:
                return dict(item)
        return None

    async def list_skill_resources(
        self,
        context: ExecutionContext,
        name: str,
        path: str = '.',
        *,
        expected_revision: str | None = None,
    ) -> dict[str, Any]:
        self.resource_list_calls.append((context, name, path, expected_revision))
        return dict(self.resources)

    async def read_skill_resource(
        self,
        context: ExecutionContext,
        name: str,
        path: str,
        *,
        expected_revision: str | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        self.resource_read_calls.append((context, name, path, expected_revision, max_bytes))
        return dict(self.file_contents[path])


class _FakeBoxService:
    def __init__(
        self,
        *,
        available: bool = True,
        sandbox_available: bool = True,
        backend_status: dict[str, Any] | None = None,
        export_archive: bytes = b'PK\x03\x04demo-archive',
        exec_result: dict[str, Any] | None = None,
        file_op_result: dict[str, Any] | None = None,
        forbid_exec: bool = False,
    ) -> None:
        self.available = available
        self.enabled = available
        self.sandbox_available = sandbox_available
        self._backend_status = backend_status
        self.export_archive = export_archive
        self.exec_result = exec_result if exec_result is not None else {'ok': True}
        self.file_op_result = file_op_result if file_op_result is not None else {'ok': True}
        self.forbid_exec = forbid_exec
        self.export_calls: list[tuple[Any, str]] = []
        self.exec_calls: list[tuple[dict[str, Any], dict[str, Any]]] = []
        self.file_op_calls: list[Any] = []

    async def is_workspace_sandbox_available(self, context: ExecutionContext) -> bool:
        return self.sandbox_available

    async def require_workspace_sandbox(self, context: ExecutionContext) -> ExecutionContext:
        return context

    async def get_backend_status(self) -> dict[str, Any]:
        if self._backend_status is not None:
            return self._backend_status
        return {'backend': {'name': 'docker', 'available': self.available}}

    async def export_skill_draft(self, query: Any, path: str) -> bytes:
        self.export_calls.append((query, path))
        return self.export_archive

    async def execute_tool(self, parameters: dict[str, Any], query: Any, **kwargs: Any) -> dict[str, Any]:
        if self.forbid_exec:
            raise AssertionError('must read via skill_repository')
        self.exec_calls.append((dict(parameters), dict(kwargs)))
        return dict(self.exec_result)

    async def execute_file_operation(self, request: Any, query: Any) -> dict[str, Any]:
        self.file_op_calls.append(request)
        return dict(self.file_op_result)


class _FakeSkillService:
    def __init__(self, returned_skill: dict[str, Any]) -> None:
        self.returned_skill = returned_skill
        self.import_calls: list[dict[str, Any]] = []

    async def import_skill_zip(
        self,
        context: ExecutionContext,
        *,
        file_bytes: bytes,
        data: dict[str, Any],
        base_revision: str | None = None,
    ) -> dict[str, Any]:
        self.import_calls.append(
            {
                'context': context,
                'file_bytes': file_bytes,
                'data': dict(data),
                'base_revision': base_revision,
            }
        )
        return dict(self.returned_skill)


def _make_ap(
    *,
    repository: _InMemorySkillRepository | None = None,
    box_service: Any = None,
    skill_service: _FakeSkillService | None = None,
) -> SimpleNamespace:
    ap = SimpleNamespace(
        logger=logging.getLogger('tests.unit_tests.provider.test_skill_tools'),
    )
    if repository is not None:
        ap.skill_repository = repository
    if box_service is not None:
        ap.box_service = box_service
    if skill_service is not None:
        ap.skill_service = skill_service
    return ap


async def _loaded_skill_manager(
    ap: SimpleNamespace,
    skills: list[dict[str, Any]],
) -> SkillManager:
    if not hasattr(ap, 'skill_repository'):
        ap.skill_repository = _InMemorySkillRepository(skills)
    mgr = SkillManager(ap)
    await mgr.reload_skills(_CONTEXT)
    ap.skill_mgr = mgr
    return mgr


class TestSkillManagerCache:
    """SkillManager caches the Core-owned SkillRepository catalog."""

    @pytest.mark.asyncio
    async def test_reload_and_refresh_report_cache_presence_without_box(self):
        repository = _InMemorySkillRepository(
            [
                _make_skill_data(name='alpha', package_root='/skills/alpha'),
                _make_skill_data(name='beta', package_root='/skills/beta'),
            ]
        )
        ap = _make_ap(repository=repository, box_service=SimpleNamespace(available=False, enabled=False))
        mgr = SkillManager(ap)

        assert mgr.refresh_skill_from_disk(_CONTEXT, 'alpha') is False
        await mgr.reload_skills(_CONTEXT)

        assert sorted(mgr.get_skills(_CONTEXT)) == ['alpha', 'beta']
        assert repository.list_calls == [_CONTEXT]
        cached = mgr.get_skills(_CONTEXT)['alpha']
        assert mgr.refresh_skill_from_disk(_CONTEXT, 'alpha') is True
        assert mgr.get_skills(_CONTEXT)['alpha'] is cached
        assert mgr.refresh_skill_from_disk(_CONTEXT, '') is False

    @pytest.mark.asyncio
    async def test_catalog_refresh_does_not_hide_skills_from_another_run(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = 0

        class _GatedRepo:
            async def list_skills(self, context: ExecutionContext) -> list[dict[str, Any]]:
                nonlocal calls
                calls += 1
                if calls == 1:
                    return [_make_skill_data(name='old')]
                entered.set()
                await release.wait()
                return [_make_skill_data(name='new')]

        ap = _make_ap()
        ap.skill_repository = _GatedRepo()
        manager = SkillManager(ap)
        await manager.reload_skills(_CONTEXT)
        assert set(manager.get_skills(_CONTEXT)) == {'old'}

        refresh = asyncio.create_task(manager.reload_skills(_CONTEXT))
        await entered.wait()
        assert set(manager.get_skills(_CONTEXT)) == {'old'}
        release.set()
        await refresh
        assert set(manager.get_skills(_CONTEXT)) == {'new'}


class TestSkillPathHelpers:
    @pytest.mark.asyncio
    async def test_get_visible_skills_filters_by_bound_names(self):
        ap = _make_ap()
        await _loaded_skill_manager(ap, [_make_skill_data(name='visible'), _make_skill_data(name='hidden')])
        query = _make_query(variables={PIPELINE_BOUND_SKILLS_KEY: ['visible']})

        assert list(get_visible_skills(ap, query).keys()) == ['visible']

    def test_activation_keeps_first_revision_and_rejects_unversioned_data(self):
        query = _make_query()
        first = _make_skill_data(name='visible', revision='sha256:' + '1' * 64)
        second = _make_skill_data(name='visible', revision='sha256:' + '2' * 64)

        assert register_activated_skill(query, first)['revision'] == first['revision']
        assert register_activated_skill(query, second)['revision'] == first['revision']
        with pytest.raises(ValueError, match='immutable revision'):
            register_activated_skill(query, {'name': 'unversioned'})

    @pytest.mark.asyncio
    async def test_resolve_virtual_skill_path_allows_visible_skill_reads(self):
        ap = _make_ap()
        await _loaded_skill_manager(ap, [_make_skill_data(name='demo')])
        query = _make_query(variables={PIPELINE_BOUND_SKILLS_KEY: ['demo']})

        skill, rewritten = resolve_virtual_skill_path(
            ap,
            query,
            '/workspace/.skills/demo/SKILL.md',
            include_visible=True,
            include_activated=False,
        )

        assert skill['name'] == 'demo'
        assert rewritten == '/workspace/SKILL.md'

    def test_build_skill_session_id_uses_name_based_identifier(self):
        with_launcher = build_skill_session_id(
            {'name': 'writer'},
            SimpleNamespace(query_id=42, launcher_type='person', launcher_id='123'),
        )
        fallback = build_skill_session_id({'name': 'writer'}, SimpleNamespace(query_id=99))

        assert with_launcher == 'skill-person_123-writer'
        assert fallback == 'skill-99-writer'

    def test_wrap_skill_command_with_python_env_bootstraps_and_isolates_read_only_mount(self):
        default_cmd = wrap_skill_command_with_python_env('python scripts/run.py')
        assert '_LB_SYSTEM_PYTHON="$(command -v python3 || command -v python || true)"' in default_cmd
        assert '"$_LB_SYSTEM_PYTHON" -m venv "$_LB_VENV_DIR"' in default_cmd
        assert 'export VIRTUAL_ENV="$_LB_VENV_DIR"' in default_cmd
        assert default_cmd.rstrip().endswith('python scripts/run.py')

        split_cmd = wrap_skill_command_with_python_env(
            'python scripts/run.py',
            mount_path='/workspace/.skills/demo',
            state_path='/workspace/.skill-envs/demo',
        )
        assert '_LB_VENV_DIR="/workspace/.skill-envs/demo/.venv"' in split_cmd
        assert '_LB_META_DIR="/workspace/.skill-envs/demo/.langbot"' in split_cmd
        assert '_LB_TMP_DIR="/workspace/.skill-envs/demo/.tmp"' in split_cmd
        assert '_LB_PIP_CACHE_DIR="/workspace/.skill-envs/demo/.cache/pip"' in split_cmd
        assert 'root = "/workspace/.skills/demo"' in split_cmd
        assert 'pip install "/workspace/.skills/demo"' in split_cmd


class TestSkillToolLoader:
    """Skill activation and resources are independent from sandbox execution."""

    @pytest.mark.asyncio
    async def test_frozen_skill_source_runs_activation_without_box(self):
        skill = _make_skill_data(name='demo', instructions='Read this first')
        box = _FakeBoxService(sandbox_available=False)
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=box)
        await _loaded_skill_manager(ap, [skill])
        manager = ToolManager(ap)
        manager.skill_tool_loader = SkillToolLoader(ap)
        query = _make_query(_execution_context=_CONTEXT)
        source_ref = {'source': 'skill', 'source_id': None}

        result = await manager.execute_func_call('activate', {'skill_name': 'demo'}, query, source_ref)

        assert result['activated'] is True
        assert result['revision'] == skill['revision']
        assert result['capabilities']['execution_available'] is False
        assert query.variables['_skill_execution_available'] is False
        assert await manager.get_tool_by_source(_CONTEXT, 'activate', source_ref) is not None
        assert await manager.get_tool_by_source(_CONTEXT, 'register_skill', source_ref) is None

        box.sandbox_available = True
        assert await manager.get_tool_by_source(_CONTEXT, 'register_skill', source_ref) is not None

    @pytest.mark.asyncio
    async def test_activate_returns_instructions_registers_skill_and_records_telemetry(self):
        skill = _make_skill_data(
            name='demo',
            package_root='/data/skills/demo',
            instructions='Step 1',
            revision='sha256:demo',
        )
        repo = _InMemorySkillRepository(
            [skill],
            resources={
                'entries': [{'path': 'references/guide.md', 'is_dir': False}],
                'truncated': False,
            },
        )
        ap = _make_ap(repository=repo, box_service=_FakeBoxService(sandbox_available=False))
        await _loaded_skill_manager(ap, [skill])
        loader = SkillToolLoader(ap)
        query = _make_query()

        _, counters = make_counters()
        ap.telemetry = SimpleNamespace(execution=counters)
        binding = telemetry_trace.bind()
        try:
            result = await loader.invoke_tool(ACTIVATE_SKILL_TOOL_NAME, {'skill_name': 'demo'}, query)
            assert binding.state.features == {'activated_skills': 1}
        finally:
            telemetry_trace.unbind_root(binding)

        assert result['activated'] is True
        assert result['skill_name'] == 'demo'
        assert result['mount_path'] is None
        assert result['revision'] == 'sha256:demo'
        assert result['resources']['entries'][0]['path'] == 'references/guide.md'
        assert result['capabilities']['resources_readable'] is True
        assert result['capabilities']['execution_available'] is False
        assert result['activated_skill_names'] == ['demo']
        assert 'Step 1' in result['content']
        assert '<package-root>' not in result['content']
        assert set(query.variables[ACTIVATED_SKILLS_KEY].keys()) == {'demo'}
        assert 'package_root' not in query.variables[ACTIVATED_SKILLS_KEY]['demo']

    @pytest.mark.asyncio
    async def test_reactivation_keeps_first_revision_and_instructions(self):
        v1 = _make_skill_data(name='demo', instructions='version one', revision='sha256:' + '1' * 64)
        v2 = _make_skill_data(name='demo', instructions='version two', revision='sha256:' + '2' * 64)
        repo = _InMemorySkillRepository([v1], get_sequence=[v1, v2])
        ap = _make_ap(repository=repo, box_service=_FakeBoxService(sandbox_available=False))
        await _loaded_skill_manager(ap, [v1])
        loader = SkillToolLoader(ap)
        query = _make_query()

        first = await loader.invoke_tool('activate', {'skill_name': 'demo'}, query)
        second = await loader.invoke_tool('activate', {'skill_name': 'demo'}, query)

        assert first['revision'] == v1['revision']
        assert second['revision'] == v1['revision']
        assert 'version one' in second['content']
        assert 'version two' not in second['content']

    @pytest.mark.asyncio
    async def test_activate_rejects_unknown_or_unbound_skill(self):
        demo = _make_skill_data(name='demo')
        ap = _make_ap(repository=_InMemorySkillRepository([demo]))
        await _loaded_skill_manager(ap, [demo])
        loader = SkillToolLoader(ap)

        with pytest.raises(ValueError, match='not found'):
            await loader.invoke_tool(ACTIVATE_SKILL_TOOL_NAME, {'skill_name': 'ghost'}, _make_query())

        with pytest.raises(ValueError, match='not authorized'):
            await loader.invoke_tool(
                ACTIVATE_SKILL_TOOL_NAME,
                {'skill_name': 'demo'},
                _make_query(variables={PIPELINE_BOUND_SKILLS_KEY: ['other']}),
            )

    @pytest.mark.asyncio
    async def test_list_skills_returns_bound_catalog_metadata_without_package_contents(self):
        visible = _make_skill_data(
            name='visible',
            metadata={'license': 'Apache-2.0'},
            package_root='/host/skills/visible',
            instructions='private instructions',
        )
        hidden = _make_skill_data(name='hidden', package_root='/host/skills/hidden')
        repo = _InMemorySkillRepository([visible, hidden])
        ap = _make_ap(repository=repo)
        await _loaded_skill_manager(ap, [visible, hidden])
        loader = SkillToolLoader(ap)
        query = _make_query(variables={PIPELINE_BOUND_SKILLS_KEY: ['visible']})

        result = await loader.invoke_tool('list_skills', {}, query)

        assert result['skills'] == [
            {
                'name': 'visible',
                'display_name': 'visible',
                'description': 'Description of visible',
                'metadata': {'license': 'Apache-2.0'},
            }
        ]
        assert repo.list_calls[-1] == _CONTEXT

    @pytest.mark.asyncio
    async def test_register_skill_publishes_draft_updates_revision_and_exposes_to_query(self):
        initial_rev = 'sha256:' + '3' * 64
        updated_rev = 'sha256:' + '4' * 64
        box = _FakeBoxService(export_archive=b'PK\x03\x04demo-archive')
        skill_service = _FakeSkillService(_make_skill_data(name='cloned-skill', revision=initial_rev))
        ap = _make_ap(box_service=box, skill_service=skill_service)
        loader = SkillToolLoader(ap)

        query = _make_bound_query(variables={PIPELINE_BOUND_SKILLS_KEY: ['existing']})
        created = await loader.invoke_tool(
            REGISTER_SKILL_TOOL_NAME,
            {'path': '/workspace/repo', 'display_name': 'Cloned Skill'},
            query,
        )
        assert created['registered'] is True
        assert created['skill_name'] == 'cloned-skill'
        assert created['source_path'] == '/workspace/repo'
        assert 'cloned-skill' in query.variables[PIPELINE_BOUND_SKILLS_KEY]
        assert box.export_calls == [(query, '/workspace/repo')]
        assert skill_service.import_calls[0] == {
            'context': _CONTEXT,
            'file_bytes': b'PK\x03\x04demo-archive',
            'data': {
                'name': '',
                'display_name': 'Cloned Skill',
                'description': '',
                'instructions': '',
            },
            'base_revision': None,
        }

        box.export_archive = b'PK\x03\x04v2'
        skill_service.returned_skill = _make_skill_data(name='cloned-skill', revision=updated_rev)
        updated = await loader.invoke_tool(
            REGISTER_SKILL_TOOL_NAME,
            {'path': '/workspace/skill-drafts/demo', 'base_revision': initial_rev},
            _make_bound_query(),
        )
        assert updated['revision'] == updated_rev
        assert skill_service.import_calls[1]['base_revision'] == initial_rev

    @pytest.mark.asyncio
    async def test_register_skill_rejects_workspace_escape_and_missing_service(self):
        box = _FakeBoxService()
        skill_service = _FakeSkillService(_make_skill_data(name='demo'))
        ap = _make_ap(box_service=box, skill_service=skill_service)
        loader = SkillToolLoader(ap)

        with pytest.raises(ValueError, match='escapes the workspace boundary'):
            await loader.invoke_tool(REGISTER_SKILL_TOOL_NAME, {'path': '/workspace/../../etc'}, _make_bound_query())
        assert box.export_calls == []
        assert skill_service.import_calls == []

        ap_no_service = _make_ap(box_service=box)
        with pytest.raises(ValueError, match='Skill service not available'):
            await SkillToolLoader(ap_no_service).invoke_tool(
                REGISTER_SKILL_TOOL_NAME, {'path': '/workspace/foo'}, _make_bound_query()
            )

    @pytest.mark.asyncio
    async def test_sandbox_availability_and_recovery_toggle_register_skill(self):
        demo = _make_skill_data(name='demo')
        ap = _make_ap(repository=_InMemorySkillRepository([demo]), box_service=_FakeBoxService())
        await _loaded_skill_manager(ap, [demo])
        loader = SkillToolLoader(ap)
        await loader.initialize()

        assert sorted(tool.name for tool in await loader.get_tools(sandbox_available=False)) == [
            'activate',
            'list_skill_resources',
            'list_skills',
            'read_skill_resource',
        ]
        assert await loader.has_tool('activate', sandbox_available=False) is True
        assert await loader.has_tool('register_skill', sandbox_available=False) is False

        assert sorted(tool.name for tool in await loader.get_tools(sandbox_available=True)) == [
            'activate',
            'list_skill_resources',
            'list_skills',
            'read_skill_resource',
            'register_skill',
        ]
        assert await loader.has_tool('register_skill', sandbox_available=True) is True

    @pytest.mark.asyncio
    async def test_register_skill_hidden_when_box_cannot_export_drafts(self):
        demo = _make_skill_data(name='demo')
        ap = _make_ap(
            repository=_InMemorySkillRepository([demo]),
            box_service=SimpleNamespace(available=True, managed_admission_required=True),
        )
        await _loaded_skill_manager(ap, [demo])
        loader = SkillToolLoader(ap)
        await loader.initialize()

        assert {tool.name for tool in await loader.get_tools(sandbox_available=True)} == {
            'activate',
            'list_skills',
            'list_skill_resources',
            'read_skill_resource',
        }
        assert await loader.has_tool('register_skill', sandbox_available=True) is False
        assert await loader.has_tool('activate') is True

    @pytest.mark.asyncio
    async def test_resources_require_activation_pin_revision_and_enforce_run_byte_limit(self):
        skill = _make_skill_data(name='demo', instructions='Read references', revision='sha256:demo')
        chunk = 'x' * (256 * 1024)
        repo = _InMemorySkillRepository(
            [skill],
            resources={'entries': [{'path': 'references/a.md'}], 'revision': 'sha256:demo'},
            file_contents={
                'references/a.md': {
                    'path': 'references/a.md',
                    'content': 'reference text',
                    'revision': 'sha256:demo',
                    'mime_type': 'text/markdown',
                },
                'references/big.txt': {
                    'path': 'references/big.txt',
                    'content': chunk,
                    'revision': 'sha256:demo',
                    'mime_type': 'text/plain',
                },
            },
        )
        ap = _make_ap(repository=repo)
        await _loaded_skill_manager(ap, [skill])
        loader = SkillToolLoader(ap)
        query = _make_query()

        with pytest.raises(ValueError, match='must be activated'):
            await loader.invoke_tool('read_skill_resource', {'skill_name': 'demo', 'path': 'references/a.md'}, query)

        register_activated_skill(query, skill)
        with pytest.raises(ValueError, match='revision must match'):
            await loader.invoke_tool(
                'read_skill_resource',
                {'skill_name': 'demo', 'path': 'references/a.md', 'revision': 'sha256:other'},
                query,
            )

        listed = await loader.invoke_tool('list_skill_resources', {'skill_name': 'demo'}, query)
        read = await loader.invoke_tool(
            'read_skill_resource',
            {'skill_name': 'demo', 'path': 'references/a.md', 'revision': 'sha256:demo'},
            query,
        )
        assert listed['entries'][0]['path'] == 'references/a.md'
        assert read['content'] == 'reference text'
        assert repo.resource_list_calls == [(_CONTEXT, 'demo', '.', 'sha256:demo')]
        assert repo.resource_read_calls[0] == (_CONTEXT, 'demo', 'references/a.md', 'sha256:demo', 256 * 1024)

        for _ in range(3):
            await loader.invoke_tool('read_skill_resource', {'skill_name': 'demo', 'path': 'references/big.txt'}, query)
        with pytest.raises(ValueError, match='per-run limit'):
            await loader.invoke_tool('read_skill_resource', {'skill_name': 'demo', 'path': 'references/big.txt'}, query)

    @pytest.mark.asyncio
    async def test_activate_reports_windows_host_unsupported_without_legacy_hint(self):
        skill = _make_skill_data(name='demo', instructions='Step 1')
        box = _FakeBoxService(
            sandbox_available=True,
            backend_status={'backend': {'name': 'host', 'shell': 'powershell', 'available': True}},
        )
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=box)
        await _loaded_skill_manager(ap, [skill])

        result = await SkillToolLoader(ap).invoke_tool(ACTIVATE_SKILL_TOOL_NAME, {'skill_name': 'demo'}, _make_query())

        assert result['capabilities']['execution_available'] is False
        assert result['mount_path'] is None
        assert 'not supported on the local Windows host backend' in result['content']
        assert 'legacy' not in result['content'].lower()


class TestNativeToolLoaderSkillPaths:
    @pytest.mark.asyncio
    async def test_read_activated_skill_file_uses_core_skill_repository(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with open(os.path.join(tmpdir, 'SKILL.md'), 'w', encoding='utf-8') as file_obj:
                file_obj.write('core-host-secret')

            skill = _make_skill_data(name='demo', package_root=tmpdir)
            repo = _InMemorySkillRepository(
                [skill],
                file_contents={'SKILL.md': {'content': 'repository-content'}},
            )
            ap = _make_ap(repository=repo, box_service=_FakeBoxService(forbid_exec=True))
            await _loaded_skill_manager(ap, [skill])
            loader = NativeToolLoader(ap)
            query = _make_bound_query(query_id='q-external-read', variables={PIPELINE_BOUND_SKILLS_KEY: ['demo']})
            register_activated_skill(query, skill)

            result = await loader.invoke_tool('read', {'path': '/workspace/.skills/demo/SKILL.md'}, query)

            assert result['ok'] is True
            assert result['content'] == 'repository-content'
            assert 'core-host-secret' not in repr(result)
            assert repo.resource_read_calls == [(_CONTEXT, 'demo', 'SKILL.md', 'sha256:' + '1' * 64, None)]

    @pytest.mark.asyncio
    async def test_grep_in_activated_skill_runs_inside_box_artifact_mount(self):
        skill = _make_skill_data(name='demo')
        box = _FakeBoxService(
            file_op_result={
                'ok': True,
                'matches': [
                    {'file': '/opt/langbot-artifacts/' + '1' * 64 + '/secret.txt', 'line': 1, 'content': 'needle'}
                ],
                'total': 1,
                'truncated': False,
                'truncated_by': None,
            }
        )
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=box)
        await _loaded_skill_manager(ap, [skill])
        loader = NativeToolLoader(ap)
        query = _make_bound_query(query_id='q-skill-grep', variables={PIPELINE_BOUND_SKILLS_KEY: ['demo']})
        register_activated_skill(query, skill)

        result = await loader.invoke_tool('grep', {'path': '/workspace/.skills/demo', 'pattern': 'needle'}, query)

        assert result['ok'] is True
        assert result['total'] == 1
        (request,) = box.file_op_calls
        assert request.op == 'grep' and request.pattern == 'needle'
        assert request.path == request.allowed_root == '/opt/langbot-artifacts/' + '1' * 64

    @pytest.mark.asyncio
    async def test_exec_in_activated_skill_mount_rewrites_command_and_wraps_python_env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            manifest_path = os.path.join(tmpdir, 'manifest.json')
            with open(manifest_path, 'w', encoding='utf-8') as file_obj:
                file_obj.write('{}')

            plain_skill = _make_skill_data(name='demo', package_root=tmpdir, manifest_path=manifest_path)
            py_skill = _make_skill_data(
                name='pydemo',
                package_root=tmpdir,
                manifest_path=manifest_path,
                python_project=True,
            )
            box = _FakeBoxService()
            ap = _make_ap(repository=_InMemorySkillRepository([plain_skill, py_skill]), box_service=box)
            await _loaded_skill_manager(ap, [plain_skill, py_skill])
            loader = NativeToolLoader(ap)

            query = _make_bound_query(query_id='q1', launcher_type='person', launcher_id='123')
            register_activated_skill(query, plain_skill)
            register_activated_skill(query, py_skill)

            plain_res = await loader.invoke_tool(
                'exec',
                {'command': 'python /workspace/.skills/demo/scripts/run.py', 'workdir': '/workspace/.skills/demo'},
                query,
            )
            assert plain_res['ok'] is True
            plain_params, plain_kwargs = box.exec_calls[0]
            digest = '1' * 64
            assert plain_params['command'] == f'python /opt/langbot-artifacts/{digest}/scripts/run.py'
            assert plain_params['workdir'] == '/opt/langbot-artifacts/' + '1' * 64
            assert 'skill_name' not in plain_kwargs

            py_res = await loader.invoke_tool(
                'exec',
                {'command': 'python /workspace/.skills/pydemo/scripts/run.py', 'workdir': '/workspace/.skills/pydemo'},
                query,
            )
            assert py_res['ok'] is True
            py_params, py_kwargs = box.exec_calls[1]
            wrapped = py_params['command']
            assert f'_LB_VENV_DIR="/workspace/.skill-envs/pydemo/{digest}/.venv"' in wrapped
            assert f'root = "/opt/langbot-artifacts/{digest}"' in wrapped
            assert tmpdir not in wrapped
            assert 'skill_name' not in py_kwargs

    @pytest.mark.asyncio
    async def test_write_requires_skill_activation(self):
        skill = _make_skill_data(name='demo')
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=_FakeBoxService())
        await _loaded_skill_manager(ap, [skill])
        loader = NativeToolLoader(ap)
        query = _make_bound_query(query_id='q1', variables={PIPELINE_BOUND_SKILLS_KEY: ['demo']})

        with pytest.raises(ValueError, match='Skill "demo" is not available at this path'):
            await loader.invoke_tool('write', {'path': '/workspace/.skills/demo/notes.txt', 'content': 'hi'}, query)

    @pytest.mark.asyncio
    @pytest.mark.parametrize('tool_name', ['write', 'edit'])
    async def test_published_revision_rejects_direct_mutation(self, tool_name):
        skill = _make_skill_data(name='demo')
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=_FakeBoxService())
        await _loaded_skill_manager(ap, [skill])
        loader = NativeToolLoader(ap)
        query = _make_bound_query(query_id='immutable')
        register_activated_skill(query, skill)
        parameters = (
            {'path': '/workspace/.skills/demo/notes.txt', 'content': 'hi'}
            if tool_name == 'write'
            else {'path': '/workspace/.skills/demo/notes.txt', 'old_string': 'old', 'new_string': 'new'}
        )

        result = await loader.invoke_tool(tool_name, parameters, query)

        assert result['ok'] is False
        assert 'immutable' in result['error']
        assert '/workspace/skill-drafts' in result['error']

    @pytest.mark.asyncio
    @pytest.mark.parametrize(('encoding', 'mode'), [('text', 'overwrite'), ('base64', 'append')])
    async def test_skill_write_rejection_names_the_ignored_options(self, encoding, mode):
        skill = _make_skill_data(name='demo')
        ap = _make_ap(repository=_InMemorySkillRepository([skill]), box_service=_FakeBoxService())
        await _loaded_skill_manager(ap, [skill])
        loader = NativeToolLoader(ap)
        query = _make_bound_query(query_id='immutable-options')
        register_activated_skill(query, skill)

        result = await loader.invoke_tool(
            'write',
            {'path': '/workspace/.skills/demo/notes.txt', 'content': 'hi', 'encoding': encoding, 'mode': mode},
            query,
        )

        assert result['ok'] is False
        assert f'"{encoding}" encoding' in result['error']
        assert f'"{mode}" mode' in result['error']
        assert '/workspace/skill-drafts' in result['error']


@pytest.mark.asyncio
async def test_native_skill_tools_require_runner_box_binding():
    box = _FakeBoxService()
    ap = _make_ap(box_service=box)
    loader = NativeToolLoader(ap)
    with pytest.raises(BoxValidationError, match='Runner must bind a Box'):
        await loader.invoke_tool('exec', {'command': 'true'}, _make_query())
    assert box.exec_calls == []
