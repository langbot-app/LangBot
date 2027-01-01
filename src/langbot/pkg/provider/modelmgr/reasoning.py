from __future__ import annotations

import typing
import copy

if typing.TYPE_CHECKING:
    from .requester import RuntimeLLMModel


ReasoningLevel = typing.Literal[
    'provider_default',
    'disabled',
    'enabled',
    'minimal',
    'low',
    'medium',
    'high',
    'xhigh',
    'max',
]

REASONING_LEVELS: tuple[str, ...] = (
    'provider_default',
    'disabled',
    'enabled',
    'minimal',
    'low',
    'medium',
    'high',
    'xhigh',
    'max',
)
DEFAULT_REASONING_CONFIG: dict[str, str] = {'level': 'provider_default'}

_CONFLICTING_ARGS = {
    'reasoning_effort',
    'thinking',
    'enable_thinking',
    'thinking_budget',
    'reasoning',
}


class ReasoningConfigError(ValueError):
    """An invalid model setting that can be corrected by the caller."""


def normalize_reasoning_config(value: typing.Any) -> dict[str, typing.Any]:
    """Return the canonical model reasoning configuration."""
    if value is None:
        return dict(DEFAULT_REASONING_CONFIG)
    if not isinstance(value, dict):
        raise ReasoningConfigError('reasoning_config must be an object')

    unknown_fields = set(value) - {'level', 'budget_tokens'}
    if unknown_fields:
        raise ReasoningConfigError(f'Unsupported reasoning_config fields: {", ".join(sorted(unknown_fields))}')

    budget = value.get('budget_tokens')
    level = value.get('level', 'enabled' if budget is not None else 'provider_default')
    if level not in REASONING_LEVELS:
        raise ReasoningConfigError(f'Unsupported reasoning level: {level}')
    if budget is not None:
        if type(budget) is not int or budget <= 0:
            raise ReasoningConfigError('budget_tokens must be a positive integer')
        if level != 'enabled':
            raise ReasoningConfigError(
                'budget_tokens requires level enabled; do not combine a token budget with an effort level'
            )
        return {'level': level, 'budget_tokens': budget}
    return {'level': typing.cast(str, level)}


def validate_reasoning_config(
    value: typing.Any,
    extra_args: typing.Any,
) -> dict[str, typing.Any]:
    """Validate a model-facing reasoning config and conflicting raw arguments."""
    config = normalize_reasoning_config(value)
    _check_conflicts(config, extra_args)
    return config


def _check_conflicts(config, *layers):
    if config['level'] == 'provider_default':
        return

    conflicts = dict.fromkeys(key for args in layers for key in find_reasoning_arg_conflicts(args))
    if conflicts:
        raise ReasoningConfigError('reasoning_config conflicts with advanced parameters: ' + ', '.join(conflicts))


def find_reasoning_arg_conflicts(extra_args: typing.Any) -> list[str]:
    if not isinstance(extra_args, dict):
        return []

    conflicts = [key for key in sorted(_CONFLICTING_ARGS) if key in extra_args]
    extra_body = extra_args.get('extra_body')
    if isinstance(extra_body, dict):
        conflicts.extend(f'extra_body.{key}' for key in sorted(_CONFLICTING_ARGS) if key in extra_body)
    return conflicts


def validate_reasoning_capabilities(
    config: dict[str, typing.Any],
    capabilities: typing.Mapping[str, typing.Any],
    model_name: str,
) -> None:
    """Check a normalized configuration against the selected provider."""
    level = config['level']
    if 'budget_tokens' in config:
        limits = capabilities.get('budget_tokens')
        if not isinstance(limits, dict) or not limits['min'] <= config['budget_tokens'] <= limits['max']:
            raise ReasoningConfigError(
                f'Unsupported reasoning token budget for model {model_name}: {config["budget_tokens"]}'
            )
        return
    if level == 'provider_default':
        return

    available_levels = capabilities.get('levels')
    if not isinstance(available_levels, list):
        available_levels = []
    legacy_levels = capabilities.get('legacy_levels')
    if not isinstance(legacy_levels, list):
        legacy_levels = []
    if capabilities.get('supported') is not True or (level not in available_levels and level not in legacy_levels):
        available_text = ', '.join(str(item) for item in available_levels) or 'provider_default'
        hint = ''
        if capabilities.get('source') == 'unknown':
            hint = (
                '. Check the model name or set the reasoning level to provider_default '
                'in the model settings and any pipeline, agent or workflow overrides.'
            )
        raise ReasoningConfigError(
            f'Reasoning level "{level}" is not supported by model {model_name}. Available levels: {available_text}{hint}'
        )


def default_reasoning_capabilities() -> dict[str, typing.Any]:
    return {'supported': False, 'levels': ['provider_default'], 'source': 'unknown'}


def model_with_reasoning_level(
    model: RuntimeLLMModel,
    level: ReasoningLevel | None,
) -> RuntimeLLMModel:
    """Clone only the runtime wrapper, after the caller has authorized the model.

    Do not mutate shared model entities or providers. Requesters retain ownership
    of capability validation and provider-specific argument translation.
    """
    if level is None:
        return model
    scoped_model = copy.copy(model)
    scoped_model.reasoning_config_override = {'level': level}
    # Reject an invalid Runner override before handing it to the provider.
    validate_for_generation(scoped_model, model.provider.requester)
    return scoped_model


def resolve_reasoning_config(model, extra_args=None):
    """Runner policy wins; a call object replaces, rather than merges, a model policy."""
    value = getattr(model.model_entity, 'reasoning_config', None)
    if value is not None and not isinstance(value, (dict, str, int, float, bool, list, tuple)):
        value = None
    for args in (model.model_entity.extra_args, extra_args):
        if isinstance(args, dict) and 'reasoning_config' in args:
            value = args['reasoning_config']
    override = getattr(model, 'reasoning_config_override', None)
    if override is not None:
        value = override
    return normalize_reasoning_config(value)


def validate_for_generation(model, requester, extra_args=None):
    """Resolve precedence once, then check both argument layers and the provider's limits."""
    config = resolve_reasoning_config(model, extra_args)
    if config['level'] != 'provider_default':
        _check_conflicts(config, model.model_entity.extra_args, extra_args)
        validate_reasoning_capabilities(config, requester.get_reasoning_capabilities(model), model.model_entity.name)
    return config
