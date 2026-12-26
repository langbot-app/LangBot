from __future__ import annotations

import asyncio
import datetime
import functools
import os
import re
from pathlib import Path
from typing import Any

import sqlalchemy

from ....storage.media import DEFAULT_MAX_SIZE_MB
from ....entity.persistence.artifact import Artifact, ArtifactReference
from ....entity.persistence.content import ContentObject

from ....core import app
from ....entity.persistence import bstorage as persistence_bstorage
from ....entity.persistence import monitoring as persistence_monitoring
from ....entity.persistence import rag as persistence_rag
from ..authz import WorkspaceRequiredError
from ..context import ExecutionContext
from .tenant import TenantContext, require_workspace_uuid


LOG_FILE_PATTERN = re.compile(r'^langbot-(\d{4}-\d{2}-\d{2})\.log(?:\.wf)?(?:\.\d+)?$')
DEFAULT_UPLOAD_FILE_RETENTION_DAYS = 7
DEFAULT_LOG_RETENTION_DAYS = 3
DEFAULT_MAX_FILES_PER_RUN = 1000
HARD_MAX_FILES_PER_RUN = 10000
UPLOAD_OWNER_TYPES = ('upload_image', 'upload_document', 'upload')


def _workspace_scope(method):
    """Bind maintenance work to a Workspace without spanning external I/O."""

    @functools.wraps(method)
    async def wrapped(self, context, *args, **kwargs):
        workspace_uuid = require_workspace_uuid(context)
        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        tenant_scope = getattr(persistence_mgr, 'tenant_scope', None)
        cloud_runtime = getattr(getattr(persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:
            if not callable(tenant_scope):
                raise RuntimeError('Cloud maintenance requires an explicit tenant scope')
            async with tenant_scope(workspace_uuid):
                return await method(self, context, *args, **kwargs)
        return await method(self, context, *args, **kwargs)

    return wrapped


class MaintenanceService:
    """Storage maintenance and diagnostics."""

    ap: app.Application

    def __init__(self, ap: app.Application) -> None:
        self.ap = ap

    def _max_files_per_run(self) -> int:
        cleanup_cfg = (
            getattr(getattr(self.ap, 'instance_config', None), 'data', {}).get('storage', {}).get('cleanup', {})
        )
        value = self._positive_int(
            cleanup_cfg.get('max_files_per_run', DEFAULT_MAX_FILES_PER_RUN),
            DEFAULT_MAX_FILES_PER_RUN,
            'storage.cleanup.max_files_per_run',
        )
        return min(value, HARD_MAX_FILES_PER_RUN)

    @_workspace_scope
    async def cleanup_expired_files(self, context: ExecutionContext) -> dict[str, int]:
        if not isinstance(context, ExecutionContext):
            raise WorkspaceRequiredError('Storage cleanup requires an ExecutionContext')
        require_workspace_uuid(context)
        cleanup_cfg = self.ap.instance_config.data.get('storage', {}).get('cleanup', {})
        upload_retention_days = self._positive_int(
            cleanup_cfg.get('uploaded_file_retention_days'),
            DEFAULT_UPLOAD_FILE_RETENTION_DAYS,
            'storage.cleanup.uploaded_file_retention_days',
        )
        log_retention_days = self._positive_int(
            cleanup_cfg.get('log_retention_days'),
            DEFAULT_LOG_RETENTION_DAYS,
            'storage.cleanup.log_retention_days',
        )
        media_cfg = self.ap.instance_config.data.get('storage', {}).get('media_cache', {})
        media_retention_days = self._positive_int(
            media_cfg.get('retention_days'),
            30,
            'storage.media_cache.retention_days',
        )
        media_max_size_mb = self._non_negative_int(
            media_cfg.get('max_size_mb'),
            DEFAULT_MAX_SIZE_MB,
            'storage.media_cache.max_size_mb',
        )
        media_cache = getattr(getattr(self.ap, 'storage_mgr', None), 'media_cache', None)
        is_singleton = await self._is_oss_singleton(context)
        media_cleanup = (
            await media_cache.cleanup(
                media_retention_days,
                media_max_size_mb,
            )
            if media_cache is not None and is_singleton
            else {}
        )

        result = {
            'uploaded_files': await self._cleanup_expired_uploaded_files(context, upload_retention_days),
            'log_files': await asyncio.to_thread(
                self._cleanup_expired_log_files,
                log_retention_days,
            )
            if is_singleton
            else 0,
        }
        if media_cache is not None and is_singleton:
            result['media_files'] = media_cleanup.get('expired_deleted', 0) + media_cleanup.get('size_deleted', 0)
        if media_cache is not None:
            from ....storage.inline_media_cleanup import cleanup_inline_media

            result['inline_media_records'] = await cleanup_inline_media(self.ap, context, media_retention_days)
        artifact_service = getattr(self.ap, 'artifact_service', None)
        if artifact_service is not None:
            result['artifacts'] = await artifact_service.collect_expired(context)
        return result

    async def get_storage_analysis(self, context: TenantContext) -> dict[str, Any]:
        require_workspace_uuid(context)
        cleanup_cfg = self.ap.instance_config.data.get('storage', {}).get('cleanup', {})
        upload_retention_days = self._positive_int(
            cleanup_cfg.get('uploaded_file_retention_days'),
            DEFAULT_UPLOAD_FILE_RETENTION_DAYS,
            'storage.cleanup.uploaded_file_retention_days',
        )
        log_retention_days = self._positive_int(
            cleanup_cfg.get('log_retention_days'),
            DEFAULT_LOG_RETENTION_DAYS,
            'storage.cleanup.log_retention_days',
        )

        database_cfg = self.ap.instance_config.data.get('database', {})
        database_type = database_cfg.get('use', 'sqlite')
        database_path = (
            Path(database_cfg.get('sqlite', {}).get('path', 'data/langbot.db')) if database_type == 'sqlite' else None
        )
        is_oss_singleton = await self._is_oss_singleton(context)
        if is_oss_singleton:
            roots: list[tuple[str, Path | None]] = [
                ('database', database_path),
                ('logs', Path('data/logs')),
                ('storage', Path('data/storage')),
                ('vector_store', Path('data/chroma')),
                ('temp', Path('data/temp')),
            ]
        else:
            scoped_storage_path = Path('data/storage') / self.ap.storage_mgr.scoped_prefix(context)
            roots = [('storage', scoped_storage_path)]

        skill_repository = getattr(self.ap, 'skill_repository', None)
        if skill_repository is not None:
            roots.append(('skills', Path(skill_repository.storage_root(context))))

        sections = await asyncio.to_thread(self._collect_sections, roots)
        runtime_processes = await self._runtime_storage_processes(
            context,
            core_sections=sections,
            include_instance_storage=is_oss_singleton,
        )

        monitoring_counts = await self._monitoring_counts(context)
        binary_storage = await self._binary_storage_stats(context)
        upload_candidates = await self._expired_uploaded_candidates(context, upload_retention_days)
        log_candidates = (
            await asyncio.to_thread(
                self._expired_log_candidates,
                log_retention_days,
            )
            if is_oss_singleton
            else []
        )

        return {
            'generated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
            'cleanup_policy': {
                'uploaded_file_retention_days': upload_retention_days,
                'log_retention_days': log_retention_days,
            },
            'sections': sections,
            'processes': runtime_processes,
            'file_resources': await self._file_resources(context, include_instance=is_oss_singleton),
            'total_size_bytes': sum(
                int(process.get('size_bytes') or 0)
                for process in runtime_processes
                if process.get('status') == 'available'
            ),
            'database': {
                'type': database_type,
                'monitoring_counts': monitoring_counts,
                'binary_storage': binary_storage,
            },
            'cleanup_candidates': {
                'uploaded_files': upload_candidates,
                'log_files': log_candidates,
            },
            'tasks': self.ap.task_mgr.get_stats() if is_oss_singleton and self.ap.task_mgr else {},
        }

    async def _runtime_storage_processes(
        self,
        context: TenantContext,
        *,
        core_sections: list[dict[str, Any]],
        include_instance_storage: bool,
    ) -> list[dict[str, Any]]:
        core_process = {
            'key': 'langbot',
            'status': 'available',
            'source': 'local_process',
            'size_bytes': sum(int(item.get('size_bytes') or 0) for item in core_sections),
            'directories': [
                {
                    **item,
                    'kind': 'root',
                    'error_count': 0,
                }
                for item in core_sections
            ],
        }

        plugin_task = self._plugin_runtime_storage_process(include_instance_storage)
        box_task = self._box_runtime_storage_process(context)
        plugin_process, box_process = await asyncio.gather(plugin_task, box_task)
        return [core_process, plugin_process, box_process]

    async def _plugin_runtime_storage_process(self, include_instance_storage: bool) -> dict[str, Any]:
        if not include_instance_storage:
            return self._unavailable_process(
                'plugin_runtime',
                'not_applicable',
                'Instance-wide Plugin Runtime storage is hidden in multi-Workspace deployments',
            )

        connector = getattr(self.ap, 'plugin_connector', None)
        if connector is None or not getattr(connector, 'is_enable_plugin', True):
            return self._unavailable_process('plugin_runtime', 'disabled', 'Plugin Runtime is disabled')
        runtime_handler = getattr(connector, 'handler', None)
        get_analysis = getattr(runtime_handler, 'get_storage_analysis', None)
        if not callable(get_analysis):
            return self._unavailable_process(
                'plugin_runtime',
                'unavailable',
                'Plugin Runtime does not support storage analysis',
            )
        try:
            result = await get_analysis()
        except Exception as exc:
            self.ap.logger.warning(f'Failed to collect Plugin Runtime storage analysis: {exc}')
            return self._unavailable_process('plugin_runtime', 'unavailable', str(exc))
        return self._available_process('plugin_runtime', result, source='runtime_rpc')

    async def _box_runtime_storage_process(self, context: TenantContext) -> dict[str, Any]:
        box_service = getattr(self.ap, 'box_service', None)
        if box_service is None or not getattr(box_service, 'enabled', True):
            return self._unavailable_process('box_runtime', 'disabled', 'Box Runtime is disabled')
        get_analysis = getattr(box_service, 'get_storage_analysis', None)
        if not callable(get_analysis):
            return self._unavailable_process(
                'box_runtime',
                'unavailable',
                'Box Runtime does not support storage analysis',
            )
        try:
            result = await get_analysis(context)
        except Exception as exc:
            self.ap.logger.warning(f'Failed to collect Box Runtime storage analysis: {exc}')
            return self._unavailable_process('box_runtime', 'unavailable', str(exc))
        return self._available_process('box_runtime', result, source='runtime_rpc')

    @staticmethod
    def _available_process(key: str, result: Any, *, source: str) -> dict[str, Any]:
        payload = result if isinstance(result, dict) else {}
        directories = payload.get('directories')
        if not isinstance(directories, list):
            directories = []
        return {
            'key': key,
            'status': 'available',
            'source': source,
            'size_bytes': int(payload.get('size_bytes') or 0),
            'directories': directories,
            'active_sessions': payload.get('active_sessions'),
            'managed_processes': payload.get('managed_processes'),
            **(
                {'workspace_usage': payload['workspace_usage']}
                if key == 'box_runtime' and 'workspace_usage' in payload
                else {}
            ),
        }

    @staticmethod
    def _unavailable_process(key: str, status: str, error: str) -> dict[str, Any]:
        return {
            'key': key,
            'status': status,
            'source': 'runtime_rpc',
            'size_bytes': None,
            'directories': [],
            'error': error,
        }

    def _collect_sections(
        self,
        roots: list[tuple[str, Path | None]],
    ) -> list[dict[str, Any]]:
        sections = []
        for key, path in roots:
            sections.append(
                {
                    'key': key,
                    'path': str(path) if path else '',
                    'exists': path.exists() if path else False,
                    'size_bytes': self._path_size(path) if path else 0,
                    'file_count': self._file_count(path) if path else 0,
                }
            )
        return sections

    async def _is_oss_singleton(self, context: TenantContext) -> bool:
        try:
            await self.ap.workspace_service.get_local_execution_binding(
                require_workspace_uuid(context),
                expected_generation=getattr(context, 'placement_generation', None),
            )
        except Exception:
            return False
        return True

    async def _cleanup_expired_uploaded_files(
        self,
        context: ExecutionContext,
        retention_days: int,
    ) -> int:
        if getattr(self.ap.storage_mgr, 'persistent_content', False) is True:
            # Persistent-content retention must not delete the old import source.
            return 0
        provider = self.ap.storage_mgr.storage_provider
        provider_name = provider.__class__.__name__
        if provider_name == 'LocalStorageProvider':
            candidates = await asyncio.to_thread(
                self._expired_local_upload_candidates,
                context,
                retention_days,
                True,
            )
            candidates = await self._exclude_ingestion_uploads(context, candidates)
            return await asyncio.to_thread(
                self._delete_local_candidates,
                candidates,
            )

        if provider_name == 'S3StorageProvider':
            return await self._cleanup_expired_s3_uploaded_files(context, retention_days)

        return 0

    async def _exclude_ingestion_uploads(
        self, context: TenantContext, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Keep source material for active or unacknowledged remote ingestion."""
        protected = set()
        for offset in range(0, len(candidates), 500):
            keys = [item['key'] for item in candidates[offset : offset + 500]]
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_rag.File.file_name)
                .where(persistence_rag.File.workspace_uuid == require_workspace_uuid(context))
                .where(persistence_rag.File.status.in_(['pending', 'processing', 'interrupted']))
                .where(persistence_rag.File.file_name.in_(keys))
            )
            protected.update(result.scalars().all())
        return [item for item in candidates if item['key'] not in protected]

    async def _expired_uploaded_candidates(
        self,
        context: TenantContext,
        retention_days: int,
    ) -> list[dict[str, Any]]:
        provider_name = self.ap.storage_mgr.storage_provider.__class__.__name__
        if provider_name == 'LocalStorageProvider':
            return await asyncio.to_thread(
                self._expired_local_upload_candidates,
                context,
                retention_days,
            )
        if provider_name == 'S3StorageProvider':
            return await self._expired_s3_upload_candidates(context, retention_days)
        return []

    async def _cleanup_expired_s3_uploaded_files(
        self,
        context: ExecutionContext,
        retention_days: int,
    ) -> int:
        provider = self.ap.storage_mgr.storage_provider
        candidates = await self._expired_s3_upload_candidates(context, retention_days)
        candidates = await self._exclude_ingestion_uploads(context, candidates)
        deleted = 0
        for item in candidates:
            await provider.delete(item['key'])
            deleted += 1
        return deleted

    async def _expired_s3_upload_candidates(
        self,
        context: TenantContext,
        retention_days: int,
    ) -> list[dict[str, Any]]:
        provider = self.ap.storage_mgr.storage_provider
        run_io = getattr(provider, '_run_io', None)
        if callable(run_io):
            return await run_io(
                self._expired_s3_upload_candidates_sync,
                context,
                retention_days,
            )
        return await asyncio.to_thread(
            self._expired_s3_upload_candidates_sync,
            context,
            retention_days,
        )

    def _expired_s3_upload_candidates_sync(
        self,
        context: TenantContext,
        retention_days: int,
    ) -> list[dict[str, Any]]:
        provider = self.ap.storage_mgr.storage_provider
        cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=retention_days)
        candidates = []
        max_candidates = self._max_files_per_run()
        paginator = provider.s3_client.get_paginator('list_objects_v2')

        seen_prefixes: set[str] = set()
        for owner_type in UPLOAD_OWNER_TYPES:
            prefix = self.ap.storage_mgr.scoped_prefix(context, owner_type=owner_type)
            if prefix in seen_prefixes:
                continue
            seen_prefixes.add(prefix)
            for page in paginator.paginate(Bucket=provider.bucket_name, Prefix=prefix):
                for obj in page.get('Contents', []):
                    key = obj.get('Key', '')
                    last_modified = obj.get('LastModified')
                    if not self._is_uploaded_file_key(context, key):
                        continue
                    if last_modified and last_modified < cutoff:
                        candidates.append(
                            {
                                'key': key,
                                'size_bytes': obj.get('Size', 0),
                                'modified_at': last_modified.isoformat(),
                            }
                        )
                        if len(candidates) >= max_candidates:
                            return candidates

        return candidates

    def _delete_local_candidates(self, candidates: list[dict[str, Any]]) -> int:
        deleted = 0
        for item in candidates:
            try:
                os.remove(item['path'])
                deleted += 1
            except FileNotFoundError:
                pass
            except Exception as e:
                self.ap.logger.warning(f'Failed to delete expired uploaded file {item["key"]}: {e}')
        return deleted

    def _cleanup_expired_log_files(self, retention_days: int) -> int:
        deleted = 0
        for item in self._expired_log_candidates(retention_days, include_paths=True):
            try:
                os.remove(item['path'])
                deleted += 1
            except FileNotFoundError:
                pass
            except Exception as e:
                self.ap.logger.warning(f'Failed to delete expired log file {item["name"]}: {e}')
        return deleted

    def _expired_local_upload_candidates(
        self,
        context: TenantContext,
        retention_days: int,
        include_paths: bool = False,
    ) -> list[dict[str, Any]]:
        storage_root = Path('data/storage')
        cutoff = datetime.datetime.now().timestamp() - retention_days * 86400
        candidates = []
        max_candidates = self._max_files_per_run()
        seen_roots: set[Path] = set()
        for owner_type in UPLOAD_OWNER_TYPES:
            scoped_root = storage_root / self.ap.storage_mgr.scoped_prefix(context, owner_type=owner_type)
            if scoped_root in seen_roots:
                continue
            seen_roots.add(scoped_root)
            if not scoped_root.exists():
                continue
            for entry in scoped_root.rglob('*'):
                if not entry.is_file():
                    continue
                stat = entry.stat()
                if stat.st_mtime >= cutoff:
                    continue
                item = {
                    'key': entry.relative_to(storage_root).as_posix(),
                    'size_bytes': stat.st_size,
                    'modified_at': datetime.datetime.fromtimestamp(
                        stat.st_mtime,
                        datetime.timezone.utc,
                    ).isoformat(),
                }
                if include_paths:
                    item['path'] = str(entry)
                candidates.append(item)
                if len(candidates) >= max_candidates:
                    return candidates
        return candidates

    def _expired_log_candidates(self, retention_days: int, include_paths: bool = False) -> list[dict[str, Any]]:
        log_root = Path('data/logs')
        if not log_root.exists():
            return []

        cutoff_date = datetime.date.today() - datetime.timedelta(days=retention_days - 1)
        candidates = []
        for entry in log_root.iterdir():
            if not entry.is_file():
                continue
            match = LOG_FILE_PATTERN.match(entry.name)
            if not match:
                continue
            try:
                file_date = datetime.date.fromisoformat(match.group(1))
            except ValueError:
                continue
            if file_date >= cutoff_date:
                continue
            stat = entry.stat()
            item = {
                'name': entry.name,
                'date': file_date.isoformat(),
                'size_bytes': stat.st_size,
            }
            if include_paths:
                item['path'] = str(entry)
            candidates.append(item)
        return candidates

    def _is_uploaded_file_key(self, context: TenantContext, key: str) -> bool:
        return any(
            key.startswith(self.ap.storage_mgr.scoped_prefix(context, owner_type=owner_type))
            and self.ap.storage_mgr.is_scoped_object_key(key, expected_owner_type=owner_type)
            for owner_type in UPLOAD_OWNER_TYPES
        )

    async def _monitoring_counts(self, context: TenantContext) -> dict[str, int]:
        workspace_uuid = require_workspace_uuid(context)
        tables = {
            'messages': (persistence_monitoring.MonitoringMessage, persistence_monitoring.MonitoringMessage.id),
            'llm_calls': (persistence_monitoring.MonitoringLLMCall, persistence_monitoring.MonitoringLLMCall.id),
            'tool_calls': (persistence_monitoring.MonitoringToolCall, persistence_monitoring.MonitoringToolCall.id),
            'embedding_calls': (
                persistence_monitoring.MonitoringEmbeddingCall,
                persistence_monitoring.MonitoringEmbeddingCall.id,
            ),
            'errors': (persistence_monitoring.MonitoringError, persistence_monitoring.MonitoringError.id),
            'sessions': (
                persistence_monitoring.MonitoringSession,
                persistence_monitoring.MonitoringSession.session_id,
            ),
            'feedback': (persistence_monitoring.MonitoringFeedback, persistence_monitoring.MonitoringFeedback.id),
        }
        counts: dict[str, int] = {}
        for key, (model, column) in tables.items():
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(sqlalchemy.func.count(column)).where(model.workspace_uuid == workspace_uuid)
            )
            counts[key] = result.scalar() or 0
        return counts

    async def _file_resources(self, context: TenantContext, *, include_instance: bool) -> dict:
        """Keep logical assets, holds and backing bytes separate from process disk totals."""
        from ....agent.runner import input_spool, output_files
        from ....storage import artifacts

        workspace = require_workspace_uuid(context)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        # Fixed categories bound the result and keep holder IDs, object keys,
        # provider names and file contents out of the diagnostic surface.
        state = sqlalchemy.case(
            (Artifact.deleted_at.is_not(None), 'deleted'),
            (Artifact.expires_at.is_(None), 'no_expiry'),
            (Artifact.expires_at <= now, 'expired'),
            else_='expiring',
        )
        holder = sqlalchemy.case(
            (ArtifactReference.expires_at <= now, 'expired_lease'),
            (
                ArtifactReference.holder_type.in_(('read_lease', 'legacy_alias', 'run_input', 'principal')),
                ArtifactReference.holder_type,
            ),
            else_='business',
        )
        owner = sqlalchemy.case(
            (ContentObject.public_media.is_(True), 'public_media'),
            (ContentObject.owner_type.in_(('artifact', 'workspace_checkpoint')), ContentObject.owner_type),
            else_='other',
        )

        def grouped(section, model, category, size=None):
            return (
                sqlalchemy.select(
                    sqlalchemy.literal(section),
                    category,
                    sqlalchemy.func.count(),
                    sqlalchemy.func.sum(size) if size is not None else sqlalchemy.null(),
                )
                .where(model.workspace_uuid == workspace)
                .group_by(category)
            )

        # One tenant-scoped statement. A join would multiply bytes by the
        # number of references and omit orphaned objects waiting for cleanup.
        statement = sqlalchemy.union_all(
            grouped('artifacts', Artifact, state, Artifact.size),
            grouped('references', ArtifactReference, holder),
            grouped('content_objects', ContentObject, owner, ContentObject.size),
        )
        result = await self.ap.persistence_mgr.execute_async(statement)
        resources = {
            'inputs': input_spool.resource_stats(include_instance=include_instance),
            'limits': {
                'max_artifact_bytes': artifacts.MAX_ARTIFACT_BYTES,
                'max_plugin_artifact_bytes': artifacts.MAX_PLUGIN_ARTIFACT_BYTES,
                'max_run_output_bytes': output_files.MAX_RUN_OUTPUT_BYTES,
                'max_run_output_files': output_files.MAX_RUN_OUTPUT_FILES,
            },
            'artifacts': {},
            'references': {},
            'content_objects': {},
        }
        for section, category, count, size in result.all():
            resources[section][category] = {'count': count}
            if size is not None:
                resources[section][category]['size_bytes'] = int(size)
        return resources

    async def _binary_storage_stats(self, context: TenantContext) -> dict[str, Any]:
        workspace_uuid = require_workspace_uuid(context)
        count_result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(sqlalchemy.func.count(persistence_bstorage.BinaryStorage.unique_key)).where(
                persistence_bstorage.BinaryStorage.workspace_uuid == workspace_uuid
            )
        )
        size_bytes = None
        try:
            size_result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(
                    sqlalchemy.func.sum(sqlalchemy.func.length(persistence_bstorage.BinaryStorage.value))
                ).where(persistence_bstorage.BinaryStorage.workspace_uuid == workspace_uuid)
            )
            size_bytes = size_result.scalar() or 0
        except Exception as e:
            self.ap.logger.warning(f'Failed to estimate binary storage size: {e}')

        return {
            'count': count_result.scalar() or 0,
            'size_bytes': size_bytes,
        }

    def _path_size(self, path: Path) -> int:
        if not path.exists():
            return 0
        if path.is_file():
            return path.stat().st_size
        total = 0
        for root, _, files in os.walk(path):
            for file_name in files:
                file_path = Path(root) / file_name
                try:
                    total += file_path.stat().st_size
                except FileNotFoundError:
                    pass
        return total

    def _file_count(self, path: Path) -> int:
        if not path.exists():
            return 0
        if path.is_file():
            return 1
        count = 0
        for _, _, files in os.walk(path):
            count += len(files)
        return count

    def _non_negative_int(self, value: Any, default: int, name: str) -> int:
        if value is None:
            # An empty YAML key means "use the default"; warning here would log
            # once per Workspace on every maintenance pass.
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            self.ap.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        if parsed < 0:
            self.ap.logger.warning(f'{name} must be non-negative: {value!r}, using {default}')
            return default
        return parsed

    def _positive_int(self, value: Any, default: int, name: str) -> int:
        if value is None:
            # An empty YAML key means "use the default"; warning here would log
            # once per Workspace on every maintenance pass.
            return default
        try:
            parsed = int(value)
        except (TypeError, ValueError):
            self.ap.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        if parsed < 1:
            self.ap.logger.warning(f'Invalid {name}: {value!r}, using {default}')
            return default
        return parsed
