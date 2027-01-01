"""A real in-memory knowledge service with a local Knowledge Engine boundary."""

from contextlib import asynccontextmanager
import logging
from types import SimpleNamespace

from sqlalchemy.ext.asyncio import create_async_engine

from langbot.pkg.core import app as _app_bootstrap  # noqa: F401
from langbot.pkg.api.http.context import ExecutionContext
from langbot.pkg.api.http.service.knowledge import KnowledgeService
from langbot.pkg.entity.persistence.rag import Chunk, File, KnowledgeBase
from langbot.pkg.persistence.mgr import PersistenceManager
from langbot.pkg.rag.knowledge.kbmgr import RAGManager
from langbot.pkg.rag.knowledge.settings import LANGRAG_PLUGIN_ID
from langbot.pkg.workspace.errors import WorkspaceNotFoundError


CONTEXT = ExecutionContext('local', '00000000-0000-0000-0000-00000000000a', 2)
ENGINE = 'author/engine'


class KnowledgeEngines:
    is_enable_plugin = True

    def __init__(self):
        self.engines = [{'plugin_id': ENGINE, 'capabilities': ['doc_ingestion']}, {'plugin_id': LANGRAG_PLUGIN_ID}]
        self.creation_schema = {}
        self.retrieval_schema = {}
        self.available = True
        self.created = []

    async def require_workspace_context(self, context):
        if not self.available:
            raise WorkspaceNotFoundError('Plugin resource not found')
        return context

    async def list_knowledge_engines(self):
        return self.engines

    async def get_rag_creation_schema(self, plugin_id):
        return self.creation_schema

    async def get_rag_retrieval_schema(self, plugin_id):
        return self.retrieval_schema

    async def rag_on_kb_create(self, plugin_id, kb_id, config):
        self.created.append((plugin_id, kb_id, config))


@asynccontextmanager
async def knowledge_service():
    async def binding(workspace_uuid, *, expected_generation):
        return ExecutionContext(CONTEXT.instance_uuid, workspace_uuid, expected_generation)

    app = SimpleNamespace(
        logger=logging.getLogger(__name__),
        instance_config=SimpleNamespace(data={}),
        plugin_connector=KnowledgeEngines(),
        workspace_service=SimpleNamespace(get_execution_binding=binding),
        vector_db_mgr=SimpleNamespace(enabled=True),
    )
    engine = create_async_engine('sqlite+aiosqlite://')
    app.persistence_mgr = PersistenceManager(app)
    app.persistence_mgr.db = SimpleNamespace(get_engine=lambda: engine)
    app.rag_mgr = RAGManager(app)
    try:
        async with engine.begin() as conn:
            for model in (KnowledgeBase, File, Chunk):
                await conn.run_sync(model.__table__.create)
        yield KnowledgeService(app)
    finally:
        await engine.dispose()
