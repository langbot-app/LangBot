"""Transport-neutral plugin and run operations over the existing secured Host actions.

Installation contexts are capabilities supplied by trusted Host code, never by a
request body. A run context cannot fall back to legacy plugin-wide privileges.
All plugin and runner runtime invocations are routed through this facade, and so
are the steps of a running workflow: see ``workflow_operations``.
"""

from __future__ import annotations

import contextlib
import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Annotated, Any, Literal

from langbot_plugin.api.entities.builtin.runner.input import MAX_INPUT_BATCH_FILES, valid_input_batch
from langbot_plugin.entities.io.context import InstallationBinding
from langbot_plugin.entities.io.resp import ActionResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    TypeAdapter,
    ValidationError,
    create_model,
    model_validator,
)

from .contracts import ApplicationAPIError, ApplicationAPIException, Input
from .streaming import isolated_stream
from ...utils import perf

Text = Annotated[str, Field(min_length=1)]
Positive = Annotated[int, Field(gt=0)]
Nonnegative = Annotated[int, Field(ge=0)]
Object = dict[str, JsonValue]
QueryID = str | int


class JSONOutput(RootModel[Object]):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class Output(BaseModel):
    model_config = ConfigDict(extra='allow', strict=True, allow_inf_nan=False)
    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)


class _HostInput(Input):
    @classmethod
    def host_payload(cls, payload: dict, context: ExecutionAPIContext) -> dict:
        return cls.model_validate(payload).model_dump(exclude_unset=True)


def _input(model_name: str, /, **fields: Any) -> type[_HostInput]:
    return create_model(model_name, __base__=_HostInput, **fields)


def _output(model_name: str, /, **fields: Any) -> type[Output]:
    return create_model(model_name, __base__=Output, **fields)


@dataclass(frozen=True, slots=True)
class ExecutionAPIContext:
    binding: InstallationBinding
    run_id: str | None = None
    claimed_identity: str | None = None
    from_handler: bool = False


@dataclass(frozen=True, slots=True)
class WorkflowExecutionContext:
    """A running workflow. Trusted Host code builds it from the stored definition."""

    execution: Any
    """Workspace, bot and placement the run belongs to."""
    workflow_uuid: str
    run_id: str
    runtime: Any = None
    message: dict[str, Any] = field(default_factory=dict)
    state: Any = None
    """Remembered values of this run (``RunMemory``)."""
    operations: frozenset[str] = frozenset()
    """Workspace operations the definition was granted when it was saved."""


@dataclass(frozen=True, slots=True)
class ExecutionOperation:
    action: str
    input_type: type[_HostInput]
    output_type: Any
    scope: Literal['plugin', 'run', 'plugin_or_run', 'runner_admin', 'workflow'] = 'plugin'
    side_effect: bool = False
    streaming: bool = False
    allow_persistent_authorization: bool = field(default=False, kw_only=True)
    error_details: Callable[[dict], dict | None] | None = field(default=None, kw_only=True)
    # Standalone callbacks may share a transaction for placement and grant checks only.
    shared_admission: bool = field(default=False, kw_only=True)
    output_adapter: TypeAdapter = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        # Compile union schemas once per operation, not once per stream chunk.
        object.__setattr__(self, 'output_adapter', TypeAdapter(self.output_type))

    @property
    def operation_id(self) -> str:
        return f'execution.{self.action}'

    def as_dict(self) -> dict[str, Any]:
        return {
            'id': self.operation_id,
            'version': '1',
            'scope': self.scope,
            'authorization': 'installation_binding_and_existing_host_capabilities',
            'side_effect': self.side_effect,
            'streaming': self.streaming,
            'input_schema': self.input_type.model_json_schema(),
            'output_schema': self.output_adapter.json_schema(),
        }


def _fail(code: str, message: str, status: int = 400) -> None:
    raise ApplicationAPIException(ApplicationAPIError(code, message, status))


class ExecutionReadInputAttachmentInput(_HostInput):
    ref: Text | None = None
    refs: Annotated[list[Text], Field(min_length=1, max_length=MAX_INPUT_BATCH_FILES)] | None = None
    offset: Nonnegative | None = None
    length: Positive | None = None

    @model_validator(mode='after')
    def selection(self):
        if 'refs' in self.model_fields_set:
            if not valid_input_batch(self.refs, self.model_fields_set):
                raise ValueError('A batch requires distinct whole input references')
        elif not self.ref:
            raise ValueError('An input reference is required')
        return self


class ExecutionInputAttachmentOutput(Output):
    ref: str
    name: str | None = None
    mime_type: str | None = None
    size: int
    content: str
    offset: int | None = None


class ExecutionSetQueryVariableInput(_HostInput):
    query_id: QueryID
    key: Text
    value: JsonValue
    query_uuid: Text | None = None

    @classmethod
    def host_payload(cls, payload: dict, context: ExecutionAPIContext) -> dict:
        try:
            return super().host_payload(payload, context)
        except ValidationError as exc:
            if any('key' in err.get('loc', ()) for err in exc.errors()):
                _fail('invalid_input', 'Query variable key must be a non-empty string')
            raise


class ExecutionPlatformInput(_HostInput):
    bot_uuid: Text | None = None
    action: Text
    params: Object = {}
    context_tool: str | None = None
    file_ids: list[str] | None = None

    @classmethod
    def host_payload(cls, payload: dict, context: ExecutionAPIContext) -> dict:
        data = super().host_payload(payload, context)
        if context.run_id is None and not data.get('bot_uuid'):
            _fail('invalid_input', 'bot_uuid is required outside a run')
        return data


class ExecutionCallToolInput(_HostInput):
    tool_name: Text
    parameters: Object = {}
    tool_parameters: Object | None = None
    session: Object | None = None
    query_id: QueryID | None = None
    query_uuid: Text | None = None

    @classmethod
    def host_payload(cls, payload: dict, context: ExecutionAPIContext) -> dict:
        data = super().host_payload(payload, context)
        if context.run_id is not None:
            if 'tool_parameters' in data:
                _fail('invalid_input', 'Run tool calls use parameters')
            data.setdefault('parameters', {})
        elif 'parameters' in data:
            if 'tool_parameters' in data:
                _fail('invalid_input', 'Supply either parameters or tool_parameters')
            data['tool_parameters'] = data.pop('parameters')
        return data


def _agent_api_error(data: dict) -> dict | None:
    """Forward a structured AgentAPIError so Runners can act on its stable code."""
    from langbot_plugin.api.entities.builtin.runner.errors import AgentAPIError

    if 'error' not in data:
        return None
    try:
        return {'error': AgentAPIError.model_validate(data['error']).model_dump(mode='json')}
    except ValidationError:
        _fail('invalid_output', 'Invalid execution error details', 500)


_runner_admin = partial(ExecutionOperation, scope='runner_admin', allow_persistent_authorization=True)

# Only reviewed business actions are public; runtime setup/chunks/ping stay internal.
Empty = _input('ExecutionEmptyInput')
Query = _input('ExecutionQueryInput', query_id=(QueryID, ...), query_uuid=(Text | None, None))
QueryKey = _input('ExecutionQueryKeyInput', query_id=(QueryID, ...), key=(Text, ...), query_uuid=(Text | None, None))
ModelCall = _input(
    'ExecutionModelInput',
    llm_model_uuid=(Text, ...),
    messages=(list[Object], ...),
    funcs=(list[Object], []),
    extra_args=(Object, {}),
    reasoning_level=(str | None, None),
    remove_think=(bool, False),
    query_id=(QueryID | None, None),
    query_uuid=(Text | None, None),
    timeout=(float | int | None, None),
    model_reasoning_overrides=(Object | None, None),
    reasoning_config_override=(Object | None, None),
    # Monitoring attribution only; see EventContext.origin_attribution.
    origin_query_uuid=(Text | None, None),
)
TokenSuffix = _input('ExecutionTokenSuffix', start=(Nonnegative, ...), max_tokens=(Nonnegative, ...))
CountTokens = create_model(
    'ExecutionCountTokensInput', __base__=ModelCall, suffix=(TokenSuffix, None), history_budget=(Nonnegative, None)
)
Retrieval = _input(
    'ExecutionRetrievalInput',
    kb_id=(Text, ...),
    query_text=(str, ...),
    top_k=(Positive, 5),
    filters=(Object | None, None),
)


class ReadKnowledgePassages(_HostInput):
    query_id: QueryID | None = None
    query_uuid: Text | None = None
    kb_id: Text
    chunk_id: Text | None = None
    document_id: Text | None = None
    window: Annotated[int, Field(ge=0, le=3)] = 1
    offset: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    limit: Annotated[int, Field(ge=1, le=10)] = 5
    text_offset: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0

    @classmethod
    def host_payload(cls, payload: dict, context: ExecutionAPIContext) -> dict:
        data = super().host_payload(payload, context)
        if context.run_id is None and data.get('query_id') is None:
            _fail('invalid_input', 'A query or a trusted run is required to read passages')
        return data

    @model_validator(mode='after')
    def check_selection(self):
        if (self.chunk_id is None) == (self.document_id is None):
            raise ValueError('Provide one chunk_id or document_id')
        if self.chunk_id and {'offset', 'limit'} & self.model_fields_set:
            raise ValueError('offset and limit are for document reads')
        if self.document_id and {'window', 'text_offset'} & self.model_fields_set:
            raise ValueError('window and text_offset are for chunk reads')
        if self.text_offset and self.window:
            raise ValueError('Continue a single passage with window=0')
        return self


Storage = _input(
    'ExecutionStorageInput',
    owner_type=(Literal['plugin', 'workspace'], ...),
    key=(Text, ...),
    owner=(str | None, None),
)
State = _input('ExecutionStateInput', scope=(Text, ...), key=(Text, ...))
TargetRun = _input('ExecutionTargetRunInput', target_run_id=(Text | None, None))
Page = _input(
    'ExecutionPageInput',
    conversation_id=(Text | None, None),
    before_cursor=(str | None, None),
    after_cursor=(str | None, None),
    limit=(Positive, 50),
    direction=(Literal['forward', 'backward'], 'backward'),
    include_attachments=(bool, False),
)
TargetPage = _input(
    'ExecutionTargetPageInput',
    target_run_id=(Text | None, None),
    before_cursor=(str | None, None),
    after_cursor=(str | None, None),
    limit=(Positive, 50),
    direction=(Literal['forward', 'backward'], 'forward'),
)
ClaimFields = {'runtime_id': (Text, ...), 'claim_token': (Text, ...), 'target_run_id': (Text | None, None)}
RuntimeFields = {
    'runtime_id': (Text, ...),
    'status': (Text | None, None),
    'capabilities': (Object | None, None),
    'labels': (Object | None, None),
    'metadata': (Object | None, None),
    'heartbeat_deadline_at': (float | int | None, None),
    'heartbeat_ttl_seconds': (Positive, 60),
}

EmptyOutput = _output('ExecutionEmptyOutput')
ValueOutput = _output('ExecutionValueOutput', value=(JsonValue, ...))
ResultOutput = _output('ExecutionResultOutput', result=(JsonValue, ...))
ItemsOutput = _output('ExecutionItemsOutput', items=(list[JsonValue], ...))
ResultsOutput = _output('ExecutionResultsOutput', results=(list[JsonValue], ...))
KeysOutput = _output('ExecutionKeysOutput', keys=(list[str], ...))
PageOutput = _output(
    'ExecutionPageOutput',
    items=(list[JsonValue], ...),
    next_cursor=(str | None, ...),
    prev_cursor=(str | None, ...),
    has_more=(bool, ...),
)
RunOutput = _output('ExecutionRunOutput', run_id=(str, ...), status=(str, ...))
RuntimeOutput = _output('ExecutionRuntimeOutput', runtime_id=(str, ...))
EventOutput = _output('ExecutionEventOutput', event_id=(str, ...))
SuccessOutput = _output('ExecutionSuccessOutput', success=(bool, ...))
ToolOutput = _output('ExecutionToolResultOutput', tool_response=(JsonValue, ...)) | ResultOutput
TokensOutput = (
    _output('ExecutionHistoryTokensOutput', history_start=(Nonnegative, ...), tokens=(Nonnegative | None, ...))
    | _output('ExecutionTokensWithSuffixOutput', suffix_tokens=(Nonnegative, ...), tokens=(Nonnegative | None, ...))
    | _output('ExecutionTokensOutput', tokens=(int, ...))
)
StreamOutput = _output('ExecutionModelChunkOutput', chunk=(Object, ...)) | _output(
    'ExecutionModelUsageOutput', usage=(Object, ...)
)

EXECUTION_OPERATIONS = (
    ExecutionOperation(
        'reply_message',
        _input(
            'ExecutionReplyInput',
            query_id=(QueryID, ...),
            message_chain=(list[Object], ...),
            quote_origin=(bool, False),
            query_uuid=(Text | None, None),
        ),
        EmptyOutput,
        side_effect=True,
    ),
    ExecutionOperation('get_bot_uuid', Query, _output('ExecutionBotIDOutput', bot_uuid=(str, ...))),
    ExecutionOperation('set_query_var', ExecutionSetQueryVariableInput, EmptyOutput, side_effect=True),
    ExecutionOperation('get_query_var', QueryKey, ValueOutput),
    ExecutionOperation('get_query_vars', Query, _output('ExecutionVariablesOutput', vars=(Object, ...))),
    ExecutionOperation('create_new_conversation', Query, EmptyOutput, side_effect=True),
    ExecutionOperation(
        'get_langbot_version', Empty, _output('ExecutionVersionOutput', version=(str, ...)), 'plugin_or_run'
    ),
    ExecutionOperation('get_bots', Empty, _output('ExecutionBotsOutput', bots=(list[JsonValue], ...))),
    ExecutionOperation('list_tools', Empty, _output('ExecutionToolsOutput', tools=(list[Object], ...))),
    ExecutionOperation('list_commands', Empty, _output('ExecutionCommandsOutput', commands=(list[Object], ...))),
    ExecutionOperation('list_plugins_manifest', Empty, _output('ExecutionPluginsOutput', plugins=(list[Object], ...))),
    ExecutionOperation(
        'get_bot_info',
        _input('ExecutionBotInput', bot_uuid=(Text, ...)),
        _output('ExecutionBotOutput', bot=(Object, ...)),
    ),
    ExecutionOperation(
        'send_message',
        _input(
            'ExecutionSendInput',
            bot_uuid=(Text, ...),
            target_type=(Literal['person', 'group'], ...),
            target_id=(Text, ...),
            message_chain=(list[Object], ...),
            origin_query_uuid=(Text | None, None),
            # SDK 0.7.23+ sends the plugin's wait budget; the Runtime strips it,
            # but an older Runtime forwards it unchanged. The Host ignores it.
            timeout=(float | None, None),
        ),
        ResultOutput,
        'plugin_or_run',
        True,
    ),
    ExecutionOperation('call_platform_api', ExecutionPlatformInput, ResultOutput, 'plugin_or_run', True),
    ExecutionOperation(
        'reply_stream',
        _input(
            'ExecutionReplyStreamInput',
            stream_id=(Text, ...),
            operation=(Literal['update', 'finish', 'abort'], ...),
            text=(str, ...),
        ),
        ResultOutput,
        'run',
        True,
    ),
    ExecutionOperation(
        'request_interaction',
        _input(
            'ExecutionInteractionInput',
            request=(Object, ...),
            timeout=(Annotated[float | int, Field(gt=0, le=86400)], 600),
            on_unsupported=(Literal['error', 'degrade'], 'error'),
            responders=(Text | list[Text], 'actor'),
            target_type=(Text | None, None),
            target_id=(Text | None, None),
        ),
        _output('ExecutionInteractionOutput'),
        'run',
        True,
    ),
    ExecutionOperation('get_llm_models', Empty, _output('ExecutionModelsOutput', llm_models=(list[str], ...))),
    ExecutionOperation('count_tokens', CountTokens, TokensOutput, 'plugin_or_run', error_details=_agent_api_error),
    ExecutionOperation(
        'invoke_llm',
        ModelCall,
        _output('ExecutionModelOutput', message=(Object, ...)),
        'plugin_or_run',
        True,
        error_details=_agent_api_error,
    ),
    ExecutionOperation(
        'invoke_llm_stream', ModelCall, StreamOutput, 'plugin_or_run', True, True, error_details=_agent_api_error
    ),
    ExecutionOperation('call_tool', ExecutionCallToolInput, ToolOutput, 'plugin_or_run', True),
    ExecutionOperation(
        'get_tool_detail',
        _input('ExecutionToolInput', tool_name=(Text, ...)),
        _output('ExecutionToolOutput', tool=(Object, ...)),
        'plugin_or_run',
    ),
    ExecutionOperation(
        'set_binary_storage',
        _input(
            'ExecutionSetStorageInput',
            owner_type=(Literal['plugin', 'workspace'], ...),
            key=(Text, ...),
            value_base64=(str, ...),
            owner=(str | None, None),
        ),
        EmptyOutput,
        'plugin_or_run',
        side_effect=True,
        shared_admission=True,
    ),
    ExecutionOperation(
        'get_binary_storage',
        Storage,
        _output('ExecutionStorageOutput', value_base64=(str, ...)),
        'plugin_or_run',
        shared_admission=True,
    ),
    ExecutionOperation(
        'delete_binary_storage', Storage, EmptyOutput, 'plugin_or_run', side_effect=True, shared_admission=True
    ),
    ExecutionOperation(
        'get_binary_storage_keys',
        _input(
            'ExecutionStorageKeysInput',
            owner_type=(Literal['plugin', 'workspace'], ...),
            owner=(str | None, None),
        ),
        KeysOutput,
        'plugin_or_run',
        shared_admission=True,
    ),
    ExecutionOperation(
        'get_config_file',
        _input('ExecutionConfigFileInput', file_key=(Text, ...)),
        _output('ExecutionConfigFileOutput', file_base64=(str, ...)),
    ),
    ExecutionOperation(
        'invoke_embedding',
        _input('ExecutionEmbeddingInput', embedding_model_uuid=(Text, ...), texts=(list[str], ...)),
        _output('ExecutionEmbeddingOutput', vectors=(list[list[float]], ...)),
        'plugin_or_run',
        True,
    ),
    ExecutionOperation(
        'invoke_rerank',
        _input(
            'ExecutionRerankInput',
            rerank_model_uuid=(Text, ...),
            query=(str, ...),
            documents=(list[str], ...),
            top_k=(Positive | None, None),
            extra_args=(Object, {}),
        ),
        ResultsOutput,
        'plugin_or_run',
        True,
    ),
    ExecutionOperation(
        'vector_upsert',
        _input(
            'ExecutionVectorUpsertInput',
            collection_id=(Text, ...),
            ids=(list[str], ...),
            vectors=(list[list[float]] | None, ...),
            documents=(list[str] | None, None),
            metadata=(list[Object] | None, None),
        ),
        EmptyOutput,
        side_effect=True,
    ),
    ExecutionOperation(
        'vector_search',
        _input(
            'ExecutionVectorSearchInput',
            collection_id=(Text, ...),
            query_vector=(list[float], ...),
            top_k=(Positive, ...),
            filters=(Object | None, None),
            query_text=(str, ''),
            search_type=(str, 'vector'),
            vector_weight=(float | None, 0.5),
        ),
        ResultsOutput,
        shared_admission=True,
    ),
    ExecutionOperation(
        'vector_delete',
        _input(
            'ExecutionVectorDeleteInput',
            collection_id=(Text, ...),
            file_ids=(list[str] | None, None),
            filters=(Object | None, None),
        ),
        _output('ExecutionVectorDeleteOutput', count=(int, ...)),
        side_effect=True,
    ),
    ExecutionOperation(
        'vector_list',
        _input(
            'ExecutionVectorListInput',
            collection_id=(Text, ...),
            filters=(Object | None, None),
            limit=(Positive, 20),
            offset=(Nonnegative, 0),
        ),
        _output('ExecutionVectorListOutput', items=(list[JsonValue], ...), total=(int, ...)),
    ),
    ExecutionOperation(
        'get_knowledge_file_stream',
        _input('ExecutionKnowledgeFileInput', storage_path=(Text, ...)),
        _output('ExecutionKnowledgeFileOutput', file_key=(str, ...)),
        side_effect=True,
    ),
    ExecutionOperation(
        'list_knowledge_bases', Empty, _output('ExecutionKnowledgeBasesOutput', knowledge_bases=(list[JsonValue], ...))
    ),
    ExecutionOperation('retrieve_knowledge', Retrieval, ResultsOutput, 'plugin_or_run'),
    ExecutionOperation(
        'list_pipeline_knowledge_bases',
        Query,
        _output('ExecutionPipelineKnowledgeBasesOutput', knowledge_bases=(list[JsonValue], ...)),
    ),
    ExecutionOperation(
        'retrieve_knowledge_base',
        _input(
            'ExecutionPipelineRetrievalInput',
            kb_id=(Text, ...),
            query_text=(str, ...),
            query_id=(QueryID | None, None),
            query_uuid=(Text | None, None),
            top_k=(Positive, 5),
            filters=(Object | None, None),
        ),
        ResultsOutput,
        'plugin_or_run',
    ),
    ExecutionOperation(
        'read_knowledge_base',
        ReadKnowledgePassages,
        _output(
            'ExecutionKnowledgePassages',
            document_id=(str, ...),
            items=(list[Object], ...),
            next_offset=(int | None, ...),
        ),
        'plugin_or_run',
    ),
    ExecutionOperation('get_prompt', Empty, _output('ExecutionPromptOutput', prompt=(list[Object], ...)), 'run'),
    ExecutionOperation('history_page', Page, PageOutput, 'run'),
    ExecutionOperation(
        'history_search',
        _input('ExecutionHistorySearchInput', query=(str, ''), filters=(Object | None, None), top_k=(Positive, 10)),
        _output('ExecutionHistorySearchOutput', items=(list[JsonValue], ...), total_count=(int, ...), query=(str, ...)),
        'run',
    ),
    ExecutionOperation('event_get', _input('ExecutionEventInput', event_id=(Text, ...)), EventOutput, 'run'),
    ExecutionOperation(
        'event_page',
        _input(
            'ExecutionEventPageInput',
            conversation_id=(Text | None, None),
            before_cursor=(str | None, None),
            event_types=(list[str] | None, None),
            limit=(Positive, 50),
        ),
        PageOutput,
        'run',
    ),
    ExecutionOperation(
        'steering_pull',
        _input('ExecutionSteeringInput', mode=(str, 'all'), limit=(Positive | None, None), claim=(bool, False)),
        ItemsOutput,
        'run',
        True,
    ),
    ExecutionOperation(
        'steering_ack',
        _input('ExecutionSteeringAckInput', delivery_ids=(list[Text], ...)),
        _output('ExecutionSteeringAckOutput', acknowledged=(list[str], ...), unknown=(list[str], ...)),
        'run',
        True,
        allow_persistent_authorization=True,
    ),
    ExecutionOperation('state_get', State, ValueOutput, 'run'),
    ExecutionOperation(
        'state_set',
        _input('ExecutionSetStateInput', scope=(Text, ...), key=(Text, ...), value=(JsonValue, ...)),
        SuccessOutput,
        'run',
        True,
    ),
    ExecutionOperation('state_delete', State, SuccessOutput, 'run', True),
    ExecutionOperation(
        'state_list',
        _input('ExecutionStateListInput', scope=(Text, ...), prefix=(str | None, None), limit=(Positive, 100)),
        _output('ExecutionStateKeysOutput', keys=(list[str], ...), has_more=(bool, ...)),
        'run',
    ),
    ExecutionOperation(
        'get_box_status',
        Empty,
        _output('ExecutionBoxStatusOutput', available=(bool, ...), enabled=(bool, ...)),
        'plugin_or_run',
    ),
    ExecutionOperation('list_boxes', Empty, ItemsOutput, 'plugin_or_run'),
    ExecutionOperation(
        'acquire_box',
        _input('ExecutionAcquireBoxInput', reuse_key=(Text, ...), options=(Object, {})),
        _output('ExecutionBoxOutput', id=(str, ...), status=(str, ...)),
        'plugin_or_run',
        True,
    ),
    ExecutionOperation(
        'open_box',
        _input('ExecutionOpenBoxInput', reuse_key=(Text, ...), options=(Object, {})),
        _output('ExecutionOpenBoxOutput', box_id=(str, ...), outbox=(str, ...)),
        'run',
        True,
    ),
    ExecutionOperation(
        'bind_box',
        _input('ExecutionBindBoxInput', box_id=(Text, ...)),
        _output('ExecutionBoxBindingOutput', box_id=(str, ...), outbox=(str, ...)),
        'run',
        True,
    ),
    ExecutionOperation(
        'import_box_attachments',
        _input('ExecutionImportAttachmentsInput', attachment_ids=(list[str] | None, None)),
        ItemsOutput,
        'run',
        True,
    ),
    ExecutionOperation(
        'read_input_attachment',
        ExecutionReadInputAttachmentInput,
        ExecutionInputAttachmentOutput
        | _output('ExecutionInputAttachmentsOutput', items=(list[ExecutionInputAttachmentOutput], ...)),
        'run',
    ),
    ExecutionOperation(
        'read_input_attachment_content',
        _input(
            'ExecutionReadInputContentInput',
            ref=(Text, ...),
            mode=(Literal['auto', 'text', 'native', 'pages'], 'auto'),
            offset=(Nonnegative, 0),
            max_chars=(Annotated[int, Field(ge=1, le=16384)], 8192),
            page_start=(Positive, 1),
            page_end=(Positive | None, None),
        ),
        _output('ExecutionInputContentOutput', contents=(list[Object], ...)),
        'run',
    ),
    ExecutionOperation(
        'export_box_files',
        _input('ExecutionExportBoxInput', paths=(list[str] | None, None)),
        ItemsOutput,
        'run',
        True,
        error_details=_agent_api_error,
    ),
    ExecutionOperation(
        'register_run_output',
        _input(
            'ExecutionRegisterRunOutputInput',
            filename=(Annotated[str, Field(min_length=1, max_length=255)], ...),
            content_base64=(Annotated[str, Field(max_length=4 * ((10 * 1024 * 1024 + 2) // 3))], ...),
            mime_type=(Annotated[str, Field(min_length=1, max_length=255)], 'application/octet-stream'),
            upload_id=(Annotated[str, Field(pattern=r'^[A-Za-z0-9_.-]{1,128}$')], ...),
        ),
        _output('ExecutionRegisterRunOutputOutput', file=(Object, ...)),
        'run',
        True,
        error_details=_agent_api_error,
    ),
    ExecutionOperation(
        'read_run_file',
        _input(
            'ExecutionReadRunFileInput',
            file_id=(Text, ...),
            mode=(Literal['auto', 'text', 'native', 'pages'], 'auto'),
            offset=(Nonnegative, 0),
            max_chars=(Annotated[int, Field(ge=1, le=16384)], 8192),
            page_start=(Positive, 1),
            page_end=(Positive | None, None),
        ),
        _output('ExecutionRunFileContentOutput', contents=(list[Object], ...)),
        'run',
    ),
    ExecutionOperation(
        'commit_run_files',
        _input(
            'ExecutionCommitRunFilesInput', file_ids=(Annotated[list[Text], Field(min_length=1, max_length=100)], ...)
        ),
        ItemsOutput,
        'run',
        True,
    ),
    _runner_admin('run_get', TargetRun, RunOutput),
    _runner_admin(
        'run_list',
        _input(
            'ExecutionRunsInput',
            conversation_id=(Text | None, None),
            statuses=(list[str] | None, None),
            before_cursor=(str | None, None),
            limit=(Positive, 50),
        ),
        PageOutput,
    ),
    _runner_admin('run_events_page', TargetPage, PageOutput),
    _runner_admin(
        'run_cancel',
        _input(
            'ExecutionCancelRunInput',
            target_run_id=(Text | None, None),
            reason=(str | None, None),
            status_reason=(str | None, None),
        ),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_retry',
        _input(
            'ExecutionRetryRunInput',
            target_run_id=(Text | None, None),
            reason=(str | None, None),
            status_reason=(str | None, None),
        ),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_resume',
        _input(
            'ExecutionResumeRunInput',
            target_run_id=(Text | None, None),
            from_sequence=(Nonnegative | None, None),
            reason=(str | None, None),
            status_reason=(str | None, None),
        ),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_cancel_ack',
        _input(
            'ExecutionCancelAckInput',
            target_run_id=(Text | None, None),
            reason=(str | None, None),
            cleanup_confirmed=(bool, True),
            expected_retry_count=(Nonnegative | None, None),
        ),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_append_result',
        _input(
            'ExecutionAppendResultInput',
            target_run_id=(Text | None, None),
            sequence=(Positive | None, None),
            event_type=(str | None, None),
            type=(str | None, None),
            data=(Object | None, None),
            result=(Object | None, None),
            usage=(Object | None, None),
            metadata=(Object | None, None),
            source=(str | None, None),
            runtime_id=(str | None, None),
            claim_token=(str | None, None),
        ),
        JSONOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_finalize',
        _input(
            'ExecutionFinalizeRunInput',
            target_run_id=(Text | None, None),
            status=(Text, ...),
            reason=(str | None, None),
            status_reason=(str | None, None),
            usage=(Object | None, None),
            cost=(Object | None, None),
            metadata=(Object | None, None),
            runtime_id=(str | None, None),
            claim_token=(str | None, None),
        ),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'runner_list',
        _input('ExecutionRunnersInput', include_plugins=(list[str] | None, None), use_cache=(bool, True)),
        ItemsOutput,
    ),
    _runner_admin(
        'runtime_register',
        _input(
            'ExecutionRegisterRuntimeInput',
            **RuntimeFields,
            display_name=(str | None, None),
            endpoint=(str | None, None),
            version=(str | None, None),
        ),
        RuntimeOutput,
        side_effect=True,
    ),
    _runner_admin(
        'runtime_heartbeat',
        _input('ExecutionRuntimeHeartbeatInput', **RuntimeFields),
        RuntimeOutput,
        side_effect=True,
    ),
    _runner_admin(
        'runtime_list',
        _input(
            'ExecutionRuntimesInput',
            statuses=(list[str] | None, None),
            labels=(Object | None, None),
            cursor=(str | None, None),
            limit=(Positive, 50),
        ),
        PageOutput,
    ),
    _runner_admin(
        'runtime_reconcile',
        _input('ExecutionRuntimeReconcileInput', stale_after_seconds=(float | None, None)),
        JSONOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_stats',
        _input(
            'ExecutionRunStatsInput',
            runner_id=(str | None, None),
            start_time=(int | float | None, None),
            end_time=(int | float | None, None),
        ),
        JSONOutput,
    ),
    _runner_admin('runtime_stats', Empty, JSONOutput),
    _runner_admin(
        'runner_stats',
        _input(
            'ExecutionRunnerStatsInput',
            start_time=(int | float | None, None),
            end_time=(int | float | None, None),
            limit=(Positive, 50),
        ),
        ItemsOutput,
    ),
    _runner_admin(
        'run_claim',
        _input(
            'ExecutionClaimRunInput',
            runtime_id=(Text, ...),
            lease_seconds=(Positive, 60),
            queue_name=(str | None, None),
            runner_ids=(list[str] | None, None),
        ),
        JSONOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_renew_claim',
        _input('ExecutionRenewClaimInput', **ClaimFields, lease_seconds=(Positive, 60)),
        RunOutput,
        side_effect=True,
    ),
    _runner_admin(
        'run_release_claim',
        _input(
            'ExecutionReleaseClaimInput',
            **ClaimFields,
            reason=(str | None, None),
            status_reason=(str | None, None),
            status=(Text, 'queued'),
        ),
        RunOutput,
        side_effect=True,
    ),
    ExecutionOperation(
        'list_application_operations',
        Empty,
        _output(
            'ExecutionListApplicationOperationsOutput',
            operations=(list[JsonValue], ...),
            domains=(list[JsonValue], ...),
        ),
        'plugin_or_run',
        False,
    ),
    ExecutionOperation(
        'call_application_operation',
        _input(
            'ExecutionCallApplicationOperationInput',
            operation_id=(Text, ...),
            model_selected=(bool, False),
            arguments=(Object, {}),
        ),
        _output(
            'ExecutionCallApplicationOperationOutput',
            ok=(bool, ...),
            result=(JsonValue | None, None),
            error=(Object | None, None),
        ),
        'plugin_or_run',
        True,
    ),
)

_BY_ID = {operation.operation_id: operation for operation in EXECUTION_OPERATIONS}


class ExecutionAPI:
    """Invoke Host APIs with trusted installation/run capabilities, without a transport."""

    def __init__(self, ap: Any, handler: Any = None):
        self.ap = ap
        self._handler = handler

    def operations(self) -> tuple[ExecutionOperation, ...]:
        return EXECUTION_OPERATIONS

    def catalog(self) -> list[dict[str, Any]]:
        return [operation.as_dict() for operation in self.operations()]

    def workflow_catalog(self) -> list[dict[str, Any]]:
        """What a running workflow may invoke; ids it shares with plugins do the same thing."""
        from .workflow_operations import WORKFLOW_HANDLERS

        return [operation.as_dict() for operation, _ in WORKFLOW_HANDLERS.values()]

    def _admission_scope(self, context: ExecutionAPIContext, operation: ExecutionOperation):
        if context.run_id is not None or not operation.shared_admission:
            return contextlib.nullcontext()

        from langbot_plugin.api.proxies.invocation import current_audit_correlation

        # A rejected correlation finalizes its audit on entry. Leave even an
        # expired parent to audit_action so that failure is recorded as usual.
        try:
            if current_audit_correlation() is not None:
                return contextlib.nullcontext()
        except RuntimeError:
            return contextlib.nullcontext()
        manager = getattr(self.ap, 'persistence_mgr', None)
        if not callable(getattr(type(manager), 'tenant_uow', None)):
            return contextlib.nullcontext()
        # A nested UoW marks the caller's transaction rollback-only on a caught
        # denial. Existing sessions already share the placement and grant reads.
        if manager.current_session() is not None:
            return contextlib.nullcontext()
        return manager.tenant_uow(context.binding.workspace_uuid)

    @contextlib.asynccontextmanager
    async def _invocation(self, operation_id: str, context: ExecutionAPIContext, payload: dict, *, streaming: bool):
        operation = _BY_ID.get(operation_id)
        if operation is None:
            _fail('unknown_operation', f'Unknown execution operation: {operation_id}', 404)
        if operation.streaming != streaming:
            _fail('invalid_input', 'Use stream for streaming operations and invoke for unary operations')
        if not isinstance(context, ExecutionAPIContext) or not isinstance(context.binding, InstallationBinding):
            _fail('invalid_authentication', 'A trusted installation binding is required', 401)
        if context.run_id is not None and (not isinstance(context.run_id, str) or not context.run_id.strip()):
            if context.from_handler and operation.scope == 'run':
                _fail('permission_denied', 'run_id is required', 400)
            _fail('invalid_authentication', 'The trusted run ID is invalid', 401)
        if context.run_id is None and operation.scope == 'run':
            if context.from_handler:
                _fail('permission_denied', 'run_id is required', 400)
            _fail('permission_denied', 'This operation requires a trusted run context', 403)
        try:
            data = operation.input_type.host_payload(payload, context)
        except ValidationError:
            _fail('invalid_input', f'Input does not match {operation.input_type.__name__}')
        handler = self._handler or getattr(getattr(self.ap, 'plugin_connector', None), 'handler', None)
        if handler is None or (
            operation.action not in handler.actions and operation.action not in getattr(handler, '_raw_actions', {})
        ):
            _fail('application_error', 'The execution Host does not provide this operation', 503)
        try:
            handler.validate_inbound_action_context(operation.action, context.binding)
        except (TypeError, ValueError):
            _fail('invalid_authentication', 'Invalid installation binding', 401)
        token = handler._current_action_context.set(context.binding)
        try:
            async with handler._tenant_action_scope(context.binding), contextlib.AsyncExitStack() as audit:
                async with self._admission_scope(context, operation):
                    if context.from_handler:
                        _, identity = await handler._require_plugin_action_context()
                        await handler._require_active_action_context(context.binding)
                    else:
                        try:
                            _, identity = await handler._require_plugin_action_context()
                            await handler._require_active_action_context(context.binding)
                        except (TypeError, ValueError):
                            _fail('permission_denied', 'Installation binding is invalid or stale', 403)
                    trusted_plugin_identity = f'{identity.plugin_author}/{identity.plugin_name}'
                    if context.claimed_identity is not None and context.claimed_identity != trusted_plugin_identity:
                        _fail(
                            'permission_denied', 'Caller plugin identity does not match the installation binding', 403
                        )
                    if context.run_id is not None:
                        if 'query_id' in data or 'query_uuid' in data:
                            _fail('invalid_input', 'A run context supplies its own query identity')
                        from ...agent.runner.session_registry import get_session_registry
                        from ...plugin.agent_run_support import _load_persistent_agent_run_session

                        session = await get_session_registry().get(context.run_id)
                        if session is None and operation.allow_persistent_authorization:
                            session = await _load_persistent_agent_run_session(
                                context.run_id, self.ap, operation.action
                            )
                        if (
                            session is None
                            or session['authorization'].get('workspace_id') != context.binding.workspace_uuid
                            or session.get('plugin_identity') != trusted_plugin_identity
                        ):
                            _fail('permission_denied', 'Run does not belong to this installation Workspace', 403)
                        data['run_id'] = context.run_id
                    data['caller_plugin_identity'] = trusted_plugin_identity
                    from .plugin_permissions import authorize_action
                    from .plugin_audit import audit_action

                    await audit.enter_async_context(
                        audit_action(self.ap, context.binding, operation.action, side_effect=operation.side_effect)
                    )
                    with perf.span('execution.authorize', run_id=context.run_id, operation=operation.action):
                        await authorize_action(self.ap, context.binding, operation.action, data)

                action_handler = getattr(handler, '_raw_actions', {}).get(
                    operation.action, handler.actions[operation.action]
                )
                from ...telemetry import usage

                retrieval_origin = 'plugin'
                if context.run_id is not None:
                    processor_type = session['authorization'].get('processor_type')
                    retrieval_origin = 'pipeline' if processor_type == 'pipeline' else 'agent'
                usage_token = usage.origin.set(retrieval_origin)
                try:
                    yield operation, action_handler, data
                finally:
                    usage.origin.reset(usage_token)
        finally:
            handler._current_action_context.reset(token)

    @staticmethod
    def _result(operation: ExecutionOperation, response: Any) -> dict:
        if not isinstance(response, ActionResponse):
            _fail('invalid_output', 'Execution Host returned an invalid response', 500)
        if response.code != 0:
            details = operation.error_details(response.data) if operation.error_details else None
            raise ApplicationAPIException(ApplicationAPIError('application_error', response.message, 400, details))
        try:
            result = operation.output_adapter.validate_python(response.data, strict=True)
            return result.model_dump(mode='json')
        except ValidationError:
            _fail('invalid_output', f'Output does not match {operation.action}', 500)

    @contextlib.asynccontextmanager
    async def _workflow_scope(self, context: WorkflowExecutionContext):
        """Fence a stale placement and bind the Workspace's database scope."""
        execution = context.execution
        binding = await self.ap.workspace_service.get_execution_binding(
            execution.workspace_uuid, expected_generation=execution.placement_generation
        )
        if binding.instance_uuid != execution.instance_uuid:
            _fail('permission_denied', 'Workspace belongs to a different instance', 403)
        async with self.ap.persistence_mgr.tenant_scope(execution.workspace_uuid):
            yield

    async def _invoke_workflow(self, operation_id: str, context: WorkflowExecutionContext, payload: dict) -> dict:
        from .workflow_operations import WORKFLOW_HANDLERS

        operation, handler = WORKFLOW_HANDLERS.get(operation_id, (None, None))
        if operation is None:
            _fail('unknown_operation', f'Workflows cannot use {operation_id}', 404)
        try:
            data = operation.input_type.model_validate(payload)
        except ValidationError as exc:
            fields = ', '.join('.'.join(map(str, item['loc'])) for item in exc.errors(include_input=False))
            _fail('invalid_input', f'Invalid fields: {fields}')
        async with self._workflow_scope(context):
            # The step that asked shows what went wrong, so domain errors pass through.
            result = await handler(self.ap, context, data)
        try:
            return operation.output_adapter.validate_python(result or {}, strict=True).model_dump(mode='json')
        except ValidationError:
            _fail('invalid_output', f'Output does not match {operation.action}', 500)

    async def invoke_runtime(self, operation: str, session: dict, payload: dict):
        """Invoke only live, run-scoped Host operations for an authenticated edge peer."""
        from ...agent.runner.session_registry import get_session_registry
        from ...pipeline.pool import get_query_execution_context
        from .runtime_operations import invoke

        run_id = session['run_id']
        registry = get_session_registry()
        if not session['runner_id'].startswith('runtime:') or await registry.get(run_id) is not session:
            raise PermissionError('No live runtime session')
        execution = get_query_execution_context(session['execution_query'])
        auth = session['authorization']
        if not execution.workspace_uuid or execution.workspace_uuid != auth['workspace_id']:
            raise PermissionError('Run execution scope changed')
        await registry.update_activity(run_id)
        result = await invoke(self.ap, execution, session, operation, payload)
        if await registry.get(run_id) is not session:
            raise PermissionError('Run ended during access')
        return result

    async def invoke(
        self,
        operation_id: str,
        context: ExecutionAPIContext | WorkflowExecutionContext,
        payload: dict | None = None,
    ) -> dict:
        if isinstance(context, WorkflowExecutionContext):
            return await self._invoke_workflow(operation_id, context, {} if payload is None else payload)
        try:
            with perf.span(
                'execution.invoke',
                run_id=getattr(context, 'run_id', None),
                operation=getattr(_BY_ID.get(operation_id), 'operation_id', 'unknown'),
            ):
                async with self._invocation(
                    operation_id, context, {} if payload is None else payload, streaming=False
                ) as call:
                    operation, action, data = call
                    result = action(data)
                    if inspect.isawaitable(result):
                        result = await result
                    return self._result(operation, result)
        except ApplicationAPIException:
            raise
        except Exception:
            if context.from_handler:
                raise
            _fail('application_error', 'Execution operation failed', 500)

    async def stream(self, operation_id: str, context: ExecutionAPIContext, payload: dict | None = None):
        async def produce():
            try:
                async with self._invocation(
                    operation_id, context, {} if payload is None else payload, streaming=True
                ) as call:
                    operation, action, data = call
                    async with contextlib.aclosing(action(data)) as responses:
                        async for response in responses:
                            yield self._result(operation, response)
            except ApplicationAPIException:
                raise
            except Exception:
                if context.from_handler:
                    raise
                _fail('application_error', 'Execution stream failed', 500)

        async with contextlib.aclosing(isolated_stream(produce())) as responses:
            async for response in responses:
                yield response
