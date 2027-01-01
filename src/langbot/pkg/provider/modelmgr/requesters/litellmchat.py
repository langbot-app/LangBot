"""LiteLLM unified requester for chat, embedding, and rerank."""

from __future__ import annotations

from ....i18n import t

import typing
import copy
import time
import json
import os
import re
import secrets
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from contextlib import asynccontextmanager
from openai import AsyncOpenAI
from ..http_pool import RequesterHTTPPool
from ..prompt_caching import apply_prompt_caching
import asyncio
import httpx
from urllib.parse import urlsplit
from ..request_policy import current_call, RequestPolicy, error_metadata

import langbot
import litellm
import litellm.exceptions as litellm_exceptions
from litellm import acompletion, aembedding, arerank, atranscription, aspeech
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.llms.openai.openai import OpenAIChatCompletion
from litellm.secret_managers.main import get_secret, get_secret_bool

from .. import errors, reasoning, requester, request_budget
from . import minimax
from ....utils import httpclient, image
import langbot_plugin.api.entities.builtin.resource.tool as resource_tool
import langbot_plugin.api.entities.builtin.pipeline.query as pipeline_query
import langbot_plugin.api.entities.builtin.provider.message as provider_message


@dataclass
class _StreamToolCall:
    index: int
    id: str = ''
    name: str = ''
    type: str = 'function'
    arguments: list[str] = field(default_factory=list)
    fields: dict[str, typing.Any] = field(default_factory=dict)
    possible_continuation: _StreamToolCall | None = None

    def has_complete_arguments(self) -> bool:
        # A repeated name can start another call at the same position. An
        # empty or partial argument fragment can still belong to a late ID.
        try:
            return isinstance(json.loads(''.join(self.arguments)), dict)
        except json.JSONDecodeError:
            return False


class _StreamToolCalls:
    """Track provider indices until each named call has a stable wire ID."""

    def __init__(self):
        self.by_index: dict[int, _StreamToolCall] = {}
        self.by_id: dict[str, _StreamToolCall] = {}
        self.pending: deque[_StreamToolCall] = deque()

    def resolve(self, index: int, call_id: str, name: str) -> _StreamToolCall:
        call = self.by_index.get(index)
        if call_id in self.by_id:
            call = self.by_id[call_id]
        elif call is None or (call_id and call.id) or (name and call.name and name != call.name):
            call = _StreamToolCall(index)
        elif name and call_id and call.has_complete_arguments():
            # A new start frame for the same function can precede its arguments.
            # If none follow, this frame only supplied the missing ID.
            call.possible_continuation = _StreamToolCall(index)
            call = call.possible_continuation
        self.by_index[index] = call
        if call_id:
            call.id = call_id
            self.by_id[call_id] = call
        if name:
            call.name = name
        return call

    def drain(self, final: bool) -> list[dict] | None:
        # MessageChunk drops the index. Publishing a provisional ID would split
        # one call in ID-keyed consumers. Keep later calls in source order too.
        normalized = []
        while self.pending:
            call = self.pending[0]
            if not call.id and not final:
                break
            self.pending.popleft()
            if not call.arguments:
                continue
            continuation = call.possible_continuation
            if continuation and not ''.join(continuation.arguments).strip():
                call.id = continuation.id
                call.fields.update(continuation.fields)
                continuation.arguments.clear()
            if not call.id:
                # Ollama can omit IDs entirely. Avoid collisions with provider IDs.
                call.id = f'call_{call.index}'
                while call.id in self.by_id:
                    call.id += '_'
                self.by_id[call.id] = call
            value = {
                'id': call.id,
                'type': call.type,
                'function': {'name': call.name, 'arguments': ''.join(call.arguments)},
            }
            if call.fields:
                value['provider_specific_fields'] = call.fields.copy()
            normalized.append(value)
            call.arguments.clear()
        return normalized or None


class _EmbeddingRetryClient:
    """Keep LiteLLM's embedding default from overwriting SDK retry settings.

    LiteLLM replaces zero with its default and assigns that value to the
    supplied client's max_retries. Keep that assignment on this request-local
    facade; requests still use the SDK client's explicitly configured budget.
    """

    def __init__(self, client):
        self._client = client
        self.max_retries = client.max_retries

    def __getattr__(self, name):
        return getattr(self._client, name)


class _LeasedHTTPHandler(AsyncHTTPHandler):
    """Adapt a leased transport without LiteLLM's hidden connection-error retry."""

    def __init__(self, client, timeout):
        self.client = client
        self.timeout = timeout
        self.event_hooks = None
        self.client_alias = 'langbot'

    async def post(self, url, *, timeout=None, stream=False, logging_obj=None, **kwargs):
        if isinstance(kwargs.get('data'), (str, bytes)):
            kwargs['content'] = kwargs.pop('data')
        request = self.client.build_request('POST', url, timeout=timeout or self.timeout, **kwargs)
        response = await self.client.send(request, stream=stream)
        if response.is_error:
            # Buffer the error body before releasing the stream so LiteLLM can
            # still map the HTTP status and upstream error code.
            try:
                await response.aread()
            finally:
                await response.aclose()
            response.raise_for_status()
        return response

    async def close(self):
        pass  # The requester's lease owns the transport.

    async def __aexit__(self, *args):
        pass

    def __del__(self):
        pass


class _ThinkStripState:
    """Drop explicit think blocks, buffering only possible split tag prefixes.

    Untagged text must stream immediately: an orphan closing tag cannot identify
    earlier text as reasoning without delaying every ordinary answer until EOF.
    """

    _THINK_OPEN = '<think>'
    _THINK_CLOSE = '</think>'
    _LEGACY_OPEN = 'CRETIRE_REASONING_BEGINk'
    _LEGACY_CLOSE = 'CRETIRE_REASONING_ENDk'

    def __init__(self) -> None:
        self._pairs: tuple[tuple[str, str], ...] = (
            (self._THINK_OPEN, self._THINK_CLOSE),
            (self._LEGACY_OPEN, self._LEGACY_CLOSE),
        )
        self._open_tags = tuple(open_tag for open_tag, _close_tag in self._pairs)
        self._buf = ''
        self._close_tag: str | None = None

    def feed(self, chunk: str) -> str:
        """Feed a streaming delta and return user-visible content."""
        if not chunk:
            return chunk

        text = self._buf + chunk
        if self._close_tag is not None:
            return self._consume_think_body(text)

        return self._process_visible_text(text)

    def flush(self) -> str:
        """Release buffered visible content when the stream ends."""
        if self._close_tag is not None:
            self._buf = ''
            self._close_tag = None
            return ''

        pending, self._buf = self._buf, ''
        self._close_tag = None
        return pending

    def _consume_think_body(self, text: str) -> str:
        close_tag = self._close_tag
        if close_tag is None:
            return text

        close_idx = text.find(close_tag)
        if close_idx != -1:
            self._close_tag = None
            self._buf = ''
            return self._process_visible_text(text[close_idx + len(close_tag) :])

        self._buf = self._close_prefix(text, close_tag)
        return ''

    def _process_visible_text(self, text: str) -> str:
        out: list[str] = []
        index = 0

        while index < len(text):
            open_idx, open_tag, close_tag = self._find_next_open(text, index)
            if open_idx == -1:
                emit_end = self._visible_emit_end(text, index)
                out.append(text[index:emit_end])
                self._buf = text[emit_end:]
                return ''.join(out)

            out.append(text[index:open_idx])
            body_start = open_idx + len(open_tag)
            close_idx = text.find(close_tag, body_start)
            if close_idx == -1:
                self._close_tag = close_tag
                self._buf = self._close_prefix(text[body_start:], close_tag)
                return ''.join(out)

            index = close_idx + len(close_tag)

        self._buf = ''
        return ''.join(out)

    def _find_next_open(self, text: str, start: int) -> tuple[int, str, str]:
        best_idx = -1
        best_open = ''
        best_close = ''
        for open_tag, close_tag in self._pairs:
            idx = text.find(open_tag, start)
            if idx != -1 and (best_idx == -1 or idx < best_idx):
                best_idx = idx
                best_open = open_tag
                best_close = close_tag
        return best_idx, best_open, best_close

    def _visible_emit_end(self, text: str, start: int) -> int:
        visible = text[start:]
        limit = min(len(visible), max(len(open_tag) for open_tag in self._open_tags) - 1)
        for keep in range(limit, 0, -1):
            suffix = visible[-keep:]
            if any(open_tag.startswith(suffix) for open_tag in self._open_tags):
                return len(text) - keep
        return len(text)

    @staticmethod
    def _close_prefix(text: str, close_tag: str) -> str:
        limit = min(len(text), len(close_tag) - 1)
        for keep in range(limit, 0, -1):
            suffix = text[-keep:]
            if close_tag.startswith(suffix):
                return suffix
        return ''


class LiteLLMRequester(requester.ProviderAPIRequester):
    """LiteLLM unified API requester supporting chat, embedding, and rerank."""

    reports_raw_timing = True
    TOKEN_COUNT_TIMEOUT = 4.0
    # A count that outlived its caller (timeout or cancellation). Its thread
    # cannot be stopped, so no new count starts until it finishes.
    _stalled_count_task: asyncio.Task | None = None

    _EMBEDDING_MODEL_HINTS = ('embedding', 'embed', 'bge-', 'e5-', 'm3e', 'gte-', 'text-embedding')
    _RERANK_MODEL_HINTS = ('rerank', 're-rank', 're_rank')
    _ASR_MODEL_HINTS = (
        'whisper',
        'sensevoice',
        'asr',
        'paraformer',
        'conformer',
        'speech-to-text',
        'transcription',
        'stt',
    )
    _TTS_MODEL_HINTS = ('tts', 'text-to-speech', 'speech-synthesis', 'cosyvoice', 'voice-clone', 'sambert', 'chattts')
    _QWEN_DEDICATED_THINKING_MODELS = frozenset(
        {
            'qwen3.7-max-preview',
            'qwen3.7-max-2026-05-17',
        }
    )
    _QWEN_REASONING_BUDGETS = {
        'low': 1024,
        'medium': 4096,
        'high': 8192,
    }
    _INFERRED_EFFORT_PROVIDERS = frozenset(
        {
            'anthropic',
            'gemini',
            'groq',
            'mistral',
            'openai',
            'openrouter',
            'together_ai',
            'xai',
        }
    )
    _REQUESTER_REASONING_FAMILIES = {
        'openai-chat-completions': 'openai',
        'anthropic-messages': 'anthropic',
        'deepseek-chat-completions': 'deepseek',
        'moonshot-chat-completions': 'kimi',
        'moonshot-cn-chat-completions': 'kimi',
        'bailian-chat-completions': 'qwen',
        'doubao-chat-completions': 'doubao',
        'mimo-chat-completions': 'mimo',
        'minimax-chat-completions': 'minimax',
    }

    default_config: dict[str, typing.Any] = {
        'base_url': '',
        'timeout': 120,
        'custom_llm_provider': '',
        'drop_params': False,
        'num_retries': 0,
        'api_version': '',
        'requester_name': '',
    }

    async def initialize(self):
        """Initialize LiteLLM client settings."""
        self._http_pool = RequesterHTTPPool(
            follow_redirects=True, drain_sse=self._get_custom_llm_provider() == 'openai'
        )

    async def aclose(self):
        if getattr(self, '_http_pool', None) is not None:
            await self._http_pool.aclose()
        if hasattr(self, '_metadata_cache'):
            self._metadata_cache.clear()

    @asynccontextmanager
    async def _client_args(self, args):
        pool = getattr(self, '_http_pool', None)
        provider = args.get('custom_llm_provider') or self._get_custom_llm_provider()
        chat = self.requester_cfg.get('litellm_chat', {})
        if pool is None or args.get('client') is not None:
            yield args
            return
        if provider not in ('openai', 'openrouter') and not (provider and provider == chat.get('provider')):
            yield args
            return
        # Preserve explicitly customized LiteLLM transports and TLS settings.
        if (
            any(args.get(key) is not None for key in ('shared_session', 'http_client', 'ssl_verify', 'ssl_certificate'))
            or getattr(litellm, 'aclient_session', None) is not None
            or getattr(litellm, 'ssl_verify', True) is not True
            or getattr(litellm, 'ssl_certificate', None)
            or getattr(litellm, 'force_ipv4', False)
            or any(name in os.environ for name in ('SSL_VERIFY', 'SSL_CERTIFICATE'))
        ):
            yield args
            return
        if not args['model'].startswith(f'{provider}/'):
            yield args  # A caller redirected the model; let LiteLLM resolve its transport.
            return
        model_name = args['model'].removeprefix(f'{provider}/')
        if provider == 'openrouter' and model_name in litellm.open_ai_chat_completion_models:
            yield args  # Preserve LiteLLM's alternate bare-model routing.
            return
        transport_started = time.perf_counter()
        async with pool.lease() as client:
            state = current_call.get()
            if state:
                state.metrics['transport_setup_ms'] = round(
                    state.metrics.get('transport_setup_ms', 0) + (time.perf_counter() - transport_started) * 1000, 3
                )
            if (
                provider == 'openrouter'
                or (provider == chat.get('provider') and chat.get('client') == 'httpx')
                or get_secret_bool('EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER')
            ):
                yield {**args, 'client': _LeasedHTTPHandler(client, args.get('timeout', 120))}
                return
            # A fresh lightweight SDK wrapper keeps rotating keys, organization
            # and deadlines request-local; only its HTTP transport is reused.
            api_key = args.get('api_key') or litellm.api_key or litellm.openai_key or get_secret('OPENAI_API_KEY')
            if not api_key:
                raise errors.RequesterError(
                    t('No API key is configured for this model provider'),
                    code='authentication',
                    retryable=False,
                )
            sdk = AsyncOpenAI(
                api_key=api_key,
                base_url=(
                    args.get('api_base')
                    or litellm.api_base
                    or get_secret('OPENAI_BASE_URL')
                    or get_secret('OPENAI_API_BASE')
                    or 'https://api.openai.com/v1'
                ),
                http_client=client,
                organization=args.get('organization') or litellm.organization,
                timeout=args.get('timeout', 120),
                max_retries=0,
            )
            yield {**args, 'client': sdk}

    def _cached_metadata(self, key, compute):
        if not hasattr(self, '_metadata_cache'):
            self._metadata_cache = OrderedDict()
        cache = self._metadata_cache
        cached = cache.get(key)
        if cached is not None and time.monotonic() - cached[0] < 300:
            cache.move_to_end(key)
            return copy.deepcopy(cached[1])
        value = compute()
        cache[key] = (time.monotonic(), copy.deepcopy(value))
        cache.move_to_end(key)
        while len(cache) > 128:
            cache.popitem(last=False)
        return value

    def _build_litellm_model_name(self, model_name: str, custom_llm_provider: str | None = None) -> str:
        """Build LiteLLM model name with provider prefix if needed."""
        provider = custom_llm_provider or self.requester_cfg.get('custom_llm_provider', '')
        if provider == 'gemini' and model_name.startswith('models/'):
            # Google's model list (and its OpenAI-compatible mirror) returns ids
            # such as "models/gemini-2.5-flash". LiteLLM's native Gemini route
            # already adds the "models/" segment, so keep only the bare id.
            model_name = model_name[len('models/') :]
        if provider:
            # LiteLLM format: provider/model_name
            if model_name.startswith(f'{provider}/'):
                return model_name
            return f'{provider}/{model_name}'
        # If no custom provider, assume model_name already includes prefix or is OpenAI-compatible
        return model_name

    def _get_custom_llm_provider(self) -> str | None:
        return self.requester_cfg.get('custom_llm_provider') or None

    def _chat_provider(self, model: requester.RuntimeLLMModel, extra_args: dict) -> str | None:
        if self._uses_openrouter_protocol():
            return 'openrouter'
        default = self._get_custom_llm_provider()
        chat = self.requester_cfg.get('litellm_chat')
        if not chat or '/' in model.model_entity.name:
            return default
        # Preserve redirected calls and options a native adapter may silently drop.
        for params in (model.model_entity.extra_args, extra_args):
            if params and any(
                key in params
                for key in ('model', 'api_base', 'base_url', 'custom_llm_provider', 'client', 'web_search_options')
            ):
                return default
        return chat['provider']

    def _chat_route(self, model: requester.RuntimeLLMModel, extra_args: dict) -> tuple[str | None, str]:
        """Resolve the same protocol and qualified model for counting, budgeting and dispatch."""
        provider = self._chat_provider(model, extra_args)
        return provider, self._build_litellm_model_name(model.model_entity.name, provider)

    def _uses_openrouter_protocol(self) -> bool:
        return (
            self._get_custom_llm_provider() == 'openrouter'
            or self.requester_cfg.get('requester_name') == 'openrouter-chat-completions'
        )

    def _safe_litellm_bool_helper(self, helper_name: str, model_name: str) -> bool:
        """Call a LiteLLM boolean capability helper without letting metadata gaps fail requests."""
        return self._cached_metadata(
            ('bool', helper_name, model_name), lambda: self._uncached_litellm_bool_helper(helper_name, model_name)
        )

    def _uncached_litellm_bool_helper(self, helper_name, model_name):
        helper = getattr(litellm, helper_name, None)
        if helper_name == 'supports_pdf_input' and not callable(helper):
            from litellm.utils import supports_pdf_input

            helper = supports_pdf_input
        if not callable(helper):
            return False

        provider = self._get_custom_llm_provider()
        candidates: list[tuple[str, str | None]] = [
            (candidate, None) for candidate in self._metadata_model_candidates(model_name)
        ]
        candidates.append((model_name, provider))
        litellm_model_name = self._build_litellm_model_name(model_name)
        if litellm_model_name != model_name:
            candidates.append((litellm_model_name, None))
        for metadata_provider in self._metadata_provider_candidates(model_name):
            candidates.append((f'{metadata_provider}/{model_name}', None))

        tried_candidates: set[tuple[str, str | None]] = set()
        for candidate_model, candidate_provider in candidates:
            candidate_key = (candidate_model, candidate_provider)
            if candidate_key in tried_candidates:
                continue
            tried_candidates.add(candidate_key)
            try:
                if bool(helper(model=candidate_model, custom_llm_provider=candidate_provider)):
                    return True
            except Exception:
                continue
        return False

    @staticmethod
    def _positive_int(value: typing.Any) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int) and value > 0:
            return value
        if isinstance(value, str) and value.isdigit():
            parsed_value = int(value)
            if parsed_value > 0:
                return parsed_value
        return None

    def _context_length_from_scan_payload(self, model_payload: dict[str, typing.Any] | None) -> int | None:
        if not model_payload:
            return None

        for field_name in ('context_length', 'context_window', 'max_context_length'):
            context_length = self._positive_int(model_payload.get(field_name))
            if context_length is not None:
                return context_length
        return None

    def _context_length_from_litellm_model_info(self, model_info: typing.Any) -> int | None:
        if isinstance(model_info, dict):
            return self._positive_int(model_info.get('max_input_tokens'))
        return self._positive_int(getattr(model_info, 'max_input_tokens', None))

    def _metadata_provider_candidates(self, model_name: str) -> list[str]:
        normalized_model_name = (model_name or '').lower()
        candidates = []
        if normalized_model_name.startswith(('moonshot-', 'kimi-')):
            candidates.append('moonshot')
        if normalized_model_name.startswith('deepseek-'):
            candidates.append('deepseek')

        base_url = self.requester_cfg.get('base_url', '').lower()
        if 'moonshot' in base_url:
            candidates.append('moonshot')
        if 'deepseek' in base_url:
            candidates.append('deepseek')

        deduped_candidates = []
        for candidate in candidates:
            if candidate not in deduped_candidates:
                deduped_candidates.append(candidate)
        return deduped_candidates

    @staticmethod
    def _metadata_model_candidates(model_name: str) -> list[str]:
        """Return known equivalent model IDs used only for LiteLLM metadata lookup."""
        normalized_model_name = (model_name or '').lower()
        if normalized_model_name.startswith('mimo-v2.5'):
            return [f'openrouter/xiaomi/{normalized_model_name}']
        return []

    def _safe_context_length(self, model_name: str) -> int | None:
        return self._cached_metadata(('model', model_name), lambda: self._uncached_model_info(model_name))

    def _uncached_model_info(self, model_name):
        candidates = dict.fromkeys(
            [
                *self._metadata_model_candidates(model_name),
                model_name,
                self._build_litellm_model_name(model_name),
                *(f'{provider}/{model_name}' for provider in self._metadata_provider_candidates(model_name)),
            ]
        )
        for candidate in candidates:
            try:
                info = litellm.get_model_info(candidate)
            except Exception:
                continue
            length = self._context_length_from_litellm_model_info(info)
            if length is not None:
                return length

        # A catalog entry can still be usable when provider resolution fails.
        catalog = getattr(litellm, 'model_cost', {})
        for candidate in candidates:
            length = self._context_length_from_litellm_model_info(catalog.get(candidate))
            if length is not None:
                return length
        return None

    def _supports_function_calling(self, model_name: str) -> bool:
        return self._safe_litellm_bool_helper('supports_function_calling', model_name)

    def _supports_vision(self, model_name: str) -> bool:
        return self._safe_litellm_bool_helper('supports_vision', model_name)

    def _supports_reasoning(self, model_name: str) -> bool:
        return self._safe_litellm_bool_helper('supports_reasoning', model_name)

    def _requester_name(self, model: requester.RuntimeLLMModel | None = None) -> str:
        if model is not None:
            provider_entity = getattr(getattr(model, 'provider', None), 'provider_entity', None)
            name = getattr(provider_entity, 'requester', None)
            if isinstance(name, str) and name:
                return name.lower()
        return str(self.requester_cfg.get('requester_name') or '').lower()

    @staticmethod
    def _infer_reasoning_family_from_model_name(model_name: str) -> str:
        normalized_name = (model_name or '').lower()
        basename = normalized_name.rsplit('/', 1)[-1]
        if basename.startswith(('gpt-', 'chatgpt-', 'o1', 'o3', 'o4')):
            return 'openai'
        # Bedrock model IDs prefix Claude with the vendor and an optional region: us.anthropic.claude-*.
        if basename.startswith('claude-') or 'anthropic.claude-' in basename:
            return 'anthropic'
        if basename.startswith('deepseek-'):
            return 'deepseek'
        if basename.startswith(('kimi-', 'moonshot-')):
            return 'kimi'
        if basename.startswith(('qwen-', 'qwen3', 'qwq')):
            return 'qwen'
        if basename.startswith(('doubao-', 'seed-')):
            return 'doubao'
        if basename.startswith('mimo-'):
            return 'mimo'
        return ''

    def _reasoning_family(
        self,
        model_name: str,
        model: requester.RuntimeLLMModel | None = None,
    ) -> str:
        requester_name = self._requester_name(model)
        if requester_name in {'new-api-chat-completions', 'volcark-chat-completions'}:
            inferred_family = self._infer_reasoning_family_from_model_name(model_name)
            if inferred_family:
                return inferred_family
            return 'volcengine' if requester_name == 'volcark-chat-completions' else ''

        # Bailian's compatible endpoint also hosts Kimi models. Keep those
        # models on Kimi's ``thinking`` protocol instead of Qwen's
        # ``enable_thinking`` protocol.
        if requester_name == 'bailian-chat-completions':
            inferred_family = self._infer_reasoning_family_from_model_name(model_name)
            if inferred_family == 'kimi':
                return inferred_family

        requester_family = self._REQUESTER_REASONING_FAMILIES.get(requester_name)
        if requester_family:
            return requester_family

        inferred_family = self._infer_reasoning_family_from_model_name(model_name)
        provider = (self._get_custom_llm_provider() or '').lower()
        if provider == 'openai':
            return inferred_family or ('openai' if requester_name in {'', 'openai'} else '')
        if provider:
            return provider
        return inferred_family

    @staticmethod
    def _anthropic_adaptive_fallback(basename: str) -> bool:
        """Keep legacy gateway aliases usable when LiteLLM has no adaptive thinking flag."""
        if 'mythos-preview' in basename:
            return True
        parts = basename.split('-')
        if len(parts) < 3 or parts[0] != 'claude':
            return False
        model_families = {'opus', 'sonnet', 'fable', 'mythos'}
        if parts[1] in model_families:
            if parts[2] == '5':
                return True
            return len(parts) >= 4 and parts[2] == '4' and parts[3] in {'6', '7', '8'}
        return parts[1] == '5' and parts[2] in model_families

    def _anthropic_thinking_profile(self, model_name: str) -> tuple[bool, bool]:
        info = self._safe_model_info(model_name)
        basename = model_name.lower().rsplit('/', 1)[-1]
        always_on = info.get('thinking_always_on')
        if always_on is None:
            always_on = any(marker in basename for marker in ('fable-5', 'mythos-5', 'mythos-preview'))
        adaptive = info.get('supports_adaptive_thinking')
        if adaptive is None:
            adaptive = always_on or self._anthropic_adaptive_fallback(basename)
        return adaptive, always_on

    @staticmethod
    def _is_dedicated_qwen_thinking_model(model_name: str) -> bool:
        normalized_name = model_name.lower().rsplit('/', 1)[-1]
        return (
            normalized_name in LiteLLMRequester._QWEN_DEDICATED_THINKING_MODELS
            or normalized_name.startswith('qwq')
            or '-thinking' in normalized_name
        )

    @staticmethod
    def _supports_qwen_thinking_budget(model_name: str) -> bool:
        """Return whether the documented Qwen3 family supports thinking_budget."""
        normalized_name = model_name.lower().rsplit('/', 1)[-1]
        return normalized_name.startswith('qwen3')

    def _known_reasoning_levels(self, model_name: str, family: str) -> list[str] | None:
        normalized_name = model_name.lower().rsplit('/', 1)[-1]

        if family == 'minimax':
            return minimax.reasoning_levels(normalized_name)

        if family == 'deepseek' and normalized_name.startswith('deepseek-'):
            if normalized_name.startswith('deepseek-v4-'):
                return ['provider_default', 'disabled', 'low', 'high', 'xhigh', 'max']
            if 'reasoner' in normalized_name or '-r1' in normalized_name:
                return ['provider_default']
            return ['provider_default', 'disabled', 'enabled']

        if family == 'kimi':
            if normalized_name.startswith('kimi-k3'):
                return ['provider_default', 'low', 'high', 'max']
            if normalized_name.startswith('kimi-k2.7-code'):
                return ['provider_default']
            if normalized_name.startswith(('kimi-k2.5', 'kimi-k2.6')):
                return ['provider_default', 'disabled', 'enabled']
            if 'thinking' in normalized_name:
                return ['provider_default']

        if family == 'qwen' and normalized_name.startswith(('qwen-', 'qwen3', 'qwq')):
            if self._is_dedicated_qwen_thinking_model(normalized_name):
                if self._supports_qwen_thinking_budget(normalized_name):
                    return ['provider_default', 'low', 'medium', 'high']
                return ['provider_default']
            if self._supports_qwen_thinking_budget(normalized_name):
                return ['provider_default', 'disabled', 'low', 'medium', 'high']
            return ['provider_default', 'disabled', 'enabled']

        if family == 'doubao' and normalized_name.startswith(('doubao-', 'seed-')):
            return ['provider_default', 'disabled', 'low', 'medium', 'high']

        if family == 'mimo' and normalized_name.startswith(('mimo-v2.5',)):
            return ['provider_default', 'disabled', 'enabled']

        if family == 'anthropic' and normalized_name.startswith('claude-'):
            return ['provider_default', 'low', 'medium', 'high']

        if family == 'openai' and normalized_name.startswith(('gpt-5', 'o1', 'o3', 'o4')):
            return ['provider_default', 'low', 'medium', 'high']

        return None

    def _openai_reasoning_levels(self, model_name: str) -> list[str]:
        model_info = self._safe_model_info(model_name)
        declared = model_info.get('reasoning_effort_levels')
        levels = ['provider_default']
        for effort in ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max'):
            if isinstance(declared, (list, tuple)):
                supported = effort in declared
            else:
                flag = model_info.get(f'supports_{effort}_reasoning_effort')
                supported = flag is True or (flag is None and effort in ('low', 'medium', 'high'))
            if supported:
                levels.append('disabled' if effort == 'none' else effort)
        return levels

    def _safe_model_info(self, model_name: str) -> dict[str, typing.Any]:
        helper = getattr(litellm, 'get_model_info', None)
        if not callable(helper):
            return {}

        candidates = [
            *self._metadata_model_candidates(model_name),
            model_name,
            self._build_litellm_model_name(model_name),
        ]
        for candidate in candidates:
            try:
                info = helper(candidate)
            except Exception:
                continue
            if isinstance(info, dict):
                return info
            model_dump = getattr(info, 'model_dump', None)
            if callable(model_dump):
                try:
                    dumped = model_dump()
                    if isinstance(dumped, dict):
                        return dumped
                except Exception:
                    continue
        return {}

    @staticmethod
    def _unmeasured_budget_shape(args):
        # These can append or replace input after the Chat Completions count.
        unmeasured = {
            'response_format',
            'functions',
            'function_call',
            'system',
            'instructions',
            'input',
            'previous_response_id',
            'additional_drop_params',
            'fallbacks',
            'mock_response',
        }
        body = args.get('extra_body', {})
        return (
            not isinstance(body, dict)
            or bool(set(args) & unmeasured)
            or bool(set(body) & (unmeasured | {'model', 'messages', 'tools', 'tool_choice'}))
        )

    def _request_budget_cap_hints(self, model, provider):
        # Only advertise tested Chat Completions/Messages contracts. Responses/Codex,
        # opaque routers and adapters allowed to silently drop parameters remain input-only.
        config = model.model_entity.extra_args or {}
        if (
            provider not in ('openai', 'anthropic')
            or self._uses_openrouter_protocol()
            or self.requester_cfg.get('drop_params')
            or config.get('drop_params')
            or litellm.drop_params is True
            or litellm.disable_token_counter is True
            or self._unmeasured_budget_shape(config)
            or any(k in config for k in ('model', 'messages', 'custom_llm_provider', 'fallbacks'))
        ):
            return {}
        hints = {'request_budget_supported': True}
        try:
            caps = list(request_budget.output_limits(config))
        except errors.RequesterError:
            return {}
        model_name = model.model_entity.name
        model_max = self._cached_metadata(
            ('max-output', model_name), lambda: self._safe_model_info(model_name).get('max_output_tokens')
        )
        if request_budget.positive(model_max):
            caps.append(model_max)
        if caps:
            hints['max_output_tokens'] = min(caps)
        return hints

    @staticmethod
    def _normalize_anthropic_budget_args(args):
        # Native Messages translates thinking at top level. Unlike the OpenAI
        # client, this adapter may discard extra_body; move known native controls
        # into their actual SDK slots for negotiated requests only.
        body = args.get('extra_body') or {}
        controls = ('reasoning_effort', 'thinking')
        for key in controls:
            if key not in body:
                continue
            if key in args and args[key] != body[key]:
                raise errors.RequesterError(
                    'Conflicting Anthropic thinking controls for request budget', code='invalid_policy'
                )
            args[key] = body[key]
        if any(key in body for key in controls):
            args['extra_body'] = {k: v for k, v in body.items() if k not in controls}

    @staticmethod
    def _anthropic_output_floor(model, args):
        # The native adapter must never reduce the configured thinking budget to
        # squeeze it into a new max_tokens. Use the same effort-to-thinking map
        # as LiteLLM's actual request translation (legacy/adaptive).
        from litellm.llms.anthropic.chat.transformation import AnthropicConfig

        body = args.get('extra_body') or {}
        name = model.model_entity.name.removeprefix('anthropic/')
        floor, reason = 1, 'thinking budget'
        effort = body.get('reasoning_effort', args.get('reasoning_effort'))
        if effort is not None:
            if not isinstance(effort, str):
                raise errors.RequesterError('Unsupported reasoning effort for request budget', code='invalid_policy')
            mapped = AnthropicConfig.map_reasoning_effort(effort, name, 'anthropic') or {}
            floor, reason = mapped.get('budget_tokens', 0) + 1, 'reasoning effort'
        native = body.get('thinking', args.get('thinking'))
        if native is not None:
            if not isinstance(native, dict):
                raise errors.RequesterError(
                    'Unsupported thinking configuration for request budget', code='invalid_policy'
                )
            value = native.get('budget_tokens')
            if native.get('type') == 'adaptive':
                # LiteLLM maps adaptive to medium on a legacy model.
                value = (AnthropicConfig.map_reasoning_effort('medium', name, 'anthropic') or {}).get('budget_tokens')
            elif (native.get('type') != 'disabled' or 'budget_tokens' in native) and not request_budget.positive(value):
                raise errors.RequesterError('Unsupported thinking budget', code='invalid_policy')
            if request_budget.positive(value) and value + 1 > floor:
                floor, reason = value + 1, 'thinking budget'
        return floor, reason

    def _model_reasoning_floor(self, model):
        """Read policy using the exact same reasoning resolver used by dispatch."""
        scoped = copy.copy(model)
        scoped.reasoning_config_override = reasoning.resolve_reasoning_config(model)
        args = dict(model.model_entity.extra_args or {})
        generated = self._build_reasoning_args(scoped)
        if generated and reasoning.find_reasoning_arg_conflicts(args):
            return None
        body = {**(args.get('extra_body') or {}), **generated.get('extra_body', {})}
        args.update({k: v for k, v in generated.items() if k != 'extra_body'})
        if body:
            args['extra_body'] = body
        self._normalize_anthropic_budget_args(args)
        floor, _ = self._anthropic_output_floor(scoped, args)
        return floor

    def request_budget_hints(self, model):
        provider, _ = self._chat_route(model, {})
        hints = self._request_budget_cap_hints(model, provider)
        if not hints or provider != 'anthropic':
            return hints

        def floor_for(scoped):
            try:
                floor = self._model_reasoning_floor(scoped)
                if request_budget.positive(floor) and floor <= hints.get('max_output_tokens', floor):
                    return floor
            except Exception:
                # Existing but uncommon/unknown reasoning shapes keep their
                # original request semantics instead of guessing a safe reserve.
                return None

        floor = floor_for(model)
        if floor is not None:
            hints['min_output_tokens'] = floor
        # For request-local scoped models just check the active policy. A run's
        # resource snapshot additionally lists representable per-model overrides.
        if model.reasoning_config_override is not None:
            return hints
        floors = {}
        for level in reasoning.REASONING_LEVELS:
            try:
                scoped = reasoning.model_with_reasoning_level(model, level)
                floor = floor_for(scoped)
                if floor is not None:
                    floors[level] = floor
            except (ValueError, errors.RequesterError):
                continue
        hints['min_output_tokens_by_reasoning_level'] = floors
        return hints

    def _bound_completion_output(self, model, args, budget):
        # Compare the final call (including overrides) to the route negotiated
        # for this model, not to the preset's fallback provider.
        provider, model_name = self._chat_route(model, {})
        hints = self._request_budget_cap_hints(model, provider)
        body = args.get('extra_body') or {}
        if (
            not hints
            or self._unmeasured_budget_shape(args)
            or args.get('drop_params')
            or args['model'] != model_name
            or args.get('custom_llm_provider') not in (None, provider)
        ):
            raise errors.RequesterError('Cannot enforce budget with overridden request shape', code='invalid_policy')
        limit = min(
            budget.max_output_tokens,
            hints.get('max_output_tokens', budget.max_output_tokens),
            *request_budget.output_limits(model.model_entity.extra_args, args),
        )
        canonical = (
            'max_completion_tokens'
            if provider == 'openai' and ('max_completion_tokens' in args or 'max_completion_tokens' in body)
            else 'max_tokens'
        )
        for key in request_budget.OUTPUT_KEYS:
            args.pop(key, None)
        if any(key in body for key in request_budget.OUTPUT_KEYS):
            args['extra_body'] = {k: v for k, v in body.items() if k not in request_budget.OUTPUT_KEYS}
        args[canonical] = limit
        if provider == 'anthropic':
            self._normalize_anthropic_budget_args(args)
            floor, reason = self._anthropic_output_floor(model, args)
            if limit < floor:
                raise errors.RequesterError(f'Output limit cannot fit the {reason}', code='invalid_policy')
        return limit

    def get_reasoning_capabilities(self, model: requester.RuntimeLLMModel) -> dict[str, typing.Any]:
        model_name = model.model_entity.name
        abilities = model.model_entity.abilities or []
        detected = self._supports_reasoning(model_name)
        declared = 'reasoning' in abilities
        family = self._reasoning_family(model_name, model)
        known_levels = self._known_reasoning_levels(model_name, family)
        supported = detected or declared or known_levels is not None
        if not supported:
            return reasoning.default_reasoning_capabilities()

        normalized_name = model_name.lower()
        adaptive = False
        if family == 'openai':
            levels = self._openai_reasoning_levels(model_name)
        elif family == 'anthropic':
            adaptive, always_on = self._anthropic_thinking_profile(model_name)
            levels = ['provider_default']
            if adaptive and not always_on:
                levels.append('disabled')
            levels.extend(['low', 'medium', 'high'])
            if adaptive:
                levels.extend(['xhigh', 'max'])
        elif known_levels is not None:
            levels = known_levels
        elif family in {'deepseek', 'qwen', 'mimo', 'volcengine'}:
            levels = ['provider_default', 'disabled', 'enabled']
        elif family == 'doubao':
            levels = ['provider_default', 'disabled', 'low', 'medium', 'high']
        elif family in ('ollama', 'ollama_chat'):
            levels = ['provider_default']
            levels.append('disabled')
            if normalized_name.startswith('gpt-oss') or '/gpt-oss' in normalized_name:
                levels.extend(['low', 'medium', 'high'])
            else:
                levels.append('enabled')
        elif family in self._INFERRED_EFFORT_PROVIDERS:
            levels = ['provider_default', 'low', 'medium', 'high']
        else:
            levels = ['provider_default']

        capabilities = {
            'supported': True,
            'levels': list(dict.fromkeys(levels)),
            'source': 'litellm' if detected else ('provider' if known_levels is not None else 'manual'),
        }
        if family == 'qwen' and 'disabled' in capabilities['levels'] and 'enabled' not in capabilities['levels']:
            capabilities['legacy_levels'] = ['enabled']
        if self._uses_openrouter_protocol():
            capabilities['budget_tokens'] = {'min': 1, 'max': 32768}
        elif family == 'anthropic' and not adaptive:
            if normalized_name.rsplit('/', 1)[-1].startswith(
                ('claude-3-7-', 'claude-sonnet-4', 'claude-opus-4', 'claude-haiku-4')
            ):
                capabilities['budget_tokens'] = {'min': 1024, 'max': 32768}
        elif family == 'qwen' and self._supports_qwen_thinking_budget(model_name):
            capabilities['budget_tokens'] = {'min': 1, 'max': 32768}
        elif family == 'gemini' and 'gemini-2.5' in normalized_name:
            capabilities['budget_tokens'] = {
                'min': 128 if 'pro' in normalized_name else (512 if 'flash-lite' in normalized_name else 1),
                'max': 32768 if 'pro' in normalized_name else 24576,
            }
        return capabilities

    def _build_reasoning_args(self, model: requester.RuntimeLLMModel) -> dict[str, typing.Any]:
        level = self._reasoning_level(model)
        if level == 'provider_default':
            return {}

        config = reasoning.normalize_reasoning_config(self._reasoning_config_value(model))
        capabilities = self.get_reasoning_capabilities(model)
        try:
            reasoning.validate_reasoning_capabilities(config, capabilities, model.model_entity.name)
        except ValueError as exc:
            raise errors.RequesterError(str(exc), code='invalid_policy') from exc

        family = self._reasoning_family(model.model_entity.name, model)
        if family == 'minimax':
            return minimax.reasoning_parameters(level)
        budget = config.get('budget_tokens')
        if budget is not None:
            if self._uses_openrouter_protocol():
                return {'extra_body': {'reasoning': {'max_tokens': budget}}}
            if family == 'qwen':
                return {'extra_body': {'enable_thinking': True, 'thinking_budget': budget}}
            return {'thinking': {'type': 'enabled', 'budget_tokens': budget}}
        if family == 'deepseek' and self._get_custom_llm_provider() != 'deepseek':
            # OpenAI-compatible gateways bypass LiteLLM's native DeepSeek mapping.
            if level in {'enabled', 'disabled'}:
                return {'extra_body': {'thinking': {'type': level}}}
            return {'extra_body': {'thinking': {'type': 'enabled'}, 'reasoning_effort': level}}
        if family in {'deepseek', 'anthropic'} and level in {'enabled', 'disabled'}:
            return {'thinking': {'type': level}}
        if level == 'disabled':
            if family in {'kimi', 'mimo', 'doubao', 'volcengine'}:
                return {'extra_body': {'thinking': {'type': 'disabled'}}}
            if family == 'qwen':
                return {'extra_body': {'enable_thinking': False}}
            return {'reasoning_effort': 'none'}
        if level == 'enabled':
            if family in {'kimi', 'mimo', 'volcengine'}:
                return {'extra_body': {'thinking': {'type': 'enabled'}}}
            if family == 'qwen':
                return {'extra_body': {'enable_thinking': True}}
            return {'reasoning_effort': 'low'}
        if family == 'qwen' and level in self._QWEN_REASONING_BUDGETS:
            return {
                'extra_body': {
                    'enable_thinking': True,
                    'thinking_budget': self._QWEN_REASONING_BUDGETS[level],
                }
            }
        return {'reasoning_effort': level}

    @staticmethod
    def _reasoning_config_value(model: requester.RuntimeLLMModel) -> typing.Any:
        raw_config = getattr(model, 'reasoning_config_override', None)
        if raw_config is None:
            raw_config = getattr(model.model_entity, 'reasoning_config', None)
        if not isinstance(raw_config, dict):
            return None
        return raw_config

    def _reasoning_level(self, model: requester.RuntimeLLMModel) -> str:
        return reasoning.normalize_reasoning_config(self._reasoning_config_value(model))['level']

    def _infer_model_type(self, model_id: str, model_payload: dict[str, typing.Any] | None = None) -> str:
        if model_payload:
            explicit_type = (model_payload.get('type') or model_payload.get('task') or '').lower()
            if explicit_type in ('asr', 'audio_transcription', 'speech-to-text', 'stt'):
                return 'asr'
            if explicit_type in ('tts', 'text_to_speech', 'text-to-speech', 'speech-synthesis'):
                return 'tts'
            if explicit_type in ('embedding', 'text-embedding'):
                return 'embedding'
            if explicit_type in ('rerank', 'reranking'):
                return 'rerank'

        normalized_id = (model_id or '').lower()
        if any(kw in normalized_id for kw in self._RERANK_MODEL_HINTS):
            return 'rerank'
        if any(kw in normalized_id for kw in self._EMBEDDING_MODEL_HINTS):
            return 'embedding'
        if any(kw in normalized_id for kw in self._ASR_MODEL_HINTS):
            return 'asr'
        if any(kw in normalized_id for kw in self._TTS_MODEL_HINTS):
            return 'tts'
        return 'llm'

    @staticmethod
    def _opencode_scan_payload(item: dict[str, typing.Any]) -> dict[str, typing.Any] | None:
        """Map OpenCode Console model metadata to the generic scan fields."""
        kind = item.get('type')
        if kind not in ('chat', 'embedding'):
            # Decision (System One) models do not speak Chat Completions.
            return None
        if kind == 'embedding':
            return {**item, 'type': 'embedding'}
        capabilities = item.get('capabilities') if isinstance(item.get('capabilities'), dict) else {}
        modalities = item.get('modalities') if isinstance(item.get('modalities'), dict) else {}
        limit = item.get('limit') if isinstance(item.get('limit'), dict) else {}

        def supported(name):
            value = capabilities.get(name)
            return isinstance(value, dict) and value.get('supported') is True

        inputs = modalities.get('input') if isinstance(modalities.get('input'), list) else []
        return {
            **item,
            'type': 'llm',
            'supports_function_calling': supported('tools'),
            'supports_reasoning': supported('reasoning'),
            'supports_vision': any(isinstance(v, str) and v.startswith('image/') for v in inputs),
            'context_length': limit.get('context'),
        }

    def _enrich_scanned_model(
        self,
        model_id: str,
        model_payload: dict[str, typing.Any] | None = None,
    ) -> dict[str, typing.Any]:
        model_type = self._infer_model_type(model_id, model_payload)
        scanned_model: dict[str, typing.Any] = {
            'id': model_id,
            'name': model_id,
            'type': model_type,
        }

        if model_type == 'llm':
            abilities = []
            if (model_payload and model_payload.get('supports_function_calling') is True) or (
                self._supports_function_calling(model_id)
            ):
                abilities.append('func_call')
            supports_provider_reported_vision = bool(
                model_payload
                and (model_payload.get('supports_image_in') is True or model_payload.get('supports_vision') is True)
            )
            if supports_provider_reported_vision or self._supports_vision(model_id):
                abilities.append('vision')
            supports_provider_reported_reasoning = bool(
                model_payload and model_payload.get('supports_reasoning') is True
            )
            family = self._reasoning_family(model_id)
            supports_known_reasoning = self._known_reasoning_levels(model_id, family) is not None
            if supports_provider_reported_reasoning or supports_known_reasoning or self._supports_reasoning(model_id):
                abilities.append('reasoning')
            scanned_model['abilities'] = abilities

            context_length = self._context_length_from_scan_payload(model_payload)
            if context_length is None:
                context_length = self._safe_context_length(model_id)
            if context_length is not None:
                scanned_model['context_length'] = context_length

        return scanned_model

    def _convert_messages(
        self,
        messages: typing.List[provider_message.Message],
        reasoning_family: str = '',
        include_reasoning_context: bool = True,
        model_name: str | None = None,
        pdf_input_declared: bool = False,
    ) -> list[dict]:
        """Convert LangBot messages to LiteLLM/OpenAI format."""
        req_messages = []
        for m in messages:
            msg_dict = m.dict(exclude_none=True)
            provider_fields = msg_dict.get('provider_specific_fields')
            replay_fields = minimax.take_replay_fields(provider_fields) if isinstance(provider_fields, dict) else {}
            if isinstance(provider_fields, dict):
                # Stream completion metadata belongs to the response, never to
                # replayed chat messages. Keep provider signatures for LiteLLM.
                provider_fields.pop('finish_reason', None)
                if not provider_fields:
                    msg_dict.pop('provider_specific_fields', None)
            content = msg_dict.get('content')

            if msg_dict.get('role') == 'assistant' and reasoning_family:
                provider_fields = msg_dict.get('provider_specific_fields')
                if isinstance(provider_fields, dict):
                    cleaned_provider_fields = dict(provider_fields)
                    reasoning_content = cleaned_provider_fields.pop('reasoning_content', None)
                    thinking_blocks = cleaned_provider_fields.pop('thinking_blocks', None)

                    # ``content`` is also used for the user-facing rendering.
                    # Do not replay that rendered <think> wrapper alongside the
                    # structured provider reasoning on the next request.
                    if reasoning_content or thinking_blocks:
                        content = msg_dict.get('content')
                        if isinstance(content, str):
                            msg_dict['content'] = self._strip_think(content)

                    if include_reasoning_context:
                        if reasoning_family == 'anthropic' and thinking_blocks:
                            msg_dict['thinking_blocks'] = thinking_blocks
                        elif reasoning_family in {
                            'deepseek',
                            'kimi',
                            'qwen',
                            'doubao',
                            'mimo',
                            'volcengine',
                        } and isinstance(reasoning_content, str):
                            msg_dict['reasoning_content'] = reasoning_content

                    if cleaned_provider_fields:
                        msg_dict['provider_specific_fields'] = cleaned_provider_fields
                    else:
                        msg_dict.pop('provider_specific_fields', None)

            if msg_dict.get('role') == 'assistant' and reasoning_family == 'minimax':
                msg_dict.update(replay_fields)

            if isinstance(content, list):
                converted_parts = []
                for part in content:
                    if isinstance(part, dict) and part.get('type') == 'image_base64':
                        # History trimming (SessionManager) clears image_base64
                        # on past turns and exclude_none serialization drops
                        # the key entirely, so the replayed part may carry no
                        # payload. Prefer the base64 payload; fall back to an
                        # image_url that survived on the same element; drop
                        # hollow parts instead of raising KeyError (#2469).
                        image_b64 = part.get('image_base64')
                        fallback_url = None
                        if not image_b64:
                            raw_image_url = part.get('image_url')
                            if isinstance(raw_image_url, dict):
                                fallback_url = raw_image_url.get('url')
                        if image_b64 or fallback_url:
                            part['image_url'] = {
                                'url': image.normalize_image_data_url(image_b64) if image_b64 else fallback_url
                            }
                            part['type'] = 'image_url'
                            part.pop('image_base64', None)
                        else:
                            continue
                    # Explicit PDF input must succeed or fail visibly; keep other legacy file handling.
                    if isinstance(part, dict) and part.get('type') in ('file_base64', 'file_url'):
                        file_data = part.get('file_base64') or part.get('file_url')
                        if isinstance(file_data, str) and file_data.startswith('data:application/pdf;base64,'):
                            supported = pdf_input_declared or (
                                model_name is not None
                                and self._safe_litellm_bool_helper('supports_pdf_input', model_name)
                            )
                            if not supported:
                                raise errors.RequesterError(
                                    t(
                                        'The selected model does not support native PDF input; read the PDF as text instead.'
                                    ),
                                    code='unsupported_pdf_input',
                                )
                            converted_parts.append(
                                {
                                    'type': 'file',
                                    'file': {
                                        'file_data': file_data,
                                        'filename': part.get('file_name') or 'document.pdf',
                                    },
                                }
                            )
                        continue
                    converted_parts.append(part)
                msg_dict['content'] = converted_parts

            req_messages.append(msg_dict)

        return req_messages

    @staticmethod
    def _adapt_messages_for_provider(messages: list[dict], chat_provider: str | None) -> None:
        """Adapt serialized request messages in place for the chat transport."""
        if chat_provider == 'groq':
            # Groq rejects LiteLLM's metadata envelope on messages and tool calls.
            for message in messages:
                message.pop('provider_specific_fields', None)
                for tool_call in message.get('tool_calls') or []:
                    tool_call.pop('provider_specific_fields', None)
                    tool_call.get('function', {}).pop('provider_specific_fields', None)

    _THINK_PATTERNS: tuple[str, ...] = (
        r'^\s*(?:(?!<think>).)*?</think>\s*',
        r'^\s*(?:(?!CRETIRE_REASONING_BEGINk).)*?CRETIRE_REASONING_ENDk\s*',
        r'<think>.*?</think>',
        r'CRETIRE_REASONING_BEGINk.*?CRETIRE_REASONING_ENDk',
    )

    @classmethod
    def _strip_think(cls, content: str) -> str:
        """Strip chain-of-thought blocks from ``content``."""
        if not content:
            return content

        import re

        for pattern in cls._THINK_PATTERNS:
            content = re.sub(pattern, '', content, flags=re.DOTALL)
        return content.strip()

    def _process_thinking_content(self, content: str, reasoning_content: str | None, remove_think: bool) -> str:
        """Process thinking/reasoning content.

        Args:
            content: The main content from response
            reasoning_content: Separate reasoning content from model
            remove_think: If True, remove thinking markers; if False, preserve them

        Returns:
            Processed content string
        """
        if remove_think and content:
            content = self._strip_think(content)

        if reasoning_content and not remove_think:
            content = f'<think>\n{reasoning_content}\n</think>\n{content or ""}'.strip()

        return content or ''

    @staticmethod
    def _thinking_blocks_text(thinking_blocks: typing.Any) -> str:
        if not isinstance(thinking_blocks, list):
            return ''
        parts = []
        for block in thinking_blocks:
            if isinstance(block, dict):
                text = block.get('thinking')
            else:
                text = getattr(block, 'thinking', None)
            if isinstance(text, str) and text:
                parts.append(text)
        return ''.join(parts)

    @classmethod
    def _merge_thinking_blocks(
        cls,
        current: list[dict[str, typing.Any]],
        incoming: typing.Any,
    ) -> list[dict[str, typing.Any]]:
        """Merge Anthropic thinking block fragments emitted by a stream."""
        if not isinstance(incoming, list):
            return current
        merged = [dict(block) for block in current]
        for raw_block in incoming:
            block = cls._as_dict(raw_block)
            if not block:
                continue
            block_type = block.get('type')
            if block_type == 'redacted_thinking':
                merged.append(block)
                continue

            text = block.get('thinking') if isinstance(block.get('thinking'), str) else ''
            signature = block.get('signature')
            if merged and merged[-1].get('type') == 'thinking' and not merged[-1].get('signature'):
                merged[-1]['thinking'] = f'{merged[-1].get("thinking", "")}{text}'
                if signature:
                    merged[-1]['signature'] = signature
            elif merged and signature and merged[-1].get('signature') == signature:
                if text and text != merged[-1].get('thinking', ''):
                    merged[-1]['thinking'] = f'{merged[-1].get("thinking", "")}{text}'
            else:
                merged.append(block)
        return merged

    @staticmethod
    def _normalize_usage(usage: typing.Any) -> dict:
        """Normalize a LiteLLM/OpenAI usage object into a plain token dict.

        Handles several real-world shapes returned by different upstreams:
        - object with ``prompt_tokens`` / ``completion_tokens`` / ``total_tokens`` attrs
        - dict with the same keys
        - missing ``total_tokens`` (derived from prompt + completion)
        - ``None`` / partially-populated usage (defaults to 0)
        - provider-specific token details, including cache token counters
        """

        def _plain_value(value: typing.Any) -> typing.Any:
            if value is None:
                return None
            if isinstance(value, dict):
                return {k: _plain_value(v) for k, v in value.items() if v is not None}
            if isinstance(value, (list, tuple)):
                return [_plain_value(v) for v in value]

            model_dump = getattr(value, 'model_dump', None)
            if callable(model_dump):
                try:
                    dumped = model_dump()
                    if isinstance(dumped, dict):
                        return _plain_value(dumped)
                except Exception:
                    pass

            return value

        def _usage_dict(value: typing.Any) -> dict[str, typing.Any]:
            if value is None:
                return {}
            plain = _plain_value(value)
            if isinstance(plain, dict):
                return plain

            def _is_mock_attr(attr: typing.Any) -> bool:
                return type(attr).__module__.startswith('unittest.mock')

            data: dict[str, typing.Any] = {}
            for key in (
                'prompt_tokens',
                'completion_tokens',
                'total_tokens',
                'prompt_tokens_details',
                'completion_tokens_details',
                'cache_creation_input_tokens',
                'cache_read_input_tokens',
                'input_token_details',
                'output_token_details',
            ):
                attr_value = getattr(value, key, None)
                if attr_value is not None and not _is_mock_attr(attr_value):
                    data[key] = _plain_value(attr_value)
            return data

        def _to_int(value: typing.Any) -> int:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0

        normalized = _usage_dict(usage)

        prompt_tokens = _to_int(normalized.get('prompt_tokens'))
        completion_tokens = _to_int(normalized.get('completion_tokens'))
        total_tokens = _to_int(normalized.get('total_tokens'))

        # Some providers omit total_tokens in streaming usage; derive it.
        if not total_tokens:
            total_tokens = prompt_tokens + completion_tokens

        normalized['prompt_tokens'] = prompt_tokens
        normalized['completion_tokens'] = completion_tokens
        normalized['total_tokens'] = total_tokens
        return normalized

    def _extract_usage(self, response) -> dict | None:
        """Extract usage info from a non-streaming LiteLLM response."""
        usage = getattr(response, 'usage', None)
        if usage is None:
            return None
        return self._normalize_usage(usage)

    @staticmethod
    def _as_dict(value: typing.Any) -> dict:
        if value is None:
            return {}
        if isinstance(value, dict):
            return value
        if hasattr(value, 'model_dump'):
            return value.model_dump()
        return {}

    def _normalize_stream_tool_calls(
        self,
        raw_tool_calls: typing.Any,
        calls: _StreamToolCalls,
        *,
        final: bool = False,
    ) -> list[dict] | None:
        """Fill OpenAI-style streaming tool-call deltas so MessageChunk can validate them.

        Also preserves provider_specific_fields (e.g., Gemini thought_signature) for
        round-tripping to the next request.
        """
        if not raw_tool_calls and not final:
            return None

        for fallback_index, raw_tool_call in enumerate(raw_tool_calls or []):
            tool_call = self._as_dict(raw_tool_call)
            index = tool_call.get('index')
            if not isinstance(index, int):
                index = fallback_index

            function = self._as_dict(tool_call.get('function'))
            call = calls.resolve(index, tool_call.get('id') or '', function.get('name') or '')
            if tool_call.get('type'):
                call.type = tool_call['type']
            # Function-level fields take precedence, including on buffered deltas.
            call.fields.update(tool_call.get('provider_specific_fields') or {})
            call.fields.update(function.get('provider_specific_fields') or {})

            if not call.name:
                continue
            if not call.arguments:
                calls.pending.append(call)
            arguments = function.get('arguments')
            call.arguments.append('' if arguments is None else str(arguments))

        return calls.drain(final)

    def _build_common_args(self, args: dict, include_retry_params: bool = True) -> dict:
        """Apply common requester config to args dict."""
        if self.requester_cfg.get('base_url'):
            args['api_base'] = self.requester_cfg['base_url']
            if self._get_custom_llm_provider() == 'gemini':
                args['api_base'] = self._gemini_native_api_base(args['api_base'])
        if self.requester_cfg.get('timeout'):
            args['timeout'] = self.requester_cfg['timeout']
        if include_retry_params:
            if self.requester_cfg.get('drop_params'):
                args['drop_params'] = self.requester_cfg['drop_params']
            if self.requester_cfg.get('num_retries') is not None:
                args['num_retries'] = self.requester_cfg['num_retries']
            if self.requester_cfg.get('api_version'):
                args['api_version'] = self.requester_cfg['api_version']
        return args

    @staticmethod
    def _gemini_native_api_base(base_url: str) -> str:
        """Map a Google AI Studio base URL to the native API root LiteLLM expects.

        The Gemini preset defaults to the OpenAI-compatible root
        (``.../v1beta/openai``), which model scanning uses. LiteLLM's native
        Gemini route appends ``/models/{model}:generateContent`` to the base,
        so the ``/openai`` suffix must be dropped and a bare host needs the
        API version, otherwise every call returns 404.
        """
        base = base_url.rstrip('/')
        if base.endswith('/openai'):
            base = base[: -len('/openai')]
        parts = urlsplit(base)
        if parts.scheme and parts.netloc and parts.path in ('', '/'):
            base = f'{base}/v1beta'
        return base

    @staticmethod
    def _gemini_openai_models_base(base_url: str) -> str:
        """Return the OpenAI-compatible root used to list Gemini models."""
        base = LiteLLMRequester._gemini_native_api_base(base_url)
        return f'{base}/openai'

    _QUOTA_ERROR_CODES = frozenset(
        {
            'insufficient_quota',
            'quota_exceeded',
            'billing_hard_limit_reached',
            # New API / One API (LangBot Models gateway)
            'insufficient_user_quota',
            'pre_consume_token_quota_failed',
            'token_quota_exhausted',
            # Other OpenAI-compatible gateways
            'insufficient_balance',
            'insufficient_credits',
            'payment_required',
        }
    )
    _QUOTA_MESSAGE_PATTERN = re.compile(
        r'额度不足|余额不足|额度已用尽|额度用尽|欠费|'
        r'insufficient[ _-]?(?:user[ _-]?)?(?:balance|quota|credits?|funds)|'
        r'quota (?:is )?(?:not enough|exceeded|exhausted)|'
        r'credit balance is too low|exceeded your current quota|out of credits',
        re.IGNORECASE,
    )
    _CONTENT_POLICY_ERROR_CODES = frozenset(
        {
            'content_policy_violation',
            'content_filter',
            'content_policy',
            'sensitive_words_detected',
            'data_inspection_failed',
        }
    )
    _CONTENT_POLICY_MESSAGE_PATTERN = re.compile(
        r'flagged by the content audit|content[ _-]?(?:policy|filter|audit|moderation)|'
        r'内容审核|敏感词|违规内容|data[ _-]?inspection[ _-]?failed',
        re.IGNORECASE,
    )
    _SAFE_ERROR_CODE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')

    @staticmethod
    def _upstream_error_details(e: Exception) -> tuple[str | None, str]:
        """Return the upstream machine code and diagnostic text of a provider error.

        LiteLLM does not always keep the response body, so the exception chain
        and the rendered message are inspected as well. The text is only used
        for classification and is never shown to users.
        """

        code: str | None = None
        texts: list[str] = []
        seen: set[int] = set()
        current: BaseException | None = e
        while current is not None and id(current) not in seen and len(seen) < 5:
            seen.add(id(current))
            body = getattr(current, 'body', None)
            if not isinstance(body, dict):
                body = LiteLLMRequester._response_json(getattr(current, 'response', None))
            if isinstance(body, dict):
                upstream = body.get('error', body)
                if isinstance(upstream, dict):
                    if code is None and isinstance(upstream.get('code'), str) and upstream['code']:
                        code = upstream['code']
                    if code is None and (
                        upstream.get('type') in LiteLLMRequester._QUOTA_ERROR_CODES
                        or upstream.get('type') in LiteLLMRequester._CONTENT_POLICY_ERROR_CODES
                    ):
                        code = upstream['type']
                    if isinstance(upstream.get('message'), str):
                        texts.append(upstream['message'])
            attr_code = getattr(current, 'code', None)
            if code is None and isinstance(attr_code, str) and attr_code:
                code = attr_code
            message = getattr(current, 'message', None)
            texts.append(message if isinstance(message, str) else str(current))
            current = current.__cause__ or current.__context__
        return code, ' '.join(texts)

    @staticmethod
    def _response_json(response) -> dict | None:
        if not isinstance(response, httpx.Response):
            return None
        try:
            payload = json.loads(response.content[:65536] or b'null')
        except (httpx.ResponseNotRead, httpx.StreamError, ValueError, TypeError):
            return None
        return payload if isinstance(payload, dict) else None

    @classmethod
    def _is_quota_error(cls, status: int | None, code: str | None, text: str) -> bool:
        if code and code.lower() in cls._QUOTA_ERROR_CODES:
            return True
        if status == 402:
            return True
        return bool(cls._QUOTA_MESSAGE_PATTERN.search(text or ''))

    @classmethod
    def _is_content_policy_error(cls, e: Exception, status: int | None, code: str | None, text: str) -> bool:
        if isinstance(e, getattr(litellm, 'ContentPolicyViolationError', ())):
            return True
        if code and code.lower() in cls._CONTENT_POLICY_ERROR_CODES:
            return True
        # Free-text matches only count for client errors, never for outages.
        return status in (400, 403, 422) and bool(cls._CONTENT_POLICY_MESSAGE_PATTERN.search(text or ''))

    @staticmethod
    def _is_stream_eof_without_finish(e: Exception) -> bool:
        """True when LiteLLM gave up only because no finish_reason arrived.

        Newer LiteLLM raises ``MidStreamFallbackError`` when a stream closes
        after content without a finish_reason. Those bytes are already
        delivered, so a caller that does not need the marker has a complete
        answer and must not see it as a failed request.
        """
        cls = getattr(litellm_exceptions, 'MidStreamFallbackError', None)
        if cls is None or not isinstance(e, cls) or e.is_pre_first_chunk:
            return False
        # LiteLLM synthesizes this error while handling iterator exhaustion.
        # It also wraps transport failures, but those are not raised from
        # iterator exhaustion and must not finalize a partial answer.
        return isinstance(e.__context__, (StopAsyncIteration, StopIteration)) and str(e.original_exception).endswith(
            'Stream ended before a finish_reason was received'
        )

    def _handle_litellm_error(self, e: Exception) -> None:
        """Convert LiteLLM exceptions to RequesterError. Never returns, always raises."""
        if isinstance(e, errors.RequesterError):
            raise e
        metadata = error_metadata(e)
        status = metadata['status_code']
        upstream_code, upstream_text = self._upstream_error_details(e)
        if self._is_quota_error(status, upstream_code, upstream_text):
            raise errors.RequesterError(
                t('Insufficient balance or quota for this model. Please top up and try again.'),
                code='quota_exceeded',
                retryable=False,
                **metadata,
            ) from e
        if self._is_content_policy_error(e, status, upstream_code, upstream_text):
            raise errors.RequesterError(
                t(
                    "The model provider's content review blocked this input. "
                    'Rephrase it and try again, or start a new conversation with /new.'
                ),
                code='content_policy',
                retryable=False,
                **metadata,
            ) from e
        mappings = (
            (litellm.ContextWindowExceededError, 'context_length', t('Context length exceeded'), False),
            (litellm.AuthenticationError, 'authentication', t('Invalid API key'), False),
            (getattr(litellm, 'PermissionDeniedError', ()), 'permission_denied', t('Permission denied'), False),
            (litellm.NotFoundError, 'not_found', t('Invalid model or endpoint'), False),
            (litellm.RateLimitError, 'rate_limit', t('Rate limit exceeded or insufficient balance'), True),
            (litellm.Timeout, 'timeout', t('Request timed out'), True),
            (litellm.APIConnectionError, 'connection', t('Connection failed'), True),
            (litellm.BadRequestError, 'bad_request', t('Invalid request parameters'), False),
            (getattr(litellm, 'InternalServerError', ()), 'internal_error', t('Internal server error'), True),
            (getattr(litellm, 'BadGatewayError', ()), 'bad_gateway', t('Internal server error'), True),
            (getattr(litellm, 'ServiceUnavailableError', ()), 'service_unavailable', t('Internal server error'), True),
        )
        for exception_type, code, message, retryable in mappings:
            if isinstance(e, exception_type):
                raise errors.RequesterError(message, code=code, retryable=retryable, **metadata) from e
        code = 'upstream_error'
        if status in (500, 502, 503):
            message = t('Internal server error')
            code = 'internal_error'
        elif status == 504:
            message = t('Request timed out')
            code = 'timeout'
        elif status == 401:
            message = t('Invalid API key')
            code = 'authentication'
        elif status == 403:
            message = t('Permission denied')
            code = 'permission_denied'
        elif status == 404:
            message = t('Invalid model or endpoint')
            code = 'not_found'
        elif status == 429:
            message = t('Rate limit exceeded or insufficient balance')
            code = 'rate_limit'
        elif status == 400:
            message = t('Invalid request parameters')
            code = 'bad_request'
        elif status is not None:
            message = f'{t("API error")} (HTTP {status})'
        elif isinstance(e, (litellm.APIError, getattr(litellm, 'OpenAIError', ()))):
            message = t('API error')
        else:
            message = t('Unknown error')
        if code == 'upstream_error' and upstream_code and self._SAFE_ERROR_CODE.match(upstream_code):
            # Machine-readable upstream codes are stable English identifiers and
            # make otherwise generic failures diagnosable without leaking bodies.
            message = f'{message} [{upstream_code}]'

        raise errors.RequesterError(
            message,
            code=code,
            retryable=status in (408, 409, 429, 500, 502, 503, 504),
            **metadata,
        ) from e

    def _apply_transport(self, args, model, extra_args):
        state = current_call.get()
        policy = (
            state.policy
            if state
            else RequestPolicy.resolve(self.requester_cfg, model.model_entity.extra_args, extra_args)
        )
        args.pop('request_policy', None)
        if state:
            # The Host owns retries; do not multiply attempts in nested SDKs.
            args['num_retries'] = 0
            args['max_retries'] = 0
            args['timeout'] = httpx.Timeout(
                connect=policy.connect_timeout,
                read=policy.read_timeout,
                write=policy.write_timeout,
                pool=policy.pool_timeout,
            )
            state.mark('request_prepared_ms')
        base = args.get('api_base', '')
        is_openrouter = urlsplit(base).hostname == 'openrouter.ai' or (
            not base and self._get_custom_llm_provider() == 'openrouter'
        )
        headers = dict(args.get('extra_headers') or {})
        existing = {key.lower() for key in headers}
        if policy.attribution and is_openrouter:
            if 'http-referer' not in existing:
                headers['HTTP-Referer'] = 'https://langbot.app'
            if not {'x-title', 'x-openrouter-title'} & existing:
                headers['X-OpenRouter-Title'] = 'LangBot'
        conversation_header = policy.conversation_header or ('x-session-id' if is_openrouter else None)
        if state and state.conversation_id and conversation_header and conversation_header not in existing:
            headers[conversation_header] = state.conversation_id
        if urlsplit(base).hostname == 'opencode.ai':
            # OpenCode Go rejects chat requests without a stable session id and
            # asks clients to identify themselves instead of a generic SDK UA.
            if 'x-opencode-session' not in existing:
                session = state.conversation_id if state else None
                if not session:
                    # No conversation (e.g. the workspace assistant): keep one id across retries.
                    fallback = 'lb-' + secrets.token_hex(16)
                    session = state.prepared.setdefault('opencode_session', fallback) if state else fallback
                headers['x-opencode-session'] = session
            if 'user-agent' not in existing:
                headers['User-Agent'] = 'LangBot/' + langbot.__version__
        if headers:
            args['extra_headers'] = headers

    async def _completion(self, args):
        state = current_call.get()
        if state:
            state.mark('request_started_ms')
            result = await state.wait(
                lambda: acompletion(**args),
                'first_event' if args.get('stream') else 'response',
                state.policy.first_event_timeout if args.get('stream') else state.policy.total_timeout,
            )
            state.mark('response_open_ms')
            return result
        return await acompletion(**args)

    async def _raw_chunks(self, response):
        state = current_call.get()
        iterator = response.__aiter__()
        while True:
            try:
                if state:
                    chunk = await state.wait(
                        lambda: anext(iterator),
                        'stream_idle' if state.raw_started else 'first_event',
                        state.policy.stream_idle_timeout if state.raw_started else state.policy.first_event_timeout,
                    )
                    state.raw_started = True
                    state.mark('first_event_ms')
                else:
                    chunk = await anext(iterator)
            except StopAsyncIteration:
                return
            yield chunk

    async def _build_completion_args(
        self,
        model: requester.RuntimeLLMModel,
        messages: typing.List[provider_message.Message],
        funcs: typing.List[resource_tool.LLMTool] = None,
        extra_args: dict[str, typing.Any] = {},
        stream: bool = False,
    ) -> dict:
        """Build common completion arguments for invoke_llm and invoke_llm_stream."""
        preparation_start = time.perf_counter()
        state = current_call.get()
        cache_preparation = state is not None and state.policy.retries > 0
        scoped_model = copy.copy(model)
        try:
            scoped_model.reasoning_config_override = reasoning.resolve_reasoning_config(model, extra_args)
        except ValueError as exc:
            raise errors.RequesterError(str(exc), code='invalid_policy') from exc
        model = scoped_model
        reasoning_family = self._reasoning_family(model.model_entity.name, model)
        reasoning_level = self._reasoning_level(model)
        pdf_input_declared = 'pdf_input' in (model.model_entity.abilities or [])
        message_key = (
            'messages',
            id(messages),
            reasoning_family,
            reasoning_level != 'disabled',
            model.model_entity.name,
            pdf_input_declared,
        )
        if cache_preparation and message_key in state.prepared:
            req_messages = copy.deepcopy(state.prepared[message_key])
            state.metrics['preparation_cache_hits'] = state.metrics.get('preparation_cache_hits', 0) + 1
        else:
            req_messages = self._convert_messages(
                messages,
                reasoning_family=reasoning_family,
                include_reasoning_context=reasoning_level != 'disabled',
                model_name=model.model_entity.name,
                pdf_input_declared=pdf_input_declared,
            )
            if cache_preparation:
                state.prepared[message_key] = copy.deepcopy(req_messages)
        chat_provider, model_name = self._chat_route(model, extra_args)
        self._adapt_messages_for_provider(req_messages, chat_provider)
        api_key = model.provider.token_mgr.get_token()

        args = {
            'model': model_name,
            'messages': req_messages,
            'api_key': api_key,
        }
        if stream:
            args['stream'] = True
            args['stream_options'] = {'include_usage': True}
        self._build_common_args(args)

        if chat_provider == 'openrouter' or chat_provider != self._get_custom_llm_provider():
            args['custom_llm_provider'] = chat_provider

        # Apply model-level extra_args first, then call-level extra_args
        if model.model_entity.extra_args:
            args.update(model.model_entity.extra_args)
        args.update(extra_args)
        args.pop('reasoning_config', None)

        reasoning_args = self._build_reasoning_args(model)
        if reasoning_args:
            conflicts = reasoning.find_reasoning_arg_conflicts(model.model_entity.extra_args)
            conflicts.extend(reasoning.find_reasoning_arg_conflicts(extra_args))
            if conflicts:
                raise errors.RequesterError(
                    'reasoning_config conflicts with advanced parameters: ' + ', '.join(dict.fromkeys(conflicts))
                )
            reasoning_extra_body = reasoning_args.get('extra_body')
            if isinstance(reasoning_extra_body, dict):
                existing_extra_body = args.get('extra_body') or {}
                if not isinstance(existing_extra_body, dict):
                    raise errors.RequesterError('extra_body must be an object')
                args.update({key: value for key, value in reasoning_args.items() if key != 'extra_body'})
                args['extra_body'] = {**existing_extra_body, **reasoning_extra_body}
            else:
                args.update(reasoning_args)
            if 'reasoning_effort' in reasoning_args and self._get_custom_llm_provider() == 'openai':
                allowed_openai_params = args.get('allowed_openai_params') or []
                if not isinstance(allowed_openai_params, (list, tuple, set)):
                    raise errors.RequesterError('allowed_openai_params must be an array')
                args['allowed_openai_params'] = list(dict.fromkeys([*allowed_openai_params, 'reasoning_effort']))

        bounded = state.request_budget if state else None
        if bounded is not None:
            if args['messages'] is not req_messages:
                raise errors.RequesterError('Cannot enforce budget with substituted messages', code='invalid_policy')
            output_cap = self._bound_completion_output(model, args, bounded)
        args.pop(request_budget.MARKER, None)
        budget = model.reasoning_config_override.get('budget_tokens')
        if budget is not None and reasoning_family == 'anthropic' and not self._uses_openrouter_protocol():
            output_limit = args.get('max_completion_tokens', args.get('max_tokens'))
            if type(output_limit) is not int or output_limit <= budget:
                raise errors.RequesterError(
                    'Anthropic budget_tokens requires explicit max_tokens greater than the budget',
                    code='invalid_policy',
                )

        if funcs:
            tool_key = ('tools', id(funcs))
            if cache_preparation and tool_key in state.prepared:
                tools = copy.deepcopy(state.prepared[tool_key])
            else:
                tools = copy.deepcopy(await self.ap.tool_mgr.generate_tools_for_openai(funcs))
                if cache_preparation:
                    state.prepared[tool_key] = copy.deepcopy(tools)
            if tools:
                args['tools'] = tools
                args.setdefault('tool_choice', 'auto')
                # LangBot owns tool discovery and execution. LiteLLM 1.92+
                # otherwise probes its optional MCP gateway for every tool call
                # and imports proxy-only dependencies such as FastAPI.
                args['_skip_mcp_handler'] = True

        cache_family = reasoning_family
        if cache_family == 'openrouter':
            cache_family = self._infer_reasoning_family_from_model_name(model.model_entity.name) or cache_family
        apply_prompt_caching(args, state, provider=self._get_custom_llm_provider(), family=cache_family)
        self._apply_transport(args, model, extra_args)
        if bounded is not None:
            counted = await self._count_prepared(
                {k: args[k] for k in ('model', 'messages', 'tools', 'tool_choice') if k in args}
            )
            if counted == 0 and (args.get('messages') or args.get('tools')):
                raise errors.RequesterError('No count available for nonempty prepared input', code='invalid_policy')
            if not bounded.fits(counted, output_cap):
                raise errors.RequesterError(
                    f'Prepared input ({counted}) and output limit ({output_cap}): tokens exceed the context window ({bounded.window_tokens})',
                    code='context_length_exceeded',
                )
        if state:
            state.metrics['preparation_ms'] = round(
                state.metrics.get('preparation_ms', 0) + (time.perf_counter() - preparation_start) * 1000, 3
            )
        return args

    async def count_tokens(
        self,
        model: requester.RuntimeLLMModel,
        messages: typing.List[provider_message.Message],
        funcs: typing.List[resource_tool.LLMTool] = None,
        extra_args: dict[str, typing.Any] = {},
    ) -> int:
        """Count input tokens with LiteLLM's model-aware tokenizer."""
        # Counting only needs the input representation, not generation policy,
        # credentials, or transport parameters.
        count_started = time.perf_counter()
        conversion_started = count_started
        reasoning_config = reasoning.resolve_reasoning_config(model, extra_args)
        req_messages = self._convert_messages(
            messages,
            reasoning_family=self._reasoning_family(model.model_entity.name, model),
            include_reasoning_context=reasoning_config['level'] != 'disabled',
            model_name=model.model_entity.name,
            pdf_input_declared='pdf_input' in (model.model_entity.abilities or []),
        )
        chat_provider, model_name = self._chat_route(model, extra_args)
        self._adapt_messages_for_provider(req_messages, chat_provider)
        conversion_ms = (time.perf_counter() - conversion_started) * 1000
        count_args: dict[str, typing.Any] = {
            'model': model_name,
            'messages': req_messages,
        }
        for args in (model.model_entity.extra_args, extra_args):
            if args:
                for key in ('model', 'messages', 'tools', 'tool_choice'):
                    if key in args:
                        count_args[key] = args[key]
        tools_started = time.perf_counter()
        if funcs:
            tools = await self.ap.tool_mgr.generate_tools_for_openai(funcs)
            if tools:
                count_args['tools'] = tools
                count_args.setdefault('tool_choice', 'auto')
        tools_ms = (time.perf_counter() - tools_started) * 1000

        return await self._count_prepared(count_args, count_started, conversion_ms, tools_ms)

    async def _count_prepared(self, count_args, count_started=None, conversion_ms=0.0, tools_ms=0.0):
        """Use the same bounded off-loop tokenizer for planning and final dispatch."""
        count_started = count_started if count_started is not None else time.perf_counter()
        logger = getattr(self.ap, 'logger', None)
        req_messages = count_args['messages']
        # Concurrent counts are normal (one per conversation). Only a count
        # that outlived its caller blocks new ones: its thread cannot be
        # stopped, and repeated stalled downloads would fill the executor.
        if self._stalled_count_task is not None and not self._stalled_count_task.done():
            if logger is not None:
                logger.warning(
                    'count_tokens_timing outcome=stalled model=%s messages=%d tools=%d '
                    'conversion_ms=%.3f tools_ms=%.3f total_ms=%.3f',
                    count_args['model'],
                    len(req_messages),
                    len(count_args.get('tools', [])),
                    conversion_ms,
                    tools_ms,
                    (time.perf_counter() - count_started) * 1000,
                )
            raise errors.RequesterError('Token counter is still busy loading tokenizer resources')
        counter_timing: dict[str, float] = {}

        def run_token_counter() -> tuple[int, float]:
            tokenizer_started = time.perf_counter()
            counter_timing['queue_ms'] = (tokenizer_started - counter_started) * 1000
            tokens = litellm.token_counter(**count_args)
            return tokens, (time.perf_counter() - tokenizer_started) * 1000

        counter_started = time.perf_counter()
        task = asyncio.create_task(asyncio.to_thread(run_token_counter))
        task.add_done_callback(lambda completed: None if completed.cancelled() else completed.exception())
        try:
            tokens, tokenizer_ms = await asyncio.wait_for(asyncio.shield(task), timeout=self.TOKEN_COUNT_TIMEOUT)
        except TimeoutError as exc:
            self._stalled_count_task = task
            counter_ms = (time.perf_counter() - counter_started) * 1000
            if logger is not None:
                logger.warning(
                    'count_tokens_timing outcome=timeout model=%s messages=%d tools=%d '
                    'conversion_ms=%.3f tools_ms=%.3f counter_ms=%.3f queue_ms=%s tokenizer_ms=%s '
                    'total_ms=%.3f task_done=%s',
                    count_args['model'],
                    len(req_messages),
                    len(count_args.get('tools', [])),
                    conversion_ms,
                    tools_ms,
                    counter_ms,
                    counter_timing.get('queue_ms'),
                    None,
                    (time.perf_counter() - count_started) * 1000,
                    task.done(),
                )
            raise errors.RequesterError('Token counting exceeded its time limit') from exc
        except asyncio.CancelledError:
            if not task.done():
                self._stalled_count_task = task
            raise
        except Exception as e:
            self._handle_litellm_error(e)

        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise errors.RequesterError(f'token counter returned invalid value: {tokens!r}')
        counter_ms = (time.perf_counter() - counter_started) * 1000
        if logger is not None:
            logger.info(
                'count_tokens_timing outcome=ok model=%s messages=%d tools=%d '
                'conversion_ms=%.3f tools_ms=%.3f counter_ms=%.3f queue_ms=%.3f tokenizer_ms=%.3f total_ms=%.3f',
                count_args['model'],
                len(req_messages),
                len(count_args.get('tools', [])),
                conversion_ms,
                tools_ms,
                counter_ms,
                counter_timing.get('queue_ms', 0),
                tokenizer_ms,
                (time.perf_counter() - count_started) * 1000,
            )
        return tokens

    async def invoke_llm(
        self,
        query: pipeline_query.Query,
        model: requester.RuntimeLLMModel,
        messages: typing.List[provider_message.Message],
        funcs: typing.List[resource_tool.LLMTool] = None,
        extra_args: dict[str, typing.Any] = {},
        remove_think: bool = False,
    ) -> tuple[provider_message.Message, dict]:
        """Invoke LLM and return message with usage info."""
        args = await self._build_completion_args(model, messages, funcs, extra_args, stream=False)

        async with self._client_args(args) as args:
            try:
                response = await self._completion(args)

                message_data = response.choices[0].message.model_dump()
                if 'role' not in message_data or message_data['role'] is None:
                    message_data['role'] = 'assistant'

                content = message_data.get('content', '')
                reasoning_content = message_data.get('reasoning_content', None)
                thinking_blocks = message_data.get('thinking_blocks')
                if self._reasoning_family(model.model_entity.name, model) == 'minimax':
                    message_data['provider_specific_fields'] = minimax.capture_content(message_data)
                # Match the stream path so runners can reject a truncated tool batch.
                truncated_tools = (
                    message_data.get('tool_calls') and getattr(response.choices[0], 'finish_reason', None) == 'length'
                )
                if reasoning_content or thinking_blocks or truncated_tools:
                    provider_fields = dict(message_data.get('provider_specific_fields') or {})
                    if truncated_tools:
                        provider_fields['finish_reason'] = 'length'
                    if reasoning_content:
                        provider_fields['reasoning_content'] = reasoning_content
                    if thinking_blocks:
                        provider_fields['thinking_blocks'] = thinking_blocks
                    message_data['provider_specific_fields'] = provider_fields
                display_reasoning = reasoning_content or self._thinking_blocks_text(thinking_blocks) or None
                message_data['content'] = self._process_thinking_content(content, display_reasoning, remove_think)

                if 'reasoning_content' in message_data:
                    del message_data['reasoning_content']
                if 'thinking_blocks' in message_data:
                    del message_data['thinking_blocks']

                message = provider_message.Message(**message_data)
                usage_info = self._extract_usage(response)
                if current_call.get():
                    current_call.get().usage = usage_info

                return message, usage_info

            except Exception as e:
                self._handle_litellm_error(e)

    async def invoke_llm_stream(
        self,
        query: pipeline_query.Query,
        model: requester.RuntimeLLMModel,
        messages: typing.List[provider_message.Message],
        funcs: typing.List[resource_tool.LLMTool] = None,
        extra_args: dict[str, typing.Any] = {},
        remove_think: bool = False,
    ) -> provider_message.MessageChunk:
        """Invoke LLM streaming and yield chunks."""
        args = await self._build_completion_args(model, messages, funcs, extra_args, stream=True)

        chunk_idx = 0
        role = 'assistant'
        tool_call_state = _StreamToolCalls()
        think_state = _ThinkStripState() if remove_think else None
        reasoning_started = False
        reasoning_closed = False
        thinking_blocks_state: list[dict[str, typing.Any]] = []
        keep_minimax_content = self._reasoning_family(model.model_entity.name, model) == 'minimax'
        raw_content_parts: list[str] = []
        response = None

        async def _finish():
            """Emit the chunks that close a stream, in the order callers expect."""
            # EOF without a finish reason must not turn a partial batch into a success.
            pending = tool_call_state.drain(final=True)
            if pending:
                yield provider_message.MessageChunk(role=role, tool_calls=pending)

            if raw_content_parts:
                yield provider_message.MessageChunk(
                    role=role,
                    is_final=True,
                    provider_specific_fields={minimax.RAW_CONTENT_FIELD: ''.join(raw_content_parts)},
                )

            if reasoning_started and not reasoning_closed:
                yield provider_message.MessageChunk(
                    role=role,
                    content='\n</think>\n',
                    is_final=True,
                )

            if think_state is not None:
                pending_content = think_state.flush()
                if pending_content:
                    yield provider_message.MessageChunk(
                        role=role,
                        content=pending_content,
                        is_final=True,
                    )

        async with self._client_args(args) as args:
            try:
                response = await self._completion(args)
                async for chunk in self._raw_chunks(response):
                    # Capture usage whenever a chunk carries it.
                    #
                    # Important: many OpenAI-compatible gateways (e.g. new-api) and
                    # providers send the final usage payload in a chunk that STILL
                    # contains a (empty-delta) choice, not an empty `choices` list.
                    # The previous implementation only captured usage when `choices`
                    # was empty, so streamed calls always recorded 0 tokens.
                    # We therefore capture usage independently of `choices`, and then
                    # fall through to also process any content this chunk may carry.
                    if getattr(chunk, 'usage', None):
                        if current_call.get():
                            current_call.get().usage = self._extract_usage(chunk)
                        usage_info = self._normalize_usage(chunk.usage)
                        if query is not None:
                            if query.variables is None:
                                query.variables = {}
                            query.variables[requester.STREAM_USAGE_QUERY_VARIABLE] = usage_info

                    if not hasattr(chunk, 'choices') or not chunk.choices:
                        continue

                    choice = chunk.choices[0]
                    delta = choice.delta.model_dump() if hasattr(choice, 'delta') else {}
                    finish_reason = getattr(choice, 'finish_reason', None)

                    if 'role' in delta and delta['role']:
                        role = delta['role']

                    state = current_call.get()
                    if state and delta.get('content'):
                        state.mark('first_content_ms')
                    if state and (delta.get('reasoning_content') or delta.get('thinking_blocks')):
                        state.mark('first_reasoning_ms')
                    delta_content = delta.get('content') or ''
                    reasoning_content = delta.get('reasoning_content') or ''
                    provider_fields = dict(delta.get('provider_specific_fields') or {})
                    if keep_minimax_content:
                        if isinstance(delta.get('content'), str):
                            raw_content_parts.append(delta['content'])
                        if finish_reason and raw_content_parts:
                            provider_fields[minimax.RAW_CONTENT_FIELD] = ''.join(raw_content_parts)
                            raw_content_parts.clear()
                    if finish_reason:
                        # Preserve an explicit provider stop even when the final delta is empty.
                        provider_fields['finish_reason'] = finish_reason
                    raw_thinking_blocks = delta.get('thinking_blocks')
                    if raw_thinking_blocks:
                        thinking_blocks_state = self._merge_thinking_blocks(thinking_blocks_state, raw_thinking_blocks)
                        provider_fields['thinking_blocks'] = thinking_blocks_state
                    thinking_blocks_text = self._thinking_blocks_text(raw_thinking_blocks)
                    display_reasoning_content = reasoning_content or thinking_blocks_text

                    # Handle reasoning_content based on remove_think flag
                    if reasoning_content:
                        provider_fields['reasoning_content'] = reasoning_content
                        if remove_think:
                            delta_content = delta_content or None
                        else:
                            # Stream explicit markers so downstream adapters and
                            # the debug page see the same format as non-streaming
                            # responses.
                            if not reasoning_started or reasoning_closed:
                                delta_content = '<think>\n'
                                reasoning_started = True
                                reasoning_closed = False
                            else:
                                delta_content = ''
                            delta_content += display_reasoning_content
                            if delta.get('content'):
                                delta_content += f'\n</think>\n{delta.get("content")}'
                                reasoning_closed = True

                    elif display_reasoning_content:
                        if remove_think:
                            delta_content = delta_content or None
                        else:
                            if not reasoning_started or reasoning_closed:
                                delta_content = '<think>\n'
                                reasoning_started = True
                                reasoning_closed = False
                            else:
                                delta_content = ''
                            delta_content += display_reasoning_content
                            if delta.get('content'):
                                delta_content += f'\n</think>\n{delta.get("content")}'
                                reasoning_closed = True

                    elif delta_content and not remove_think and reasoning_started and not reasoning_closed:
                        delta_content = f'\n</think>\n{delta_content}'
                        reasoning_closed = True

                    if finish_reason and not remove_think and reasoning_started and not reasoning_closed:
                        delta_content = f'{delta_content}\n</think>\n'
                        reasoning_closed = True

                    if think_state is not None and delta_content:
                        delta_content = think_state.feed(delta_content)

                    tool_calls = self._normalize_stream_tool_calls(
                        delta.get('tool_calls'), tool_call_state, final=bool(finish_reason)
                    )

                    if not delta_content and not tool_calls and not provider_fields and not finish_reason:
                        chunk_idx += 1
                        continue

                    chunk_data: dict[str, typing.Any] = {
                        'role': role,
                        'content': delta_content if delta_content else None,
                        'tool_calls': tool_calls,
                        'is_final': bool(finish_reason),
                    }

                    # Preserve provider_specific_fields from delta (e.g., Gemini thought_signatures)
                    if provider_fields:
                        chunk_data['provider_specific_fields'] = provider_fields

                    chunk_data = {k: v for k, v in chunk_data.items() if v is not None}
                    yield provider_message.MessageChunk(**chunk_data)
                    chunk_idx += 1

                async for chunk in _finish():
                    yield chunk

            except Exception as e:
                # Some providers end the stream cleanly without a finish_reason.
                # Flush those answers without treating transport failures as EOF.
                if chunk_idx and self._is_stream_eof_without_finish(e):
                    async for chunk in _finish():
                        yield chunk
                else:
                    self._handle_litellm_error(e)

            finally:
                # Closing a downstream async generator must release the provider's
                # HTTP stream immediately, including cancellation while at yield.
                close = getattr(response, 'aclose', None)
                if callable(close):
                    try:
                        await asyncio.wait_for(close(), timeout=5.0)
                    except Exception as exc:
                        self.ap.logger.debug(f'Failed to close LLM stream: {type(exc).__name__}')

    async def invoke_embedding(
        self,
        model: requester.RuntimeEmbeddingModel,
        input_text: list[str],
        extra_args: dict[str, typing.Any] = {},
    ) -> tuple[list[list[float]], dict]:
        """Invoke embedding and return vectors with usage info."""
        # litellm's embedding routing has no "ollama_chat" branch (that provider
        # exists only for /api/chat completions) — embeddings still go through
        # the plain "ollama" provider. Requesters configured for ollama_chat
        # (to get native tool-calling on the chat path) must fall back to
        # "ollama" here specifically, or embedding calls raise "Unmapped LLM
        # provider for this endpoint".
        embedding_provider = 'ollama' if self._get_custom_llm_provider() == 'ollama_chat' else None
        model_name = self._build_litellm_model_name(model.model_entity.name, embedding_provider)
        api_key = model.provider.token_mgr.get_token()

        args = {
            'model': model_name,
            'input': input_text,
            'api_key': api_key,
        }
        self._build_common_args(args, include_retry_params=False)

        args['num_retries'] = self.requester_cfg['num_retries']
        if self.requester_cfg.get('max_retries') is not None:
            args['max_retries'] = self.requester_cfg['max_retries']

        if model.model_entity.extra_args:
            args.update(model.model_entity.extra_args)

        args.update(extra_args)

        try:
            provider = litellm.get_llm_provider(
                model=args['model'],
                custom_llm_provider=args.get('custom_llm_provider'),
                api_base=args.get('api_base'),
            )[1]
            if provider == 'openai' and not args.get('azure'):
                retries = args.get('max_retries')
                if retries is None:
                    retries = args.get('num_retries')
                if retries is None:
                    retries = 0
                sdk = args.get('client')
                if sdk is None:
                    # Use LiteLLM's client factory to retain its TLS, session,
                    # credential and cached-transport behavior.
                    sdk = OpenAIChatCompletion().get_openai_client(
                        is_async=True,
                        api_key=args.get('api_key')
                        or litellm.api_key
                        or litellm.openai_key
                        or get_secret('OPENAI_API_KEY'),
                        api_base=(
                            args.get('api_base')
                            or litellm.api_base
                            or get_secret('OPENAI_BASE_URL')
                            or get_secret('OPENAI_API_BASE')
                            or 'https://api.openai.com/v1'
                        ),
                        timeout=args.get('timeout', 120),
                        max_retries=retries,
                        organization=args.get('organization') or litellm.organization,
                        shared_session=args.get('shared_session'),
                        litellm_params=args,
                    )
                else:
                    # Copy SDK options without changing a caller-owned client
                    # or taking ownership of its HTTP transport.
                    sdk = sdk.with_options(max_retries=retries)
                args['client'] = _EmbeddingRetryClient(sdk)
            response = await aembedding(**args)

            # LiteLLM returns response.data entries either as objects with an
            # `.embedding` attribute or as plain dicts (many OpenAI-compatible
            # gateways, e.g. new-api, yield dict-shaped entries). Handle both.
            embeddings = [d['embedding'] if isinstance(d, dict) else d.embedding for d in response.data]
            usage_info = self._extract_usage(response)

            return embeddings, usage_info

        except Exception as e:
            self._handle_litellm_error(e)

    async def invoke_rerank(
        self,
        model: requester.RuntimeRerankModel,
        query: str,
        documents: typing.List[str],
        extra_args: dict[str, typing.Any] = {},
    ) -> typing.List[dict]:
        """Invoke rerank and return relevance scores."""
        model_name = self._build_litellm_model_name(model.model_entity.name)
        api_key = model.provider.token_mgr.get_token()

        top_n = min(len(documents), 64)

        provider = self._get_custom_llm_provider()

        try:
            # LiteLLM's rerank API does not support the `openai` provider
            # (litellm/rerank_api/main.py raises "Unsupported provider: openai").
            # OpenAI-compatible gateways (newapi / one-api / vLLM / Xinference, etc.)
            # expose the standard Jina/Cohere-style POST /v1/rerank endpoint, so
            # call it directly over HTTP for openai-compatible (or unspecified) providers.
            if provider in (None, '', 'openai'):
                results = await self._invoke_rerank_openai_compatible(
                    model_name=model.model_entity.name,
                    query=query,
                    documents=documents,
                    api_key=api_key,
                    top_n=top_n,
                    extra_args={**(model.model_entity.extra_args or {}), **extra_args},
                )
            else:
                args = {
                    'model': model_name,
                    'query': query,
                    'documents': documents,
                    'api_key': api_key,
                    'top_n': top_n,
                }
                self._build_common_args(args, include_retry_params=False)

                if model.model_entity.extra_args:
                    args.update(model.model_entity.extra_args)

                args.update(extra_args)

                response = await arerank(**args)

                results = []
                for r in response.results:
                    if r.get('index') is None:
                        continue
                    results.append(
                        {
                            'index': r['index'],
                            'relevance_score': r.get('relevance_score', 0.0),
                        }
                    )

            if results:
                scores = [r['relevance_score'] for r in results]
                min_score = min(scores)
                max_score = max(scores)
                if max_score - min_score > 1e-6:
                    for r in results:
                        r['relevance_score'] = (r['relevance_score'] - min_score) / (max_score - min_score)

            return results

        except errors.RequesterError:
            raise
        except Exception as e:
            self._handle_litellm_error(e)

    async def _invoke_rerank_openai_compatible(
        self,
        model_name: str,
        query: str,
        documents: typing.List[str],
        api_key: str,
        top_n: int,
        extra_args: dict[str, typing.Any] = {},
    ) -> typing.List[dict]:
        """Call the standard Jina/Cohere-style POST /v1/rerank endpoint over HTTP.

        Used for OpenAI-compatible gateways where litellm.arerank rejects the
        `openai` provider. Returns the same shape as the litellm path:
        a list of {'index': int, 'relevance_score': float}.
        """
        import httpx

        base_url = (self.requester_cfg.get('base_url') or '').rstrip('/')
        if not base_url:
            raise errors.RequesterError('Base URL required for rerank')

        timeout = self.requester_cfg.get('timeout', 120)

        headers = {'Content-Type': 'application/json'}
        if api_key:
            headers['Authorization'] = f'Bearer {api_key}'

        request_args = dict(extra_args)
        rerank_url = request_args.pop('rerank_url', None)
        rerank_path = request_args.pop('rerank_path', 'rerank')

        payload: dict[str, typing.Any] = {
            'model': model_name,
            'query': query,
            'documents': documents,
            'top_n': top_n,
        }
        if request_args:
            payload.update(request_args)

        if not rerank_url:
            rerank_url = f'{base_url}/{str(rerank_path).strip("/")}'

        try:
            async with httpx.AsyncClient(
                timeout=timeout,
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                resp = await client.post(rerank_url, headers=headers, json=payload)
                resp.raise_for_status()
                data = await httpclient.parse_json_response(resp)
        except httpx.HTTPStatusError as e:
            body = ''
            try:
                body = await httpclient.response_text(e.response)
            except Exception:
                pass
            raise errors.RequesterError(t('API error') + f' (HTTP {e.response.status_code}): {body or str(e)}')
        except httpx.HTTPError as e:
            raise errors.RequesterError(t('Connection failed') + f': {e}')

        raw_results = data.get('results', []) if isinstance(data, dict) else []
        results = []
        for r in raw_results:
            if r.get('index') is None:
                continue
            results.append(
                {
                    'index': r['index'],
                    'relevance_score': r.get('relevance_score', r.get('score', 0.0)) or 0.0,
                }
            )

        return results

    async def invoke_asr(
        self,
        model: requester.RuntimeASRModel,
        audio: bytes,
        mime: str,
        extra_args: dict[str, typing.Any] = {},
    ) -> str:
        """Invoke speech recognition (ASR) and return transcript."""
        model_name = self._build_litellm_model_name(model.model_entity.name)
        api_key = model.provider.token_mgr.get_token()

        ext = 'wav'
        if 'mp3' in mime or 'mpeg' in mime:
            ext = 'mp3'
        elif 'ogg' in mime:
            ext = 'ogg'
        elif 'flac' in mime:
            ext = 'flac'
        elif 'm4a' in mime or 'mp4' in mime:
            ext = 'm4a'
        elif 'wav' in mime:
            ext = 'wav'
        filename = f'audio.{ext}'

        args: dict[str, typing.Any] = {
            'model': model_name,
            'file': (filename, audio, mime),
            'api_key': api_key,
            'response_format': 'json',
        }
        self._build_common_args(args, include_retry_params=False)

        provider = self._get_custom_llm_provider()
        if provider:
            args['custom_llm_provider'] = provider

        if model.model_entity.extra_args:
            args.update(model.model_entity.extra_args)
        args.update(extra_args)

        try:
            response = await atranscription(**args)
            if hasattr(response, 'text'):
                return response.text or ''
            if isinstance(response, dict):
                return response.get('text', '')
            return str(response)
        except errors.RequesterError:
            raise
        except Exception as e:
            self._handle_litellm_error(e)

    async def invoke_tts(
        self,
        model: requester.RuntimeTTSModel,
        text: str,
        extra_args: dict[str, typing.Any] = {},
    ) -> tuple[bytes, str]:
        """Invoke text-to-speech and return (audio_bytes, mime_type)."""
        model_name = self._build_litellm_model_name(model.model_entity.name)
        api_key = model.provider.token_mgr.get_token()

        combined_extra = {**(model.model_entity.extra_args or {}), **extra_args}
        voice = combined_extra.pop('voice', None)
        response_format = combined_extra.pop('response_format', None) or combined_extra.pop('format', None) or 'mp3'

        args: dict[str, typing.Any] = {
            'model': model_name,
            'input': text,
            'response_format': response_format,
            'api_key': api_key,
        }
        if voice:
            args['voice'] = voice
        self._build_common_args(args, include_retry_params=False)

        provider = self._get_custom_llm_provider()
        if provider:
            args['custom_llm_provider'] = provider

        args.update(combined_extra)

        try:
            response = await aspeech(**args)
            content = b''
            if hasattr(response, 'content'):
                content = response.content
            elif hasattr(response, 'read'):
                res = response.read()
                if asyncio.iscoroutine(res):
                    content = await res
                else:
                    content = res
            elif isinstance(response, bytes):
                content = response
            elif hasattr(response, 'response') and hasattr(response.response, 'content'):
                content = response.response.content

            # Determine mime type
            mime = 'audio/mpeg'
            if response_format == 'wav':
                mime = 'audio/wav'
            elif response_format in ('ogg', 'opus'):
                mime = 'audio/ogg'
            elif response_format == 'flac':
                mime = 'audio/flac'
            elif response_format == 'aac':
                mime = 'audio/aac'
            elif hasattr(response, 'response') and hasattr(response.response, 'headers'):
                mime = response.response.headers.get('content-type', mime)

            return content, mime
        except errors.RequesterError:
            raise
        except Exception as e:
            self._handle_litellm_error(e)

    async def scan_models(self, api_key: str | None = None) -> dict[str, typing.Any]:
        """Scan models supported by the provider."""
        import httpx

        base_url = self.requester_cfg.get('base_url', '').rstrip('/')
        timeout = self.requester_cfg.get('timeout', 120)

        if not base_url:
            raise errors.RequesterError('Base URL required for model scanning')

        native_anthropic = self._requester_name() == 'anthropic-messages'
        native_gemini = self._get_custom_llm_provider() == 'gemini'
        if native_gemini:
            # Bearer auth only works on Google's OpenAI-compatible model list.
            base_url = self._gemini_openai_models_base(base_url)
        headers = {}
        models_url = f'{base_url}/models'
        if native_anthropic:
            if not base_url.endswith('/v1'):
                models_url = f'{base_url}/v1/models'
            # Anthropic pages the list and returns 20 models by default.
            models_url = f'{models_url}?limit=1000'
            headers['anthropic-version'] = '2023-06-01'
            if api_key:
                headers['x-api-key'] = api_key
        elif api_key:
            headers['Authorization'] = f'Bearer {api_key}'

        try:
            async with httpx.AsyncClient(
                trust_env=True,
                timeout=timeout,
                event_hooks=httpclient.httpx_response_limit_hooks(),
            ) as client:
                response = await client.get(models_url, headers=headers)
                if not native_anthropic and response.status_code == 404 and not base_url.endswith('/v1'):
                    # Some OpenAI-compatible servers (notably a bare Ollama host,
                    # e.g. http://host:11434) expose the model list under /v1/models
                    # rather than /models. Providers whose configured base_url
                    # already ends in /v1 keep their original (working) URL.
                    response = await client.get(f'{base_url}/v1/models', headers=headers)
                if self._requester_name() == 'minimax-chat-completions' and response.status_code == 404:
                    payload = {}
                else:
                    response.raise_for_status()
                    payload = await httpclient.parse_json_response(response)

            models = []
            for item in payload.get('data', []):
                model_id = item.get('id')
                if not model_id:
                    continue
                if urlsplit(base_url).hostname == 'opencode.ai':
                    item = self._opencode_scan_payload(item)
                    if item is None:
                        continue
                if native_gemini and model_id.startswith('models/'):
                    model_id = model_id[len('models/') :]

                models.append(self._enrich_scanned_model(model_id, item))

            models.sort(key=lambda x: (x['type'] != 'llm', x['name'].lower()))

            direct_minimax = self._requester_name() == 'minimax-chat-completions'
            if direct_minimax or self._uses_openrouter_protocol():
                models = minimax.arrange_catalog(models, direct=direct_minimax)

            return {'models': models}

        except httpx.HTTPStatusError as e:
            raise errors.RequesterError(f'Model scan failed: {e.response.status_code}')
        except httpx.TimeoutException:
            raise errors.RequesterError('Model scan timeout')
        except Exception as e:
            raise errors.RequesterError(f'Model scan error: {str(e)}')
