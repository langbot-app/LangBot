"""Disposable, per-case storage for the Agent and Workflow file journeys."""

from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
import os
import sqlite3
from urllib.parse import urlsplit
from uuid import uuid4

import boto3
from botocore.config import Config
import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine


async def _execute(url, statement, params=None, *, admin=False):
    engine = create_async_engine(url, isolation_level='AUTOCOMMIT' if admin else 'READ COMMITTED')
    try:
        async with engine.connect() as connection:
            if not admin:
                await connection.execute(sa.text('SET TRANSACTION READ ONLY'))
            result = await connection.execute(sa.text(statement), params or {})
            return result.fetchall() if result.returns_rows else []
    finally:
        await engine.dispose()


def _run(query):
    with asyncio.Runner(loop_factory=asyncio.new_event_loop) as runner:
        return runner.run(query)


class JourneyStorage:
    backend = 'sqlite'

    def configure(self, config):
        assert config['database']['use'] == 'sqlite'

    def rows(self, root, statement):
        path = root / 'data/langbot.db'
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            return db.execute(statement).fetchall()

    def verify_objects(self, child_run_id, input_sha256, output_sha256):
        return {}


class PostgresMinio(JourneyStorage):
    backend = 'postgres-minio'

    def __init__(self):
        admin = sa.engine.make_url(os.environ['LANGBOT_PERSISTENCE_POSTGRES_URL'])
        host = admin.query.get('host', admin.host or '')
        if (
            admin.drivername != 'postgresql+asyncpg'
            or not isinstance(host, str)
            or (host not in ('localhost', '127.0.0.1', '::1') and not host.startswith('/'))
        ):
            raise ValueError('Expected a disposable local PostgreSQL server')
        endpoint = os.environ['LANGBOT_PERSISTENCE_MINIO_ENDPOINT'].rstrip('/')
        address = urlsplit(endpoint)
        if (
            address.scheme not in ('http', 'https')
            or address.hostname not in ('localhost', '127.0.0.1', '::1')
            or address.username
        ):
            raise ValueError('Expected a disposable local MinIO server')
        self.name = 'journey_' + uuid4().hex
        self.bucket = self.name.replace('_', '-')
        self.admin = admin
        self.url = admin.set(database=self.name)
        self.s3 = dict(
            type='s3',
            bucket=self.bucket,
            endpoint_url=endpoint,
            access_key_id=os.environ['LANGBOT_PERSISTENCE_MINIO_ACCESS_KEY'],
            secret_access_key=os.environ['LANGBOT_PERSISTENCE_MINIO_SECRET_KEY'],
        )

    def configure(self, config):
        config['database'] = dict(
            use='postgresql',
            postgresql={
                'url': self.url.render_as_string(hide_password=False),
                'pool_size': 5,
                'max_overflow': 3,
            },
        )
        config['storage'].update(use='persistent', content={'backend': 'journey', 'backends': {'journey': self.s3}})
        config['skills'] = {'persistence': 'database'}

    def rows(self, root, statement):
        def as_cell(value):
            return json.dumps(value) if isinstance(value, (list, dict)) else value

        return [tuple(as_cell(value) for value in row) for row in _run(_execute(self.url, statement))]

    def client(self):
        return boto3.client(
            's3',
            region_name='us-east-1',
            endpoint_url=self.s3['endpoint_url'],
            aws_access_key_id=self.s3['access_key_id'],
            aws_secret_access_key=self.s3['secret_access_key'],
            config=Config(
                connect_timeout=4, read_timeout=10, retries={'max_attempts': 1}, s3={'addressing_style': 'path'}
            ),
        )

    def verify_objects(self, child_run_id, input_sha256, output_sha256):
        """Read the physical objects independently of Core's APIs, attachments and caches."""
        statement = """
            SELECT a.id, a.digest, a.size, a.owner_type, a.owner_id, a.manager_type, a.manager_id,
                   o.backend, o.locator, o.value IS NULL AS external_only, o.digest AS stored_digest,
                   o.size AS stored_size, EXISTS(
                     SELECT 1 FROM artifact_references r WHERE r.workspace_uuid=a.workspace_uuid
                     AND r.artifact_id=a.id AND r.holder_type='principal'
                   ) AS published
            FROM artifacts a JOIN content_objects o ON o.workspace_uuid=a.workspace_uuid AND o.ref=a.content_ref
            JOIN agent_run c ON c.workspace_id=a.workspace_uuid AND c.run_id=:run_id
            WHERE a.deleted_at IS NULL AND (a.digest=:source OR (a.owner_id=:run_id AND a.digest=:result))
        """
        rows = _run(
            _execute(self.url, statement, {'run_id': child_run_id, 'source': input_sha256, 'result': output_sha256})
        )
        facts = {}
        with closing(self.client()) as store:
            for label, digest in [('source', input_sha256), ('published', output_sha256)]:
                [entry] = [row._mapping for row in rows if row.digest == digest]
                if label == 'published':
                    assert entry['owner_type'] == 'run_output' and entry['owner_id'] == child_run_id
                    assert entry['manager_type'] == 'account' and entry['manager_id'] and entry['published']
                assert entry['backend'] == 'journey' and entry['external_only']
                location = entry['locator']
                assert location['bucket'] == self.bucket and location['endpoint_url'] == self.s3['endpoint_url']
                assert location['key'].startswith('content/')
                response = store.get_object(Bucket=self.bucket, Key=location['key'])
                assert response['ContentLength'] == entry['size'] == entry['stored_size']
                with closing(response['Body']) as body:
                    actual = hashlib.sha256(body.read()).hexdigest()
                assert actual == entry['stored_digest'] == digest
                facts[label] = dict(sha256=actual, size=entry['size'], artifact_id=entry['id'])
        return facts


@pytest.fixture
def journey_storage(monkeypatch):
    backend = os.environ.get('LANGBOT_JOURNEY_BACKEND', 'sqlite')
    if backend == 'sqlite':
        yield JourneyStorage()
        return
    if backend != 'postgres-minio':
        pytest.fail('Unsupported LANGBOT_JOURNEY_BACKEND')
    for key in ('DATABASE__USE', 'DATABASE__POSTGRESQL__URL', 'STORAGE__USE', 'STORAGE__CONTENT__BACKEND'):
        monkeypatch.delenv(key, raising=False)
    storage = PostgresMinio()
    # Unique identifiers are generated here, never taken from config or user input.
    _run(_execute(storage.admin, f'CREATE DATABASE "{storage.name}"', admin=True))
    try:
        with closing(storage.client()) as store:
            store.create_bucket(Bucket=storage.bucket)
            try:
                yield storage
            finally:
                for page in store.get_paginator('list_objects_v2').paginate(Bucket=storage.bucket):
                    objects = [{'Key': item['Key']} for item in page.get('Contents', [])]
                    if objects:
                        result = store.delete_objects(Bucket=storage.bucket, Delete={'Objects': objects})
                        assert not result.get('Errors')
                store.delete_bucket(Bucket=storage.bucket)
    finally:
        _run(_execute(storage.admin, f'DROP DATABASE "{storage.name}" WITH (FORCE)', admin=True))
