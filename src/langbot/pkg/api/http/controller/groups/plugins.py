from __future__ import annotations

from .....i18n import t
from .....telemetry import usage

import asyncio
import base64
import collections.abc
import quart
import httpx
import uuid
import os
import zipfile
from importlib.resources import files
from urllib.parse import urlparse
import sqlalchemy

from .....core import taskmgr
from .....entity.persistence import plugin as persistence_plugin
from ...authz import Permission
from ...context import ExecutionContext, RequestContext
from .....operation_trace import service as settings_service
from .. import group
from .....workspace.errors import WorkspaceNotFoundError
from .....plugin.errors import PluginConfigConflict, PluginTombstonedError
from langbot_plugin.entities.io.errors import ActionCallError
from .....plugin.github import validate_github_plugin_install_info
from .....plugin.compatibility import compatibility
from .....api.application.contracts import ApplicationAPIException
from .....plugin.archive import inspect_plugin_archive_metadata
from .....utils import httpclient
from langbot_plugin.runtime.plugin.mgr import PluginInstallSource


from .....plugin.config_coercion import coerce_plugin_config
from .....plugin.management import (
    count_plugin_components,
    parse_github_repo_url,
    normalize_plugin_asset_path as _normalize_plugin_asset_path,
    redact_plugin_secrets,
    restore_plugin_secret_placeholders,
)


_PAGE_SDK_ASSETS = files('langbot_plugin').joinpath('assets')


async def _page_sdk_asset(filename: str, mimetype: str) -> quart.Response:
    """Serve only the bundled files named by the two public Page routes."""
    try:
        content = await asyncio.to_thread(_PAGE_SDK_ASSETS.joinpath(filename).read_bytes)
    except FileNotFoundError:
        # An older installed SDK may provide the JS bridge without Page UI.
        return quart.Response(status=404, mimetype=mimetype)
    return quart.Response(content, mimetype=mimetype)


def _is_plugin_not_installed(exc: BaseException) -> bool:
    """True when the connector reports a plugin absent from the resolved Workspace.

    The connector raises a plain ``ValueError`` for this case, so resource routes
    answer 404 instead of surfacing a 500 the WebUI would have to swallow.
    """

    return 'is not installed in this workspace' in str(exc).lower()


def _get_request_origin() -> str:
    """Return the public request origin, respecting reverse-proxy headers."""
    forwarded_proto = quart.request.headers.get('X-Forwarded-Proto', '').split(',')[0].strip()
    forwarded_host = quart.request.headers.get('X-Forwarded-Host', '').split(',')[0].strip()

    scheme = forwarded_proto or quart.request.scheme
    host = forwarded_host or quart.request.host
    return f'{scheme}://{host}'


@group.group_class('plugins', '/api/v1/plugins')
class PluginsRouterGroup(group.RouterGroup):
    _count_plugin_components = staticmethod(count_plugin_components)
    _parse_github_repo_url = staticmethod(parse_github_repo_url)

    async def _check_extensions_limit(self, request_context: RequestContext) -> str | None:
        """Check if extensions limit is reached. Returns error response if limit exceeded, None otherwise."""
        await self.ap.plugin_connector.require_workspace_context(request_context)
        from ...service.workspace_limits import workspace_limits

        limitation = await workspace_limits(self.ap, request_context.workspace_uuid)
        max_extensions = limitation.get('max_extensions', -1)
        if max_extensions >= 0:
            plugins = await self.ap.plugin_connector.list_plugins()
            mcp_servers = await self.ap.mcp_service.get_mcp_servers(request_context)
            total_extensions = len(plugins) + len(mcp_servers)
            if total_extensions >= max_extensions:
                return self.http_status(
                    400,
                    -1,
                    t('Maximum number of {resource} ({limit}) reached', resource=t('extensions'), limit=max_extensions),
                )
        return None

    @staticmethod
    def _task_scope(request_context: RequestContext) -> dict[str, str | int]:
        return {
            'instance_uuid': request_context.instance_uuid,
            'workspace_uuid': request_context.workspace_uuid,
            'placement_generation': request_context.placement_generation,
        }

    async def _run_fenced_plugin_operation(
        self,
        execution_context: ExecutionContext,
        operation: collections.abc.Callable[[], collections.abc.Awaitable],
    ):
        """Revalidate a captured task context immediately before Runtime I/O."""

        persistence_mgr = getattr(self.ap, 'persistence_mgr', None)
        tenant_scope = getattr(persistence_mgr, 'tenant_scope', None)
        if callable(tenant_scope):
            async with tenant_scope(execution_context.workspace_uuid):
                await self.ap.plugin_connector.require_workspace_context(execution_context)
                return await operation()
        await self.ap.plugin_connector.require_workspace_context(execution_context)
        return await operation()

    async def _require_authenticated_plugin_runtime_context(
        self,
        request_context: RequestContext,
    ) -> ExecutionContext:
        """Fence an authenticated resource request to its injected Workspace."""
        return await self.ap.plugin_connector.require_workspace_context(request_context)

    async def _require_public_plugin_runtime_context(self) -> ExecutionContext:
        """Resolve public assets only for the OSS singleton Workspace.

        Public image and iframe requests cannot carry the WebUI bearer token.
        They therefore remain available for the one-Workspace Core deployment,
        but fail closed instead of guessing a Workspace when multi-Workspace
        policy is active.
        """

        workspace_service = getattr(self.ap, 'workspace_service', None)
        policy = getattr(workspace_service, 'policy', None)
        if workspace_service is None or policy is None or getattr(policy, 'multi_workspace_enabled', False):
            raise WorkspaceNotFoundError('Plugin resource not found')
        binding = await workspace_service.get_local_execution_binding()
        execution_context = ExecutionContext(
            instance_uuid=binding.instance_uuid,
            workspace_uuid=binding.workspace_uuid,
            placement_generation=binding.placement_generation,
        )
        return await self.ap.plugin_connector.require_workspace_context(execution_context)

    async def _get_stored_plugin_config(
        self,
        request_context: RequestContext,
        author: str,
        plugin_name: str,
    ):
        result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(
                persistence_plugin.PluginSetting.config,
                persistence_plugin.PluginSetting.install_info,
                persistence_plugin.PluginSetting.installation_uuid,
                persistence_plugin.PluginSetting.runtime_revision,
            )
            .where(persistence_plugin.PluginSetting.workspace_uuid == request_context.workspace_uuid)
            .where(persistence_plugin.PluginSetting.plugin_author == author)
            .where(persistence_plugin.PluginSetting.plugin_name == plugin_name)
        )
        row = result.first()
        # The worker may still be bound to the previous revision. Read the
        # installed schema, values and revision from the same workspace snapshot.
        manifest = (row.install_info or {}).get('_manifest') if row else None
        config = row.config if row else None
        if not manifest or config is None:
            plugin = await self.ap.plugin_connector.get_plugin_info(author, plugin_name)
            if plugin is None:
                return None
            manifest = plugin.get('manifest')
            if config is None:
                config = plugin['plugin_config']
        revision = persistence_plugin.config_revision(row.installation_uuid, row.runtime_revision) if row else None
        return coerce_plugin_config(config, manifest), revision, manifest

    async def _github_query(self, operation, request_context):
        try:
            data = await self.ap.application_api.execute(operation, request_context, await quart.request.get_json())
            return self.success(data=data)
        except ApplicationAPIException as exc:
            return self.http_status(exc.error.status_code, exc.error.code, exc.error.message)

    async def initialize(self) -> None:
        from .....plugin import tombstone

        @self.route(
            '/tombstone',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def tombstone_info(request_context: RequestContext):
            return self.success(data=await tombstone.info(self.ap, request_context.workspace_uuid))

        @self.route(
            '/tombstone/dismiss',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def dismiss_tombstone(request_context: RequestContext):
            return self.success(data=await tombstone.info(self.ap, request_context.workspace_uuid, dismiss=True))

        async def queue_restore(request_context, target):
            execution = await self._require_authenticated_plugin_runtime_context(request_context)
            ctx = taskmgr.TaskContext.new()
            ctx.metadata.update({'operation': 'restore', 'plugin_name': '/'.join(target) if target else 'all'})
            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(execution, lambda: tombstone.restore(self.ap, execution, target)),
                kind='plugin-operation',
                name='plugin-restore',
                label='Restoring plugins',
                context=ctx,
                **self._task_scope(request_context),
            )
            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/tombstone/restore-all',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def restore_all(request_context: RequestContext):
            return await queue_restore(request_context, None)

        @self.route(
            '/<author>/<plugin_name>/restore',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def restore_plugin(author: str, plugin_name: str, request_context: RequestContext):
            return await queue_restore(request_context, (author, plugin_name))

        @self.route(
            '/<author>/<plugin_name>/permissions',
            methods=['GET', 'PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def permissions(author: str, plugin_name: str, request_context: RequestContext):
            from .....api.application.contracts import ApplicationAPIException

            payload = {'author': author, 'plugin_name': plugin_name}
            operation_id = 'plugin.permissions.get'
            if quart.request.method == 'PUT':
                body = await quart.request.get_json()
                if not isinstance(body, dict):
                    return self.http_status(400, 'invalid_input', 'Expected an object')
                payload = {**body, **payload}
                operation_id = 'plugin.permissions.update'
            try:
                return self.success(data=await self.ap.application_api.execute(operation_id, request_context, payload))
            except ApplicationAPIException as exc:
                return quart.jsonify(
                    {'code': exc.error.code, 'msg': exc.error.message, 'data': exc.error.details}
                ), exc.error.status_code

        @self.route('/_sdk/page-sdk.js', methods=['GET'], auth_type=group.AuthType.NONE)
        async def _() -> quart.Response:
            return await _page_sdk_asset('langbot-page-sdk.js', 'application/javascript')

        @self.route('/_sdk/page-ui.css', methods=['GET'], auth_type=group.AuthType.NONE)
        async def _() -> quart.Response:
            return await _page_sdk_asset('langbot-page-ui.css', 'text/css')

        @self.route(
            '',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            await self._require_authenticated_plugin_runtime_context(request_context)
            plugins = await self.ap.plugin_connector.list_plugins()

            return self.success(data={'plugins': redact_plugin_secrets(plugins)})

        @self.route(
            '/commands',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            """Get all commands registered by installed plugins"""
            await self._require_authenticated_plugin_runtime_context(request_context)
            commands = await self.ap.plugin_connector.list_commands()
            return self.success(data={'commands': [c.model_dump() for c in commands]})

        @self.route(
            '/debug-info',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            """Get plugin debug information including debug URL and key"""
            execution_context = await self._require_authenticated_plugin_runtime_context(request_context)
            debug_info = await self.ap.plugin_connector.get_debug_info(execution_context)

            # Get debug URL from config
            plugin_config = self.ap.instance_config.data.get('plugin', {})
            debug_url = plugin_config.get(
                'display_plugin_debug_url',
                'ws://localhost:5401/plugin/debug/ws',
            )
            parsed_debug_url = urlparse(debug_url)
            if parsed_debug_url.scheme in {'http', 'https'}:
                debug_url = parsed_debug_url._replace(
                    scheme='wss' if parsed_debug_url.scheme == 'https' else 'ws',
                    path=parsed_debug_url.path or '/plugin/debug/ws',
                ).geturl()

            return self.success(
                data={
                    'debug_url': debug_url,
                    'plugin_debug_key': debug_info.get('plugin_debug_key', ''),
                    'expires_at': debug_info.get('expires_at', ''),
                }
            )

        async def _space_access_token_for_workspace(
            request_context: RequestContext,
        ) -> str | None:
            """Resolve the Workspace owner's or requesting account's LangBot Space token, if bound.

            Every step is best-effort: a Space account is optional for the
            underlying LangBot install, so an unavailable identity service must
            not turn the upload page's metadata read into a 500.
            """
            try:
                user_service = getattr(self.ap, 'user_service', None)
                space_service = getattr(self.ap, 'space_service', None)
                if user_service is None or space_service is None:
                    return None
                if request_context.account_uuid:
                    account = await user_service.get_user_by_uuid(request_context.account_uuid)
                    if account and account.account_type == 'space':
                        token = await space_service.get_valid_access_token(account.user)
                        if token:
                            return token
                owner = await user_service.get_workspace_owner(request_context.workspace_uuid)
                if owner is None:
                    return None
                return await space_service.get_valid_access_token(owner.user)
            except Exception:
                return None

        async def _resolve_upload_target(author: str, plugin_name: str) -> dict | None:
            """Resolve a plugin for the upload page, preferring debug connections.

            A plugin shown as "debugging" is not persisted as an installation, so
            it is looked up through the OSS debug bridge first; installed plugins
            remain a fallback so the page also works for local/marketplace ones.
            """
            connector = self.ap.plugin_connector
            for resolver in (
                getattr(connector, 'get_debug_plugin_info', None),
                getattr(connector, 'get_plugin_info', None),
            ):
                if resolver is None:
                    continue
                try:
                    info = await resolver(author, plugin_name)
                except Exception:
                    self.ap.logger.exception('Failed to resolve plugin %s/%s for upload', author, plugin_name)
                    continue
                if info:
                    return info
            return None

        @self.route(
            '/<author>/<plugin_name>/space-upload/config',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """Metadata and connection state for the "upload to Space" page."""
            usage.inc(self.ap, request_context.workspace_uuid, 'ugc.share.preview', type='plugin')
            await self._require_authenticated_plugin_runtime_context(request_context)
            plugin = await _resolve_upload_target(author, plugin_name)
            if plugin is None:
                return self.http_status(404, -1, 'plugin not found')

            metadata = plugin.get('manifest', {}).get('manifest', {}).get('metadata', {}) or {}
            access_token = await _space_access_token_for_workspace(request_context)
            space_connected = False
            has_creator_profile = False
            creator_slug = None
            author_matches = False

            if access_token:
                try:
                    space_service = getattr(self.ap, 'space_service', None)
                    if space_service is not None:
                        token_valid, creator_profile = await space_service.get_creator_profile(access_token)
                        if token_valid:
                            space_connected = True
                            if creator_profile and creator_profile.get('slug'):
                                has_creator_profile = True
                                creator_slug = creator_profile['slug']
                                plugin_author = metadata.get('author', author)
                                if plugin_author and creator_slug and plugin_author.lower() == creator_slug.lower():
                                    author_matches = True
                except Exception:
                    self.ap.logger.exception('Failed to retrieve creator profile for space-upload/config')

            is_debug = bool(plugin.get('debug'))
            install_source = 'debug' if is_debug else str(plugin.get('install_source') or '')
            return self.success(
                data={
                    'debug': is_debug,
                    # LANG-439: locally installed plugins share their installed
                    # package as-is (metadata locked, no GitHub sync).
                    'source': install_source,
                    'shareable': is_debug or install_source in ('local', 'github'),
                    'metadata': {
                        'author': metadata.get('author', author),
                        'name': metadata.get('name', plugin_name),
                        'label': metadata.get('label'),
                        'description': metadata.get('description'),
                        'version': metadata.get('version'),
                        'repository': metadata.get('repository'),
                        'license': metadata.get('license'),
                    },
                    'space_connected': space_connected,
                    'has_creator_profile': has_creator_profile,
                    'creator_slug': creator_slug,
                    'author_matches': author_matches,
                    'cloud_service_url': self.ap.instance_config.data.get('space', {}).get(
                        'web_url',
                        self.ap.instance_config.data.get('space', {}).get('url', 'https://space.langbot.app'),
                    ),
                }
            )

        @self.route(
            '/<author>/<plugin_name>/space-upload',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        @usage.observe_share(self.ap, 'plugin')
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """Build the debug plugin and publish it to LangBot Space.

            Optionally synchronises the working directory to GitHub first, so the
            published plugin and the repository stay aligned.
            """
            await self._require_authenticated_plugin_runtime_context(request_context)
            try:
                data = await quart.request.get_json(silent=True) or {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                return self.http_status(400, -1, 'invalid request body')

            overrides = data.get('manifest_overrides') or {}
            if not isinstance(overrides, dict):
                return self.http_status(400, -1, 'manifest_overrides must be an object')

            sync_github = data.get('sync_github') is True
            git_result: dict | None = None

            target = await _resolve_upload_target(author, plugin_name)
            if target is None:
                return self.http_status(404, -1, 'plugin not found')
            try:
                if target.get('debug'):
                    package_result = await self.ap.plugin_connector.get_plugin_package(
                        author,
                        plugin_name,
                        manifest_overrides=overrides,
                    )
                else:
                    # An installed local/GitHub plugin is shared byte-for-byte:
                    # its manifest is part of the reviewed artifact, so
                    # overrides and GitHub sync do not apply.
                    package_result = await self.ap.plugin_connector.get_installed_plugin_package(author, plugin_name)
                    sync_github = False
            except Exception as exc:
                self.ap.logger.warning('Building package for %s/%s failed: %s', author, plugin_name, exc)
                message = str(exc)
                if 'build_plugin_package' in message and 'not found' in message.lower():
                    message = (
                        'The debugging plugin process does not support packaging yet. '
                        'Update the LangBot plugin SDK used by `lbp run` and restart it.'
                    )
                return self.http_status(400, -1, message)

            package_bytes = package_result.get('package') or b''
            if not package_bytes:
                return self.http_status(400, -1, 'Failed to build the plugin package')

            if sync_github:
                try:
                    git_result = await self.ap.plugin_connector.git_sync_plugin(
                        author,
                        plugin_name,
                        repo_url=str(data.get('repo_url') or ''),
                        token=str(data.get('token') or ''),
                        branch=str(data.get('branch') or ''),
                        commit_message=str(data.get('commit_message') or ''),
                        manifest_overrides=overrides,
                    )
                except Exception as exc:
                    self.ap.logger.warning('Git sync failed for %s/%s: %s', author, plugin_name, exc)
                    return self.http_status(400, -1, f'Git sync failed: {exc}')

            access_token = await _space_access_token_for_workspace(request_context)
            if not access_token:
                return self.http_status(
                    400,
                    -1,
                    'Please connect a LangBot Space account before uploading plugins',
                )

            space_service = getattr(self.ap, 'space_service', None)
            if space_service is not None:
                token_valid, creator_profile = await space_service.get_creator_profile(access_token)
                if not token_valid:
                    return self.http_status(401, -1, 'Space login session has expired. Please re-authenticate.')
                if not creator_profile or not creator_profile.get('slug'):
                    return self.http_status(
                        400, -1, 'Please set up a creator profile on Space before uploading plugins.'
                    )
                creator_slug = creator_profile.get('slug')
                if author and creator_slug and author.lower() != creator_slug.lower():
                    return self.http_status(
                        400,
                        -1,
                        f"Plugin author '{author}' does not match your Space creator slug '@{creator_slug}'.",
                    )

            try:
                submission = await self.ap.space_service.publish_plugin(
                    access_token,
                    package_bytes,
                    filename=package_result.get('filename') or 'plugin.lbpkg',
                    changelog=str(data.get('changelog') or ''),
                )
            except ValueError as exc:
                quart.g.usage_error = type(exc).__name__
                return self.http_status(400, -1, str(exc))

            quart.g.operation_log_resource_id = f'{author}/{plugin_name}'
            return self.success(
                data={
                    'submission': submission,
                    'git': git_result,
                    'filename': package_result.get('filename', ''),
                }
            )

        @self.route(
            '/<author>/<plugin_name>/space-upload/git-sync',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """Synchronise only the debug plugin's working directory to GitHub."""
            await self._require_authenticated_plugin_runtime_context(request_context)
            try:
                data = await quart.request.get_json(silent=True) or {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                return self.http_status(400, -1, 'invalid request body')

            overrides = data.get('manifest_overrides') or {}
            if not isinstance(overrides, dict):
                return self.http_status(400, -1, 'manifest_overrides must be an object')

            try:
                git_result = await self.ap.plugin_connector.git_sync_plugin(
                    author,
                    plugin_name,
                    repo_url=str(data.get('repo_url') or ''),
                    token=str(data.get('token') or ''),
                    branch=str(data.get('branch') or ''),
                    commit_message=str(data.get('commit_message') or ''),
                    manifest_overrides=overrides,
                )
            except Exception as exc:
                self.ap.logger.warning('Git sync failed for %s/%s: %s', author, plugin_name, exc)
                return self.http_status(400, -1, str(exc))

            return self.success(data={'git': git_result})

        @self.route(
            '/<author>/<plugin_name>/upgrade',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            execution_context = await self.ap.plugin_connector.require_workspace_context(request_context)
            ctx = taskmgr.TaskContext.new()
            ctx.metadata.update(
                {
                    'plugin_name': f'{author}/{plugin_name}',
                    'install_source': 'marketplace',
                    'operation': 'upgrade',
                    'progress_percent': 3,
                }
            )
            ctx.set_current_action('checking for latest version')
            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(
                    execution_context,
                    lambda: self.ap.plugin_connector.upgrade_plugin(author, plugin_name, task_context=ctx),
                ),
                kind='plugin-operation',
                name=f'plugin-upgrade-{plugin_name}',
                label=f'Upgrading plugin {plugin_name}',
                context=ctx,
                **self._task_scope(request_context),
            )
            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/<author>/<plugin_name>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            await self._require_authenticated_plugin_runtime_context(request_context)
            plugin = await self.ap.plugin_connector.get_plugin_info(author, plugin_name)
            if plugin is None:
                return self.http_status(404, -1, 'plugin not found')
            return self.success(data={'plugin': redact_plugin_secrets(plugin)})

        @self.route(
            '/<author>/<plugin_name>',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            execution_context = await self.ap.plugin_connector.require_workspace_context(request_context)
            delete_data = quart.request.args.get('delete_data', 'false').lower() == 'true'
            ctx = taskmgr.TaskContext.new()
            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(
                    execution_context,
                    lambda: self.ap.plugin_connector.delete_plugin(
                        author,
                        plugin_name,
                        delete_data=delete_data,
                        task_context=ctx,
                    ),
                ),
                kind='plugin-operation',
                name=f'plugin-remove-{plugin_name}',
                label=f'Removing plugin {plugin_name}',
                context=ctx,
                **self._task_scope(request_context),
            )
            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/<author>/<plugin_name>/config',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            snapshot = await self._get_stored_plugin_config(request_context, author, plugin_name)
            if snapshot is None:
                return self.http_status(404, -1, 'plugin not found')
            config, revision, _ = snapshot
            return self.success(data={'config': redact_plugin_secrets(config), 'revision': revision})

        @self.route(
            '/<author>/<plugin_name>/config',
            methods=['PUT'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            snapshot = await self._get_stored_plugin_config(request_context, author, plugin_name)
            if snapshot is None:
                return self.http_status(404, -1, 'plugin not found')
            current_config, revision, manifest = snapshot
            # Keep edit metadata outside the arbitrary, plugin-defined config keys.
            expected = quart.request.headers.get('X-LangBot-Config-Revision')
            if expected is not None and expected != revision:
                return self.http_status(409, 'plugin_config_conflict', 'Plugin configuration changed')
            try:
                incoming_config = await quart.request.json
            except Exception:
                incoming_config = None
            try:
                config = restore_plugin_secret_placeholders(
                    incoming_config,
                    current_config,
                )
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))
            config = coerce_plugin_config(config, manifest)
            await self._require_authenticated_plugin_runtime_context(request_context)
            try:
                receipt = await self.ap.plugin_connector.set_plugin_config(
                    author, plugin_name, config, expected_revision=revision
                )
            except PluginConfigConflict:
                return self.http_status(409, 'plugin_config_conflict', 'Plugin configuration changed')

            # Record which plugin was reconfigured and which keys actually moved.
            # The diff is computed over the *requested* payload (secrets restored
            # from the stored config) so a masked ``***`` round-trip never shows
            # up as a change; sensitive keys are redacted by ``changed_fields``.
            config_changes = settings_service.changed_fields(
                current_config if isinstance(current_config, dict) else {},
                config if isinstance(config, dict) else {},
            )
            rule = settings_service.ACTION_RULES_BY_ACTION.get('plugin_config')
            quart.g.operation_log_resource_id = f'{author}/{plugin_name}'
            quart.g.operation_log_changes = config_changes
            if rule is not None and config_changes:
                quart.g.operation_log_summary = settings_service.build_summary(rule, config_changes)
            return self.success(data=receipt if expected is not None else {})

        @self.route(
            '/<author>/<plugin_name>/readme',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            language = quart.request.args.get('language', 'en')
            readme = await self.ap.plugin_connector.get_plugin_readme(author, plugin_name, language=language)
            return self.success(data={'readme': readme})

        @self.route(
            '/<author>/<plugin_name>/logs',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.AUDIT_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            try:
                limit = int(quart.request.args.get('limit', 200))
            except (TypeError, ValueError):
                limit = 200
            level = quart.request.args.get('level') or None
            snapshot = await self.ap.plugin_connector.get_plugin_logs_snapshot(
                author, plugin_name, limit=limit, level=level
            )
            return self.success(data={'logs': snapshot['logs'], 'supported': snapshot['supported']})

        @self.route(
            '/<author>/<plugin_name>/authenticated-icon',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(
            author: str,
            plugin_name: str,
            request_context: RequestContext,
        ) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            try:
                icon_data = await self.ap.plugin_connector.get_plugin_icon(author, plugin_name)
                if not icon_data or not icon_data.get('plugin_icon_base64'):
                    return quart.Response('Icon not found', status=404)
            except (ValueError, ActionCallError) as exc:
                # A plugin that is not installed for this Workspace is a missing
                # resource, not a server fault: the WebUI asks for icons by plugin
                # identity and must be able to fall back silently.
                if isinstance(exc, (ActionCallError, PluginTombstonedError)) or _is_plugin_not_installed(exc):
                    return quart.Response('Icon not found', status=404)
                raise
            icon_bytes = await asyncio.to_thread(base64.b64decode, icon_data['plugin_icon_base64'])
            return quart.Response(icon_bytes, mimetype=icon_data.get('mime_type', 'image/svg+xml'))

        @self.route(
            '/<author>/<plugin_name>/authenticated-assets/<path:filepath>',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(
            author: str,
            plugin_name: str,
            filepath: str,
            request_context: RequestContext,
        ) -> quart.Response:
            await self._require_authenticated_plugin_runtime_context(request_context)
            asset_path = _normalize_plugin_asset_path(filepath)
            if asset_path is None:
                return quart.Response('Asset not found', status=404)
            try:
                asset_data = await self.ap.plugin_connector.get_plugin_assets(author, plugin_name, asset_path)
            except (ValueError, ActionCallError):
                return quart.Response('Asset not found', status=404)
            if not asset_data.get('asset_base64'):
                return quart.Response('Asset not found', status=404)
            asset_bytes = await asyncio.to_thread(base64.b64decode, asset_data['asset_base64'])
            return quart.Response(asset_bytes, mimetype=asset_data['mime_type'])

        @self.route(
            '/<author>/<plugin_name>/icon',
            methods=['GET'],
            auth_type=group.AuthType.NONE,
        )
        async def _(author: str, plugin_name: str) -> quart.Response:
            try:
                await self._require_public_plugin_runtime_context()
                icon_data = await self.ap.plugin_connector.get_plugin_icon(author, plugin_name)
                if not icon_data or not icon_data.get('plugin_icon_base64'):
                    return quart.Response('Icon not found', status=404)
                icon_bytes = await asyncio.to_thread(base64.b64decode, icon_data['plugin_icon_base64'])
                return quart.Response(icon_bytes, mimetype=icon_data.get('mime_type', 'image/svg+xml'))
            except (ValueError, ActionCallError, WorkspaceNotFoundError):
                return quart.Response('Icon not found', status=404)

        @self.route(
            '/<author>/<plugin_name>/assets/<path:filepath>',
            methods=['GET'],
            auth_type=group.AuthType.NONE,
        )
        async def _(author: str, plugin_name: str, filepath: str) -> quart.Response:
            try:
                await self._require_public_plugin_runtime_context()
                asset_path = _normalize_plugin_asset_path(filepath)
                if asset_path is None:
                    return quart.Response('Asset not found', status=404)

                asset_data = await self.ap.plugin_connector.get_plugin_assets(author, plugin_name, asset_path)
                if not asset_data.get('asset_base64'):
                    return quart.Response('Asset not found', status=404)
                asset_bytes = await asyncio.to_thread(
                    base64.b64decode,
                    asset_data['asset_base64'],
                )
                mime_type = asset_data['mime_type']
                resp = quart.Response(asset_bytes, mimetype=mime_type)
            except (ValueError, ActionCallError, WorkspaceNotFoundError):
                return quart.Response('Asset not found', status=404)
            # CSP for HTML pages served to sandboxed iframes (opaque origin).
            # 'self' doesn't work in sandboxed iframes — use actual server origin.
            if mime_type and mime_type.startswith('text/html'):
                origin = _get_request_origin()
                resp.headers['Content-Security-Policy'] = (
                    f'default-src {origin}; '
                    f"script-src {origin} 'unsafe-inline'; "
                    f"style-src {origin} 'unsafe-inline'; "
                    f'img-src {origin} data:; '
                    f'connect-src {origin}; '
                    "frame-src 'none'; "
                    "object-src 'none'"
                )
            return resp

        @self.route(
            '/<author>/<plugin_name>/page-api',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """Forward a page API request to the plugin."""
            await self._require_authenticated_plugin_runtime_context(request_context)
            data = await quart.request.json
            if not isinstance(data, dict):
                return self.http_status(400, -1, 'invalid request body')

            page_id = data.get('page_id', '')
            endpoint = data.get('endpoint', '')
            method = data.get('method', 'POST')
            body = data.get('body')
            if not isinstance(page_id, str) or not isinstance(endpoint, str) or not isinstance(method, str):
                return self.http_status(400, -1, 'invalid page api request')
            if not endpoint.startswith('/') or '..' in endpoint:
                return self.http_status(400, -1, 'invalid endpoint')

            result = await self.ap.plugin_connector.handle_page_api(
                author, plugin_name, page_id, endpoint, method.upper(), body
            )
            if result.get('error'):
                return self.http_status(400, -1, result['error'])
            return self.success(data=result.get('data'))

        @self.route(
            '/<author>/<plugin_name>/webhooks',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """List the public webhook URLs exposed by a plugin's Webhook components."""
            from .....api.application.contracts import ApplicationAPIException

            try:
                data = await self.ap.application_api.execute(
                    'plugin.webhooks', request_context, {'author': author, 'plugin_name': plugin_name}
                )
            except ApplicationAPIException as exc:
                return quart.jsonify(
                    {'code': exc.error.code, 'msg': exc.error.message, 'data': exc.error.details}
                ), exc.error.status_code
            return self.success(data=data)

        @self.route(
            '/<author>/<plugin_name>/webhooks/deliveries',
            methods=['GET'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(author: str, plugin_name: str, request_context: RequestContext) -> str:
            """Recent requests received by a plugin's Webhook components."""
            from .....api.application.contracts import ApplicationAPIException

            args = quart.request.args
            payload: dict = {'author': author, 'plugin_name': plugin_name}
            for key in ('webhook_name', 'status'):
                if args.get(key):
                    payload[key] = args[key]
            for key in ('limit', 'offset'):
                if args.get(key):
                    try:
                        payload[key] = int(args[key])
                    except ValueError:
                        return self.http_status(400, 'invalid_input', f'{key} must be an integer')
            try:
                data = await self.ap.application_api.execute('plugin.webhooks.deliveries', request_context, payload)
            except ApplicationAPIException as exc:
                return quart.jsonify(
                    {'code': exc.error.code, 'msg': exc.error.message, 'data': exc.error.details}
                ), exc.error.status_code
            return self.success(data=data)

        @self.route(
            '/github/refs',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            return await self._github_query('plugin.github.refs', request_context)

        @self.route(
            '/github/releases',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            return await self._github_query('plugin.github.releases', request_context)

        @self.route(
            '/github/release-assets',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_VIEW,
        )
        async def _(request_context: RequestContext) -> str:
            """Get assets from a specific GitHub release"""
            data = await group.require_json_object()
            await self._require_authenticated_plugin_runtime_context(request_context)
            owner = data.get('owner', '')
            repo = data.get('repo', '')
            release_id = data.get('release_id', '')

            if not all([owner, repo, release_id]):
                return self.http_status(400, -1, 'Missing required parameters')

            try:
                # Fetch release assets from GitHub API
                url = f'https://api.github.com/repos/{owner}/{repo}/releases/{release_id}'
                async with httpx.AsyncClient(
                    trust_env=True,
                    follow_redirects=True,
                    timeout=10,
                    event_hooks=httpclient.httpx_response_limit_hooks(),
                ) as client:
                    response = await client.get(
                        url,
                    )
                    response.raise_for_status()
                    release = await httpclient.parse_json_response(response)

                # Format assets data for frontend
                formatted_assets = []
                for asset in release.get('assets', []):
                    formatted_assets.append(
                        {
                            'id': asset['id'],
                            'name': asset['name'],
                            'size': asset['size'],
                            'download_url': asset['browser_download_url'],
                            'content_type': asset['content_type'],
                        }
                    )

                # add zipball as a downloadable asset
                # formatted_assets.append(
                #     {
                #         "id": 0,
                #         "name": "Source code (zip)",
                #         "size": -1,
                #         "download_url": release["zipball_url"],
                #         "content_type": "application/zip",
                #     }
                # )

                return self.success(data={'assets': formatted_assets})
            except httpx.RequestError:
                raise

        @self.route(
            '/install/github',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            """Install plugin from GitHub release asset"""
            limit_error = await self._check_extensions_limit(request_context)
            if limit_error is not None:
                return limit_error

            data = await quart.request.json or {}
            try:
                if any(key in data for key in ('mirror', 'mirrors', 'github_mirror', 'mirror_url')):
                    raise ValueError('GitHub sources are configured by the operator')
                install_info = validate_github_plugin_install_info(
                    {
                        'source_type': data.get('source_type', 'release'),
                        'allow_incompatible': data.get('allow_incompatible') is True,
                        'ref': data.get('ref'),
                        'source_subdir': data.get('source_subdir', ''),
                        'asset_url': data.get('asset_url'),
                        'asset_id': data.get('asset_id'),
                        'release_id': data.get('release_id'),
                        'owner': data.get('owner'),
                        'repo': data.get('repo'),
                        'release_tag': data.get('release_tag'),
                        'github_url': f'https://github.com/{data.get("owner", "")}/{data.get("repo", "")}',
                    }
                )
            except ValueError as exc:
                return self.http_status(400, -1, str(exc))

            owner = install_info['owner']
            repo = install_info['repo']
            release_tag = install_info.get('release_tag') or install_info['ref']
            # Name the installed extension in the trace. GitHub installs carry
            # owner/repo in the body, which the audit identity resolver can also
            # read, but publishing it here keeps the trace correct regardless of
            # how the request was encoded.
            quart.g.operation_log_resource_id = f'{owner}/{repo}'

            execution_context = await self.ap.plugin_connector.require_workspace_context(request_context)

            ctx = taskmgr.TaskContext.new()
            ctx.metadata['plugin_name'] = f'{owner}/{repo}'
            ctx.metadata['install_source'] = 'github'

            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(
                    execution_context,
                    lambda: self.ap.plugin_connector.install_plugin(
                        PluginInstallSource.GITHUB,
                        install_info,
                        task_context=ctx,
                    ),
                ),
                kind='plugin-operation',
                name='plugin-install-github',
                label=f'Installing plugin from GitHub {owner}/{repo}@{release_tag}',
                context=ctx,
                **self._task_scope(request_context),
            )

            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/install/marketplace',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            data = await group.require_json_object()
            limit_error = await self._check_extensions_limit(request_context)
            if limit_error is not None:
                return limit_error

            plugin_author = data.get('plugin_author', '')
            plugin_name = data.get('plugin_name', '')
            quart.g.operation_log_resource_id = f'{plugin_author}/{plugin_name}'
            execution_context = await self.ap.plugin_connector.require_workspace_context(request_context)

            ctx = taskmgr.TaskContext.new()
            ctx.metadata['plugin_name'] = f'{plugin_author}/{plugin_name}'
            ctx.metadata['install_source'] = 'marketplace'
            from .....api.application.plugin_operations import install_marketplace_task

            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(
                    execution_context,
                    lambda: install_marketplace_task(self.ap, request_context, data, ctx),
                ),
                kind='plugin-operation',
                name='plugin-install-marketplace',
                label=f'Installing plugin from marketplace {plugin_author}/{plugin_name}',
                context=ctx,
                **self._task_scope(request_context),
            )

            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/install/local',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            limit_error = await self._check_extensions_limit(request_context)
            if limit_error is not None:
                return limit_error

            file = (await quart.request.files).get('file')
            if file is None:
                return self.http_status(400, -1, 'file is required')

            file_bytes = file.read()
            form = await quart.request.form
            administrator_force = form.get('administrator_force', '').strip().lower() == 'true'
            # A local upload is multipart with no JSON body, so the archive
            # filename is the only identity available for the trace.
            quart.g.operation_log_resource_id = file.filename or 'local plugin'
            execution_context = await self.ap.plugin_connector.require_workspace_context(request_context)

            data = {
                'plugin_file': file_bytes,
                'administrator_force': administrator_force,
                'allow_incompatible': form.get('allow_incompatible', '').lower() == 'true',
            }

            ctx = taskmgr.TaskContext.new()
            ctx.metadata['plugin_name'] = file.filename or 'local plugin'
            ctx.metadata['install_source'] = 'local'
            wrapper = self.ap.task_mgr.create_user_task(
                self._run_fenced_plugin_operation(
                    execution_context,
                    lambda: self.ap.plugin_connector.install_plugin(
                        PluginInstallSource.LOCAL,
                        data,
                        task_context=ctx,
                    ),
                ),
                kind='plugin-operation',
                name='plugin-install-local',
                label=f'Installing plugin from local {file.filename}',
                context=ctx,
                **self._task_scope(request_context),
            )

            return self.success(data={'task_id': wrapper.id})

        @self.route(
            '/install/local/preview',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            await self._require_authenticated_plugin_runtime_context(request_context)
            file = (await quart.request.files).get('file')
            if file is None:
                return self.http_status(400, -1, 'file is required')

            file_bytes = file.read()
            try:
                manifest, requirements, names = await asyncio.to_thread(
                    inspect_plugin_archive_metadata,
                    file_bytes,
                )
                spec = manifest.get('spec') or {}
                components = spec.get('components') or {}
                component_counts = self._count_plugin_components(components, names)
                component_types = list(component_counts.keys())

                return self.success(
                    data={
                        'filename': file.filename or 'local plugin',
                        'size': len(file_bytes),
                        'manifest': manifest,
                        'compatibility': compatibility(manifest),
                        'metadata': manifest.get('metadata') or {},
                        'component_types': component_types,
                        'component_counts': component_counts,
                        'requirements': requirements,
                        'file_count': len(names),
                    }
                )
            except (zipfile.BadZipFile, ValueError) as exc:
                return self.http_status(400, -1, str(exc) or 'invalid .lbpkg file')
            except Exception:
                raise

        @self.route(
            '/config-files',
            methods=['POST'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(request_context: RequestContext) -> str:
            """Upload a file for plugin configuration"""
            await self._require_authenticated_plugin_runtime_context(request_context)
            file = (await quart.request.files).get('file')
            if file is None:
                return self.http_status(400, -1, 'file is required')

            # Check file size (10MB limit)
            MAX_FILE_SIZE = 10 * 1024 * 1024  # 10MB
            file_bytes = file.read()
            if len(file_bytes) > MAX_FILE_SIZE:
                return self.http_status(400, -1, 'file size exceeds 10MB limit')

            original_filename = file.filename or 'config.bin'
            _, ext = os.path.splitext(original_filename)
            logical_key = f'plugin_config_{uuid.uuid4().hex}{ext}'
            file_key = await self.ap.storage_mgr.save_scoped(
                request_context,
                owner_type='plugin_config',
                owner=request_context.workspace_uuid,
                key=logical_key,
                value=file_bytes,
            )

            return self.success(data={'file_key': file_key})

        @self.route(
            '/config-files/<path:file_key>',
            methods=['DELETE'],
            auth_type=group.AuthType.USER_TOKEN_OR_API_KEY,
            permission=Permission.RESOURCE_MANAGE,
        )
        async def _(file_key: str, request_context: RequestContext) -> str:
            """Delete a plugin configuration file"""
            await self._require_authenticated_plugin_runtime_context(request_context)
            if not self.ap.storage_mgr.is_scoped_object_key(file_key, expected_owner_type='plugin_config'):
                return self.http_status(400, -1, 'invalid file key')

            try:
                await self.ap.storage_mgr.delete_scoped_object_key(
                    request_context,
                    file_key,
                    expected_owner_type='plugin_config',
                )
                return self.success(data={'deleted': True})
            except Exception:
                raise
