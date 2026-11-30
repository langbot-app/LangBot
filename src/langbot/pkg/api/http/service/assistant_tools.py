"""A deliberately small allowlist of management operations; no shell or arbitrary HTTP."""

import contextlib
import copy
import json
from typing import Literal
from uuid import UUID

import sqlalchemy
from pydantic import BaseModel, ConfigDict, Field
from langbot_plugin.api.entities.builtin.resource.tool import LLMTool

from ....entity.persistence.plugin import PluginSetting
from ....workflow import guide
from ...application.contracts import ApplicationAPIException
from ...application.web_operations import FetchInput, RepositoryInput, SearchInput
from ..authz import Permission, require_permission
from . import workflow_builder
from ..context import ExecutionContext
from .assistant_disclosure import (
    PresentSetupPlan,
    WorkspaceCall,
    WorkspaceDescribe,
    WorkspaceSearch,
    workspace_call,
    workspace_describe,
    workspace_search,
)
from .assistant_pages import OpenPage
from .secrets import redact_secrets
from .tenant import require_workspace_uuid


class Arguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


class ListResources(Arguments):
    kind: Literal[
        'models',
        'embedding_models',
        'pipelines',
        'workflows',
        'knowledge_bases',
        'knowledge_engines',
        'plugins',
        'skills',
        'bots',
    ]


#: Canonical resource types, mirrored from the trace service action table. The
#: enum lets the model pick a value that exists instead of guessing a string
#: that matches nothing.
_RESOURCE_TYPES = (
    'bot',
    'adapter',
    'model_provider',
    'llm_model',
    'pipeline',
    'user',
    'workspace',
    'monitoring',
    'webhook',
    'api_key',
    'workspace_settings',
    'member',
    'member_invitation',
    'operation_log',
    'plugin',
    'plugin_page',
    'skill',
    'knowledge_base',
    'mcp_server',
    'runtime',
    'system',
    'resource',
)


class ListOperationLogs(Arguments):
    """Read the Workspace operation trace (owner / admin only)."""

    #: Optional free-text filter is mapped to a substring match so the caller
    #: can name a plugin, an account or a verb ("install") without knowing the
    #: stored action key. Prefer this over ``action`` when unsure of the key.
    search: str | None = Field(default=None, max_length=100)
    #: Exact stored action key, e.g. ``plugin_install`` (see the action list in
    #: the tool description). Only use it when the exact key is known.
    action: str | None = Field(default=None, max_length=64)
    resource_type: str | None = Field(
        default=None,
        max_length=64,
        description='Optional resource type filter. Valid values: ' + ', '.join(_RESOURCE_TYPES) + '.',
    )
    actor: str | None = Field(
        default=None,
        max_length=64,
        description='Optional actor filter: an account UUID or part of the actor name.',
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=50,
        description='Maximum records to return. Keep it small (10-20) for a targeted answer.',
    )


#: Forensics fields the settings panel needs but an answer does not; dropping
#: them keeps a page of records far below the assistant's per-result budget.
_COMPACT_CHANGE_FIELDS = 6
_COMPACT_CHANGE_CHARS = 160


def _brief(value, limit: int = _COMPACT_CHANGE_CHARS):
    """Render a diff value as a bounded string (mirrors the trace service)."""

    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = value if isinstance(value, str) else str(value)
    return text if len(text) <= limit else text[: max(limit - 1, 0)] + '…'


def _compact_operation_records(result: dict) -> dict:
    """Project operation records onto the fields a "who did what" answer needs.

    ``query_logs`` returns the full panel payload -- hash chain, user agent,
    payload details -- which is roughly a kilobyte per row. A whole page of
    those overflows the assistant's per-result budget and arrives as a raw
    truncated preview the model cannot read, which is why an answer can end up
    claiming the data is unavailable. Only the actor, the action, the target,
    the timestamp and the verification verdicts are kept here; the heavy
    forensic columns stay available through the settings panel export.
    """

    def record(row: dict) -> dict:
        changes = [
            {
                'field': change.get('field'),
                'before': _brief(change.get('before')),
                'after': _brief(change.get('after')),
            }
            for change in (row.get('changes') or [])[:_COMPACT_CHANGE_FIELDS]
        ]
        return {
            'id': row.get('id'),
            'created_at': row.get('created_at'),
            'actor': row.get('actor_name') or row.get('actor_account_uuid'),
            'actor_role': row.get('actor_role'),
            'action': row.get('action'),
            'action_i18n_key': row.get('action_i18n_key'),
            'resource_type': row.get('resource_type'),
            'resource_id': row.get('resource_id'),
            'summary': row.get('summary'),
            'changes': changes,
            'outcome': row.get('outcome'),
            'http_method': row.get('http_method'),
            'route': row.get('route'),
            'integrity_ok': row.get('integrity_ok'),
            'chain_ok': row.get('chain_ok'),
            'tampered': row.get('tampered'),
        }

    records = result.get('records') or []
    return {
        'total': result.get('total', len(records)),
        'returned': len(records),
        'tampered_count': result.get('tampered_count', 0),
        'integrity_failed_count': result.get('integrity_failed_count', 0),
        'chain_failed_count': result.get('chain_failed_count', 0),
        'records': [record(row) for row in records],
    }


class WorkflowGuide(Arguments):
    topics: list[str] = Field(
        default_factory=list,
        max_length=12,
        description='Step types (e.g. agent, ask, condition), or events, tools, operations, platform_actions. '
        'Empty for the rules and the list of step types.',
    )
    query: str | None = Field(default=None, max_length=100, description='Narrows events, tools, operations, actions.')


class ReadWorkflow(Arguments):
    workflow_uuid: UUID
    steps: list[str] = Field(default_factory=list, max_length=100, description='Only these step ids; empty for all.')


class WorkflowTest(Arguments):
    start: str | None = Field(default=None, description='Id of the start to run; the first one by default.')
    text: str | None = Field(default=None, max_length=2000)
    session_type: Literal['person', 'group'] = 'person'
    event: dict | None = Field(default=None, description='Fields of the event.')
    args: dict | None = None
    payload: dict | None = None
    memory: dict | None = Field(default=None, description='Remembered values by scope.')
    samples: dict[str, dict] | None = Field(
        default=None,
        description='Stand-in outputs by step id, e.g. {"classify_1": {"branch": "sales"}, "http_1": {"json": {}}}.',
    )


class WorkflowDraft(Arguments):
    # Connections before steps: a draft is shown while it is written.
    workflow_uuid: UUID | None = Field(
        default=None, description='The workflow to write; for a new one, the uuid start_workflow returned.'
    )
    draft: str | None = Field(
        default=None,
        pattern=r'^d\d{1,4}$',
        description='Continue from the draft check_workflow returned: send only what differs from it.',
    )
    remove: list[str] = Field(default_factory=list, max_length=100, description='Ids of steps to remove.')
    edges: list[dict] | None = Field(
        default=None, max_length=300, description='All connections of the result; omit to keep the existing ones.'
    )
    nodes: list[dict] = Field(default_factory=list, max_length=100, description='Steps to add, or to replace by id.')
    settings: list[dict] | None = Field(default=None, max_length=50, description='All settings; omit to keep them.')


class StartWorkflow(Arguments):
    name: str = Field(min_length=1, max_length=100, description="In the user's language.")
    description: str = Field(default='', max_length=1000)
    emoji: str | None = Field(default=None, max_length=16)


class CheckWorkflow(WorkflowDraft):
    name: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    timezone: str | None = Field(default=None, max_length=64)
    tests: list[WorkflowTest] = Field(default_factory=list, max_length=6)


class SaveWorkflow(WorkflowDraft):
    name: str | None = Field(default=None, min_length=1, max_length=100, description='Required for a new workflow.')
    description: str | None = Field(default=None, max_length=1000)
    timezone: str | None = Field(default=None, max_length=64)
    preview: dict | None = Field(default=None, description='Filled in by LangBot; leave it out.')


class PipelineID(Arguments):
    pipeline_uuid: UUID


class EngineID(Arguments):
    plugin_id: str = Field(min_length=3, max_length=255)


class CreatePipeline(Arguments):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default='', max_length=1000)


class ConfigurePipeline(PipelineID):
    model_uuid: UUID
    system_prompt: str = Field(min_length=1, max_length=8000)
    knowledge_base_uuids: list[UUID] = Field(max_length=8)


class CreateKnowledgeBase(CreatePipeline):
    knowledge_engine_plugin_id: str = Field(min_length=3, max_length=255)
    creation_settings: dict = Field(default_factory=dict)
    retrieval_settings: dict = Field(default_factory=dict)


#: Tools that are one operation; their addresses are checked by the service.
WEB_TOOLS = {'web_search': 'web.search', 'web_fetch': 'web.fetch', 'repository_files': 'web.repository.files'}
#: Change something without being confirmed, because nothing depends on it yet.
UNCONFIRMED_WRITES = frozenset({'start_workflow'})

#: Each entry is ``(schema, description, writes, extra_permission)``. ``writes``
#: selects resource.manage vs resource.view; ``extra_permission`` narrows a tool
#: further (e.g. the audit surface needs ``audit.view``, which only the owner
#: and admin hold) and both are enforced identically when listing and calling.
TOOLS = {
    'present_setup_plan': (
        PresentSetupPlan,
        'Pause an IM assistant setup for a compact choice panel. Use only after resource discovery. '
        'Include only decisions that materially change the setup; each field needs real, viable options '
        'and a recommended default. This tool does not create or modify resources.',
        False,
        None,
    ),
    'open_page': (
        OpenPage,
        'Open a page in the browser tab where the user is reading this conversation. Changes nothing. The result says '
        'whether it opened; when it did not, the user gets a button.',
        False,
        None,
    ),
    'web_search': (
        SearchInput,
        'Search the web. Each search costs the user credits: use it when the answer is not in the Workspace or the '
        'conversation, with few, well chosen queries.',
        False,
        Permission.RUNTIME_OPERATE,
    ),
    'web_fetch': (
        FetchInput,
        'Read a public web page, or a file of a public GitHub repository. Only addresses the user gave, search results, '
        'links of pages already read, and files of repositories the user named.',
        False,
        Permission.RUNTIME_OPERATE,
    ),
    'repository_files': (
        RepositoryInput,
        'List the files of a public GitHub repository the user named. Read a file with web_fetch of raw_prefix and its '
        'path.',
        False,
        Permission.RUNTIME_OPERATE,
    ),
    'list_resources': (
        ListResources,
        'List existing Workspace resources. Discover IDs before using them.',
        False,
        None,
    ),
    'get_pipeline': (PipelineID, 'Read a Pipeline configuration with secrets redacted.', False, None),
    'get_knowledge_schema': (EngineID, 'Get the engine creation and retrieval configuration schemas.', False, None),
    'list_operation_logs': (
        ListOperationLogs,
        'Search the Workspace operation trace (who changed or viewed what, with before/after fields). '
        'Owner and admin only. Always pass a narrow filter instead of dumping everything: use "search" '
        'for a substring such as a plugin name, an account or a verb (e.g. search="LangTARS" or '
        'search="install"); use the exact "action" key only when known - valid keys include '
        'plugin_install, plugin_uninstall, plugin_config, plugin_view, plugin_upgrade, skill_install, '
        'skill_uninstall, create, update, delete, view, export, execute, debug, publish, member_invite, '
        'member_role_update, member_remove, member_view, settings_update, settings_view, audit_log_view, '
        'pipeline_extensions_update, knowledge_base_update, knowledge_base_delete, mcp_config, mcp_delete. '
        'Combine resource_type and actor to answer "who installed X".',
        False,
        Permission.AUDIT_VIEW,
    ),
    'create_pipeline': (
        CreatePipeline,
        'Create an unconnected Pipeline draft. Requires user confirmation.',
        True,
        None,
    ),
    'configure_pipeline': (
        ConfigurePipeline,
        'Set the local-agent model, system prompt and complete knowledge-base binding list. Requires confirmation.',
        True,
        None,
    ),
    'create_knowledge_base': (
        CreateKnowledgeBase,
        'Create a knowledge base using an installed engine. Read its schema first. Requires confirmation.',
        True,
        None,
    ),
    'workflow_guide': (
        WorkflowGuide,
        'How to write a LangBot workflow: rules, step types with config and examples, and what they can use. '
        'Read it before the first draft.',
        False,
        None,
    ),
    'get_workflow': (
        ReadWorkflow,
        'Read a saved workflow in the form drafts are written in. Secrets show as *** and are kept when sent back.',
        False,
        None,
    ),
    'start_workflow': (
        StartWorkflow,
        'Begin a new workflow: creates an empty one, turned off, and opens it for the user, who then watches it being '
        'built. Needs no confirmation; save_workflow with its uuid does. Not for changing a workflow, and not when an '
        'empty workflow is open already.',
        False,
        Permission.RESOURCE_MANAGE,
    ),
    'check_workflow': (
        CheckWorkflow,
        'Check a draft without saving: errors, warnings and simulated runs of every start. Nothing outside is touched '
        'and no model is called. Use tests with samples to walk the other branches. Fix errors before saving. Returns the '
        'id of the draft: pass it as "draft" to fix it or save it without repeating what stays the same.',
        False,
        Permission.RESOURCE_MANAGE,
    ),
    'save_workflow': (
        SaveWorkflow,
        'Create or change a workflow from a draft. The user sees the steps and confirms. New ones are saved turned off.',
        True,
        None,
    ),
    'workspace_search': (
        WorkspaceSearch,
        'Search granted workspace operations by keyword or domain filter. Returns [{id, summary, risk}].',
        False,
        None,
    ),
    'workspace_describe': (
        WorkspaceDescribe,
        'Get documentation, risk level, and JSON input schema for an authorized operation. Returns {id, description, risk, input_schema}.',
        False,
        None,
    ),
    'workspace_call': (
        WorkspaceCall,
        'Execute an authorized workspace operation. Write and dangerous operations require user confirmation before execution.',
        False,
        None,
    ),
}


def _required_permission(writes: bool, extra: Permission | None) -> Permission:
    """Return the permission a tool needs beyond the base resource verbs."""

    if extra is not None:
        return extra
    return Permission.RESOURCE_MANAGE if writes else Permission.RESOURCE_VIEW


def _authorized(context, name: str) -> bool:
    _schema, _description, writes, extra = TOOLS[name]
    return _required_permission(writes, extra).value in context.workspace.permissions


def validate_call(context, name: str, arguments: dict) -> Arguments:
    if name not in TOOLS:
        raise ValueError('Unknown management tool')
    schema, _, writes, extra = TOOLS[name]
    require_permission(context, _required_permission(writes, extra))
    return schema.model_validate(arguments)


def tool_definitions(context) -> list[LLMTool]:
    return [
        LLMTool(
            name=name,
            human_desc=description,
            description=description,
            parameters=schema.model_json_schema(),
            func=execute_tool,
        )
        for name, (schema, description, _writes, _extra) in TOOLS.items()
        if _authorized(context, name)
    ]


async def expand_draft(ap, context, messages, arguments: dict) -> dict:
    """The whole draft a call means that only says how it differs from a checked one."""
    if not isinstance(arguments, dict) or not arguments.get('draft'):
        return arguments
    wanted = arguments['draft']
    calls = {call['id']: call['function'] for message in messages for call in message.get('tool_calls') or []}
    base = None
    for message in messages:
        function = calls.get(message.get('tool_call_id'))
        if message.get('role') != 'tool' or not function or function['name'] != 'check_workflow':
            continue
        with contextlib.suppress(ValueError):
            result = json.loads(message.get('content') or '{}')
            if isinstance(result, dict) and result.get('draft') == wanted:
                base = json.loads(function['arguments'] or '{}')
    if base is None:
        raise LookupError(f'There is no draft {str(wanted)[:8]!r}. Send the whole draft.')
    removed = [item for item in arguments.get('remove') or [] if isinstance(item, str)]
    nodes = {
        node['id']: node
        for source in (base, arguments)
        for node in source.get('nodes') or []
        if isinstance(node, dict) and isinstance(node.get('id'), str)
    }
    drafted = [item for item in removed if nodes.pop(item, None) is not None]
    workflow_uuid = arguments.get('workflow_uuid') or base.get('workflow_uuid')
    if drafted:
        # A step only the draft has is simply left out; one the workflow has is removed from it.
        stored = await _workflow(ap, context, workflow_uuid) if workflow_uuid else {'graph': {'nodes': []}}
        existing = {node['id'] for node in stored['graph']['nodes']}
        removed = [item for item in removed if item not in drafted or item in existing]
    result = {**arguments, 'workflow_uuid': workflow_uuid, 'nodes': list(nodes.values())}
    del result['draft']
    result['remove'] = list(dict.fromkeys([*(base.get('remove') or []), *removed]))
    for key in ('edges', 'settings', 'timezone'):
        if result.get(key) is None and base.get(key) is not None:
            result[key] = base[key]
    # Added again after having been removed.
    result['remove'] = [item for item in result['remove'] if item not in nodes]
    return result


async def _workflow(ap, context, workflow_uuid):
    workflow = await ap.workflow_service.get_workflow(context, workflow_uuid)
    if workflow is None:
        raise workflow_builder.DraftError('Workflow not found')
    return workflow


async def _draft(ap, context, args):
    stored = await _workflow(ap, context, args['workflow_uuid']) if args.get('workflow_uuid') else None
    if stored is None and not (args.get('name') or '').strip():
        raise workflow_builder.DraftError('A new workflow needs a name')
    return stored, *await workflow_builder.check(ap, context, args, stored)


def _revision(stored):
    return str((stored or {}).get('updated_at') or '')


def untouched(workflow) -> bool:
    """A workflow nobody has put anything into yet."""
    graph = (workflow or {}).get('graph') or {}
    return (
        workflow is not None
        and not workflow.get('is_enabled')
        and len(graph.get('nodes') or []) <= 1
        and not graph.get('edges')
    )


async def start_workflow(ap, context, args: dict, earlier: list[str]) -> dict:
    """An empty workflow to build in; one of this conversation that was left empty is used again."""
    data = {key: args[key] for key in ('name', 'description', 'emoji') if args.get(key)}
    try:
        for workflow_uuid in reversed(earlier):
            if untouched(await ap.workflow_service.get_workflow(context, workflow_uuid)):
                saved = await ap.application_api.execute(
                    'workflow.update', context, {'workflow_uuid': workflow_uuid, 'workflow_data': data}
                )
                break
        else:
            saved = await ap.application_api.execute(
                'workflow.create', context, {'workflow_data': {**data, 'is_enabled': False}}
            )
    except (ValueError, ApplicationAPIException) as exc:
        # A limit of the Workspace, for example.
        return {'error': str(exc)}
    workflow = saved['workflow']
    return {'uuid': workflow['uuid'], 'name': workflow['name']}


async def review_call(ap, context, name: str, arguments: dict) -> tuple[dict, dict | None]:
    """Before anyone is asked to confirm: the arguments to show, or why it cannot work."""
    if name != 'save_workflow':
        return arguments, None
    args = validate_call(context, name, arguments).model_dump(mode='json')
    try:
        stored, graph, issues = await _draft(ap, context, args)
    except (ValueError, ApplicationAPIException) as exc:
        return arguments, {'error': str(exc)}
    if workflow_builder.errors(issues):
        return arguments, {'error': 'The draft has errors', 'issues': workflow_builder.errors(issues)}
    shown = {
        **workflow_builder.preview(graph, None if untouched(stored) else stored),
        'name': args.get('name') or stored['name'],
        'updates': stored is not None and not untouched(stored),
        'is_enabled': bool(stored and stored.get('is_enabled')),
        'base': _revision(stored),
    }
    return {**arguments, 'preview': shown}, None


async def _save_workflow(ap, context, args):
    stored, graph, issues = await _draft(ap, context, args)
    if workflow_builder.errors(issues):
        return {'error': 'The draft has errors', 'issues': workflow_builder.errors(issues)}
    if args.get('preview') and args['preview'].get('base') != _revision(stored):
        return {'error': 'The workflow changed in the meantime. Read it again and propose the change anew.'}
    data = {
        'graph': graph,
        **{key: args[key] for key in ('name', 'description', 'timezone') if args.get(key) is not None},
    }
    if stored is None:
        saved = await ap.application_api.execute(
            'workflow.create', context, {'workflow_data': {**data, 'is_enabled': False}}
        )
    else:
        saved = await ap.application_api.execute(
            'workflow.update', context, {'workflow_uuid': stored['uuid'], 'workflow_data': data}
        )
    workflow = saved['workflow']
    return {
        'uuid': workflow['uuid'],
        'name': workflow['name'],
        'is_enabled': workflow['is_enabled'],
        'url': f'/home/workflows?id={workflow["uuid"]}',
        'warnings': [item for item in issues if item['severity'] != 'error'],
        'secrets_to_fill_in': [
            item.get('key')
            for item in graph.get('settings') or []
            if item.get('type') == 'secret' and not item.get('value')
        ],
    }


async def execute_tool(ap, context, name: str, arguments: dict):
    args = validate_call(context, name, arguments).model_dump(mode='json')
    if name in WEB_TOOLS:
        try:
            return await ap.application_api.execute(WEB_TOOLS[name], context, args)
        except ApplicationAPIException as exc:
            return {'error': str(exc.error.message), 'code': exc.error.code}
    if name == 'workspace_search':
        return workspace_search(
            ap,
            context,
            query=args.get('query'),
            domain=args.get('domain'),
            limit=args.get('limit', 10),
        )
    if name == 'workspace_describe':
        return workspace_describe(
            ap,
            context,
            operation_id=args['operation_id'],
        )
    if name == 'workspace_call':
        return await workspace_call(
            ap,
            context,
            operation_id=args['operation_id'],
            arguments=args.get('arguments'),
        )
    if name == 'workflow_guide':
        if not args['topics']:
            return guide.overview()
        return {topic: await workflow_builder.topic(ap, context, topic, args['query']) for topic in args['topics']}
    if name == 'get_workflow':
        workflow = await _workflow(ap, context, args['workflow_uuid'])
        return await workflow_builder.compact_graph(ap, context, workflow, set(args['steps']))
    if name == 'check_workflow':
        try:
            stored = await _workflow(ap, context, args['workflow_uuid']) if args['workflow_uuid'] else None
            graph, issues = await workflow_builder.check(ap, context, args, stored)
        except (ValueError, ApplicationAPIException) as exc:
            return {'ok': False, 'error': str(exc)}
        return {
            'ok': not workflow_builder.errors(issues),
            'issues': issues,
            'runs': await workflow_builder.dry_runs(ap, context, graph, issues, args['tests']),
        }
    if name == 'save_workflow':
        return await _save_workflow(ap, context, args)
    if name == 'list_resources':
        if args['kind'] == 'skills':
            skills = await ap.skill_service.list_skills(context)
            fields = ('name', 'display_name', 'description', 'revision')
            return {
                'total': len(skills),
                'items': redact_secrets([{key: skill[key] for key in fields if key in skill} for skill in skills]),
            }
        if args['kind'] == 'plugins':
            result = await ap.persistence_mgr.execute_async(
                sqlalchemy.select(
                    PluginSetting.plugin_author,
                    PluginSetting.plugin_name,
                    PluginSetting.enabled,
                    PluginSetting.install_source,
                ).where(PluginSetting.workspace_uuid == require_workspace_uuid(context))
            )
            resources = [dict(row) for row in result.mappings().all()]
            return {'total': len(resources), 'items': resources}
        readers = {
            'models': getattr(ap.llm_model_service, 'get_llm_models', None)
            if hasattr(ap, 'llm_model_service')
            else None,
            'embedding_models': getattr(ap.embedding_models_service, 'get_embedding_models', None)
            if hasattr(ap, 'embedding_models_service')
            else None,
            'pipelines': getattr(ap.pipeline_service, 'get_pipelines', None)
            if hasattr(ap, 'pipeline_service')
            else None,
            'workflows': getattr(ap.workflow_service, 'get_workflows', None)
            if hasattr(ap, 'workflow_service')
            else None,
            'knowledge_bases': getattr(ap.knowledge_service, 'get_knowledge_base_summaries', None)
            if hasattr(ap, 'knowledge_service')
            else None,
            'knowledge_engines': getattr(ap.knowledge_service, 'list_knowledge_engines', None)
            if hasattr(ap, 'knowledge_service')
            else None,
            'bots': getattr(ap.bot_service, 'get_bots', None) if hasattr(ap, 'bot_service') else None,
        }
        reader = readers.get(args['kind'])
        resources = await reader(context) if reader else []
        if args['kind'] in ('models', 'embedding_models'):
            resources = [item for item in resources if workflow_builder.callable_model(item)]
            for item in resources:
                provider = item.get('provider')
                if isinstance(provider, dict):
                    item['provider_name'] = provider.get('name')
                    item['provider_uuid'] = provider.get('uuid')
                    item['provider_requester'] = provider.get('requester')
        if args['kind'] != 'knowledge_engines':
            # Lists discover resources; get_pipeline / get_knowledge_schema supply configuration details.
            fields = (
                'uuid',
                'name',
                'description',
                'abilities',
                'knowledge_engine_plugin_id',
                'initialized',
                'is_enabled',
                'adapter',
                'provider_name',
                'provider_uuid',
                'provider_requester',
            )
            resources = [{key: item[key] for key in fields if key in item} for item in resources]
        return {'total': len(resources), 'items': redact_secrets(resources)}
    if name == 'list_operation_logs':
        # Delegates to the operation-trace service, so the assistant shows the
        # same records and tamper verification as the settings panel, then
        # compacts them so a full page still fits the per-result budget.
        result = await ap.workspace_settings_service.query_logs(
            context.workspace_uuid,
            limit=args['limit'],
            search=args['search'],
            action=args['action'],
            resource_type=args['resource_type'],
            actor_account_uuid=args['actor'],
        )
        compact = _compact_operation_records(result)
        # Echo the applied filters so the model can see why a result is empty
        # and widen a filter instead of repeating an empty targeted query.
        compact['query'] = {key: args[key] for key in ('search', 'action', 'resource_type', 'actor') if args.get(key)}
        return compact
    if name == 'get_pipeline':
        return await ap.pipeline_service.get_pipeline(context, args['pipeline_uuid'])
    if name == 'get_knowledge_schema':
        return {
            'creation': await ap.knowledge_service.get_engine_creation_schema(context, args['plugin_id']),
            'retrieval': await ap.knowledge_service.get_engine_retrieval_schema(context, args['plugin_id']),
        }
    if name == 'create_pipeline':
        args['extensions_preferences'] = {
            'enable_all_plugins': False,
            'enable_all_mcp_servers': False,
            'enable_all_skills': False,
            'plugins': [],
            'mcp_servers': [],
            'skills': [],
            'mcp_resources': [],
        }
        resource_id = await ap.pipeline_service.create_pipeline(context, args)
        return {'uuid': resource_id, 'url': f'/home/pipelines?id={resource_id}', 'configured': False}
    if name == 'configure_pipeline':
        pipeline = await ap.pipeline_service.get_pipeline(context, args['pipeline_uuid'], include_secret=True)
        if pipeline is None:
            raise ValueError('Pipeline not found')
        await ap.model_mgr.get_model_by_uuid(ExecutionContext.from_request(context), args['model_uuid'])
        for kb_id in args['knowledge_base_uuids']:
            if await ap.knowledge_service.get_knowledge_base(context, kb_id) is None:
                raise ValueError('Knowledge base not found')
        config = copy.deepcopy(pipeline['config'])
        runner_id = 'plugin:langbot-team/LocalAgent/default'
        ai = config.get('ai') if isinstance(config.get('ai'), dict) else {}
        runner = ai.get('runner') if isinstance(ai.get('runner'), dict) else {}
        runner_configs = ai.get('runner_config') if isinstance(ai.get('runner_config'), dict) else {}
        local = runner_configs.get(runner_id) if isinstance(runner_configs.get(runner_id), dict) else {}
        model = local.get('model') if isinstance(local.get('model'), dict) else {}
        local['model'] = {
            'primary': args['model_uuid'],
            'fallbacks': model.get('fallbacks') if isinstance(model.get('fallbacks'), list) else [],
            'reasoning': model.get('reasoning') if isinstance(model.get('reasoning'), dict) else {},
        }
        local['prompt'] = [{'role': 'system', 'content': args['system_prompt']}]
        local['knowledge-bases'] = args['knowledge_base_uuids']
        # 4.11 shape: ai.runner.id + ai.runner_config[id]; legacy keys are dropped.
        ai['runner'] = {'id': runner_id, 'expire-time': runner.get('expire-time', 0)}
        ai['runner_config'] = {**runner_configs, runner_id: local}
        ai.pop('local-agent', None)
        config['ai'] = ai
        update = {'config': config}
        prefs = pipeline.get('extensions_preferences')
        if isinstance(prefs, dict) and prefs.get('enable_all_plugins') is False:
            plugins = prefs.get('plugins') if isinstance(prefs.get('plugins'), list) else []
            entry = {'author': 'langbot-team', 'name': 'LocalAgent'}
            if not any(
                isinstance(p, dict) and p.get('author') == entry['author'] and p.get('name') == entry['name']
                for p in plugins
            ):
                update['extensions_preferences'] = {**prefs, 'plugins': [*plugins, entry]}
        await ap.pipeline_service.update_pipeline(context, args['pipeline_uuid'], update)
        return {'uuid': args['pipeline_uuid'], 'url': f'/home/pipelines?id={args["pipeline_uuid"]}'}
    if name == 'create_knowledge_base':
        resource_id = await ap.knowledge_service.create_knowledge_base(context, args)
        return {'uuid': resource_id, 'url': f'/home/knowledge?id={resource_id}'}
    raise ValueError(f'Unknown management tool: {name}')
