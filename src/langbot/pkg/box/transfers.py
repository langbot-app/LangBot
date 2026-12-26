from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
import os
import posixpath
import uuid
from typing import TYPE_CHECKING

from langbot_plugin.api.entities.builtin.platform import message as platform_message
from langbot_plugin.box.client import DeleteMatchingFiles, DiscardSnapshot, SnapshotFiles
from langbot_plugin.box.errors import BoxError, BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.models import BoxHostMountMode

from ..i18n import t
from .binding import BoxRunGuard, run_context
from .export_errors import export_error, script_export_error

if TYPE_CHECKING:
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query

    from .service import BoxService

_MIB = 1024 * 1024
ATTACHMENT_MAX_BYTES = 10 * _MIB
ATTACHMENT_MAX_FILES = 20
ATTACHMENT_MAX_TOTAL_BYTES = 50 * _MIB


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
        base = base.lstrip('.') or ''
        # Drop anything that is not a conservative filename charset.
        cleaned = ''.join(c for c in base if c.isalnum() or c in ('.', '_', '-', ' ')).strip()
        cleaned = cleaned.replace(' ', '_')
        return cleaned or fallback

    @staticmethod
    async def component_to_bytes(
        component, adapter=None, *, max_bytes: int = ATTACHMENT_MAX_BYTES
    ) -> tuple[bytes, str] | None:
        """Best-effort extraction of (bytes, mime) from a platform component.

        Handles base64, http(s) url and local path sources. Returns None when
        no payload can be resolved.
        """
        from ..agent.runner.input_media import read_component_bytes

        return await read_component_bytes(component, max_bytes=max_bytes, adapter=adapter)

    async def write_files_network(self, run: BoxRunGuard, target_dir: str, files: list[tuple[str, bytes]]) -> None:
        box = self._box
        binding = run.binding
        generation = run.handle.generation
        if (
            len(files) > box.ATTACHMENT_MAX_FILES
            or sum(len(data) for _, data in files) > box.ATTACHMENT_MAX_TOTAL_BYTES
        ):
            raise BoxValidationError('Input attachments exceed the file count or total size limit')
        names = [_validate_filename_component(name) for name, _ in files]
        if len(set(names)) != len(names):
            raise BoxValidationError('Input attachment filenames must be unique within a batch')
        if any(len(data) > box.ATTACHMENT_MAX_BYTES for _, data in files):
            raise BoxValidationError('Input attachment exceeds the per-file size limit')
        context = await box.require_workspace_sandbox(run.context)
        written = []
        try:
            for name, data in files:
                run.check_target()
                path = f'{target_dir}/{name}'
                written.append(path)
                binding.needs_file_cleanup = True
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
            if written and run.can_cleanup():
                digests = {f'{target_dir}/{name}': hashlib.sha256(data).hexdigest() for name, data in files}
                await box._cleanup_file_batch(
                    run.query,
                    self._delete_request(binding.io_scope, {path: digests[path] for path in written}),
                    'incomplete attachment batch',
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

    async def cleanup_file_batch(self, query, request, subject, *, expected_session_generation: str | None):
        box = self._box
        run = BoxRunGuard(query)

        async def clean():
            # A reused Query can move to a different run before the child starts.
            run.check_target()
            return await box._execute_spec_payload_result(
                {'timeout_sec': 30},
                query,
                file_request=request,
                prepare_artifacts=False,
                allow_timeout_recovery=False,
                expected_session_generation=expected_session_generation,
            )

        cleanup = asyncio.create_task(clean())
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
            except Exception:
                break
        if cleanup.cancelled() or cleanup.exception() is not None or not cleanup.result().ok:
            box.ap.logger.warning(f'Failed to clean network {subject}')
        if interrupted:
            raise asyncio.CancelledError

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

    async def read_selected_files_network(self, query, paths):
        box = self._box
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
            preparation = asyncio.create_task(prepare())
            try:
                metadata = await asyncio.shield(preparation)
            except asyncio.CancelledError:
                while not preparation.done():
                    try:
                        await asyncio.shield(preparation)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not preparation.cancelled():
                    preparation.exception()
                raise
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
                entries.append(
                    {
                        'name': source_path,
                        'content': content,
                        'digest': digest,
                        '_session_generation': generation,
                        '_io_scope': request.io_scope,
                    }
                )
            await box._validated_execution_context(context)
            run.check_target()
            return entries
        finally:
            if run.can_cleanup():
                await box._cleanup_file_batch(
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

    async def materialize_inbound_attachments(
        self, query: pipeline_query.Query, *, attachment: tuple[str, object] | None = None
    ) -> list[dict]:
        """Persist message-chain attachments into the sandbox inbox.

        Returns a list of ``{path, name, type, size}`` describing what was
        written, so the runner can tell the LLM the exact in-sandbox paths.
        Returns ``[]`` when sandbox is unavailable or there are no attachments.
        """
        box = self._box
        if not box._available:
            return []

        run = BoxRunGuard(query) if attachment is not None or run_context(query).binding is not None else None
        if box._cloud_managed:
            await box.require_workspace_sandbox(box._query_execution_context(query))
            if run is not None:
                run.check_target()

        # The Runner selects a pre-authorized ref. Never rewrite the parent message chain.
        key, component = attachment if attachment is not None else (None, None)
        message_chain = (component,) if attachment is not None else getattr(query, 'message_chain', None)
        if not message_chain:
            return []

        type_map = [
            (platform_message.Image, 'Image', 'image', 'png'),
            (platform_message.Voice, 'Voice', 'voice', 'wav'),
            (platform_message.File, 'File', 'file', 'bin'),
        ]

        pending: list[tuple[str, bytes]] = []
        descriptors: list[dict] = []
        index = 0
        for component in message_chain:
            matched = None
            for cls, kind, prefix, default_ext in type_map:
                if isinstance(component, cls):
                    matched = (kind, prefix, default_ext)
                    break
            if matched is None:
                continue
            kind, prefix, default_ext = matched

            if key is not None:
                from ..agent.runner.dashboard_inputs import bound_input
                from ..agent.runner.input_spool import SpoolError
                from ..agent.runner.output_files import run_artifact_context

                inputs = run.run.inputs
                run_id = run.binding.run_id
                try:
                    async with inputs.access(query, run_id, key):
                        bound = bound_input(query, key, component)
                        run.check_target()
                        data, _ = await inputs.read_whole(
                            query,
                            run_id,
                            key,
                            component,
                            bound=bound,
                            ap=box.ap,
                            context=run_artifact_context(query) if bound else None,
                            limit=box.ATTACHMENT_MAX_BYTES,
                        )
                except SpoolError as exc:
                    run.check_target()
                    raise BoxValidationError(f'Failed to import input attachment {key}: {exc}') from exc
                # Never hold the input lock while validating or writing to the Runtime.
                run.check_target()
            else:
                payload = await box._component_to_bytes(component, getattr(query, 'adapter', None))
                if payload is None:
                    continue
                data, _mime = payload
            if not data or len(data) > box.ATTACHMENT_MAX_BYTES:
                continue

            index += 1
            raw_name = getattr(component, 'name', None) or f'{prefix}_{index}.{default_ext}'
            safe_name = box._sanitize_attachment_name(raw_name, f'{prefix}_{index}.{default_ext}')
            pending.append((safe_name, data))
            descriptors.append(
                {
                    'name': safe_name,
                    'type': kind,
                    'size': len(data),
                }
            )

        if not pending:
            return []
        if run is None:
            raise BoxValidationError('Runner must bind a Box before importing files')
        run.check_target()
        binding = run.binding
        scope = binding.io_scope
        # Each Runner ref keeps its own directory and content across timeout recovery.
        if key is not None:
            scope = binding.input_scope(key)
            digest = hashlib.sha256(pending[0][1]).hexdigest()
            if binding.input_digests.get(scope, digest) != digest:
                raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            binding.import_scopes.add(scope)
        target_dir = f'{box.INBOX_MOUNT_DIR}/{scope}'
        await self.write_files_network(run, target_dir, pending)
        if key is not None:
            binding.input_digests[scope] = digest

        for desc in descriptors:
            desc['path'] = f'{target_dir}/{desc["name"]}'
        box.ap.logger.info(
            f'Materialized {len(descriptors)} inbound attachment(s) into sandbox: '
            f'run_id={binding.run_id} dir={target_dir}'
        )
        return descriptors

    async def collect_selected_files(self, query, paths):
        box = self._box
        if not box._available:
            raise BoxError('Box runtime is not available')
        entries = await box._read_selected_files_network(query, paths)
        if len(entries) != len(paths) or {e['name'] for e in entries} != set(paths):
            raise BoxValidationError('Incomplete selected file export; files were retained')
        return box._classify_outbound_entries(entries, include_source_path=True)

    async def clear_selected_files(self, query, items):
        box = self._box

        warning = 'Files accepted, but cleanup failed; do not repeat delivery.'
        generations = {item.get('_session_generation') for item in items}
        if len(generations) != 1 or None in generations:
            return warning
        pinned = generations.pop()
        binding = run_context(query).binding
        if (
            binding is None
            or binding.session_generation != pinned
            or binding.timed_out_reset
            or any(item.get('_io_scope') != binding.io_scope for item in items)
        ):
            return warning
        digests = {
            item['_outbox_path']: (
                item['digest']
                if 'content' in item
                else hashlib.sha256(base64.b64decode(item['base64'].split(';base64,')[-1])).hexdigest()
            )
            for item in items
        }
        try:
            result = await box._execute_spec_payload_result(
                {'timeout_sec': 120},
                query,
                file_request=self._delete_request(binding.io_scope, digests),
                prepare_artifacts=False,
                allow_timeout_recovery=False,
                expected_session_generation=pinned,
            )
        except BoxSessionNotFoundError:
            return warning
        return None if result.ok else warning

    @staticmethod
    def classify_outbound_entries(entries: list[dict], *, include_source_path: bool = False) -> list[dict]:
        """Classify outbox files into Image/Voice/File component descriptors."""
        image_exts = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}
        voice_exts = {'wav', 'mp3', 'silk', 'amr', 'ogg', 'm4a', 'aac'}
        mime_by_ext = {
            'png': 'image/png',
            'jpg': 'image/jpeg',
            'jpeg': 'image/jpeg',
            'gif': 'image/gif',
            'webp': 'image/webp',
            'bmp': 'image/bmp',
        }
        attachments: list[dict] = []
        for entry in entries or []:
            name = str(entry.get('name', '') or '')
            b64 = entry.get('b64')
            content = entry.get('content')
            if not name or (not isinstance(b64, str) and not isinstance(content, bytes)):
                continue
            ext = name.rsplit('.', 1)[-1].lower() if '.' in name else ''
            base_name = os.path.basename(name)
            if ext in image_exts:
                kind, mime = 'Image', mime_by_ext.get(ext, 'image/png')
            elif ext in voice_exts:
                kind, mime = 'Voice', f'audio/{ext}'
            else:
                kind, mime = 'File', None
            item = {'type': kind, 'name': base_name}
            if isinstance(content, bytes):
                item.update(
                    content=content,
                    digest=entry['digest'],
                    mime_type=mime or mimetypes.guess_type(base_name)[0] or 'application/octet-stream',
                )
            else:
                item['base64'] = f'data:{mime};base64,{b64}' if mime else b64
            if include_source_path:
                item['_outbox_path'] = name
                if '_session_generation' in entry:
                    item['_session_generation'] = entry['_session_generation']
                    item['_io_scope'] = entry.get('_io_scope')
            attachments.append(item)
        return attachments
