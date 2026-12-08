from __future__ import annotations

from pathlib import PurePosixPath

from ....i18n import t
from ....telemetry import usage

import sqlalchemy

from ....agent.runner import config_schema
from ....agent.runner.config_resolver import RunnerConfigResolver
from ....agent.runner.resource_policy import ResourcePolicyProjector
from ....api.authz import Permission, require_permission
from ....api.context import PrincipalType
from ....api.http.authz import WorkspaceRequiredError
from ....api.http.context import ExecutionContext, RequestContext
from ....core import app
from ....entity.persistence.agent import Agent
from ....entity.persistence.bot import Bot
from ....entity.persistence.pipeline import LegacyPipeline
from ....entity.persistence.workflow import Workflow
from ....entity.persistence import rag as persistence_rag
from ....rag.errors import KnowledgeIngestionInProgressError
from ....rag.knowledge import vector_index
from ....rag.knowledge.settings import (
    LANGRAG_PLUGIN_ID,
    effective_retrieval_settings,
    require_full_text_support,
    retrieval_mode,
    wants_full_text,
)
from ....workspace.errors import WorkspaceNotFoundError
from .knowledge_documents import KnowledgeDocumentService, validate_document_name
from .secrets import redact_secrets, restore_secret_placeholders
from .tenant import TenantContext, require_workspace_uuid, scope_statement


def _is_template(value):
    return isinstance(value, str) and any(marker in value for marker in ('{{', '{%', '{#'))


async def _workflow_references(graph, kb_uuid, runner_reference):
    nodes = graph.get('nodes') if isinstance(graph, dict) else None
    if not isinstance(nodes, list):
        yield {'relation': 'uncertain', 'reason': 'invalid_configuration'}
        return
    for node in nodes:
        if not isinstance(node, dict) or node.get('type') not in ('knowledge', 'agent'):
            continue
        config = node.get('config')
        if not isinstance(config, dict):
            continue
        match = None
        if node['type'] == 'agent':
            match = await runner_reference('workflow', config.get('agent'))
        elif config.get('kb_uuid') == kb_uuid:
            match = {'relation': 'direct'}
        elif _is_template(config.get('kb_uuid')):
            match = {'relation': 'uncertain', 'reason': 'dynamic_target'}
        if match:
            location = {'node_id': node['id']} if isinstance(node.get('id'), str) else {}
            yield {**location, **match}


class KnowledgeService(KnowledgeDocumentService):
    """知识库服务"""

    ap: app.Application

    def __init__(self, ap: app.Application) -> None:
        self.ap = ap

    @staticmethod
    def _execution_context(context: RequestContext | ExecutionContext) -> ExecutionContext:
        if isinstance(context, RequestContext):
            return ExecutionContext.from_request(context)
        if isinstance(context, ExecutionContext):
            return context
        raise WorkspaceRequiredError('RequestContext or ExecutionContext is required')

    async def get_knowledge_bases(self, context: TenantContext, *, include_secret: bool = False) -> list[dict]:
        """获取所有知识库"""
        require_workspace_uuid(context)
        knowledge_bases = await self.ap.rag_mgr.get_all_knowledge_base_details(context)
        return knowledge_bases if include_secret else [redact_secrets(base) for base in knowledge_bases]

    async def get_knowledge_base_summaries(self, context: TenantContext) -> list[dict]:
        """List stored knowledge bases without requiring Knowledge Engine runtime enrichment."""
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(
                persistence_rag.KnowledgeBase.uuid,
                persistence_rag.KnowledgeBase.name,
                persistence_rag.KnowledgeBase.description,
                persistence_rag.KnowledgeBase.knowledge_engine_plugin_id,
                persistence_rag.KnowledgeBase.initialized,
            ).where(persistence_rag.KnowledgeBase.workspace_uuid == require_workspace_uuid(context))
        )
        return [dict(row) for row in result.mappings().all()]

    async def get_knowledge_base(
        self,
        context: TenantContext,
        kb_uuid: str,
        *,
        include_secret: bool = False,
    ) -> dict | None:
        """获取知识库"""
        require_workspace_uuid(context)
        knowledge_base = await self.ap.rag_mgr.get_knowledge_base_details(context, kb_uuid)
        if knowledge_base is None or include_secret:
            return knowledge_base
        return redact_secrets(knowledge_base)

    async def get_vector_index(self, context: RequestContext, kb_uuid: str) -> dict:
        require_permission(context, Permission.RESOURCE_VIEW)
        return await vector_index.status(self.ap, self._execution_context(context), kb_uuid)

    async def set_vector_index(
        self, context: RequestContext, kb_uuid: str, enabled: bool, embedding_model_uuid: str | None = None
    ) -> dict:
        require_permission(context, Permission.RESOURCE_MANAGE)
        execution = self._execution_context(context)
        state, token = await vector_index.prepare(self.ap, execution, kb_uuid, enabled, embedding_model_uuid)
        if token is not None:
            worker = vector_index.run(self.ap, execution, kb_uuid, token)
            try:
                self.ap.task_mgr.create_user_task(
                    worker,
                    kind='knowledge-operation',
                    name=f'knowledge-vector-index-{kb_uuid}',
                    label='Update knowledge vector index',
                    instance_uuid=execution.instance_uuid,
                    workspace_uuid=execution.workspace_uuid,
                    placement_generation=execution.placement_generation,
                )
            except BaseException:
                worker.close()
                await vector_index.fail(self.ap, execution, kb_uuid, token)
                raise
        return state

    @staticmethod
    def _validate_retain_originals(value: object) -> bool:
        if not isinstance(value, bool):
            raise ValueError('retain_originals must be a boolean')
        return value

    async def _reference_sources(self, context, model, *columns, criteria=()):
        # Keep at most one batch of potentially large prompts, graphs or bindings in memory.
        query = scope_statement(sqlalchemy.select(model.uuid, model.name, *columns), model, context).where(*criteria)
        query = query.order_by(model.uuid).limit(16)
        after = None
        while True:
            result = await self.ap.persistence_mgr.execute_async(
                query if after is None else query.where(model.uuid > after)
            )
            count = 0
            for count, row in enumerate(result, start=1):
                after = row.uuid
                yield row
            if count < 16:
                return

    async def _knowledge_reference_rows(self, context, kb_uuid):
        from ....platform.botmgr import RuntimeBot

        descriptors = None
        targets = set()

        async def runner_reference(kind, config):
            nonlocal descriptors
            if kind == 'workflow':
                # Workflow templates are applied to values at runtime; never return their contents.
                runner_id = RunnerConfigResolver.resolve_agent_id(config) if isinstance(config, dict) else None
                if _is_template(config) or _is_template(runner_id):
                    return {'relation': 'uncertain', 'reason': 'dynamic_target'}
            try:
                if kind == 'pipeline':
                    RunnerConfigResolver.validate_pipeline_config(config)
                    runner_id = RunnerConfigResolver.resolve_runner_id(config)
                    selected = RunnerConfigResolver.resolve_runner_config(config, runner_id) if runner_id else {}
                else:
                    _, runner_id, selected = RunnerConfigResolver.resolve_agent_config(config)
                    if runner_id:
                        RunnerConfigResolver.validate_runner_id(runner_id)
            except ValueError:
                return {'relation': 'uncertain', 'reason': 'invalid_configuration'}
            if not runner_id:
                return None
            if descriptors is None:
                available = await self.ap.runner_registry.list_runners(context, bound_plugins=None, usage=None)
                descriptors = {descriptor.id: descriptor for descriptor in available}
            descriptor = descriptors.get(runner_id)
            source = {'runner_id': runner_id}
            if descriptor is None:
                return {**source, 'relation': 'uncertain', 'reason': 'runner_unavailable'}
            if not config_schema.uses_host_knowledge_bases(descriptor):
                return None
            selected_ids = config_schema.extract_knowledge_base_uuids(descriptor, selected)
            if kind != 'pipeline':
                if not {'list', 'retrieve'}.intersection(descriptor.permissions.knowledge_bases):
                    return None
                policy = ResourcePolicyProjector.from_runner_config(selected)
                selected_ids.extend(policy.allowed_kb_uuids or [])
            if kb_uuid in selected_ids:
                return {**source, 'relation': 'direct'}
            if kind == 'workflow':
                fields = config_schema.declared_resource_selectors(descriptor).get('knowledge_bases', [])
                if any(_is_template(value) for value in selected_ids) or any(
                    _is_template(selected.get(field)) for field in ['knowledge-bases', *fields]
                ):
                    return {**source, 'relation': 'uncertain', 'reason': 'dynamic_target'}
            return None

        for kind, model in (('pipeline', LegacyPipeline), ('agent', Agent)):
            criteria = (Agent.kind == 'agent',) if kind == 'agent' else ()
            async for uuid, name, config in self._reference_sources(context, model, model.config, criteria=criteria):
                match = await runner_reference(kind, config)
                if match:
                    if match['relation'] == 'direct':
                        targets.add((kind, uuid))
                    yield {'kind': kind, 'uuid': uuid, 'name': name, **match}

        async for uuid, name, graph, enabled in self._reference_sources(
            context, Workflow, Workflow.graph, Workflow.is_enabled
        ):
            async for match in _workflow_references(graph, kb_uuid, runner_reference):
                if match['relation'] == 'direct':
                    targets.add(('workflow', uuid))
                yield {'kind': 'workflow', 'uuid': uuid, 'name': name, 'enabled': enabled, **match}

        if not targets:
            return
        async for uuid, name, bindings, enabled in self._reference_sources(
            context, Bot, Bot.event_bindings, Bot.enable
        ):
            for route in RuntimeBot._get_event_bindings_from_value(bindings):
                target_kind, target_uuid = route.get('target_type'), route.get('target_uuid')
                if (
                    not isinstance(target_kind, str)
                    or not isinstance(target_uuid, str)
                    or (target_kind, target_uuid) not in targets
                ):
                    continue
                row = {
                    'kind': 'bot',
                    'uuid': uuid,
                    'name': name,
                    'relation': 'bot_route',
                    'target_kind': target_kind,
                    'target_uuid': target_uuid,
                    'enabled': enabled,
                    'route_enabled': bool(route.get('enabled', True)),
                }
                if isinstance(route.get('id'), str) and route['id']:
                    row['route_id'] = route['id']
                yield row

    async def list_knowledge_base_references(
        self, context: TenantContext, kb_uuid: str, limit: int = 50, offset: int = 0
    ) -> dict:
        """Inspect saved configuration only; the target need not have a running Knowledge Engine."""
        model = persistence_rag.KnowledgeBase
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.select(model.uuid).where(model.uuid == kb_uuid), model, context)
        )
        if result.scalar_one_or_none() is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        rows = []
        total = 0
        async for row in self._knowledge_reference_rows(context, kb_uuid):
            if offset <= total < offset + limit:
                rows.append(row)
            total += 1
        page = {
            'kb_uuid': kb_uuid,
            'scope': 'saved_static_configuration',
            'rows': rows,
            'total': total,
            'limit': limit,
            'offset': offset,
        }
        if offset + limit < total:
            page['next_offset'] = offset + limit
        return page

    async def create_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        kb_data: dict,
    ) -> str:
        """创建知识库"""
        require_workspace_uuid(context)
        # In new architecture, we delegate entirely to RAGManager which uses plugins.
        # Legacy internal KB creation is removed.
        from .workspace_limits import workspace_limits

        limitation = await workspace_limits(self.ap, require_workspace_uuid(context))
        max_knowledge_bases = limitation.get('max_knowledge_bases', -1)
        if max_knowledge_bases >= 0:
            knowledge_bases = await self.ap.rag_mgr.get_all_knowledge_base_details(context)
            if len(knowledge_bases) >= max_knowledge_bases:
                raise ValueError(
                    t(
                        'Maximum number of {resource} ({limit}) reached',
                        resource=t('knowledge bases'),
                        limit=max_knowledge_bases,
                    )
                )

        knowledge_engine_plugin_id = kb_data.get('knowledge_engine_plugin_id')
        if not knowledge_engine_plugin_id:
            raise ValueError('knowledge_engine_plugin_id is required')

        creation_settings = restore_secret_placeholders(kb_data.get('creation_settings', {}))
        retrieval_settings = kb_data.get('retrieval_settings', {})
        defer_initialization = kb_data.get('defer_initialization') is True

        if not defer_initialization:
            await self._validate_schema_required_fields(
                context,
                knowledge_engine_plugin_id,
                creation_settings,
                retrieval_settings,
            )

        create_kwargs = {
            'name': kb_data.get('name', 'Untitled'),
            'knowledge_engine_plugin_id': knowledge_engine_plugin_id,
            'creation_settings': creation_settings,
            'retrieval_settings': retrieval_settings,
            'description': kb_data.get('description', ''),
        }
        if 'emoji' in kb_data:
            create_kwargs['emoji'] = kb_data['emoji']
        if 'retain_originals' in kb_data:
            create_kwargs['retain_originals'] = self._validate_retain_originals(kb_data['retain_originals'])
        if defer_initialization:
            create_kwargs['initialize'] = False
        kb = await self.ap.rag_mgr.create_knowledge_base(context, **create_kwargs)
        return kb.uuid

    async def _validate_schema_required_fields(
        self,
        context: RequestContext | ExecutionContext,
        plugin_id: str,
        creation_settings: dict,
        retrieval_settings: dict,
    ) -> None:
        """Validate required fields based on plugin's creation_schema and retrieval_schema.

        This is a business-agnostic validation that checks all fields marked as
        required in the plugin's schema, regardless of field type.

        Args:
            plugin_id: Knowledge Engine plugin ID.
            creation_settings: User-provided creation settings.
            retrieval_settings: User-provided retrieval settings.

        Raises:
            ValueError: If any required field is missing or empty.
        """
        text_only = wants_full_text(plugin_id, creation_settings)
        if not self.ap.plugin_connector.is_enable_plugin:
            if text_only:
                require_full_text_support(None)
            return

        # Validate creation_schema
        await self.ap.plugin_connector.require_workspace_context(context)
        creation_schema = None
        try:
            creation_schema = await self.ap.plugin_connector.get_rag_creation_schema(plugin_id)
            self._check_required_fields(creation_schema, creation_settings, 'creation_settings')
        except ValueError:
            raise
        except Exception as e:
            self.ap.logger.warning(f'Failed to get creation_schema for validation: {e}')

        if text_only:
            require_full_text_support(creation_schema)

        # Validate retrieval_schema
        await self.ap.plugin_connector.require_workspace_context(context)
        try:
            retrieval_schema = await self.ap.plugin_connector.get_rag_retrieval_schema(plugin_id)
            self._check_required_fields(retrieval_schema, retrieval_settings, 'retrieval_settings')
        except ValueError:
            raise
        except Exception as e:
            self.ap.logger.warning(f'Failed to get retrieval_schema for validation: {e}')

    def _check_required_fields(
        self,
        schema: dict | list,
        settings: dict,
        context: str,
    ) -> None:
        """Check required fields in schema against provided settings.

        Args:
            schema: Plugin-defined schema (can be list or dict with 'schema' key).
            settings: User-provided settings values.
            context: Context name for error messages (e.g., 'creation_settings').

        Raises:
            ValueError: If a required field is missing or empty.
        """
        if not schema:
            return

        # schema can be a list directly, or a dict with 'schema' key
        items = schema if isinstance(schema, list) else schema.get('schema', [])
        if not items:
            return

        for item in items:
            field_name = item.get('name')
            if not field_name:
                continue

            is_required = item.get('required', False)
            if not is_required:
                continue

            # Check show_if condition - if field is conditionally shown, only validate when condition is met
            show_if = item.get('show_if')
            if show_if:
                depend_field = show_if.get('field')
                operator = show_if.get('operator')
                expected_value = show_if.get('value')

                if depend_field and operator:
                    depend_value = settings.get(depend_field)
                    # If show_if condition is not met, skip validation for this field
                    if operator == 'eq' and depend_value != expected_value:
                        continue
                    if operator == 'neq' and depend_value == expected_value:
                        continue
                    if operator == 'in' and isinstance(expected_value, list) and depend_value not in expected_value:
                        continue

            value = settings.get(field_name)

            # Validate required field has a non-empty value
            if value is None or (isinstance(value, str) and value.strip() == ''):
                # Get field label for friendly error message
                label = item.get('label', {})
                field_label = (
                    label.get('en_US', field_name)
                    or label.get('zh_Hans', field_name)
                    or label.get('zh_Hant', field_name)
                    or field_name
                )
                raise ValueError(f'{field_label} is required ({context}.{field_name})')

    async def update_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
        kb_data: dict,
    ) -> None:
        """更新知识库"""
        workspace_uuid = require_workspace_uuid(context)
        current = await self.get_knowledge_base(context, kb_uuid, include_secret=True)
        if current is None:
            raise WorkspaceNotFoundError('Knowledge base not found')

        should_initialize = current.get('initialized', True) is False and kb_data.get('initialize_engine') is True
        if should_initialize:
            plugin_id = current.get('knowledge_engine_plugin_id')
            if not plugin_id:
                raise ValueError('knowledge_engine_plugin_id is required')
            creation_settings = restore_secret_placeholders(kb_data.get('creation_settings', {}))
            retrieval_settings = kb_data.get('retrieval_settings', {})
            await self._validate_schema_required_fields(
                context,
                plugin_id,
                creation_settings,
                retrieval_settings,
            )
            mode = retrieval_mode(self.ap, plugin_id, creation_settings)
            filtered_data = {
                'retrieval_mode': mode,
                'name': kb_data.get('name', current.get('name', 'Untitled')),
                'description': kb_data.get('description', current.get('description', '')),
                'emoji': kb_data.get('emoji', current.get('emoji', '📚')),
                'creation_settings': creation_settings,
                'retrieval_settings': retrieval_settings,
                'initialized': True,
            }
        else:
            filtered_data = {k: v for k, v in kb_data.items() if k in persistence_rag.KnowledgeBase.MUTABLE_FIELDS}

        if 'retrieval_settings' in filtered_data:
            mode = filtered_data.get('retrieval_mode', current.get('retrieval_mode', 'legacy'))
            filtered_data['retrieval_settings'] = effective_retrieval_settings(
                mode, filtered_data['retrieval_settings'] or {}
            )
        if 'retain_originals' in kb_data:
            filtered_data['retain_originals'] = self._validate_retain_originals(kb_data['retain_originals'])
        if not filtered_data:
            return

        updated = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(persistence_rag.KnowledgeBase)
            .values(filtered_data)
            .where(persistence_rag.KnowledgeBase.vector_operation.is_(None))
            .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
            .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
        )
        if updated.rowcount == 0:
            await self._raise_vector_conflict_or_missing(workspace_uuid, kb_uuid)

        await self.ap.rag_mgr.remove_knowledge_base_from_runtime(context, kb_uuid)

        kb = await self.get_knowledge_base(context, kb_uuid, include_secret=True)
        if kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        if kb.get('initialized', True) is False:
            usage.inc(self.ap, workspace_uuid, 'kb.update', engine=current.get('knowledge_engine_plugin_id'))
            return

        runtime_kb = await self.ap.rag_mgr.load_knowledge_base(context, kb)
        if should_initialize:
            try:
                await runtime_kb._on_kb_create(self._execution_context(context))
            except Exception:
                await self.ap.rag_mgr.remove_knowledge_base_from_runtime(context, kb_uuid)
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.update(persistence_rag.KnowledgeBase)
                    .values(
                        name=current.get('name', 'Untitled'),
                        description=current.get('description', ''),
                        emoji=current.get('emoji', '📚'),
                        creation_settings=current.get('creation_settings', {}),
                        retrieval_settings=current.get('retrieval_settings', {}),
                        retrieval_mode=current.get('retrieval_mode', 'legacy'),
                        retain_originals=current.get('retain_originals', False),
                        initialized=False,
                    )
                    .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
                    .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
                )
                raise

        usage.inc(self.ap, workspace_uuid, 'kb.update', engine=current.get('knowledge_engine_plugin_id'))

    async def _check_doc_capability(self, context: TenantContext, kb_uuid: str, operation: str) -> None:
        """Check if the KB's Knowledge Engine supports document operations.

        Args:
            kb_uuid: Knowledge base UUID.
            operation: Human-readable operation name for error messages.

        Raises:
            Exception: If the KB does not support doc_ingestion.
        """
        kb_info = await self.ap.rag_mgr.get_knowledge_base_details(context, kb_uuid)
        if not kb_info:
            raise WorkspaceNotFoundError('Knowledge base not found')
        capabilities = kb_info.get('knowledge_engine', {}).get('capabilities', [])
        if 'doc_ingestion' not in capabilities:
            raise Exception(f'This knowledge base does not support {operation}')

    async def store_file(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
        file_id: str,
        parser_plugin_id: str | None = None,
    ) -> int:
        """Preserve the task ID returned by the Workspace operation."""
        task_id, _ = await self.store_file_with_identity(context, kb_uuid, file_id, parser_plugin_id)
        return task_id

    async def store_file_with_identity(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
        file_id: str,
        parser_plugin_id: str | None = None,
    ) -> tuple[int, str | None]:
        execution_context = self._execution_context(context)
        runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if runtime_kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')

        await self._check_doc_capability(context, kb_uuid, 'document upload')

        if isinstance(context, RequestContext) and context.principal.principal_type in {
            PrincipalType.ACCOUNT,
            PrincipalType.API_KEY,
        }:
            task_id, file_uuid = await runtime_kb.store_uploaded_file(context, file_id, parser_plugin_id)
        else:
            task_id = await runtime_kb.store_file(execution_context, file_id, parser_plugin_id=parser_plugin_id)
            file_uuid = None

        # Update the KB's updated_at timestamp
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(persistence_rag.KnowledgeBase)
            .values(updated_at=sqlalchemy.func.now())
            .where(persistence_rag.KnowledgeBase.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
        )

        return task_id, file_uuid

    async def store_artifact(
        self, context: RequestContext, kb_uuid: str, artifact_id: str, parser_plugin_id: str | None = None
    ) -> int:
        """Explicitly delegate an owned Artifact to this knowledge base's ingestion."""
        from ....api.authz import Permission, PermissionDeniedError, require_permission

        if not isinstance(context, RequestContext) or context.principal.principal_type not in {
            PrincipalType.ACCOUNT,
            PrincipalType.API_KEY,
        }:
            raise PermissionDeniedError(t('Artifact knowledge ingestion requires an account or API key'))
        require_permission(context, Permission.RESOURCE_MANAGE)
        require_permission(context, Permission.RESOURCE_VIEW)
        execution_context = self._execution_context(context)
        runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if runtime_kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        await self._check_doc_capability(context, kb_uuid, 'document upload')
        return await runtime_kb.store_artifact(context, artifact_id, parser_plugin_id=parser_plugin_id)

    async def retrieve_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
        query: str,
        retrieval_settings: dict | None = None,
    ) -> list[dict]:
        """检索知识库"""
        execution_context = self._execution_context(context)
        runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if runtime_kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')

        from ....telemetry import features as telemetry_features

        telemetry_features.increment(self.ap, 'kb', 'retrievals')
        results = await runtime_kb.retrieve(execution_context, query, settings=retrieval_settings)

        return [result.model_dump() for result in results]

    async def _file_for_read(self, context: RequestContext, kb_uuid: str, file_id: str):
        from ....api.authz import Permission, require_permission

        require_permission(context, Permission.RESOURCE_VIEW)
        file, kb = persistence_rag.File, persistence_rag.KnowledgeBase
        stmt = (
            sqlalchemy.select(
                file.artifact_id, file.engine_document_id, kb.retrieval_mode, kb.knowledge_engine_plugin_id
            )
            .join(kb, sqlalchemy.and_(kb.uuid == file.kb_id, kb.workspace_uuid == file.workspace_uuid))
            .where(
                file.workspace_uuid == context.workspace_uuid,
                file.kb_id == kb_uuid,
                file.uuid == file_id,
                kb.deleting.is_(False),
            )
        )
        row = (await self.ap.persistence_mgr.execute_async(stmt)).first()
        if row is None:
            raise WorkspaceNotFoundError('Knowledge file not found')
        return row

    async def read_file_original(self, context: RequestContext, kb_uuid: str, file_id: str) -> dict:
        """Read a retained original using the file's business binding."""
        file = await self._file_for_read(context, kb_uuid, file_id)
        if not file.artifact_id:
            raise WorkspaceNotFoundError('Knowledge file original not found')
        result = await self.ap.artifact_service.read_business(
            context,
            file.artifact_id,
            holder_type='knowledge_file',
            holder_id=file_id,
        )
        if (await self._file_for_read(context, kb_uuid, file_id)).artifact_id != file.artifact_id:
            raise WorkspaceNotFoundError('Knowledge file not found')
        return result

    async def list_file_chunks(
        self, context: RequestContext, kb_uuid: str, file_id: str, limit: int = 20, offset: int = 0
    ) -> dict:
        """List this file's indexed passages without synthesizing an original."""
        file = await self._file_for_read(context, kb_uuid, file_id)
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError('Expected a limit between 1 and 100 and a nonnegative offset')
        execution = self._execution_context(context)
        source_id = file.engine_document_id if file.engine_document_id is not None else file_id
        filters = {'file_id': source_id}
        if file.retrieval_mode in ('legacy', 'vector'):
            # Pre-plugin installations may still have passages in the original SQL table.
            chunk = persistence_rag.Chunk
            scope = (chunk.workspace_uuid == context.workspace_uuid, chunk.file_id == file_id)
            count = (
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(sqlalchemy.func.count()).select_from(chunk).where(*scope)
                )
            ).scalar_one()
            if count:
                rows = await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(chunk.uuid, chunk.text)
                    .where(*scope)
                    .order_by(chunk.uuid)
                    .limit(limit)
                    .offset(offset)
                )
                return {
                    'items': [{'id': row.uuid, 'document': row.text, 'metadata': {}} for row in rows],
                    'total': count,
                }
            if file.knowledge_engine_plugin_id != LANGRAG_PLUGIN_ID or not self.ap.vector_db_mgr.enabled:
                return {'items': [], 'total': -1}
            items, total = await self.ap.vector_db_mgr.list_by_filter(execution, kb_uuid, filters, limit, offset)
        else:
            items, total = await self.ap.rag_runtime_service.text_store.list_chunks(
                execution, kb_uuid, filters, limit, offset
            )
        await self._file_for_read(context, kb_uuid, file_id)
        passages = []
        for item in items:
            meta = item.get('metadata') or {}
            passages.append(
                {
                    'id': item['id'],
                    'document': item.get('document') or meta.get('text') or '',
                    'metadata': {key: meta[key] for key in ('page', 'chunk_index', 'heading_path') if key in meta},
                }
            )
        return {'items': passages, 'total': total}

    async def get_files_by_knowledge_base(self, context: TenantContext, kb_uuid: str) -> list[dict]:
        """获取知识库文件"""
        return await self.query_knowledge_base_files(context, kb_uuid)

    async def query_knowledge_base_files(
        self,
        context: TenantContext,
        kb_uuid: str,
        *,
        upload_id: str | None = None,
        document_uuid: str | None = None,
    ) -> list[dict]:
        workspace_uuid = require_workspace_uuid(context)
        if await self.get_knowledge_base(context, kb_uuid) is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        if isinstance(context, (RequestContext, ExecutionContext)):
            execution_context = self._execution_context(context)
            runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
            if runtime_kb is not None:
                await runtime_kb.reconcile_interrupted_ingestions(execution_context)
        file = persistence_rag.File
        query = sqlalchemy.select(file).where(file.workspace_uuid == workspace_uuid, file.kb_id == kb_uuid)
        if upload_id is not None:
            query = query.where(file.file_name == upload_id)
        if document_uuid is not None:
            query = query.where(file.uuid == document_uuid)
        if upload_id is not None or document_uuid is not None:
            # Two matches distinguish an ambiguous upload from a unique document.
            query = query.limit(2)
        result = await self.ap.persistence_mgr.execute_async(query)
        return [
            self.ap.persistence_mgr.serialize_model(file, row, masked_columns=['index_generation'])
            for row in result.all()
        ]

    async def rename_file(self, context: RequestContext, kb_uuid: str, file_id: str, file_name: str) -> dict:
        """Rename the knowledge file without changing its original, storage path, or index."""
        from ....api.authz import Permission, require_permission

        require_permission(context, Permission.RESOURCE_MANAGE)
        name = validate_document_name(file_name)

        file, kb = persistence_rag.File, persistence_rag.KnowledgeBase
        scope = (
            file.workspace_uuid == context.workspace_uuid,
            file.kb_id == kb_uuid,
            file.uuid == file_id,
            sqlalchemy.exists().where(
                kb.uuid == kb_uuid, kb.workspace_uuid == context.workspace_uuid, kb.deleting.is_(False)
            ),
        )
        async with self.ap.persistence_mgr.tenant_write_uow(context.workspace_uuid, operation='knowledge') as uow:
            row = (await uow.execute(sqlalchemy.select(file.file_name, file.extension).where(*scope))).first()
            if row is None:
                raise WorkspaceNotFoundError('Knowledge file not found')
            extension = row.extension or PurePosixPath(row.file_name or '').suffix.lstrip('.')
            if PurePosixPath(name).suffix.lstrip('.').lower() != extension.lower():
                raise ValueError('Keep the original file extension')
            result = await uow.execute(sqlalchemy.update(file).where(*scope).values(display_name=name))
            if result.rowcount != 1:
                raise WorkspaceNotFoundError('Knowledge file not found')
        return {'display_name': name}

    async def delete_file(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
        file_id: str,
    ) -> None:
        """删除文件"""
        execution_context = self._execution_context(context)
        runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if runtime_kb is None:
            raise WorkspaceNotFoundError('Knowledge base not found')

        await self._check_doc_capability(context, kb_uuid, 'document deletion')

        await runtime_kb.delete_file(execution_context, file_id)

        # Update the KB's updated_at timestamp
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.update(persistence_rag.KnowledgeBase)
            .values(updated_at=sqlalchemy.func.now())
            .where(persistence_rag.KnowledgeBase.workspace_uuid == execution_context.workspace_uuid)
            .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
        )

    async def delete_knowledge_base(
        self,
        context: RequestContext | ExecutionContext,
        kb_uuid: str,
    ) -> None:
        """删除知识库"""
        require_workspace_uuid(context)
        knowledge_base = await self.get_knowledge_base(context, kb_uuid)
        if knowledge_base is None:
            raise WorkspaceNotFoundError('Knowledge base not found')

        execution_context = self._execution_context(context)
        runtime_kb = await self.ap.rag_mgr.get_knowledge_base_by_uuid(execution_context, kb_uuid)
        if runtime_kb is not None:
            async with runtime_kb.ingestion_admission_lock:
                await self._delete_knowledge_base_records(context, kb_uuid)
        else:
            await self._delete_knowledge_base_records(context, kb_uuid)
        usage.inc(self.ap, context.workspace_uuid, 'kb.delete', engine=knowledge_base.get('knowledge_engine_plugin_id'))

    async def _raise_vector_conflict_or_missing(self, workspace_uuid: str, kb_uuid: str):
        row = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_rag.KnowledgeBase.uuid).where(
                persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid,
                persistence_rag.KnowledgeBase.uuid == kb_uuid,
            )
        )
        if row.first() is None:
            raise WorkspaceNotFoundError('Knowledge base not found')
        raise vector_index.VectorIndexConflict('Wait for the vector index operation to finish')

    async def _delete_knowledge_base_records(self, context: RequestContext | ExecutionContext, kb_uuid: str) -> None:
        workspace_uuid = require_workspace_uuid(context)
        # Serialize the durable deletion fence against admission from every Core.
        # Keep it after ambiguous failure/cancellation; explicit deletion retry is safe.
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            locked = await uow.execute(
                sqlalchemy.update(persistence_rag.KnowledgeBase)
                .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
                .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
                .where(persistence_rag.KnowledgeBase.vector_operation.is_(None))
                .values(uuid=persistence_rag.KnowledgeBase.uuid)
            )
            if locked.rowcount != 1:
                await self._raise_vector_conflict_or_missing(workspace_uuid, kb_uuid)
            files = (
                await self.ap.persistence_mgr.execute_async(
                    sqlalchemy.select(persistence_rag.File)
                    .where(persistence_rag.File.workspace_uuid == workspace_uuid)
                    .where(persistence_rag.File.kb_id == kb_uuid)
                )
            ).all()
            # Pending/processing tasks may still create upstream state after the
            # collection is dropped, so wait for them. Interrupted files are
            # different: their task is gone, only the remote outcome is unknown.
            # Deleting the whole knowledge base drops the engine collection and
            # every document in it, which settles that unknown outcome; late
            # Host vector writes are refused once ``deleting`` is set. Refusing
            # here left knowledge bases with interrupted files undeletable.
            if any(file.status in {'pending', 'processing'} for file in files):
                raise KnowledgeIngestionInProgressError(
                    'Knowledge base has active ingestion (pending or processing files); wait for it to '
                    'finish before deleting the knowledge base.'
                )
            await uow.execute(
                sqlalchemy.update(persistence_rag.KnowledgeBase)
                .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
                .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
                .values(deleting=True)
            )
        # Confirm upstream deletion before releasing recovery material or business pins.
        await self.ap.rag_mgr.delete_knowledge_base(context, kb_uuid)
        async with self.ap.persistence_mgr.tenant_uow(workspace_uuid) as uow:
            for file in files:
                if file.artifact_id:
                    await self.ap.artifact_service.release_business(
                        context,
                        file.artifact_id,
                        holder_type='knowledge_file',
                        holder_id=file.uuid,
                    )
            file_ids = [file.uuid for file in files]
            from langbot.pkg.rag.knowledge.document_images import release_images

            for offset in range(0, len(file_ids), 500):
                file_id_batch = file_ids[offset : offset + 500]
                await release_images(self.ap, context, file_id_batch)
                await uow.execute(
                    sqlalchemy.delete(persistence_rag.Chunk)
                    .where(persistence_rag.Chunk.workspace_uuid == workspace_uuid)
                    .where(persistence_rag.Chunk.file_id.in_(file_id_batch))
                )
                await uow.execute(
                    sqlalchemy.delete(persistence_rag.File)
                    .where(persistence_rag.File.workspace_uuid == workspace_uuid)
                    .where(persistence_rag.File.uuid.in_(file_id_batch))
                )
            await uow.execute(
                sqlalchemy.delete(persistence_rag.KnowledgeBase)
                .where(persistence_rag.KnowledgeBase.workspace_uuid == workspace_uuid)
                .where(persistence_rag.KnowledgeBase.uuid == kb_uuid)
            )

    # ================= Knowledge Engine Discovery =================

    async def list_knowledge_engines(self, context: TenantContext) -> list[dict]:
        """List engines; unavailable runtimes must not look like empty catalogs."""
        require_workspace_uuid(context)
        if not self.ap.plugin_connector.is_enable_plugin:
            return []
        await self.ap.plugin_connector.require_workspace_context(context)
        return await self.ap.plugin_connector.list_knowledge_engines()

    async def list_parsers(self, context: TenantContext, mime_type: str | None = None) -> list[dict]:
        """List parsers, optionally filtered by MIME type."""
        require_workspace_uuid(context)
        if not self.ap.plugin_connector.is_enable_plugin:
            return []
        await self.ap.plugin_connector.require_workspace_context(context)
        parsers = await self.ap.plugin_connector.list_parsers()
        return [p for p in parsers if mime_type in p.get('supported_mime_types', [])] if mime_type else parsers

    async def _require_knowledge_engine(self, context: TenantContext, plugin_id: str) -> None:
        engines = await self.list_knowledge_engines(context)
        if not any(engine.get('plugin_id') == plugin_id for engine in engines):
            raise WorkspaceNotFoundError('Knowledge engine not found')
        await self.ap.plugin_connector.require_workspace_context(context)

    async def get_engine_creation_schema(self, context: TenantContext, plugin_id: str) -> dict:
        """Get an existing engine's creation schema in this Workspace."""
        await self._require_knowledge_engine(context, plugin_id)
        return await self.ap.plugin_connector.get_rag_creation_schema(plugin_id)

    async def get_engine_retrieval_schema(self, context: TenantContext, plugin_id: str) -> dict:
        """Get an existing engine's retrieval schema in this Workspace."""
        await self._require_knowledge_engine(context, plugin_id)
        return await self.ap.plugin_connector.get_rag_retrieval_schema(plugin_id)
