"""Negotiated budget for one model attempt (not a provider API parameter).

A positive window and output reserve are required. Optional injection tokens are
what remains of the Runner's shared allowance, not a second independent pool.
A local model-aware count bounds the prepared dispatch; hosted tokenization
and unsupported adapters are not asserted to be exact.
"""

from dataclasses import dataclass

from .errors import RequesterError

MARKER = '_langbot_request_budget'
OUTPUT_KEYS = ('max_tokens', 'max_completion_tokens', 'max_output_tokens')


def positive(value):
    return type(value) is int and value > 0


@dataclass(frozen=True)
class RequestBudget:
    window_tokens: int
    max_output_tokens: int
    max_injection_tokens: int | None = None

    @classmethod
    def from_call(cls, model, extra):
        if MARKER not in (extra or {}):
            return None
        value = extra[MARKER]
        if not isinstance(value, dict) or set(value) - {'window_tokens', 'max_output_tokens', 'max_injection_tokens'}:
            raise RequesterError('Invalid request budget fields', code='invalid_policy')
        window, output = value.get('window_tokens'), value.get('max_output_tokens')
        injection = value.get('max_injection_tokens')
        if 'max_injection_tokens' in value and (type(injection) is not int or injection < 0):
            raise RequesterError('Invalid optional injection budget', code='invalid_policy')
        if not positive(window) or not positive(output):
            raise RequesterError('Request budget requires positive integer limits', code='invalid_policy')
        known = getattr(model.model_entity, 'context_length', None)
        if isinstance(known, str) and known.isdecimal():
            known = int(known)
        if positive(known):
            window = min(window, known)
        if output >= window:
            raise RequesterError('Output reserve leaves no input window', code='invalid_policy')
        return cls(window, output, injection)

    def fits(self, tokens, output=None):
        return type(tokens) is int and 0 <= tokens <= self.window_tokens - (output or self.max_output_tokens)


def output_limits(*layers):
    """The smaller configured or requested limit wins, regardless of alias."""
    for layer in layers:
        if not isinstance(layer, dict):
            continue
        for values in (layer, layer.get('extra_body')):
            if not isinstance(values, dict):
                continue
            for key in OUTPUT_KEYS:
                if key in values:
                    if not positive(values[key]):
                        raise RequesterError('Invalid model output token limit', code='invalid_policy')
                    yield values[key]
