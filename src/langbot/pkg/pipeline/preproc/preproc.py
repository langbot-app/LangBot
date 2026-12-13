from __future__ import annotations

import datetime
import typing

from .. import stage, entities
from langbot_plugin.api.entities.builtin.provider import message as provider_message
import langbot_plugin.api.entities.events as events
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
import langbot_plugin.api.entities.builtin.platform.events as platform_events
from ...pipeline.pool import get_query_execution_context

from ...agent.runner.descriptor import RunnerDescriptor, is_local_agent
from ...agent.runner.config_resolver import KNOWLEDGE_MODE, RunnerConfigResolver
from ...agent.runner import config_schema, input_media
from ...agent.runner.resource_policy import ResourcePolicyProjector
from ...provider.tools.toolmgr import ToolManager
from ..extension_preferences import normalize_extension_preferences
from .prompt_context import PREPROCESSED_SYSTEM_CONTEXT, added_system_context, system_messages


DEFAULT_PROMPT_CONFIG = [
    {'role': 'system', 'content': 'You are a helpful assistant.'},
]


@stage.stage_class('PreProcessor')
class PreProcessor(stage.PipelineStage):
    """Request pre-processing stage

    Check out session, prompt, context, model, and content functions.

    Rewrite:
        - session
        - prompt
        - messages
        - user_message
        - use_model
        - use_funcs
    """

    async def _get_runner_descriptor(
        self,
        query: pipeline_query.Query,
        runner_id: str | None,
        bound_plugins: list[str] | None,
    ) -> RunnerDescriptor | None:
        if not runner_id:
            return None

        registry = getattr(self.ap, 'runner_registry', None)
        if registry is None:
            return None

        try:
            return await registry.get(
                get_query_execution_context(query),
                runner_id,
                bound_plugins,
            )
        except Exception as e:
            self.ap.logger.debug(f'Unable to load Runner descriptor for {runner_id}: {e}')
            return None

    async def _resolve_llm_model(
        self,
        query: pipeline_query.Query,
        primary_uuid: str,
    ) -> typing.Any | None:
        if primary_uuid in config_schema.NONE_SENTINELS:
            return None
        try:
            return await self.ap.model_mgr.get_model_by_uuid(get_query_execution_context(query), primary_uuid)
        except ValueError:
            self.ap.logger.warning(f'LLM model {primary_uuid} not found or not configured')
            return None

    async def _resolve_fallback_models(self, query: pipeline_query.Query, fallback_uuids: list[str]) -> list[str]:
        valid_fallbacks = []
        for fallback_uuid in fallback_uuids:
            if fallback_uuid in config_schema.NONE_SENTINELS:
                continue
            try:
                await self.ap.model_mgr.get_model_by_uuid(get_query_execution_context(query), fallback_uuid)
                valid_fallbacks.append(fallback_uuid)
            except ValueError:
                self.ap.logger.warning(f'Fallback model {fallback_uuid} not found, skipping')
        return valid_fallbacks

    async def _resolve_host_tools(
        self,
        query: pipeline_query.Query,
        runner_config: dict[str, typing.Any],
        bound_plugins: list[str] | None,
        bound_mcp_servers: list[str] | None,
        include_mcp_resource_tools: bool,
    ) -> list[typing.Any]:
        catalog = await self.ap.tool_mgr.get_resolved_tool_catalog(
            get_query_execution_context(query),
            bound_plugins,
            bound_mcp_servers,
            include_skill_authoring=True,
            include_mcp_resource_tools=include_mcp_resource_tools,
        )
        policy = ResourcePolicyProjector.from_runner_config(
            runner_config,
            resolved_tool_names=ResourcePolicyProjector.extract_tool_names(catalog),
            allowed_workspace_operations=(query.variables or {}).get('_pipeline_workspace_operations')
            if isinstance(getattr(query, 'variables', None), dict)
            else None,
        )
        catalog = ResourcePolicyProjector.filter_tools(catalog, policy)
        if KNOWLEDGE_MODE in runner_config:
            from ...agent.runner.knowledge_tools import is_agentic_rag

            catalog = [tool for tool in catalog if not is_agentic_rag(tool)]
        ToolManager.bind_query_tool_sources(query, catalog)
        try:
            from ...telemetry import resources as telemetry_resources

            telemetry_resources.note_pipeline(tools=catalog, tools_all=policy.allow_all_tools)
        except Exception:
            pass
        return ToolManager.tools_from_catalog(catalog)

    def _runner_accepts_multimodal_input(self, descriptor: RunnerDescriptor | None) -> bool:
        if descriptor is None:
            return True
        return descriptor.capabilities.multimodal_input

    def _model_supports_vision(self, llm_model: typing.Any | None) -> bool:
        if not llm_model:
            return False
        abilities = getattr(getattr(llm_model, 'model_entity', None), 'abilities', [])
        return 'vision' in (abilities or [])

    def _should_keep_image_inputs(
        self,
        descriptor: RunnerDescriptor | None,
        uses_host_models: bool,
        llm_model: typing.Any | None,
    ) -> bool:
        if not self._runner_accepts_multimodal_input(descriptor):
            return False
        if uses_host_models:
            return self._model_supports_vision(llm_model)
        return True

    def _strip_images_from_history(self, query: pipeline_query.Query) -> None:
        for msg in query.messages:
            if isinstance(msg.content, list):
                msg.content = [elem for elem in msg.content if elem.type != 'image_url']

    def _has_declared_db_engine(self) -> bool:
        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        if persistence_mgr is None:
            return False
        if 'get_db_engine' in getattr(persistence_mgr, '__dict__', {}):
            return True
        return hasattr(type(persistence_mgr), 'get_db_engine')

    async def _reset_expired_runner_context(self, query: pipeline_query.Query, session: typing.Any) -> None:
        """Drop conversation-scoped Runner state after idle expiry.

        Matches plugin ``CREATE_NEW_CONVERSATION``: reset inside the caller's
        tenant unit of work, using the conversation id the Runner will read.
        ``reset_conversation`` also clears the session command-model override.
        """
        from ...agent.runner.context_reset import get_reset_generation, reset_conversation
        from ...agent.runner.query_entry_adapter import QueryEntryAdapter
        from ...persistence.session_summary_contract import conversation_scope

        if not self._has_declared_db_engine():
            return

        # Expiry runs before process() assigns query.session. reset_conversation
        # writes using_conversation and _command_model_uuid there, so attach the
        # cached session that already holds the pipeline lock. conversation.uuid
        # was cleared first, so the adapter uses the stable scope id.
        if getattr(query, 'session', None) is None:
            query.session = session

        conversation_id = QueryEntryAdapter._build_conversation_context(query).conversation_id
        if not conversation_id:
            return

        execution_context = get_query_execution_context(query)
        await reset_conversation(self.ap, query, conversation_id)
        # Keep the locked cache session aligned when query.session is a copy.
        session.using_conversation = None
        session._command_model_uuid = None

        # get_session drops a cached session when this marker no longer matches
        # the generation stored for session key[-1] (conversation_scope). That
        # would replace the session that already holds the pipeline lock.
        # Sync only when the id we just reset is that key.
        session_key = getattr(session, '_langbot_session_key', None)
        cached_conversation_id = session_key[-1] if session_key else conversation_scope(query)
        if conversation_id != cached_conversation_id:
            return
        generation = await get_reset_generation(
            self.ap.persistence_mgr.get_db_engine(),
            execution_context.workspace_uuid,
            query.bot_uuid,
            conversation_id,
        )
        object.__setattr__(session, '_context_generation', generation)

    async def _load_runner_history_messages(
        self,
        runner_id: str | None,
        conversation_uuid: str | None,
        bot_id: str | None = None,
        workspace_id: str | None = None,
        thread_id: str | None = None,
    ) -> list[provider_message.Message] | None:
        if not runner_id or not conversation_uuid or not self._has_declared_db_engine():
            return None

        try:
            from ...agent.runner.transcript_store import TranscriptStore

            store = TranscriptStore(self.ap.persistence_mgr.get_db_engine())
            messages = await store.get_legacy_provider_messages(
                str(conversation_uuid),
                bot_id=bot_id,
                workspace_id=workspace_id,
                thread_id=thread_id,
                strict_thread=True,
            )
        except Exception as e:
            self.ap.logger.warning(f'Unable to load Transcript history view for conversation {conversation_uuid}: {e}')
            return None

        return messages or None

    async def _resolve_history_messages(
        self,
        runner_id: str | None,
        conversation: typing.Any,
        bot_id: str | None = None,
        workspace_id: str | None = None,
    ) -> list[provider_message.Message]:
        transcript_messages = await self._load_runner_history_messages(
            runner_id,
            getattr(conversation, 'uuid', None),
            bot_id=bot_id,
            workspace_id=workspace_id,
            thread_id=getattr(conversation, 'thread_id', None),
        )
        if transcript_messages is not None:
            return transcript_messages
        return conversation.messages.copy()

    async def process(
        self,
        query: pipeline_query.Query,
        stage_inst_name: str,
    ) -> entities.StageProcessResult:
        """Process"""
        # Resolve runner ID from the current ai.runner.id shape.
        runner_id = RunnerConfigResolver.resolve_runner_id(query.pipeline_config)

        # Get runner config from ai.runner_config[runner_id].
        runner_config = (
            RunnerConfigResolver.resolve_runner_config(query.pipeline_config, runner_id) if runner_id else {}
        )
        query.variables = query.variables or {}
        bound_plugins = query.variables.get('_pipeline_bound_plugins', None)
        bound_mcp_servers = query.variables.get('_pipeline_bound_mcp_servers', None)
        include_mcp_resource_tools = query.variables.get('_pipeline_mcp_resource_agent_read_enabled', True) is True
        descriptor = await self._get_runner_descriptor(query, runner_id, bound_plugins)

        session = await self.ap.sess_mgr.get_session(query)

        uses_host_models = config_schema.uses_host_models(descriptor)
        uses_host_tools = config_schema.uses_host_tools(descriptor)
        llm_model = None
        if uses_host_models:
            primary_uuid, fallback_uuids = config_schema.extract_model_selection(descriptor, runner_config)
            override = getattr(session, '_command_model_uuid', None)
            if override and is_local_agent(descriptor):
                primary_uuid = override
                ai = query.pipeline_config['ai']
                runner_config = {**runner_config, 'model': {'primary': override, 'fallbacks': fallback_uuids}}
                query.pipeline_config = {
                    **query.pipeline_config,
                    'ai': {**ai, 'runner_config': {**ai.get('runner_config', {}), runner_id: runner_config}},
                }
            llm_model = await self._resolve_llm_model(query, primary_uuid)
            valid_fallbacks = await self._resolve_fallback_models(query, fallback_uuids)
            if valid_fallbacks:
                query.variables['_fallback_model_uuids'] = valid_fallbacks

        prompt_config = config_schema.extract_prompt_config(descriptor, runner_config, DEFAULT_PROMPT_CONFIG)

        conversation = await self.ap.sess_mgr.get_conversation(
            query,
            session,
            prompt_config,
            query.pipeline_uuid,
            query.bot_uuid,
        )

        # Expire externally managed conversation ids after the conversation has
        # been idle for longer than the configured conversation expire time.
        # The idle window is measured from the last preprocess/update time, not
        # from the conversation creation time.
        conversation_expire_time = RunnerConfigResolver.get_expire_time(query.pipeline_config)
        now = datetime.datetime.now()
        if conversation_expire_time is not None and conversation_expire_time > 0:
            last_update_time = getattr(conversation, 'update_time', None) or getattr(conversation, 'create_time', None)
            if last_update_time is not None:
                conversation_idle_time = now.timestamp() - last_update_time.timestamp()
                if conversation_idle_time > conversation_expire_time:
                    self.ap.logger.info(
                        f'Conversation({query.query_id}) is expired (idle: {conversation_idle_time}s), create new conversation'
                    )
                    # Conversation.uuid is not the Runner state key. Clear it for
                    # legacy readers, then reset the id QueryEntryAdapter actually
                    # uses (the stable session id when uuid is empty).
                    conversation.uuid = None
                    await self._reset_expired_runner_context(query, session)
                    session.using_conversation = None

        # Treat every preprocess pass as a conversation activity update. This
        # makes future expiry checks use the latest incoming message/preprocess
        # time instead of the first message/creation time.
        conversation.update_time = now

        # Attach resolved session state to the query.
        # Keep per-request identity separate from cached conversation state.
        query.session = session.model_copy(update={'sender_id': query.sender_id, 'bot_uuid': query.bot_uuid})
        query.session.inherit_execution_scope(get_query_execution_context(query))
        query.prompt = conversation.prompt.copy(deep=True)
        query.messages = await self._resolve_history_messages(
            runner_id,
            conversation,
            bot_id=query.bot_uuid,
            workspace_id=query.workspace_uuid,
        )

        if uses_host_models:
            query.use_funcs = []
            if llm_model:
                query.use_llm_model_uuid = llm_model.model_entity.uuid

                if uses_host_tools and 'func_call' in (llm_model.model_entity.abilities or []):
                    query.use_funcs = await self._resolve_host_tools(
                        query,
                        runner_config,
                        bound_plugins,
                        bound_mcp_servers,
                        include_mcp_resource_tools,
                    )

                    self.ap.logger.debug(f'Bound plugins: {bound_plugins}')
                    self.ap.logger.debug(f'Bound MCP servers: {bound_mcp_servers}')
                    self.ap.logger.debug(f'Use funcs: {query.use_funcs}')

            # If primary model doesn't support func_call but fallback models exist,
            # load tools anyway since fallback models may support them
            if uses_host_tools and not query.use_funcs and query.variables.get('_fallback_model_uuids'):
                query.use_funcs = await self._resolve_host_tools(
                    query,
                    runner_config,
                    bound_plugins,
                    bound_mcp_servers,
                    include_mcp_resource_tools,
                )
        elif uses_host_tools:
            query.use_funcs = await self._resolve_host_tools(
                query,
                runner_config,
                bound_plugins,
                bound_mcp_servers,
                include_mcp_resource_tools,
            )

            self.ap.logger.debug(f'Bound plugins: {bound_plugins}')
            self.ap.logger.debug(f'Bound MCP servers: {bound_mcp_servers}')
            self.ap.logger.debug(f'Use funcs: {query.use_funcs}')

        sender_name = ''

        if isinstance(query.message_event, platform_events.GroupMessage):
            sender_name = query.message_event.sender.member_name
        elif isinstance(query.message_event, platform_events.FriendMessage):
            sender_name = query.message_event.sender.nickname

        variables = {
            'launcher_type': query.session.launcher_type.value,
            'launcher_id': query.session.launcher_id,
            'sender_id': query.sender_id,
            'session_id': f'{query.session.launcher_type.value}_{query.session.launcher_id}',
            'conversation_id': conversation.uuid,
            'msg_create_time': (
                int(query.message_event.time) if query.message_event.time else int(datetime.datetime.now().timestamp())
            ),
            'group_name': query.message_event.group.name
            if isinstance(query.message_event, platform_events.GroupMessage)
            else '',
            'sender_name': sender_name,
        }
        query.variables.update(variables)

        keep_image_inputs = self._should_keep_image_inputs(descriptor, uses_host_models, llm_model)
        if not keep_image_inputs:
            self._strip_images_from_history(query)

        quote_msg = query.pipeline_config['trigger'].get('misc', {}).get('combine-quote-message', False)
        rendered = input_media.render_input(
            query.message_chain,
            include_quotes=bool(quote_msg),
        )
        # Runner attachments and Box imports address exactly the media rendered here.
        input_media.remember_media(query, rendered.media)
        content_list = rendered.contents
        plain_text = rendered.plain_text

        query.variables['user_message_text'] = plain_text

        query.user_message = provider_message.Message(role='user', content=content_list)

        # Extract configured KB UUIDs into query variables so PromptPreProcessing
        # plugins can still adjust the authorized retrieval set before run_runner.
        configured_kb_uuids = config_schema.extract_knowledge_base_uuids(descriptor, runner_config)
        query.variables['_knowledge_base_uuids'] = configured_kb_uuids
        # Management commands need the Pipeline binding even when a prompt
        # hook narrows the effective retrieval list. Plugins cannot set _host_ vars.
        query.variables['_host_configured_knowledge_base_uuids'] = configured_kb_uuids.copy()
        # Tools may have been loaded only for a fallback model. The listener
        # needs the primary model's capability and the filtered tool source.
        query.variables['_host_query_knowledge_available'] = bool(
            llm_model
            and uses_host_tools
            and 'func_call' in (llm_model.model_entity.abilities or [])
            and ToolManager.get_query_tool_source(query, 'query_knowledge')
            == {'source': 'plugin', 'source_id': 'langbot-team/AgenticRAG'}
        )
        # Telemetry: the knowledge bases this lane may retrieve from, plus the
        # schema-declared selector fields that selected them.
        try:
            from ...telemetry import resources as telemetry_resources

            telemetry_resources.note_pipeline(
                knowledge_bases=query.variables['_knowledge_base_uuids'],
                runner_id=descriptor.id if descriptor is not None else '',
                selectors=config_schema.extract_selected_resources(descriptor, runner_config),
            )
        except Exception:
            pass

        # Emit PromptPreProcessing before the runner receives the query.

        original_system_messages = system_messages(query.messages)
        event = events.PromptPreProcessing(
            session_name=f'{query.session.launcher_type.value}_{query.session.launcher_id}',
            default_prompt=query.prompt.messages,
            prompt=query.messages,
            query=query,
        )

        # Get bound plugins for filtering
        bound_plugins = getattr(query, '_listener_plugins', None)
        if KNOWLEDGE_MODE in runner_config:
            # Older AgenticRAG releases clear the KB selection even without a visible tool.
            from ...agent.runner.knowledge_tools import AGENTIC_RAG_PLUGIN

            event_ctx = await self.ap.plugin_connector.emit_event(
                event, bound_plugins, exclude_plugins=frozenset({AGENTIC_RAG_PLUGIN})
            )
        else:
            event_ctx = await self.ap.plugin_connector.emit_event(event, bound_plugins)

        query.prompt.messages = event_ctx.event.default_prompt
        query.messages = event_ctx.event.prompt
        query.variables[PREPROCESSED_SYSTEM_CONTEXT] = added_system_context(original_system_messages, query.messages)

        if getattr(self.ap, 'skill_mgr', None) is not None:
            skill_execution_context = get_query_execution_context(query)
            await self.ap.skill_mgr.ensure_loaded(skill_execution_context)
            pipeline_data = await self.ap.pipeline_service.get_pipeline(
                skill_execution_context,
                query.pipeline_uuid,
                include_secret=True,
            )
            extensions_prefs = normalize_extension_preferences((pipeline_data or {}).get('extensions_preferences'))
            enable_all_skills = extensions_prefs['enable_all_skills']

            if enable_all_skills:
                bound_skills = None  # None = all loaded skills are visible
            else:
                bound_skills = extensions_prefs['skills']

            query.variables['_pipeline_bound_skills'] = bound_skills
            try:
                from ...telemetry import resources as telemetry_resources

                telemetry_resources.note_pipeline(skills=bound_skills)
            except Exception:
                pass
        return entities.StageProcessResult(result_type=entities.ResultType.CONTINUE, new_query=query)
