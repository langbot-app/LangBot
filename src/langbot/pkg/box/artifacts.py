from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING

from langbot_plugin.box.errors import BoxError, BoxValidationError

from ..api.http.service.tenant import TenantContext

if TYPE_CHECKING:
    from .service import BoxService


class BoxArtifactCoordinator:
    def __init__(self, box: BoxService):
        self._box = box

    async def prepare_skill_artifact(
        self,
        context: TenantContext,
        name: str,
        revision: str,
        *,
        skip_probe: bool = False,
    ) -> dict:
        """Prepare an already-authorized pinned publication in the Runtime cache.

        This Host-only seam does not grant a plugin or run access to a Skill.
        Callers must resolve their resource authorization before using it.
        """
        box = self._box
        timing_started = time.perf_counter()
        execution_context = await box.require_workspace_sandbox(context)
        placement_ms = (time.perf_counter() - timing_started) * 1000
        prepare = getattr(box.client, 'prepare_artifact', None)
        if not callable(prepare):
            raise BoxValidationError('Runtime artifact caching requires a compatible SDK; update Core and SDK together')
        from langbot_plugin.box.models import ARTIFACT_MOUNT_ROOT, BoxArtifactDescriptor

        if not revision:
            raise BoxValidationError('Runtime artifacts require an explicit pinned revision')
        metadata_uow_ms = 0.0
        probe_rpc_ms = 0.0
        content_read_ms = 0.0
        transfer_rpc_ms = 0.0
        cache_hit = False
        archive_bytes = 0
        if skip_probe:
            content_started = time.perf_counter()
            package = await box.ap.skill_repository.get_skill_package(execution_context, name, revision)
            content_read_ms = (time.perf_counter() - content_started) * 1000
        else:
            metadata_started = time.perf_counter()
            package = await box.ap.skill_repository.get_skill_package(
                execution_context, name, revision, metadata_only=True
            )
            metadata_uow_ms = (time.perf_counter() - metadata_started) * 1000
        descriptor = BoxArtifactDescriptor(
            content_digest=package['revision'],
            manifest=package['manifest'],
            archive_size=package['size'],
            archive_sha256=package['sha256'],
        )
        if descriptor.content_digest != revision:
            raise BoxValidationError('Skill package does not match the pinned revision')
        initial_content = package.get('content')
        if initial_content is not None:
            archive_bytes = len(initial_content)
            transfer_started = time.perf_counter()
            receipt = await prepare(descriptor, initial_content, action_context=box._action_context(execution_context))
            transfer_rpc_ms = (time.perf_counter() - transfer_started) * 1000
        else:
            probe_started = time.perf_counter()
            receipt = await prepare(descriptor, None, action_context=box._action_context(execution_context))
            probe_rpc_ms = (time.perf_counter() - probe_started) * 1000
            if receipt.get('ready') is True:
                cache_hit = True
            else:
                content_started = time.perf_counter()
                content_package = await box.ap.skill_repository.get_skill_package(execution_context, name, revision)
                content_read_ms = (time.perf_counter() - content_started) * 1000
                if any(content_package[key] != package[key] for key in ('revision', 'manifest', 'size', 'sha256')):
                    raise BoxValidationError('Skill package metadata changed during artifact preparation')
                archive_bytes = len(content_package['content'])
                transfer_started = time.perf_counter()
                receipt = await prepare(
                    descriptor, content_package['content'], action_context=box._action_context(execution_context)
                )
                transfer_rpc_ms = (time.perf_counter() - transfer_started) * 1000
        post_started = time.perf_counter()
        await box._validated_execution_context(execution_context)
        post_placement_ms = (time.perf_counter() - post_started) * 1000
        expected_mount = f'{ARTIFACT_MOUNT_ROOT}/{revision[7:]}'
        if (
            receipt.get('ready') is not True
            or receipt.get('content_digest') != revision
            or receipt.get('mount_path') != expected_mount
        ):
            raise BoxValidationError('Runtime artifact receipt does not match the pinned publication')
        box.ap.logger.info(
            'box_artifact_prepare_timing '
            f'workspace_uuid={execution_context.workspace_uuid} skill={name} '
            f'skip_probe={skip_probe} cache_hit={cache_hit} '
            f'placement_ms={placement_ms:.3f} metadata_uow_ms={metadata_uow_ms:.3f} '
            f'probe_rpc_ms={probe_rpc_ms:.3f} content_read_ms={content_read_ms:.3f} '
            f'transfer_rpc_ms={transfer_rpc_ms:.3f} post_placement_ms={post_placement_ms:.3f} '
            f'archive_bytes={archive_bytes} '
            f'total_ms={(time.perf_counter() - timing_started) * 1000:.3f}'
        )
        return receipt

    async def prepare_execution_artifacts(
        self,
        query,
        context: TenantContext | None = None,
        *,
        on_cache_miss: bool = False,
    ) -> list[dict]:
        """Compose Runtime references only from the current run's authorized pins."""
        box = self._box
        if query is None:
            return []
        from ..provider.tools.loaders.skill import get_activated_skills

        context = context or box._query_execution_context(query)
        unique_skills: dict[str, str] = {}
        for name, skill in get_activated_skills(query).items():
            revision = str(skill.get('revision') or '')
            unique_skills.setdefault(revision, name)
        skip_probe = on_cache_miss and len(unique_skills) == 1
        references = {}
        for revision, name in unique_skills.items():
            receipt = await box.prepare_skill_artifact(context, name, revision, skip_probe=skip_probe)
            references[revision] = {'content_digest': receipt['content_digest']}
        return list(references.values())

    async def cleanup_run_files(self, query) -> None:
        """Release only the bound run's transient inbox/outbox/snapshot files."""
        box = self._box
        from .runner import binding_for

        binding = binding_for(query, allow_closed=True)
        # Binding a paused VM alone creates no inbox, outbox or snapshot.
        # Never wake it just to delete directories this run could not have written.
        if not binding.needs_file_cleanup and not binding.import_scopes:
            return
        context = box._query_execution_context(query)

        async def clean_scopes():
            for scope in sorted({binding.io_scope, *binding.import_scopes}):
                await box.client.cleanup_run_files(
                    binding.session_id,
                    scope,
                    action_context=box._action_context(context),
                    expected_session_generation=binding.session_generation,
                )

        task = asyncio.create_task(clean_scopes())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 20
        interrupted = None
        while not task.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                task.cancel()
                task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
                if interrupted is not None:
                    raise interrupted
                raise BoxError('Timed out cleaning transient Box run files')
            try:
                # wait() leaves the child alive across repeated caller cancellation.
                await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError as exc:
                interrupted = exc
        if interrupted is not None:
            if not task.cancelled():
                task.exception()
            raise interrupted
        if task.cancelled():
            raise BoxError('Box run file cleanup was cancelled')
        task.result()
