"""Validate regression profile structure with the checked-in JSON Schema."""

import json
import math
from pathlib import Path

from jsonschema import Draft202012Validator, ValidationError, validators


PROFILE_SCHEMA = json.loads((Path(__file__).resolve().parents[1] / 'profiles/profile.schema.json').read_text())


def _bounded(keyword):
    validate_bound = Draft202012Validator.VALIDATORS[keyword]

    def validate(validator, bound, value, schema):
        if validator.is_type(value, 'number'):
            try:
                finite = math.isfinite(value)
            except OverflowError:
                finite = False
            if not finite:
                yield ValidationError('must be a finite number')
                return
        yield from validate_bound(validator, bound, value, schema)

    return validate


# Python's JSON decoder permits nonfinite floats and distinguishes 4 from 4.0.
# Keep the runner's finite budget and integer-count contracts for those inputs.
_ProfileValidator = validators.extend(
    Draft202012Validator,
    {'minimum': _bounded('minimum'), 'exclusiveMinimum': _bounded('exclusiveMinimum')},
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many(
        {
            'integer': lambda _, value: isinstance(value, int) and not isinstance(value, bool),
            'number': lambda _, value: isinstance(value, (int, float)) and not isinstance(value, bool),
        }
    ),
)
_PROFILE = _ProfileValidator(PROFILE_SCHEMA)
_RESOURCE_LIMITS = _PROFILE.evolve(schema=PROFILE_SCHEMA['$defs']['resource_limits'])
_OBSERVE = _PROFILE.evolve(schema=PROFILE_SCHEMA['properties']['observe'])


def _validate(validator, value, prefix=''):
    error = next(validator.iter_errors(value), None)
    if error is None:
        return
    path = ''.join(f'[{part}]' if isinstance(part, int) else f'.{part}' for part in error.absolute_path)
    field = (prefix + path).removeprefix('.') or 'profile'
    if error.validator == 'maximum':
        message = f'must be <= {error.validator_value}'
    elif error.validator == 'enum':
        message = 'must be ' + ' or '.join(map(str, error.validator_value))
    elif error.validator == 'minItems' and error.validator_value == 1:
        message = 'must be a non-empty array'
    else:
        message = error.message
    raise ValueError(f'{field} {message}')


def validate_profile_shape(profile):
    _validate(_PROFILE, profile)


def validate_resource_limits(limits):
    _validate(_RESOURCE_LIMITS, limits, 'resource_limits')


def validate_observe_shape(observed):
    _validate(_OBSERVE, observed, 'observe')
