"""OAuth 2.1 client support for remote MCP servers.

The MCP authorization specification builds on RFC 9728 (protected-resource
metadata), RFC 8414 (authorization-server metadata), RFC 7591 (dynamic client
registration) and RFC 7636 (PKCE).  The helpers in this module are transport
independent: the HTTP API and the MCP loader both use them, and unit tests can
exercise discovery/token handling without a live authorization server.

Credentials are stored in one Workspace-scoped row per MCP server.  The payload
is a Fernet token derived from the instance JWT secret, so neither access nor
refresh tokens are written to the database in plaintext.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import secrets
import time
import typing
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import sqlalchemy
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from ....entity.persistence import mcp as persistence_mcp

MCP_OAUTH_CALLBACK_PATH = '/api/v1/mcp/oauth/callback'
MCP_OAUTH_PENDING_TTL_SECONDS = 10 * 60
MCP_OAUTH_REFRESH_SKEW_SECONDS = 60
MCP_OAUTH_REQUEST_TIMEOUT_SECONDS = 20.0

_HKDF_SALT = b'langbot-mcp-oauth-credentials'
_HKDF_INFO = b'langbot-mcp-oauth-token-encryption'
_HKDF_LENGTH = 32


class MCPOAuthError(ValueError):
    """A remote MCP authorization step failed.

    ``code`` is a stable, secret-free category the WebUI can localize.  The
    message never contains an access token, refresh token, client secret or
    authorization code.
    """

    def __init__(self, message: str, *, code: str = 'oauth_error'):
        super().__init__(message)
        self.code = code


@dataclasses.dataclass(frozen=True, slots=True)
class PKCEPair:
    verifier: str
    challenge: str
    method: str = 'S256'


@dataclasses.dataclass(frozen=True, slots=True)
class MCPProtectedResourceMetadata:
    resource: str
    authorization_servers: tuple[str, ...]
    scopes_supported: tuple[str, ...]
    metadata_url: str


@dataclasses.dataclass(frozen=True, slots=True)
class MCPAuthorizationServerMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str | None
    scopes_supported: tuple[str, ...]
    token_endpoint_auth_methods_supported: tuple[str, ...]
    code_challenge_methods_supported: tuple[str, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class MCPOAuthClientRegistration:
    client_id: str
    client_secret: str | None
    token_endpoint_auth_method: str
    redirect_uris: tuple[str, ...]


@dataclasses.dataclass(frozen=True, slots=True)
class MCPOAuthTokens:
    access_token: str
    refresh_token: str | None
    token_type: str
    expires_at: float
    scope: str


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode('ascii').rstrip('=')


def generate_pkce_pair() -> PKCEPair:
    """Create an RFC 7636 S256 verifier/challenge pair."""

    verifier = secrets.token_urlsafe(64)
    challenge = _base64url(hashlib.sha256(verifier.encode('ascii')).digest())
    return PKCEPair(verifier=verifier, challenge=challenge)


def _require_http_url(value: object, field: str) -> str:
    url = str(value or '').strip()
    parsed = urlsplit(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or parsed.username or parsed.password:
        raise MCPOAuthError(f'{field} is not a valid HTTP URL', code='invalid_metadata')
    return url


def _dedupe(values: typing.Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result


def protected_resource_metadata_urls(resource_url: str, advertised_url: str | None = None) -> list[str]:
    """Return RFC 9728 metadata URLs to try for a resource."""

    candidates: list[str] = []
    if advertised_url:
        candidates.append(_require_http_url(advertised_url, 'Protected resource metadata URL'))
    try:
        parsed = urlsplit(_require_http_url(resource_url, 'MCP server URL'))
    except MCPOAuthError:
        return _dedupe(candidates)
    path = parsed.path.rstrip('/')
    base = urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))
    if path:
        candidates.append(f'{base}/.well-known/oauth-protected-resource{path}')
    candidates.append(f'{base}/.well-known/oauth-protected-resource')
    return _dedupe(candidates)


def authorization_server_metadata_urls(issuer: str) -> list[str]:
    """Return RFC 8414 / OIDC discovery URLs to try for an issuer."""

    parsed = urlsplit(_require_http_url(issuer, 'Authorization server issuer'))
    path = parsed.path.rstrip('/')
    base = urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))
    candidates: list[str] = []
    if path:
        candidates.extend(
            [
                f'{base}/.well-known/oauth-authorization-server{path}',
                f'{base}/.well-known/openid-configuration{path}',
                f'{issuer.rstrip("/")}/.well-known/openid-configuration',
            ]
        )
    else:
        candidates.extend(
            [
                f'{base}/.well-known/oauth-authorization-server',
                f'{base}/.well-known/openid-configuration',
            ]
        )
    return _dedupe(candidates)


async def _get_json(http_client: httpx.AsyncClient, url: str, description: str) -> dict:
    try:
        response = await http_client.get(url, headers={'Accept': 'application/json'})
    except httpx.HTTPError as exc:
        raise MCPOAuthError(f'{description} request failed', code='metadata_unreachable') from exc
    if response.status_code != 200:
        raise MCPOAuthError(f'{description} returned HTTP {response.status_code}', code='metadata_unavailable')
    try:
        payload = response.json()
    except ValueError as exc:
        raise MCPOAuthError(f'{description} returned invalid JSON', code='invalid_metadata') from exc
    if not isinstance(payload, dict):
        raise MCPOAuthError(f'{description} returned an invalid document', code='invalid_metadata')
    return payload


def _parse_protected_resource_metadata(
    payload: dict, metadata_url: str, resource_url: str
) -> MCPProtectedResourceMetadata:
    resource = str(payload.get('resource') or resource_url).strip()
    if not resource:
        resource = resource_url
    servers = payload.get('authorization_servers')
    if not isinstance(servers, list) or not servers:
        raise MCPOAuthError(
            'Protected resource metadata does not name an authorization server',
            code='invalid_metadata',
        )
    authorization_servers = tuple(
        _require_http_url(item, 'Authorization server issuer')
        for item in servers
        if isinstance(item, str) and item.strip()
    )
    if not authorization_servers:
        raise MCPOAuthError(
            'Protected resource metadata does not name an authorization server',
            code='invalid_metadata',
        )
    scopes = payload.get('scopes_supported')
    return MCPProtectedResourceMetadata(
        resource=resource,
        authorization_servers=authorization_servers,
        scopes_supported=tuple(str(scope) for scope in scopes) if isinstance(scopes, list) else (),
        metadata_url=metadata_url,
    )


async def discover_protected_resource(
    http_client: httpx.AsyncClient,
    resource_url: str,
    advertised_metadata_url: str | None = None,
) -> MCPProtectedResourceMetadata:
    last_error: MCPOAuthError | None = None
    for metadata_url in protected_resource_metadata_urls(resource_url, advertised_metadata_url):
        try:
            payload = await _get_json(http_client, metadata_url, 'Protected resource metadata')
            return _parse_protected_resource_metadata(payload, metadata_url, resource_url)
        except MCPOAuthError as exc:
            last_error = exc
    raise last_error or MCPOAuthError('Protected resource metadata was not found', code='metadata_unavailable')


def _parse_authorization_server_metadata(payload: dict) -> MCPAuthorizationServerMetadata:
    issuer = _require_http_url(payload.get('issuer'), 'Authorization server issuer')
    authorization_endpoint = _require_http_url(payload.get('authorization_endpoint'), 'Authorization endpoint')
    token_endpoint = _require_http_url(payload.get('token_endpoint'), 'Token endpoint')
    registration_endpoint = payload.get('registration_endpoint')
    if registration_endpoint:
        registration_endpoint = _require_http_url(registration_endpoint, 'Registration endpoint')
    scopes = payload.get('scopes_supported')
    methods = payload.get('token_endpoint_auth_methods_supported')
    challenges = payload.get('code_challenge_methods_supported')
    return MCPAuthorizationServerMetadata(
        issuer=issuer,
        authorization_endpoint=authorization_endpoint,
        token_endpoint=token_endpoint,
        registration_endpoint=registration_endpoint,
        scopes_supported=tuple(str(scope) for scope in scopes) if isinstance(scopes, list) else (),
        token_endpoint_auth_methods_supported=(
            tuple(str(method) for method in methods) if isinstance(methods, list) else ()
        ),
        code_challenge_methods_supported=(
            tuple(str(method) for method in challenges) if isinstance(challenges, list) else ()
        ),
    )


async def discover_authorization_server(
    http_client: httpx.AsyncClient,
    issuer: str,
) -> MCPAuthorizationServerMetadata:
    last_error: MCPOAuthError | None = None
    for metadata_url in authorization_server_metadata_urls(issuer):
        try:
            payload = await _get_json(http_client, metadata_url, 'Authorization server metadata')
            return _parse_authorization_server_metadata(payload)
        except MCPOAuthError as exc:
            last_error = exc
    raise last_error or MCPOAuthError('Authorization server metadata was not found', code='metadata_unavailable')


def _parse_client_registration(payload: dict, redirect_uri: str) -> MCPOAuthClientRegistration:
    client_id = payload.get('client_id')
    if not isinstance(client_id, str) or not client_id.strip():
        raise MCPOAuthError('Dynamic client registration did not return a client_id', code='registration_failed')
    client_secret = payload.get('client_secret')
    if client_secret is not None and not isinstance(client_secret, str):
        client_secret = None
    method = payload.get('token_endpoint_auth_method')
    if not isinstance(method, str) or not method:
        method = 'client_secret_basic' if client_secret else 'none'
    redirect_uris = payload.get('redirect_uris')
    return MCPOAuthClientRegistration(
        client_id=client_id,
        client_secret=client_secret or None,
        token_endpoint_auth_method=method,
        redirect_uris=(
            tuple(str(uri) for uri in redirect_uris) if isinstance(redirect_uris, list) else (redirect_uri,)
        ),
    )


async def register_client(
    http_client: httpx.AsyncClient,
    metadata: MCPAuthorizationServerMetadata,
    redirect_uri: str,
    *,
    client_name: str = 'LangBot',
    scope: str | None = None,
) -> MCPOAuthClientRegistration:
    if not metadata.registration_endpoint:
        raise MCPOAuthError(
            'Authorization server does not support dynamic client registration',
            code='registration_unsupported',
        )
    body: dict[str, typing.Any] = {
        'client_name': client_name,
        'redirect_uris': [redirect_uri],
        'grant_types': ['authorization_code', 'refresh_token'],
        'response_types': ['code'],
        'token_endpoint_auth_method': 'none',
    }
    if scope:
        body['scope'] = scope
    try:
        response = await http_client.post(
            metadata.registration_endpoint,
            json=body,
            headers={'Accept': 'application/json'},
        )
    except httpx.HTTPError as exc:
        raise MCPOAuthError('Dynamic client registration request failed', code='registration_unreachable') from exc
    if response.status_code not in (200, 201):
        raise MCPOAuthError(
            f'Dynamic client registration returned HTTP {response.status_code}',
            code='registration_failed',
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise MCPOAuthError('Dynamic client registration returned invalid JSON', code='registration_failed') from exc
    if not isinstance(payload, dict):
        raise MCPOAuthError('Dynamic client registration returned an invalid document', code='registration_failed')
    return _parse_client_registration(payload, redirect_uri)


def build_authorization_url(
    metadata: MCPAuthorizationServerMetadata,
    client: MCPOAuthClientRegistration,
    *,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    resource: str | None = None,
    scope: str | None = None,
) -> str:
    query: dict[str, str] = {
        'response_type': 'code',
        'client_id': client.client_id,
        'redirect_uri': redirect_uri,
        'state': state,
        'code_challenge': code_challenge,
        'code_challenge_method': 'S256',
    }
    if scope:
        query['scope'] = scope
    if resource:
        query['resource'] = resource
    separator = '&' if urlsplit(metadata.authorization_endpoint).query else '?'
    return f'{metadata.authorization_endpoint}{separator}{urlencode(query)}'


def _client_auth(
    data: dict[str, str],
    headers: dict[str, str],
    client: MCPOAuthClientRegistration,
) -> None:
    method = client.token_endpoint_auth_method
    if method == 'client_secret_basic' and client.client_secret:
        raw = f'{client.client_id}:{client.client_secret}'.encode('utf-8')
        headers['Authorization'] = f'Basic {base64.b64encode(raw).decode("ascii")}'
        return
    data['client_id'] = client.client_id
    if method == 'client_secret_post' and client.client_secret:
        data['client_secret'] = client.client_secret


async def _token_request(
    http_client: httpx.AsyncClient, url: str, data: dict[str, str], client: MCPOAuthClientRegistration
) -> dict:
    headers = {'Accept': 'application/json'}
    _client_auth(data, headers, client)
    try:
        response = await http_client.post(
            url,
            data=data,
            headers={**headers, 'Content-Type': 'application/x-www-form-urlencoded'},
        )
    except httpx.HTTPError as exc:
        raise MCPOAuthError('OAuth token request failed', code='token_unreachable') from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise MCPOAuthError('OAuth token endpoint returned invalid JSON', code='token_failed') from exc
    if response.status_code >= 400:
        error = payload.get('error') if isinstance(payload, dict) else None
        description = payload.get('error_description') if isinstance(payload, dict) else None
        message = str(error or f'HTTP {response.status_code}')
        if isinstance(description, str) and description:
            message = f'{message}: {description}'
        raise MCPOAuthError(f'OAuth token request failed ({message})', code=str(error or 'token_failed'))
    if not isinstance(payload, dict):
        raise MCPOAuthError('OAuth token endpoint returned an invalid document', code='token_failed')
    return payload


def parse_token_response(
    payload: dict,
    *,
    previous_refresh_token: str | None = None,
    now: float | None = None,
) -> MCPOAuthTokens:
    access_token = payload.get('access_token')
    if not isinstance(access_token, str) or not access_token:
        raise MCPOAuthError('OAuth token response is missing access_token', code='token_failed')
    refresh_token = payload.get('refresh_token')
    if not isinstance(refresh_token, str) or not refresh_token:
        refresh_token = previous_refresh_token
    token_type = payload.get('token_type')
    if not isinstance(token_type, str) or not token_type:
        token_type = 'Bearer'
    current = time.time() if now is None else now
    expires_at = current + 3600
    expires_in = payload.get('expires_in')
    if expires_in is not None:
        try:
            seconds = float(expires_in)
            if seconds > 0:
                expires_at = current + seconds
        except (TypeError, ValueError, OverflowError):
            pass
    scope = payload.get('scope')
    return MCPOAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token or None,
        token_type=token_type,
        expires_at=expires_at,
        scope=str(scope) if isinstance(scope, str) else '',
    )


async def exchange_authorization_code(
    http_client: httpx.AsyncClient,
    metadata: MCPAuthorizationServerMetadata,
    client: MCPOAuthClientRegistration,
    *,
    code: str,
    code_verifier: str,
    redirect_uri: str,
    resource: str | None = None,
) -> MCPOAuthTokens:
    data = {
        'grant_type': 'authorization_code',
        'code': code,
        'redirect_uri': redirect_uri,
        'code_verifier': code_verifier,
    }
    if resource:
        data['resource'] = resource
    payload = await _token_request(http_client, metadata.token_endpoint, data, client)
    return parse_token_response(payload)


async def refresh_access_token(
    http_client: httpx.AsyncClient,
    metadata: MCPAuthorizationServerMetadata,
    client: MCPOAuthClientRegistration,
    *,
    refresh_token: str,
    resource: str | None = None,
) -> MCPOAuthTokens:
    data = {
        'grant_type': 'refresh_token',
        'refresh_token': refresh_token,
    }
    if resource:
        data['resource'] = resource
    payload = await _token_request(http_client, metadata.token_endpoint, data, client)
    return parse_token_response(payload, previous_refresh_token=refresh_token)


def _server_metadata_to_dict(metadata: MCPAuthorizationServerMetadata) -> dict:
    return dataclasses.asdict(metadata)


def _server_metadata_from_dict(payload: object) -> MCPAuthorizationServerMetadata | None:
    if not isinstance(payload, dict):
        return None
    try:
        return MCPAuthorizationServerMetadata(
            issuer=str(payload['issuer']),
            authorization_endpoint=str(payload['authorization_endpoint']),
            token_endpoint=str(payload['token_endpoint']),
            registration_endpoint=(
                str(payload['registration_endpoint']) if payload.get('registration_endpoint') else None
            ),
            scopes_supported=tuple(str(item) for item in payload.get('scopes_supported') or ()),
            token_endpoint_auth_methods_supported=tuple(
                str(item) for item in payload.get('token_endpoint_auth_methods_supported') or ()
            ),
            code_challenge_methods_supported=tuple(
                str(item) for item in payload.get('code_challenge_methods_supported') or ()
            ),
        )
    except (KeyError, TypeError):
        return None


def _protected_resource_to_dict(metadata: MCPProtectedResourceMetadata) -> dict:
    return dataclasses.asdict(metadata)


def _protected_resource_from_dict(payload: object) -> MCPProtectedResourceMetadata | None:
    if not isinstance(payload, dict):
        return None
    try:
        return MCPProtectedResourceMetadata(
            resource=str(payload['resource']),
            authorization_servers=tuple(str(item) for item in payload.get('authorization_servers') or ()),
            scopes_supported=tuple(str(item) for item in payload.get('scopes_supported') or ()),
            metadata_url=str(payload['metadata_url']),
        )
    except (KeyError, TypeError):
        return None


def _client_to_dict(client: MCPOAuthClientRegistration) -> dict:
    return dataclasses.asdict(client)


def _client_from_dict(payload: object) -> MCPOAuthClientRegistration | None:
    if not isinstance(payload, dict):
        return None
    try:
        return MCPOAuthClientRegistration(
            client_id=str(payload['client_id']),
            client_secret=str(payload['client_secret']) if payload.get('client_secret') else None,
            token_endpoint_auth_method=str(payload.get('token_endpoint_auth_method') or 'none'),
            redirect_uris=tuple(str(item) for item in payload.get('redirect_uris') or ()),
        )
    except (KeyError, TypeError):
        return None


def _tokens_to_dict(tokens: MCPOAuthTokens) -> dict:
    return dataclasses.asdict(tokens)


def _tokens_from_dict(payload: object) -> MCPOAuthTokens | None:
    if not isinstance(payload, dict):
        return None
    try:
        access_token = payload['access_token']
        if not isinstance(access_token, str) or not access_token:
            return None
        return MCPOAuthTokens(
            access_token=access_token,
            refresh_token=str(payload['refresh_token']) if payload.get('refresh_token') else None,
            token_type=str(payload.get('token_type') or 'Bearer'),
            expires_at=float(payload.get('expires_at') or 0),
            scope=str(payload.get('scope') or ''),
        )
    except (KeyError, TypeError, ValueError):
        return None


# Serialization helpers shared with the service.
server_metadata_to_dict = _server_metadata_to_dict
server_metadata_from_dict = _server_metadata_from_dict
protected_resource_to_dict = _protected_resource_to_dict
protected_resource_from_dict = _protected_resource_from_dict
client_to_dict = _client_to_dict
client_from_dict = _client_from_dict
tokens_to_dict = _tokens_to_dict
tokens_from_dict = _tokens_from_dict


def derive_token_key(jwt_secret: str, key_version: int = 1) -> bytes:
    """Derive the Fernet key used for persisted MCP OAuth credentials."""

    if not isinstance(jwt_secret, str) or not jwt_secret:
        raise MCPOAuthError('Instance JWT secret is not configured', code='credential_storage_unavailable')
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_HKDF_LENGTH,
        salt=_HKDF_SALT,
        info=_HKDF_INFO + b'.v' + str(int(key_version)).encode('ascii'),
    )
    return base64.urlsafe_b64encode(hkdf.derive(jwt_secret.encode('utf-8')))


@dataclasses.dataclass(frozen=True, slots=True)
class MCPOAuthCredentialRecord:
    payload: dict
    version: int
    key_version: int


class MCPOAuthCredentialStore:
    """Encrypted, Workspace-scoped persistence for one MCP server's tokens."""

    def __init__(self, ap: typing.Any):
        self.ap = ap

    def _jwt_secret(self) -> str:
        data = getattr(getattr(self.ap, 'instance_config', None), 'data', None)
        secret = data.get('system', {}).get('jwt', {}).get('secret') if isinstance(data, dict) else None
        if not isinstance(secret, str) or not secret:
            raise MCPOAuthError('Instance JWT secret is not configured', code='credential_storage_unavailable')
        return secret

    def _fernet(self, key_version: int) -> Fernet:
        return Fernet(derive_token_key(self._jwt_secret(), key_version))

    def _encrypt(self, payload: dict, key_version: int) -> str:
        raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        return self._fernet(key_version).encrypt(raw).decode('ascii')

    def _decrypt(self, ciphertext: str, key_version: int) -> dict:
        try:
            raw = self._fernet(key_version).decrypt(ciphertext.encode('ascii'))
        except (InvalidToken, ValueError, UnicodeError) as exc:
            raise MCPOAuthError(
                'Stored MCP OAuth credentials cannot be decrypted with the instance key',
                code='credential_storage_unavailable',
            ) from exc
        try:
            payload = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeError) as exc:
            raise MCPOAuthError(
                'Stored MCP OAuth credentials are invalid', code='credential_storage_unavailable'
            ) from exc
        if not isinstance(payload, dict):
            raise MCPOAuthError('Stored MCP OAuth credentials are invalid', code='credential_storage_unavailable')
        return payload

    async def _execute(self, workspace_uuid: str, statement):
        manager = getattr(self.ap, 'persistence_mgr', None)
        if manager is None:
            raise MCPOAuthError('Credential storage is unavailable', code='credential_storage_unavailable')
        scope = getattr(manager, 'tenant_scope', None)
        execute = getattr(manager, 'execute_async', None)
        if not callable(execute):
            raise MCPOAuthError('Credential storage is unavailable', code='credential_storage_unavailable')
        if callable(scope):
            async with scope(workspace_uuid):
                return await execute(statement)
        return await execute(statement)

    async def get(self, workspace_uuid: str, server_uuid: str) -> MCPOAuthCredentialRecord | None:
        result = await self._execute(
            workspace_uuid,
            sqlalchemy.select(persistence_mcp.MCPOAuthCredential).where(
                persistence_mcp.MCPOAuthCredential.workspace_uuid == workspace_uuid,
                persistence_mcp.MCPOAuthCredential.server_uuid == server_uuid,
            ),
        )
        row = result.first()
        if row is None:
            return None
        try:
            mapping = row._mapping
            key_version = int(mapping.get('key_version') or 1)
            version = int(mapping.get('version') or 0)
            payload = self._decrypt(str(mapping['payload']), key_version)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise MCPOAuthError(
                'Stored MCP OAuth credentials are invalid', code='credential_storage_unavailable'
            ) from exc
        return MCPOAuthCredentialRecord(payload=payload, version=version, key_version=key_version)

    async def put(
        self,
        workspace_uuid: str,
        server_uuid: str,
        payload: dict,
        *,
        expected_version: int | None = None,
    ) -> MCPOAuthCredentialRecord:
        key_version = 1
        ciphertext = self._encrypt(payload, key_version)
        current = await self.get(workspace_uuid, server_uuid)
        if current is None:
            if expected_version not in (None, 0):
                raise MCPOAuthError('OAuth credentials changed concurrently', code='credential_conflict')
            await self._execute(
                workspace_uuid,
                sqlalchemy.insert(persistence_mcp.MCPOAuthCredential).values(
                    server_uuid=server_uuid,
                    workspace_uuid=workspace_uuid,
                    payload=ciphertext,
                    key_version=key_version,
                    version=1,
                ),
            )
            return MCPOAuthCredentialRecord(payload=payload, version=1, key_version=key_version)
        version = current.version
        if expected_version is not None and expected_version != version:
            raise MCPOAuthError('OAuth credentials changed concurrently', code='credential_conflict')
        result = await self._execute(
            workspace_uuid,
            sqlalchemy.update(persistence_mcp.MCPOAuthCredential)
            .where(
                persistence_mcp.MCPOAuthCredential.workspace_uuid == workspace_uuid,
                persistence_mcp.MCPOAuthCredential.server_uuid == server_uuid,
                persistence_mcp.MCPOAuthCredential.version == version,
            )
            .values(
                payload=ciphertext,
                key_version=key_version,
                version=version + 1,
            ),
        )
        if getattr(result, 'rowcount', None) != 1:
            raise MCPOAuthError('OAuth credentials changed concurrently', code='credential_conflict')
        return MCPOAuthCredentialRecord(payload=payload, version=version + 1, key_version=key_version)

    async def delete(self, workspace_uuid: str, server_uuid: str) -> None:
        await self._execute(
            workspace_uuid,
            sqlalchemy.delete(persistence_mcp.MCPOAuthCredential).where(
                persistence_mcp.MCPOAuthCredential.workspace_uuid == workspace_uuid,
                persistence_mcp.MCPOAuthCredential.server_uuid == server_uuid,
            ),
        )


def canonical_resource_url(resource_url: str) -> str:
    """Drop a fragment so the same resource is used for authorize and token."""

    parsed = urlsplit(_require_http_url(resource_url, 'MCP server URL'))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ''))


def oauth_callback_origin(ap: typing.Any) -> str:
    """Resolve the server-owned browser origin for the OAuth redirect URI."""

    data = getattr(getattr(ap, 'instance_config', None), 'data', {}) or {}
    api = data.get('api', {}) if isinstance(data.get('api', {}), dict) else {}
    for key in ('webui_url', 'webhook_prefix'):
        candidate = str(api.get(key, '') or '').strip()
        if candidate:
            parsed = urlsplit(candidate)
            if parsed.scheme and parsed.netloc:
                return f'{parsed.scheme}://{parsed.netloc}'
    port = api.get('port', 5300)
    return f'http://127.0.0.1:{port}'


def oauth_callback_url(ap: typing.Any) -> str:
    return oauth_callback_origin(ap) + MCP_OAUTH_CALLBACK_PATH


__all__ = [
    'MCP_OAUTH_CALLBACK_PATH',
    'MCP_OAUTH_PENDING_TTL_SECONDS',
    'MCP_OAUTH_REFRESH_SKEW_SECONDS',
    'MCPAuthorizationServerMetadata',
    'MCPOAuthClientRegistration',
    'MCPOAuthCredentialRecord',
    'MCPOAuthCredentialStore',
    'MCPOAuthError',
    'MCPOAuthTokens',
    'MCPProtectedResourceMetadata',
    'PKCEPair',
    'authorization_server_metadata_urls',
    'build_authorization_url',
    'canonical_resource_url',
    'client_from_dict',
    'client_to_dict',
    'derive_token_key',
    'discover_authorization_server',
    'discover_protected_resource',
    'exchange_authorization_code',
    'generate_pkce_pair',
    'oauth_callback_origin',
    'oauth_callback_url',
    'parse_token_response',
    'protected_resource_from_dict',
    'protected_resource_metadata_urls',
    'protected_resource_to_dict',
    'refresh_access_token',
    'register_client',
    'server_metadata_from_dict',
    'server_metadata_to_dict',
    'tokens_from_dict',
    'tokens_to_dict',
]
