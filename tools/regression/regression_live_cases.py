"""Opt-in live external LLM/Embedding and real messaging-platform adapter checks."""

from __future__ import annotations

import copy
from contextlib import closing
from dataclasses import dataclass
import json
import math
from pathlib import Path
import secrets
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from uuid import uuid4

from tools.regression.evidence import checked
from tools.regression.regression_local_cases import api, auth_headers, require
from tools.regression.resource_cleanup import cleanup, journal
from tools.regression.run_ledger import check_run, high_water_mark, ledger

LIVE_MODES = ('real_embedding', 'real_adapter')
ADAPTER_MODES = ('onebot_reverse_ws',)
REAL_PLATFORM_ADAPTER = 'onebot-v11'
FORBIDDEN_MOCK_ADAPTERS = frozenset({'http_bot', 'mock', 'mock_bot', 'fake'})
LOOPBACK_HOSTS = frozenset({'127.0.0.1', 'localhost', '::1', '0.0.0.0'})
DEFAULT_REQUESTER = 'openai-chat-completions'

# Zero-lexical-overlap semantic fixtures: bag-of-words token hashing cannot
# consistently rank the semantically matching document first across these pairs.
SEMANTIC_DOCUMENTS = (
    {
        'key': 'cardiology',
        'filename': 'cardiology.txt',
        'marker': 'LIVE_SEMANTIC_CARDIO_A1',
        'text': (
            'LIVE_SEMANTIC_CARDIO_A1: Regular aerobic conditioning strengthens the myocardium, '
            'lowers systemic arterial hypertension, and improves coronary vascular elasticity.'
        ),
    },
    {
        'key': 'orbital',
        'filename': 'orbital.txt',
        'marker': 'LIVE_SEMANTIC_ORBIT_B2',
        'text': (
            'LIVE_SEMANTIC_ORBIT_B2: Interplanetary probes entering lunar transfer trajectories '
            'ignite cryogenic propellant thrusters at perigee to achieve selenocentric capture.'
        ),
    },
    {
        'key': 'baking',
        'filename': 'baking.txt',
        'marker': 'LIVE_SEMANTIC_BAKING_C3',
        'text': (
            'LIVE_SEMANTIC_BAKING_C3: Fermented sourdough boules proof overnight in chilled '
            'bannetons before baking inside a preheated enameled cast-iron Dutch oven.'
        ),
    },
)

SEMANTIC_QUERIES = (
    {
        'name': 'cardiology_paraphrase',
        'query': 'How does jogging help your heart pump blood and keep blood pressure healthy?',
        'expected_key': 'cardiology',
        'expected_marker': 'LIVE_SEMANTIC_CARDIO_A1',
        'distractor_keys': ('orbital', 'baking'),
        'distractor_markers': ('LIVE_SEMANTIC_ORBIT_B2', 'LIVE_SEMANTIC_BAKING_C3'),
    },
    {
        'name': 'orbital_paraphrase',
        'query': 'How do rockets reach the moon by burning fuel in outer space?',
        'expected_key': 'orbital',
        'expected_marker': 'LIVE_SEMANTIC_ORBIT_B2',
        'distractor_keys': ('cardiology', 'baking'),
        'distractor_markers': ('LIVE_SEMANTIC_CARDIO_A1', 'LIVE_SEMANTIC_BAKING_C3'),
    },
)


@dataclass(frozen=True)
class LiveEmbeddingConfig:
    api_key: str
    base_url: str
    model: str
    requester: str = DEFAULT_REQUESTER


@dataclass(frozen=True)
class LiveAdapterConfig:
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_requester: str = DEFAULT_REQUESTER
    adapter: str = REAL_PLATFORM_ADAPTER
    adapter_mode: str = 'onebot_reverse_ws'
    access_token: str = ''
    self_id: str = '900001'


def _require_non_empty(value: str | None, name: str) -> str:
    cleaned = (value or '').strip()
    if not cleaned:
        raise ValueError(f'{name} is required for opt-in live verification (fail-closed; no mock fallback)')
    return cleaned


def validate_external_https_url(url: str | None, name: str) -> str:
    cleaned = _require_non_empty(url, name).rstrip('/')
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme != 'https':
        raise ValueError(f'{name} must use https:// for real external live endpoints')
    if not parsed.hostname:
        raise ValueError(f'{name} must include a valid hostname')
    if parsed.username or parsed.password:
        raise ValueError(f'{name} must not embed credentials in the URL')
    if parsed.hostname.lower() in LOOPBACK_HOSTS:
        raise ValueError(f'{name} must not target a loopback host ({parsed.hostname})')
    return cleaned


def validate_live_model_name(model: str | None, name: str) -> str:
    cleaned = _require_non_empty(model, name)
    lowered = cleaned.lower()
    if lowered.startswith('mock') or 'mock-' in lowered or lowered in {'fake', 'stub', 'dummy'}:
        raise ValueError(f'{name} cannot use a mock or synthetic model name ({cleaned!r})')
    return cleaned


def validate_live_embedding_config(env: dict[str, str]) -> LiveEmbeddingConfig:
    api_key = _require_non_empty(env.get('LIVE_EMBEDDING_API_KEY'), 'LIVE_EMBEDDING_API_KEY')
    base_url = validate_external_https_url(env.get('LIVE_EMBEDDING_BASE_URL'), 'LIVE_EMBEDDING_BASE_URL')
    model = validate_live_model_name(env.get('LIVE_EMBEDDING_MODEL'), 'LIVE_EMBEDDING_MODEL')
    requester = (env.get('LIVE_EMBEDDING_REQUESTER') or DEFAULT_REQUESTER).strip() or DEFAULT_REQUESTER
    return LiveEmbeddingConfig(api_key=api_key, base_url=base_url, model=model, requester=requester)


def validate_live_adapter_config(env: dict[str, str]) -> LiveAdapterConfig:
    llm_api_key = _require_non_empty(env.get('LIVE_LLM_API_KEY'), 'LIVE_LLM_API_KEY')
    llm_base_url = validate_external_https_url(env.get('LIVE_LLM_BASE_URL'), 'LIVE_LLM_BASE_URL')
    llm_model = validate_live_model_name(env.get('LIVE_LLM_MODEL'), 'LIVE_LLM_MODEL')
    llm_requester = (env.get('LIVE_LLM_REQUESTER') or DEFAULT_REQUESTER).strip() or DEFAULT_REQUESTER
    adapter = (env.get('LIVE_PLATFORM_ADAPTER') or REAL_PLATFORM_ADAPTER).strip() or REAL_PLATFORM_ADAPTER
    if adapter.lower() in FORBIDDEN_MOCK_ADAPTERS or adapter != REAL_PLATFORM_ADAPTER:
        raise ValueError(
            f'LIVE_PLATFORM_ADAPTER must be a real messaging-platform adapter ({REAL_PLATFORM_ADAPTER!r}), '
            f'got {adapter!r}'
        )
    adapter_mode = (env.get('LIVE_ADAPTER_MODE') or 'onebot_reverse_ws').strip() or 'onebot_reverse_ws'
    if adapter_mode not in ADAPTER_MODES:
        raise ValueError(f'LIVE_ADAPTER_MODE must be one of {ADAPTER_MODES}, got {adapter_mode!r}')
    self_id = (env.get('LIVE_ONEBOT_SELF_ID') or '900001').strip() or '900001'
    if not self_id.isdigit():
        raise ValueError('LIVE_ONEBOT_SELF_ID must be numeric')
    access_token = (env.get('LIVE_ONEBOT_ACCESS_TOKEN') or '').strip() or secrets.token_urlsafe(32)
    return LiveAdapterConfig(
        llm_api_key=llm_api_key,
        llm_base_url=llm_base_url,
        llm_model=llm_model,
        llm_requester=llm_requester,
        adapter=adapter,
        adapter_mode=adapter_mode,
        access_token=access_token,
        self_id=self_id,
    )


def redact_text(text: str, secret_values: list[str] | tuple[str, ...]) -> str:
    redacted = text
    candidates: list[str] = []
    for raw in secret_values:
        if not raw:
            continue
        candidates.append(raw)
        encoded = urllib.parse.quote(raw, safe='')
        if encoded != raw:
            candidates.append(encoded)
    for secret in sorted(set(candidates), key=len, reverse=True):
        redacted = redacted.replace(secret, '[REDACTED]')
    return redacted


def redact_payload(value, secret_values: list[str] | tuple[str, ...]):
    if isinstance(value, str):
        return redact_text(value, secret_values)
    if isinstance(value, list):
        return [redact_payload(item, secret_values) for item in value]
    if isinstance(value, dict):
        return {key: redact_payload(item, secret_values) for key, item in value.items()}
    return value


def live_profile(
    modes: tuple[str, ...] | list[str],
    *,
    embedding_config: LiveEmbeddingConfig | None = None,
    adapter_config: LiveAdapterConfig | None = None,
) -> dict:
    selected = list(modes)
    if not selected or any(mode not in LIVE_MODES for mode in selected) or len(set(selected)) != len(selected):
        raise ValueError(f'Live profile modes must be unique members of {LIVE_MODES}')
    cases = []
    live_meta: dict = {'mock_llm_used': False, 'modes': selected}
    if 'real_embedding' in selected:
        if embedding_config is None:
            raise ValueError('real_embedding mode requires validated LiveEmbeddingConfig')
        cases.append(
            {
                'name': 'live_semantic_embedding',
                'stage': 'retrieval',
                'live_mode': 'real_embedding',
                'expect': 'LIVE_SEMANTIC_EMBEDDING_OK',
            }
        )
        live_meta['embedding'] = {
            'requester': embedding_config.requester,
            'base_url': embedding_config.base_url,
            'model': embedding_config.model,
            'credentials_present': True,
        }
    if 'real_adapter' in selected:
        if adapter_config is None:
            raise ValueError('real_adapter mode requires validated LiveAdapterConfig')
        cases.append(
            {
                'name': 'live_real_adapter',
                'stage': 'platform',
                'live_mode': 'real_adapter',
                'expect': 'LIVE_REAL_ADAPTER_OK',
            }
        )
        live_meta['adapter'] = {
            'adapter': adapter_config.adapter,
            'adapter_mode': adapter_config.adapter_mode,
            'llm_requester': adapter_config.llm_requester,
            'llm_base_url': adapter_config.llm_base_url,
            'llm_model': adapter_config.llm_model,
            'credentials_present': True,
        }
    return {
        'version': 1,
        'coverage_suite': 'live',
        'database_backend': 'sqlite',
        'smoke': {
            'required_plugins': ['langbot-team/LocalAgent', 'langbot-team/LangRAG', 'langbot-team/GeneralParsers']
        },
        'live': live_meta,
        'cases': cases,
    }


def _extract_result_text(item: dict) -> str:
    return json.dumps(item.get('content', []), ensure_ascii=False)


def _result_matches_document(item: dict, document: dict, marker: str) -> bool:
    file_id = item.get('metadata', {}).get('file_id')
    return file_id == document['engine_document_id'] and marker in _extract_result_text(item)


def verify_semantic_ranking(
    query_spec: dict,
    top1_results: list[dict],
    top3_results: list[dict],
    documents_by_key: dict[str, dict],
) -> dict:
    expected_doc = documents_by_key[query_spec['expected_key']]
    expected_marker = query_spec['expected_marker']
    require(
        isinstance(top1_results, list) and len(top1_results) >= 1,
        f'{query_spec["name"]}: top_k=1 retrieval returned no results',
    )
    require(
        _result_matches_document(top1_results[0], expected_doc, expected_marker),
        f'{query_spec["name"]}: top_k=1 did not return expected semantic document ({expected_marker})',
    )
    top1_blob = json.dumps(top1_results[0], ensure_ascii=False)
    for distractor_marker in query_spec['distractor_markers']:
        require(
            distractor_marker not in top1_blob,
            f'{query_spec["name"]}: distractor {distractor_marker} leaked into top_k=1 result',
        )

    require(
        isinstance(top3_results, list) and len(top3_results) >= 2,
        f'{query_spec["name"]}: top_k=3 retrieval returned fewer than 2 results',
    )
    require(
        _result_matches_document(top3_results[0], expected_doc, expected_marker),
        f'{query_spec["name"]}: expected semantic document was not ranked #1 in top_k=3',
    )
    top_distance = top3_results[0].get('distance')
    require(
        isinstance(top_distance, (int, float)) and not isinstance(top_distance, bool) and math.isfinite(top_distance),
        f'{query_spec["name"]}: top-1 retrieval result lacks a finite numeric distance',
    )
    distractor_distances = []
    for item in top3_results[1:]:
        distance = item.get('distance')
        require(
            isinstance(distance, (int, float)) and not isinstance(distance, bool) and math.isfinite(distance),
            f'{query_spec["name"]}: ranked retrieval result lacks a finite numeric distance',
        )
        distractor_distances.append(float(distance))
    require(
        all(float(top_distance) < distance for distance in distractor_distances),
        f'{query_spec["name"]}: expected target distance ({top_distance}) to be strictly smaller than distractors '
        f'({distractor_distances})',
    )
    return {
        'query': query_spec['name'],
        'expected_marker': expected_marker,
        'top1_distance': float(top_distance),
        'distractor_distances': distractor_distances,
    }


def _api_data(suite, method: str, path: str, body=None, *, headers=None) -> dict:
    status, response = api(suite, method, path, body, headers=headers)
    require(
        status == 200 and isinstance(response, dict) and response.get('code') == 0,
        f'{method} {path} failed with HTTP {status}',
    )
    return response.get('data', {})


def run_live_semantic_embedding(suite, config: LiveEmbeddingConfig, row: dict) -> dict:
    if config.api_key not in suite.secrets:
        suite.secrets.append(config.api_key)
    headers = auth_headers(suite)
    tag = 'qa-live-emb-' + uuid4().hex[:10]
    owned_provider: dict = {'kind': 'provider', 'name': tag + '-provider', 'state': 'creating'}
    owned_model: dict = {'kind': 'embedding-model', 'name': config.model, 'state': 'creating'}
    owned_kb: dict = {'kind': 'knowledge-base', 'name': tag + '-kb', 'state': 'creating'}
    row.setdefault('owned_resources', []).extend([owned_provider, owned_model, owned_kb])
    journal(suite, row)

    def cleanup_all():
        errors = []
        if 'uuid' in owned_kb:
            kb_path = f'/api/v1/knowledge/bases/{owned_kb["uuid"]}'
            try:
                status, _ = api(suite, 'GET', kb_path, headers=headers)
                if status != 404:
                    require(status == 200, 'Cannot inspect owned live knowledge base before cleanup')
                    _api_data(suite, 'DELETE', kb_path, headers=headers)
                status, _ = api(suite, 'GET', kb_path, headers=headers)
                require(status == 404, 'Owned live knowledge base remained visible after cleanup')
                owned_kb['state'] = 'deleted'
            except Exception as exc:
                errors.append(f'knowledge-base cleanup: {exc}')
        if 'uuid' in owned_model:
            model_path = f'/api/v1/provider/models/embedding/{owned_model["uuid"]}'
            try:
                status, _ = api(suite, 'GET', model_path, headers=headers)
                if status != 404:
                    require(status == 200, 'Cannot inspect owned live embedding model before cleanup')
                    _api_data(suite, 'DELETE', model_path, headers=headers)
                status, _ = api(suite, 'GET', model_path, headers=headers)
                require(status == 404, 'Owned live embedding model remained visible after cleanup')
                owned_model['state'] = 'deleted'
            except Exception as exc:
                errors.append(f'embedding-model cleanup: {exc}')
        if 'uuid' in owned_provider:
            provider_path = f'/api/v1/provider/providers/{owned_provider["uuid"]}'
            try:
                status, _ = api(suite, 'GET', provider_path, headers=headers)
                if status != 404:
                    require(status == 200, 'Cannot inspect owned live embedding provider before cleanup')
                    _api_data(suite, 'DELETE', provider_path, headers=headers)
                status, _ = api(suite, 'GET', provider_path, headers=headers)
                require(status == 404, 'Owned live embedding provider remained visible after cleanup')
                owned_provider['state'] = 'deleted'
            except Exception as exc:
                errors.append(f'provider cleanup: {exc}')
        require(not errors, '; '.join(errors))

    try:
        created_provider = _api_data(
            suite,
            'POST',
            '/api/v1/provider/providers',
            {
                'name': owned_provider['name'],
                'requester': config.requester,
                'base_url': config.base_url,
                'api_keys': [config.api_key],
            },
            headers=headers,
        )
        owned_provider.update(uuid=created_provider['uuid'], state='created')
        journal(suite, row)

        created_model = _api_data(
            suite,
            'POST',
            '/api/v1/provider/models/embedding',
            {'name': config.model, 'provider_uuid': owned_provider['uuid']},
            headers=headers,
        )
        owned_model.update(uuid=created_model['uuid'], state='created')
        journal(suite, row)

        def verify_provider_and_model():
            provider_readback = _api_data(
                suite, 'GET', f'/api/v1/provider/providers/{owned_provider["uuid"]}', headers=headers
            )
            require(
                config.api_key not in json.dumps(provider_readback, ensure_ascii=False),
                'Live embedding provider readback exposed raw API key',
            )
            _api_data(
                suite,
                'POST',
                f'/api/v1/provider/models/embedding/{owned_model["uuid"]}/test',
                {},
                headers=headers,
            )

        checked(row, 'embedding_provider_verified', verify_provider_and_model)

        created_kb = _api_data(
            suite,
            'POST',
            '/api/v1/knowledge/bases',
            {
                'name': owned_kb['name'],
                'knowledge_engine_plugin_id': 'langbot-team/LangRAG',
                'creation_settings': {
                    'embedding_model_uuid': owned_model['uuid'],
                    'index_type': 'chunk',
                    'chunk_size': 512,
                    'overlap': 50,
                },
                'retrieval_settings': {
                    'search_type': 'vector',
                    'top_k': 3,
                    'query_rewrite': 'off',
                    'rerank': 'off',
                },
            },
            headers=headers,
        )
        owned_kb.update(uuid=created_kb['uuid'], state='created')
        journal(suite, row)

        kb_path = f'/api/v1/knowledge/bases/{owned_kb["uuid"]}'
        documents_by_key: dict[str, dict] = {}

        def ingest_documents():
            with tempfile.TemporaryDirectory(prefix='live-semantic-docs-', dir=suite.output) as directory:
                for spec in SEMANTIC_DOCUMENTS:
                    doc_path = Path(directory) / spec['filename']
                    doc_path.write_text(spec['text'] + '\n', encoding='utf-8')
                    previous = {
                        item['uuid'] for item in _api_data(suite, 'GET', kb_path + '/files', headers=headers)['files']
                    }
                    suite.call(
                        [
                            'knowledge-base',
                            'ingest',
                            owned_kb['uuid'],
                            '--file',
                            str(doc_path),
                            '--parser-plugin-id',
                            'langbot-team/GeneralParsers',
                            '--wait',
                        ]
                    )
                    added = [
                        item
                        for item in _api_data(suite, 'GET', kb_path + '/files', headers=headers)['files']
                        if item['uuid'] not in previous
                    ]
                    require(
                        len(added) == 1 and added[0].get('status') == 'completed',
                        f'Semantic document ingestion failed for {spec["filename"]}',
                    )
                    documents_by_key[spec['key']] = added[0]

        checked(row, 'semantic_documents_ingested', ingest_documents)

        def retrieve(query_text: str, top_k: int) -> list[dict]:
            found = _api_data(
                suite,
                'POST',
                kb_path + '/retrieve',
                {'query': query_text, 'retrieval_settings': {'top_k': top_k}},
                headers=headers,
            )['results']
            require(
                isinstance(found, list)
                and all(
                    isinstance(item, dict)
                    and isinstance(item.get('metadata'), dict)
                    and isinstance(item.get('content'), list)
                    for item in found
                ),
                'Malformed live semantic retrieval response',
            )
            return found

        rankings = []
        distractor_checks = []
        for query_spec in SEMANTIC_QUERIES:
            top1 = retrieve(query_spec['query'], 1)
            top3 = retrieve(query_spec['query'], 3)
            ranking = verify_semantic_ranking(query_spec, top1, top3, documents_by_key)
            rankings.append(ranking)
            distractor_checks.append(
                {
                    'query': query_spec['name'],
                    'top1_excluded_distractors': list(query_spec['distractor_markers']),
                    'margin': min(ranking['distractor_distances']) - ranking['top1_distance'],
                }
            )

        checked(
            row,
            'semantic_recall_ranking',
            lambda: require(len(rankings) == len(SEMANTIC_QUERIES), 'Not all semantic paraphrase queries passed'),
        )
        checked(
            row,
            'distractor_filtered',
            lambda: require(
                all(entry['margin'] > 0 for entry in distractor_checks),
                'Semantic retrieval did not separate target from distractors',
            ),
        )
        return {
            'result': 'LIVE_SEMANTIC_EMBEDDING_OK',
            'model': config.model,
            'rankings': rankings,
            'distractor_checks': distractor_checks,
        }
    finally:
        cleanup(suite, row, 'embedding_cleanup', cleanup_all)


def extract_onebot_message_text(message_payload) -> str:
    if isinstance(message_payload, str):
        return message_payload
    if not isinstance(message_payload, list):
        return ''
    parts = []
    for segment in message_payload:
        if isinstance(segment, dict) and segment.get('type') == 'text':
            text = segment.get('data', {}).get('text')
            if isinstance(text, str):
                parts.append(text)
    return ''.join(parts)


class OneBotSandboxPeer:
    """Minimal OneBot v11 protocol peer (no LangBot imports) for real adapter wire verification."""

    def __init__(self, self_id: int, *, user_id: int = 10001, group_id: int = 20001):
        self.self_id = self_id
        self.user_id = user_id
        self.group_id = group_id
        self._next_message_id = 100
        self.user = {'user_id': user_id, 'nickname': 'LiveQAUser', 'sex': 'unknown', 'age': 20}
        self.group = {
            'group_id': group_id,
            'group_name': 'LiveQAGroup',
            'member_count': 2,
            'max_member_count': 200,
        }
        self.member = {**self.user, 'group_id': group_id, 'card': 'LiveMember', 'role': 'member', 'title': ''}

    def build_message_event(self, kind: str, text: str) -> dict:
        self._next_message_id += 1
        event = {
            'post_type': 'message',
            'message_type': kind,
            'sub_type': 'friend' if kind == 'private' else 'normal',
            'time': int(time.time()),
            'self_id': self.self_id,
            'message_id': self._next_message_id,
            'user_id': self.user_id,
            'message': [{'type': 'text', 'data': {'text': text}}],
            'raw_message': text,
            'font': 0,
            'sender': copy.deepcopy(self.user),
        }
        if kind == 'group':
            event.update(group_id=self.group_id, anonymous=None, sender=copy.deepcopy(self.member))
        return event

    def handle_action(self, frame: dict) -> dict:
        action = frame.get('action')
        if action in ('send_msg', 'send_private_msg', 'send_group_msg'):
            self._next_message_id += 1
            return {'status': 'ok', 'retcode': 0, 'data': {'message_id': self._next_message_id}}
        if action == 'get_group_info':
            return {'status': 'ok', 'retcode': 0, 'data': copy.deepcopy(self.group)}
        if action == 'get_group_member_info':
            return {'status': 'ok', 'retcode': 0, 'data': copy.deepcopy(self.member)}
        if action == 'get_login_info':
            return {'status': 'ok', 'retcode': 0, 'data': {'user_id': self.self_id, 'nickname': 'LiveQABot'}}
        return {'status': 'failed', 'retcode': 1404, 'data': None}


def _onebot_ws_uri(core_base_url: str, bot_uuid: str) -> str:
    parsed = urllib.parse.urlsplit(core_base_url)
    scheme = 'wss' if parsed.scheme == 'https' else 'ws'
    return f'{scheme}://{parsed.netloc}/bots/{bot_uuid}/onebot/v11/ws'


def _verify_onebot_auth_rejected(ws_uri: str, self_id: str) -> None:
    from websockets.exceptions import InvalidStatus
    from websockets.sync.client import connect

    try:
        with connect(
            ws_uri,
            proxy=None,
            open_timeout=10,
            additional_headers={
                'Authorization': 'Bearer intentionally-invalid-onebot-token',
                'X-Self-ID': self_id,
                'X-Client-Role': 'Universal',
            },
        ):
            raise ValueError('OneBot reverse_ws accepted an invalid Bearer token')
    except InvalidStatus as exc:
        status_code = getattr(getattr(exc, 'response', None), 'status_code', None)
        require(status_code == 401, f'Expected HTTP 401 for invalid OneBot token, got {status_code}')


def _run_onebot_turn(socket_peer, peer: OneBotSandboxPeer, kind: str, sentinel: str, *, timeout: float = 90.0) -> dict:
    prompt = f'Reply with exactly {sentinel} and nothing else.'
    incoming = peer.build_message_event(kind, prompt)
    socket_peer.send(json.dumps(incoming))
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f'Timed out waiting for OneBot {kind} reply action')
        frame = json.loads(socket_peer.recv(timeout=remaining))
        response = peer.handle_action(frame) | {'echo': frame.get('echo')}
        socket_peer.send(json.dumps(response))
        action = frame.get('action')
        if action in ('send_msg', 'send_private_msg', 'send_group_msg'):
            params = frame.get('params', {})
            delivered_text = extract_onebot_message_text(params.get('message'))
            if action == 'send_msg':
                require(
                    params.get('message_type') == kind,
                    f'OneBot send_msg used the wrong message_type: {params.get("message_type")}',
                )
            else:
                require(
                    action == f'send_{kind}_msg',
                    f'OneBot {kind} reply used the wrong action: {action}',
                )
            if kind == 'private':
                require(
                    int(params.get('user_id', -1)) == peer.user_id,
                    f'OneBot private delivery targeted wrong user_id: {params.get("user_id")}',
                )
            else:
                require(
                    int(params.get('group_id', -1)) == peer.group_id,
                    f'OneBot group delivery targeted wrong group_id: {params.get("group_id")}',
                )
            require(
                delivered_text == sentinel,
                f'OneBot {kind} reply text differed from the expected fixture sentinel',
            )
            return {
                'action': action,
                'message_type': params.get('message_type'),
                'user_id': params.get('user_id'),
                'group_id': params.get('group_id'),
                'kind': kind,
                'delivered_text': delivered_text,
                'sentinel': sentinel,
            }


def run_live_real_adapter(suite, config: LiveAdapterConfig, row: dict) -> dict:
    for secret in (config.llm_api_key, config.access_token):
        if secret and secret not in suite.secrets:
            suite.secrets.append(secret)
    headers = auth_headers(suite)
    tag = 'qa-live-adapter-' + uuid4().hex[:10]
    owned_provider: dict = {'kind': 'provider', 'name': tag + '-provider', 'state': 'creating'}
    owned_model: dict = {'kind': 'llm-model', 'name': config.llm_model, 'state': 'creating'}
    owned_pipeline: dict = {'kind': 'pipeline', 'name': tag + '-pipeline', 'state': 'creating'}
    owned_bot: dict = {'kind': 'bot', 'name': tag + '-bot', 'state': 'creating'}
    row.setdefault('owned_resources', []).extend([owned_provider, owned_model, owned_pipeline, owned_bot])
    journal(suite, row)

    def cleanup_all():
        errors = []
        for owned, base_path in (
            (owned_bot, '/api/v1/platform/bots'),
            (owned_pipeline, '/api/v1/pipelines'),
            (owned_model, '/api/v1/provider/models/llm'),
            (owned_provider, '/api/v1/provider/providers'),
        ):
            if 'uuid' not in owned:
                continue
            path = f'{base_path}/{owned["uuid"]}'
            try:
                status, _ = api(suite, 'GET', path, headers=headers)
                if status != 404:
                    require(status == 200, f'Cannot inspect owned {owned["kind"]} before cleanup')
                    _api_data(suite, 'DELETE', path, headers=headers)
                status, _ = api(suite, 'GET', path, headers=headers)
                require(status == 404, f'Owned {owned["kind"]} remained visible after cleanup')
                owned['state'] = 'deleted'
            except Exception as exc:
                errors.append(f'{owned["kind"]} cleanup: {exc}')
        require(not errors, '; '.join(errors))

    try:
        created_provider = _api_data(
            suite,
            'POST',
            '/api/v1/provider/providers',
            {
                'name': owned_provider['name'],
                'requester': config.llm_requester,
                'base_url': config.llm_base_url,
                'api_keys': [config.llm_api_key],
            },
            headers=headers,
        )
        owned_provider.update(uuid=created_provider['uuid'], state='created')
        journal(suite, row)

        created_model = _api_data(
            suite,
            'POST',
            '/api/v1/provider/models/llm',
            {
                'name': config.llm_model,
                'provider_uuid': owned_provider['uuid'],
                'abilities': [],
                'context_length': 8192,
                'extra_args': {'request_policy': {'retries': 0}},
            },
            headers=headers,
        )
        owned_model.update(uuid=created_model['uuid'], state='created')
        journal(suite, row)

        created_pipeline = _api_data(
            suite,
            'POST',
            '/api/v1/pipelines',
            {
                'name': owned_pipeline['name'],
                'description': 'Live real-adapter verification pipeline',
                'extensions_preferences': {
                    'enable_all_plugins': False,
                    'workspace_operations': [],
                    'plugins': [{'author': 'langbot-team', 'name': 'LocalAgent'}],
                },
            },
            headers=headers,
        )
        owned_pipeline.update(uuid=created_pipeline['uuid'], state='created')
        journal(suite, row)

        current_pipeline = _api_data(suite, 'GET', f'/api/v1/pipelines/{owned_pipeline["uuid"]}', headers=headers)[
            'pipeline'
        ]
        pipeline_config = copy.deepcopy(current_pipeline['config'])
        pipeline_config['ai'] = {
            'runner': {
                'id': 'plugin:langbot-team/LocalAgent/default',
                'expire-time': 0,
                'group-context': 'group',
            },
            'runner_config': {
                'plugin:langbot-team/LocalAgent/default': {
                    'model': {'primary': owned_model['uuid'], 'fallbacks': []},
                    'prompt': [
                        {
                            'role': 'system',
                            'content': (
                                'You are a live verification echo assistant. Reply with the exact '
                                'LANGBOT_LIVE_ADAPTER_OK_* token from the user message and nothing else. '
                                'Do not call tools.'
                            ),
                        }
                    ],
                    'knowledge-bases': [],
                    'box-enabled': False,
                    'timeout': 60,
                    'max-round': 4,
                }
            },
        }
        _api_data(
            suite,
            'PUT',
            f'/api/v1/pipelines/{owned_pipeline["uuid"]}',
            {
                'name': current_pipeline['name'],
                'description': current_pipeline['description'],
                'config': pipeline_config,
            },
            headers=headers,
        )

        adapter_config: dict = {
            'connection_mode': 'reverse_ws',
            'access-token': config.access_token,
            'self_id': config.self_id,
        }

        created_bot = _api_data(
            suite,
            'POST',
            '/api/v1/platform/bots',
            {
                'name': owned_bot['name'],
                'description': 'Live OneBot v11 real messaging-platform adapter fixture',
                'adapter': config.adapter,
                'enable': True,
                'adapter_config': adapter_config,
                'event_bindings': [
                    {
                        'id': 'live-adapter-route',
                        'event_pattern': 'message.received',
                        'target_type': 'pipeline',
                        'target_uuid': owned_pipeline['uuid'],
                        'enabled': True,
                        'filters': [],
                    }
                ],
                'message_policy': {
                    'trigger': {'group-respond-rules': {'enabled': False}},
                    'output': {'misc': {'at-sender': False, 'quote-origin': False}},
                },
                'plugin_processors': [],
            },
            headers=headers,
        )
        owned_bot.update(uuid=created_bot['uuid'], state='created')
        journal(suite, row)

        bot_readback = _api_data(suite, 'GET', f'/api/v1/platform/bots/{owned_bot["uuid"]}', headers=headers)['bot']
        require(
            bot_readback.get('adapter') == REAL_PLATFORM_ADAPTER and bot_readback.get('enable') is True,
            'Created live bot did not persist as an enabled onebot-v11 adapter',
        )

        from websockets.sync.client import connect

        ws_uri = _onebot_ws_uri(suite.variables['core_base_url'], owned_bot['uuid'])
        checked(row, 'adapter_auth_rejected', lambda: _verify_onebot_auth_rejected(ws_uri, config.self_id))

        peer = OneBotSandboxPeer(int(config.self_id))
        private_sentinel = f'LANGBOT_LIVE_ADAPTER_OK_PRIV_{uuid4().hex[:8].upper()}'
        group_sentinel = f'LANGBOT_LIVE_ADAPTER_OK_GRP_{uuid4().hex[:8].upper()}'

        with closing(ledger(suite)) as db:
            after_id = high_water_mark(db)

        with connect(
            ws_uri,
            proxy=None,
            open_timeout=10,
            additional_headers={
                'Authorization': 'Bearer ' + config.access_token,
                'X-Self-ID': config.self_id,
                'X-Client-Role': 'Universal',
            },
        ) as socket_peer:
            private_receipt = checked(
                row,
                'adapter_private_roundtrip',
                lambda: _run_onebot_turn(socket_peer, peer, 'private', private_sentinel),
            )
            group_receipt = checked(
                row,
                'adapter_group_roundtrip',
                lambda: _run_onebot_turn(socket_peer, peer, 'group', group_sentinel),
            )

        def verify_ledger():
            deadline = time.monotonic() + 30
            with closing(ledger(suite)) as db:
                while True:
                    rows = db.execute(
                        'SELECT run_id, conversation_id, status, status_reason, finished_at, bot_id '
                        'FROM agent_run WHERE workspace_id=? AND bot_id=? AND id>? ORDER BY id',
                        (suite.variables['workspace_uuid'], owned_bot['uuid'], after_id),
                    ).fetchall()
                    completed = [
                        dict(item)
                        for item in rows
                        if item['finished_at'] or item['status'] in {'completed', 'failed', 'timeout', 'cancelled'}
                    ]
                    if len(completed) >= 2:
                        break
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Live adapter AgentRuns did not reach terminal state within 30s')
                    time.sleep(0.1)
                require(len(completed) == 2, f'Expected exactly 2 AgentRuns for live adapter bot, got {len(completed)}')
                conversations = {item['conversation_id'] for item in completed}
                require(len(conversations) == 2, 'Live private and group turns collapsed into one conversation_id')
                runs = {}
                for run in completed:
                    require(run['bot_id'] == owned_bot['uuid'], 'Persisted AgentRun recorded wrong bot_id')
                    check_run(db, run, {})
                    runs[run['conversation_id']] = run['run_id']
                return runs

        run_ids = checked(row, 'adapter_ledger_terminal', verify_ledger)
        return {
            'result': 'LIVE_REAL_ADAPTER_OK',
            'adapter': config.adapter,
            'adapter_mode': config.adapter_mode,
            'llm_model': config.llm_model,
            'private_receipt': private_receipt,
            'group_receipt': group_receipt,
            'run_ids': run_ids,
        }
    finally:
        cleanup(suite, row, 'adapter_cleanup', cleanup_all)
