from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import json
import mimetypes
import os
import posixpath
import re
import uuid
from typing import TYPE_CHECKING

from langbot_plugin.box.errors import BoxError, BoxSessionNotFoundError, BoxValidationError
from langbot_plugin.box.models import BoxHostMountMode

from ..i18n import t
from .binding import BoxRunGuard
from .compat import box_api
from .export_errors import export_error, script_export_error, transport_export_error

if TYPE_CHECKING:
    import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query

    from .service import BoxService

_MIB = 1024 * 1024
ATTACHMENT_MAX_BYTES = 10 * _MIB
ATTACHMENT_MAX_FILES = 20
ATTACHMENT_MAX_TOTAL_BYTES = 50 * _MIB


class AttachmentLimit:
    """Expose the current class or instance limit, including legacy overrides."""

    def __set_name__(self, owner, name):
        self._legacy_name = '_' + name

    def __get__(self, instance, owner) -> int:
        return getattr(owner if instance is None else instance, self._legacy_name)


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

    def attachment_query_key(self, query: pipeline_query.Query) -> str:
        box = self._box
        binding = getattr(query, '_box_binding', None)
        if binding is not None:
            return binding.io_scope
        query_uuid = str(getattr(query, 'query_uuid', '') or '').strip()
        if query_uuid:
            if query_uuid in {'.', '..'} or '/' in query_uuid or '\\' in query_uuid or '\x00' in query_uuid:
                raise BoxValidationError('Query attachment identity is invalid')
            return query_uuid
        if box._cloud_managed:
            raise BoxValidationError('Cloud attachment transfer requires query_uuid')
        return str(query.query_id)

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

    async def write_files_into_sandbox(
        self,
        query: pipeline_query.Query,
        subdir: str,
        target_mount_dir: str,
        files: list[tuple[str, bytes]],
    ) -> list[str]:
        """Write *files* (name, bytes) into the per-query sandbox directory via Box RPC."""
        box = self._box
        if not files:
            return []
        return await box._write_files_network(query, target_mount_dir, files)

    async def write_files_network(self, query, target_dir, files):
        box = self._box
        run = BoxRunGuard(box, query)
        binding = run.binding
        generation = binding.session_generation
        if (
            len(files) > box._ATTACHMENT_MAX_FILES
            or sum(len(data) for _, data in files) > box._ATTACHMENT_MAX_TOTAL_BYTES
        ):
            raise BoxValidationError('Input attachments exceed the file count or total size limit')
        names = [_validate_filename_component(name) for name, _ in files]
        if len(set(names)) != len(names):
            raise BoxValidationError('Input attachment filenames must be unique within a batch')
        if any(len(data) > box._ATTACHMENT_MAX_BYTES for _, data in files):
            raise BoxValidationError('Input attachment exceeds the per-file size limit')
        context = await box.require_workspace_sandbox(run.context)
        written = []
        try:
            for name, data in files:
                run.check()
                path = f'{target_dir}/{name}'
                written.append(path)
                binding.needs_file_cleanup = True
                await box.client.upload_file(
                    binding.session_id,
                    path,
                    data,
                    action_context=box_api(box).action_context(context),
                    expected_session_generation=generation,
                )
            await box._validated_execution_context(context)
            run.check()
            return written
        except BaseException:
            if written and run.can_cleanup():
                from .selected_files import selected_files_script

                digests = {f'{target_dir}/{name}': hashlib.sha256(data).hexdigest() for name, data in files}
                script = selected_files_script(
                    written,
                    max_file_bytes=box._ATTACHMENT_MAX_BYTES,
                    max_total_bytes=box._ATTACHMENT_MAX_TOTAL_BYTES,
                    cleanup=digests,
                )
                await box._cleanup_network_script(
                    query, script, 'incomplete attachment batch', expected_session_generation=generation
                )
            raise

    async def execute_file_script(
        self,
        query,
        script,
        *,
        prepare_artifacts: bool = True,
        allow_timeout_recovery: bool = True,
        expected_session_generation: str | None = None,
    ):
        box = self._box
        return await box._execute_spec_payload_result(
            {
                'cmd': f"python3 - <<'LBPY'\n{script}\nLBPY",
                'timeout_sec': 30,
                'session_id': box.resolve_box_session_id(query),
            },
            query,
            prepare_artifacts=prepare_artifacts,
            allow_timeout_recovery=allow_timeout_recovery,
            expected_session_generation=expected_session_generation,
        )

    async def cleanup_network_script(self, query, script, subject, *, expected_session_generation: str | None = None):
        box = self._box
        # Pin the binding before scheduling. The parent can be rebound before
        # the child first runs, while the shared RunOutputs still signals close.
        cleanup = asyncio.create_task(
            box._execute_file_script(
                copy.copy(query),
                script,
                prepare_artifacts=False,
                allow_timeout_recovery=False,
                expected_session_generation=expected_session_generation,
            )
        )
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

    async def file_metadata(
        self,
        query,
        script,
        paths=None,
        *,
        allow_timeout_recovery: bool = True,
        expected_session_generation: str | None = None,
    ):
        box = self._box
        result = await box._execute_file_script(
            query,
            script,
            allow_timeout_recovery=allow_timeout_recovery,
            expected_session_generation=expected_session_generation,
        )
        if not result.ok:
            failure = script_export_error(
                result.stderr or '',
                result.exit_code,
                {
                    'file_bytes': box._ATTACHMENT_MAX_BYTES,
                    'collection_bytes': box._ATTACHMENT_MAX_TOTAL_BYTES,
                    'file_count': box._ATTACHMENT_MAX_FILES,
                    'depth': 8,
                    'entries': 512,
                    'directories': 64,
                },
                selected_paths=paths,
            )
            raise failure or BoxValidationError(
                f'Failed to prepare sandbox files (exit code {result.exit_code}); no files were accepted by this attempt: '
                f'{(result.stderr or "")[-4000:]}'
            )
        failure = transport_export_error(result.stdout)
        if failure is not None:
            raise failure
        try:
            result = json.loads(result.stdout)
            if not isinstance(result, list) or len(result) > box._ATTACHMENT_MAX_FILES:
                raise ValueError('Invalid file list')
            return result
        except (TypeError, ValueError) as exc:
            raise export_error('invalid_response') from exc

    async def read_selected_files_network(self, query, paths):
        box = self._box
        from .selected_files import selected_files_script, selected_files_cleanup_script

        if not paths:
            return []
        run = BoxRunGuard(box, query)
        binding = run.binding
        generation = binding.session_generation
        context = await box.require_workspace_sandbox(run.context)
        run.check()
        if (
            box.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError(
                'Network export requires a writable workspace for temporary snapshots; use a writable profile'
            )
        root = (
            '/workspace/.langbot-snapshots/' + box._attachment_query_key(query) + '/.langbot-export-' + uuid.uuid4().hex
        )
        script = selected_files_script(
            paths,
            max_file_bytes=box._ATTACHMENT_MAX_BYTES,
            max_total_bytes=box._ATTACHMENT_MAX_TOTAL_BYTES,
            snapshot_root=root,
        )
        try:
            preparation = asyncio.create_task(
                box._file_metadata(
                    copy.copy(query),
                    script,
                    paths,
                    allow_timeout_recovery=False,
                    expected_session_generation=generation,
                )
            )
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
            total = 0
            for index, (source_path, item) in enumerate(zip(paths, metadata, strict=True)):
                if not isinstance(item, dict) or type(item.get('index')) is not int or item['index'] != index:
                    raise export_error('invalid_response')
                snapshot_path = item.get('snapshot_path')
                if not isinstance(snapshot_path, str) or posixpath.basename(
                    posixpath.dirname(snapshot_path)
                ) != posixpath.basename(root):
                    raise export_error('invalid_response')
                filename = posixpath.basename(snapshot_path)
                if not re.fullmatch(r'[0-9a-f]{32}[.]bin', filename):
                    raise export_error('invalid_response')
                size = item.get('size')
                if type(size) is not int or size < 0 or size > box._ATTACHMENT_MAX_BYTES:
                    raise export_error('invalid_response')
                total += size
                if total > box._ATTACHMENT_MAX_TOTAL_BYTES:
                    raise export_error('invalid_response')
                run.check()
                content = await box.client.download_file(
                    run.session_id,
                    root + '/' + filename,
                    action_context=box_api(box).action_context(context),
                    expected_session_generation=generation,
                )
                digest = hashlib.sha256(content).hexdigest()
                if len(content) != size or digest != item.get('sha256'):
                    raise export_error('invalid_response')
                entries.append(
                    {'name': source_path, 'content': content, 'digest': digest, '_session_generation': generation}
                )
            await box._validated_execution_context(context)
            run.check()
            return entries
        finally:
            if run.can_cleanup():
                await box._cleanup_network_script(
                    query,
                    selected_files_cleanup_script(root),
                    'export snapshot',
                    expected_session_generation=generation,
                )

    async def export_skill_draft(self, query, sandbox_path: str) -> bytes:
        box = self._box
        run = BoxRunGuard(box, query)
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
        run.check()
        if (
            box.build_spec({'session_id': binding.session_id, **binding.spec}).host_path_mode
            == BoxHostMountMode.READ_ONLY
        ):
            raise BoxValidationError('Network Skill draft export requires a writable workspace')
        content = await box.client.download_file(
            run.session_id,
            sandbox_path,
            action_context=box._action_context(context),
            directory_archive=True,
            expected_session_generation=binding.session_generation,
        )
        if len(content) > 20 * _MIB:
            raise BoxValidationError('Skill draft archive exceeds the size limit (20 MiB)')
        await box._validated_execution_context(context)
        run.check()
        return content

    async def materialize_inbound_attachments(
        self, query: pipeline_query.Query, *, resolved: tuple[object, bytes] | None = None
    ) -> list[dict]:
        """Persist message-chain attachments into the sandbox inbox.

        Returns a list of ``{path, name, type, size}`` describing what was
        written, so the runner can tell the LLM the exact in-sandbox paths.
        Returns ``[]`` when sandbox is unavailable or there are no attachments.
        """
        box = self._box
        if not box._available:
            return []
        run = BoxRunGuard(box, query) if getattr(query, '_box_binding', None) is not None else None
        if box._cloud_managed:
            await box.require_workspace_sandbox(box._query_execution_context(query))

        import langbot_plugin.api.entities.builtin.platform.message as platform_message

        message_chain = [resolved[0]] if resolved is not None else getattr(query, 'message_chain', None)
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

            if resolved is not None:
                data = resolved[1]
            else:
                payload = await box._component_to_bytes(component, getattr(query, 'adapter', None))
                if payload is None:
                    continue
                data, _mime = payload
            if not data or len(data) > box._ATTACHMENT_MAX_BYTES:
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
        run.check()

        query_key = box._attachment_query_key(query)
        target_dir = f'{box.INBOX_MOUNT_DIR}/{query_key}'
        binding = run.binding
        # Runner imports use one stable directory per ref. An expiring URL can
        # resolve to different bytes later. Check before sending anything.
        digest = None
        if query_key in getattr(binding, 'import_scopes', ()):
            digest = hashlib.sha256(pending[0][1]).hexdigest()
            if binding.input_digests.get(query_key, digest) != digest:
                raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
        written = await box._write_files_into_sandbox(query, box.INBOX_SUBDIR, target_dir, pending)
        run.check()
        if digest is not None:
            binding.input_digests[query_key] = digest
        written_basenames = {os.path.basename(p) for p in written}

        result: list[dict] = []
        for desc in descriptors:
            if desc['name'] in written_basenames:
                desc['path'] = f'{target_dir}/{desc["name"]}'
                result.append(desc)
        if result:
            box.ap.logger.info(
                f'Materialized {len(result)} inbound attachment(s) into sandbox: '
                f'query_id={query.query_id} dir={target_dir}'
            )
        return result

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
        from .selected_files import selected_files_script

        warning = 'Files accepted, but cleanup failed; do not repeat delivery.'
        generations = {item['_session_generation'] for item in items if item.get('_session_generation')}
        if len(generations) > 1:
            return warning
        pinned = next(iter(generations), None)
        binding = getattr(query, '_box_binding', None)
        if pinned and binding is not None and (binding.session_generation != pinned or binding.timed_out_reset):
            return warning
        digests = {
            item['_outbox_path']: (
                item['digest']
                if 'content' in item
                else hashlib.sha256(base64.b64decode(item['base64'].split(';base64,')[-1])).hexdigest()
            )
            for item in items
        }
        script = selected_files_script(
            list(digests),
            max_file_bytes=box._ATTACHMENT_MAX_BYTES,
            max_total_bytes=box._ATTACHMENT_MAX_TOTAL_BYTES,
            cleanup=digests,
        )
        try:
            result = await box._execute_spec_payload_result(
                {
                    'cmd': f"python3 - <<'LBPY'\n{script}\nLBPY",
                    'timeout_sec': 120,
                    'session_id': box.resolve_box_session_id(query),
                },
                query,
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
            attachments.append(item)
        return attachments
