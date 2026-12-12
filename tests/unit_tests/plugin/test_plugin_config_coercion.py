"""Plugin config values follow the manifest types, including int/bool aliases."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

import pytest
import yaml

from langbot.pkg.plugin.config_coercion import coerce_plugin_config

ROOT = Path(__file__).resolve().parents[3]
GROUP_CHAT_MANIFEST = ROOT / 'plugins' / 'misc' / 'GroupChatSummary' / 'manifest.yaml'

GROUP_CHAT_FIELDS = [
    {'name': 'max_messages', 'type': 'int'},
    {'name': 'default_summary_count', 'type': 'int'},
    {'name': 'auto_summary_enabled', 'type': 'bool'},
    {'name': 'auto_summary_threshold', 'type': 'int'},
    {'name': 'language', 'type': 'select'},
]


def _manifest(*fields: dict) -> dict:
    return {'spec': {'config': list(fields)}}


def test_string_numbers_and_false_match_the_pre_fix_crash():
    """The values the WebUI used to persist cannot be used as ints or bools."""

    stored = {
        'max_messages': '3',
        'default_summary_count': '2',
        'auto_summary_enabled': 'false',
        'auto_summary_threshold': '200',
    }
    messages = ['m0', 'm1', 'm2', 'm3', 'm4']
    with pytest.raises(TypeError, match="'>' not supported between instances of 'int' and 'str'"):
        if len(messages) > stored['max_messages']:
            pass
    with pytest.raises(TypeError, match='bad operand type for unary -'):
        messages[-stored['default_summary_count'] :]
    assert stored['auto_summary_enabled']
    with pytest.raises(TypeError, match="'>' not supported|'>=' not supported"):
        if len(messages) - 0 >= stored['auto_summary_threshold']:
            pass


def test_group_chat_summary_manifest_coerces_string_scalars():
    manifest = yaml.safe_load(GROUP_CHAT_MANIFEST.read_text(encoding='utf-8'))
    stored = {
        'max_messages': '500',
        'default_summary_count': ' 100 ',
        'auto_summary_enabled': 'false',
        'auto_summary_threshold': '200',
        'language': 'zh_Hans',
        'model': 'model-1',
    }

    coerced = coerce_plugin_config(stored, manifest)

    assert coerced['max_messages'] == 500
    assert coerced['default_summary_count'] == 100
    assert coerced['auto_summary_enabled'] is False
    assert coerced['auto_summary_threshold'] == 200
    assert coerced['language'] == 'zh_Hans'
    assert coerced['model'] == 'model-1'
    assert stored['max_messages'] == '500'
    assert stored['auto_summary_enabled'] == 'false'

    messages = [f'm{index}' for index in range(5)]
    max_messages = coerced['max_messages']
    if len(messages) > max_messages:
        messages = messages[-max_messages:]
    summary = messages[-coerced['default_summary_count'] :]
    assert summary == messages
    assert not coerced['auto_summary_enabled']


def test_aliases_and_wrappers_coerce_without_mutating_input():
    raw = {
        'limit': '7',
        'ratio': '1.5',
        'count': 3,
        'enabled': 'FALSE',
        'flag': True,
        'label': 'keep',
    }
    manifest = {
        'manifest': {
            'manifest': _manifest(
                {'name': 'limit', 'type': 'int'},
                {'name': 'ratio', 'type': 'number'},
                {'name': 'count', 'type': 'integer'},
                {'name': 'enabled', 'type': 'bool'},
                {'name': 'flag', 'type': 'boolean'},
                {'name': 'label', 'type': 'string'},
            )
        }
    }

    coerced = coerce_plugin_config(raw, manifest)

    assert coerced['limit'] == 7
    assert coerced['ratio'] == 1.5
    assert isinstance(coerced['ratio'], float)
    assert coerced['count'] == 3
    assert coerced['enabled'] is False
    assert coerced['flag'] is True
    assert coerced['label'] == 'keep'
    assert raw['limit'] == '7'


def test_float_alias_and_integer_float_value():
    manifest = _manifest(
        {'name': 'temperature', 'type': 'float'},
        {'name': 'whole', 'type': 'Float'},
    )
    coerced = coerce_plugin_config({'temperature': '0.25', 'whole': 2}, manifest)
    assert coerced['temperature'] == 0.25
    assert coerced['whole'] == 2.0
    assert isinstance(coerced['whole'], float)


def test_invalid_values_are_kept_and_logged(caplog):
    manifest = _manifest(
        {'name': 'max_messages', 'type': 'int'},
        {'name': 'enabled', 'type': 'bool'},
    )
    stored = {'max_messages': 'abc', 'enabled': True}

    with caplog.at_level(logging.WARNING):
        coerced = coerce_plugin_config(stored, manifest)

    assert coerced is stored
    assert coerced['max_messages'] == 'abc'
    assert coerced['enabled'] is True
    assert 'Failed to coerce plugin config field max_messages to int' in caplog.text
    assert 'abc' not in caplog.text


def test_bool_is_not_converted_to_an_integer(caplog):
    manifest = _manifest({'name': 'max_messages', 'type': 'int'})
    stored = {'max_messages': True}

    with caplog.at_level(logging.WARNING):
        coerced = coerce_plugin_config(stored, manifest)

    assert coerced is stored
    assert coerced['max_messages'] is True
    assert 'Failed to coerce plugin config field max_messages to int' in caplog.text
    assert 'True' not in caplog.text
    assert 'TypeError' not in caplog.text
    assert 'ValueError' not in caplog.text


def test_missing_manifest_returns_the_same_mapping():
    stored = {'max_messages': '500'}
    assert coerce_plugin_config(stored, None) is stored
    assert coerce_plugin_config(stored, {}) is stored
    assert coerce_plugin_config('500', _manifest({'name': 'max_messages', 'type': 'int'})) == '500'


def test_group_chat_fields_accept_canonical_names_too():
    """integer/boolean declarations follow the same conversion as int/bool."""

    canonical = [
        {'name': 'max_messages', 'type': 'integer'} if field['name'] == 'max_messages' else field
        for field in GROUP_CHAT_FIELDS
    ]
    canonical = [
        {'name': 'auto_summary_enabled', 'type': 'boolean'} if field['name'] == 'auto_summary_enabled' else field
        for field in canonical
    ]
    coerced = coerce_plugin_config(
        {'max_messages': '9', 'auto_summary_enabled': 'true'},
        _manifest(*canonical),
    )
    assert coerced['max_messages'] == 9
    assert coerced['auto_summary_enabled'] is True
    messages = list(range(12))
    assert messages[-coerced['max_messages'] :] == list(range(3, 12))


def test_non_finite_fractional_and_container_values_stay_unchanged(caplog):
    """Review regressions: NaN/infinity, fractional ints, and boolean containers.

    Field names match the manifests that surfaced the cases (PowerContext
    ``timeout_seconds``, GroupChatSummary ``max_messages`` and
    ``auto_summary_enabled``). The samples are generic, not tenant data.
    """

    manifest = _manifest(
        {'name': 'timeout_seconds', 'type': 'float'},
        {'name': 'max_messages', 'type': 'int'},
        {'name': 'auto_summary_enabled', 'type': 'bool'},
        {'name': 'language', 'type': 'select'},
        {'name': 'ratio', 'type': 'number'},
    )

    with caplog.at_level(logging.WARNING):
        coerced = coerce_plugin_config(
            {
                'timeout_seconds': 'NaN',
                'max_messages': 0.5,
                'auto_summary_enabled': ['false'],
                'language': 'zh_Hans',
                'ratio': '1.5',
                'nested': {'max_messages': '4'},
            },
            manifest,
        )

    assert coerced['timeout_seconds'] == 'NaN'
    assert coerced['max_messages'] == 0.5
    assert coerced['auto_summary_enabled'] == ['false']
    assert coerced['auto_summary_enabled'] is not True
    assert coerced['language'] == 'zh_Hans'
    assert coerced['ratio'] == 1.5
    assert coerced['nested'] == {'max_messages': '4'}
    json.dumps(coerced, allow_nan=False)
    assert 'NaN' not in caplog.text
    assert '0.5' not in caplog.text
    assert 'false' not in caplog.text
    assert 'Failed to coerce plugin config field timeout_seconds to float' in caplog.text
    assert 'Failed to coerce plugin config field max_messages to int' in caplog.text
    assert 'Failed to coerce plugin config field auto_summary_enabled to bool' in caplog.text

    non_finite = {
        'timeout_seconds': '1e400',
        'already_nan': float('nan'),
        'already_inf': float('inf'),
    }
    non_finite_manifest = _manifest(
        {'name': 'timeout_seconds', 'type': 'number'},
        {'name': 'already_nan', 'type': 'float'},
        {'name': 'already_inf', 'type': 'float'},
    )
    kept = coerce_plugin_config(non_finite, non_finite_manifest)
    assert kept['timeout_seconds'] == '1e400'
    assert math.isnan(kept['already_nan'])
    assert math.isinf(kept['already_inf'])
    json.dumps({'timeout_seconds': kept['timeout_seconds']}, allow_nan=False)

    fractional = coerce_plugin_config(
        {'max_messages': '0.5', 'also': '1.5', 'whole_text': '3.0', 'whole_float': 3.0, 'plus': '+1'},
        _manifest(
            {'name': 'max_messages', 'type': 'int'},
            {'name': 'also', 'type': 'integer'},
            {'name': 'whole_text', 'type': 'int'},
            {'name': 'whole_float', 'type': 'int'},
            {'name': 'plus', 'type': 'int'},
        ),
    )
    assert fractional['max_messages'] == '0.5'
    assert fractional['also'] == '1.5'
    assert fractional['whole_text'] == 3
    assert fractional['whole_float'] == 3
    assert type(fractional['whole_float']) is int
    assert fractional['plus'] == 1

    rejected = coerce_plugin_config(
        {
            'auto_summary_enabled': {'enabled': False},
            'blank': None,
            'word': 'yes',
            'zero': '0',
            'one': 1,
            'spaced_false': ' false ',
            'limit': '1_000',
            'hex': '0x10',
            'scientific': '1e2',
            'empty': '',
            'flag': True,
        },
        _manifest(
            {'name': 'auto_summary_enabled', 'type': 'bool'},
            {'name': 'blank', 'type': 'bool'},
            {'name': 'word', 'type': 'boolean'},
            {'name': 'zero', 'type': 'bool'},
            {'name': 'one', 'type': 'bool'},
            {'name': 'spaced_false', 'type': 'bool'},
            {'name': 'limit', 'type': 'int'},
            {'name': 'hex', 'type': 'int'},
            {'name': 'scientific', 'type': 'int'},
            {'name': 'empty', 'type': 'int'},
            {'name': 'flag', 'type': 'float'},
        ),
    )
    assert rejected['auto_summary_enabled'] == {'enabled': False}
    assert rejected['blank'] is None
    assert rejected['word'] == 'yes'
    assert rejected['zero'] == '0'
    assert rejected['one'] == 1
    assert rejected['spaced_false'] is False
    assert rejected['limit'] == '1_000'
    assert rejected['hex'] == '0x10'
    assert rejected['scientific'] == '1e2'
    assert rejected['empty'] == ''
    assert rejected['flag'] is True
    assert 'yes' not in caplog.text
    assert '1_000' not in caplog.text
    assert '0x10' not in caplog.text

    huge = coerce_plugin_config(
        {'timeout_seconds': 10**400, 'max_messages': '1' * 10001},
        _manifest(
            {'name': 'timeout_seconds', 'type': 'float'},
            {'name': 'max_messages', 'type': 'int'},
        ),
    )
    assert huge['timeout_seconds'] == 10**400
    assert huge['max_messages'] == '1' * 10001
    json.dumps({'timeout_seconds': huge['timeout_seconds']})
