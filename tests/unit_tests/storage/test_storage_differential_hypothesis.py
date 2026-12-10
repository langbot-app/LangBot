"""Compare the built-in providers with an independent object map."""

import json
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ClientError
from hypothesis import example, given, strategies as st
from tests.utils.hypothesis_profiles import scaled_settings
from moto import mock_aws
import pytest
import sqlalchemy as sa

from langbot.pkg.storage import inline_media_cleanup as cleanup
from langbot.pkg.storage.mgr import StorageMgr
from langbot.pkg.storage.providers import localstorage
from langbot.pkg.storage.providers.s3storage import S3StorageProvider
from tests.unit_tests.storage import test_inline_media_cleanup as history


application = history.application
KEYS = ('file', '组/雪', 'group/file')
ACTIONS = st.tuples(
    st.sampled_from(('save', 'load', 'exists', 'delete', 'list')), st.sampled_from(KEYS), st.binary(max_size=32)
)


def s3_provider(region='us-east-1'):
    config = {'bucket': 'differential', 'region': region, 'access_key_id': 'testing', 'secret_access_key': 'testing'}
    return S3StorageProvider(
        SimpleNamespace(
            instance_config=SimpleNamespace(data={'storage': {'s3': config}}), logger=logging.getLogger(__name__)
        )
    )


def assert_inventory(root, s3, model):
    local_keys = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}
    response = s3.s3_client.list_objects_v2(Bucket=s3.bucket_name)
    assert local_keys == {item['Key'] for item in response.get('Contents', [])} == model.keys()


@pytest.mark.asyncio
@scaled_settings(max_examples=24, deadline=None)
@given(st.lists(ACTIONS, min_size=1, max_size=16))
@example(
    [
        ('save', '组/雪', b''),
        ('save', '组/雪', b'\xff'),
        ('load', '组/雪', b''),
        ('list', 'file', b''),
        ('delete', '组/雪', b''),
        ('load', '组/雪', b''),
    ]
)
async def test_object_sequences(actions):
    with TemporaryDirectory() as directory, patch.object(localstorage, 'LOCAL_STORAGE_PATH', directory), mock_aws():
        root = Path(directory)
        local = localstorage.LocalStorageProvider(None)
        s3 = s3_provider()
        await s3.initialize()
        model = {}
        try:
            for operation, key, value in actions:
                if operation == 'save':
                    await local.save(key, value)
                    await s3.save(key, value)
                    model[key] = value
                elif operation == 'delete':
                    if key in model:
                        await local.delete(key)
                        del model[key]
                    else:
                        with pytest.raises(FileNotFoundError):
                            await local.delete(key)
                    await s3.delete(key)
                elif operation == 'load' and key not in model:
                    with pytest.raises(FileNotFoundError):
                        await local.load(key)
                    with pytest.raises(ClientError) as missing:
                        await s3.load(key)
                    assert missing.value.response['Error']['Code'] == 'NoSuchKey'
                elif operation == 'list':
                    assert_inventory(root, s3, model)
                assert await local.exists(key) == await s3.exists(key) == (key in model)
                if key in model:
                    assert await local.load(key) == await s3.load(key) == model[key]
                    if len(model[key]) > 1:
                        for backend in (local, s3):
                            with pytest.raises(ValueError, match='1-byte read limit'):
                                await backend.load_bounded(key, max_bytes=1)
            assert_inventory(root, s3, model)
            for key, expected in model.items():
                assert await local.load(key) == await s3.load(key) == expected
        finally:
            await s3.shutdown()


@pytest.mark.parametrize('key', ['../file', '/file', 'a\x00file'])
def test_raw_local_key_validation_rejects_out_of_root_or_nul(tmp_path, key):
    with pytest.raises(ValueError):
        localstorage._safe_resolve(str(tmp_path), key)


@pytest.mark.asyncio
async def test_adversarial_logical_keys_remain_distinct_on_both_backends(tmp_path, monkeypatch):
    monkeypatch.setattr(localstorage, 'LOCAL_STORAGE_PATH', str(tmp_path))
    keys = ('../file', r'a\file', 'a\x00file', '/file', '双/雪', 'a//file', 'a/file', 'file')
    with mock_aws():
        s3 = s3_provider()
        await s3.initialize()
        local = localstorage.LocalStorageProvider(None)
        model = {}
        try:
            for logical in keys:
                key = StorageMgr.scoped_object_key(history.CONTEXT, owner_type='upload', owner='owner', key=logical)
                assert key not in model
                assert all(component not in ('', '.', '..') for component in key.split('/'))
                model[key] = logical.encode()
                await local.save(key, model[key])
                await s3.save(key, model[key])
            assert_inventory(tmp_path, s3, model)
            for key, value in model.items():
                assert await local.load(key) == await s3.load(key) == value
        finally:
            await s3.shutdown()


@pytest.mark.asyncio
async def test_create_bucket_in_configured_region():
    with mock_aws():
        s3 = s3_provider('eu-west-1')
        try:
            await s3.initialize()
            result = s3.s3_client.get_bucket_location(Bucket=s3.bucket_name)
            assert result['LocationConstraint'] == 'eu-west-1'
        finally:
            await s3.shutdown()


@pytest.mark.asyncio
async def test_cleanup_cursor_failure_rolls_back_payload_and_retries(application, monkeypatch):
    model = history.AgentRunEvent
    field = await history.insert_record(application, model, 1)
    await history.insert_record(application, model, 2)
    manager = application.persistence_mgr
    # The second event has no surviving parent to establish its workspace.
    await manager.execute_async(sa.delete(history.AgentRun).where(history.AgentRun.run_id == 'parent-2'))
    execute = manager.execute_async

    async def fail_cursor(statement, *args, **kwargs):
        if isinstance(statement, sa.sql.dml.Insert) and statement.table.name == history.WorkspaceMetadata.__tablename__:
            raise RuntimeError('cursor write failed')
        return await execute(statement, *args, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(manager, 'execute_async', fail_cursor)
        with pytest.raises(RuntimeError, match='cursor write failed'):
            await cleanup.cleanup_inline_media(application, history.CONTEXT, 30)
    assert await history.read_record(application, model, 1, field) == history.PAYLOAD
    assert await cleanup.cleanup_inline_media(application, history.CONTEXT, 30) == 1
    payload = json.loads(await history.read_record(application, model, 1, field))
    assert payload['content'][-1] == json.loads(history.PAYLOAD)['content'][-1]
    assert payload['content'][1]['base64'] is None
    assert await history.read_record(application, model, 2, field) == history.PAYLOAD
    assert await cleanup.cleanup_inline_media(application, history.CONTEXT, 30) == 0
