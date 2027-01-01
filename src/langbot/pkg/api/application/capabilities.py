"""Host capabilities behind ExecutionAPI operations, shared by every kind of caller.

Plugin actions and workflow steps differ in how they are authorized. What an
operation does once it is allowed lives here, so both do the same thing. Scope
comes from the trusted execution context; errors meant for callers are
``CapabilityError``.
"""

from __future__ import annotations

import asyncio
import base64
import typing

import pydantic
import sqlalchemy
from langbot_plugin.api.entities.builtin.platform.message import MessageChain
from langbot_plugin.api.entities.builtin.provider.message import Message

from ...entity.persistence.bot import Bot
from ...entity.persistence.bstorage import BinaryStorage
from ...entity.persistence.model import EmbeddingModel, LLMModel, RerankModel
from ...persistence.dialect import upsert_insert
from ...rag.knowledge import vision

DEFAULT_STORAGE_VALUE_BYTES = 10 * 1024 * 1024
HARD_MAX_STORAGE_VALUE_BYTES = 64 * 1024 * 1024
MAX_RERANK_DOCUMENTS = 64


class CapabilityError(ValueError):
    """What was asked for is not available to this caller."""


def plain(value: typing.Any) -> typing.Any:
    """What an adapter, tool or service returned, as plain JSON values."""
    if isinstance(value, pydantic.BaseModel):
        return value.model_dump(mode='json', serialize_as_any=True, exclude={'source_platform_object'})
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()}
    if isinstance(value, bytes):
        return base64.b64encode(value).decode('utf-8')
    return value


def merge_model_extra_args(model: typing.Any, call_extra_args: typing.Any, *, llm_policy: bool = False) -> dict:
    """Merge persisted model extra_args with the ones of this call."""
    merged: dict[str, typing.Any] = {}
    model_extra_args = getattr(getattr(model, 'model_entity', None), 'extra_args', None)
    if isinstance(model_extra_args, dict):
        merged.update(model_extra_args)
    if llm_policy:
        # RuntimeProvider resolves model and call policy layers independently.
        # Flattening them here makes a model request_policy.retries override a
        # caller's legacy num_retries=0 (and similarly hides timeout overrides).
        for key in ('request_policy', 'num_retries', 'max_retries', 'timeout'):
            merged.pop(key, None)
    if isinstance(call_extra_args, dict):
        merged.update(call_extra_args)
    return merged


def _owned(model, context) -> bool:
    owner = getattr(getattr(model, 'model_entity', None), 'workspace_uuid', None)
    return owner in (None, context.workspace_uuid)


async def llm_model(ap, context, model_uuid: str):
    error = f'LLM model with llm_model_uuid {model_uuid} not found'
    try:
        model = await ap.model_mgr.get_model_by_uuid(context, model_uuid)
    except ValueError as exc:
        raise CapabilityError(error) from exc
    if not _owned(model, context):
        raise CapabilityError(error)
    return model


async def invoke_llm(ap, context, model, messages, *, query=None, funcs=(), extra_args=None, remove_think=False):
    """Call a model from ``llm_model``; returns what its provider returned."""
    return await model.provider.invoke_llm(
        query=query,
        model=model,
        messages=[Message.model_validate(message) for message in messages],
        funcs=list(funcs),
        extra_args=merge_model_extra_args(model, extra_args, llm_policy=True),
        remove_think=remove_think,
        execution_context=context,
    )


async def _exists(ap, model, workspace_uuid: str, uuid: str) -> bool:
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(model.uuid)
        .select_from(model)
        .where(model.workspace_uuid == workspace_uuid)
        .where(model.uuid == uuid)
        .limit(1)
    )
    return result.first() is not None


async def _special_model(ap, context, entity, kind: str, uuid: str):
    error = f'{kind.capitalize()} model with {kind}_model_uuid {uuid} not found'
    if not await _exists(ap, entity, context.workspace_uuid, uuid):
        raise CapabilityError(error)
    try:
        model = await getattr(ap.model_mgr, f'get_{kind}_model_by_uuid')(context, uuid)
    except ValueError as exc:
        raise CapabilityError(error) from exc
    if not _owned(model, context):
        raise CapabilityError(error)
    return model


async def embedding_model(ap, context, uuid: str):
    return await _special_model(ap, context, EmbeddingModel, 'embedding', uuid)


async def rerank_model(ap, context, uuid: str):
    return await _special_model(ap, context, RerankModel, 'rerank', uuid)


async def invoke_embedding(context, model, texts: list[str]):
    return await model.provider.invoke_embedding(model, texts, execution_context=context)


async def invoke_rerank(context, model, query: str, documents: list[str], *, top_k=None, extra_args=None) -> list:
    submitted = documents[:MAX_RERANK_DOCUMENTS]
    scores = await model.provider.invoke_rerank(
        model=model,
        query=query,
        documents=submitted,
        extra_args=merge_model_extra_args(model, extra_args or {}),
        execution_context=context,
    )
    # Stable sorting keeps the first highest-scoring vote for each document.
    best = {}
    for item in sorted(scores, key=lambda item: item.get('relevance_score', 0), reverse=True):
        index = item.get('index')
        if type(index) is int and 0 <= index < len(submitted):
            best.setdefault(index, item)
    scored = list(best.values())
    return scored if top_k is None else scored[: int(top_k)]


async def list_llm_models(ap, context) -> list[str]:
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(LLMModel.uuid).where(LLMModel.workspace_uuid == context.workspace_uuid)
    )
    return list(result.scalars().all())


async def list_bots(ap, context) -> list[dict]:
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(Bot).where(Bot.workspace_uuid == context.workspace_uuid)
    )
    return [ap.persistence_mgr.serialize_model(Bot, bot, ['adapter_config']) for bot in result.all()]


async def list_knowledge_bases(ap, context) -> list[dict]:
    return [
        {'uuid': kb['uuid'], 'name': kb['name'], 'description': kb.get('description') or ''}
        for kb in await ap.rag_mgr.get_all_knowledge_base_details(context)
    ]


async def knowledge_base(ap, context, uuid: str):
    kb = await ap.rag_mgr.get_knowledge_base_by_uuid(context, uuid)
    if not kb:
        raise CapabilityError(f'Knowledge base {uuid} not found')
    return kb


async def retrieve_passages(ap, execution, kb, kb_id, query, query_text, top_k, filters, run_id):
    """Use the same request scope, notifications and image evidence for automatic and tool searches."""
    from ...pipeline.activity import activity_enabled, notify_activity
    from ...telemetry import features as telemetry_features

    settings = {
        'top_k': top_k,
        'filters': filters,
    }
    if query is not None:
        session_name = f'{query.session.launcher_type.value}_{query.session.launcher_id}'
        settings.update(
            {
                'session_name': session_name,
                'bot_uuid': query.bot_uuid or '',
                'sender_id': str(query.sender_id),
            }
        )
    telemetry_features.increment(ap, 'kb', 'retrievals', query=query, execution_id=run_id or '')

    if activity_enabled(query, 'knowledge'):
        await notify_activity(
            ap,
            query,
            'knowledge',
            kb.get_name(),
            source='plugin',
            source_name=kb.get_knowledge_engine_plugin_id(),
        )
    entries = await kb.retrieve(
        execution,
        query_text,
        settings=settings,
    )
    results = [entry.model_dump(mode='json') for entry in entries]
    vision.remember_hits(query, kb_id, results)
    return results


async def read_passages(execution, kb, kb_id, query, selection):
    result = await kb.read_passages(execution, **selection)
    vision.remember_page(query, kb_id, result)
    return result


async def running_bot(ap, context, bot_uuid: str):
    bot = await ap.platform_mgr.get_bot_by_uuid(context, bot_uuid)
    if bot is None:
        raise CapabilityError(f'Bot with bot_uuid {bot_uuid} not found')
    return bot


async def call_platform_api(ap, context, bot_uuid: str, action: str, params: dict):
    """Call one platform API of a running bot; the adapter's own errors pass through."""
    bot = await running_bot(ap, context, bot_uuid)
    if action not in bot.adapter.get_supported_apis():
        raise CapabilityError(f'Platform API {action} is not supported by bot {bot_uuid}')
    if action == 'call_platform_api':
        result = await bot.adapter.call_platform_api(params['action'], params.get('params') or {})
    else:
        function = getattr(bot.adapter, action, None)
        if function is None:
            raise CapabilityError(f'Platform API {action} is declared but not implemented by bot {bot_uuid}')
        if isinstance(params.get('new_content'), list):
            params = {**params, 'new_content': MessageChain.model_validate(params['new_content'])}
        result = await function(**params)
    if isinstance(result, pydantic.BaseModel) and hasattr(result, 'bot_uuid') and not result.bot_uuid:
        result.bot_uuid = bot_uuid
    return result


# Binary storage. Owners are resolved by the caller from its trusted identity.


def storage_value_limit(ap) -> int:
    configured = (
        ap.instance_config.data.get('plugin', {})
        .get('binary_storage', {})
        .get('max_value_bytes', DEFAULT_STORAGE_VALUE_BYTES)
    )
    try:
        configured = int(configured)
    except (TypeError, ValueError):
        configured = DEFAULT_STORAGE_VALUE_BYTES
    if configured < 0:
        configured = DEFAULT_STORAGE_VALUE_BYTES
    return min(configured, HARD_MAX_STORAGE_VALUE_BYTES)


def _storage_keys(context, owner_type: str, owner: str, key: str) -> tuple[str, str]:
    """The canonical key, and the pre-tenancy one of rows already scoped to this Workspace."""
    # Import lazily: StorageMgr references the Application type, whose
    # module wires the plugin connector during startup.
    from ...storage.mgr import StorageMgr

    legacy_owner = context.workspace_uuid if owner_type == 'workspace' else owner
    return (
        StorageMgr.canonical_binary_storage_key(context, owner_type=owner_type, owner=owner, key=key),
        f'{owner_type}:{legacy_owner}:{key}',
    )


def _stored(statement, context, unique_key: str, owner: tuple[str, str, str] | None = None):
    statement = statement.where(BinaryStorage.workspace_uuid == context.workspace_uuid).where(
        BinaryStorage.unique_key == unique_key
    )
    if owner is not None:
        owner_type, owner_id, key = owner
        statement = (
            statement.where(BinaryStorage.key == key)
            .where(BinaryStorage.owner_type == owner_type)
            .where(BinaryStorage.owner == owner_id)
        )
    return statement


async def storage_set(ap, context, owner_type: str, owner: str, key: str, value_base64: str) -> None:
    unique_key, legacy_key = _storage_keys(context, owner_type, owner, key)
    limit = storage_value_limit(ap)
    if len(value_base64) > 4 * ((limit + 2) // 3) + 4:
        raise CapabilityError(f'Binary storage value exceeds the {limit}-byte limit')
    try:
        value = await asyncio.to_thread(base64.b64decode, value_base64, validate=True)
    except ValueError as exc:
        raise CapabilityError('Invalid Base64 storage value') from exc
    if len(value) > limit:
        raise CapabilityError(f'Binary storage value exceeds limit ({len(value)} > {limit} bytes)')
    db = ap.persistence_mgr.execute_async
    identity = (owner_type, owner, key)
    update = sqlalchemy.update(BinaryStorage)
    if (await db(_stored(sqlalchemy.select(BinaryStorage), context, unique_key))).first() is not None:
        await db(_stored(update, context, unique_key, identity).values(value=value))
        return
    if (await db(_stored(sqlalchemy.select(BinaryStorage), context, legacy_key, identity))).first() is not None:
        moved = await db(_stored(update, context, legacy_key, identity).values(unique_key=unique_key, value=value))
        if moved.rowcount:
            return
        written = await db(_stored(update, context, unique_key, identity).values(value=value))
        if written.rowcount:
            return
    await db(
        upsert_insert(ap.persistence_mgr, BinaryStorage)
        .values(
            workspace_uuid=context.workspace_uuid,
            unique_key=unique_key,
            key=key,
            owner_type=owner_type,
            owner=owner,
            value=value,
        )
        .on_conflict_do_update(index_elements=['workspace_uuid', 'unique_key'], set_={'value': value})
    )


async def storage_get(ap, context, owner_type: str, owner: str, key: str) -> bytes | None:
    unique_key, legacy_key = _storage_keys(context, owner_type, owner, key)
    db = ap.persistence_mgr.execute_async
    select = sqlalchemy.select(BinaryStorage)
    row = (await db(_stored(select, context, unique_key))).first()
    if row is None:
        row = (await db(_stored(select, context, legacy_key, (owner_type, owner, key)))).first()
    if row is None:
        # Another caller may have moved the legacy row in between.
        row = (await db(_stored(select, context, unique_key))).first()
    if row is None:
        return None
    limit = storage_value_limit(ap)
    if len(row.value) > limit:
        raise CapabilityError(f'Binary storage value exceeds the {limit}-byte limit')
    return row.value


async def storage_delete(ap, context, owner_type: str, owner: str, key: str) -> None:
    await ap.persistence_mgr.execute_async(
        sqlalchemy.delete(BinaryStorage)
        .where(BinaryStorage.workspace_uuid == context.workspace_uuid)
        .where(BinaryStorage.unique_key.in_(_storage_keys(context, owner_type, owner, key)))
        .where(BinaryStorage.key == key)
        .where(BinaryStorage.owner_type == owner_type)
        .where(BinaryStorage.owner == owner)
    )


async def storage_list(ap, context, owner_type: str, owner: str) -> list[str]:
    result = await ap.persistence_mgr.execute_async(
        sqlalchemy.select(BinaryStorage.key)
        .where(BinaryStorage.workspace_uuid == context.workspace_uuid)
        .where(BinaryStorage.owner_type == owner_type)
        .where(BinaryStorage.owner == owner)
    )
    return list(dict.fromkeys(result.scalars().all()))
