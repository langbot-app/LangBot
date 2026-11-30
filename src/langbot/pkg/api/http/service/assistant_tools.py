"""Meta-tools for discovering and invoking authorized Workspace operations."""

from langbot_plugin.api.entities.builtin.resource.tool import LLMTool

from ...application.granted_operations import granted_operation
from ..authz import Permission, has_permission, require_permission
from .assistant_disclosure import (
    Arguments,
    PresentSetupPlan,
    WorkspaceCall,
    WorkspaceDescribe,
    WorkspaceSearch,
    workspace_call,
    workspace_describe,
    workspace_search,
)


TOOLS = {
    'present_setup_plan': (
        PresentSetupPlan,
        'Pause an IM assistant setup for a compact choice panel. Use only after resource discovery. '
        'Include only decisions that materially change the setup; each field needs real, viable options '
        'and a recommended default. This tool does not create or modify resources.',
    ),
    'workspace_search': (
        WorkspaceSearch,
        'Search granted workspace operations by keyword or domain filter. Returns [{id, summary, risk}].',
    ),
    'workspace_describe': (
        WorkspaceDescribe,
        'Get documentation, risk level, and JSON input schema for an authorized operation. Returns {id, description, risk, input_schema}.',
    ),
    'workspace_call': (
        WorkspaceCall,
        'Execute an authorized workspace operation. Write and dangerous operations require user confirmation before execution.',
    ),
}


def validate_call(context, name: str, arguments: dict) -> Arguments:
    if name not in TOOLS:
        raise ValueError('Unknown management tool')
    require_permission(context, Permission.RESOURCE_VIEW)
    return TOOLS[name][0].model_validate(arguments)


def validate_proposal(ap, context, name: str, arguments: dict):
    args = validate_call(context, name, arguments)
    if isinstance(args, WorkspaceCall):
        spec = granted_operation(ap, context, args.operation_id, consumer='assistant')
        if spec is None:
            raise ValueError('Unknown or unauthorized operation')
        spec.input_type.model_validate({k: v for k, v in args.arguments.items() if k != 'include_secret'})


def tool_definitions(context) -> list[LLMTool]:
    if not has_permission(context, Permission.RESOURCE_VIEW):
        return []
    return [
        LLMTool(
            name=name,
            human_desc=description,
            description=description,
            parameters=schema.model_json_schema(),
            func=execute_tool,
        )
        for name, (schema, description) in TOOLS.items()
    ]


async def execute_tool(ap, context, name: str, arguments: dict):
    args = validate_call(context, name, arguments).model_dump(mode='json')
    if name == 'workspace_search':
        return workspace_search(ap, context, **args)
    if name == 'workspace_describe':
        return workspace_describe(ap, context, **args)
    if name == 'workspace_call':
        return await workspace_call(ap, context, **args)
    raise ValueError('Setup plans require an interactive choice')
