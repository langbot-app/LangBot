"""Share Workspace content to LangBot Space for review (LANG-439).

Skills, remote MCP servers, prompts and workflows are packaged here, credentials are
removed before anything leaves the instance, and the submission is sent with
the LangBot Account bound to the requesting member or the Workspace owner.
Space re-validates everything; this module is the first line, not the only
one.
"""

from __future__ import annotations

import base64
import io
import math
import re
import typing
import zipfile
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ...graph_secrets import credential_literals
from ...secrets import is_sensitive_key

if typing.TYPE_CHECKING:
    from ....core import app
    from ..context import RequestContext

PROMPT_KINDS = ('messaging', 'agent')
NAME_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_-]{1,63}$')
VAR_PATTERN = re.compile(r'^[A-Z][A-Z0-9_]{0,63}$')
PLACEHOLDER = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')
SENSITIVE_KEY = re.compile(r'(auth|token|key|secret|password|passwd|cookie|session|credential|signature|sig$)', re.I)
MAX_PROMPT_BYTES = 32 * 1024
MAX_PROMPT_MESSAGES = 20
MAX_SKILL_BYTES = 10 * 1024 * 1024
MAX_ICON_BYTES = 2 * 1024 * 1024

# High-confidence credential formats. A match blocks sharing until removed.
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('openai_key', re.compile(r'\bsk-[A-Za-z0-9_-]{20,}')),
    ('anthropic_key', re.compile(r'\bsk-ant-[A-Za-z0-9_-]{20,}')),
    ('github_token', re.compile(r'\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})')),
    ('slack_token', re.compile(r'\bxox[abpors]-[A-Za-z0-9-]{10,}')),
    ('aws_access_key', re.compile(r'\b(AKIA|ASIA)[A-Z0-9]{16}\b')),
    ('google_api_key', re.compile(r'\bAIza[0-9A-Za-z_-]{35}\b')),
    ('private_key', re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----')),
    ('jwt', re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}')),
    ('langbot_key', re.compile(r'\b(lbk|lbpat)_[A-Za-z0-9_-]{16,}')),
]
# Personal data: a warning the user must acknowledge, not a block.
_PII_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ('email', re.compile(r'\b[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}\b')),
    ('phone', re.compile(r'(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)')),
    ('private_url', re.compile(r'https?://(?:localhost|127\.|10\.|192\.168\.|172\.(?:1[6-9]|2\d|3[01])\.)[^\s"\']*')),
]


class ShareError(ValueError):
    def __init__(self, message: str, *, status: int = 400, findings: list[dict] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.findings = findings or []


def _entropy(value: str) -> float:
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    return -sum((n / len(value)) * math.log2(n / len(value)) for n in counts.values())


def looks_like_secret(value: str) -> bool:
    value = value.strip()
    if not value or PLACEHOLDER.fullmatch(value):
        return False
    if any(p.search(value) for _, p in _SECRET_PATTERNS):
        return True
    token = value.split(' ', 1)[1] if value.lower().startswith(('bearer ', 'basic ', 'token ')) else value
    return (
        len(token) >= 20
        and re.fullmatch(r'[A-Za-z0-9_\-.=+/:]+', token) is not None
        and any(c.isdigit() for c in token)
        and any(c.isalpha() for c in token)
        and _entropy(token) >= 3.5
    )


def scan_text(text: str, *, where: str = '') -> list[dict]:
    """Return credential (``severity=block``) and PII (``warn``) findings."""
    findings: list[dict] = []
    for kind, pattern in _SECRET_PATTERNS:
        for m in pattern.finditer(text):
            findings.append({'kind': kind, 'severity': 'block', 'where': where, 'excerpt': _mask(m.group(0))})
    for kind, pattern in _PII_PATTERNS:
        for m in pattern.finditer(text):
            findings.append({'kind': kind, 'severity': 'warn', 'where': where, 'excerpt': _mask(m.group(0))})
    return _shown(findings)


def _shown(findings: list[dict]) -> list[dict]:
    """The findings to show. What blocks comes first, so the limit never hides it."""
    return sorted(findings, key=lambda finding: finding['severity'] != 'block')[:50]


def _mask(value: str) -> str:
    if len(value) <= 8:
        return value[:2] + '…'
    return value[:4] + '…' + value[-2:]


def _var_name(raw: str, used: set[str]) -> str:
    base = re.sub(r'[^A-Za-z0-9]+', '_', raw).strip('_').upper() or 'SECRET'
    if not base[0].isalpha():
        base = 'V_' + base
    base = base[:48]
    name, i = base, 2
    while name in used:
        name, i = f'{base}_{i}', i + 1
    used.add(name)
    return name


async def resolve_space_access_token(ap: 'app.Application', request_context: 'RequestContext') -> str | None:
    """The requesting member's LangBot Account token, else the Workspace owner's."""
    try:
        user_service = getattr(ap, 'user_service', None)
        space_service = getattr(ap, 'space_service', None)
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


async def share_context(ap: 'app.Application', request_context: 'RequestContext') -> dict:
    space_cfg = ap.instance_config.data.get('space', {}) or {}
    web_url = space_cfg.get('web_url') or space_cfg.get('url') or 'https://space.langbot.app'
    token = await resolve_space_access_token(ap, request_context)
    ctx = {
        'space_connected': False,
        'has_creator_profile': False,
        'creator_slug': None,
        'space_web_url': web_url.rstrip('/'),
    }
    if not token:
        return ctx
    valid, creator = await ap.space_service.get_creator_profile(token)
    ctx['space_connected'] = bool(valid)
    if valid and creator and creator.get('slug'):
        ctx['has_creator_profile'] = True
        ctx['creator_slug'] = creator['slug']
    return ctx


async def require_creator_token(ap: 'app.Application', request_context: 'RequestContext') -> tuple[str, str]:
    token = await resolve_space_access_token(ap, request_context)
    if not token:
        raise ShareError('Connect a LangBot Account before sharing to LangBot Space', status=400)
    valid, creator = await ap.space_service.get_creator_profile(token)
    if not valid:
        raise ShareError('The LangBot Account session has expired. Sign in again.', status=401)
    if not creator or not creator.get('slug'):
        raise ShareError('Set up a creator profile on LangBot Space before sharing', status=400)
    return token, creator['slug']


def build_prompt_payload(data: dict) -> tuple[dict, list[dict]]:
    """Validate a prompt share request; returns (payload, findings)."""
    kind = str(data.get('kind') or '')
    if kind not in PROMPT_KINDS:
        raise ShareError('kind must be messaging or agent')
    raw_messages = data.get('messages')
    if not isinstance(raw_messages, list) or not raw_messages or len(raw_messages) > MAX_PROMPT_MESSAGES:
        raise ShareError(f'A prompt needs 1-{MAX_PROMPT_MESSAGES} messages')
    messages = []
    total = 0
    for i, m in enumerate(raw_messages):
        if not isinstance(m, dict):
            raise ShareError('Invalid prompt message')
        role = str(m.get('role') or '')
        content = str(m.get('content') or '')
        if (i == 0 and role != 'system') or (i > 0 and role not in ('user', 'assistant')):
            raise ShareError('The first message must be system; later ones user or assistant')
        total += len(content.encode())
        messages.append({'role': role, 'content': content})
    if not messages[0]['content'].strip():
        raise ShareError('The system prompt is empty')
    if total > MAX_PROMPT_BYTES:
        raise ShareError('The prompt is larger than 32 KB')
    found_vars = []
    for m in messages:
        for v in re.findall(r'\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}', m['content']):
            if v not in found_vars:
                found_vars.append(v)
    described = {
        str(v.get('name')): str(v.get('description') or '')[:200]
        for v in (data.get('variables') or [])
        if isinstance(v, dict) and v.get('name')
    }
    variables = [{'name': v, 'description': described.get(v, '')} for v in found_vars[:32]]
    findings: list[dict] = []
    for i, m in enumerate(messages):
        findings.extend(scan_text(m['content'], where=f'messages[{i}]'))
    payload = {
        'kind': kind,
        'language': str(data.get('language') or '')[:16],
        'messages': messages,
        'variables': variables,
    }
    return payload, findings


def sanitize_mcp_server(server: dict, runtime_info: dict | None, overrides: dict | None = None) -> dict:
    """Turn a stored MCP server into a credential-free, publishable config.

    Every header / query parameter whose name looks sensitive or whose value
    looks like a credential becomes a ``${VAR}`` placeholder declared in
    ``required_inputs``. URL userinfo is refused. Returns the payload plus a
    ``redactions`` list describing each replacement for the preview UI.
    """
    overrides = overrides or {}
    mode = str(server.get('mode') or '')
    if mode not in ('remote', 'http', 'sse'):
        raise ShareError('Only remote MCP servers can be shared for now; stdio servers stay private.')
    extra = server.get('extra_args') or {}
    url = str(extra.get('url') or '').strip()
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise ShareError('Only https MCP servers with a public address can be shared')
    host = parts.hostname.lower()
    if (
        re.fullmatch(r'[\d.]+|\[?[0-9a-f:]+\]?', host)
        or host == 'localhost'
        or '.' not in host
        or host.endswith(('.local', '.internal', '.lan', '.localhost'))
    ):
        raise ShareError('The MCP server URL must be a public domain name')
    if parts.username or parts.password:
        raise ShareError('Remove the username/password from the MCP server URL before sharing')

    used: set[str] = set(PLACEHOLDER.findall(url))
    inputs: dict[str, dict] = {}
    redactions: list[dict] = []
    input_meta = overrides.get('inputs') or {}

    def declare(name: str, label: str, secret: bool = True) -> None:
        meta = input_meta.get(name) or {}
        inputs[name] = {
            'name': name,
            'label': str(meta.get('label') or label)[:120],
            'description': str(meta.get('description') or '')[:500],
            'secret': secret,
            'required': True,
        }

    # Existing placeholders the user typed themselves.
    for name in list(used):
        declare(name, name)

    query = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if PLACEHOLDER.fullmatch(value.strip()):
            query.append((key, value))
            continue
        if SENSITIVE_KEY.search(key) or looks_like_secret(value):
            var = _var_name(key, used)
            declare(var, key)
            query.append((key, '${' + var + '}'))
            redactions.append({'where': f'url?{key}', 'placeholder': var})
        else:
            query.append((key, value))
    path_segments = []
    for seg in parts.path.split('/'):
        if seg and looks_like_secret(seg):
            var = _var_name('URL_TOKEN', used)
            declare(var, 'URL token')
            path_segments.append('${' + var + '}')
            redactions.append({'where': 'url path', 'placeholder': var})
        else:
            path_segments.append(seg)
    clean_url = urlunsplit((parts.scheme, parts.netloc, '/'.join(path_segments), urlencode(query, safe='${}'), ''))

    headers: dict[str, str] = {}
    for key, value in (extra.get('headers') or {}).items():
        key, value = str(key), str(value)
        stripped = value.strip()
        if PLACEHOLDER.search(stripped) and not looks_like_secret(PLACEHOLDER.sub('', stripped)):
            for name in PLACEHOLDER.findall(stripped):
                if name not in inputs:
                    used.add(name)
                    declare(name, name)
            headers[key] = stripped
            continue
        if SENSITIVE_KEY.search(key) or looks_like_secret(stripped):
            var = _var_name(key, used)
            declare(var, key)
            scheme = ''
            m = re.match(r'^(Bearer|Basic|Token)\s+', stripped, re.I)
            if m:
                scheme = m.group(0)
            headers[key] = scheme + '${' + var + '}'
            redactions.append({'where': f'header {key}', 'placeholder': var})
        else:
            headers[key] = value

    tools = []
    for tool in (runtime_info or {}).get('tools') or []:
        tools.append(
            {
                'name': str(tool.get('name') or ''),
                'description': str(tool.get('description') or '')[:2000],
                'parameters': tool.get('parameters') or {},
            }
        )
    readme = overrides.get('readme')
    if readme is None:
        readme = server.get('readme') or ''
    payload: dict[str, typing.Any] = {
        'mode': 'remote',
        'url': clean_url,
        'headers': headers,
        'required_inputs': list(inputs.values()),
        'tools': tools[:200],
        'readme': str(readme)[: 64 * 1024],
    }
    timeout = extra.get('timeout')
    if isinstance(timeout, (int, float)) and 0 < timeout <= 600:
        payload['timeout'] = int(timeout)
    repository = str(overrides.get('repository') or '').strip()
    if repository:
        payload['repository'] = repository[:300]
    # Final guard: nothing that still looks like a credential may leave.
    leftovers = scan_text(clean_url + '\n' + '\n'.join(headers.values()), where='config')
    blocking = [f for f in leftovers if f['severity'] == 'block']
    if blocking:
        raise ShareError('The MCP configuration still contains a credential', findings=blocking)
    return {'payload': payload, 'redactions': redactions}


def inspect_skill_zip(package: bytes) -> dict:
    """List files and scan text files of a skill package for credentials."""
    if len(package) > MAX_SKILL_BYTES:
        raise ShareError('The skill package is larger than 10 MB')
    files = []
    findings: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(package)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            files.append({'path': info.filename, 'size': info.file_size})
            if info.file_size <= 512 * 1024:
                try:
                    text = zf.read(info).decode('utf-8')
                except (UnicodeDecodeError, KeyError):
                    continue
                findings.extend(scan_text(text, where=info.filename))
    return {'files': files, 'findings': _shown(findings)}


WORKFLOW_SCHEMA = 'langbot-workflow-v1'
MAX_WORKFLOW_BYTES = 256 * 1024
MAX_WORKFLOW_NODES = 300
MAX_WORKFLOW_EDGES = 600
MAX_WORKFLOW_SETTINGS = 64
_UUID = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I)
# Config fields that point at something only this Workspace has.
_BINDING_FIELDS = ('model_uuid', 'kb_uuid', 'bot_uuid', 'target_uuid', 'source_id')


def _unbind(value: typing.Any) -> typing.Any:
    """Drop Workspace ids (models, knowledge bases …) from an Agent definition."""
    if isinstance(value, str):
        return '' if _UUID.match(value.strip()) else value
    if isinstance(value, list):
        return [_unbind(item) for item in value if not (isinstance(item, str) and _UUID.match(item.strip()))]
    if isinstance(value, dict):
        return {key: _unbind(item) for key, item in value.items()}
    return value


_ID_KEY = re.compile(r'(^|_)(id|ids|uuid|uuids|qq)$')
# Names of a person, chat or bot rather than of something public (a city, a feed).
_ACCOUNT_KEY = re.compile(
    r'(^|_)(user|group|member|chat|channel|guild|room|sender|target|operator|admin|owner|open|union|bot|account|person'
    r'|friend|conversation|session|message|request|reminder|sales|staff|manager|customer|contact|receiver|recipient|boss)_?(id|ids|uuid|uuids|number)$|(^|_)qq$'
)
_ACCOUNT_LABEL = re.compile(
    r'群号|群聊? ?ID|账号|帐号|賬號|帳號|QQ ?号|用户 ?ID|(group|user|chat|channel|account|admin) (id|number)', re.I
)
_ACCOUNT_WORD = re.compile(r'(^|_)(user|group|member|chat|channel|admin|owner|account|receiver|recipient)s?$')
_ACCOUNT_REF = re.compile(r'\b(sender_id|group_id|chat_id|user_id|bot_uuid)\b')


def _key(value: typing.Any) -> str:
    return re.sub(r'[^a-z0-9]+', '_', re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(value or '')).lower()).strip('_')


def _fixed(value: typing.Any) -> bool:
    """Written out by the author, not read from a variable."""
    if isinstance(value, list):
        return any(_fixed(item) for item in value)
    return value not in (None, '', True, False) and '{{' not in str(value)


def _unbind_params(value: typing.Any, pattern: re.Pattern[str], path: str, cleared: list[str]) -> typing.Any:
    """Empty ids of accounts, chats and Workspace resources in the parameters of an action."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            where = f'{path}.{key}'
            if pattern.search(_key(key)) and not isinstance(item, dict) and _fixed(item):
                if isinstance(item, list) and all(isinstance(entry, dict) for entry in item):
                    result[key] = _unbind_params(item, pattern, where, cleared)
                    continue
                result[key] = [] if isinstance(item, list) else ''
                cleared.append(where)
            else:
                result[key] = _unbind_params(item, pattern, where, cleared)
        return result
    if isinstance(value, list):
        return [_unbind_params(item, pattern, path, cleared) for item in value]
    if isinstance(value, str) and _UUID.match(value.strip()):
        cleared.append(path)
        return ''
    return value


def _clear_credentials(value: typing.Any, cleared: list[str], path: str) -> typing.Any:
    """Empty the keys and tokens of a Runner's own settings."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if is_sensitive_key(key) and isinstance(item, str) and _fixed(item):
                result[key] = ''
                cleared.append(f'{path}.{key}')
            else:
                result[key] = _clear_credentials(item, cleared, f'{path}.{key}')
        return result
    if isinstance(value, list):
        return [_clear_credentials(item, cleared, path) for item in value]
    return value


def _account_setting(item: dict) -> bool:
    """Whether a setting holds accounts or chats of this Workspace, chosen or offered as a choice."""
    kind = item.get('type', 'text')
    if kind not in ('text', 'number', 'list', 'choice'):
        return False
    values = []
    for value in (item.get('value'), item.get('options') if kind == 'choice' else None):
        if _fixed(value):
            values.extend(str(part).strip() for part in (value if isinstance(value, list) else [value]))
    if not values:
        return False
    key = _key(item.get('key'))
    if _ACCOUNT_KEY.search(key):
        return True
    # A plain "group" or "Account" may also be a type or a name; only clear what looks like an id.
    parts = [part.strip() for value in values for part in re.split(r'[,，\s]+', value)]
    if _ACCOUNT_LABEL.search(str(item.get('label') or '')):
        # "Account type: enterprise" names a kind; an account itself carries digits or an @.
        return any(re.fullmatch(r'[\w@.+:-]{4,}', part, re.A) and re.search(r'\d|@', part) for part in parts)
    return _ACCOUNT_WORD.search(key) is not None and any(re.search(r'\d{5,}', part) for part in parts)


def _strings(value: typing.Any, path: str):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, f'{path}.{key}')
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _strings(item, f'{path}[{index}]')


def build_workflow_payload(workflow: dict, *, language: str = '') -> tuple[dict, list[dict]]:
    """A shareable copy of a workflow: no secrets, no Workspace bindings.

    Returns (payload, findings); ``findings`` holds credentials (block) and
    personal data (warn) still written inside the steps.
    """
    import copy
    import json

    graph = copy.deepcopy(workflow.get('graph') or {})
    nodes = graph.get('nodes') if isinstance(graph, dict) else None
    if not isinstance(nodes, list) or not nodes or not isinstance(graph.get('edges'), list):
        raise ShareError('The workflow has no steps to share')
    if len(nodes) > MAX_WORKFLOW_NODES:
        raise ShareError(f'A shared workflow can have at most {MAX_WORKFLOW_NODES} steps')
    if len(graph['edges']) > MAX_WORKFLOW_EDGES:
        raise ShareError(f'A shared workflow can have at most {MAX_WORKFLOW_EDGES} connections')
    if len(graph.get('settings') or []) > MAX_WORKFLOW_SETTINGS:
        raise ShareError(f'A shared workflow can have at most {MAX_WORKFLOW_SETTINGS} settings')
    if not any(isinstance(node, dict) and node.get('type') == 'start' for node in nodes):
        raise ShareError('The workflow has no trigger')
    cleared: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get('config'), dict):
            raise ShareError('The workflow graph is invalid')
        config = node['config']
        if node.get('type') == 'start':
            config.pop('secret', None)
            # Who a schedule writes to is this Workspace's business.
            if config.get('targets'):
                config['targets'] = []
                cleared.append({'node_id': node.get('id'), 'field': 'targets'})
            # A command limited to some bots: whoever installs it picks theirs.
            if config.get('bots') and config['bots'] != 'all':
                config['bots'] = []
                cleared.append({'node_id': node.get('id'), 'field': 'bots'})
        # Sharing a template must never transfer a dispatch grant or a selection of private files.
        if node.get('type') in ('dispatch_agent', 'agent_receipt'):
            for field in ('bot_uuid', 'target_uuid', 'allowed_senders', 'allowed_chats', 'input_files', 'reply_files'):
                if config.get(field):
                    config[field] = ''
                    cleared.append({'node_id': node.get('id'), 'field': field})
        if node.get('type') == 'table' and _fixed(config.get('table')):
            config['table'] = ''
            cleared.append({'node_id': node.get('id'), 'field': 'table'})
        if node.get('type') in ('platform', 'operation', 'tool') and config.get('params'):
            # A tool may take public ids (a city, a video); the other two only take LangBot's.
            pattern = _ACCOUNT_KEY if node['type'] == 'tool' else _ID_KEY
            paths: list[str] = []
            config['params'] = _unbind_params(config['params'], pattern, 'params', paths)
            cleared.extend({'node_id': node.get('id'), 'field': path} for path in paths)
        for field in _BINDING_FIELDS:
            if config.get(field) and '{{' not in str(config[field]):
                config[field] = ''
                cleared.append({'node_id': node.get('id'), 'field': field})
        if node.get('type') == 'agent' and isinstance(config.get('agent'), dict):
            agent = config['agent']
            if isinstance(agent.get('runner_config'), dict):
                paths = []
                agent['runner_config'] = {
                    runner: _clear_credentials(_unbind(values), paths, 'runner_config')
                    for runner, values in agent['runner_config'].items()
                }
                cleared.extend({'node_id': node.get('id'), 'field': path} for path in paths)
        if node.get('type') == 'send' and config.get('target_id') and '{{' not in str(config['target_id']):
            config['target_id'] = ''
            cleared.append({'node_id': node.get('id'), 'field': 'target_id'})
    settings = []
    for item in graph.get('settings') or []:
        if not isinstance(item, dict):
            continue
        if item.get('type') == 'secret':
            item = {**item, 'value': ''}
        elif _account_setting(item):
            fields = ('value', 'options') if item.get('type') == 'choice' else ('value',)
            item = {**item, **{field: [] if isinstance(item.get(field), list) else '' for field in fields}}
            cleared.append({'node_id': '', 'field': f'settings.{item.get("key")}'})
        settings.append(item)
    if 'settings' in graph:
        graph['settings'] = settings
    payload = {
        'schema': WORKFLOW_SCHEMA,
        'emoji': str(workflow.get('emoji') or '')[:16],
        'language': str(language or '')[:16],
        'timezone': str(workflow.get('timezone') or '')[:64],
        'graph': graph,
    }
    if len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_WORKFLOW_BYTES:
        raise ShareError('The workflow is larger than 256 KB')
    findings: list[dict] = []
    for path, text in _strings(graph, 'graph'):
        findings.extend(scan_text(text, where=path))
    for path, name, severity in credential_literals(graph):
        findings.append({'kind': 'credential', 'severity': severity, 'where': path, 'excerpt': str(name)[:64]})
    for index, node in enumerate(nodes):
        for case in node['config'].get('cases') or [] if node.get('type') == 'condition' else []:
            for rule in (case.get('rules') if isinstance(case, dict) else None) or []:
                if isinstance(rule, dict) and _ACCOUNT_REF.search(str(rule.get('left'))) and _fixed(rule.get('right')):
                    where = f'graph.nodes[{index}].config.cases'
                    excerpt = _mask(str(rule['right']))
                    findings.append({'kind': 'account', 'severity': 'warn', 'where': where, 'excerpt': excerpt})
    return {'payload': payload, 'cleared': cleared}, _shown(findings)


def decode_share_icon(value: typing.Any) -> bytes | None:
    """Decode the optional listing icon, sent as a base64 data URL."""
    if value is None or value == '':
        return None
    invalid = 'The icon must be a PNG, JPEG, WebP or GIF image up to 2 MB'
    if not isinstance(value, str) or not value.startswith('data:') or ';base64,' not in value[:64]:
        raise ShareError(invalid)
    encoded = value.split(';base64,', 1)[1]
    if len(encoded) > (MAX_ICON_BYTES + 2) // 3 * 4:
        raise ShareError(invalid)
    try:
        icon = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ShareError(invalid) from None
    is_image = icon.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff', b'GIF87a', b'GIF89a')) or (
        icon[:4] == b'RIFF' and icon[8:12] == b'WEBP'
    )
    if not is_image or len(icon) > MAX_ICON_BYTES:
        raise ShareError(invalid)
    return icon


def validate_share_metadata(data: dict, *, require_name: bool = True) -> dict:
    name = str(data.get('name') or '').strip().lower()
    if require_name and not NAME_PATTERN.match(name):
        raise ShareError("Name must be 2-64 lowercase letters, digits, '-' or '_'")

    def i18n(value: typing.Any) -> dict:
        if isinstance(value, str):
            return {'en_US': value} if value.strip() else {}
        if isinstance(value, dict):
            return {str(k): str(v)[:500] for k, v in value.items() if isinstance(v, str) and v.strip()}
        return {}

    label = i18n(data.get('label'))
    description = i18n(data.get('description'))
    if require_name and not label:
        raise ShareError('A display name is required')
    if require_name and not description:
        raise ShareError('A description is required')
    tags = [str(t).strip()[:32] for t in (data.get('tags') or []) if str(t).strip()][:8]
    return {
        'name': name,
        'label': label,
        'description': description,
        'tags': tags,
        'changelog': str(data.get('changelog') or '')[:4000],
    }
