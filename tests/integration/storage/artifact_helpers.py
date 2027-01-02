"""Shared fixtures and helpers for artifact integration tests."""
# ruff: noqa: F401, F811

from __future__ import annotations

import datetime as dt
import io
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from quart.datastructures import FileStorage

from langbot.pkg.api.authz import permissions_for_role
from langbot.pkg.api.context import PrincipalContext, PrincipalType, RequestContext, WorkspaceContext
from langbot.pkg.api.http.controller.groups.artifacts import ArtifactsRouterGroup
from langbot.pkg.api.http.service.apikey import ApiKeyService
from langbot.pkg.entity.persistence.artifact import Artifact
from langbot.pkg.storage.artifact_publication import ArtifactPublicationService
from langbot.pkg.storage.artifacts import ArtifactService
from tests.integration.skill.test_persistent_skill_replicas import (
    _auth,
    _close_replica,
    _data,
    _select_backend,
    persistence_case,
    replicas,
)

_BODY = b'Artifact persistence: exact bytes \x00\xff\n'


@pytest.fixture
async def artifact_replicas(replicas):
    async def attach(replica):
        if replica.engine.dialect.name == 'sqlite':

            @sa.event.listens_for(replica.engine.sync_engine, 'connect')
            def enable_foreign_keys(connection, _record):
                cursor = connection.cursor()
                cursor.execute('PRAGMA foreign_keys=ON')
                cursor.close()

            async with replica.engine.connect() as connection:
                await connection.execute(sa.text('PRAGMA foreign_keys=ON'))
        replica.app.artifact_service = ArtifactService(replica.app)
        replica.app.artifact_publication_service = ArtifactPublicationService(replica.app)
        replica.app.apikey_service = ApiKeyService(replica.app)
        await ArtifactsRouterGroup(replica.app, replica.client.app).initialize()
        if replicas.minio:
            _select_backend(replica, 'archive')
        return replica

    async def create(name):
        return await attach(await replicas.create(name))

    a = await attach(replicas.b)
    b = await create('artifact-core-b')
    account = await a.app.user_service.get_authenticated_account(replicas.token)
    context = RequestContext(
        instance_uuid=a.context.instance_uuid,
        placement_generation=a.context.placement_generation,
        request_id='artifact-test',
        auth_type='user_token',
        principal=PrincipalContext(PrincipalType.ACCOUNT, account_uuid=account.uuid),
        workspace=WorkspaceContext(
            workspace_uuid=a.context.workspace_uuid,
            membership_uuid=None,
            role='owner',
            permissions=permissions_for_role('owner'),
        ),
    )
    return SimpleNamespace(
        a=a,
        b=b,
        context=context,
        headers=_auth(replicas.token, a.context.workspace_uuid),
        create=create,
        minio=replicas.minio,
    )


async def _upload(case, name='report.bin', body=_BODY):
    return await _data(
        await case.a.client.post(
            '/api/v1/artifacts',
            headers=case.headers,
            files={'file': FileStorage(io.BytesIO(body), filename=name, content_type='application/octet-stream')},
        )
    )


async def _expire(replica, context, artifact_id):
    async with replica.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        await uow.execute(
            sa.update(Artifact)
            .where(Artifact.workspace_uuid == context.workspace_uuid, Artifact.id == artifact_id)
            .values(expires_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=1))
        )


async def _content_ref(replica, context, artifact_id):
    async with replica.app.persistence_mgr.tenant_uow(context.workspace_uuid) as uow:
        return (
            await uow.execute(
                sa.select(Artifact.content_ref).where(
                    Artifact.workspace_uuid == context.workspace_uuid, Artifact.id == artifact_id
                )
            )
        ).scalar_one()
