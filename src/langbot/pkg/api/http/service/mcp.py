from __future__ import annotations

from ....i18n import t

import asyncio
import copy
import re
import secrets
import time
import uuid

import httpx
import sqlalchemy

from ....core import app, taskmgr
from ....core.task_boundary import create_detached_task
from ....entity.persistence import mcp as persistence_mcp
from ....entity.persistence import plugin as persistence_plugin
from ....provider.tools.loaders.mcp import MCPSessionStatus, RuntimeMCPSession
from ....provider.tools.loaders import mcp_oauth
from ....provider.tools.loaders.mcp_policy import require_stdio_mcp_enabled
from ....workspace.errors import WorkspaceNotFoundError
from ..context import ExecutionContext
from .secrets import is_url_key, redact_url_secrets, restore_url_secret_placeholders
from .tenant import TenantContext, require_workspace_uuid, scope_statement


_SECRET_MASK = '***'
_MISSING_SECRET = object()
_SENSITIVE_CONFIG_NAMES = frozenset(
    {
        'api_key',
        'apikey',
        'auth',
        'authorization',
        'cookie',
        'credentials',
        'database_url',
        'dsn',
        'key',
        'proxy_authorization',
        'set_cookie',
    }
)
_SENSITIVE_CONFIG_TOKENS = frozenset(
    {
        'credential',
        'credentials',
        'passwd',
        'password',
        'secret',
        'token',
    }
)
_SENSITIVE_KEY_QUALIFIERS = frozenset(
    {
        'access',
        'api',
        'auth',
        'bearer',
        'client',
        'debug',
        'encryption',
        'private',
        'signing',
    }
)


def _validate_mcp_mode(mode: object) -> None:
    if mode not in ('stdio', 'remote', 'sse', 'http'):
        raise ValueError('MCP server mode must be one of: stdio, remote, sse, http')


def _normalize_config_key(key: object) -> str:
    value = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(key or ''))
    return re.sub(r'[^a-zA-Z0-9]+', '_', value).strip('_').lower()


def _is_sensitive_config_key(key: object) -> bool:
    normalized = _normalize_config_key(key)
    if normalized in _SENSITIVE_CONFIG_NAMES:
        return True
    tokens = frozenset(token for token in normalized.split('_') if token)
    if tokens & _SENSITIVE_CONFIG_TOKENS:
        return True
    return 'key' in tokens and bool(tokens & _SENSITIVE_KEY_QUALIFIERS)


def _mask_secret_structure(value):
    if isinstance(value, dict):
        return {key: _mask_secret_structure(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_secret_structure(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_secret_structure(item) for item in value)
    if value is None or value == '':
        return value
    return _SECRET_MASK


_MCP_PLACEHOLDER = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')


def unfilled_mcp_placeholders(extra_args) -> list[str]:
    """Return placeholder names still present in a remote MCP's url/headers."""

    if not isinstance(extra_args, dict):
        return []
    values = [str(extra_args.get('url') or '')]
    headers = extra_args.get('headers')
    if isinstance(headers, dict):
        values.extend(str(v) for v in headers.values())
    names: list[str] = []
    for value in values:
        for name in _MCP_PLACEHOLDER.findall(value):
            if name not in names:
                names.append(name)
    return names


def redact_mcp_secrets(value):
    """Return a recursively redacted copy of MCP configuration data."""

    if isinstance(value, dict):
        return {
            key: (
                _mask_secret_structure(item)
                if _is_sensitive_config_key(key)
                else redact_url_secrets(item)
                if is_url_key(key)
                else redact_mcp_secrets(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_mcp_secrets(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_mcp_secrets(item) for item in value)
    return value


def restore_mcp_secret_placeholders(value, current_value=_MISSING_SECRET, *, sensitive: bool = False):
    """Restore masked leaves from the current MCP config before a write."""

    if sensitive and value == _SECRET_MASK:
        if current_value is _MISSING_SECRET:
            raise ValueError('Masked MCP secret has no existing value')
        return copy.deepcopy(current_value)
    if isinstance(value, dict):
        current_mapping = current_value if isinstance(current_value, dict) else {}
        return {
            key: (
                restore_url_secret_placeholders(
                    item,
                    current_mapping.get(key, _MISSING_SECRET),
                )
                if not sensitive and not _is_sensitive_config_key(key) and is_url_key(key)
                else restore_mcp_secret_placeholders(
                    item,
                    current_mapping.get(key, _MISSING_SECRET),
                    sensitive=sensitive or _is_sensitive_config_key(key),
                )
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        current_items = current_value if isinstance(current_value, (list, tuple)) else ()
        return [
            restore_mcp_secret_placeholders(
                item,
                current_items[index] if index < len(current_items) else _MISSING_SECRET,
                sensitive=sensitive,
            )
            for index, item in enumerate(value)
        ]
    if isinstance(value, tuple):
        current_items = current_value if isinstance(current_value, (list, tuple)) else ()
        return tuple(
            restore_mcp_secret_placeholders(
                item,
                current_items[index] if index < len(current_items) else _MISSING_SECRET,
                sensitive=sensitive,
            )
            for index, item in enumerate(value)
        )
    return value


class MCPService:
    """Workspace-scoped MCP configuration and runtime facade."""

    ap: app.Application

    def __init__(self, ap: app.Application) -> None:
        self.ap = ap
        self._oauth_token_locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._oauth_store = mcp_oauth.MCPOAuthCredentialStore(ap)

    async def _oauth_http_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=mcp_oauth.MCP_OAUTH_REQUEST_TIMEOUT_SECONDS,
            follow_redirects=True,
            headers={'User-Agent': 'LangBot'},
        )

    async def get_oauth_status(self, context: TenantContext, server_name: str) -> dict:
        """Return a secret-free OAuth connection summary for the WebUI."""

        execution_context, server = await self._require_server(context, server_name)
        return await self._oauth_status_for(execution_context, server)

    async def _oauth_status_for(self, execution_context: ExecutionContext, server: dict) -> dict:
        supported = str(server.get('mode') or '').strip() != 'stdio'
        status = {
            'supported': supported,
            'status': 'disconnected',
            'connected': False,
            'authorization_pending': False,
            'expires_at': None,
            'resource': None,
        }
        if not supported:
            return status
        try:
            record = await self._oauth_store.get(execution_context.workspace_uuid, str(server.get('uuid') or ''))
        except mcp_oauth.MCPOAuthError as exc:
            self.ap.logger.warning(f'MCP OAuth status unavailable for {server.get("name")}: {exc}')
            return status
        if record is None:
            return status

        payload = record.payload
        pending = payload.get('pending')
        tokens = mcp_oauth.tokens_from_dict(payload.get('tokens'))
        invalid = bool(payload.get('invalid'))
        connected = bool(tokens and not invalid)
        if connected:
            state = 'connected'
        elif pending:
            state = 'authorization_pending'
        elif invalid or tokens:
            state = 'expired'
        else:
            state = 'disconnected'
        status.update(
            {
                'status': state,
                'connected': connected,
                'authorization_pending': bool(pending) and not connected,
                'expires_at': tokens.expires_at if tokens else None,
                'resource': payload.get('resource'),
            }
        )
        return status

    async def start_oauth_authorization(
        self,
        context: TenantContext,
        server_name: str,
        *,
        force: bool = False,
    ) -> dict:
        """Discover the authorization server and return a PKCE authorize URL."""

        execution_context, server = await self._require_server(context, server_name)
        if str(server.get('mode') or '').strip() == 'stdio':
            raise ValueError(t('OAuth authorization is only available for remote MCP servers'))
        extra_args = server.get('extra_args') if isinstance(server.get('extra_args'), dict) else {}
        resource_url = str(extra_args.get('url') or '').strip()
        if not resource_url:
            raise ValueError(t('MCP server URL is required for OAuth authorization'))
        resource = mcp_oauth.canonical_resource_url(resource_url)

        try:
            record = await self._oauth_store.get(execution_context.workspace_uuid, str(server['uuid']))
        except mcp_oauth.MCPOAuthError as exc:
            raise ValueError(str(exc)) from exc
        payload = dict(record.payload) if record else {}
        previous_resource = payload.get('resource')
        protected_metadata = mcp_oauth.protected_resource_from_dict(payload.get('protected_resource'))
        server_metadata = mcp_oauth.server_metadata_from_dict(payload.get('server_metadata'))
        client = mcp_oauth.client_from_dict(payload.get('client'))
        redirect_uri = mcp_oauth.oauth_callback_url(self.ap)
        challenge = None
        loader = getattr(getattr(self.ap, 'tool_mgr', None), 'mcp_tool_loader', None)
        session = loader.get_session(execution_context, server_name) if loader is not None else None
        if session is not None:
            challenge = getattr(session, 'oauth_challenge', None)
        advertised_metadata_url = getattr(challenge, 'resource_metadata_url', None)
        if not advertised_metadata_url and protected_metadata is not None:
            advertised_metadata_url = protected_metadata.metadata_url
        scope = getattr(challenge, 'scope', None) or payload.get('scope') or None

        reusable = (
            not force
            and previous_resource == resource
            and protected_metadata is not None
            and server_metadata is not None
            and client is not None
            and redirect_uri in client.redirect_uris
        )
        if not reusable:
            try:
                async with await self._oauth_http_client() as http_client:
                    protected_metadata = await mcp_oauth.discover_protected_resource(
                        http_client,
                        resource,
                        advertised_metadata_url,
                    )
                    if not protected_metadata.authorization_servers:
                        raise mcp_oauth.MCPOAuthError(
                            'Protected resource metadata does not name an authorization server',
                            code='invalid_metadata',
                        )
                    server_metadata = await mcp_oauth.discover_authorization_server(
                        http_client,
                        protected_metadata.authorization_servers[0],
                    )
                    client = await mcp_oauth.register_client(
                        http_client,
                        server_metadata,
                        redirect_uri,
                        scope=scope,
                    )
            except mcp_oauth.MCPOAuthError as exc:
                raise ValueError(str(exc)) from exc

        if protected_metadata is None or server_metadata is None or client is None:
            raise ValueError(t('OAuth discovery did not complete'))

        resource = mcp_oauth.canonical_resource_url(protected_metadata.resource or resource)
        pkce = mcp_oauth.generate_pkce_pair()
        state = f'{execution_context.workspace_uuid}.{server["uuid"]}.{secrets.token_urlsafe(32)}'
        now = time.time()
        pending = {
            'state': state,
            'code_verifier': pkce.verifier,
            'redirect_uri': redirect_uri,
            'resource': resource,
            'scope': scope,
            'created_at': now,
            'expires_at': now + mcp_oauth.MCP_OAUTH_PENDING_TTL_SECONDS,
        }
        payload.update(
            {
                'protected_resource': mcp_oauth.protected_resource_to_dict(protected_metadata),
                'server_metadata': mcp_oauth.server_metadata_to_dict(server_metadata),
                'client': mcp_oauth.client_to_dict(client),
                'resource': resource,
                'redirect_uri': redirect_uri,
                'scope': scope,
                'pending': pending,
            }
        )
        try:
            await self._oauth_store.put(
                execution_context.workspace_uuid,
                str(server['uuid']),
                payload,
                expected_version=record.version if record else 0,
            )
        except mcp_oauth.MCPOAuthError as exc:
            raise ValueError(str(exc)) from exc

        return {
            'authorization_url': mcp_oauth.build_authorization_url(
                server_metadata,
                client,
                redirect_uri=redirect_uri,
                state=state,
                code_challenge=pkce.challenge,
                resource=resource,
                scope=scope,
            ),
            'state': state,
            'redirect_uri': redirect_uri,
        }

    @staticmethod
    def _parse_oauth_state(state: str) -> tuple[str, str]:
        parts = str(state or '').split('.', 2)
        if len(parts) != 3:
            raise ValueError('Invalid OAuth state')
        try:
            workspace_uuid = str(uuid.UUID(parts[0]))
            server_uuid = str(uuid.UUID(parts[1]))
        except (ValueError, AttributeError) as exc:
            raise ValueError('Invalid OAuth state') from exc
        return workspace_uuid, server_uuid

    async def _execution_context_for_workspace(self, workspace_uuid: str) -> ExecutionContext:
        binding = await self.ap.workspace_service.get_execution_binding(workspace_uuid)
        if binding.instance_uuid is None or not isinstance(binding.placement_generation, int):
            raise ValueError('Workspace execution binding is unavailable')
        return ExecutionContext(
            instance_uuid=binding.instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=binding.placement_generation,
        )

    async def complete_oauth_authorization(
        self,
        state: str,
        code: str | None = None,
        *,
        error: str | None = None,
        error_description: str | None = None,
    ) -> dict:
        """Exchange an authorization callback code and start the MCP session."""

        workspace_uuid, server_uuid = self._parse_oauth_state(state)
        execution_context = await self._execution_context_for_workspace(workspace_uuid)
        record = await self._oauth_store.get(workspace_uuid, server_uuid)
        if record is None:
            raise ValueError(t('OAuth authorization request not found'))
        payload = dict(record.payload)
        pending = payload.get('pending')
        if not isinstance(pending, dict) or pending.get('state') != state:
            raise ValueError(t('OAuth authorization request is invalid or expired'))
        if float(pending.get('expires_at') or 0) <= time.time():
            payload.pop('pending', None)
            await self._oauth_store.put(workspace_uuid, server_uuid, payload, expected_version=record.version)
            raise ValueError(t('OAuth authorization request expired'))

        def clear_pending(invalid: bool = False) -> dict:
            remaining = dict(payload)
            remaining.pop('pending', None)
            if invalid:
                remaining['invalid'] = True
            return remaining

        if error:
            await self._oauth_store.put(
                workspace_uuid,
                server_uuid,
                clear_pending(invalid=True),
                expected_version=record.version,
            )
            detail = str(error_description or error)
            raise ValueError(t('OAuth authorization was denied: {detail}', detail=detail))
        if not code:
            raise ValueError(t('OAuth authorization code is missing'))

        server_metadata = mcp_oauth.server_metadata_from_dict(payload.get('server_metadata'))
        client = mcp_oauth.client_from_dict(payload.get('client'))
        if server_metadata is None or client is None:
            raise ValueError(t('OAuth authorization request is incomplete'))
        try:
            async with await self._oauth_http_client() as http_client:
                tokens = await mcp_oauth.exchange_authorization_code(
                    http_client,
                    server_metadata,
                    client,
                    code=code,
                    code_verifier=str(pending.get('code_verifier') or ''),
                    redirect_uri=str(pending.get('redirect_uri') or ''),
                    resource=pending.get('resource'),
                )
        except mcp_oauth.MCPOAuthError as exc:
            invalid = exc.code in {
                'invalid_grant',
                'invalid_client',
                'invalid_request',
                'unauthorized_client',
                'access_denied',
            }
            await self._oauth_store.put(
                workspace_uuid,
                server_uuid,
                clear_pending(invalid=invalid),
                expected_version=record.version,
            )
            raise ValueError(str(exc)) from exc

        payload.pop('pending', None)
        payload['tokens'] = mcp_oauth.tokens_to_dict(tokens)
        payload['invalid'] = False
        payload['resource'] = pending.get('resource') or payload.get('resource')
        payload['scope'] = tokens.scope or pending.get('scope') or payload.get('scope')
        await self._oauth_store.put(workspace_uuid, server_uuid, payload, expected_version=record.version)

        server = await self._get_mcp_server_by_uuid_raw(execution_context, server_uuid)
        if server is not None:
            await self._restart_mcp_server(execution_context, server)
        return await self._oauth_status_for(execution_context, server or {'mode': 'remote'})

    async def disconnect_oauth(self, context: TenantContext, server_name: str) -> dict:
        execution_context, server = await self._require_server(context, server_name)
        await self._oauth_store.delete(execution_context.workspace_uuid, str(server['uuid']))
        await self._restart_mcp_server(execution_context, server)
        return await self._oauth_status_for(execution_context, server)

    async def _restart_mcp_server(self, execution_context: ExecutionContext, server: dict) -> None:
        loader = getattr(getattr(self.ap, 'tool_mgr', None), 'mcp_tool_loader', None)
        if loader is None:
            return
        name = server['name']
        if loader.has_session(execution_context, name):
            await loader.remove_mcp_server(execution_context, name)
        if not bool(server.get('enable', True)):
            return
        task = create_detached_task(
            loader.host_mcp_server(execution_context, server),
            after_commit_manager=self.ap.persistence_mgr,
            workspace_uuid=execution_context.workspace_uuid,
        )
        tracker = getattr(loader, 'track_hosted_task', None)
        if callable(tracker):
            tracker(task, execution_context)
        else:
            loader._hosted_mcp_tasks.append(task)

    async def get_oauth_access_token(
        self,
        execution_context: ExecutionContext,
        server_config: dict,
    ) -> str | None:
        """Return a usable access token, refreshing it shortly before expiry.

        A missing credential is not an error: the caller should fall back to
        static headers, if any. Invalid/revoked credentials return ``None`` so
        the connection surfaces ``oauth_required`` and the user can reauthorize.
        """

        server_uuid = str(server_config.get('uuid') or '').strip()
        workspace_uuid = execution_context.workspace_uuid
        if not server_uuid or not workspace_uuid:
            return None
        try:
            record = await self._oauth_store.get(workspace_uuid, server_uuid)
        except mcp_oauth.MCPOAuthError as exc:
            self.ap.logger.warning(f'MCP OAuth credentials unavailable for {server_config.get("name")}: {exc}')
            return None
        if record is None:
            return None
        payload = record.payload
        if payload.get('invalid'):
            return None
        tokens = mcp_oauth.tokens_from_dict(payload.get('tokens'))
        if tokens is None:
            return None
        if tokens.expires_at > time.time() + mcp_oauth.MCP_OAUTH_REFRESH_SKEW_SECONDS:
            return tokens.access_token
        if not tokens.refresh_token:
            return tokens.access_token if tokens.expires_at > time.time() else None

        lock_key = (workspace_uuid, server_uuid)
        lock = self._oauth_token_locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._oauth_token_locks[lock_key] = lock
        async with lock:
            try:
                record = await self._oauth_store.get(workspace_uuid, server_uuid)
            except mcp_oauth.MCPOAuthError:
                return None
            if record is None:
                return None
            payload = record.payload
            if payload.get('invalid'):
                return None
            tokens = mcp_oauth.tokens_from_dict(payload.get('tokens'))
            if tokens is None:
                return None
            if tokens.expires_at > time.time() + mcp_oauth.MCP_OAUTH_REFRESH_SKEW_SECONDS:
                return tokens.access_token
            if not tokens.refresh_token:
                return tokens.access_token if tokens.expires_at > time.time() else None
            server_metadata = mcp_oauth.server_metadata_from_dict(payload.get('server_metadata'))
            client = mcp_oauth.client_from_dict(payload.get('client'))
            if server_metadata is None or client is None:
                return tokens.access_token if tokens.expires_at > time.time() else None
            try:
                async with await self._oauth_http_client() as http_client:
                    refreshed = await mcp_oauth.refresh_access_token(
                        http_client,
                        server_metadata,
                        client,
                        refresh_token=tokens.refresh_token,
                        resource=payload.get('resource'),
                    )
            except mcp_oauth.MCPOAuthError as exc:
                self.ap.logger.warning(f'MCP OAuth token refresh failed for {server_config.get("name")}: {exc}')
                if exc.code in {
                    'invalid_grant',
                    'invalid_client',
                    'unauthorized_client',
                    'invalid_request',
                }:
                    payload['invalid'] = True
                    payload.pop('tokens', None)
                    try:
                        await self._oauth_store.put(
                            workspace_uuid,
                            server_uuid,
                            payload,
                            expected_version=record.version,
                        )
                    except mcp_oauth.MCPOAuthError:
                        pass
                    return None
                return tokens.access_token if tokens.expires_at > time.time() else None
            payload['tokens'] = mcp_oauth.tokens_to_dict(refreshed)
            payload['invalid'] = False
            try:
                await self._oauth_store.put(
                    workspace_uuid,
                    server_uuid,
                    payload,
                    expected_version=record.version,
                )
            except mcp_oauth.MCPOAuthError as exc:
                self.ap.logger.warning(
                    f'MCP OAuth token refresh could not be saved for {server_config.get("name")}: {exc}'
                )
            return refreshed.access_token

    async def _execution_context(self, context: TenantContext) -> ExecutionContext:
        workspace_uuid = require_workspace_uuid(context)
        instance_uuid = str(getattr(context, 'instance_uuid', '') or '').strip()
        generation = getattr(context, 'placement_generation', None)
        if not instance_uuid or not isinstance(generation, int) or isinstance(generation, bool) or generation <= 0:
            raise ValueError('MCP operations require an explicit fenced execution context')
        binding = await self.ap.workspace_service.get_execution_binding(
            workspace_uuid,
            expected_generation=generation,
        )
        if binding.instance_uuid != instance_uuid:
            raise ValueError('MCP execution context belongs to another LangBot instance')
        return ExecutionContext(
            instance_uuid=instance_uuid,
            workspace_uuid=workspace_uuid,
            placement_generation=generation,
            bot_uuid=getattr(context, 'bot_uuid', None),
            pipeline_uuid=getattr(context, 'pipeline_uuid', None),
            query_uuid=getattr(context, 'query_uuid', None),
        )

    async def get_runtime_info(self, context: TenantContext, server_name: str) -> dict | None:
        execution_context = await self._execution_context(context)
        session = self.ap.tool_mgr.mcp_tool_loader.get_session(execution_context, server_name)
        return session.get_runtime_info_dict() if session else None

    async def get_mcp_servers(self, context: TenantContext, contain_runtime_info: bool = False) -> list[dict]:
        execution_context = await self._execution_context(context)
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(sqlalchemy.select(persistence_mcp.MCPServer), persistence_mcp.MCPServer, context)
        )
        serialized_servers = [
            redact_mcp_secrets(self.ap.persistence_mgr.serialize_model(persistence_mcp.MCPServer, server))
            for server in result.all()
        ]
        if contain_runtime_info:
            for server in serialized_servers:
                session = self.ap.tool_mgr.mcp_tool_loader.get_session(execution_context, server['name'])
                server['runtime_info'] = session.get_runtime_info_dict() if session else None
        return serialized_servers

    async def create_mcp_server(self, context: TenantContext, server_data: dict) -> str:
        execution_context = await self._execution_context(context)
        workspace_uuid = execution_context.workspace_uuid

        _validate_mcp_mode(server_data.get('mode'))

        # This gate is independent of Box availability.  Cloud v2 disables
        # stdio MCP even though Box Runtime itself remains available.
        require_stdio_mcp_enabled(self.ap, server_data)

        from .workspace_limits import workspace_limits

        limitation = await workspace_limits(self.ap, workspace_uuid)
        max_extensions = limitation.get('max_extensions', -1)
        if max_extensions >= 0:
            mcp_count_result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(sqlalchemy.func.count(persistence_mcp.MCPServer.uuid)).where(
                    persistence_mcp.MCPServer.workspace_uuid == workspace_uuid
                )
            )
            plugin_count_result = await self.ap.persistence_mgr.execute_async(
                sqlalchemy.select(sqlalchemy.func.count())
                .select_from(persistence_plugin.PluginSetting)
                .where(persistence_plugin.PluginSetting.workspace_uuid == workspace_uuid)
            )
            if (mcp_count_result.scalar() or 0) + (plugin_count_result.scalar() or 0) >= max_extensions:
                raise ValueError(
                    t('Maximum number of {resource} ({limit}) reached', resource=t('extensions'), limit=max_extensions)
                )

        payload = dict(server_data)
        payload.pop('workspace_uuid', None)
        server_name = str(payload.get('name') or '').strip()
        if not server_name:
            raise ValueError('MCP server name is required')
        payload['name'] = server_name
        payload['workspace_uuid'] = workspace_uuid
        payload['uuid'] = str(uuid.uuid4())

        existing_result = await self.ap.persistence_mgr.execute_async(
            sqlalchemy.select(persistence_mcp.MCPServer).where(
                persistence_mcp.MCPServer.workspace_uuid == workspace_uuid,
                persistence_mcp.MCPServer.name == server_name,
            )
        )
        if existing_result.first() is not None:
            raise ValueError(t('MCP server already exists: {name}', name=server_name))

        await self.ap.persistence_mgr.execute_async(sqlalchemy.insert(persistence_mcp.MCPServer).values(payload))
        created = await self._get_mcp_server_by_uuid_raw(execution_context, payload['uuid'])
        if created and self.ap.tool_mgr.mcp_tool_loader:
            task = create_detached_task(
                self.ap.tool_mgr.mcp_tool_loader.host_mcp_server(execution_context, created),
                after_commit_manager=self.ap.persistence_mgr,
                workspace_uuid=execution_context.workspace_uuid,
            )
            tracker = getattr(
                self.ap.tool_mgr.mcp_tool_loader,
                'track_hosted_task',
                None,
            )
            if callable(tracker):
                tracker(task, execution_context)
            else:
                self.ap.tool_mgr.mcp_tool_loader._hosted_mcp_tasks.append(task)
        return payload['uuid']

    async def get_mcp_server_by_uuid(self, context: TenantContext, server_uuid: str) -> dict | None:
        execution_context = await self._execution_context(context)
        server_data = await self._get_mcp_server_by_uuid_raw(execution_context, server_uuid)
        return redact_mcp_secrets(server_data) if server_data is not None else None

    async def _get_mcp_server_by_uuid_raw(
        self,
        execution_context: ExecutionContext,
        server_uuid: str,
    ) -> dict | None:
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(persistence_mcp.MCPServer).where(persistence_mcp.MCPServer.uuid == server_uuid),
                persistence_mcp.MCPServer,
                execution_context,
            )
        )
        server = result.first()
        return self.ap.persistence_mgr.serialize_model(persistence_mcp.MCPServer, server) if server else None

    async def get_mcp_server_by_name(self, context: TenantContext, server_name: str) -> dict | None:
        execution_context = await self._execution_context(context)
        server_data = await self._get_mcp_server_by_name_raw(execution_context, server_name)
        if server_data is None:
            return None
        session = self.ap.tool_mgr.mcp_tool_loader.get_session(execution_context, server_name)
        response_data = {
            **server_data,
            'runtime_info': session.get_runtime_info_dict() if session else None,
        }
        redacted = redact_mcp_secrets(response_data)
        # Names (never values) of ``${VAR}`` placeholders left by a community
        # MCP install (LANG-439); the masked config cannot reveal them.
        redacted['unfilled_inputs'] = unfilled_mcp_placeholders(server_data.get('extra_args'))
        return redacted

    async def _get_mcp_server_by_name_raw(
        self,
        execution_context: ExecutionContext,
        server_name: str,
    ) -> dict | None:
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.select(persistence_mcp.MCPServer).where(persistence_mcp.MCPServer.name == server_name),
                persistence_mcp.MCPServer,
                execution_context,
            )
        )
        server = result.first()
        if server is None:
            return None
        return self.ap.persistence_mgr.serialize_model(persistence_mcp.MCPServer, server)

    async def update_mcp_server(self, context: TenantContext, server_uuid: str, server_data: dict) -> None:
        execution_context = await self._execution_context(context)
        old_server = await self._get_mcp_server_by_uuid_raw(execution_context, server_uuid)
        if old_server is None:
            raise WorkspaceNotFoundError('MCP server not found')

        payload = dict(server_data)
        payload.pop('uuid', None)
        payload.pop('workspace_uuid', None)
        payload = restore_mcp_secret_placeholders(payload, old_server)
        if 'mode' in payload:
            _validate_mcp_mode(payload['mode'])
        if 'name' in payload:
            payload['name'] = str(payload['name'] or '').strip()
            if not payload['name']:
                raise ValueError('MCP server name is required')
            duplicate = await self._get_mcp_server_by_name_raw(execution_context, payload['name'])
            if duplicate is not None and duplicate['uuid'] != server_uuid:
                raise ValueError(t('MCP server already exists: {name}', name=payload['name']))

        effective_server = {**old_server, **payload}
        # Existing disabled rows remain readable/deletable.  Switching away
        # from stdio or explicitly disabling one is also allowed, but an
        # update may never leave a disabled stdio server enabled.
        if bool(effective_server.get('enable', True)):
            require_stdio_mcp_enabled(self.ap, effective_server)

        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.update(persistence_mcp.MCPServer)
                .where(persistence_mcp.MCPServer.uuid == server_uuid)
                .values(payload),
                persistence_mcp.MCPServer,
                execution_context,
            )
        )
        if getattr(result, 'rowcount', None) == 0:
            raise WorkspaceNotFoundError('MCP server not found')

        loader = self.ap.tool_mgr.mcp_tool_loader
        if loader is None:
            return
        old_name = old_server['name']
        old_enable = bool(old_server['enable'])
        updated = await self._get_mcp_server_by_uuid_raw(execution_context, server_uuid)
        if updated is None:
            raise WorkspaceNotFoundError('MCP server not found')
        new_enable = bool(updated['enable'])
        if old_enable and loader.has_session(execution_context, old_name):
            await loader.remove_mcp_server(execution_context, old_name)
        if new_enable:
            task = create_detached_task(
                loader.host_mcp_server(execution_context, updated),
                after_commit_manager=self.ap.persistence_mgr,
                workspace_uuid=execution_context.workspace_uuid,
            )
            tracker = getattr(loader, 'track_hosted_task', None)
            if callable(tracker):
                tracker(task, execution_context)
            else:
                loader._hosted_mcp_tasks.append(task)

    async def delete_mcp_server(self, context: TenantContext, server_uuid: str) -> None:
        execution_context = await self._execution_context(context)
        server = await self._get_mcp_server_by_uuid_raw(execution_context, server_uuid)
        if server is None:
            raise WorkspaceNotFoundError('MCP server not found')
        result = await self.ap.persistence_mgr.execute_async(
            scope_statement(
                sqlalchemy.delete(persistence_mcp.MCPServer).where(persistence_mcp.MCPServer.uuid == server_uuid),
                persistence_mcp.MCPServer,
                execution_context,
            )
        )
        if getattr(result, 'rowcount', None) == 0:
            raise WorkspaceNotFoundError('MCP server not found')
        loader = self.ap.tool_mgr.mcp_tool_loader
        if loader and loader.has_session(execution_context, server['name']):
            await loader.remove_mcp_server(execution_context, server['name'])

    async def _require_server(self, context: TenantContext, server_name: str) -> tuple[ExecutionContext, dict]:
        execution_context = await self._execution_context(context)
        server = await self._get_mcp_server_by_name_raw(execution_context, server_name)
        if server is None:
            raise WorkspaceNotFoundError('MCP server not found')
        return execution_context, server

    async def get_mcp_server_resources(self, context: TenantContext, server_name: str) -> list[dict]:
        execution_context, _ = await self._require_server(context, server_name)
        return await self.ap.tool_mgr.mcp_tool_loader.get_resources(execution_context, server_name)

    async def get_mcp_server_resource_templates(self, context: TenantContext, server_name: str) -> list[dict]:
        execution_context, _ = await self._require_server(context, server_name)
        return await self.ap.tool_mgr.mcp_tool_loader.get_resource_templates(execution_context, server_name)

    async def read_mcp_server_resource_envelope(
        self,
        context: TenantContext,
        server_name: str,
        uri: str,
        *,
        max_bytes: int | None = None,
        include_blob: bool = False,
    ) -> dict:
        execution_context, _ = await self._require_server(context, server_name)
        kwargs = {'include_blob': include_blob, 'source': 'ui_preview'}
        if max_bytes is not None:
            kwargs['max_bytes'] = max_bytes
        return await self.ap.tool_mgr.mcp_tool_loader.read_resource_envelope(
            execution_context,
            server_name,
            uri,
            **kwargs,
        )

    async def read_mcp_server_resource(self, context: TenantContext, server_name: str, uri: str) -> list[dict]:
        execution_context, _ = await self._require_server(context, server_name)
        return await self.ap.tool_mgr.mcp_tool_loader.read_resource(execution_context, server_name, uri)

    async def test_mcp_server(self, context: TenantContext, server_name: str, server_data: dict) -> int:
        execution_context = await self._execution_context(context)
        runtime_mcp_session: RuntimeMCPSession | None = None
        test_session: RuntimeMCPSession | None = None
        ctx = taskmgr.TaskContext.new()

        if server_name != '_':
            _, persisted_server = await self._require_server(execution_context, server_name)
            require_stdio_mcp_enabled(self.ap, persisted_server)
            runtime_mcp_session = self.ap.tool_mgr.mcp_tool_loader.get_session(execution_context, server_name)
            if runtime_mcp_session is None:
                raise WorkspaceNotFoundError('MCP server not found')
            persisted_session = runtime_mcp_session

            async def _refresh_and_report() -> None:
                try:
                    needs_start = (
                        persisted_session.status == MCPSessionStatus.ERROR or persisted_session.session is None
                    )
                    if needs_start:
                        await persisted_session.start()
                    else:
                        try:
                            await persisted_session.refresh()
                        except Exception:
                            await persisted_session.start()
                finally:
                    ctx.metadata['runtime_info'] = persisted_session.get_runtime_info_dict()

            coroutine = _refresh_and_report()
        else:
            payload = dict(server_data)
            payload.pop('workspace_uuid', None)
            payload['workspace_uuid'] = execution_context.workspace_uuid
            require_stdio_mcp_enabled(self.ap, payload)
            runtime_mcp_session = await self.ap.tool_mgr.mcp_tool_loader.load_mcp_server(
                execution_context,
                payload,
            )
            test_session = runtime_mcp_session

            async def _run_and_cleanup() -> None:
                try:
                    await test_session.start()
                finally:
                    # start() raises for a failed connection. Preserve the
                    # terminal runtime state so the UI can render actionable
                    # failure phases such as OAuth-required.
                    ctx.metadata['runtime_info'] = test_session.get_runtime_info_dict()
                    try:
                        await test_session.shutdown()
                    except Exception as exc:
                        self.ap.logger.warning(
                            f'Failed to tear down transient MCP test session '
                            f'{test_session.server_name}: {type(exc).__name__}: {exc}'
                        )

            coroutine = _run_and_cleanup()

        try:
            wrapper = self.ap.task_mgr.create_user_task(
                coroutine,
                kind='mcp-operation',
                name=f'mcp-test-{execution_context.workspace_uuid}-{server_name}',
                label=f'Testing MCP server {server_name}',
                context=ctx,
                instance_uuid=execution_context.instance_uuid,
                workspace_uuid=execution_context.workspace_uuid,
                placement_generation=execution_context.placement_generation,
            )
        except taskmgr.TaskCapacityError:
            if test_session is not None:
                try:
                    await test_session.shutdown()
                except Exception as exc:
                    self.ap.logger.warning(
                        f'Failed to tear down rejected transient MCP test session '
                        f'{test_session.server_name}: {type(exc).__name__}: {exc}'
                    )
            raise
        return wrapper.id

    async def get_mcp_server_logs(
        self,
        context: TenantContext,
        server_name: str,
        limit: int = 200,
        level: str | None = None,
    ) -> list[dict]:
        execution_context, _ = await self._require_server(context, server_name)
        session = self.ap.tool_mgr.mcp_tool_loader.get_session(execution_context, server_name)
        if not session:
            return []
        logs = list(session._log_buffer)
        if level:
            logs = [log for log in logs if log.get('level') == level]
        return logs[-limit:]
