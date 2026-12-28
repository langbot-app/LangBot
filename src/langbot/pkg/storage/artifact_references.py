"""Reference lifetime rules shared by legacy content aliases and Artifact holders."""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Literal

import sqlalchemy as sa

from ..entity.persistence.artifact import Artifact, ArtifactReference
from ..entity.persistence.content import ContentAlias
from ..persistence.dialect import reserve_write_lock

MAX_INPUT_FILES = 20
DEFAULT_TTL_SECONDS = 86400
KNOWLEDGE_IMAGE = 'knowledge_image'
RETIRED_IMAGE = 'retired_knowledge_image'
READ_LEASE_SECONDS = 120


@dataclass(frozen=True, slots=True)
class InputHold:
    """A trusted pre-run holder. The same ID may belong to independent lifetimes."""

    kind: Literal['queued_input', 'task_input']
    holder_id: str

    def __post_init__(self):
        if self.kind not in ('queued_input', 'task_input') or not isinstance(self.holder_id, str) or not self.holder_id:
            raise ValueError('Expected a task or queue input holder')

    @classmethod
    def queued(cls, run_id: str) -> InputHold:
        return cls('queued_input', run_id)

    @classmethod
    def task(cls, task_id: str) -> InputHold:
        return cls('task_input', task_id)

    def predicates(self, workspace):
        return (
            ArtifactReference.workspace_uuid == workspace,
            ArtifactReference.holder_type == self.kind,
            ArtifactReference.holder_id == self.holder_id,
        )


def utc_now():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def durable_references(workspace, artifact_id):
    """Only durable holders prevent the release grace period from starting."""
    return sa.select(ArtifactReference.artifact_id).where(
        ArtifactReference.workspace_uuid == workspace,
        ArtifactReference.artifact_id == artifact_id,
        ArtifactReference.holder_type.not_in(('read_lease', 'run_input')),
    )


async def expire_unheld(uow, workspace, ids):
    """Start one grace period after removing the last durable hold on locked assets."""
    if ids:
        await uow.execute(
            sa.update(Artifact)
            .where(
                Artifact.workspace_uuid == workspace,
                Artifact.id.in_(ids),
                Artifact.expires_at.is_(None),
                ~durable_references(workspace, Artifact.id).exists(),
            )
            .values(expires_at=utc_now() + dt.timedelta(seconds=DEFAULT_TTL_SECONDS))
        )


async def lock_referenced_artifacts(uow, manager, workspace, pins):
    """Serialize reference removal with binding, retention and GC."""
    await reserve_write_lock(uow, manager, Artifact, Artifact.workspace_uuid == workspace, Artifact.id == '')
    locked = await uow.execute(
        sa.select(Artifact.id)
        .where(
            Artifact.workspace_uuid == workspace,
            Artifact.id.in_(sa.select(ArtifactReference.artifact_id).where(*pins)),
        )
        .order_by(Artifact.id)
        .with_for_update()
    )
    return locked.scalars().all()


async def consume_aliases(manager, workspace, targets: dict[str, str | None], *, lease=None):
    """Drop the listed keys or exchange exact key-to-asset pairs for an owner-checked lease."""
    keys = list(targets)
    if len(keys) > MAX_INPUT_FILES or any(not isinstance(key, str) or not key for key in keys):
        raise ValueError(f'Expected at most {MAX_INPUT_FILES} distinct storage keys')
    aliases = (
        ArtifactReference.workspace_uuid == workspace,
        ArtifactReference.holder_type == 'legacy_alias',
        ArtifactReference.holder_id.in_(keys),
    )
    remove = sa.delete(ContentAlias).where(ContentAlias.workspace_uuid == workspace, ContentAlias.key.in_(keys))
    async with manager.tenant_uow(workspace) as uow:
        ids = await lock_referenced_artifacts(uow, manager, workspace, aliases)
        if lease is not None:
            lease_id, owner = lease
            if set(ids) != set(targets.values()):
                raise FileNotFoundError('Resource not found')
            pairs = list(targets.items())
            moved = await uow.execute(
                sa.update(ArtifactReference)
                .where(*aliases, sa.tuple_(ArtifactReference.holder_id, ArtifactReference.artifact_id).in_(pairs))
                .values(
                    holder_type='read_lease',
                    holder_id=lease_id,
                    expires_at=utc_now() + dt.timedelta(seconds=READ_LEASE_SECONDS),
                )
            )
            if moved.rowcount != len(keys):
                raise FileNotFoundError('Resource not found')
            # A replacement may point the same key at different content. Both
            # the pin and the exact key/content relation must match or roll back.
            remove = remove.where(
                sa.exists(
                    sa.select(Artifact.id)
                    .where(
                        Artifact.workspace_uuid == workspace,
                        Artifact.owner_type == owner[0],
                        Artifact.owner_id == owner[1],
                        Artifact.content_ref == ContentAlias.content_ref,
                        sa.tuple_(ContentAlias.key, Artifact.id).in_(pairs),
                    )
                    .correlate(ContentAlias)
                )
            )
        elif ids:
            await uow.execute(sa.delete(ArtifactReference).where(*aliases, ArtifactReference.artifact_id.in_(ids)))
        await expire_unheld(uow, workspace, ids)
        deleted = await uow.execute(remove)
        if lease is not None and deleted.rowcount != len(keys):
            raise FileNotFoundError('Resource not found')
