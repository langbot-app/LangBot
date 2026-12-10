"""Deterministic properties at the persistence and input-validation boundaries."""

from io import BytesIO
import json
from zipfile import ZipFile

from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
import pytest
import sqlalchemy as sa

from langbot.pkg.persistence import resource_urls
from langbot.pkg.persistence.media import MediaReferenceJSON
from langbot.pkg.persistence.postgresql_url import normalize_asyncpg_url
from langbot.pkg.persistence.release_migration import (
    CloudReleaseMigrationConfigurationError,
    DEFAULT_OPERATOR_DSN_ENV,
    _operator_database_url,
)
from langbot.pkg.vector.filter_utils import SUPPORTED_OPS, normalize_filter
from langbot_plugin.skill_store import SkillStore


fast = scaled_settings(derandomize=True, deadline=None, max_examples=100)
short_text = st.text(max_size=24)
json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-100, 100) | st.floats(allow_nan=False, allow_infinity=False) | short_text,
    lambda child: st.lists(child, max_size=3) | st.dictionaries(short_text, child, max_size=3),
    max_leaves=8,
)


@pytest.fixture(scope='module')
def media_table():
    engine = sa.create_engine('sqlite://')
    table = sa.Table('messages', sa.MetaData(), sa.Column('content', MediaReferenceJSON()))
    try:
        with engine.begin() as conn:
            resource_urls.ResourceURL.__table__.create(conn)
            table.create(conn)
        yield engine, table
    finally:
        engine.dispose()


@fast
@given(field=st.sampled_from(sorted(resource_urls.FIELDS)), suffix=short_text, value=json_values)
def test_typed_media_round_trip(media_table, field, suffix, value):
    engine, table = media_table
    url = 'https://example.test/' + suffix
    payload = [{field: url}, {'nested': [{field: url}], 'label': url, 'value': value}]
    with engine.connect() as conn:
        conn.execute(table.insert().values(content=payload))
        stored = json.loads(conn.exec_driver_sql('SELECT content FROM messages').scalar_one())
        reference = stored[0][field]
        assert resource_urls.REFERENCE.fullmatch(reference)
        assert stored[1]['nested'][0][field] == reference
        assert stored[1]['label'] == url
        assert conn.scalar(sa.select(table.c.content)) == payload


@fast
@given(suffix=st.text(alphabet='abcXYZ019', max_size=16), conflicting_tls=st.booleans())
def test_invalid_database_urls_redact_password(suffix, conflicting_tls):
    password = 'FUZZ_DSN_PASSWORD_' + suffix
    url = sa.URL.create(
        'postgresql' if conflicting_tls else 'mysql',
        username='operator',
        password=password,
        host='localhost',
        database='fixture',
        query={'ssl': 'require', 'sslmode': 'disable'} if conflicting_tls else {},
    )
    with pytest.raises(ValueError) as normalized:
        normalize_asyncpg_url(url)
    assert password not in str(normalized.value)
    assert password not in repr(normalized.value)

    config = {'database': {'use': 'postgresql', 'postgresql': {'host': 'localhost'}}}
    for dsn in (url.render_as_string(hide_password=False), f'postgresql://operator:{password}@localhost:noport/db'):
        with pytest.raises(CloudReleaseMigrationConfigurationError) as migrated:
            _operator_database_url(config, environ={DEFAULT_OPERATOR_DSN_ENV: dsn})
        assert password not in str(migrated.value)
        assert password not in repr(migrated.value)


@fast
@given(
    raw=json_values | st.dictionaries(
        short_text, st.dictionaries(st.sampled_from(sorted(SUPPORTED_OPS)), json_values, max_size=2), max_size=3
    )
)
@example(raw=[1])
@example(raw={'file_id': {'$in': ['a', 'b']}, 'count': 2})
def test_filter_normalization(raw):
    try:
        triples = normalize_filter(raw)
    except ValueError:
        if isinstance(raw, dict):
            assert any(isinstance(value, dict) and value.keys() - SUPPORTED_OPS for value in raw.values())
        return
    if not raw:
        assert triples == []
        return
    assert isinstance(triples, list)
    if not isinstance(raw, dict):
        assert all(isinstance(field, str) and op in SUPPORTED_OPS for field, op, _ in triples)
        return
    expected = []
    for field, value in raw.items():
        if isinstance(value, dict):
            assert value.keys() <= SUPPORTED_OPS
            expected.extend((field, operator, operand) for operator, operand in value.items())
        else:
            expected.append((field, '$eq', value))
    assert triples == expected


@fast
@given(content=st.binary(max_size=96), broken_yaml=st.booleans())
def test_invalid_skill_preview_raises_value_error(content, broken_yaml):
    if broken_yaml:
        buf = BytesIO()
        with ZipFile(buf, 'w') as archive:
            archive.writestr('SKILL.md', b'---\nname: [unterminated\ndescription: ' + content.hex().encode() + b'\n---\n')
        data = buf.getvalue()
    else:
        # A truncated local-file record has no end-of-central-directory record.
        data = b'PK\x03\x04' + content.replace(b'PK', b'pk')
    with pytest.raises(ValueError):
        SkillStore().preview_zip_upload(file_bytes=data, filename='fixture.zip')
