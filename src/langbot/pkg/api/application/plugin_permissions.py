"""Installation-scoped plugin declarations, grants and request identities."""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy
from langbot_plugin.api.entities.permissions import PluginPermissions, delegated_tool_sources

from ...entity.persistence.plugin import PluginSetting
from ...persistence.repositories.plugin_settings import installation_row
from ...utils import constants
from ..authz import Permission, has_permission, require_permission
from ..context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from .contracts import ApplicationAPIError, ApplicationAPIException, Operation
from .operation_docs import DOMAINS, get_operation_doc
from .plugin_capabilities import (
    CAPABILITY_PERMISSIONS,
    DANGEROUS_CAPABILITIES,
    COMPATIBILITY_DEFAULT_GRANTS,
    WORKSPACE_ALIAS_CAPABILITIES,
    OPT_IN_CAPABILITIES,
    TOOL_SOURCE_CAPABILITIES,
)
from .tool_grants import validate_grant_change


def fail(code: str, message: str, **details: Any):
    from ...i18n import error_text

    raise ApplicationAPIException(
        ApplicationAPIError(
            code,
            error_text(code, message),
            403 if code == 'permission_denied' else 404 if code == 'not_found' else 400,
            details or None,
        )
    )


async def warn_compatibility(ap, workspace_uuid: str, plugin_id: str) -> None:
    from ...i18n import t
    from ...i18n.workspace import get_workspace_language

    locale = await get_workspace_language(ap, workspace_uuid)
    ap.logger.warning(
        t(
            'Plugin {plugin} has no permission declaration. Review compatibility access in plugin settings.',
            locale=locale,
            plugin=plugin_id,
        )
    )


def _parse_declaration(value) -> PluginPermissions:
    """Standalone Core can still be paired with the last SDK that accepted Parser grants."""
    parsed = PluginPermissions.model_validate(value)
    return parsed.model_copy(
        update={
            'capabilities': [cap for cap in parsed.capabilities if cap != 'knowledge.parser'],
            'workspace_operations': [
                op for op in parsed.workspace_operations if op not in ('knowledge.parser.list', 'knowledge.parser.*')
            ],
        }
    )


def read_declaration(manifest: dict) -> dict | None:
    spec = manifest.get('spec', {})
    if 'permissions' not in spec:
        return None
    return _parse_declaration(spec['permissions']).model_dump(exclude_none=True)


def _catalog_only(declaration: dict | None) -> bool:
    """A standalone '*' offers the public catalog for selection without requesting grants."""
    return declaration is not None and declaration.get('workspace_operations') == ['*']


def _plugin_operation(operation: Operation, *, public_only: bool) -> bool:
    if operation.streaming or (operation.principals is not None and PrincipalType.PLUGIN not in operation.principals):
        return False
    doc = get_operation_doc(operation.operation_id, side_effect=operation.side_effect)
    return doc.exposure == 'all' or (not public_only and operation.principals == frozenset({PrincipalType.PLUGIN}))


def expand_declaration(ap, declaration: dict | None) -> dict:
    if declaration is None:
        return {'workspace_operations': [], 'capabilities': sorted(COMPATIBILITY_DEFAULT_GRANTS)}
    parsed = _parse_declaration(declaration)
    app_api = getattr(ap, 'application_api', None)
    if app_api is None:
        from .api import ApplicationAPI

        app_api = ApplicationAPI(ap)
    operations = app_api._operations
    if _catalog_only(declaration):
        return {
            'workspace_operations': sorted(
                name for name, op in operations.items() if _plugin_operation(op, public_only=True)
            ),
            'capabilities': sorted(set(parsed.capabilities)),
        }
    expanded = set()
    for pattern in parsed.workspace_operations:
        if pattern.endswith('.*') and '*' not in pattern[:-2]:
            # An existing domain wildcard must never acquire delegation authority.
            matching = [
                name
                for name, spec in operations.items()
                if name.startswith(pattern[:-1])
                and not name.startswith('agent.delegation.')
                and spec.include_in_plugin_wildcard
            ]
            if not matching:
                fail('invalid_input', 'Unknown workspace operation domain', invalid_operations=[pattern])
            expanded.update(matching)
        elif '*' in pattern:
            fail('invalid_input', 'Invalid workspace operation wildcard', invalid_operations=[pattern])
        else:
            expanded.add(pattern)
    for name in sorted(expanded):
        operation = operations.get(name)
        if operation is None or not _plugin_operation(operation, public_only=False):
            fail('invalid_input', 'Invalid plugin workspace operation', invalid_operations=[name])
    return {'workspace_operations': sorted(expanded), 'capabilities': sorted(set(parsed.capabilities))}


def effective_grants(ap, setting) -> dict:
    declaration = expand_declaration(ap, setting.permission_declaration)
    grants = setting.permission_grants
    if grants is None:
        grants = {'workspace_operations': [], 'capabilities': sorted(COMPATIBILITY_DEFAULT_GRANTS)}
    return {
        key: sorted(set(grants.get(key, ())) & set(declaration[key]))
        for key in ('workspace_operations', 'capabilities')
    }


def permission_status(ap, setting) -> dict:
    declaration = expand_declaration(ap, setting.permission_declaration)
    snapshot = setting.permission_snapshot
    return {
        'compatibility_mode': setting.permission_declaration is None,
        'pending_confirmation': snapshot is None
        or any(set(declaration[key]) - set(snapshot.get(key, ())) for key in declaration),
    }


async def workspace_operation_grants(ap, context) -> dict[str, list[str]]:
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(PluginSetting).where(PluginSetting.workspace_uuid == context.workspace_uuid)
    )
    grants = {}
    for row in result:
        setting = row[0] if isinstance(row[0], PluginSetting) else PluginSetting(**dict(row._mapping))
        grants[f'{setting.plugin_author}/{setting.plugin_name}'] = (
            effective_grants(ap, setting)['workspace_operations'] if setting.enabled else []
        )
    return grants


async def load_schedule_installation(ap, workspace_uuid: str, installation_uuid: str) -> tuple[PluginSetting, dict]:
    """Resolve current creator grants and only mutually opted-in tool sources."""
    try:
        setting = await load_installation(ap, workspace_uuid, installation_uuid)
    except ApplicationAPIException as exc:
        raise PermissionError('Schedule installation unavailable') from exc
    grants = effective_grants(ap, setting)
    if 'schedule.plugin_tools' in grants['capabilities'] and isinstance(setting.config, dict):
        choices = delegated_tool_sources(setting.config.get('delegated_plugin_tools'))
        if choices:
            targets = await ap.persistence_mgr.execute_async(
                sqlalchemy.select(
                    PluginSetting.plugin_author, PluginSetting.plugin_name, PluginSetting.permission_declaration
                ).where(
                    PluginSetting.workspace_uuid == workspace_uuid,
                    PluginSetting.enabled.is_(True),
                    PluginSetting.tombstoned_at.is_(None),
                    PluginSetting.installation_uuid != installation_uuid,
                    PluginSetting.plugin_name.in_({owner.split('/')[1] for owner in choices.values()}),
                )
            )
            grants['delegated_tools'] = {
                tool: f'{author}/{name}'
                for author, name, declaration in targets
                for tool in (declaration or {}).get('scheduled_tools') or ()
                if choices.get(tool) == f'{author}/{name}'
            }
    return setting, grants


async def load_installation(ap, workspace_uuid: str, installation_uuid: str, *, enabled_only: bool = False):
    """Read current installation state. Only the enabled field is available in the narrow projection."""
    row = await installation_row(ap.persistence_mgr, workspace_uuid, installation_uuid, enabled_only=enabled_only)
    if row is None:
        fail('not_found', 'Plugin installation not found')
    if isinstance(row[0], PluginSetting):
        return row[0]
    if enabled_only:
        return row
    return PluginSetting(**dict(row._mapping))


async def installation_context(ap, binding, *, run_id: str | None = None) -> RequestContext:
    setting = await load_installation(ap, binding.workspace_uuid, binding.installation_uuid)
    if not setting.enabled:
        fail('permission_denied', 'Plugin installation is not enabled')
    if setting.runtime_revision != binding.runtime_revision or setting.artifact_digest != binding.artifact_digest:
        fail('permission_denied', 'Plugin installation binding is stale')
    return installation_request(ap, binding, binding.installation_uuid, effective_grants(ap, setting), run_id=run_id)


def installation_request(ap, binding, installation_uuid, grants, *, run_id=None):
    permissions = {ap.application_api._operations[name].permission for name in grants['workspace_operations']}
    for capability in grants['capabilities']:
        permissions.update(CAPABILITY_PERMISSIONS[capability])
    return RequestContext(
        instance_uuid=binding.instance_uuid,
        placement_generation=binding.placement_generation,
        request_id=str(uuid.uuid4()),
        auth_type='plugin',
        principal=PrincipalContext(
            principal_type=PrincipalType.PLUGIN,
            installation_uuid=installation_uuid,
            run_id=run_id,
        ),
        workspace=WorkspaceContext(binding.workspace_uuid, None, None, frozenset(permissions)),
        allowed_operation_ids=frozenset(grants['workspace_operations']),
    )


async def authorize_action(ap, binding, action: str, data: dict) -> None:
    from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction
    from .plugin_capabilities import ACTION_CAPABILITIES, APPLICATION_ACTIONS, BINARY_STORAGE_ACTIONS, CONTEXT_ACTIONS

    # Context APIs still check the live installation on every call. They do
    # not consume the configuration, manifest or grant documents.
    context_only = action in CONTEXT_ACTIONS or action in APPLICATION_ACTIONS
    setting = await load_installation(ap, binding.workspace_uuid, binding.installation_uuid, enabled_only=context_only)
    if not setting.enabled:
        fail('permission_denied', 'Plugin installation is not enabled')
    if context_only:
        return
    if data.get('bot_uuid') == constants.WEBSOCKET_PROXY_BOT_UUID:
        # The debug proxy bot is in-memory only and never has a ``bots`` row;
        # it is available exactly when this Workspace has a live proxy.
        if not ap.platform_mgr.has_websocket_proxy_bot(binding.workspace_uuid):
            fail('permission_denied', 'Bot is not available in this Workspace')
    elif data.get('bot_uuid'):
        from ...entity.persistence.bot import Bot

        result = await ap.persistence_mgr.execute_async(
            sqlalchemy.select(Bot.uuid).where(
                Bot.uuid == data['bot_uuid'], Bot.workspace_uuid == binding.workspace_uuid
            )
        )
        if result.first() is None:
            fail('permission_denied', 'Bot is not available in this Workspace')
    if action == PluginToRuntimeAction.CALL_PLATFORM_API.value and data.get('run_id') and data.get('context_tool'):
        from ...agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

        definition = PLATFORM_TOOLS_BY_NAME.get(data['context_tool'])
        if definition is not None and definition.scope == 'event':
            return
    capability = ACTION_CAPABILITIES.get(action)
    if action == PluginToRuntimeAction.CALL_PLATFORM_API.value and data.get('action') == 'send_message':
        capability = 'bot.message.send'
    if action == PluginToRuntimeAction.LIST_TOOLS.value:
        if not set(effective_grants(ap, setting)['capabilities']) & {'plugin_tools', 'mcp', 'sandbox'}:
            fail('permission_denied', 'No tool capabilities have been granted')
        return
    if action in BINARY_STORAGE_ACTIONS:
        capability = 'storage.workspace' if data.get('owner_type') == 'workspace' else 'storage.plugin'
    if action in {PluginToRuntimeAction.CALL_TOOL.value, PluginToRuntimeAction.GET_TOOL_DETAIL.value}:
        if data.get('run_id'):
            from ...agent.runner.knowledge_tools import LOOKUP, TOOL_NAME, frozen_tool
            from ...agent.runner.session_registry import get_session_registry

            if data.get('tool_name') in (TOOL_NAME, LOOKUP):
                session = await get_session_registry().get(data['run_id'])
                operation = 'call' if action == PluginToRuntimeAction.CALL_TOOL.value else 'detail'
                if frozen_tool(session, operation, data['tool_name']):
                    granted = effective_grants(ap, setting)['capabilities']
                    if 'knowledge.read' not in granted:
                        fail('permission_denied', 'Knowledge access is no longer granted')
                    params = data.get('parameters')
                    if (
                        data['tool_name'] == LOOKUP
                        and isinstance(params, dict)
                        and params.get('action') == 'search'
                        and 'models.invoke' not in granted
                    ):
                        ranker = session['authorization']['knowledge_config'].get('rerank-model')
                        if (
                            ranker
                            and ranker != '__none__'
                            and get_session_registry().is_resource_allowed(session, 'model', ranker, 'rerank')
                        ):
                            fail('permission_denied', 'Reranking is no longer granted')
                    # The handler must validate the active run, caller and frozen source.
                    data.pop('_permission_tool_source', None)
                    return
        execution = ap.plugin_connector._runtime_handler()._execution_context(binding)
        catalog = await ap.tool_mgr.get_resolved_tool_catalog(execution, include_mcp_resource_tools=True)
        tool = next((item for item in catalog if item['name'] == data.get('tool_name')), None)
        if tool is None and data.get('run_id'):
            from ...agent.runner.platform_tools import PLATFORM_TOOLS_BY_NAME

            definition = PLATFORM_TOOLS_BY_NAME.get(data.get('tool_name'))
            if definition is not None:
                if definition.scope == 'event':
                    return
                capability = 'bot.message.send' if definition.api == 'send_message' else 'bot.platform_api'
                if capability not in effective_grants(ap, setting)['capabilities']:
                    deny_capability(capability)
                data['_permission_tool_source'] = {'source': 'platform', 'source_id': definition.name}
                return
        if tool is None:
            fail('not_found', 'Tool not found')
        capability = TOOL_SOURCE_CAPABILITIES.get(tool['source'])
        data['_permission_tool_source'] = {key: tool[key] for key in ('source', 'source_id') if key in tool}
    if capability is None:
        fail('permission_denied', 'Plugin action has no capability mapping')
    if capability not in effective_grants(ap, setting)['capabilities']:
        deny_capability(capability)


def deny_capability(capability: str):
    # Name the capability: Runner failures only surface this message, and the
    # user has to find it under Plugin permissions to grant it.
    fail(
        'permission_denied',
        f'Plugin capability has not been granted: {capability}. Grant it under Plugin permissions on the Plugins page.',
        denied_capabilities=[capability],
    )


def describe_permissions(ap, context, setting) -> dict:
    declaration = expand_declaration(ap, setting.permission_declaration)
    grants = effective_grants(ap, setting)
    snapshot = setting.permission_snapshot
    can_grant = context.principal.principal_type in {
        PrincipalType.ACCOUNT,
        PrincipalType.SUPPORT_ADMIN,
        PrincipalType.API_KEY,
    }
    rows = []
    domains = set()
    for category, names in declaration.items():
        for name in names:
            extra = {}
            if category == 'workspace_operations':
                spec = ap.application_api._operations[name]
                required = frozenset({spec.permission})
                doc = get_operation_doc(name, side_effect=spec.side_effect)
                risk = doc.risk
                label = doc.label
                extra = {'domain': doc.domain, 'summary': doc.summary}
                if _catalog_only(setting.permission_declaration):
                    extra['opt_in'] = True
                domains.add(doc.domain)
            else:
                label = None
                if name in OPT_IN_CAPABILITIES:
                    extra['opt_in'] = True
                required = CAPABILITY_PERMISSIONS[name]
                risk = (
                    'dangerous' if name in DANGEROUS_CAPABILITIES else 'write' if name == 'bot.message.send' else 'read'
                )
                if name in WORKSPACE_ALIAS_CAPABILITIES:
                    extra = {'same_as': list(WORKSPACE_ALIAS_CAPABILITIES[name])}
            rows.append(
                {
                    'id': name,
                    'category': category,
                    'label': label,
                    'required_permissions': sorted(required),
                    'risk': risk,
                    'granted': name in grants[category],
                    'grantable': can_grant
                    and has_permission(context, Permission.RESOURCE_MANAGE)
                    and all(has_permission(context, permission) for permission in required),
                    **extra,
                }
            )
    return {
        'can_manage': has_permission(context, Permission.RESOURCE_MANAGE),
        'can_confirm': can_grant and has_permission(context, Permission.RESOURCE_MANAGE),
        'installation_uuid': setting.installation_uuid,
        'compatibility_mode': setting.permission_declaration is None,
        'pending_confirmation': snapshot is None
        or any(set(declaration[key]) - set(snapshot.get(key, ())) for key in declaration),
        'enabled': setting.enabled,
        'grants': grants,
        'permissions': rows,
        'domains': [
            {
                'domain': domain,
                'label': DOMAINS.get(domain, {}).get('label', {'zh_Hans': domain, 'en_US': domain.capitalize()}),
            }
            for domain in sorted(domains)
        ],
    }


async def change_permissions(ap, context, setting, *, workspace_operations, capabilities, confirm: bool) -> dict:
    require_permission(context, Permission.RESOURCE_MANAGE)
    declaration = expand_declaration(ap, setting.permission_declaration)
    old = effective_grants(ap, setting)
    requested = {'workspace_operations': workspace_operations, 'capabilities': capabilities}
    for key in requested:
        if not isinstance(requested[key], list) or any(not isinstance(item, str) for item in requested[key]):
            fail('invalid_input', 'Permission grants must be lists of strings')
        if set(requested[key]) - set(declaration[key]):
            fail('invalid_input', 'Permission is not declared by the plugin', **{f'invalid_{key}': requested[key]})
        if not confirm and set(requested[key]) - set(old[key]):
            fail('permission_denied', 'Adding grants requires confirmation')
    if confirm:
        if context.principal.principal_type not in {
            PrincipalType.ACCOUNT,
            PrincipalType.SUPPORT_ADMIN,
            PrincipalType.API_KEY,
        }:
            fail('permission_denied', 'This principal cannot grant permissions')
        if setting.permission_declaration is None and any(
            set(requested[key]) != set(declaration[key]) for key in requested
        ):
            fail('invalid_input', 'Compatibility confirmation requires all legacy capabilities')
    validate_all = confirm and (
        setting.permission_declaration is None or context.principal.principal_type == PrincipalType.API_KEY
    )
    validate_grant_change(
        ap,
        context,
        [] if validate_all else old['workspace_operations'],
        workspace_operations,
        old_capabilities=[] if validate_all else old['capabilities'],
        new_capabilities=capabilities,
        principal_type=PrincipalType.PLUGIN,
    )
    values = {'permission_grants': {key: sorted(set(value)) for key, value in requested.items()}}
    if confirm:
        values.update(permission_snapshot=declaration, enabled=True)
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.update(PluginSetting)
        .where(
            PluginSetting.workspace_uuid == context.workspace_uuid,
            PluginSetting.installation_uuid == setting.installation_uuid,
            PluginSetting.runtime_revision == setting.runtime_revision,
        )
        .values(**values)
    )
    if result.rowcount != 1:
        fail('invalid_input', 'Plugin changed; reload its permissions before confirming')
    for key, value in values.items():
        setattr(setting, key, value)
    if confirm:
        await ap.plugin_connector.activate_permission_installation(context, setting)
    return describe_permissions(ap, context, setting)


async def auto_confirm_declared(ap, context, setting) -> dict:
    declaration = expand_declaration(ap, setting.permission_declaration)
    previous = effective_grants(ap, setting)
    declaration['capabilities'] = [
        name
        for name in declaration['capabilities']
        if name not in OPT_IN_CAPABILITIES or name in previous['capabilities']
    ]
    if _catalog_only(setting.permission_declaration):
        # Quick installs and upgrades retain the user's choices, including an empty selection.
        declaration['workspace_operations'] = previous['workspace_operations']
    else:
        # Silent upgrades cannot opt an installation into background Agent execution.
        declaration['workspace_operations'] = [
            name
            for name in declaration['workspace_operations']
            if not name.startswith('agent.delegation.') or name in previous['workspace_operations']
        ]
    validate_grant_change(
        ap,
        context,
        [],
        declaration['workspace_operations'],
        new_capabilities=declaration['capabilities'],
        principal_type=PrincipalType.PLUGIN,
    )
    return await change_permissions(ap, context, setting, **declaration, confirm=True)
