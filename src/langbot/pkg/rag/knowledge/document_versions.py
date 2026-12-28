"""Store an upload's complete parser output together with successful ingestion."""

import sqlalchemy as sa

from langbot.pkg.entity.persistence.rag import File, KnowledgeBase, KnowledgeFileVersion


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
