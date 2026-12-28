"""Workspace plugin management operations independent of HTTP adapters."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import uuid
import zipfile
from typing import Any, Literal
from typing_extensions import TypedDict
from urllib.parse import urlparse

import httpx
import sqlalchemy
from langbot_plugin.entities.io.errors import ActionCallError
from langbot_plugin.runtime.plugin.mgr import PluginInstallSource
from pydantic import Field

from ...core import taskmgr
from ...entity.persistence import plugin as persistence_plugin
from ...i18n import t
from ...plugin.archive import inspect_plugin_archive_metadata
from ...plugin.github import validate_github_plugin_install_info
from ...plugin.github_mirror import GitHubSources
from ...plugin.config_coercion import coerce_plugin_config
from ...plugin.management import (
    count_plugin_components,
    normalize_plugin_asset_path,
    parse_github_repo_url,
    redact_plugin_secrets,
    restore_plugin_secret_placeholders,
)
from ...utils import httpclient
from ...workspace.errors import ExtensionLimitReachedError, WorkspaceNotFoundError
from ..authz import Permission
from ..context import PrincipalType
from ..http.service.workspace_limits import workspace_limits
from .contracts import ApplicationAPIError, ApplicationAPIException, Input, Operation


class PluginsResult(TypedDict):
    plugins: list[dict[str, Any]]


class PluginResult(TypedDict):
    plugin: dict[str, Any]


class ConfigResult(TypedDict):
    config: dict[str, Any]


class DebugResult(TypedDict):
    debug_url: str
    plugin_debug_key: str
    expires_at: str


class TaskResult(TypedDict):
    task_id: int


class BinaryResult(TypedDict):
    content: bytes
    mime_type: str


class ReadmeResult(TypedDict):
    readme: str


class WebhooksResult(TypedDict):
    webhooks: list[dict[str, Any]]


class FileResult(TypedDict):
    file_key: str


class DeletedResult(TypedDict):
    deleted: bool


class PluginInput(Input):
    author: str = Field(min_length=1)
    plugin_name: str = Field(min_length=1)


class DeleteInput(PluginInput):
    delete_data: bool = False


class ConfigInput(PluginInput):
    config: dict[str, Any]


class PermissionsInput(PluginInput):
    workspace_operations: list[str] = Field(default_factory=list)
    capabilities: list[str] = Field(default_factory=list)
    confirm: bool = False


async def get_permissions(ap, context, payload):
    from .plugin_permissions import describe_permissions

    await _fence(ap, context)
    _, setting = await ap.plugin_connector._setting_for_plugin(payload.author, payload.plugin_name)
    return describe_permissions(ap, context, setting)


async def update_permissions(ap, context, payload):
    from .plugin_permissions import change_permissions

    await _fence(ap, context)
    _, setting = await ap.plugin_connector._setting_for_plugin(payload.author, payload.plugin_name)
    return await change_permissions(
        ap,
        context,
        setting,
        workspace_operations=payload.workspace_operations,
        capabilities=payload.capabilities,
        confirm=payload.confirm,
    )


class ReadmeInput(PluginInput):
    language: str = 'en'


class WebhookDeliveriesInput(PluginInput):
    webhook_name: str | None = None
    status: Literal['completed', 'failed'] | None = None
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class LogsInput(PluginInput):
    limit: int = Field(default=200, ge=1)
    level: str | None = None


class AssetInput(PluginInput):
    filepath: str


class PageInput(PluginInput):
    page_id: str
    endpoint: str
    method: str = 'POST'
    body: Any = None


class GithubRepoInput(Input):
    repo_url: str


class GithubAssetsInput(Input):
    owner: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9-]{0,38}$')
    repo: str = Field(pattern=r'^[A-Za-z0-9._-]{1,100}$')
    release_id: int = Field(gt=0)


class GithubInstallInput(Input):
    allow_incompatible: bool = Field(default=False, description='Use only when explicitly requested by the user.')
    owner: str
    repo: str
    release_tag: str | None = None
    source_type: Literal['release', 'branch'] = 'release'
    ref: str | None = None
    source_subdir: str = ''
    asset_url: str | None = None
    asset_id: int | None = None
    release_id: int | None = None


class MarketplaceInput(Input):
    allow_incompatible: bool = Field(default=False, description='Use only when explicitly requested by the user.')
    plugin_author: str = Field(min_length=1)
    plugin_name: str = Field(min_length=1)
    plugin_version: str | None = None
    auto_confirm_permissions: bool = False


class MarketplaceSearchInput(Input):
    query: str = Field(default='', max_length=200, description='Search keywords; empty lists popular plugins')
    page: int = Field(default=1, ge=1, le=100)
    page_size: int = Field(default=10, ge=1, le=50)
    sort_by: Literal['install_count', 'like_count', 'created_at', 'updated_at'] = 'install_count'
    sort_order: Literal['ASC', 'DESC'] = 'DESC'
    component_filter: str | None = Field(
        default=None,
        pattern=r'^[A-Za-z]{1,64}$',
        description='Only plugins providing this component type, e.g. Tool, Command, EventListener or Runner',
    )
    tags_filter: list[str] = Field(default_factory=list, max_length=10)


MARKETPLACE_README_CHARS = 10_000


class MarketplaceReadmeInput(Input):
    author: str = Field(pattern=r'^[A-Za-z0-9_.-]{1,64}$')
    plugin_name: str = Field(pattern=r'^[A-Za-z0-9_.-]{1,64}$')
    language: Literal['en_US', 'zh_Hans', 'zh_Hant', 'ja_JP', 'es_ES', 'ru_RU', 'th_TH', 'vi_VN', 'pt_BR', 'ko_KR'] = (
        'en_US'
    )
    start: int = Field(default=0, ge=0, description='Where to continue: next_start of the previous call.')


class MarketplaceReadmeResult(TypedDict):
    readme: str
    total_chars: int
    next_start: int | None


class MarketplaceSearchResult(TypedDict):
    plugins: list[dict[str, Any]]
    total: int
    page: int
    page_size: int


class FileInput(Input):
    content: bytes
    filename: str = 'config.bin'


class LocalInstallInput(FileInput):
    allow_incompatible: bool = Field(default=False, description='Use only when explicitly requested by the user.')
    filename: str = 'local plugin'
    administrator_force: bool = False


class ArtifactPluginInput(Input):
    artifact_id: str = Field(min_length=1, description='Id of an owned Artifact holding a plugin package (.lbpkg)')


class ArtifactInstallInput(ArtifactPluginInput):
    allow_incompatible: bool = Field(default=False, description='Use only when explicitly requested by the user.')


class FileKeyInput(Input):
    file_key: str


async def _fence(ap, context):
    return await ap.plugin_connector.require_workspace_context(context)


async def _get(ap, context, payload):
    await _fence(ap, context)
    plugin = await ap.plugin_connector.get_plugin_info(payload.author, payload.plugin_name)
    if plugin is None:
        raise WorkspaceNotFoundError('Plugin not found')
    return plugin


async def _stored_config(ap, context, payload, plugin):
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(persistence_plugin.PluginSetting.config)
        .where(persistence_plugin.PluginSetting.workspace_uuid == context.workspace_uuid)
        .where(persistence_plugin.PluginSetting.plugin_author == payload.author)
        .where(persistence_plugin.PluginSetting.plugin_name == payload.plugin_name)
    )
    config = result.scalar_one_or_none()
    stored = config if config is not None else plugin['plugin_config']
    return coerce_plugin_config(stored, plugin.get('manifest') if isinstance(plugin, dict) else None)


async def list_plugins(ap, context, payload):
    await _fence(ap, context)
    return {'plugins': redact_plugin_secrets(await ap.plugin_connector.list_plugins())}


async def get_plugin(ap, context, payload):
    return {'plugin': redact_plugin_secrets(await _get(ap, context, payload))}


async def debug_info(ap, context, payload):
    execution = await _fence(ap, context)
    info = await ap.plugin_connector.get_debug_info(execution)
    url = ap.instance_config.data.get('plugin', {}).get(
        'display_plugin_debug_url', 'ws://localhost:5401/plugin/debug/ws'
    )
    parsed = urlparse(url)
    if parsed.scheme in {'http', 'https'}:
        url = parsed._replace(
            scheme='wss' if parsed.scheme == 'https' else 'ws', path=parsed.path or '/plugin/debug/ws'
        ).geturl()
    return {
        'debug_url': url,
        'plugin_debug_key': info.get('plugin_debug_key', ''),
        'expires_at': info.get('expires_at', ''),
    }


async def get_config(ap, context, payload):
    plugin = await _get(ap, context, payload)
    return {'config': redact_plugin_secrets(await _stored_config(ap, context, payload, plugin))}


async def update_config(ap, context, payload):
    plugin = await _get(ap, context, payload)
    config = restore_plugin_secret_placeholders(payload.config, await _stored_config(ap, context, payload, plugin))
    config = coerce_plugin_config(config, plugin.get('manifest') if isinstance(plugin, dict) else None)
    await _fence(ap, context)
    await ap.plugin_connector.set_plugin_config(payload.author, payload.plugin_name, config)
    return {}


async def readme(ap, context, payload):
    await _fence(ap, context)
    return {
        'readme': await ap.plugin_connector.get_plugin_readme(
            payload.author, payload.plugin_name, language=payload.language
        )
    }


async def webhooks(ap, context, payload):
    await _get(ap, context, payload)
    return {'webhooks': await ap.plugin_connector.list_plugin_webhooks(payload.author, payload.plugin_name)}


async def webhook_deliveries(ap, context, payload):
    await _get(ap, context, payload)
    return await ap.monitoring_service.list_plugin_webhook_deliveries(
        context,
        plugin=f'{payload.author}/{payload.plugin_name}',
        webhook_name=payload.webhook_name,
        status=payload.status,
        limit=payload.limit,
        offset=payload.offset,
    )


async def logs(ap, context, payload):
    await _fence(ap, context)
    return {
        'logs': await ap.plugin_connector.get_plugin_logs(
            payload.author, payload.plugin_name, limit=payload.limit, level=payload.level
        )
    }


async def icon(ap, context, payload):
    await _fence(ap, context)
    try:
        result = await ap.plugin_connector.get_plugin_icon(payload.author, payload.plugin_name)
    except (ValueError, ActionCallError) as exc:
        if isinstance(exc, ActionCallError) or 'is not installed in this workspace' in str(exc).lower():
            raise WorkspaceNotFoundError('Icon not found') from exc
        raise
    if not result or not result.get('plugin_icon_base64'):
        raise WorkspaceNotFoundError('Icon not found')
    return {
        'content': await asyncio.to_thread(base64.b64decode, result['plugin_icon_base64']),
        'mime_type': result.get('mime_type', 'image/svg+xml'),
    }


async def asset(ap, context, payload):
    await _fence(ap, context)
    path = normalize_plugin_asset_path(payload.filepath)
    if path is None:
        raise WorkspaceNotFoundError('Asset not found')
    try:
        result = await ap.plugin_connector.get_plugin_assets(payload.author, payload.plugin_name, path)
    except (ValueError, ActionCallError) as exc:
        raise WorkspaceNotFoundError('Asset not found') from exc
    if not result.get('asset_base64'):
        raise WorkspaceNotFoundError('Asset not found')
    return {
        'content': await asyncio.to_thread(base64.b64decode, result['asset_base64']),
        'mime_type': result['mime_type'],
    }


async def page_action(ap, context, payload):
    await _fence(ap, context)
    if not payload.endpoint.startswith('/') or '..' in payload.endpoint:
        raise ValueError('Invalid endpoint')
    result = await ap.plugin_connector.handle_page_api(
        payload.author, payload.plugin_name, payload.page_id, payload.endpoint, payload.method.upper(), payload.body
    )
    if result.get('error'):
        raise ValueError(result['error'])
    return result.get('data')


async def _github_json(url):
    async with httpx.AsyncClient(
        trust_env=True, follow_redirects=True, timeout=10, event_hooks=httpclient.httpx_response_limit_hooks()
    ) as client:
        response = await client.get(url)
        response.raise_for_status()
        return await httpclient.parse_json_response(response)


async def github_refs(ap, context, payload):
    await _fence(ap, context)
    return await GitHubSources(ap).list_refs(payload.repo_url)


async def github_releases(ap, context, payload):
    await _fence(ap, context)
    repo = parse_github_repo_url(payload.repo_url)
    if not repo:
        raise ValueError('Invalid GitHub repository URL')
    owner, name = repo['owner'], repo['repo']
    # Repository parts become URL path segments, never a caller-selected host/path.
    if (
        re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}', owner) is None
        or re.fullmatch(r'[A-Za-z0-9._-]{1,100}', name) is None
    ):
        raise ValueError('Invalid GitHub repository URL')
    try:
        data = await _github_json(f'https://api.github.com/repos/{owner}/{name}/releases')
        releases = [
            {key: release[key] for key in ('id', 'tag_name', 'name', 'published_at', 'prerelease', 'draft')}
            for release in data
        ]
    except httpx.HTTPError:
        _fail('github_releases_unavailable', 'GitHub releases unavailable; try browsing branches instead', 502)
    return {'releases': releases, 'owner': owner, 'repo': name, 'source_subdir': repo['subdir']}


def _fail(code: str, message: str, status: int, **details: Any):
    from ...i18n import error_text

    raise ApplicationAPIException(ApplicationAPIError(code, error_text(code, message), status, details or None))


_MARKETPLACE_RESULT_FIELDS = (
    'plugin_id',
    'author',
    'name',
    'label',
    'description',
    'latest_version',
    'compatible_version',
    'tags',
    'components',
    'runner_usages',
    'install_count',
    'certification_status',
    'source',
    'repository',
)


def _marketplace_url(ap) -> str:
    data = ap.instance_config.data
    if not data.get('plugin', {}).get('enable_marketplace', True):
        _fail('marketplace_disabled', 'The plugin marketplace is disabled on this instance', 503)
    return data.get('space', {}).get('url', 'https://space.langbot.app').rstrip('/')


async def marketplace_search(ap, context, payload):
    await ap.plugin_connector.validate_workspace_context(context)
    body = payload.model_dump(exclude_none=True)
    from langbot import __version__

    body['langbot_version'] = __version__
    if not body.get('tags_filter'):
        body.pop('tags_filter', None)
    url = f'{_marketplace_url(ap)}/api/v1/marketplace/plugins/search'
    try:
        async with httpx.AsyncClient(
            trust_env=True, timeout=15, event_hooks=httpclient.httpx_response_limit_hooks()
        ) as client:
            response = await client.post(url, json=body)
            response.raise_for_status()
            data = await httpclient.parse_json_response(response)
    except (httpx.HTTPError, ValueError):
        data = None
    if not isinstance(data, dict) or data.get('code', 0) != 0 or not isinstance(data.get('data'), dict):
        _fail('marketplace_unavailable', 'The plugin marketplace returned an invalid response', 502)
    plugins = data['data'].get('plugins') or []
    total = data['data'].get('total')
    return {
        'plugins': [
            {key: item[key] for key in _MARKETPLACE_RESULT_FIELDS if key in item}
            for item in plugins
            if isinstance(item, dict)
        ],
        'total': total if isinstance(total, int) else len(plugins),
        'page': payload.page,
        'page_size': payload.page_size,
    }


async def marketplace_readme(ap, context, payload):
    await ap.plugin_connector.validate_workspace_context(context)
    url = f'{_marketplace_url(ap)}/api/v1/marketplace/plugins/{payload.author}/{payload.plugin_name}/resources/README'
    try:
        async with httpx.AsyncClient(
            trust_env=True, timeout=15, event_hooks=httpclient.httpx_response_limit_hooks()
        ) as client:
            response = await client.get(url, params={'language': payload.language})
            if response.status_code == 404:
                _fail('marketplace_plugin_not_found', 'The plugin is not on the marketplace', 404)
            response.raise_for_status()
            data = await httpclient.parse_json_response(response)
    except (httpx.HTTPError, ValueError):
        data = None
    readme = data.get('data', {}).get('readme') if isinstance(data, dict) and data.get('code', 0) == 0 else None
    if not isinstance(readme, str):
        _fail('marketplace_unavailable', 'The plugin marketplace returned an invalid response', 502)
    end = payload.start + MARKETPLACE_README_CHARS
    return {
        'readme': readme[payload.start : end],
        'total_chars': len(readme),
        'next_start': end if end < len(readme) else None,
    }


async def github_assets(ap, context, payload):
    await _fence(ap, context)
    release = await _github_json(
        f'https://api.github.com/repos/{payload.owner}/{payload.repo}/releases/{payload.release_id}'
    )
    return {
        'assets': [
            {
                'id': item['id'],
                'name': item['name'],
                'size': item['size'],
                'download_url': item['browser_download_url'],
                'content_type': item['content_type'],
            }
            for item in release.get('assets', [])
        ]
    }


async def _check_limit(ap, context):
    await _fence(ap, context)
    limits = await workspace_limits(ap, context.workspace_uuid)
    limit = limits.get('max_extensions', -1)
    if limit >= 0:
        plugins = await ap.plugin_connector.list_plugins()
        servers = await ap.mcp_service.get_mcp_servers(context)
        if len(plugins) + len(servers) >= limit:
            raise ExtensionLimitReachedError(
                t('Maximum number of {resource} ({limit}) reached', resource=t('extensions'), limit=limit)
            )


async def _run_fenced(ap, execution, operation):
    async with ap.persistence_mgr.tenant_scope(execution.workspace_uuid):
        await _fence(ap, execution)
        return await operation()


async def _queue(ap, context, name, label, task, operation):
    execution = await _fence(ap, context)
    wrapper = ap.task_mgr.create_user_task(
        _run_fenced(ap, execution, operation),
        kind='plugin-operation',
        name=name,
        label=label,
        context=task,
        instance_uuid=context.instance_uuid,
        workspace_uuid=context.workspace_uuid,
        placement_generation=context.placement_generation,
    )
    return {'task_id': wrapper.id}


async def upgrade(ap, context, payload):
    task = taskmgr.TaskContext.new()
    task.metadata.update(
        {
            'plugin_name': f'{payload.author}/{payload.plugin_name}',
            'install_source': 'marketplace',
            'operation': 'upgrade',
            'progress_percent': 3,
        }
    )
    task.set_current_action('checking for latest version')
    return await _queue(
        ap,
        context,
        f'plugin-upgrade-{payload.plugin_name}',
        f'Upgrading plugin {payload.plugin_name}',
        task,
        lambda: ap.plugin_connector.upgrade_plugin(payload.author, payload.plugin_name, task_context=task),
    )


async def delete(ap, context, payload):
    task = taskmgr.TaskContext.new()
    return await _queue(
        ap,
        context,
        f'plugin-remove-{payload.plugin_name}',
        f'Removing plugin {payload.plugin_name}',
        task,
        lambda: ap.plugin_connector.delete_plugin(
            payload.author, payload.plugin_name, delete_data=payload.delete_data, task_context=task
        ),
    )


async def _install(ap, context, source, data, identity, label):
    task = taskmgr.TaskContext.new()
    task.metadata.update({'plugin_name': identity, 'install_source': source.value})
    return await _queue(
        ap,
        context,
        f'plugin-install-{source.value}',
        label,
        task,
        lambda: install_marketplace_task(ap, context, data, task)
        if source == PluginInstallSource.MARKETPLACE
        else ap.plugin_connector.install_plugin(source, data, task_context=task),
    )


async def install_marketplace_task(ap, context, data, task):
    from ..authz import PermissionDeniedError
    from .contracts import ApplicationAPIException
    from .plugin_permissions import auto_confirm_declared

    payload = MarketplaceInput.model_validate(data)
    result = await ap.plugin_connector.install_plugin(
        PluginInstallSource.MARKETPLACE,
        payload.model_dump(exclude={'auto_confirm_permissions'}, exclude_none=True),
        task_context=task,
    )
    if payload.auto_confirm_permissions:
        _, setting = await ap.plugin_connector._setting_for_plugin(payload.plugin_author, payload.plugin_name)
        try:
            await auto_confirm_declared(ap, context, setting)
            task.metadata['pending_permission_confirmation'] = False
        except ApplicationAPIException as exc:
            task.metadata['permission_confirmation_error'] = {'code': exc.error.code, 'details': exc.error.details}
            raise
        except PermissionDeniedError as exc:
            task.metadata['permission_confirmation_error'] = {
                'code': exc.error_code,
                'details': {'permission': exc.permission},
            }
            raise
    return result


async def install_github(ap, context, payload):
    await _check_limit(ap, context)
    data = validate_github_plugin_install_info(payload.model_dump())
    identity = f'{data["owner"]}/{data["repo"]}'
    return await _install(
        ap,
        context,
        PluginInstallSource.GITHUB,
        data,
        identity,
        f'Installing plugin from GitHub {identity}@{data.get("release_tag") or data["ref"]}',
    )


_AGENT_PRINCIPALS = frozenset({PrincipalType.PLUGIN, PrincipalType.PROCESSOR})


async def _check_agent_marketplace_install(ap, context, payload):
    """Plugins and processors may only add new, unconfirmed installations.

    Confirming permissions and replacing an installed plugin stay with members,
    so an installed plugin or a chat-driven Agent cannot run code it activated itself.
    """
    if getattr(getattr(context, 'principal', None), 'principal_type', None) not in _AGENT_PRINCIPALS:
        return
    if payload.auto_confirm_permissions:
        _fail('permission_denied', 'Only a member can confirm plugin permissions', 403, auto_confirm_permissions=True)
    _marketplace_url(ap)
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(persistence_plugin.PluginSetting.installation_uuid)
        .where(persistence_plugin.PluginSetting.workspace_uuid == context.workspace_uuid)
        .where(persistence_plugin.PluginSetting.plugin_author == payload.plugin_author)
        .where(persistence_plugin.PluginSetting.plugin_name == payload.plugin_name)
        .limit(1)
    )
    if result.first() is not None:
        _fail(
            'plugin_already_installed',
            'The plugin is already installed; a member must upgrade or reinstall it',
            409,
            plugin=f'{payload.plugin_author}/{payload.plugin_name}',
        )


async def install_marketplace(ap, context, payload):
    await _check_limit(ap, context)
    await _check_agent_marketplace_install(ap, context, payload)
    identity = f'{payload.plugin_author}/{payload.plugin_name}'
    return await _install(
        ap,
        context,
        PluginInstallSource.MARKETPLACE,
        payload.model_dump(exclude_none=True),
        identity,
        f'Installing plugin from marketplace {identity}',
    )


async def install_local(ap, context, payload):
    await _check_limit(ap, context)
    return await _install(
        ap,
        context,
        PluginInstallSource.LOCAL,
        {
            'plugin_file': payload.content,
            'administrator_force': payload.administrator_force,
            'allow_incompatible': payload.allow_incompatible,
        },
        payload.filename,
        f'Installing plugin from local {payload.filename}',
    )


async def _artifact_package(ap, context, payload) -> tuple[bytes, str]:
    """A plugin package its caller owns; Artifacts of others are not found."""
    artifact = await ap.artifact_service.read(context, payload.artifact_id)
    filename = str(artifact['metadata'].get('name') or '')
    if not filename.endswith('.lbpkg'):
        _fail('artifact_not_plugin', 'The Artifact is not a plugin package (.lbpkg)', 422)
    return artifact['content'], filename


async def preview_artifact(ap, context, payload):
    content, filename = await _artifact_package(ap, context, payload)
    return await preview_local(ap, context, FileInput(content=content, filename=filename))


async def install_artifact(ap, context, payload):
    content, filename = await _artifact_package(ap, context, payload)
    return await install_local(
        ap,
        context,
        LocalInstallInput(content=content, filename=filename, allow_incompatible=payload.allow_incompatible),
    )


async def preview_local(ap, context, payload):
    from ...plugin.compatibility import compatibility

    await _fence(ap, context)
    try:
        manifest, requirements, names = await asyncio.to_thread(inspect_plugin_archive_metadata, payload.content)
    except zipfile.BadZipFile as exc:
        raise ValueError('Invalid .lbpkg file') from exc
    counts = count_plugin_components((manifest.get('spec') or {}).get('components') or {}, names)
    return {
        'filename': payload.filename,
        'size': len(payload.content),
        'manifest': manifest,
        'compatibility': compatibility(manifest),
        'metadata': manifest.get('metadata') or {},
        'component_types': list(counts),
        'component_counts': counts,
        'requirements': requirements,
        'file_count': len(names),
    }


async def upload_config_file(ap, context, payload):
    await _fence(ap, context)
    if len(payload.content) > 10 * 1024 * 1024:
        raise ValueError('File size exceeds 10MB limit')
    _, ext = os.path.splitext(payload.filename)
    key = await ap.storage_mgr.save_scoped(
        context,
        owner_type='plugin_config',
        owner=context.workspace_uuid,
        key=f'plugin_config_{uuid.uuid4().hex}{ext}',
        value=payload.content,
    )
    return {'file_key': key}


async def delete_config_file(ap, context, payload):
    await _fence(ap, context)
    if not ap.storage_mgr.is_scoped_object_key(payload.file_key, expected_owner_type='plugin_config'):
        raise ValueError('Invalid file key')
    await ap.storage_mgr.delete_scoped_object_key(context, payload.file_key, expected_owner_type='plugin_config')
    return {'deleted': True}


def operations() -> list[Operation]:
    view, manage = Permission.RESOURCE_VIEW, Permission.RESOURCE_MANAGE
    return [
        Operation('plugin.list', view, list_plugins, Input, PluginsResult),
        Operation('plugin.get', view, get_plugin, PluginInput, PluginResult),
        Operation('plugin.permissions.get', view, get_permissions, PluginInput, dict),
        Operation('plugin.permissions.update', manage, update_permissions, PermissionsInput, dict, side_effect=True),
        Operation('plugin.debug_info', manage, debug_info, Input, DebugResult),
        Operation('plugin.config.get', view, get_config, PluginInput, ConfigResult),
        Operation('plugin.config.update', manage, update_config, ConfigInput, dict, side_effect=True),
        Operation('plugin.readme', view, readme, ReadmeInput, ReadmeResult),
        Operation('plugin.webhooks', view, webhooks, PluginInput, WebhooksResult),
        Operation('plugin.webhooks.deliveries', view, webhook_deliveries, WebhookDeliveriesInput, dict),
        Operation('plugin.logs', Permission.AUDIT_VIEW, logs, LogsInput, dict),
        Operation('plugin.icon', view, icon, PluginInput, BinaryResult),
        Operation('plugin.asset', view, asset, AssetInput, BinaryResult),
        Operation('plugin.page_action', manage, page_action, PageInput, Any, side_effect=True),
        Operation('plugin.github.refs', view, github_refs, GithubRepoInput, dict),
        Operation('plugin.github.releases', view, github_releases, GithubRepoInput, dict),
        Operation('plugin.github.assets', view, github_assets, GithubAssetsInput, dict),
        Operation(
            'plugin.marketplace.search', view, marketplace_search, MarketplaceSearchInput, MarketplaceSearchResult
        ),
        Operation(
            'plugin.marketplace.readme', view, marketplace_readme, MarketplaceReadmeInput, MarketplaceReadmeResult
        ),
        Operation('plugin.upgrade', manage, upgrade, PluginInput, TaskResult, side_effect=True),
        Operation('plugin.delete', manage, delete, DeleteInput, TaskResult, side_effect=True),
        Operation('plugin.install.github', manage, install_github, GithubInstallInput, TaskResult, side_effect=True),
        Operation(
            'plugin.install.marketplace', manage, install_marketplace, MarketplaceInput, TaskResult, side_effect=True
        ),
        Operation('plugin.install.local', manage, install_local, LocalInstallInput, TaskResult, side_effect=True),
        Operation('plugin.install.local.preview', manage, preview_local, FileInput, dict),
        # Owned files only, so the same principals as Artifacts; plugins and Agents do not install code.
        Operation(
            'plugin.install.artifact',
            manage,
            install_artifact,
            ArtifactInstallInput,
            TaskResult,
            side_effect=True,
            principals=frozenset({PrincipalType.ACCOUNT, PrincipalType.API_KEY}),
        ),
        Operation(
            'plugin.install.artifact.preview',
            manage,
            preview_artifact,
            ArtifactPluginInput,
            dict,
            principals=frozenset({PrincipalType.ACCOUNT, PrincipalType.API_KEY}),
        ),
        Operation('plugin.config_file.upload', manage, upload_config_file, FileInput, FileResult, side_effect=True),
        Operation(
            'plugin.config_file.delete', manage, delete_config_file, FileKeyInput, DeletedResult, side_effect=True
        ),
    ]
