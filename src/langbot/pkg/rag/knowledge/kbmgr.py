from __future__ import annotations
import asyncio
import contextlib
import io
import inspect
import mimetypes
import os.path
import uuid
import weakref
import zipfile
from typing import Any

import sqlalchemy
from langbot_plugin.api.entities.builtin.rag import context as rag_context

from langbot.pkg.api.http.authz import Permission, WorkspaceRequiredError, require_permission
from langbot.pkg.api.authz import has_permission
from langbot.pkg.api.http.context import ExecutionContext, RequestContext
from langbot.pkg.api.http.service.tenant import TenantContext, require_workspace_uuid
from langbot.pkg.core import app, taskmgr
from langbot.pkg.core.task_boundary import run_in_workspace_uow
from langbot.pkg.entity.persistence import rag as persistence_rag
from langbot.pkg.i18n import t
from langbot.pkg.plugin.errors import PluginNotInstalledError
from langbot.pkg.persistence.repositories.plugin_settings import legacy_vision_settings
from langbot.pkg.rag.service.text_store import draft_document_id, draft_owner, upload_document_id
from langbot.pkg.workspace.startup import load_cloud_rows
from langbot.pkg.workspace.errors import WorkspaceInvariantError, WorkspaceNotFoundError
from langbot.pkg.telemetry import usage

from .vector_index import VectorIndexConflict
from .base import KnowledgeBaseInterface
from . import document_images, incremental
from .settings import LANGRAG_PLUGIN_ID, effective_retrieval_settings, retrieval_mode


_MAX_ZIP_ARCHIVE_ENTRIES = 1024
_MAX_ZIP_DOCUMENTS = 8
_MAX_ZIP_FILE_BYTES = 10 * 1024 * 1024
_MAX_ZIP_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
_MAX_ZIP_COMPRESSION_RATIO = 100


class RuntimeKnowledgeBase(KnowledgeBaseInterface):
    ap: app.Application

    knowledge_base_entity: persistence_rag.KnowledgeBase

    def __init__(
        self,
        ap: app.Application,
        knowledge_base_entity: persistence_rag.KnowledgeBase,
        execution_context: ExecutionContext,
    ):
        super().__init__(ap)
        self.knowledge_base_entity = knowledge_base_entity
        self.execution_context = execution_context
        # Shared across KB object reloads, but deliberately not a remote-work fence.
        self._ingestion_tasks = ap.__dict__.setdefault('_knowledge_ingestion_tasks', {})
        locks = ap.__dict__.setdefault('_knowledge_ingestion_locks', {})
        self.ingestion_admission_lock = locks.setdefault(
            (execution_context.workspace_uuid, self.get_uuid()), asyncio.Lock()
        )

    async def initialize(self):
        await self.reconcile_interrupted_ingestions(self.execution_context)

    async def reconcile_interrupted_ingestions(self, execution_context: ExecutionContext) -> None:
        """Persist loss of Host observation, never infer remote quiescence.

        A restarted Host cannot observe the old SDK request's outcome. Retain its
        row, upload and identity for operator reconciliation; do not retry/delete.
        The shared admission lock protects newly queued tasks during KB reloads.
        """
        async with self.ingestion_admission_lock:
            live_ids = [
                key[2]
                for key, task in self._ingestion_tasks.items()
                if key[:2] == (execution_context.workspace_uuid, self.get_uuid()) and not task.done()
            ]

            async def reconcile():
                await self._assert_execution_context(execution_context)
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.update(persistence_rag.File)
                    .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                    .where(persistence_rag.File.kb_id == self.get_uuid())
                    .where(persistence_rag.File.status.in_(['pending', 'processing']))
                    .where(persistence_rag.File.uuid.not_in(live_ids))
                    .values(status='interrupted')
                )

            await run_in_workspace_uow(self.ap, execution_context.workspace_uuid, reconcile)

    async def _assert_execution_context(self, execution_context: ExecutionContext) -> None:
        """Reject stale or cross-Workspace runtime access."""

        if not isinstance(execution_context, ExecutionContext):
            raise WorkspaceRequiredError('ExecutionContext is required for knowledge runtime access')
        if (
            execution_context.instance_uuid != self.execution_context.instance_uuid
            or execution_context.workspace_uuid != self.execution_context.workspace_uuid
            or execution_context.placement_generation != self.execution_context.placement_generation
        ):
            raise WorkspaceNotFoundError('Knowledge base not found')
        if self.knowledge_base_entity.workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceNotFoundError('Knowledge base not found')
        binding = await self.ap.workspace_service.get_execution_binding(
            execution_context.workspace_uuid,
            expected_generation=execution_context.placement_generation,
        )
        if binding.instance_uuid != execution_context.instance_uuid:
            raise WorkspaceNotFoundError('Knowledge base not found')

    async def _require_plugin_runtime_context(
        self,
        execution_context: ExecutionContext,
    ) -> ExecutionContext:
        """Fence every singleton Plugin Runtime call to this runtime KB."""

        await self._assert_execution_context(execution_context)
        return await self.ap.plugin_connector.require_workspace_context(execution_context)

    def _require_upload_object_key(
        self,
        execution_context: ExecutionContext,
        object_key: str,
    ) -> None:
        """Reject raw, cross-Workspace, stale, or non-upload object keys."""

        try:
            self.ap.storage_mgr.require_scoped_object_key(
                execution_context,
                object_key,
                expected_owner_type='upload_document',
            )
        except (WorkspaceRequiredError, ValueError) as exc:
            raise WorkspaceNotFoundError('Upload not found') from exc

    @usage.observe_runtime('kb.file.ingest')
    async def _store_file_task(
        self,
        execution_context: ExecutionContext,
        file: persistence_rag.File,
        task_context: taskmgr.TaskContext,
        file_size: int | None = None,
        source_context: RequestContext | None = None,
        archive=None,
        release_original: bool = False,
        temporary_upload: bool = False,
        convert_to_markdown: bool = True,
    ):
        key = (execution_context.workspace_uuid, self.get_uuid(), file.uuid)
        current_task = asyncio.current_task()
        existing = self._ingestion_tasks.get(key)
        if existing is not None and existing is not current_task and not existing.done():
            raise RuntimeError('Knowledge file ingestion is already running')
        self._ingestion_tasks[key] = current_task
        generation = upload_document_id(file.uuid) if self._supports_markdown_index() else None
        engine_document_id = None
        dispatched = False
        confirmed_failure = False
        cleanup_upload = False
        status_visible = False
        try:
            await run_in_workspace_uow(
                self.ap,
                execution_context.workspace_uuid,
                lambda: self._assert_execution_context(execution_context),
            )
            if not file.artifact_id:
                self._require_upload_object_key(execution_context, file.file_name)
            # Claim only pending work. Recovered/terminal rows cannot be replayed.
            status_visible = False
            for retry_delay in (0.0, 0.01, 0.05, 0.1):
                if retry_delay:
                    await asyncio.sleep(retry_delay)
                async with self.ingestion_admission_lock:
                    claimed = await self._set_file_status(
                        execution_context, file.uuid, 'processing', expected_statuses=('pending',)
                    )
                if claimed:
                    status_visible = True
                    break
            if not status_visible:
                raise WorkspaceNotFoundError('Knowledge file is missing, already claimed, or interrupted')

            task_context.set_current_action('Processing file')

            if file_size is None and not file.artifact_id:
                file_size = await self.ap.storage_mgr.size_scoped_object_key(
                    execution_context,
                    file.file_name,
                    expected_owner_type='upload_document',
                )

            # Detect MIME type from extension
            mime_type, _ = mimetypes.guess_type(file.file_name)
            if mime_type is None:
                mime_type = 'application/octet-stream'

            if file.artifact_id and file_size is None:
                file_size = (await self._read_artifact_file(execution_context, file))['metadata']['size']

            images = document_images.UploadImages()
            if (
                source_context
                and generation
                and convert_to_markdown
                and file.extension in {'md', 'markdown', 'txt', 'docx', 'pdf'}
            ):
                raw = (await self._read_artifact_file(execution_context, file))['content']
                images = await document_images.prepare_upload(self.ap, source_context, file, raw, archive)
                del raw
            extra = {'return_markdown': True, **images.options()} if generation and convert_to_markdown else {}

            signature = (
                await incremental.embedding_signature(self.ap, execution_context, self.knowledge_base_entity)
                if generation
                else None
            )
            # From dispatch until a valid response, failure is an unknown outcome.
            dispatched = True
            result = await self._ingest_document(
                execution_context,
                {
                    'document_id': generation or file.uuid,
                    'filename': file.file_name,
                    'extension': file.extension,
                    'file_size': file_size,
                    'mime_type': mime_type,
                    **({'extra': extra} if extra else {}),
                },
                f'artifact:{file.uuid}' if file.artifact_id else file.file_name,  # scoped runtime handle
                parsed_content=images.parsed,
            )

            # Failed ingestion can still have created an upstream document (for
            # example, upload succeeded but parsing failed). Retain that identity
            # for cleanup too. Never coerce or normalize an opaque engine ID.
            returned_id = result.get('document_id')
            if isinstance(returned_id, str) and returned_id.strip():
                engine_document_id = file.uuid if generation else returned_id
            if result.get('status') == 'failed':
                confirmed_failure = engine_document_id is not None
                error_msg = result.get('error_message', 'Plugin ingestion returned failed status')
                raise Exception(error_msg)
            if engine_document_id is None:
                raise ValueError('Plugin ingestion must return a nonempty string document_id')

            if generation and (returned_id != generation or result.get('status') != 'completed'):
                raise ValueError('LangRAG did not confirm the staged upload')
            markdown = None
            if generation and convert_to_markdown:
                markdown = await images.finish(result.get('metadata') or {})
                if images.keep_original:
                    release_original = False
                # Older LangRAG builds return only a chunk count. Recover plain UTF-8 originals
                # without trying to reconstruct the document from overlapping passages.
                if not isinstance(markdown, str) and release_original and file.artifact_id:
                    if file.extension in {'md', 'markdown', 'txt'}:
                        raw = (await self._read_artifact_file(execution_context, file))['content']
                        with contextlib.suppress(UnicodeDecodeError):
                            markdown = raw.decode('utf-8-sig')
                    if not isinstance(markdown, str):
                        # Keep the recovery holder and discard the unpublished generation.
                        raise ValueError('Update LangRAG to return the complete document before removing the original')
                if images.ids and not isinstance(markdown, str):
                    raise ValueError('Missing Markdown for the uploaded images')

            # A staged index, its complete Markdown, image holders and file status
            # must become visible in a single commit, including for blank documents.
            transaction = (
                self.ap.persistence_mgr.tenant_write_uow(execution_context.workspace_uuid, operation='knowledge')
                if generation
                else contextlib.nullcontext()
            )
            async with transaction:
                if generation:
                    upload = incremental.Revision(generation, signature) if signature else generation
                    await self.publish_markdown_index(execution_context, file, upload)
                if not await self._set_file_status(
                    execution_context,
                    file.uuid,
                    'completed',
                    markdown=markdown,
                    image_context=source_context,
                    images=images.ids,
                    release_artifact_id=file.artifact_id if release_original else None,
                    temporary_upload=temporary_upload,
                    engine_document_id=engine_document_id,
                    expected_statuses=('processing',),
                ):
                    raise WorkspaceNotFoundError('Knowledge file not found or ingestion interrupted')
            cleanup_upload = True

        except (Exception, asyncio.CancelledError) as e:
            cancelled = isinstance(e, asyncio.CancelledError)
            status = 'interrupted' if cancelled or (dispatched and not confirmed_failure) else 'failed'
            self.ap.logger.warning(f'Knowledge ingestion {status} for file {file.uuid}')
            # A cancelled RPC waiter or transport error cannot establish remote
            # failure. Preserve any returned ID and never downgrade a committed
            # completion after an ambiguous commit acknowledgement.
            try:
                if status_visible:
                    changed = await self._set_file_status(
                        execution_context,
                        file.uuid,
                        status,
                        engine_document_id=engine_document_id,
                        release_artifact_id=file.artifact_id if release_original and status == 'failed' else None,
                        temporary_upload=temporary_upload,
                        expected_statuses=('pending', 'processing') if cancelled else ('processing',),
                    )
                    cleanup_upload = changed and status == 'failed'
                    if changed and generation:
                        # The terminal row closes admission for any delayed batch.
                        # If cleanup fails, deleting this row will retry it.
                        await self.discard_markdown_index(execution_context, generation)
            except Exception:
                self.ap.logger.warning(f'Knowledge ingestion recovery incomplete for file {file.uuid}', exc_info=True)
            raise
        finally:
            if self._ingestion_tasks.get(key) is current_task:
                self._ingestion_tasks.pop(key, None)
            # Only release recovery material after an acknowledged terminal write.
            if cleanup_upload and not file.artifact_id:
                try:
                    await run_in_workspace_uow(
                        self.ap,
                        execution_context.workspace_uuid,
                        lambda: self._assert_execution_context(execution_context),
                    )
                    await self.ap.storage_mgr.delete_scoped_object_key(
                        execution_context,
                        file.file_name,
                        expected_owner_type='upload_document',
                    )
                except (WorkspaceRequiredError, WorkspaceNotFoundError):
                    self.ap.logger.warning(f'Skipping stale RAG upload cleanup for file {file.uuid}')
                except Exception as exc:
                    # Retention can retry cleanup. Preserve the already committed ingestion outcome.
                    self.ap.logger.warning('RAG upload cleanup failed for file %s (%s)', file.uuid, type(exc).__name__)

    async def _set_file_status(
        self,
        execution_context: ExecutionContext,
        file_uuid: str,
        status: str,
        *,
        engine_document_id: str | None = None,
        expected_statuses: tuple[str, ...] | None = None,
        markdown: str | None = None,
        image_context=None,
        images=(),
        release_artifact_id: str | None = None,
        temporary_upload: bool = False,
    ) -> bool:
        """Commit one detached-task status/identity transition in its tenant UoW."""

        async def update() -> bool:
            await self._assert_execution_context(execution_context)
            values = {'status': status}
            if release_artifact_id:
                values['artifact_id'] = None
            if engine_document_id is not None:
                values['engine_document_id'] = engine_document_id
            statement = (
                sqlalchemy.update(persistence_rag.File)
                .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_rag.File.kb_id == self.knowledge_base_entity.uuid)
                .where(persistence_rag.File.uuid == file_uuid)
                .values(**values)
            )
            if expected_statuses is not None:
                statement = statement.where(persistence_rag.File.status.in_(expected_statuses))
            result = await self.ap.persistence_mgr.execute_async(statement)
            changed = getattr(result, 'rowcount', 0) > 0
            if changed and isinstance(markdown, str):
                from .document_versions import record_initial_markdown

                if images:
                    await document_images.bind_images(self.ap, image_context, file_uuid, images)
                await record_initial_markdown(self.ap, execution_context, self.get_uuid(), file_uuid, markdown)
            if changed and release_artifact_id:
                await self.ap.artifact_service.release_business(
                    execution_context,
                    release_artifact_id,
                    holder_id=file_uuid,
                    expire_upload=temporary_upload,
                )
            if not changed and engine_document_id is not None:
                # A different Host may already have recovered observation. Save
                # the late identity without claiming that the attempt completed.
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.update(persistence_rag.File)
                    .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                    .where(persistence_rag.File.kb_id == self.get_uuid())
                    .where(persistence_rag.File.uuid == file_uuid)
                    .where(persistence_rag.File.status == 'interrupted')
                    .values(engine_document_id=engine_document_id)
                )
            return changed

        persistence_mgr = self.ap.persistence_mgr
        managed_mode = getattr(getattr(persistence_mgr, 'mode', None), 'value', None) in {
            'cloud_runtime',
            'oss_compat',
        }
        tenant_uow = getattr(persistence_mgr, 'tenant_uow', None)
        if managed_mode:
            if not callable(tenant_uow):
                raise RuntimeError('Knowledge tasks require an explicit tenant UoW')
            async with tenant_uow(execution_context.workspace_uuid):
                return await update()
        return await update()

    async def store_uploaded_file(
        self, context: RequestContext, file_key: str, *, convert_to_markdown: bool = True
    ) -> tuple[int, str | None]:
        """Return the upload task and the stable file identity for a single document."""
        execution = ExecutionContext.from_request(context)
        await self._assert_execution_context(execution)
        require_permission(context, Permission.RESOURCE_MANAGE)
        owner = (
            f'account:{context.account_uuid}' if context.account_uuid else f'api-key:{context.principal.api_key_uuid}'
        )
        storage = self.ap.storage_mgr
        try:
            storage.require_scoped_object_key(
                execution, file_key, expected_owner_type='upload_document', expected_owner=owner
            )
        except (ValueError, WorkspaceRequiredError) as exc:
            raise WorkspaceNotFoundError('Upload not found') from exc
        if file_key.lower().endswith('.zip'):
            task_id = await self._store_zip_file(
                execution, file_key, source_context=context, convert_to_markdown=convert_to_markdown
            )
            file_uuid = None
        else:
            artifact = await self.ap.artifact_service.artifact_for_document_upload(context, file_key, owner)
            task_id, file_uuid = await self._store_artifact_metadata(
                context, artifact, upload_key=file_key, convert_to_markdown=convert_to_markdown
            )
        await self.ap.artifact_service.consume_document_upload(context, file_key, owner)
        return task_id, file_uuid

    async def store_file(
        self,
        execution_context: ExecutionContext,
        file_id: str,
    ) -> int:
        await self._assert_execution_context(execution_context)
        self._require_upload_object_key(execution_context, file_id)
        # pre checking
        if not await self.ap.storage_mgr.exists_scoped_object_key(
            execution_context,
            file_id,
            expected_owner_type='upload_document',
        ):
            raise WorkspaceNotFoundError('Upload not found')

        file_name = file_id
        _, ext = os.path.splitext(file_name)
        extension = ext.lstrip('.').lower() if ext else ''

        if extension == 'zip':
            return await self._store_zip_file(execution_context, file_id)

        file_size = await self.ap.storage_mgr.size_scoped_object_key(
            execution_context, file_id, expected_owner_type='upload_document'
        )
        file_uuid = str(uuid.uuid4())
        kb_id = self.knowledge_base_entity.uuid

        file_obj_data = {
            'uuid': file_uuid,
            'workspace_uuid': execution_context.workspace_uuid,
            'kb_id': kb_id,
            'file_name': file_name,
            'extension': extension,
            'status': 'pending',
        }

        return await self._schedule_file(execution_context, file_obj_data, file_size)

    async def _read_artifact_file(self, execution_context, file):
        await self._assert_execution_context(execution_context)
        return await self.ap.artifact_service.read_business(
            execution_context,
            file.artifact_id,
            holder_type='knowledge_file',
            holder_id=file.uuid,
            max_bytes=10 * 1024 * 1024,
        )

    async def store_artifact(
        self, context: RequestContext, artifact_id: str, *, convert_to_markdown: bool = True
    ) -> int:
        execution_context = ExecutionContext.from_request(context)
        await self._assert_execution_context(execution_context)
        metadata = await self.ap.artifact_service.get(context, artifact_id)
        task_id, _ = await self._store_artifact_metadata(context, metadata, convert_to_markdown=convert_to_markdown)
        return task_id

    async def _store_artifact_metadata(
        self, context, metadata, *, upload_key=None, archive=None, convert_to_markdown=True
    ):
        execution_context = ExecutionContext.from_request(context)
        file_name = metadata['name']
        extension = os.path.splitext(file_name)[1].lstrip('.').lower()
        if extension == 'zip':
            raise ValueError(t('Artifact ZIP ingestion is not supported; use the existing document upload entrypoint'))
        file_uuid = str(uuid.uuid4())
        file_obj_data = dict(
            uuid=file_uuid,
            workspace_uuid=execution_context.workspace_uuid,
            kb_id=self.get_uuid(),
            file_name=file_name,
            extension=extension,
            status='pending',
            artifact_id=metadata['id'],
        )
        task_id = await self._schedule_file(
            execution_context,
            file_obj_data,
            metadata['size'],
            source_context=context,
            upload_key=upload_key,
            archive=archive,
            convert_to_markdown=convert_to_markdown,
        )
        return task_id, file_uuid

    def _same_index_settings(self):
        kb = persistence_rag.KnowledgeBase
        if not self._supports_markdown_index():
            return kb.vector_operation.is_(None)
        # Even if the mode returned to "hybrid", a different model may now own the vector space.
        expected_epoch = (self.knowledge_base_entity.vector_index_state or {}).get('epoch')
        return sqlalchemy.and_(
            kb.vector_operation.is_(None),
            kb.retrieval_mode == self.knowledge_base_entity.retrieval_mode,
            kb.vector_index_state['epoch'].as_string() == expected_epoch,
        )

    async def _schedule_file(
        self,
        execution_context,
        file_obj_data,
        file_size,
        source_context=None,
        upload_key=None,
        archive=None,
        convert_to_markdown=True,
    ):
        file_uuid = file_obj_data['uuid']
        file_id = file_obj_data['file_name']
        extension = file_obj_data['extension']
        kb_id = self.get_uuid()
        file_obj = persistence_rag.File(**file_obj_data)
        # Serialize admission with reconciliation, not with remote ingestion.
        async with self.ingestion_admission_lock:
            async with self.ap.persistence_mgr.tenant_uow(execution_context.workspace_uuid) as uow:
                # Snapshot retention at admission, even when another Core changed the setting.
                admitted = await uow.execute(
                    sqlalchemy.update(persistence_rag.KnowledgeBase)
                    .where(persistence_rag.KnowledgeBase.workspace_uuid == execution_context.workspace_uuid)
                    .where(persistence_rag.KnowledgeBase.uuid == kb_id)
                    .where(persistence_rag.KnowledgeBase.deleting.is_(False))
                    .where(self._same_index_settings())
                    .values(deleting=False)
                    .returning(persistence_rag.KnowledgeBase.retain_originals)
                )
                retain_originals = admitted.scalar_one_or_none()
                if retain_originals is None:
                    if self._supports_markdown_index():
                        raise VectorIndexConflict(
                            'The knowledge base index is changing or being removed. Retry the upload.'
                        )
                    raise ValueError(t('Knowledge base deletion is pending; retry deletion before admitting new files'))
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.insert(persistence_rag.File).values(file_obj_data)
                )
                if source_context is not None:
                    await self.ap.artifact_service.bind_business(
                        source_context,
                        file_obj.artifact_id,
                        holder_type='knowledge_file',
                        holder_id=file_uuid,
                        upload_key=upload_key,
                    )
            # Only editable LangRAG Word/PDF uploads can opt out. Still stage
            # and publish their search index, with the original as the source.
            convert = convert_to_markdown or not self._supports_markdown_index() or extension not in {'docx', 'pdf'}
            ctx = taskmgr.TaskContext.new()
            coroutine = self._store_file_task(
                execution_context,
                file_obj,
                task_context=ctx,
                file_size=file_size,
                source_context=source_context,
                archive=archive,
                convert_to_markdown=convert,
                release_original=convert
                and not retain_originals
                and self.get_knowledge_engine_plugin_id() == LANGRAG_PLUGIN_ID,
                temporary_upload=upload_key is not None,
            )
            try:
                wrapper = self.ap.task_mgr.create_user_task(
                    coroutine,
                    kind='knowledge-operation',
                    name=f'knowledge-store-file-{file_id}',
                    label=f'Store file {file_id}',
                    context=ctx,
                    instance_uuid=execution_context.instance_uuid,
                    workspace_uuid=execution_context.workspace_uuid,
                    placement_generation=execution_context.placement_generation,
                )
            except BaseException:
                coroutine.close()
                async with self.ap.persistence_mgr.tenant_uow(execution_context.workspace_uuid):
                    if file_obj.artifact_id:
                        await self.ap.artifact_service.release_business(
                            execution_context,
                            file_obj.artifact_id,
                            holder_type='knowledge_file',
                            holder_id=file_uuid,
                        )
                    await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.delete(persistence_rag.File)
                        .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                        .where(persistence_rag.File.uuid == file_uuid)
                    )
                raise
            key = (execution_context.workspace_uuid, kb_id, file_uuid)
            self._ingestion_tasks[key] = wrapper.task

            def forget_task(task):
                # The task manager wraps the coroutine; pre-start cancellation
                # need not enter that wrapper's finally block.
                if inspect.getcoroutinestate(coroutine) == inspect.CORO_CREATED:
                    coroutine.close()
                if self._ingestion_tasks.get(key) is task:
                    self._ingestion_tasks.pop(key, None)

            wrapper.task.add_done_callback(forget_task)
        self._record_upload(execution_context, extension, file_size)
        return wrapper.id

    def _record_upload(self, execution_context, extension, file_size):
        try:
            usage.inc(
                self.ap,
                execution_context.workspace_uuid,
                'kb.file.upload',
                engine=self.get_knowledge_engine_plugin_id(),
                ext=extension,
                size=usage.bucket(file_size, (1024**2, 10 * 1024**2, 50 * 1024**2), ('<1M', '<10M', '<50M', '>=50M')),
            )
        except Exception:
            pass

    async def _store_zip_file(
        self,
        execution_context: ExecutionContext,
        zip_file_id: str,
        *,
        source_context: RequestContext | None = None,
        convert_to_markdown: bool = True,
    ) -> int:
        """Handle ZIP file by extracting each document and storing them separately."""
        await self._assert_execution_context(execution_context)
        self._require_upload_object_key(execution_context, zip_file_id)
        self.ap.logger.info(f'Processing ZIP file: {zip_file_id}')

        zip_bytes = await self.ap.storage_mgr.load_scoped_object_key(
            execution_context,
            zip_file_id,
            expected_owner_type='upload_document',
        )
        self._record_upload(execution_context, 'zip', len(zip_bytes))

        supported_extensions = {'txt', 'pdf', 'docx', 'md', 'markdown', 'html', 'htm'}
        image_extensions = (
            {'png', 'jpg', 'jpeg', 'gif', 'webp'} if source_context and self._supports_markdown_index() else set()
        )
        stored_file_tasks = []

        try:
            # use utf-8 encoding
            with zipfile.ZipFile(io.BytesIO(zip_bytes), 'r', metadata_encoding='utf-8') as zip_ref:
                if len(zip_ref.filelist) > _MAX_ZIP_ARCHIVE_ENTRIES:
                    raise ValueError('ZIP archive contains too many entries')

                supported_files: list[zipfile.ZipInfo] = []
                image_files = {}
                total_uncompressed_bytes = 0
                for file_info in zip_ref.filelist:
                    # skip directories and hidden files
                    normalized_name = file_info.filename.replace('\\', '/').strip('/')
                    path_parts = normalized_name.split('/')
                    if (
                        file_info.is_dir()
                        or not normalized_name
                        or any(part.startswith('.') for part in path_parts)
                        or '__MACOSX' in path_parts
                    ):
                        continue

                    _, file_ext = os.path.splitext(file_info.filename)
                    file_extension = file_ext.lstrip('.').lower()
                    if file_extension not in supported_extensions and file_extension not in image_extensions:
                        self.ap.logger.debug(f'Skipping unsupported file in ZIP: {file_info.filename}')
                        continue
                    if file_info.flag_bits & 0x1:
                        raise ValueError('Encrypted ZIP entries are not supported')
                    if file_info.file_size > _MAX_ZIP_FILE_BYTES:
                        if file_extension in image_extensions:
                            raise document_images.ImageTooLarge('ZIP image exceeds 10 MiB.')
                        raise ValueError(f'ZIP document exceeds the file size limit: {file_info.filename}')
                    if (
                        file_info.file_size
                        and file_info.file_size > max(file_info.compress_size, 1) * _MAX_ZIP_COMPRESSION_RATIO
                    ):
                        raise ValueError(f'ZIP document exceeds the compression-ratio limit: {file_info.filename}')
                    total_uncompressed_bytes += file_info.file_size
                    if total_uncompressed_bytes > _MAX_ZIP_UNCOMPRESSED_BYTES:
                        raise ValueError('ZIP documents exceed the uncompressed size limit')
                    if file_extension in image_extensions:
                        if normalized_name in image_files:
                            raise ValueError('Duplicate image path in ZIP')
                        image_files[normalized_name] = file_info
                        continue
                    supported_files.append(file_info)
                    if len(supported_files) > _MAX_ZIP_DOCUMENTS:
                        raise ValueError('ZIP archive contains too many supported documents')

                # Decompress bounded members once, never extract paths to disk.
                images = {path: await asyncio.to_thread(zip_ref.read, info) for path, info in image_files.items()}
                for file_info in supported_files:
                    try:
                        if source_context is not None:
                            filename = file_info.filename.replace('\\', '/').rsplit('/', 1)[-1]
                            artifact = await self.ap.artifact_service.create(
                                source_context,
                                filename,
                                await asyncio.to_thread(zip_ref.read, file_info),
                                mimetypes.guess_type(filename)[0] or 'application/octet-stream',
                            )
                            task_id, _ = await self._store_artifact_metadata(
                                source_context,
                                artifact,
                                upload_key=zip_file_id,
                                convert_to_markdown=convert_to_markdown,
                                archive=(file_info.filename.replace('\\', '/').strip('/'), images)
                                if images and filename.lower().endswith(('.md', '.markdown'))
                                else None,
                            )
                            stored_file_tasks.append(task_id)
                            continue
                        base_name = file_info.filename.replace('/', '_').replace('\\', '_')
                        file_stem, file_ext = os.path.splitext(base_name)
                        extension = file_ext.lstrip('.')

                        extracted_file_id = file_stem + '_' + str(uuid.uuid4())[:8] + '.' + extension
                        extracted_object_key = await self.ap.storage_mgr.save_scoped(
                            execution_context,
                            owner_type='upload_document',
                            owner=f'knowledge-base:{self.knowledge_base_entity.uuid}',
                            key=extracted_file_id,
                            value=await asyncio.to_thread(zip_ref.read, file_info),
                        )

                        try:
                            task_id = await self.store_file(
                                execution_context,
                                extracted_object_key,
                            )
                        except Exception:
                            await self.ap.storage_mgr.delete_scoped_object_key(
                                execution_context,
                                extracted_object_key,
                                expected_owner_type='upload_document',
                            )
                            raise
                        stored_file_tasks.append(task_id)

                        self.ap.logger.info(
                            f'Extracted and stored file from ZIP: {file_info.filename} -> {extracted_object_key}'
                        )

                    except taskmgr.TaskCapacityError:
                        raise
                    except Exception as e:
                        self.ap.logger.warning(
                            'Failed to extract file %s from ZIP (%s)', file_info.filename, type(e).__name__
                        )
                        continue

            if not stored_file_tasks:
                raise ValueError('No supported files found in ZIP archive')

            self.ap.logger.info(
                f'Successfully processed ZIP file {zip_file_id}, extracted {len(stored_file_tasks)} files'
            )
            return stored_file_tasks[0]
        finally:
            if source_context is None:
                try:
                    await self._assert_execution_context(execution_context)
                    await self.ap.storage_mgr.delete_scoped_object_key(
                        execution_context,
                        zip_file_id,
                        expected_owner_type='upload_document',
                    )
                except FileNotFoundError:
                    pass
                except (WorkspaceRequiredError, WorkspaceNotFoundError):
                    self.ap.logger.warning(f'Skipping stale RAG ZIP cleanup for upload {zip_file_id}')
                except Exception as e:
                    self.ap.logger.warning('Failed to cleanup ZIP file %s (%s)', zip_file_id, type(e).__name__)

    @usage.observe_runtime('kb.retrieve')
    async def retrieve(
        self,
        execution_context: ExecutionContext,
        query: str,
        settings: dict | None = None,
    ) -> list[rag_context.RetrievalResultEntry]:
        await self._assert_execution_context(execution_context)
        # Merge stored retrieval_settings with per-request overrides
        stored = self.knowledge_base_entity.retrieval_settings or {}
        merged = effective_retrieval_settings(self.knowledge_base_entity.retrieval_mode, {**stored, **(settings or {})})
        if 'top_k' not in merged:
            merged['top_k'] = 5  # fallback default

        response = await self._retrieve(execution_context, query, merged)

        results_data = response.get('results', [])
        entries = []
        for r in results_data:
            if isinstance(r, dict):
                entries.append(rag_context.RetrievalResultEntry(**r))
            elif isinstance(r, rag_context.RetrievalResultEntry):
                entries.append(r)
        # Resolve source labels once per query. The stored chunks also serve old engines and
        # keep their ingestion-time metadata; changing a display name needs no re-indexing.
        file_ids = {entry.metadata['file_id'] for entry in entries if isinstance(entry.metadata.get('file_id'), str)}
        if file_ids:
            file = persistence_rag.File
            statement = sqlalchemy.select(file.uuid, file.display_name).where(
                file.workspace_uuid == execution_context.workspace_uuid,
                file.kb_id == self.get_uuid(),
                file.uuid.in_(file_ids),
                file.display_name.is_not(None),
            )
            async with self.ap.persistence_mgr.tenant_uow(execution_context.workspace_uuid) as uow:
                names = dict((await uow.execute(statement)).all())
            for entry in entries:
                source_id = entry.metadata.get('file_id')
                if isinstance(source_id, str) and source_id in names:
                    entry.metadata['document_name'] = names[source_id]
                    for part in entry.content:
                        if part.type == 'text' and part.file_name is not None:
                            part.file_name = names[source_id]
        return entries

    async def read_passages(self, execution_context: ExecutionContext, **selection) -> dict:
        await self._assert_execution_context(execution_context)
        if self.knowledge_base_entity.retrieval_mode not in ('full_text', 'hybrid'):
            raise ValueError('Ordered passage reading is unavailable for this knowledge base; use search instead')
        return await self.ap.rag_runtime_service.text_store.read_passages(
            execution_context, self.get_uuid(), **selection
        )

    def _supports_markdown_index(self):
        kb = self.knowledge_base_entity
        return kb.knowledge_engine_plugin_id == LANGRAG_PLUGIN_ID and kb.retrieval_mode in {
            'full_text',
            'hybrid',
        }

    async def parse_original_markdown(self, execution_context, file, context: RequestContext) -> tuple[str, set[str]]:
        """Ask the original's engine parser for the complete text, before any chunking."""
        if not self._supports_markdown_index() or not file.artifact_id:
            raise ValueError('Editable source is unavailable for this document')
        await self._require_plugin_runtime_context(execution_context)
        engines = await self.ap.plugin_connector.list_knowledge_engines()
        if not any(
            engine.get('plugin_id') == LANGRAG_PLUGIN_ID and 'parsed_markdown' in engine.get('capabilities', [])
            for engine in engines
        ):
            raise ValueError('Update LangRAG to read the parsed original')
        images = document_images.UploadImages()
        if file.extension in {'docx', 'pdf'}:
            # Only editors can create new image artifacts. A read-only request
            # must not freeze a text-only snapshot before the first edit.
            if not has_permission(context, Permission.RESOURCE_MANAGE):
                raise ValueError('Open the original until an editor creates the first revision')
            raw = (await self._read_artifact_file(execution_context, file))['content']
            images = await document_images.prepare_upload(self.ap, context, file, raw)
            del raw
        generation = draft_document_id(file.uuid)
        metadata = {
            'document_id': generation,
            'filename': file.file_name,
            'file_size': 0,
            'mime_type': mimetypes.guess_type(file.file_name)[0] or 'application/octet-stream',
            'extra': {'return_markdown': True, 'parse_only': True, **images.options()},
        }
        result = await self._ingest_document(
            execution_context, metadata, f'artifact:{file.uuid}', parsed_content=images.parsed
        )
        markdown = await images.finish(result.get('metadata') or {})
        if result.get('status') == 'completed' and isinstance(markdown, str):
            return markdown, images.ids
        raise ValueError('The knowledge engine could not return the parsed original')

    async def stage_markdown_index(self, execution_context, file, markdown: str) -> str | incremental.Revision:
        """Build with the KB's configured LangRAG strategy and embeddings, outside the publish transaction."""
        if not self._supports_markdown_index():
            raise ValueError('This knowledge engine does not support Markdown editing')
        await self._assert_execution_context(execution_context)
        generation = draft_document_id(file.uuid)
        if self.knowledge_base_entity.vector_operation:
            raise VectorIndexConflict('Wait for the vector index update before saving a document')
        kb = self.knowledge_base_entity
        # Clearing a document must not require an available embedding model.
        if not markdown.strip():
            if (
                kb.retrieval_mode == 'hybrid'
                and getattr(file, 'document_version', 0)
                and await self.ap.vector_db_mgr.supports_chunk_reuse()
            ):
                return incremental.Revision(generation, None, retained={})
            return generation
        signature = await incremental.embedding_signature(self.ap, execution_context, kb)
        revision = incremental.Revision(generation, signature)
        ids, manifest, metadata = await incremental.previous_chunks(self.ap, execution_context, kb, file, signature)
        parsed = document_images.pdf_content(markdown) if file.extension == 'pdf' else {'text': markdown}
        if metadata:
            parsed['metadata'] = metadata
        try:
            result = await self._ingest_document(
                execution_context,
                {
                    'document_id': generation,
                    'filename': file.display_name or file.file_name,
                    'file_size': len(markdown.encode('utf-8')),
                    'mime_type': 'text/markdown',
                    **({'extra': {'previous_chunks': manifest}} if manifest else {}),
                },
                '',
                parsed_content=parsed,
            )
            if result.get('status') != 'completed' or result.get('document_id') != generation:
                raise ValueError(result.get('error_message') or 'The knowledge engine could not build this revision')
            incremental.reuse_plan(revision, result, ids, manifest)
        except (Exception, asyncio.CancelledError):
            await self.discard_markdown_index(execution_context, generation)
            raise
        return revision if signature or revision.retained is not None else generation

    async def publish_markdown_index(self, execution_context, file, generation):
        """The caller has locked/inserted the file and owns the revision CAS transaction."""
        await self._assert_execution_context(execution_context)
        # A staged revision may have been embedded before a disable/re-enable with a different model.
        kb = persistence_rag.KnowledgeBase
        locked = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(kb)
            .where(
                kb.workspace_uuid == execution_context.workspace_uuid,
                kb.uuid == self.get_uuid(),
                self._same_index_settings(),
            )
            .values(uuid=kb.uuid, updated_at=kb.updated_at)
        )
        if locked.rowcount != 1:
            raise VectorIndexConflict('The knowledge base index changed while saving. Retry the document operation.')
        revision = generation if isinstance(generation, incremental.Revision) else None
        if revision is not None:
            generation = revision.generation
            if revision.signature and revision.signature != await incremental.embedding_signature(
                self.ap, execution_context, self.knowledge_base_entity
            ):
                raise VectorIndexConflict('Embedding configuration changed during indexing')
        retired = await self.ap.rag_runtime_service.text_store.publish_draft(
            execution_context,
            self.get_uuid(),
            file.uuid,
            generation,
            file.display_name or file.file_name,
            **({'revision': revision} if revision else {}),
        )
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(persistence_rag.File)
            .where(
                persistence_rag.File.workspace_uuid == execution_context.workspace_uuid,
                persistence_rag.File.kb_id == self.get_uuid(),
                persistence_rag.File.uuid == file.uuid,
            )
            .values(index_generation=generation, engine_document_id=file.uuid)
        )
        if revision and self.knowledge_base_entity.retrieval_mode == 'hybrid':
            return incremental.RetiredChunks(retired)

    async def discard_markdown_index(self, execution_context, generation):
        """Remove an abandoned build or retired physical vectors, never the published source rows."""
        await self._assert_execution_context(execution_context)
        if isinstance(generation, incremental.RetiredChunks):
            if generation.ids:
                await self.ap.vector_db_mgr.retire_chunks(execution_context, self.get_uuid(), generation.ids)
            return
        if isinstance(generation, incremental.Revision):
            generation = generation.generation
        file = persistence_rag.File
        active = sqlalchemy.select(file.uuid).where(
            file.workspace_uuid == execution_context.workspace_uuid,
            file.kb_id == self.get_uuid(),
            sqlalchemy.or_(
                file.index_generation == generation,
                sqlalchemy.and_(
                    file.index_generation.is_(None),
                    sqlalchemy.or_(file.engine_document_id == generation, file.uuid == generation),
                ),
            ),
        )
        async with self.ap.persistence_mgr.tenant_write_uow(
            execution_context.workspace_uuid, operation='knowledge'
        ) as uow:
            kb = persistence_rag.KnowledgeBase
            mode = (
                await uow.execute(
                    sqlalchemy.update(kb)
                    .where(kb.workspace_uuid == execution_context.workspace_uuid, kb.uuid == self.get_uuid())
                    .values(uuid=kb.uuid, updated_at=kb.updated_at)
                    .returning(kb.retrieval_mode)
                )
            ).scalar_one_or_none()
            if (await uow.execute(active)).first():
                return
            if owner := draft_owner(generation):
                # A lost acknowledgement can arrive after another revision retained these vectors.
                chunk = persistence_rag.KnowledgeTextChunk
                live = (
                    sqlalchemy.select(chunk.id)
                    .where(
                        chunk.workspace_uuid == execution_context.workspace_uuid,
                        chunk.kb_id == self.get_uuid(),
                        chunk.document_id == owner,
                        chunk.attributes['index_generation'].as_string() == generation,
                    )
                    .limit(1)
                )
                if (await uow.execute(live)).first():
                    return
                await self.ap.rag_runtime_service.text_store.delete_document(
                    execution_context, self.get_uuid(), generation
                )
            if mode in {'vector', 'hybrid'}:
                await self.ap.vector_db_mgr.delete_by_file_id(
                    execution_context=execution_context, knowledge_base_uuid=self.get_uuid(), file_ids=[generation]
                )

    @usage.observe_runtime('kb.file.delete')
    async def delete_file(self, execution_context: ExecutionContext, file_id: str):
        await self._assert_execution_context(execution_context)
        if self.knowledge_base_entity.vector_operation:
            raise VectorIndexConflict('Wait for the vector index update before deleting a document')
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_rag.File)
            .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_rag.File.kb_id == self.knowledge_base_entity.uuid)
            .where(persistence_rag.File.uuid == file_id)
            .limit(1)
        )
        file = result.first()
        if file is None:
            raise WorkspaceNotFoundError('Knowledge file not found')
        # Pending/processing tasks may still create an upstream document. Do not
        # discard their tracking row or race a delete against that creation.
        if file.status in {'pending', 'processing'}:
            raise RuntimeError(
                'Cannot delete a file while ingestion is pending or processing; wait for the task to finish'
            )
        # Legacy LangRAG writes directly under the Host file ID. Only a confirmed
        # failure is terminal there; an interrupted writer can still be active.
        failed_vector_upload = (
            self.get_knowledge_engine_plugin_id() == LANGRAG_PLUGIN_ID
            and self.knowledge_base_entity.retrieval_mode in {'legacy', 'vector'}
            and file.status == 'failed'
            and file.engine_document_id in (None, file_id)
        )
        incomplete = failed_vector_upload or (
            self._supports_markdown_index() and file.status in {'failed', 'interrupted'}
        )
        if file.status == 'interrupted' and not incomplete:
            raise RuntimeError(
                'Knowledge ingestion was interrupted; its remote outcome is unknown. '
                'The file, upload and known engine identity were retained. '
                'Check plugin/upstream state and stop or settle the old ingestion before operator reconciliation; '
                'automatic deletion or re-ingestion is unsafe.'
            )
        if incomplete:
            task = self._ingestion_tasks.get((execution_context.workspace_uuid, self.get_uuid(), file_id))
            if task is not None and not task.done():
                raise RuntimeError('Wait for the upload worker to stop before removing this document')
        document_id = file.engine_document_id if file.engine_document_id is not None else file_id
        if self._supports_markdown_index() and file.index_generation:
            # A delayed delete must target this physical generation, never its replacement.
            document_id = file.index_generation
        if not incomplete and await self._delete_document(execution_context, document_id) is not True:
            raise RuntimeError(
                'Knowledge engine did not confirm document deletion; the file was retained. '
                'Check the engine configuration and plugin logs before retrying.'
            )

        # The plugin call may outlive the original placement generation.
        await self._assert_execution_context(execution_context)
        published = (
            not incomplete
            and self._supports_markdown_index()
            and file.index_generation
            and draft_owner(file.index_generation) == file_id
        )
        async with self.ap.persistence_mgr.tenant_uow(execution_context.workspace_uuid):
            if incomplete or published:
                # Match the publication lock order before releasing shared images.
                await self._lock_index_for_removal(execution_context)
            if incomplete:
                await self._remove_incomplete_index(execution_context, file_id, file.status)
            if self._supports_markdown_index():
                await document_images.release_images(self.ap, execution_context, [file_id])
            if file.artifact_id:
                await self.ap.artifact_service.release_business(
                    execution_context,
                    file.artifact_id,
                    holder_type='knowledge_file',
                    holder_id=file.uuid,
                )
            if published:
                # The engine acknowledged this generation. Retire its index
                # under the Host write lock, rechecking for a concurrent edit.
                try:
                    await self.ap.rag_runtime_service.vector_delete(
                        execution_context, self.get_uuid(), [file.index_generation]
                    )
                except WorkspaceNotFoundError as exc:
                    raise VectorIndexConflict('Document changed during deletion. Refresh and retry.') from exc
            statement = (
                sqlalchemy.delete(persistence_rag.File)
                .where(persistence_rag.File.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_rag.File.kb_id == self.knowledge_base_entity.uuid)
                .where(persistence_rag.File.uuid == file_id)
            )
            if self._supports_markdown_index():
                statement = statement.where(persistence_rag.File.index_generation == file.index_generation).returning(
                    persistence_rag.File.uuid
                )
            removed = await self.ap.persistence_mgr.execute_async(statement)
            if self._supports_markdown_index() and removed.scalar_one_or_none() is None:
                raise VectorIndexConflict('Document changed during deletion. Refresh and retry.')
            if self._supports_markdown_index() and file.index_generation:
                await self.ap.rag_runtime_service.text_store.delete_document(
                    execution_context, self.get_uuid(), file_id
                )

    async def _lock_index_for_removal(self, execution_context):
        kb = persistence_rag.KnowledgeBase
        locked = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(kb)
            .where(
                kb.workspace_uuid == execution_context.workspace_uuid,
                kb.uuid == self.get_uuid(),
                kb.deleting.is_(False),
                kb.knowledge_engine_plugin_id == LANGRAG_PLUGIN_ID,
                kb.retrieval_mode == self.knowledge_base_entity.retrieval_mode,
                self._same_index_settings(),
            )
            .values(updated_at=kb.updated_at)
        )
        if locked.rowcount != 1:
            raise VectorIndexConflict('Knowledge base configuration changed. Retry removing the document.')

    async def _remove_incomplete_index(self, execution_context, file_id, status):
        """Only Core-owned LangRAG uploads can be retired without an upstream acknowledgement."""
        workspace = execution_context.workspace_uuid
        kb_id = self.get_uuid()
        file = persistence_rag.File
        pending = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(file.uuid).where(
                file.workspace_uuid == workspace,
                file.kb_id == kb_id,
                file.uuid == file_id,
                file.status == status,
            )
        )
        if pending.first() is None:
            raise WorkspaceNotFoundError('Incomplete upload not found')
        generations = [file_id]
        if self._supports_markdown_index():
            # Pre-staging attempts may have written directly under the public ID.
            generations.insert(0, upload_document_id(file_id))
            for generation in generations:
                await self.ap.rag_runtime_service.text_store.delete_document(execution_context, kb_id, generation)
        if self.knowledge_base_entity.retrieval_mode != 'full_text':
            await self.ap.vector_db_mgr.delete_by_file_id(
                execution_context=execution_context, knowledge_base_uuid=kb_id, file_ids=generations
            )

    def get_uuid(self) -> str:
        """Get the UUID of the knowledge base"""
        return self.knowledge_base_entity.uuid

    def get_name(self) -> str:
        """Get the name of the knowledge base"""
        return self.knowledge_base_entity.name

    def get_knowledge_engine_plugin_id(self) -> str:
        """Get the Knowledge Engine plugin ID"""
        return self.knowledge_base_entity.knowledge_engine_plugin_id or ''

    async def dispose(self, execution_context: ExecutionContext):
        """Dispose the knowledge base, notifying the plugin to cleanup."""
        await self._assert_execution_context(execution_context)
        await self._on_kb_delete(execution_context)

    # ========== Plugin Communication Methods ==========

    async def _on_kb_create(self, execution_context: ExecutionContext) -> None:
        """Notify plugin about KB creation."""
        await self._assert_execution_context(execution_context)
        plugin_id = self.knowledge_base_entity.knowledge_engine_plugin_id
        if not plugin_id:
            return

        try:
            config = self.knowledge_base_entity.creation_settings or {}
            self.ap.logger.info(
                f'Calling RAG plugin {plugin_id}: on_knowledge_base_create(kb_id={self.knowledge_base_entity.uuid})'
            )
            await self._require_plugin_runtime_context(execution_context)
            await self.ap.plugin_connector.rag_on_kb_create(plugin_id, self.knowledge_base_entity.uuid, config)
        except Exception as e:
            self.ap.logger.error('Failed to notify plugin %s on KB create (%s)', plugin_id, type(e).__name__)
            raise

    async def _on_kb_delete(self, execution_context: ExecutionContext) -> None:
        """Notify plugin about KB deletion."""
        await self._assert_execution_context(execution_context)
        plugin_id = self.knowledge_base_entity.knowledge_engine_plugin_id
        if not plugin_id:
            return

        state = self.knowledge_base_entity.vector_index_state or {}
        cleanup_pending = state.get('target_enabled') is not None
        await self._require_plugin_runtime_context(execution_context)
        try:
            self.ap.logger.info(
                f'Calling RAG plugin {plugin_id}: on_knowledge_base_delete(kb_id={self.knowledge_base_entity.uuid})'
            )
            await self.ap.plugin_connector.rag_on_kb_delete(plugin_id, self.knowledge_base_entity.uuid)
        except PluginNotInstalledError:
            if self.knowledge_base_entity.retrieval_mode == 'full_text' and not cleanup_pending:
                # Host-owned text rows cascade with the knowledge base.
                return
            # The engine was uninstalled after the KB was created, so no plugin can
            # clean up anymore. Purge the Host-owned vectors ourselves so the user
            # can still delete the KB instead of being stuck with a permanent 500.
            self.ap.logger.warning(
                f'RAG plugin {plugin_id} is not installed; purging Host vectors for KB '
                f'{self.knowledge_base_entity.uuid} without plugin cleanup'
            )
            vector_db_mgr = getattr(self.ap, 'vector_db_mgr', None)
            if vector_db_mgr is not None:
                await vector_db_mgr.delete_collection(execution_context, self.knowledge_base_entity.uuid)
        except Exception as e:
            self.ap.logger.error('Failed to notify plugin %s on KB delete (%s)', plugin_id, type(e).__name__)
            raise
        else:
            # New vector-backed LangRAG collections belong to the Host. The plugin
            # only clears its local state. Preserve existing engines' cleanup contracts.
            if self.knowledge_base_entity.retrieval_mode in ('vector', 'hybrid') or cleanup_pending:
                await self.ap.vector_db_mgr.delete_collection(execution_context, self.get_uuid())

    async def _ingest_document(
        self,
        execution_context: ExecutionContext,
        file_metadata: dict[str, Any],
        storage_path: str,
        parsed_content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Call plugin to ingest document."""
        await self._assert_execution_context(execution_context)
        kb = self.knowledge_base_entity
        plugin_id = kb.knowledge_engine_plugin_id
        if not plugin_id:
            self.ap.logger.error(f'No RAG plugin ID configured for KB {kb.uuid}. Ingestion failed.')
            raise ValueError('RAG Plugin ID required')

        self.ap.logger.info(f'Calling RAG plugin {plugin_id}: ingest(doc={file_metadata.get("filename")})')

        # Inject knowledge_base_id into file metadata as required by SDK schema
        file_metadata['knowledge_base_id'] = kb.uuid
        if self._supports_markdown_index() and draft_owner(file_metadata['document_id']):
            file_metadata.setdefault('extra', {})['staged_index'] = True

        creation = kb.creation_settings or {}
        if plugin_id == LANGRAG_PLUGIN_ID and 'enable_vision' not in creation:
            # Pre-0.3 installations kept vision on the Workspace plugin. Do not
            # change stored KBs, rewrite indexes or pass arbitrary plugin config.
            creation = {
                **await legacy_vision_settings(self.ap.persistence_mgr, execution_context.workspace_uuid),
                **creation,
            }
        context_data = {
            'file_object': {
                'metadata': file_metadata,
                'storage_path': storage_path,
            },
            'knowledge_base_id': kb.uuid,
            'collection_id': kb.collection_id or kb.uuid,
            'creation_settings': creation,
            'parsed_content': parsed_content,
        }

        await self._require_plugin_runtime_context(execution_context)
        try:
            result = await self.ap.plugin_connector.call_rag_ingest(plugin_id, context_data)
            return result
        except Exception as e:
            self.ap.logger.error('Plugin ingestion failed (%s)', type(e).__name__)
            raise

    async def _retrieve(
        self,
        execution_context: ExecutionContext,
        query: str,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        """Call plugin to retrieve documents.

        Raises:
            ValueError: If no RAG plugin is configured for this KB.
            Exception: If the plugin retrieval call fails.
        """
        await self._assert_execution_context(execution_context)
        kb = self.knowledge_base_entity
        plugin_id = kb.knowledge_engine_plugin_id
        if not plugin_id:
            raise ValueError(f'No RAG plugin ID configured for KB {kb.uuid}. Retrieval failed.')

        # Session context (e.g. session_name) stays in retrieval_settings
        # for plugins that need it. Do NOT move them into filters, as filters
        # are passed directly to vector_search by some plugins (e.g. LangRAG)
        # and would cause empty results when the metadata field doesn't exist.
        plugin_settings = dict(settings)
        filters = plugin_settings.pop('filters', {})

        retrieval_context = {
            'query': query,
            'knowledge_base_id': kb.uuid,
            'collection_id': kb.collection_id or kb.uuid,
            'retrieval_settings': plugin_settings,
            'creation_settings': kb.creation_settings or {},
            'filters': filters,
        }

        return await self.ap.plugin_connector.call_rag_retrieve(
            plugin_id,
            retrieval_context,
            context=execution_context,
        )

    async def _delete_document(self, execution_context: ExecutionContext, document_id: str) -> bool:
        """Call plugin to delete document."""
        await self._assert_execution_context(execution_context)
        kb = self.knowledge_base_entity
        plugin_id = kb.knowledge_engine_plugin_id
        if not plugin_id:
            return False

        self.ap.logger.info(f'Calling RAG plugin {plugin_id}: delete_document(doc_id={document_id})')

        await self._require_plugin_runtime_context(execution_context)
        try:
            return await self.ap.plugin_connector.call_rag_delete_document(plugin_id, document_id, kb.uuid)
        except Exception as e:
            self.ap.logger.error('Plugin document deletion failed (%s)', type(e).__name__)
            return False


def runtime_lock(ap: app.Application, workspace_uuid: str, kb_uuid: str) -> asyncio.Lock:
    """Serialize local runtime publication and rollback across creation and later edits."""
    locks = ap.__dict__.setdefault('_knowledge_runtime_locks', weakref.WeakValueDictionary())
    return locks.setdefault((workspace_uuid, kb_uuid), asyncio.Lock())


class RAGManager:
    ap: app.Application

    knowledge_bases: dict[tuple[str, str], RuntimeKnowledgeBase]

    def __init__(self, ap: app.Application):
        self.ap = ap
        self.knowledge_bases = {}
        self._scope_generations: dict[tuple[str, str], int] = {}
        self._knowledge_keys_by_scope: dict[
            tuple[str, str],
            set[tuple[str, str]],
        ] = {}

    def _cache_runtime(
        self,
        runtime: RuntimeKnowledgeBase,
    ) -> None:
        context = runtime.execution_context
        self._observe_execution_context(context)
        key = (
            context.workspace_uuid,
            runtime.get_uuid(),
        )
        self.knowledge_bases[key] = runtime
        scope = (context.instance_uuid, context.workspace_uuid)
        self._knowledge_keys_by_scope.setdefault(scope, set()).add(key)

    def _pop_runtime(
        self,
        context: ExecutionContext,
        kb_uuid: str,
    ) -> RuntimeKnowledgeBase | None:
        key = (context.workspace_uuid, kb_uuid)
        runtime = self.knowledge_bases.pop(key, None)
        scope = (context.instance_uuid, context.workspace_uuid)
        keys = self._knowledge_keys_by_scope.get(scope)
        if keys is not None:
            keys.discard(key)
            if not keys:
                self._knowledge_keys_by_scope.pop(scope, None)
                self._scope_generations.pop(scope, None)
        return runtime

    def _observe_execution_context(self, context: ExecutionContext) -> None:
        scope = (context.instance_uuid, context.workspace_uuid)
        previous_generation = self._scope_generations.get(scope)
        if previous_generation is not None and context.placement_generation < previous_generation:
            raise WorkspaceInvariantError('RAG runtime placement generation rolled back')
        if previous_generation == context.placement_generation:
            return
        if previous_generation is not None:
            for key in self._knowledge_keys_by_scope.pop(scope, ()):
                self.knowledge_bases.pop(key, None)
        self._scope_generations[scope] = context.placement_generation

    async def initialize(self):
        await self.load_knowledge_bases_from_db()

    async def _to_execution_context(
        self,
        context: RequestContext | ExecutionContext,
        *,
        _binding_validated: bool = False,
    ) -> ExecutionContext:
        if isinstance(context, RequestContext):
            execution_context = ExecutionContext.from_request(context)
        elif isinstance(context, ExecutionContext):
            execution_context = context
        else:
            raise WorkspaceRequiredError('RequestContext or ExecutionContext is required')

        if not _binding_validated:
            binding = await self.ap.workspace_service.get_execution_binding(
                execution_context.workspace_uuid,
                expected_generation=execution_context.placement_generation,
            )
            if binding.instance_uuid != execution_context.instance_uuid:
                raise WorkspaceNotFoundError('Workspace not found')
        scope = (
            execution_context.instance_uuid,
            execution_context.workspace_uuid,
        )
        if scope in self._scope_generations:
            self._observe_execution_context(execution_context)
        return execution_context

    async def _get_engine_map(self, context: TenantContext) -> dict[str, dict]:
        engine_map: dict[str, dict] = {}
        connector = getattr(self.ap, 'plugin_connector', None)
        if connector is not None and connector.is_enable_plugin:
            await connector.require_workspace_context(context)
            try:
                engines = await connector.list_knowledge_engines()
                engine_map = {engine['plugin_id']: engine for engine in engines}
            except Exception as e:
                self.ap.logger.warning('Failed to list Knowledge Engines (%s)', type(e).__name__)
        return engine_map

    async def get_all_knowledge_base_details(self, context: TenantContext) -> list[dict]:
        """Get all knowledge bases with enriched Knowledge Engine details."""
        workspace_uuid = require_workspace_uuid(context)
        # 1. Get raw KBs from DB
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_rag.KnowledgeBase).where(
                persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid
            )
        )
        knowledge_bases = result.all()

        # 2. Get all available Knowledge Engines for enrichment
        engine_map = await self._get_engine_map(context)

        # 3. Serialize and enrich
        kb_list = []
        for kb in knowledge_bases:
            kb_dict = self.ap.persistence_mgr.serialize_model(persistence_rag.KnowledgeBase, kb)
            self._enrich_kb_dict(kb_dict, engine_map)
            kb_list.append(kb_dict)

        await self._apply_legacy_vision(workspace_uuid, kb_list)
        return kb_list

    async def _apply_legacy_vision(self, workspace_uuid: str, bases: list[dict]) -> None:
        defaults = None
        for base in bases:
            settings = base.get('creation_settings') or {}
            if base.get('knowledge_engine_plugin_id') != LANGRAG_PLUGIN_ID or 'enable_vision' in settings:
                continue
            if defaults is None:
                defaults = await legacy_vision_settings(self.ap.persistence_mgr, workspace_uuid)
            if defaults:
                base['creation_settings'] = {**defaults, **settings}

    async def get_knowledge_base_details(
        self, context: TenantContext, kb_uuid: str, *, inherit_vision: bool = True
    ) -> dict | None:
        """Get specific knowledge base with enriched Knowledge Engine details."""
        workspace_uuid = require_workspace_uuid(context)
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_rag.KnowledgeBase)
            .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
            .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
        )
        kb = result.first()
        if not kb:
            return None

        kb_dict = self.ap.persistence_mgr.serialize_model(persistence_rag.KnowledgeBase, kb)

        # Fetch engines
        engine_map = await self._get_engine_map(context)

        self._enrich_kb_dict(kb_dict, engine_map)
        if inherit_vision:
            await self._apply_legacy_vision(workspace_uuid, [kb_dict])
        return kb_dict

    @staticmethod
    def _to_i18n_name(name) -> dict:
        """Ensure name is always an I18nObject-compatible dict.

        If *name* is already a dict (with ``en_US`` / ``zh_Hans`` keys) it is
        returned as-is.  A plain string is wrapped into an I18nObject so the
        frontend ``extractI18nObject`` helper never receives an unexpected type.
        """
        if isinstance(name, dict):
            return name
        return {'en_US': str(name), 'zh_Hans': str(name)}

    def _enrich_kb_dict(self, kb_dict: dict, engine_map: dict) -> None:
        """Helper to inject engine info into KB dict."""
        kb_dict.pop('vector_operation', None)
        kb_dict.pop('vector_index_state', None)
        plugin_id = kb_dict.get('knowledge_engine_plugin_id')

        # Default fallback structure — name must be I18nObject for frontend compatibility
        fallback_name = self._to_i18n_name(plugin_id or 'Internal (Legacy)')
        fallback_info = {
            'plugin_id': plugin_id,
            'name': fallback_name,
            'capabilities': [],
        }

        if not plugin_id:
            kb_dict['knowledge_engine'] = fallback_info
            return

        engine_info = engine_map.get(plugin_id)
        if engine_info:
            kb_dict['knowledge_engine'] = {
                'plugin_id': plugin_id,
                'name': self._to_i18n_name(engine_info.get('name', plugin_id)),
                'capabilities': engine_info.get('capabilities', []),
            }
        else:
            kb_dict['knowledge_engine'] = fallback_info

    async def create_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        name: str,
        knowledge_engine_plugin_id: str,
        creation_settings: dict,
        retrieval_settings: dict | None = None,
        description: str = '',
        initialize: bool = True,
        emoji: str = '📚',
        retain_originals: bool = False,
    ) -> persistence_rag.KnowledgeBase:
        """Create a new knowledge base using a RAG plugin."""
        execution_context = await self._to_execution_context(context)
        # Validate that the Knowledge Engine plugin exists
        if self.ap.plugin_connector.is_enable_plugin:
            await self.ap.plugin_connector.require_workspace_context(execution_context)
            try:
                engines = await self.ap.plugin_connector.list_knowledge_engines()
                engine_ids = [e.get('plugin_id') for e in engines]
                if knowledge_engine_plugin_id not in engine_ids:
                    raise ValueError(f'Knowledge Engine plugin {knowledge_engine_plugin_id} not found')
            except ValueError:
                raise
            except Exception as e:
                self.ap.logger.warning('Failed to validate Knowledge Engine plugin existence (%s)', type(e).__name__)

        kb_uuid = str(uuid.uuid4())
        # Use UUID as collection ID by default for isolation
        collection_id = kb_uuid

        if knowledge_engine_plugin_id == LANGRAG_PLUGIN_ID:
            creation_settings = {'enable_vision': False, **creation_settings}
        mode = retrieval_mode(self.ap, knowledge_engine_plugin_id, creation_settings) if initialize else 'legacy'
        kb_data = {
            'uuid': kb_uuid,
            'config_revision': '0',
            'retrieval_mode': mode,
            'retain_originals': retain_originals,
            'emoji': emoji,
            'workspace_uuid': execution_context.workspace_uuid,
            'name': name,
            'description': description,
            'knowledge_engine_plugin_id': knowledge_engine_plugin_id,
            'collection_id': collection_id,
            'creation_settings': creation_settings,
            'retrieval_settings': effective_retrieval_settings(mode, retrieval_settings or {}),
            'initialized': initialize,
        }

        # Create Entity
        kb = persistence_rag.KnowledgeBase(**kb_data)

        # Persist
        await self.ap.persistence_mgr.execute_async(sqlalchemy.insert(persistence_rag.KnowledgeBase).values(kb_data))

        if initialize:
            workspace_uuid = execution_context.workspace_uuid
            lock = runtime_lock(self.ap, workspace_uuid, kb_uuid)
            try:
                async with lock:
                    runtime_kb = await self.load_knowledge_base(execution_context, kb)
                # Do not block another editor while the plugin is starting.
                await runtime_kb._on_kb_create(execution_context)
            except (Exception, asyncio.CancelledError):
                async with lock:
                    self._pop_runtime(execution_context, kb_uuid)
                    table = persistence_rag.KnowledgeBase
                    scope = (table.workspace_uuid == workspace_uuid, table.uuid == kb_uuid)
                    removed = await self.ap.persistence_mgr.execute_async(
                        sqlalchemy.delete(table).where(*scope, table.config_revision == kb_data['config_revision'])
                    )
                    if getattr(removed, 'rowcount', None) == 0:
                        # Another save owns the settings. Keep them as a retryable draft.
                        await self.ap.persistence_mgr.execute_async(
                            sqlalchemy.update(table)
                            .where(*scope, table.initialized.is_(True))
                            .values(initialized=False, config_revision=uuid.uuid4().hex)
                        )
                raise

        self.ap.logger.info(f'Created new Knowledge Base {name} ({kb_uuid}) using plugin {knowledge_engine_plugin_id}')
        usage.inc(self.ap, execution_context.workspace_uuid, 'kb.create', engine=knowledge_engine_plugin_id)
        return kb

    async def load_knowledge_bases_from_db(self):
        self.ap.logger.info('Loading knowledge bases from db...')

        self.knowledge_bases = {}
        self._scope_generations = {}
        self._knowledge_keys_by_scope = {}

        cloud_runtime = getattr(getattr(self.ap.persistence_mgr, 'mode', None), 'value', None) == 'cloud_runtime'
        if cloud_runtime:

            async def consume(binding, rows):
                for knowledge_base in rows:
                    if knowledge_base.initialized is False:
                        continue
                    try:
                        await self.load_knowledge_base(
                            ExecutionContext(
                                instance_uuid=binding.instance_uuid,
                                workspace_uuid=binding.workspace_uuid,
                                placement_generation=binding.placement_generation,
                            ),
                            knowledge_base,
                            _binding_validated=True,
                        )
                    except Exception as e:
                        self.ap.logger.error(
                            'Error loading knowledge base %s (%s)', knowledge_base.uuid, type(e).__name__
                        )

            await load_cloud_rows(self.ap, persistence_rag.KnowledgeBase, consume)
            return

        # Compatibility path for isolated manager tests and older embedders.
        result = await self.ap.persistence_mgr.execute_async(sqlalchemy.select(persistence_rag.KnowledgeBase))
        knowledge_bases = result.all()

        for knowledge_base in knowledge_bases:
            if knowledge_base.initialized is False:
                continue
            try:
                binding = await self.ap.workspace_service.get_execution_binding(knowledge_base.workspace_uuid)
                execution_context = ExecutionContext(
                    instance_uuid=binding.instance_uuid,
                    workspace_uuid=binding.workspace_uuid,
                    placement_generation=binding.placement_generation,
                )
                await self.load_knowledge_base(execution_context, knowledge_base)
            except Exception as e:
                self.ap.logger.error('Error loading knowledge base %s (%s)', knowledge_base.uuid, type(e).__name__)

    async def load_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        knowledge_base_entity: persistence_rag.KnowledgeBase | sqlalchemy.Row | dict,
        *,
        _binding_validated: bool = False,
    ) -> RuntimeKnowledgeBase:
        if isinstance(knowledge_base_entity, sqlalchemy.Row):
            # Safe access to _mapping for SQLAlchemy 1.4+
            knowledge_base_entity = persistence_rag.KnowledgeBase(**knowledge_base_entity._mapping)
        elif isinstance(knowledge_base_entity, dict):
            # Filter out non-database fields (like knowledge_engine which is computed)
            filtered_dict = {
                k: v for k, v in knowledge_base_entity.items() if k in persistence_rag.KnowledgeBase.ALL_DB_FIELDS
            }
            knowledge_base_entity = persistence_rag.KnowledgeBase(**filtered_dict)

        execution_context = await self._to_execution_context(
            context,
            _binding_validated=_binding_validated,
        )
        if knowledge_base_entity.workspace_uuid != execution_context.workspace_uuid:
            raise WorkspaceNotFoundError('Knowledge base not found')
        runtime_knowledge_base = RuntimeKnowledgeBase(
            ap=self.ap,
            knowledge_base_entity=knowledge_base_entity,
            execution_context=execution_context,
        )

        await runtime_knowledge_base.initialize()

        self._cache_runtime(runtime_knowledge_base)

        return runtime_knowledge_base

    async def get_knowledge_base_by_uuid(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
    ) -> RuntimeKnowledgeBase | None:
        # Share the transaction for placement and index state reads only, never the plugin call.
        workspace_uuid = require_workspace_uuid(context)
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid):
            execution_context = await self._to_execution_context(context)
            runtime = self.knowledge_bases.get((execution_context.workspace_uuid, kb_uuid))
            if not runtime or not runtime._supports_markdown_index():
                return runtime
            # Other Core processes may have saved settings or completed an index
            # transition. Keep the captured runtime intact for in-flight work.
            kb = persistence_rag.KnowledgeBase
            row = (
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(kb).where(
                        kb.workspace_uuid == execution_context.workspace_uuid, kb.uuid == kb_uuid
                    )
                )
            ).first()
        if row is None:
            return None
        prior = runtime.knowledge_base_entity
        if (
            row.config_revision != prior.config_revision
            or row.creation_settings != prior.creation_settings
            or row.vector_operation != prior.vector_operation
            or row.retrieval_mode != prior.retrieval_mode
            or (row.vector_index_state or {}).get('epoch') != (prior.vector_index_state or {}).get('epoch')
        ):
            entity = kb(**row._mapping) if isinstance(row, sqlalchemy.Row) else row
            runtime = RuntimeKnowledgeBase(self.ap, entity, execution_context)
            self._cache_runtime(runtime)
        return runtime

    async def remove_knowledge_base_from_runtime(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
    ) -> None:
        execution_context = await self._to_execution_context(context)
        self._pop_runtime(execution_context, kb_uuid)

    async def delete_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
    ) -> None:
        execution_context = await self._to_execution_context(context)
        kb = await self.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if kb is None:
            result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(persistence_rag.KnowledgeBase)
                .where(persistence_rag.KnowledgeBase.workspace_uuid == execution_context.workspace_uuid)
                .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
            )
            entity = result.first()
            if entity is None:
                raise WorkspaceNotFoundError('Knowledge base not found')
            if entity.initialized is False:
                # Drafts have never created upstream state and are intentionally not cached.
                return
            if isinstance(entity, sqlalchemy.Row):
                entity = persistence_rag.KnowledgeBase(**entity._mapping)
            # Retry after restart without creating upstream state or reopening admission.
            kb = RuntimeKnowledgeBase(self.ap, entity, execution_context)
            self._cache_runtime(kb)
        await kb.dispose(execution_context)
        self._pop_runtime(execution_context, kb_uuid)
