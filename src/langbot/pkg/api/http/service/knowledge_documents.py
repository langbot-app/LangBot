"""Editable Markdown and immutable revision history for business-database knowledge files."""

import asyncio
import functools
from pathlib import PurePosixPath
from uuid import uuid4

import sqlalchemy as sa

from langbot.pkg.api.authz import Permission, require_permission
from langbot.pkg.api.context import ExecutionContext, PrincipalType, RequestContext
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeFileVersion
from langbot.pkg.rag.knowledge import document_images
from langbot.pkg.rag.knowledge.document_versions import prune_history, record_initial_markdown
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.telemetry import usage
from langbot.pkg.workspace.errors import WorkspaceNotFoundError
from langbot.pkg.rag.knowledge.incremental import RetiredChunks
from langbot.pkg.rag.knowledge.vector_index import VectorIndexConflict


# LangRAG's parser also enforces this ceiling on the UTF-8 text it can index.
MAX_MARKDOWN_BYTES = 4 * 1024 * 1024


class DocumentTooLarge(Exception):
    code = 'knowledge_document_too_large'
    status_code = 413


class DocumentConflict(Exception):
    code = 'knowledge_document_conflict'
    status_code = 409


class DocumentUnavailable(Exception):
    code = 'knowledge_document_unavailable'
    status_code = 422


class DocumentIndexError(Exception):
    code = 'knowledge_document_index_failed'
    status_code = 502


def _observe_document_write(action: str):
    """Count a single public write, including conflicts rejected before indexing."""

    def decorate(fn):
        @functools.wraps(fn)
        async def observed(self, context, *args, **kwargs):
            outcome = 'failed'
            try:
                result = await fn(self, context, *args, **kwargs)
                outcome = 'ok'
                return result
            except DocumentConflict:
                outcome = 'conflict'
                raise
            finally:
                try:
                    by = {
                        PrincipalType.ACCOUNT: 'webui',
                        PrincipalType.API_KEY: 'api',
                        PrincipalType.PROCESSOR: 'agent',
                    }.get(context.principal.principal_type, 'other')
                    if usage.actor.get() == 'assistant':
                        by = 'assistant'
                    usage.inc(
                        self.ap, context.workspace_uuid, 'kb.document.write', action=action, by=by, outcome=outcome
                    )
                except Exception:
                    pass

        return observed

    return decorate


def validate_document_name(file_name: str) -> str:
    name = file_name.strip()
    if (
        not name
        or len(name) > 255
        or name in {'.', '..'}
        or any(c in name for c in '/\\')
        or any(ord(c) < 32 or ord(c) == 127 for c in file_name)
    ):
        raise ValueError('Invalid document name')
    return name


def _scope(workspace, kb_id, file_id):
    return (File.workspace_uuid == workspace, File.kb_id == kb_id, File.uuid == file_id)


def _kb_scope(workspace, kb_id):
    return (KnowledgeBase.workspace_uuid == workspace, KnowledgeBase.uuid == kb_id, KnowledgeBase.deleting.is_(False))


def _version_scope(workspace, kb_id, file_id):
    return (
        KnowledgeFileVersion.workspace_uuid == workspace,
        KnowledgeFileVersion.file_id == file_id,
        sa.exists().where(*_scope(workspace, kb_id, file_id), sa.exists().where(*_kb_scope(workspace, kb_id))),
    )


class KnowledgeDocumentService:
    async def validate_editable_bases(self, context: RequestContext, kb_ids: list[str]) -> None:
        result = await self.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeBase.uuid).where(
                KnowledgeBase.workspace_uuid == context.workspace_uuid,
                KnowledgeBase.uuid.in_(kb_ids),
                KnowledgeBase.initialized.is_(True),
                KnowledgeBase.deleting.is_(False),
                KnowledgeBase.knowledge_engine_plugin_id == LANGRAG_PLUGIN_ID,
                KnowledgeBase.retrieval_mode.in_(('full_text', 'hybrid')),
            )
        )
        if {row[0] for row in result.all()} != set(kb_ids):
            raise ValueError('Only initialized, editable LangRAG knowledge bases can be granted')

    async def create_document_image(self, context: RequestContext, kb_uuid: str, content: bytes) -> dict:
        await self._document_runtime(context, kb_uuid, Permission.RESOURCE_MANAGE)
        return await document_images.create_image(self.ap, context, content)

    async def read_document_image(
        self, context: RequestContext, kb_uuid: str, artifact_id: str, file_id: str | None = None
    ) -> dict:
        await self._document_runtime(context, kb_uuid, Permission.RESOURCE_VIEW)
        if not document_images.IMAGE_ID.fullmatch(artifact_id):
            raise WorkspaceNotFoundError('Image not found')
        result = None
        if file_id:
            await self._document_file(context.workspace_uuid, kb_uuid, file_id)
            try:
                result = await self.ap.artifact_service.read_business(
                    context, artifact_id, holder_type=document_images.HOLDER, holder_id=file_id
                )
            except FileNotFoundError:
                # The author may have just pasted an image into an existing draft.
                pass
        if result is None:
            result = await self.ap.artifact_service.read(context, artifact_id)
            if result['metadata']['lifecycle'] != 'temporary':
                raise WorkspaceNotFoundError('Image not found')
        mime = await document_images.inspect_image(self.ap, result['content'], decode=False)
        return {'mime_type': mime, 'content': result['content']}

    async def _document_runtime(self, context, kb_id, permission):
        require_permission(context, permission)
        execution = ExecutionContext.from_request(context)
        kb = (
            await self.ap.persistence_mgr.execute_async(
                sa.select(KnowledgeBase.knowledge_engine_plugin_id, KnowledgeBase.retrieval_mode).where(
                    *_kb_scope(context.workspace_uuid, kb_id)
                )
            )
        ).first()
        if kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        if kb.knowledge_engine_plugin_id != LANGRAG_PLUGIN_ID or kb.retrieval_mode not in (
            'full_text',
            'hybrid',
        ):
            raise DocumentUnavailable('This knowledge engine does not support document editing')
        runtime = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution, kb_id)
        if runtime is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        return runtime, execution

    async def _document_file(self, workspace, kb_id, file_id):
        file = (
            await self.ap.persistence_mgr.execute_async(
                sa.select(File).where(
                    *_scope(workspace, kb_id, file_id), sa.exists().where(*_kb_scope(workspace, kb_id))
                )
            )
        ).first()
        if file is None:
            raise WorkspaceNotFoundError('Knowledge file not found')
        if file.status != 'completed':
            raise DocumentUnavailable('Only fully ingested documents can be edited')
        return file

    async def _editable_file(self, context, runtime, execution, kb_id, file_id):
        file = await self._document_file(execution.workspace_uuid, kb_id, file_id)
        if file.document_version:
            return file
        if not file.artifact_id:
            raise DocumentUnavailable('This file has no retained source for editing')
        try:
            markdown, images = await runtime.parse_original_markdown(execution, file, context)
        except (ValueError, FileNotFoundError) as exc:
            raise DocumentUnavailable('This file has no complete editable text') from exc
        if not isinstance(markdown, str):
            raise DocumentUnavailable('This file has no complete editable text')
        # A concurrent reader may have parsed the same historical upload. Keep the winning snapshot.
        async with self.ap.persistence_mgr.tenant_write_uow(execution.workspace_uuid, operation='knowledge'):
            recorded = await record_initial_markdown(
                self.ap, execution, kb_id, file_id, markdown, created_at=file.created_at
            )
            if recorded and images:
                await document_images.bind_images(self.ap, context, file_id, images)
        return await self._document_file(execution.workspace_uuid, kb_id, file_id)

    async def _snapshot(self, execution, file, version):
        revision = (
            await self.ap.persistence_mgr.execute_async(
                sa.select(
                    KnowledgeFileVersion.version, KnowledgeFileVersion.markdown, KnowledgeFileVersion.created_at
                ).where(
                    *_version_scope(execution.workspace_uuid, file.kb_id, file.uuid),
                    KnowledgeFileVersion.version == version,
                )
            )
        ).first()
        if revision is None:
            raise WorkspaceNotFoundError('Knowledge document version not found')
        return {'version': version, 'markdown': revision.markdown, 'created_at': revision.created_at.isoformat()}

    @staticmethod
    def _page(document: dict, offset: int | None) -> dict:
        if offset is None:
            return document
        end = offset + 8000
        text = document['markdown']
        return {**document, 'markdown': text[offset:end], 'next_offset': end if end < len(text) else None}

    async def read_document(
        self, context: RequestContext, kb_uuid: str, file_id: str, offset: int | None = None
    ) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_VIEW)
        file = await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        document = await self._snapshot(execution, file, file.document_version)
        return {'file_id': file_id, **self._page(document, offset)}

    async def list_document_versions(self, context: RequestContext, kb_uuid: str, file_id: str) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_VIEW)
        await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        rows = await self.ap.persistence_mgr.execute_async(
            sa.select(KnowledgeFileVersion.version, KnowledgeFileVersion.created_at)
            .where(*_version_scope(context.workspace_uuid, kb_uuid, file_id))
            .order_by(KnowledgeFileVersion.version.desc())
        )
        return {'versions': [{'version': row.version, 'created_at': row.created_at.isoformat()} for row in rows]}

    async def read_document_version(
        self, context: RequestContext, kb_uuid: str, file_id: str, version: int, offset: int | None = None
    ) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_VIEW)
        file = await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        return self._page(await self._snapshot(execution, file, version), offset)

    @_observe_document_write('create')
    async def create_document(self, context: RequestContext, kb_uuid: str, name: str, markdown: str) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_MANAGE)
        name = validate_document_name(name)
        if not PurePosixPath(name).suffix:
            name = validate_document_name(name + '.md')
        extension = PurePosixPath(name).suffix[1:].lower()
        if extension not in ('md', 'markdown'):
            raise ValueError('Native documents must use a Markdown extension')
        file_id = str(uuid4())
        file = File(
            uuid=file_id,
            workspace_uuid=context.workspace_uuid,
            kb_id=kb_uuid,
            file_name=name,
            display_name=name,
            extension=extension,
            status='completed',
            engine_document_id=file_id,
            document_version=0,
        )
        return await self._publish_revision(context, runtime, execution, file, markdown, 1, new_file=True)

    @_observe_document_write('save')
    async def save_document(
        self, context: RequestContext, kb_uuid: str, file_id: str, expected_version: int, markdown: str
    ) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_MANAGE)
        file = await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        return await self._change_revision(context, runtime, execution, file, expected_version, markdown)

    @_observe_document_write('edit')
    async def edit_document(
        self, context: RequestContext, kb_uuid: str, file_id: str, expected_version: int, old_text: str, new_text: str
    ) -> dict:
        """Replace one unambiguous span in the stored revision, preserving unseen Markdown."""
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_MANAGE)
        if not old_text.strip() or old_text == new_text:
            raise ValueError('Provide a non-blank original passage and a different replacement')
        file = await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        if expected_version != file.document_version:
            raise DocumentConflict('The document changed. Reload the latest version before editing.')
        current = await self._snapshot(execution, file, expected_version)
        markdown = current['markdown']
        start = markdown.find(old_text)
        # Count overlapping matches too, e.g. "aa" occurs twice in "aaa".
        if start < 0 or markdown.find(old_text, start + 1) >= 0:
            raise DocumentConflict('The passage must match exactly once. Read the document and include more context.')
        updated = markdown[:start] + new_text + markdown[start + len(old_text) :]
        result = await self._change_revision(context, runtime, execution, file, expected_version, updated)
        return {key: result[key] for key in ('file_id', 'version', 'created_at')}

    @_observe_document_write('restore')
    async def restore_document_version(
        self, context: RequestContext, kb_uuid: str, file_id: str, version: int, expected_version: int
    ) -> dict:
        runtime, execution = await self._document_runtime(context, kb_uuid, Permission.RESOURCE_MANAGE)
        file = await self._editable_file(context, runtime, execution, kb_uuid, file_id)
        if expected_version != file.document_version:
            raise DocumentConflict('The document changed. Reload the latest version before restoring.')
        try:
            target = await self._snapshot(execution, file, version)
            return await self._change_revision(context, runtime, execution, file, expected_version, target['markdown'])
        except (WorkspaceNotFoundError, FileNotFoundError):
            # Another writer may have evicted the selected revision since the first read.
            latest = await self._document_file(context.workspace_uuid, kb_uuid, file_id)
            if latest.document_version != expected_version:
                raise DocumentConflict('The document changed. Reload the latest version before restoring.') from None
            raise

    async def _change_revision(self, context, runtime, execution, file, expected_version, markdown):
        if expected_version != file.document_version:
            raise DocumentConflict('The document changed. Reload the latest version before saving.')
        return await self._publish_revision(context, runtime, execution, file, markdown, expected_version + 1)

    async def _discard_generation(self, runtime, execution, generation):
        try:
            await runtime.discard_markdown_index(execution, generation)
        except Exception:
            self.ap.logger.exception('Could not reclaim superseded knowledge index %s', generation)

    async def _publish_revision(self, context, runtime, execution, file, markdown, version, *, new_file=False):
        markdown, images = await document_images.prepare_images(self.ap, context, file.uuid, markdown)
        if len(markdown.encode('utf-8')) > MAX_MARKDOWN_BYTES:
            raise DocumentTooLarge('LangRAG supports up to 4 MiB of Markdown per document')
        if '\x00' in markdown:
            raise ValueError('Markdown cannot contain NUL characters')
        try:
            generation = await runtime.stage_markdown_index(execution, file, markdown)
        except (WorkspaceNotFoundError, DocumentUnavailable, VectorIndexConflict):
            raise
        except Exception as exc:
            raise DocumentIndexError('Indexing failed. Retry saving the document.') from exc
        db = self.ap.persistence_mgr
        workspace = execution.workspace_uuid
        try:
            async with db.tenant_write_uow(workspace, operation='knowledge') as uow:
                admitted = await uow.execute(
                    sa.update(KnowledgeBase).where(*_kb_scope(workspace, file.kb_id)).values(updated_at=sa.func.now())
                )
                if admitted.rowcount != 1:
                    raise WorkspaceNotFoundError('Knowledge base not found')
                if new_file:
                    await uow.execute(
                        sa.insert(File).values(
                            workspace_uuid=workspace,
                            kb_id=file.kb_id,
                            uuid=file.uuid,
                            file_name=file.file_name,
                            display_name=file.display_name,
                            extension=file.extension,
                            status='completed',
                            engine_document_id=file.uuid,
                            document_version=version,
                        )
                    )
                else:
                    changed = await uow.execute(
                        sa.update(File)
                        .where(
                            *_scope(workspace, file.kb_id, file.uuid),
                            File.status == 'completed',
                            File.document_version == file.document_version,
                        )
                        .values(document_version=version)
                    )
                    if changed.rowcount != 1:
                        raise DocumentConflict('The document changed. Reload the latest version before saving.')
                unused = await prune_history(self.ap, context, file.uuid, version, markdown)
                if unused:
                    await self.ap.artifact_service.release_document_images(context, file.uuid, unused, binding=images)
                await document_images.bind_images(self.ap, context, file.uuid, images)
                revision = sa.insert(KnowledgeFileVersion).values(workspace_uuid=workspace, file_id=file.uuid)
                created_at = (
                    await uow.execute(
                        revision.values(version=version, markdown=markdown).returning(KnowledgeFileVersion.created_at)
                    )
                ).scalar_one()
                try:
                    retired = await runtime.publish_markdown_index(execution, file, generation)
                except (WorkspaceNotFoundError, VectorIndexConflict):
                    raise
                except Exception as exc:
                    raise DocumentIndexError('Indexing failed. Retry saving the document.') from exc
        except (Exception, asyncio.CancelledError):
            await self._discard_generation(runtime, execution, generation)
            raise
        if not new_file:
            await self._discard_generation(
                runtime,
                execution,
                retired
                if isinstance(retired, RetiredChunks)
                else file.index_generation or file.engine_document_id or file.uuid,
            )
        return {'file_id': file.uuid, 'version': version, 'markdown': markdown, 'created_at': created_at.isoformat()}
