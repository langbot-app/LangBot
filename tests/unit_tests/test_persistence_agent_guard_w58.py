"""Focused W58 guards for persistence contracts and Runner resource projection."""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest
import sqlalchemy

from langbot.pkg.agent.runner import config_schema
from langbot.pkg.agent.runner.descriptor import RunnerDescriptor
from langbot.pkg.persistence.datetime_utils import as_naive_utc
from langbot.pkg.persistence.postgresql_url import normalize_asyncpg_url
from langbot.pkg.persistence.session_summary_backfill import SessionSummaryBackfill
from langbot.pkg.persistence.session_summary_contract import (
    build_monitoring_session_id,
    message_source_key,
    monitoring_session_id_from_conversation,
    parse_group_member_id,
)
from langbot.pkg.provider.modelmgr import requester, token
from langbot.pkg.provider.modelmgr.entities import LLMModelInfo


def test_normalize_asyncpg_url_translates_sslmode_and_rejects_conflicts():
    plain = sqlalchemy.engine.make_url('postgresql://test-user:fixture@example.com/db?sslmode=require')
    normalized = normalize_asyncpg_url(plain)
    assert normalized.drivername == 'postgresql+asyncpg'
    assert normalized.query == {'ssl': 'require'}

    already_asyncpg = sqlalchemy.engine.make_url('postgresql+asyncpg://example.com/db?ssl=require')
    assert normalize_asyncpg_url(already_asyncpg) == already_asyncpg

    with pytest.raises(ValueError, match='conflicting ssl'):
        normalize_asyncpg_url(
            sqlalchemy.engine.make_url('postgresql://example.com/db?sslmode=require&ssl=disable')
        )
    with pytest.raises(ValueError, match='asyncpg driver'):
        normalize_asyncpg_url(sqlalchemy.engine.make_url('mysql://example.com/db'))


def test_persistence_datetime_and_session_ids_preserve_storage_boundaries():
    aware = datetime.datetime(2026, 1, 1, 8, 30, tzinfo=datetime.timezone(datetime.timedelta(hours=8)))
    assert as_naive_utc(aware) == datetime.datetime(2026, 1, 1, 0, 30)
    naive = datetime.datetime(2026, 1, 1, 0, 30)
    assert as_naive_utc(naive) is naive
    assert as_naive_utc(None) is None

    key = build_monitoring_session_id('group', 'group-42', ' sender-7 ')
    assert key == 'groupmember_8_group-42_sender-7'
    assert parse_group_member_id(key) == ('group-42', 'sender-7')
    assert parse_group_member_id('groupmember_8_group-42_') is None
    assert monitoring_session_id_from_conversation('group_group-42', 'sender-7') == key
    assert monitoring_session_id_from_conversation('group_group-42#thread', 'sender-7') == 'group_group-42#thread'
    assert message_source_key('message-fixture') == 'message:message-fixture'


async def _unused_scope(workspace):
    del workspace
    raise AssertionError('batch-size validation must happen before opening the session')


@pytest.mark.asyncio
@pytest.mark.parametrize('batch_size', [0, 101])
async def test_session_summary_backfill_rejects_out_of_range_batch_sizes(batch_size):
    backfill = SessionSummaryBackfill(_unused_scope, 'sqlite')
    with pytest.raises(ValueError, match='between 1 and 100'):
        await backfill.run_batch('workspace-fixture', batch_size=batch_size)


class FixtureRequester(requester.ProviderAPIRequester):
    name = 'fixture-requester'

    async def invoke_llm(self, query, model, messages, funcs=None, extra_args=None, remove_think=False):
        del query, model, messages, funcs, extra_args, remove_think
        raise NotImplementedError


def test_llm_model_info_keeps_required_entities_and_false_optional_defaults():
    info = LLMModelInfo(
        name='fixture-model',
        token_mgr=token.TokenManager('fixture-token-manager', ['fixture-key']),
        requester=FixtureRequester(SimpleNamespace(), {}),
    )
    assert info.name == 'fixture-model'
    assert info.model_name is None
    assert info.tool_call_supported is False
    assert info.vision_supported is False


def _descriptor(schema):
    return RunnerDescriptor(
        usages=['agent'],
        id='plugin:test-user/fixture-plugin/default',
        source='plugin',
        label={'en_US': 'Fixture Runner'},
        plugin_author='test-user',
        plugin_name='fixture-plugin',
        runner_name='default',
        config_schema=schema,
    )


def test_runner_config_schema_extracts_declared_resources_and_filters_sentinels():
    descriptor = _descriptor(
        [
            {'name': 'knowledge', 'type': 'select-knowledge-bases'},
            {'name': 'tools', 'type': 'tool-multi-selector'},
            {'name': 'skills', 'type': 'skill-multi-selector'},
        ]
    )
    selected = config_schema.extract_selected_resources(
        descriptor,
        {
            'knowledge': ['kb-a', '__none__', 'kb-a'],
            'tools': 'tool-fixture',
            'skills': ('skill-a', '', 'skill-a'),
        },
    )
    assert selected == {
        'knowledge_bases': ['kb-a'],
        'tools': ['tool-fixture'],
        'skills': ['skill-a'],
    }
    assert config_schema.declared_resource_selectors(descriptor) == {
        'knowledge_bases': ['knowledge'],
        'tools': ['tools'],
        'skills': ['skills'],
    }


def test_runner_config_schema_model_refs_and_empty_selector_are_deterministic():
    descriptor = _descriptor(
        [
            {'name': 'primary', 'type': 'model-fallback-selector'},
            {'name': 'rerank', 'type': 'rerank-model-selector'},
            {'name': 'asr', 'type': 'asr-model-selector'},
            {'name': 'tts', 'type': 'tts-model-selector'},
        ]
    )
    config = {
        'primary': {'primary': 'llm-a', 'fallbacks': ['llm-b', '__none__']},
        'rerank': 'rerank-a',
        'asr': '__none__',
        'tts': 'tts-a',
    }
    assert list(config_schema.iter_config_model_refs(descriptor, config)) == [
        ('llm', 'llm-a'),
        ('llm', 'llm-b'),
        ('rerank', 'rerank-a'),
        ('tts', 'tts-a'),
    ]

    empty = {'primary': {'primary': '', 'fallbacks': ['llm-existing']}}
    assert config_schema.set_empty_llm_model_selection(descriptor, empty, 'llm-new') is True
    assert empty['primary'] == {'primary': 'llm-new', 'fallbacks': ['llm-existing']}

    occupied = {'primary': {'primary': 'llm-existing', 'fallbacks': []}}
    assert config_schema.set_empty_llm_model_selection(descriptor, occupied, 'llm-new') is False
    assert occupied['primary']['primary'] == 'llm-existing'

