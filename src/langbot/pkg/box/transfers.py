from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import os
import posixpath
import uuid
from typing import TYPE_CHECKING

from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.box.async_utils import await_shielded_deferred_cancel, wait_shielded_completion
from langbot_plugin.box.client import DeleteMatchingFiles, DiscardSnapshot, SnapshotFiles
from langbot_plugin.box.errors import BoxError, BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.models import BoxHostMountMode

from ..i18n import t
from .binding import BoxRunGuard, input_scope
from .export_errors import export_error, script_export_error

if TYPE_CHECKING:
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query

    from .service import BoxService

_MIB = 1024 * 1024


def _validate_filename_component(value: str) -> str:
    normalized = str(value or '').strip()
    if (
        not normalized
        or normalized in {'.', '..'}
        or '/' in normalized
        or '\\' in normalized
        or '\x00' in normalized
        or len(os.fsencode(normalized)) > 240
    ):
        raise BoxValidationError('Unsafe Workspace path component')
    return normalized


class BoxTransferCoordinator:
    def __init__(self, box: BoxService):
        self._box = box

    @staticmethod
    def sanitize_attachment_name(name: str, fallback: str) -> str:
        """Reduce an arbitrary attachment name to a safe basename.

        Strips directory separators and parent refs so a crafted file name
        can never escape the inbox/outbox directory.
        """
        base = os.path.basename(str(name or '').replace('\\', '/').strip())
        # Drop anything that is not a conservative filename charset.
        cleaned = ''.join(c for c in base if c.isalnum() or c in ('.', '_', '-', ' ')).strip()
        cleaned = cleaned.lstrip('. ').replace(' ', '_')
        return cleaned or fallback

    async def write_input(self, run: BoxRunGuard, target_dir: str, name: str, data: bytes, digest: str) -> None:
        """Each ref has its own directory. A lost acknowledgement may still have written the file."""
        box = self._box
        binding = run.binding
        generation = run.handle.generation
        if box.ATTACHMENT_MAX_FILES < 1 or len(data) > box.ATTACHMENT_MAX_TOTAL_BYTES:
            raise BoxValidationError('Input attachments exceed the file count or total size limit')
        if len(data) > box.ATTACHMENT_MAX_BYTES:
            raise BoxValidationError('Input attachment exceeds the per-file size limit')
        path = f'{target_dir}/{_validate_filename_component(name)}'
        context = await box.require_workspace_sandbox(run.context)
        run.check_target()
        binding.needs_file_cleanup = True
        try:
            await box.client.upload_file(
                binding.session_id,
                path,
                data,
                action_context=box.action_context(context),
                expected_session_generation=generation,
            )
            await box._validated_execution_context(context)
            run.check_target()
        except BaseException:
            if run.is_current():
                await self.cleanup_file_batch(
                    run.query,
                    self._delete_request(binding.io_scope, {path: digest}),
                    'incomplete attachment',
                    expected_session_generation=generation,
                )
            raise

    def _delete_request(self, scope, digests):
        return DeleteMatchingFiles(
            io_scope=scope,
            digests=digests,
            max_file_bytes=self._box.ATTACHMENT_MAX_BYTES,
            max_total_bytes=self._box.ATTACHMENT_MAX_TOTAL_BYTES,
        )

    async def _execute_cleanup(self, query, request, generation, *, timeout):
        return await self._box._execute_spec_payload_result(
            {'timeout_sec': timeout},
            query,
            file_request=request,
            prepare_artifacts=False,
            allow_timeout_recovery=False,
            expected_session_generation=generation,
        )

    async def cleanup_file_batch(self, query, request, subject, *, expected_session_generation: str | None):
        box = self._box
        run = BoxRunGuard(query)

        async def clean():
            # A reused Query can move to a different run before the child starts.
            run.check_target()
            return await self._execute_cleanup(query, request, expected_session_generation, timeout=30)

        cleanup = asyncio.create_task(clean())
        interrupted = await wait_shielded_completion(cleanup)
        if cleanup.cancelled() or cleanup.exception() is not None or not cleanup.result().ok:
            box.ap.logger.warning(f'Failed to clean network {subject}')
        if interrupted is not None:
            raise interrupted

    async def file_metadata(self, query, request: SnapshotFiles, *, expected_session_generation: str):
        box = self._box
        result = await box._execute_spec_payload_result(
            {'timeout_sec': 30},
            query,
            file_request=request,
            allow_timeout_recovery=False,
            expected_session_generation=expected_session_generation,
        )
        if not result.ok:
            failure = script_export_error(
                result.stderr or '',
                result.exit_code,
                {
                    'file_bytes': box.ATTACHMENT_MAX_BYTES,
                    'collection_bytes': box.ATTACHMENT_MAX_TOTAL_BYTES,
                    'file_count': box.ATTACHMENT_MAX_FILES,
                    'depth': 8,
                    'entries': 512,
                    'directories': 64,
                },
                selected_paths=request.paths,
            )
            raise failure or BoxValidationError(
                f'Failed to prepare sandbox files (exit code {result.exit_code}); no files were accepted by this attempt: '
                f'{(result.stderr or "")[-4000:]}'
            )
        record = result.file_result
        if record and 'clipped_at' in record:
            limit = record['clipped_at']
            discarded = record['discarded']
            raise export_error('transport_bytes', limit=limit, actual=limit + discarded if discarded else None)
        if not record or not record.get('ok'):
            raise export_error('invalid_response')
        return record['files']

    async def collect_selected_files(self, query, paths):
        box = self._box
        if not box._available:
            raise BoxError('Box runtime is not available')
        if not paths:
            return []
        run = BoxRunGuard(query)
        binding = run.binding
        generation = run.handle.generation
        context = await box.require_workspace_sandbox(run.context)
        run.check_target()
        if (
            box.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError(
                'Network export requires a writable workspace for temporary snapshots; use a writable profile'
            )
        request = SnapshotFiles(
            io_scope=binding.io_scope,
            snapshot_id=uuid.uuid4().hex,
            paths=paths,
            max_file_bytes=box.ATTACHMENT_MAX_BYTES,
            max_total_bytes=box.ATTACHMENT_MAX_TOTAL_BYTES,
        )

        async def prepare():
            run.check_target()
            return await self.file_metadata(query, request, expected_session_generation=generation)

        try:
            metadata = await await_shielded_deferred_cancel(prepare())
            if len(metadata) != len(paths):
                raise export_error('invalid_response')
            entries = []
            # The SDK validates the ordered receipt, file names and byte limits.
            # Derive the source and snapshot root from our own request.
            for source_path, item in zip(request.paths, metadata, strict=True):
                run.check_target()
                content = await box.client.download_file(
                    run.session_id,
                    request.root + '/' + item['filename'],
                    action_context=box.action_context(context),
                    expected_session_generation=generation,
                )
                digest = hashlib.sha256(content).hexdigest()
                if len(content) != item['size'] or digest != item['sha256']:
                    raise export_error('invalid_response')
                entries.append(_outbound_entry(source_path, content, digest, generation, request.io_scope))
            await box._validated_execution_context(context)
            run.check_target()
            if [entry['_outbox_path'] for entry in entries] != paths:
                raise BoxValidationError('Incomplete selected file export; files were retained')
            return entries
        finally:
            if run.is_current():
                await self.cleanup_file_batch(
                    query,
                    DiscardSnapshot(io_scope=request.io_scope, snapshot_id=request.snapshot_id),
                    'export snapshot',
                    expected_session_generation=generation,
                )

    async def export_skill_draft(self, query, sandbox_path: str) -> bytes:
        box = self._box
        run = BoxRunGuard(query)
        binding = run.binding
        if (
            not isinstance(sandbox_path, str)
            or '\\' in sandbox_path
            or '\x00' in sandbox_path
            or posixpath.normpath(sandbox_path) != sandbox_path
            or (sandbox_path != '/workspace' and not sandbox_path.startswith('/workspace/'))
        ):
            raise BoxValidationError('Skill draft path must be a normalized absolute path under /workspace')
        context = await box.require_workspace_sandbox(run.context)
        run.check_target()
        if (
            box.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError('Network Skill draft export requires a writable workspace')
        content = await box.client.download_file(
            run.session_id,
            sandbox_path,
            action_context=box.action_context(context),
            directory_archive=True,
            expected_session_generation=run.handle.generation,
        )
        if len(content) > 20 * _MIB:
            raise BoxValidationError('Skill draft archive exceeds the size limit (20 MiB)')
        await box._validated_execution_context(context)
        run.check_target()
        return content

    @classmethod
    def input_target(cls, io_scope: str, ref: str, component) -> tuple[str, str] | None:
        """Plan and transfer use exactly the same trusted source and naming policy."""
        if isinstance(component, platform_message.Image):
            kind, fallback = 'Image', 'image_1.png'
        elif isinstance(component, platform_message.Voice):
            kind, fallback = 'Voice', 'voice_1.wav'
        elif isinstance(component, platform_message.File):
            kind, fallback = 'File', 'file_1.bin'
        else:
            return None

        name = cls.sanitize_attachment_name(getattr(component, 'name', None) or fallback, fallback)
        if len(os.fsencode(name)) > 240:
            name = fallback
        return kind, f'/workspace/inbox/{input_scope(io_scope, ref)}/{_validate_filename_component(name)}'

    async def materialize_inbound_attachment(self, query: pipeline_query.Query, ref: str, component) -> dict | None:
        """Copy one authorized run snapshot into its generation-bound inbox."""
        from ..agent.runner.input_spool import SpoolError

        box = self._box
        if not box._available:
            return None
        run = BoxRunGuard(query)
        if box._cloud_managed:
            await box.require_workspace_sandbox(box._query_execution_context(query))
            run.check_target()

        target = self.input_target(run.binding.io_scope, ref, component)
        if target is None:
            return None
        kind, path = target
        target_dir, name = posixpath.split(path)

        inputs = run.run.inputs
        binding = run.binding
        try:
            data = await inputs.read_for_import(
                box.ap,
                query,
                binding.run_id,
                run.run.execution_context,
                ref,
                limit=box.ATTACHMENT_MAX_BYTES,
                check_target=run.check_target,
            )
        except SpoolError as exc:
            run.check_target()
            raise BoxValidationError(f'Failed to import input attachment {ref}: {exc}') from exc

        # Release the input lock before writing to the Runtime.
        run.check_target()
        if not data or len(data) > box.ATTACHMENT_MAX_BYTES:
            return None
        scope = binding.input_scope(ref)
        digest = hashlib.sha256(data).hexdigest()
        if binding.input_digests.get(scope, digest) != digest:
            raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
        binding.import_scopes.add(scope)
        await self.write_input(run, target_dir, name, data, digest)
        binding.input_digests[scope] = digest
        box.ap.logger.info(f'Materialized inbound attachment into sandbox: run_id={binding.run_id} dir={target_dir}')
        return {'name': name, 'type': kind, 'size': len(data), 'path': path}

    async def clear_selected_files(self, query, items):
        warning = 'Files accepted, but cleanup failed; do not repeat delivery.'
        generations = {item.get('_session_generation') for item in items}
        if len(generations) != 1 or None in generations:
            return warning
        pinned = generations.pop()
        from ..agent.runner.run_context import run_context

        box = run_context(query).box
        binding = box.binding if box is not None else None
        if (
            binding is None
            or binding.session_generation != pinned
            or binding.timed_out_reset
            or any(item.get('_io_scope') != binding.io_scope for item in items)
        ):
            return warning
        digests = {item['_outbox_path']: item['digest'] for item in items}
        try:
            result = await self._execute_cleanup(
                query, self._delete_request(binding.io_scope, digests), pinned, timeout=120
            )
        except BoxSessionNotFoundError:
            return warning
        return None if result.ok else warning


def _outbound_entry(path: str, content: bytes, digest: str, generation: str, scope: str) -> dict:
    """Describe one verified snapshot. Encode bytes only at platform delivery."""
    name = posixpath.basename(path)
    ext = name.rpartition('.')[2].lower() if '.' in name else ''
    if ext in {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}:
        kind, mime = 'Image', 'image/jpeg' if ext == 'jpg' else f'image/{ext}'
    elif ext in {'wav', 'mp3', 'silk', 'amr', 'ogg', 'm4a', 'aac'}:
        kind, mime = 'Voice', f'audio/{ext}'
    else:
        kind, mime = 'File', mimetypes.guess_type(name)[0] or 'application/octet-stream'
    return {
        'name': name,
        'type': kind,
        'mime_type': mime,
        'content': content,
        'digest': digest,
        '_outbox_path': path,
        '_session_generation': generation,
        '_io_scope': scope,
    }
