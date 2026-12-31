"""A fresh Core and LangRAG instance for each open of the same SQLite library."""

from contextlib import asynccontextmanager
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from langbot_plugin.api.entities.builtin.rag import IngestionContext, RetrievalContext
import sqlalchemy as sa

from benchmarks.state_fixture import attach_installation_state
from components.knowledge_engine.langrag import LangRAG
from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import ExecutionContext, PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.entity.persistence.artifact import Artifact, ArtifactReference
from langbot.pkg.entity.persistence.rag import (
    File,
    KnowledgeBase,
    KnowledgeDocument,
    KnowledgeFileVersion,
    KnowledgeTextChunk,
)
from langbot.pkg.entity.persistence.user import User
from langbot.pkg.entity.persistence.workspace import Workspace
from langbot.pkg.persistence.alembic_runner import ensure_sqlite_knowledge_fts
from langbot.pkg.rag.knowledge.kbmgr import RAGManager
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.rag.service.runtime import RAGRuntimeService
from tests.daily.semantic.storage import storage

EDITOR = RequestContext(
    instance_uuid='local',
    placement_generation=1,
    request_id='edit',
    auth_type='user-token',
    principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid='alice'),
    workspace=WorkspaceContext('studio', None, 'owner', permissions_for_role('owner')),
)
RUN = ExecutionContext.from_request(EDITOR)
KB = 'library'


@asynccontextmanager
async def library(path=None):
    tables = (
        User,
        Workspace,
        Artifact,
        ArtifactReference,
        KnowledgeBase,
        File,
        KnowledgeFileVersion,
        KnowledgeDocument,
        KnowledgeTextChunk,
    )
    fresh = path is None or not path.exists()
    async with storage(*tables, path=path) as db:
        async with db.db.get_engine().begin() as conn:
            await conn.exec_driver_sql('PRAGMA foreign_keys=ON')
            assert await conn.run_sync(ensure_sqlite_knowledge_fts)
        if fresh:
            await db.execute_async(
                sa.insert(Workspace).values(
                    uuid=RUN.workspace_uuid, instance_uuid=RUN.instance_uuid, name='Studio', slug='studio'
                )
            )
            settings = dict(
                uuid=KB,
                workspace_uuid=RUN.workspace_uuid,
                name='Library',
                collection_id='collection',
                retrieval_mode='full_text',
                knowledge_engine_plugin_id=LANGRAG_PLUGIN_ID,
                creation_settings={'enable_vision': False, 'chunk_size': 96, 'overlap': 0},
            )
            await db.execute_async(sa.insert(KnowledgeBase).values(**settings))
        app = SimpleNamespace(
            persistence_mgr=db,
            logger=Mock(),
            workspace_service=SimpleNamespace(get_execution_binding=AsyncMock(return_value=RUN)),
        )
        host = app.rag_runtime_service = RAGRuntimeService(app)
        app.rag_mgr = RAGManager(app)

        # Replace only the plugin transport. Exercise the SDK payloads and the real
        # indexing, publication, query and neighbor lookup paths on both sides.
        async def vector_list(**kwargs):
            items, total = await host.vector_list(RUN, plugin_id=LANGRAG_PLUGIN_ID, **kwargs)
            return {'items': items, 'total': total}

        engine = LangRAG()
        engine.plugin = await attach_installation_state(
            SimpleNamespace(
                vector_upsert=partial(host.vector_upsert, RUN, plugin_id=LANGRAG_PLUGIN_ID),
                vector_search=partial(host.vector_search, RUN),
                vector_delete=partial(host.vector_delete, RUN, plugin_id=LANGRAG_PLUGIN_ID),
                vector_list=vector_list,
            )
        )

        async def ingest(plugin_id, request):
            assert plugin_id == LANGRAG_PLUGIN_ID
            result = await engine.ingest(IngestionContext.model_validate(request))
            return result.model_dump(mode='json')

        async def retrieve(plugin_id, request, *, context):
            assert plugin_id == LANGRAG_PLUGIN_ID and context == RUN
            result = await engine.retrieve(RetrievalContext.model_validate(request))
            return result.model_dump(mode='json')

        async def delete(plugin_id, document_id, kb_id):
            assert plugin_id == LANGRAG_PLUGIN_ID
            return await engine.delete_document(kb_id, document_id)

        app.plugin_connector = SimpleNamespace(
            require_workspace_context=AsyncMock(return_value=RUN),
            call_rag_ingest=ingest,
            call_rag_retrieve=retrieve,
            call_rag_delete_document=delete,
        )
        await app.rag_mgr.initialize()
        runtime = await app.rag_mgr.get_knowledge_base_by_uuid(RUN, KB)
        assert runtime is not None
        yield KnowledgeService(app), runtime


# Each plain Markdown paragraph fits a single chunk. No pair fits together.
def paragraph(tag):
    return f'catalog {tag} ' + 'rail delivery schedule for the west depot in May'


def source(tags):
    return '\n\n'.join(map(paragraph, tags))
