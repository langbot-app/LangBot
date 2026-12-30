"""Store an upload's complete parser output together with successful ingestion."""

import sqlalchemy as sa

from langbot.pkg.entity.persistence.artifact import ArtifactReference
from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeFileVersion
from langbot.pkg.rag.knowledge import document_images

# Includes the newly published revision. Never renumber versions used for optimistic locking.
RETAINED_VERSIONS = 3


async def prune_history(ap, context, file_id: str, version: int, markdown: str) -> set[str]:
    """Trim after the file version CAS and return obsolete pins in the same transaction."""
    if version <= RETAINED_VERSIONS:
        return set()
    scope = (
        KnowledgeFileVersion.workspace_uuid == context.workspace_uuid,
        KnowledgeFileVersion.file_id == file_id,
    )
    db = ap.persistence_mgr
    await db.execute_async(
        sa.delete(KnowledgeFileVersion).where(*scope, KnowledgeFileVersion.version <= version - RETAINED_VERSIONS)
    )
    pins = await db.execute_async(
        sa.select(ArtifactReference.artifact_id).where(
            ArtifactReference.workspace_uuid == context.workspace_uuid,
            ArtifactReference.holder_type == document_images.HOLDER,
            ArtifactReference.holder_id == file_id,
        )
    )
    unused = set(pins.scalars())
    if unused:
        unused.difference_update(await document_images.referenced_ids(markdown))
    if unused:
        # The new snapshot has not been inserted yet. Even for legacy files
        # with thousands of versions, only the two surviving snapshots are read.
        previous = await db.execute_async(sa.select(KnowledgeFileVersion.markdown).where(*scope))
        for text in previous.scalars():
            unused.difference_update(await document_images.referenced_ids(text))
    return unused


async def record_initial_markdown(
    ap, execution_context, kb_id: str, file_id: str, markdown: str, *, created_at=None
) -> bool:
    """Join the caller's transaction and keep the first complete parser result."""
    workspace = execution_context.workspace_uuid
    result = await ap.persistence_mgr.execute_async(
        sa.update(File)
        .where(
            File.workspace_uuid == workspace,
            File.kb_id == kb_id,
            File.uuid == file_id,
            File.document_version == 0,
            File.status == 'completed',
            sa.exists().where(
                KnowledgeBase.workspace_uuid == workspace,
                KnowledgeBase.uuid == kb_id,
                KnowledgeBase.deleting.is_(False),
            ),
        )
        .values(document_version=1)
    )
    if result.rowcount == 1:
        revision = sa.insert(KnowledgeFileVersion).values(
            workspace_uuid=workspace, file_id=file_id, version=1, markdown=markdown
        )
        if created_at is not None:
            revision = revision.values(created_at=created_at)
        await ap.persistence_mgr.execute_async(revision)
        return True
    return False
