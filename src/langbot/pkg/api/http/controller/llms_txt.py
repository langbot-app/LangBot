"""Instance-level ``/llms.txt`` for agents that reach a running LangBot.

The file is a thin, generated index. Facts that change with the code (version,
deployment mode, agent-facing endpoints) are rendered from the running process,
and everything procedural links to the online documentation, which is
published from ``docs/`` on every merge. Keep it that way: do not copy guide
text in here, link to it.

When an agent-facing entry point changes (a path in ``AGENT_ENDPOINTS``, the
API-key headers, the MCP mount, how API keys are obtained), update this module
in the same PR. ``tests/unit_tests/api/http/test_llms_txt.py`` fails when a
listed endpoint is no longer registered.
"""

from __future__ import annotations

import typing
from urllib.parse import urlsplit

DOCS_BASE = 'https://langbot.app/docs'
PRODUCT_LLMS_TXT = 'https://langbot.app/llms.txt'
CLI_REPO = 'https://github.com/langbot-app/langbot-cli'
DOC_LANGUAGES = ('en', 'zh', 'ja')

_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '0.0.0.0', '::1'}


class AgentEndpoint(typing.NamedTuple):
    method: str
    path: str
    auth: str
    summary: str


# Every path here must be a registered Core route (enforced by tests).
AGENT_ENDPOINTS: tuple[AgentEndpoint, ...] = (
    AgentEndpoint('GET', '/api/v1/system/info', 'none', 'Version, deployment mode and feature flags of this instance.'),
    AgentEndpoint(
        'GET',
        '/api/v1/system/context',
        'API key',
        'The Workspace the key is bound to and the permissions it grants.',
    ),
    AgentEndpoint(
        'GET',
        '/api/v1/operations',
        'API key',
        'Live catalog of Workspace operations with input and output schemas (filter with `?q=` or `?domain=`).',
    ),
    AgentEndpoint(
        'POST',
        '/api/v1/operations/{operation_id}',
        'API key',
        'Run one operation with a JSON body matching its input schema.',
    ),
    AgentEndpoint(
        'WS',
        '/api/v1/runtimes/ws',
        'Workspace API key with runtime.operate',
        'Register an lbctl runtime using the v1 handshake.',
    ),
    AgentEndpoint(
        'POST',
        '/api/v1/runtimes/runs/{run_id}/{operation}',
        'live Run Token only',
        'Use lbctl run to access the current task grants.',
    ),
)

MCP_PATH = '/mcp'


def configured_origin(instance_config: typing.Any) -> str:
    """Return the server-configured public origin, or '' when only a loopback default is set.

    Request headers are never consulted, matching the OAuth/WebAuthn origin rule:
    a forged Host header must not change the URLs agents are told to use.
    """
    data = getattr(instance_config, 'data', None) or {}
    api = data.get('api', {}) if isinstance(data, dict) else {}
    if not isinstance(api, dict):
        return ''
    for key in ('webui_url', 'webhook_prefix'):
        candidate = str(api.get(key, '') or '').strip()
        if not candidate:
            continue
        parsed = urlsplit(candidate)
        if parsed.scheme in ('http', 'https') and parsed.netloc and parsed.hostname:
            if parsed.hostname.lower() in _LOOPBACK_HOSTS:
                continue
            return f'{parsed.scheme}://{parsed.netloc}'
    return ''


def render(*, version: str, edition: str, cloud: bool, origin: str) -> str:
    base = origin.rstrip('/')
    if base:
        base_line = f'Base URL: {base}'
    else:
        base_line = (
            'Base URL: the origin you fetched this file from (for example `http://<host>:5300`). '
            'The paths below are relative to it.'
        )

    if cloud:
        kind = 'LangBot Cloud, the managed multi-tenant service'
        key_step = (
            'Ask the user to sign in at the base URL, open the target Workspace and create an API key under '
            '**API Integration** with only the scopes the task needs. Keys are bound to one Workspace.'
        )
    else:
        kind = f'a self-hosted LangBot ({edition} edition)'
        key_step = (
            'Ask the user to create an API key in the WebUI (**API Integration** in the sidebar) with only the scopes '
            'the task needs. For automated setups the instance owner may instead set `api.global_api_key` in '
            '`data/config.yaml`.'
        )

    lines = [
        '# LangBot instance',
        '',
        f'> This is {kind}, running LangBot {version}. LangBot is the open-source platform for AI agents that '
        'work in your chats. This file says how an agent reaches and operates this instance; product overview, '
        'deployment and how-to guides are in the online documentation linked below.',
        '',
        base_line,
        '',
        '## Operate this instance',
        '',
        f'1. Get an API key. {key_step} Pass it through an environment variable or secure input; never print it '
        'or paste it into chat.',
        f'2. Prefer the LangBot CLI (`lbctl`) bound to the base URL: install it with '
        '`curl -fsSL https://langbot.app/install.sh | bash -s -- --lbctl-only` '
        '(Windows: `irm https://download.langbot.app/install.ps1 | iex`), then run `lbctl whoami` to confirm the '
        f'Workspace and `lbctl capabilities` before changing anything. Current syntax: {CLI_REPO}.',
        '3. Call the Service API directly when the CLI does not cover a task. Send the key as `X-API-Key: <key>` '
        'or `Authorization: Bearer <key>`.',
        '4. Or connect over MCP (streamable HTTP) with the same API key.',
        '5. Confirm before deleting data, overwriting configuration or incurring charges. Verify changes by '
        'reading them back and with a real test message and reply on the target platform.',
        '',
        '## Endpoints on this instance',
        '',
    ]
    for endpoint in AGENT_ENDPOINTS:
        endpoint_base = (
            base.replace('https://', 'wss://', 1).replace('http://', 'ws://', 1) if endpoint.method == 'WS' else base
        )
        lines.append(f'- `{endpoint.method} {endpoint_base}{endpoint.path}` ({endpoint.auth}): {endpoint.summary}')
    lines.append(f'- `{base}{MCP_PATH}` (API key): LangBot MCP server for bots, processors, workflows and monitoring.')
    lines += [
        '',
        'Operation names, fields and permissions come from the live catalog above, so they always match this '
        f'version. The documented Service API reference may be newer than {version}.',
        '',
        '## Documentation',
        '',
        f'- Agent entry, deployment choices and verification workflow: {PRODUCT_LLMS_TXT}',
    ]
    for language in DOC_LANGUAGES:
        lines.append(
            f'- {language}: [index]({DOCS_BASE}/{language}/llms.txt), '
            f'[full text]({DOCS_BASE}/{language}/llms-full.txt), '
            f'[Service API OpenAPI]({DOCS_BASE}/openapi/service-api-{language}.json)'
        )
    lines += [
        f'- MCP server guide: {DOCS_BASE}/en/deploy/mcp-server.md',
        '',
        "Replace `/en/` with `/zh/` or `/ja/` in guide URLs to match the user's language.",
        '',
    ]
    return '\n'.join(lines)


def render_for_app(ap: typing.Any) -> str:
    from ....utils import constants

    cloud = getattr(getattr(ap, 'deployment', None), 'mode', 'oss') == 'cloud'
    return render(
        version=constants.semantic_version,
        edition=str(constants.edition),
        cloud=cloud,
        origin=configured_origin(getattr(ap, 'instance_config', None)),
    )
