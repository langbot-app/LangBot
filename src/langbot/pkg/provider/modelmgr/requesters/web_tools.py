"""Validate hosted tools before LangBot or LiteLLM can silently discard them."""

import litellm

from ....i18n import t
from .. import errors


def validate(provider: str | None, args: dict, *, has_functions: bool) -> None:
    # LiteLLM drops hosted search when these backends receive functions.
    if provider not in ('gemini', 'vertex_ai'):
        return
    tools = args.get('tools') or []
    explicit_functions = any(isinstance(tool, dict) and tool.get('type') == 'function' for tool in tools)
    if not has_functions and not explicit_functions and args.get('tool_choice') in (None, 'auto'):
        return
    # Respect an explicit opt-in to mixed calls unless LangBot would overwrite the tool list.
    if args.get('include_server_side_tool_invocations') is True and not (has_functions and tools):
        return

    if args.get('web_search_options') is None:
        if not tools:
            return
        # Ask LiteLLM which native tools count as search, including URL readers.
        config = litellm.ProviderConfigManager.get_provider_chat_config(
            model=args['model'], provider=litellm.LlmProviders(provider)
        )
        get_keys = getattr(config, 'search_tool_keys', None)
        keys = get_keys() if callable(get_keys) else set()
        if not any(
            isinstance(tool, dict)
            and (tool.get('type') in ('web_search', 'web_search_preview') or not keys.isdisjoint(tool))
            for tool in tools
        ):
            return

    raise errors.RequesterError(
        t(
            'Web search or URL reading cannot be combined with function tools or this tool_choice. '
            'Remove the web options or use a chat without function tools.'
        ),
        code='invalid_policy',
    )
