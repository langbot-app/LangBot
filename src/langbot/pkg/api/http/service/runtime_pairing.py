"""Account-managed runtimes. Keep the online socket separate from persistent identity."""

from __future__ import annotations

import datetime as dt
import re
import secrets
import uuid

import sqlalchemy as sa

from ....agent.runner.runtime_access import account, can_select, runtime_node
from ....agent.runner.runtime_catalog import harness_catalog
from ....agent.runner.runtime_options import selection, supports_options
from ....entity.persistence.agent import Agent
from ....entity.persistence.apikey import ApiKey, ApiKeyStatus
from ....entity.persistence.execution_runtime import ExecutionRuntime as Machine
from ....entity.persistence.pipeline import LegacyPipeline
from ..authz import Permission, PermissionDeniedError, has_permission, require_permission
from .apikey import ApiKeyService

PAIR_TTL = 300


def _name(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64 or not value.strip().isprintable():
        raise ValueError('Invalid runtime name')
    return value.strip()


def _shared(value):
    if type(value) is not bool:
        raise ValueError('Invalid sharing setting')
    return value


def _slot(workspace, node):
    return sa.and_(Machine.workspace_uuid == workspace, Machine.runtime_id == node)


def _credential(workspace, node):
    return sa.and_(ApiKey.workspace_uuid == workspace, ApiKey.runtime_id == node)


def _state(machine, key, online):
    if machine.paired:
        if not key or key.status == ApiKeyStatus.REVOKED:
            return 'revoked'
        if key.expires_at is not None:
            return 'expired' if key.expires_at <= ApiKeyService._utcnow() else 'pending'
    return 'online' if online else 'offline'


def _can_manage(context, machine):
    return bool(
        account(context)
        and machine.paired
        and (
            machine.owner_uuid == account(context)
            or (machine.shared and has_permission(context, Permission.API_KEY_MANAGE))
        )
    )


async def _bindings(uow, workspace, nodes):
    """Read just the selected IDs, never return configs, tokens or inactive runner drafts."""
    result = {node: {'agents': [], 'pipelines': []} for node in nodes}
    if not result:
        return result
    for kind, model, selector in (
        ('agents', Agent, Agent.config['runner']['id'].as_string()),
        ('pipelines', LegacyPipeline, LegacyPipeline.config['ai']['runner']['id'].as_string()),
    ):
        rows = await uow.execute(
            sa.select(model.uuid, model.name, selector)
            .where(model.workspace_uuid == workspace, selector.like('runtime:%'))
            .order_by(model.name, model.uuid)
        )
        for uid, name, runner in rows:
            node = runtime_node(runner)
            if node in result:
                result[node][kind].append({'uuid': uid, 'name': name})
    return result


class RuntimePairing:
    def __init__(self, ap):
        self.ap = ap
        self.db = ap.persistence_mgr

    async def issue(self, context, body):
        require_permission(context, Permission.RUNTIME_OPERATE)
        owner = account(context)
        if not owner:
            raise PermissionDeniedError(Permission.RUNTIME_OPERATE.value)
        if set(body) - {'name', 'shared'}:
            raise ValueError('Unexpected runtime field')
        name, shared = _name(body.get('name')), _shared(body.get('shared', False))
        # Clients choose a label, never a routing identity. A new machine cannot
        # adopt any previous machine's Agent bindings by reusing its name.
        node = 'rt-' + uuid.uuid4().hex
        code = 'lbp_' + secrets.token_urlsafe(24)
        now = ApiKeyService._utcnow()
        workspace = context.workspace_uuid
        async with self.db.tenant_uow(workspace) as uow:
            await uow.execute(
                sa.insert(Machine).values(
                    workspace_uuid=workspace,
                    runtime_id=node,
                    name=name,
                    paired=True,
                    owner_uuid=owner,
                    shared=shared,
                    inventory={},
                )
            )
            await uow.execute(
                sa.insert(ApiKey).values(
                    workspace_uuid=workspace,
                    runtime_id=node,
                    uuid=str(uuid.uuid4()),
                    name=f'lbctl/{node}',
                    key_hash=ApiKeyService._hash_secret(code),
                    scopes=[Permission.RUNTIME_OPERATE.value],
                    created_by_account_uuid=owner,
                    status=ApiKeyStatus.ACTIVE.value,
                    expires_at=now + dt.timedelta(seconds=PAIR_TTL),
                )
            )
        return {'runtime_id': node, 'code': code, 'expires_in': PAIR_TTL}

    async def exchange(self, code):
        if not re.fullmatch(r'lbp_[A-Za-z0-9_-]{32}', code):
            return None
        fingerprint = ApiKeyService._hash_secret(code)
        key = await self.ap.apikey_service.discover_key(fingerprint)
        if not key or not key.runtime_id:
            return None
        workspace, node = key.workspace_uuid, key.runtime_id
        credential = 'lbd_' + secrets.token_urlsafe(32)
        await self.ap.workspace_service.get_execution_binding(workspace)
        async with self.db.tenant_uow(workspace) as uow:
            if not await self.ap.apikey_service.runtime_owner_active(uow, workspace, key.created_by_account_uuid):
                return None
            # Exactly one exchange can consume the still-live invitation.
            result = await uow.execute(
                sa.update(ApiKey)
                .where(
                    _credential(workspace, node),
                    ApiKey.key_hash == fingerprint,
                    ApiKey.status == ApiKeyStatus.ACTIVE.value,
                    ApiKey.expires_at > ApiKeyService._utcnow(),
                )
                .values(key_hash=ApiKeyService._hash_secret(credential), expires_at=None)
                .returning(ApiKey.id)
            )
            if result.scalar_one_or_none() is None:
                return None
        return {'runtime_id': node, 'workspace_id': workspace, 'credential': credential}

    async def revoke(self, context, node, *, pending=False):
        workspace = context.workspace_uuid
        async with self.db.tenant_uow(workspace) as uow:
            machine = await uow.session.scalar(sa.select(Machine).where(_slot(workspace, node)))
            if not machine or not _can_manage(context, machine) or (pending and machine.owner_uuid != account(context)):
                return False
            # An old dialog closing must never revoke a successfully paired machine.
            condition = ApiKey.expires_at.is_not(None) if pending else ApiKey.expires_at.is_(None)
            result = await uow.execute(
                sa.update(ApiKey)
                .where(_credential(workspace, node), ApiKey.status == ApiKeyStatus.ACTIVE.value, condition)
                .values(status=ApiKeyStatus.REVOKED.value)
                .returning(ApiKey.id)
            )
            if result.scalar_one_or_none() is None:
                return False
            if pending:
                await uow.execute(sa.delete(ApiKey).where(_credential(workspace, node)))
                await uow.execute(sa.delete(Machine).where(_slot(workspace, node)))
            return True

    async def edit(self, context, node, body):
        workspace = context.workspace_uuid
        if not body or set(body) - {'name', 'shared'}:
            raise ValueError('Invalid runtime changes')
        fields = {}
        if 'name' in body:
            fields['name'] = _name(body['name'])
        if 'shared' in body:
            fields['shared'] = _shared(body['shared'])
        async with self.db.tenant_uow(workspace) as uow:
            machine = await uow.session.scalar(sa.select(Machine).where(_slot(workspace, node)))
            if not account(context) or not machine or not machine.paired or machine.owner_uuid != account(context):
                return False
            if machine.shared and fields.get('shared') is False:
                bound = await _bindings(uow, workspace, [node])
                if any(bound[node].values()):
                    return None
            await uow.execute(sa.update(Machine).where(_slot(workspace, node)).values(**fields))
            return True

    async def register(self, identity, peer):
        workspace, node = identity.workspace_uuid, peer.runtime_id
        values = dict(
            last_seen=ApiKeyService._utcnow(),
            inventory={
                'harnesses': list(peer.harnesses),
                'detected': list(peer.detected),
                'missing_adapters': list(peer.missing_adapters),
                'lbctl_version': peer.lbctl_version,
            },
        )
        async with self.db.tenant_uow(workspace) as uow:
            machine = await uow.session.scalar(sa.select(Machine).where(_slot(workspace, node)))
            if machine is None:
                if peer.paired:
                    raise PermissionError('Unknown runtime')
                await uow.execute(
                    sa.insert(Machine).values(
                        workspace_uuid=workspace, runtime_id=node, paired=False, shared=True, name=node, **values
                    )
                )
            elif machine.paired != peer.paired:
                raise PermissionError('Reserved runtime identity')
            else:
                await uow.execute(sa.update(Machine).where(_slot(workspace, node)).values(**values))

    async def disconnected(self, identity, peer):
        async with self.db.tenant_uow(identity.workspace_uuid) as uow:
            await uow.execute(
                sa.update(Machine)
                .where(_slot(identity.workspace_uuid, peer.runtime_id))
                .values(last_seen=ApiKeyService._utcnow())
            )

    async def options(self, context, node, body, gateway):
        """The caller selects a declared ID. Only Core supplies an approved launch spec."""
        require_permission(context, Permission.RUNTIME_OPERATE)
        if not account(context):
            raise PermissionDeniedError(Permission.RUNTIME_OPERATE.value)
        harness = body.get('harness')
        if not isinstance(harness, str):
            raise ValueError('Invalid harness ID')
        filters = selection(harness, {k: v for k, v in body.items() if k != 'harness'}, discovering=True)
        peer = gateway.connections(context).get(node)
        spec = harness_catalog().get(harness)
        if not peer or not spec or not supports_options(spec) or harness not in peer.harnesses:
            return None

        async def visible():
            async with self.db.tenant_uow(context.workspace_uuid) as uow:
                machine = await uow.session.scalar(sa.select(Machine).where(_slot(context.workspace_uuid, node)))
                return machine is not None and can_select(context, machine)

        if not await visible():
            return None
        result = await gateway.discover(peer, spec, filters)
        # The owner may have made this device private while the CLI queried the provider.
        return result if await visible() else None

    async def devices(self, context, gateway):
        workspace = context.workspace_uuid
        live = gateway.connections(context)
        async with self.db.tenant_uow(workspace) as uow:
            query = (
                sa.select(Machine, ApiKey)
                .outerjoin(ApiKey, _credential(workspace, Machine.runtime_id))
                # Keep the ownership record to fence the previous routing ID, but
                # disconnected credentials no longer represent manageable devices.
                .where(
                    Machine.workspace_uuid == workspace,
                    sa.or_(Machine.paired.is_(False), ApiKey.status == ApiKeyStatus.ACTIVE.value),
                )
                .order_by(Machine.name, Machine.runtime_id)
            )
            items = []
            for machine, key in (await uow.execute(query)).all():
                if not can_select(context, machine):
                    continue
                node = machine.runtime_id
                mine = bool(account(context) and machine.owner_uuid == account(context))
                state = _state(machine, key, node in live)
                if state in ('pending', 'expired') and not mine:
                    continue
                items.append(
                    dict(
                        runtime_id=node,
                        name=machine.name,
                        paired=machine.paired,
                        online=state == 'online',
                        mine=mine,
                        shared=machine.shared,
                        manageable=_can_manage(context, machine)
                        and has_permission(context, Permission.RUNTIME_OPERATE),
                        last_seen=machine.last_seen.replace(tzinfo=dt.UTC).isoformat() if machine.last_seen else None,
                        status=state,
                        active_runs=gateway.active_runs(context, node),
                        **{
                            **dict(lbctl_version='', harnesses=[], detected=[], missing_adapters=[]),
                            **(machine.inventory or {}),
                        },
                    )
                )
            bindings = await _bindings(uow, workspace, [item['runtime_id'] for item in items])
        for item in items:
            item.update(bindings[item['runtime_id']])
        return items
