from __future__ import annotations

from ....i18n import pipeline_notice, t

import uuid
import typing
import traceback
import re


from .. import handler
from ..stream_results import coalesce_stream_results
from ... import entities
from ... import monitoring_helper
from ... import plugin_diagnostics

import langbot_plugin.api.entities.events as events
from ....agent.runner.config_resolver import RunnerConfigResolver
from ....agent.runner import config_schema
from ....agent.runner.errors import (
    RunnerExecutionError,
    RunnerNotFoundError,
    RunnerNotSelectedError,
    RunnerNotAuthorizedError,
)
from ....provider.modelmgr import reasoning as model_reasoning
from ....utils import runner as runner_utils
import langbot_plugin.api.entities.builtin.provider.session as provider_session
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
import langbot_plugin.api.entities.builtin.provider.message as provider_message
import langbot_plugin.api.entities.builtin.platform.message as platform_message
from ...pool import get_query_execution_context


DEFAULT_PROMPT_CONFIG = [
    {'role': 'system', 'content': 'You are a helpful assistant.'},
]


class ChatMessageHandler(handler.MessageHandler):
    """Chat message handler using AgentRunOrchestrator.

    This handler delegates all runner execution to the agent_run_orchestrator,
    which resolves runner ID, builds context, invokes plugin runtime,
    and normalizes results.
    """

    def _response_limit(self, name: str, default: int) -> int:
        instance_config = getattr(self.ap, 'instance_config', None)
        data = getattr(instance_config, 'data', {})
        if not isinstance(data, dict):
            return default
        value = data.get('system', {}).get('response_limits', {}).get(name, default)
        try:
            return max(int(value), 1)
        except (TypeError, ValueError):
            return default

    def _check_response_size(
        self,
        result: provider_message.Message | provider_message.MessageChunk,
    ) -> None:
        content = result.content
        if isinstance(content, str) and len(content) > self._response_limit('max_generated_chars', 1024 * 1024):
            raise RuntimeError('Provider response exceeds the configured limit')

    async def handle(
        self,
        query: pipeline_query.Query,
    ) -> typing.AsyncGenerator[entities.StageProcessResult, None]:
        """Handle chat message by delegating to AgentRunOrchestrator."""
        # Trigger plugin event
        event_class = (
            events.PersonNormalMessageReceived
            if query.launcher_type == provider_session.LauncherTypes.PERSON
            else events.GroupNormalMessageReceived
        )

        event = event_class(
            launcher_type=query.launcher_type.value,
            launcher_id=query.launcher_id,
            sender_id=query.sender_id,
            text_message=str(query.message_chain),
            message_event=query.message_event,
            message_chain=query.message_chain,
            query=query,
        )

        # Get bound plugins for filtering
        bound_plugins = getattr(query, '_listener_plugins', None)
        event_ctx = (
            None
            if getattr(query, '_workflow_admitted', False)
            else await self.ap.plugin_connector.emit_event(event, bound_plugins)
        )

        is_create_card = False  # Track if streaming card was created

        if event_ctx is not None and event_ctx.is_prevented_default():
            monitoring_helper.mark_plugin_handled(query, event_ctx)
            if event_ctx.event.reply_message_chain is not None:
                mc = event_ctx.event.reply_message_chain
                plugin_diagnostics.record_pending_plugin_response_source(
                    query,
                    mc,
                    plugin_diagnostics.get_response_sources(event_ctx),
                    plugin_diagnostics.get_emitted_plugins(event_ctx),
                    event.event_name,
                )
                query.resp_messages.append(mc)

                yield entities.StageProcessResult(result_type=entities.ResultType.CONTINUE, new_query=query)
            else:
                self.ap.logger.debug(
                    f'NormalMessageReceived event prevented default for query {query.query_id} without reply'
                )
                yield entities.StageProcessResult(result_type=entities.ResultType.INTERRUPT, new_query=query)
        else:
            if event_ctx is not None and event_ctx.event.user_message_alter is not None:
                if isinstance(event_ctx.event.user_message_alter, list):
                    query.user_message.content = event_ctx.event.user_message_alter
                elif isinstance(event_ctx.event.user_message_alter, str):
                    query.user_message.content = [
                        provider_message.ContentElement.from_text(event_ctx.event.user_message_alter)
                    ]
                elif isinstance(event_ctx.event.user_message_alter, provider_message.ContentElement):
                    query.user_message.content = [event_ctx.event.user_message_alter]

            text_length = 0
            runner = None
            runner_id = RunnerConfigResolver.resolve_runner_id(query.pipeline_config) if query.pipeline_config else None
            run_results = None
            results = None
            chunk_count = 0
            early_card_id = None
            if runner_id:
                monitoring_helper.mark_handled_by(query, monitoring_helper.runner_handler(runner_id))
            try:
                try_claim_steering = getattr(
                    self.ap.agent_run_orchestrator,
                    'try_claim_steering_from_query',
                    None,
                )
                if try_claim_steering:
                    try:
                        claimed = await try_claim_steering(query)
                    except RunnerNotFoundError as steering_error:
                        # Steering is an optimization for an already-running
                        # agent. A runtime reconnect can temporarily remove the
                        # selected Runner from the registry; that must not
                        # prevent the message from starting a normal run.
                        self.ap.logger.warning(
                            'Skipping steering for query %s because Runner %s is not registered',
                            query.query_id,
                            steering_error.runner_id,
                        )
                        claimed = False

                    if claimed:
                        yield entities.StageProcessResult(result_type=entities.ResultType.INTERRUPT, new_query=query)
                        return

                try:
                    is_stream = await query.adapter.is_stream_output_supported()
                except AttributeError:
                    is_stream = False

                # Create a single resp_message_id for the entire streaming response
                resp_message_id = uuid.uuid4()
                # Open the streaming card before the Runner starts, so a slow first
                # chunk shows a loading card instead of nothing.
                if is_stream:
                    await query.adapter.create_message_card(str(resp_message_id), query.message_event)
                    is_create_card = True
                    early_card_id = str(resp_message_id)
                # Non-streaming: a result appended since the last downstream send.
                pending_send = False

                # Use AgentRunOrchestrator to run the agent
                # This replaces direct runner lookup and PluginRunnerWrapper
                run_results = self.ap.agent_run_orchestrator.run_from_query(query)
                results = coalesce_stream_results(run_results) if is_stream else run_results
                async for result in results:
                    self._check_response_size(result)

                    if is_stream and isinstance(result, provider_message.MessageChunk):
                        if result.all_content is not None:
                            result = result.model_copy(update={'content': result.all_content})
                    elif is_stream and isinstance(result, provider_message.Message):
                        attachments = result.attachments
                        result = provider_message.MessageChunk.model_validate(
                            {
                                **result.model_dump(),
                                'is_final': True,
                            }
                        )
                        result.attachments = attachments

                    if is_stream and result.tool_calls:
                        # A model round ending in tool calls does not end the
                        # reply. Keep the native stream open for the answer.
                        result = result.model_copy(update={'is_final': False})

                    result.resp_message_id = str(resp_message_id)

                    # For streaming mode, pop previous response before adding new chunk
                    # This allows incremental card updates
                    if is_stream:
                        if query.resp_messages:
                            query.resp_messages.pop()
                        if query.resp_message_chain:
                            query.resp_message_chain.pop()

                        # Create streaming card on first result (connection established)
                        if not is_create_card:
                            await query.adapter.create_message_card(str(resp_message_id), query.message_event)
                            is_create_card = True

                    query.resp_messages.append(result)

                    if is_stream:
                        chunk_count += 1
                        if chunk_count > self._response_limit('max_stream_chunks', 100_000):
                            raise RuntimeError('Provider stream exceeds the configured event limit')
                        # Only log every 10th chunk to reduce excessive logging during streaming.
                        # First chunk uses INFO level to confirm connection establishment.
                        if chunk_count == 1:
                            summary = self.format_result_log(result)
                            if summary is not None:
                                self.ap.logger.info(f'Conversation({query.query_id}) Streaming started: {summary}')
                            else:
                                self.ap.logger.info(f'Conversation({query.query_id}) Streaming started')
                        elif chunk_count % 10 == 0:
                            self.ap.logger.debug(
                                f'Conversation({query.query_id}) Streaming chunk {chunk_count}: {self.cut_str(result.readable_str())}'
                            )
                    else:
                        summary = self.format_result_log(result)
                        if summary is not None:
                            self.ap.logger.info(f'Conversation({query.query_id}) Response: {summary}')

                    if result.content is not None:
                        text_length += len(result.content)

                    if is_stream:
                        yield entities.StageProcessResult(result_type=entities.ResultType.CONTINUE, new_query=query)
                        if result.is_final and not result.tool_calls:
                            # Native adapters release their card on completion.
                            # A distinct later message needs a fresh card identity.
                            is_create_card = False
                            resp_message_id = uuid.uuid4()
                    elif isinstance(result, provider_message.Message) and not result.tool_calls:
                        # Each completed runner message is its own reply, matching Agent
                        # bindings (e.g. progress messages before the answer). Deltas and
                        # tool-call rounds stay aggregated into the turn's single send.
                        yield entities.StageProcessResult(result_type=entities.ResultType.CONTINUE, new_query=query)
                        pending_send = False
                        resp_message_id = uuid.uuid4()
                    else:
                        pending_send = True

                # Log final summary after streaming completes
                if is_stream:
                    self.ap.logger.info(
                        f'Conversation({query.query_id}) Streaming completed: {chunk_count} chunks, {text_length} chars'
                    )
                    if early_card_id is not None and chunk_count == 0:
                        # The Runner produced nothing: end the loading card.
                        await self._close_untouched_card(query, early_card_id)

                # Keep a conversation object available for downstream legacy
                # readers, but do not mirror Runner history into
                # conversation.messages. TranscriptStore is the canonical
                # history source for this path.
                await self._ensure_conversation_for_history(query)

                # Non-streaming adapters receive completed runner messages, never partial
                # deltas. Every normalized result stays on the query for diagnostics and
                # history; a turn ending without a completed message sends its last result.
                if not is_stream and pending_send:
                    yield entities.StageProcessResult(result_type=entities.ResultType.CONTINUE, new_query=query)

            except Exception as e:
                error_info = f'{traceback.format_exc()}'
                self.ap.logger.error(f'Conversation({query.query_id}) Request Failed: {error_info}')

                strategy = query.pipeline_config['output']['misc'].get('exception-handling', 'show-hint')
                from ....plugin.errors import PluginTombstonedError

                if isinstance(e, RunnerNotFoundError) and isinstance(e.__cause__, PluginTombstonedError):
                    user_notice = str(e.__cause__)
                elif strategy == 'hide':
                    user_notice = None
                elif strategy == 'show-error':
                    from ....telemetry.execution import redact_text

                    first_line = (
                        str(e)
                        .partition('\n')[0]
                        .partition('\r')[0]
                        .partition('Traceback (most recent call last)')[0]
                        .strip()
                    )
                    user_notice = redact_text(
                        re.sub(r'(?i)\b(?:https?|wss?)://\S+', '[URL]', first_line)
                    ) or pipeline_notice(query, 'failure-hint', 'Request failed.')
                elif isinstance(e, RunnerNotSelectedError):
                    user_notice = pipeline_notice(
                        query,
                        'runner-not-found-hint',
                        'This chat has no Runner selected, so it cannot reply yet. In LangBot, open this chat, '
                        'choose a Runner in the AI tab and save.',
                        runner=e.runner_id,
                    )
                elif isinstance(e, RunnerNotFoundError):
                    user_notice = pipeline_notice(
                        query,
                        'runner-not-found-hint',
                        'Agent runner not found: {runner}. Open Plugins to check installation, enablement and permissions. '
                        'If startup failed, check the installation task and runtime logs, then retry.',
                        runner=e.runner_id,
                    )
                elif isinstance(e, RunnerNotAuthorizedError):
                    user_notice = pipeline_notice(
                        query, 'runner-not-authorized-hint', 'Agent runner not authorized for this chat.'
                    )
                elif isinstance(e, RunnerExecutionError) and e.error_code == 'runner.content_policy':
                    user_notice = t(
                        "The model provider's content review blocked this input. "
                        'Rephrase it and try again, or start a new conversation with /new.'
                    )
                elif isinstance(e, RunnerExecutionError):
                    if level_error := await self._get_reasoning_level_error(query, e.runner_id):
                        # LocalAgent reports a rejected level as retryable, but no retry can fix it.
                        user_notice = level_error
                    elif e.retryable:
                        user_notice = pipeline_notice(
                            query, 'runner-unavailable-hint', 'Agent runner temporarily unavailable. Please try again.'
                        )
                    else:
                        user_notice = pipeline_notice(query, 'failure-hint', 'Agent runner execution failed.')
                else:
                    user_notice = pipeline_notice(query, 'failure-hint', 'Request failed.')

                if early_card_id is not None and chunk_count == 0:
                    if user_notice is None:
                        await self._close_untouched_card(query, early_card_id)
                    else:
                        # Route the notice into the already visible card; the
                        # notice sender finalizes the card it belongs to.
                        query.resp_messages.append(self._empty_card_chunk(early_card_id))

                yield entities.StageProcessResult(
                    result_type=entities.ResultType.INTERRUPT,
                    new_query=query,
                    user_notice=user_notice,
                    error_notice=f'{e}',
                    debug_notice=traceback.format_exc(),
                )
            finally:
                # Close the Agent run in this task and context when the pipeline
                # stops consuming early (a later stage failed, or it interrupted).
                # Left to garbage collection, every nested run generator is closed in
                # its own detached finalizer task and those closes race each other.
                for stream in (results, run_results):
                    aclose = getattr(stream, 'aclose', None)
                    if aclose is not None:
                        try:
                            await aclose()
                        except Exception:
                            self.ap.logger.warning(
                                f'Conversation({query.query_id}) failed to close the Agent run stream', exc_info=True
                            )
                # Telemetry: the per-execution record is built when the owning
                # trace closes, so only attach the execution-scoped fields this
                # lane knows here.
                try:
                    from ....telemetry.trace import current as current_trace

                    state = current_trace()
                    if state is not None:
                        adapter_name = query.adapter.__class__.__name__ if hasattr(query, 'adapter') else ''
                        runner_name = self.ap.agent_run_orchestrator.resolve_runner_id_for_telemetry(query)
                        state.adapter = state.adapter or adapter_name
                        state.runner = state.runner or (runner_name or '')
                        if not state.runner_category:
                            config = query.pipeline_config or {}
                            state.runner_category = runner_utils.get_telemetry_runner_category(
                                runner_name, RunnerConfigResolver.resolve_runner_config(config, runner_name or '')
                            )
                        if state.pipeline_plugins is None:
                            state.pipeline_plugins = query.variables.get('_pipeline_bound_plugins', None)
                except Exception as ex:
                    self.ap.logger.warning(f'Failed to attach execution telemetry fields: {ex}')

                # Trigger survey events on successful non-WebSocket responses
                try:
                    adapter_name = query.adapter.__class__.__name__ if hasattr(query, 'adapter') else None
                    if not locals().get('error_info') and adapter_name and 'WebSocket' not in adapter_name:
                        if self.ap.survey:
                            workspace_uuid = get_query_execution_context(query).workspace_uuid
                            await self.ap.survey.trigger_event(workspace_uuid, 'first_bot_response_success')
                            # Counts toward the bot_response_success_<N> milestone events (20, 100)
                            await self.ap.survey.record_bot_response_success(workspace_uuid)
                except Exception as ex:
                    self.ap.logger.warning(f'Failed to trigger survey event: {ex}')

    @staticmethod
    def _empty_card_chunk(card_id: str) -> provider_message.MessageChunk:
        return provider_message.MessageChunk(
            role='assistant',
            content='',
            all_content='',
            resp_message_id=card_id,
            msg_sequence=1,
            is_final=True,
        )

    async def _close_untouched_card(self, query: pipeline_query.Query, card_id: str) -> None:
        """Finish a streaming card that never received Runner output."""
        quote_origin = query.pipeline_config.get('output', {}).get('misc', {}).get('quote-origin', False)
        try:
            await query.adapter.reply_message_chunk(
                message_source=query.message_event,
                bot_message=self._empty_card_chunk(card_id),
                message=platform_message.MessageChain([]),
                quote_origin=quote_origin,
                is_final=True,
            )
        except Exception as exc:
            self.ap.logger.warning(f'Conversation({query.query_id}) failed to close the empty streaming card: {exc}')

    async def _ensure_conversation_for_history(
        self,
        query: pipeline_query.Query,
    ) -> provider_session.Conversation:
        session = getattr(query, 'session', None)
        conversation = getattr(session, 'using_conversation', None)
        if conversation is not None:
            return conversation

        if session is None or getattr(self.ap, 'sess_mgr', None) is None:
            raise RuntimeError('Conversation is not available for history update')

        prompt_config = await self._build_history_prompt_config(query)
        conversation = await self.ap.sess_mgr.get_conversation(
            query,
            session,
            prompt_config,
            query.pipeline_uuid,
            query.bot_uuid,
        )
        if conversation is None:
            raise RuntimeError('Conversation manager did not return a conversation')

        if getattr(session, 'using_conversation', None) is None:
            session.using_conversation = conversation
        return conversation

    async def _build_history_prompt_config(
        self,
        query: pipeline_query.Query,
    ) -> list[dict[str, typing.Any]]:
        prompt_messages = getattr(getattr(query, 'prompt', None), 'messages', None)
        if prompt_messages:
            prompt_config = []
            for message in prompt_messages:
                if hasattr(message, 'model_dump'):
                    prompt_config.append(message.model_dump(mode='python'))
                elif isinstance(message, dict):
                    prompt_config.append(message)
            if prompt_config:
                return prompt_config

        runner_id = RunnerConfigResolver.resolve_runner_id(query.pipeline_config)
        runner_config = (
            RunnerConfigResolver.resolve_runner_config(query.pipeline_config, runner_id) if runner_id else {}
        )
        bound_plugins = query.variables.get('_pipeline_bound_plugins', None)
        descriptor = await self._get_runner_descriptor(query, runner_id, bound_plugins)
        return config_schema.extract_prompt_config(descriptor, runner_config, DEFAULT_PROMPT_CONFIG)

    async def _get_runner_descriptor(
        self,
        query: pipeline_query.Query,
        runner_id: str | None,
        bound_plugins: list[str] | None,
    ) -> typing.Any | None:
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

    async def _get_reasoning_level_error(self, query: pipeline_query.Query, runner_id: str) -> str | None:
        """Explain a stored reasoning level that the Runner's models cannot honor, if any.

        A failed run does not say that a level caused it, so repeat the save-time check.
        """
        try:
            context = get_query_execution_context(query)
            runner_config = RunnerConfigResolver.resolve_runner_config(query.pipeline_config, runner_id)
            try:
                await model_reasoning.validate_runner_reasoning_levels(self.ap, context, runner_config)
            except ValueError as level_error:
                return str(level_error)
        except Exception as e:
            # The run has already failed, so a failed check must not change how that is reported.
            self.ap.logger.warning(f'Unable to check reasoning levels for Runner {runner_id}: {e}')
        return None
