from __future__ import annotations

import asyncio
import uuid
import json
import sqlalchemy
import typing
import copy

from ....core import app
from ....agent.runner.config_resolver import RunnerConfigResolver
from ....agent.runner.runtime_access import require_runtime_access
from ....agent.runner.errors import RunnerNotFoundError
from ....entity.persistence import pipeline as persistence_pipeline
from ....message_policy import schema as message_policy_schema
from ....pipeline.extension_preferences import (
    normalize_extension_preferences,
    validate_extension_preferences,
)
from ....workspace.errors import WorkspaceNotFoundError
from ....persistence.repositories.pipeline_routes import lock_pipeline_targets
from ...application.tool_grants import get_workspace_operations_catalog, validate_operation_preferences
from ...application.plugin_permissions import workspace_operation_grants
from ....agent.runner.platform_tools import default_pipeline_platform_tools, platform_tool_catalog
from .secrets import redact_secrets, restore_secret_placeholders
from .config_revision import ConfigConflict
from .tenant import TenantContext, require_workspace_uuid, scope_statement


default_stage_order = [
    'GroupRespondRuleCheckStage',  # 群响应规则检查
    'BanSessionCheckStage',  # 封禁会话检查
    'SpeechRecognitionStage',  # 语音识别（ASR）阶段
    'PreContentFilterStage',  # 内容过滤前置阶段
    'PreProcessor',  # 预处理器
    'RequireDailyMessageQuota',
    'RequireRateLimitOccupancy',  # 请求速率限制占用
    'MessageProcessor',  # 处理器
    'ReleaseRateLimitOccupancy',  # 释放速率限制占用
    'PostContentFilterStage',  # 内容过滤后置阶段
    'ResponseWrapper',  # 响应包装器
    'TextToSpeechStage',  # 文本转语音阶段
    'LongTextProcessStage',  # 长文本处理
    'SendResponseBackStage',  # 发送响应
]


class PipelineService:
    ap: app.Application

    # Columns that exist for schema migrations only.
    _INTERNAL_COLUMNS = ['message_policy_backup']

    def __init__(self, ap: app.Application) -> None:
        self.ap = ap

    @staticmethod
    def _get_default_values_from_schema(
        config_schema: list[dict[str, typing.Any]],
    ) -> dict[str, typing.Any]:
        return {item['name']: item['default'] for item in config_schema if item.get('name') and 'default' in item}

    @classmethod
    def new_chat_runner_defaults(
        cls,
        config_schema: list[dict[str, typing.Any]],
    ) -> dict[str, typing.Any]:
        """Runner values for a newly created Chat: schema defaults, thinking hidden.

        New Chats hide model thinking whatever the Runner schema declares; the
        Runner config is the only place this setting lives (LANG-877).
        """
        values = cls._get_default_values_from_schema(config_schema)
        if any(item.get('name') == 'remove-think' for item in config_schema):
            values['remove-think'] = True
        return values

    async def get_default_pipeline_config(
        self,
        context: TenantContext,
        runner_id: str | None = None,
    ) -> dict[str, typing.Any]:
        from ....utils import paths as path_utils

        template_path = path_utils.get_resource_path('templates/default-pipeline-config.json')

        def load_template(path):
            with open(path, 'r', encoding='utf-8') as f:
                return json.load(f)

        config = await asyncio.to_thread(load_template, template_path)

        registry = getattr(self.ap, 'runner_registry', None)
        if registry is None:
            return config
        if runner_id:
            try:
                selected = await registry.get(context, runner_id)
            except RunnerNotFoundError as exc:
                raise ValueError(f'Runner {runner_id} not found') from exc
        else:
            try:
                runners = await registry.list_runners(context, bound_plugins=None)
            except Exception as exc:
                self.ap.logger.warning(f'Failed to load Runner defaults for pipeline config: {exc}')
                return config
            if not runners:
                return config
            selected = next((r for r in runners if not r.id.startswith('runtime:')), None)
            if selected is None:
                return config
        ai_config = config.setdefault('ai', {})
        runner_config = ai_config.setdefault('runner', {})
        runner_config['id'] = selected.id
        runner_config.setdefault('expire-time', 0)
        ai_config['runner_config'] = {selected.id: self.new_chat_runner_defaults(selected.config_schema)}
        ai_config['runner_config'][selected.id] = await self.ap.llm_model_service.apply_default_model(
            context,
            selected.config_schema,
            ai_config['runner_config'][selected.id],
        )
        return config

    async def get_pipeline_metadata(self, context: TenantContext) -> list[dict]:
        require_workspace_uuid(context)
        import copy

        ai_metadata = copy.deepcopy(self.ap.pipeline_config_meta_ai)
        runner_stage = next(
            (stage for stage in ai_metadata.get('stages', []) if stage.get('name') == 'runner'),
            None,
        )
        if runner_stage:
            for config_item in runner_stage.get('config', []):
                if config_item.get('name') != 'id':
                    continue
                try:
                    runner_options, runner_stages = await self.ap.runner_registry.get_runner_metadata_for_pipeline(
                        context
                    )
                    config_item['options'] = runner_options
                    if 'default' not in config_item:
                        for option in runner_options:
                            if not option['name'].startswith('runtime:'):
                                config_item['default'] = option['name']
                                break
                    existing = {stage.get('name') for stage in ai_metadata.get('stages', [])}
                    ai_metadata.setdefault('stages', []).extend(
                        stage for stage in runner_stages if stage.get('name') not in existing
                    )
                except Exception as exc:
                    self.ap.logger.warning(f'Failed to load Runner pipeline metadata: {exc}')
        return [
            ai_metadata,
            self.ap.pipeline_config_meta_speech,
            self.ap.pipeline_config_meta_output,
        ]

    async def get_pipelines(
        self,
        context: TenantContext,
        sort_by: str = 'created_at',
        sort_order: str = 'DESC',
        *,
        include_secret: bool = False,
    ) -> list[dict]:
        query = scope_statement(
            sqlalchemy.select(persistence_pipeline.LegacyPipeline),
            persistence_pipeline.LegacyPipeline,
            context,
        )

        if sort_by == 'created_at':
            if sort_order == 'DESC':
                query = query.order_by(persistence_pipeline.LegacyPipeline.created_at.desc())
            else:
                query = query.order_by(persistence_pipeline.LegacyPipeline.created_at.asc())
        elif sort_by == 'updated_at':
            if sort_order == 'DESC':
                query = query.order_by(persistence_pipeline.LegacyPipeline.updated_at.desc())
            else:
                query = query.order_by(persistence_pipeline.LegacyPipeline.updated_at.asc())

        result = await self.ap.persistence_mgr.execute_async(query)
        pipelines = result.all()
        serialized = [
            self.ap.persistence_mgr.serialize_model(
                persistence_pipeline.LegacyPipeline, pipeline, self._INTERNAL_COLUMNS
            )
            for pipeline in pipelines
        ]
        return serialized if include_secret else [redact_secrets(pipeline) for pipeline in serialized]

    async def get_pipeline(
        self,
        context: TenantContext,
        pipeline_uuid: str,
        *,
        include_secret: bool = False,
    ) -> dict | None:
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(persistence_pipeline.LegacyPipeline).where(
                    persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid
                ),
                persistence_pipeline.LegacyPipeline,
                context,
            )
        )

        pipeline = result.first()

        if pipeline is None:
            return None

        serialized = self.ap.persistence_mgr.serialize_model(
            persistence_pipeline.LegacyPipeline, pipeline, self._INTERNAL_COLUMNS
        )
        return serialized if include_secret else redact_secrets(serialized)

    async def create_pipeline(
        self,
        context: TenantContext,
        pipeline_data: dict,
        default: bool = False,
        *,
        runner_id: str | None = None,
    ) -> str:
        workspace_uuid = require_workspace_uuid(context)
        if not isinstance(pipeline_data.get('name'), str) or not pipeline_data['name'].strip():
            raise ValueError('name is required and must be a non-empty string')
        if 'extensions_preferences' in pipeline_data:
            self._validate_extension_preferences(pipeline_data['extensions_preferences'])
        if 'config' in pipeline_data:
            RunnerConfigResolver.validate_pipeline_config(pipeline_data['config'])
        from .workspace_limits import ensure_processor_capacity

        await ensure_processor_capacity(self.ap, context, workspace_uuid, 'pipeline', self)

        pipeline_data = pipeline_data.copy()
        # The column is NOT NULL; a caller that omits the optional description
        # must not get a 500 from the database constraint.
        pipeline_data.setdefault('description', '')
        pipeline_data.pop('config_revision', None)
        pipeline_data.pop('extensions_revision', None)
        pipeline_data['uuid'] = str(uuid.uuid4())
        pipeline_data['workspace_uuid'] = workspace_uuid
        pipeline_data['for_version'] = self.ap.ver_mgr.get_current_version()
        pipeline_data['stages'] = default_stage_order.copy()
        pipeline_data['is_default'] = default

        if 'config' not in pipeline_data or pipeline_data['config'] == {}:
            pipeline_data['config'] = await self.get_default_pipeline_config(context, runner_id)
        else:
            pipeline_data['config'] = self._messaging_config(pipeline_data['config'])
        RunnerConfigResolver.validate_pipeline_config(pipeline_data['config'])

        await require_runtime_access(self.ap, context, RunnerConfigResolver.resolve_runner_id(pipeline_data['config']))

        # Ensure extensions_preferences is set with enable_all_plugins and enable_all_mcp_servers=True by default
        if 'extensions_preferences' not in pipeline_data:
            pipeline_data['extensions_preferences'] = {
                'enable_all_plugins': True,
                'enable_all_mcp_servers': True,
                'plugins': [],
                'mcp_servers': [],
                'mcp_resources': [],
                'mcp_resource_agent_read_enabled': True,
                'allowed_platform_tools': default_pipeline_platform_tools(),
            }
        else:
            prefs = pipeline_data['extensions_preferences']
            if isinstance(prefs, dict) and 'workspace_operations' in prefs:
                new_ops = prefs['workspace_operations']
                prefs['workspace_operations'] = validate_operation_preferences(
                    self.ap,
                    context,
                    [],
                    new_ops,
                    runner_id=RunnerConfigResolver.resolve_runner_id(pipeline_data['config']),
                )
            if isinstance(prefs, dict) and 'allowed_platform_tools' not in prefs:
                prefs['allowed_platform_tools'] = default_pipeline_platform_tools()

        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.insert(persistence_pipeline.LegacyPipeline).values(**pipeline_data)
        )

        pipeline = await self.get_pipeline(context, pipeline_data['uuid'], include_secret=True)

        await self.ap.pipeline_mgr.load_pipeline(context, pipeline)

        return pipeline_data['uuid']

    async def _new_chat_runner_values(self, context: TenantContext, runner_id: str) -> dict[str, typing.Any]:
        registry = getattr(self.ap, 'runner_registry', None)
        if registry is not None:
            try:
                descriptor = await registry.get(context, runner_id)
            except Exception as exc:
                self.ap.logger.warning(f'Failed to load Runner {runner_id} defaults: {exc}')
            else:
                return self.new_chat_runner_defaults(descriptor.config_schema)
        return {'remove-think': True}

    async def configure_local_agent(
        self,
        context: TenantContext,
        pipeline_uuid: str,
        model_uuid: str,
        system_prompt: str,
        knowledge_base_uuids: list[str],
    ) -> str:
        pipeline = await self.get_pipeline(context, pipeline_uuid, include_secret=True)
        if pipeline is None:
            raise WorkspaceNotFoundError('Pipeline not found')
        await self.ap.model_mgr.get_model_by_uuid(context, model_uuid)
        for kb_uuid in knowledge_base_uuids:
            if await self.ap.knowledge_service.get_knowledge_base(context, kb_uuid) is None:
                raise WorkspaceNotFoundError('Knowledge base not found')

        runner_id = 'plugin:langbot-team/LocalAgent/default'

        def section(parent, key):
            value = parent.get(key)
            return value if isinstance(value, dict) else {}

        ai = copy.deepcopy(section(pipeline['config'], 'ai'))
        runner = section(ai, 'runner')
        configs = section(ai, 'runner_config')
        if isinstance(configs.get(runner_id), dict):
            local = configs[runner_id]
        else:
            # A Chat created before LocalAgent was installed has no LocalAgent
            # values yet: start from the same defaults a new Chat gets.
            local = await self._new_chat_runner_values(context, runner_id)
        model = section(local, 'model')
        local['model'] = {
            'primary': model_uuid,
            'fallbacks': model.get('fallbacks') if isinstance(model.get('fallbacks'), list) else [],
            'reasoning': section(model, 'reasoning'),
        }
        local['prompt'] = [{'role': 'system', 'content': system_prompt}]
        local['knowledge-bases'] = knowledge_base_uuids
        ai['runner'] = {**runner, 'id': runner_id, 'expire-time': runner.get('expire-time', 0)}
        ai['runner_config'] = {**configs, runner_id: local}
        ai.pop('local-agent', None)
        update = {'config': {'ai': ai}}
        prefs = pipeline.get('extensions_preferences')
        if isinstance(prefs, dict) and prefs.get('enable_all_plugins') is False:
            plugins = prefs.get('plugins') if isinstance(prefs.get('plugins'), list) else []
            if not any(
                isinstance(p, dict) and p.get('author') == 'langbot-team' and p.get('name') == 'LocalAgent'
                for p in plugins
            ):
                update['extensions_preferences'] = {
                    **prefs,
                    'plugins': [*plugins, {'author': 'langbot-team', 'name': 'LocalAgent'}],
                }
        await self.update_pipeline(context, pipeline_uuid, update)
        return pipeline_uuid

    async def update_pipeline(
        self, context: TenantContext, pipeline_uuid: str, pipeline_data: dict, *, expected_revision: str | None = None
    ) -> str | None:
        workspace_uuid = require_workspace_uuid(context)
        pipeline_data = pipeline_data.copy()
        for protected_field in (
            'config_revision',
            'extensions_revision',
            'uuid',
            'workspace_uuid',
            'for_version',
            'stages',
            'is_default',
        ):
            pipeline_data.pop(protected_field, None)

        current_pipeline = await self.get_pipeline(context, pipeline_uuid, include_secret=True)
        if current_pipeline is None:
            raise WorkspaceNotFoundError('Pipeline not found')
        if expected_revision is not None and current_pipeline.get('config_revision') != expected_revision:
            raise ConfigConflict
        if 'config' in pipeline_data:
            config = pipeline_data['config']
            if not isinstance(config, dict):
                raise ValueError('config must be an object')
            for section, value in config.items():
                if not isinstance(value, dict):
                    raise ValueError(f'config.{section} must be an object')
            current_config = current_pipeline.get('config', {})
            pipeline_data['config'] = self._messaging_config({**(current_config or {}), **config})
            old_ai = current_config.get('ai', {}) if isinstance(current_config, dict) else {}
            old_runner = old_ai.get('runner') if isinstance(old_ai, dict) else None
            legacy_binding = (
                isinstance(old_runner, str)
                and bool(old_runner)
                or isinstance(old_runner, dict)
                and bool(old_runner.get('runner'))
                and not old_runner.get('id')
            )
            new_config = pipeline_data['config']
            new_ai = new_config.get('ai', {}) if isinstance(new_config, dict) else {}
            new_runner = new_ai.get('runner') if isinstance(new_ai, dict) else None
            if legacy_binding and isinstance(new_runner, dict) and new_runner.get('id'):
                raise ValueError('manual_migration_required')
            pipeline_data['config'] = restore_secret_placeholders(
                pipeline_data['config'],
                current_config if current_config is not None else {},
            )
            RunnerConfigResolver.validate_pipeline_config(pipeline_data['config'])
        old_config = current_pipeline.get('config', {})
        previous_runner_id = RunnerConfigResolver.resolve_runner_id(old_config)
        runner_id = RunnerConfigResolver.resolve_runner_id(pipeline_data.get('config', old_config))
        await require_runtime_access(self.ap, context, previous_runner_id)
        if runner_id != previous_runner_id:
            await require_runtime_access(self.ap, context, runner_id)
        switching_runtime = runner_id and runner_id.startswith('runtime:') and runner_id != previous_runner_id
        if 'extensions_preferences' in pipeline_data or switching_runtime:
            old_prefs = current_pipeline.get('extensions_preferences', {})
            old_ops = old_prefs.get('workspace_operations', []) if isinstance(old_prefs, dict) else []
            new_prefs = pipeline_data.get('extensions_preferences', {})
            if isinstance(new_prefs, dict):
                if 'workspace_operations' in new_prefs or switching_runtime:
                    new_prefs['workspace_operations'] = validate_operation_preferences(
                        self.ap,
                        context,
                        old_ops,
                        new_prefs.get('workspace_operations', old_ops),
                        runner_id=runner_id,
                        previous_runner_id=previous_runner_id,
                    )
                else:
                    new_prefs['workspace_operations'] = old_ops
            if 'extensions_preferences' in pipeline_data:
                self._validate_extension_preferences(new_prefs)

        candidate_data = copy.deepcopy(current_pipeline)
        candidate_data.update(copy.deepcopy(pipeline_data))
        try:
            candidate = await self.ap.pipeline_mgr.prepare_pipeline(context, candidate_data)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError('Invalid pipeline configuration: runtime initialization failed') from exc

        revision = uuid.uuid4().hex
        if 'extensions_preferences' in pipeline_data:
            pipeline_data['extensions_revision'] = uuid.uuid4().hex
        # The runtime includes both settings and bindings. Either editor can
        # commit while stages initialize, even for a rename without a client revision.
        statement = sqlalchemy.update(persistence_pipeline.LegacyPipeline).where(
            persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid,
            persistence_pipeline.LegacyPipeline.config_revision == current_pipeline.get('config_revision'),
            persistence_pipeline.LegacyPipeline.extensions_revision == current_pipeline.get('extensions_revision'),
        )
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                statement.values(**pipeline_data, config_revision=revision),
                persistence_pipeline.LegacyPipeline,
                workspace_uuid,
            )
        )
        if getattr(result, 'rowcount', None) == 0:
            if expected_revision is not None or await self.get_pipeline(context, pipeline_uuid) is not None:
                raise ConfigConflict
            raise WorkspaceNotFoundError('Pipeline not found')

        self.ap.pipeline_mgr.publish_pipeline(candidate)

        # update all conversation that use this pipeline
        for session in self.ap.sess_mgr.session_list:
            if (
                session.using_conversation is not None
                and session.using_conversation.pipeline_uuid == pipeline_uuid
                and getattr(session, 'workspace_uuid', workspace_uuid) == workspace_uuid
            ):
                session.using_conversation = None
        return revision if expected_revision is not None else None

    async def delete_pipeline(self, context: TenantContext, pipeline_uuid: str) -> None:
        workspace = require_workspace_uuid(context)
        async with lock_pipeline_targets(self.ap.persistence_mgr, workspace, {pipeline_uuid}, deleting=True):
            await self.ap.bot_service.require_processor_unbound(context, pipeline_uuid)
            result = await self.ap.persistence_mgr.execute_async(
                scope_statement(
                    sqlalchemy.delete(persistence_pipeline.LegacyPipeline).where(
                        persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid
                    ),
                    persistence_pipeline.LegacyPipeline,
                    context,
                )
            )
            if getattr(result, 'rowcount', None) == 0:
                raise WorkspaceNotFoundError('Pipeline not found')
        await self.ap.pipeline_mgr.remove_pipeline(context, pipeline_uuid)
        publication = getattr(self.ap, 'artifact_publication_service', None)
        if publication is not None:
            await publication.remove_producer(context, 'pipeline', pipeline_uuid)

    async def copy_pipeline(self, context: TenantContext, pipeline_uuid: str) -> str:
        return (await self.copy_pipeline_result(context, pipeline_uuid))['uuid']

    async def copy_pipeline_result(self, context: TenantContext, pipeline_uuid: str) -> dict:
        """Copy a pipeline with all its configurations"""
        workspace_uuid = require_workspace_uuid(context)
        from .workspace_limits import ensure_processor_capacity

        await ensure_processor_capacity(self.ap, context, workspace_uuid, 'pipeline', self)

        # Get the original pipeline
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(persistence_pipeline.LegacyPipeline).where(
                    persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid
                ),
                persistence_pipeline.LegacyPipeline,
                workspace_uuid,
            )
        )

        original_pipeline = result.first()
        if original_pipeline is None:
            raise WorkspaceNotFoundError(f'Pipeline {pipeline_uuid} not found')

        await require_runtime_access(self.ap, context, RunnerConfigResolver.resolve_runner_id(original_pipeline.config))
        # Create new pipeline data
        new_uuid = str(uuid.uuid4())
        new_prefs = normalize_extension_preferences(original_pipeline.extensions_preferences)
        original_ops = new_prefs.get('workspace_operations', [])
        new_prefs['workspace_operations'] = validate_operation_preferences(
            self.ap,
            context,
            [],
            original_ops,
            runner_id=RunnerConfigResolver.resolve_runner_id(original_pipeline.config),
        )
        new_pipeline_data = {
            'uuid': new_uuid,
            'workspace_uuid': workspace_uuid,
            'name': f'{original_pipeline.name} (Copy)',
            'description': original_pipeline.description,
            'for_version': self.ap.ver_mgr.get_current_version(),
            'stages': original_pipeline.stages.copy() if original_pipeline.stages else default_stage_order.copy(),
            'config': self._messaging_config(original_pipeline.config),
            'is_default': False,
            'extensions_preferences': new_prefs,
        }

        # Insert the new pipeline
        await self.ap.persistence_mgr.execute_async(
            sqlalchemy.insert(persistence_pipeline.LegacyPipeline).values(**new_pipeline_data)
        )

        # Load the new pipeline
        pipeline = await self.get_pipeline(context, new_uuid, include_secret=True)
        await self.ap.pipeline_mgr.load_pipeline(context, pipeline)

        return {'uuid': new_uuid, 'ignored_keys': message_policy_schema.ignored_config_keys(original_pipeline.config)}

    async def get_pipeline_extensions(self, context: TenantContext, pipeline_uuid: str) -> dict:
        pipeline = await self.get_pipeline(context, pipeline_uuid)
        if pipeline is None:
            raise WorkspaceNotFoundError('Pipeline not found')
        connector = self.ap.plugin_connector
        if getattr(connector, 'runtime_online', True) is False:
            await connector.validate_workspace_context(context)
            plugins = []
        else:
            if connector.is_enable_plugin:
                await connector.require_workspace_context(context)
            plugins = await connector.list_plugins(component_kinds=['Command', 'EventListener', 'Tool'])
        catalog = get_workspace_operations_catalog(self.ap, context)
        runner = RunnerConfigResolver.resolve_runner_id(pipeline.get('config', {})) or ''
        # A direct Runtime receives processor grants without an installation.
        if not runner.startswith('runtime:'):
            grants = await workspace_operation_grants(self.ap, context)
            plugin_id = runner.removeprefix('plugin:').rsplit('/', 1)[0]
            for operation in catalog['workspace_operations']:
                operation['grantable'] = operation['id'] in grants.get(plugin_id, [])
        prefs = normalize_extension_preferences(pipeline.get('extensions_preferences'))
        try:
            skills = await self.ap.skill_service.list_skills(context)
        except Exception as exc:
            self.ap.logger.warning('Unable to list skills for pipeline extensions: %s', exc)
            skills = []
        return {
            'revision': pipeline.get('extensions_revision'),
            'enable_all_plugins': prefs.get('enable_all_plugins', True),
            'enable_all_mcp_servers': prefs.get('enable_all_mcp_servers', True),
            'enable_all_skills': prefs.get('enable_all_skills', True),
            'bound_plugins': prefs.get('plugins', []),
            'available_plugins': redact_secrets(plugins),
            'bound_mcp_servers': prefs.get('mcp_servers', []),
            'available_mcp_servers': await self.ap.mcp_service.get_mcp_servers(context, contain_runtime_info=True),
            'bound_mcp_resources': prefs.get('mcp_resources', []),
            'mcp_resource_agent_read_enabled': prefs.get('mcp_resource_agent_read_enabled', True),
            'bound_skills': prefs.get('skills', []),
            'available_skills': skills,
            'workspace_operations': prefs.get('workspace_operations', []),
            'available_workspace_operations': catalog['workspace_operations'],
            'available_platform_tools': platform_tool_catalog(),
            'allowed_platform_tools': prefs.get('allowed_platform_tools', []),
            'allow_reminders': prefs.get('allow_reminders', True) is not False,
            'domains': catalog['domains'],
        }

    async def update_pipeline_extensions(
        self,
        context: TenantContext,
        pipeline_uuid: str,
        bound_plugins: list[dict],
        bound_mcp_servers: list[str] = None,
        enable_all_plugins: bool = True,
        enable_all_mcp_servers: bool = True,
        bound_skills: list[str] = None,
        enable_all_skills: bool = True,
        bound_mcp_resources: list[dict] = None,
        mcp_resource_agent_read_enabled: bool | None = None,
        workspace_operations: list[str] | None = None,
        allowed_platform_tools: list[str] | None = None,
        allow_reminders: bool | None = None,
        *,
        expected_revision: str | None = None,
    ) -> str | None:
        """Update the bound plugins and MCP servers for a pipeline"""
        workspace_uuid = require_workspace_uuid(context)
        if allowed_platform_tools is not None:
            from ....agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

            if not isinstance(allowed_platform_tools, list) or any(
                not isinstance(name, str) or name not in PLATFORM_TOOLS_BY_NAME for name in allowed_platform_tools
            ):
                raise ValueError('Invalid Bot tool selection')
        extension_updates: dict[str, typing.Any] = {
            'enable_all_plugins': enable_all_plugins,
            'enable_all_mcp_servers': enable_all_mcp_servers,
            'enable_all_skills': enable_all_skills,
            'plugins': bound_plugins,
        }
        if bound_mcp_servers is not None:
            extension_updates['mcp_servers'] = bound_mcp_servers
        if bound_skills is not None:
            extension_updates['skills'] = bound_skills
        if bound_mcp_resources is not None:
            extension_updates['mcp_resources'] = bound_mcp_resources
        if mcp_resource_agent_read_enabled is not None:
            extension_updates['mcp_resource_agent_read_enabled'] = mcp_resource_agent_read_enabled
        self._validate_extension_preferences(
            extension_updates,
            context='Pipeline extension',
            field_aliases={
                'plugins': 'bound_plugins',
                'mcp_servers': 'bound_mcp_servers',
                'skills': 'bound_skills',
                'mcp_resources': 'bound_mcp_resources',
            },
        )
        # Get current pipeline
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(persistence_pipeline.LegacyPipeline).where(
                    persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid
                ),
                persistence_pipeline.LegacyPipeline,
                workspace_uuid,
            )
        )

        pipeline = result.first()
        if pipeline is None:
            raise WorkspaceNotFoundError(f'Pipeline {pipeline_uuid} not found')

        if expected_revision is not None and pipeline.extensions_revision != expected_revision:
            raise ConfigConflict
        await require_runtime_access(self.ap, context, RunnerConfigResolver.resolve_runner_id(pipeline.config))
        # Update extensions_preferences
        extensions_preferences = normalize_extension_preferences(pipeline.extensions_preferences)
        extensions_preferences['enable_all_plugins'] = enable_all_plugins
        extensions_preferences['enable_all_mcp_servers'] = enable_all_mcp_servers
        extensions_preferences['enable_all_skills'] = enable_all_skills
        extensions_preferences['plugins'] = bound_plugins
        if mcp_resource_agent_read_enabled is not None:
            extensions_preferences['mcp_resource_agent_read_enabled'] = mcp_resource_agent_read_enabled
        if bound_mcp_servers is not None:
            extensions_preferences['mcp_servers'] = bound_mcp_servers
        if bound_skills is not None:
            extensions_preferences['skills'] = bound_skills
        if bound_mcp_resources is not None:
            extensions_preferences['mcp_resources'] = bound_mcp_resources

        old_ops = extensions_preferences.get('workspace_operations', [])
        if allowed_platform_tools is not None:
            extensions_preferences['allowed_platform_tools'] = sorted(set(allowed_platform_tools))
        if allow_reminders is not None:
            extensions_preferences['allow_reminders'] = allow_reminders is True
        if workspace_operations is not None:
            runner_id = RunnerConfigResolver.resolve_runner_id(getattr(pipeline, 'config', {}))
            extensions_preferences['workspace_operations'] = validate_operation_preferences(
                self.ap, context, old_ops, workspace_operations, runner_id=runner_id, previous_runner_id=runner_id
            )
        else:
            extensions_preferences['workspace_operations'] = old_ops

        revision = uuid.uuid4().hex
        statement = sqlalchemy.update(persistence_pipeline.LegacyPipeline).where(
            persistence_pipeline.LegacyPipeline.uuid == pipeline_uuid
        )
        if expected_revision is not None:
            statement = statement.where(persistence_pipeline.LegacyPipeline.extensions_revision == expected_revision)
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                statement.values(extensions_preferences=extensions_preferences, extensions_revision=revision),
                persistence_pipeline.LegacyPipeline,
                workspace_uuid,
            )
        )

        if expected_revision is not None and result.rowcount != 1:
            raise ConfigConflict
        # Reload pipeline to apply changes
        await self.ap.pipeline_mgr.remove_pipeline(context, pipeline_uuid)
        pipeline = await self.get_pipeline(context, pipeline_uuid, include_secret=True)
        await self.ap.pipeline_mgr.load_pipeline(context, pipeline)
        return revision if expected_revision is not None else None

    @staticmethod
    def _messaging_config(config: typing.Any) -> typing.Any:
        """Drop the settings that moved to the bot message policy.

        Clients and exports that predate the message policy still submit
        ``trigger`` / ``safety`` and the general ``output`` settings. They are
        accepted and ignored here; a bot's policy is edited on the bot.
        """
        if not isinstance(config, dict):
            return config
        return message_policy_schema.split_legacy_config(config)[0]

    @staticmethod
    def _validate_extension_preferences(
        value: typing.Any,
        *,
        context: str = 'Pipeline extensions_preferences',
        field_aliases: typing.Mapping[str, str] | None = None,
    ) -> dict[str, typing.Any]:
        validated = validate_extension_preferences(
            value,
            context=context,
            field_aliases=field_aliases,
        )
        RunnerConfigResolver.validate_mcp_resource_attachments(
            validated.get('mcp_resources'),
            context=context,
            field_name='mcp_resources',
        )
        return validated
