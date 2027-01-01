"""Run-only ExecutionAPI operations for lbctl. Inputs never select an identity or a target conversation."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import uuid
import zipfile

from langbot_plugin.artifact import validate_tree_manifest
from pydantic import TypeAdapter
from typing import Any

from . import granted_operations
from .processor_context import build_processor_request_context
from ...agent.runner import knowledge_tools, output_files, platform_tools, runtime_files, runtime_results
from ...agent.runner.run_ledger_store import RunLedgerStore
from ...agent.runner.runtime_invocation import can_commit_outputs, listed_resources
from ...agent.runner.transcript_store import TranscriptStore


def _grant(auth, kind, name, action):
    if not isinstance(name, str) or action not in auth['authorized_operations'][kind].get(name, ()):
        raise PermissionError('Resource is not authorized for this run')


def _number(value, lower, upper):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError('Number out of range')
    return value


async def _knowledge(ap, execution, session, operation, data):
    from .execution import ReadKnowledgePassages

    kb_id = data.get('kb_id')
    _grant(session['authorization'], 'knowledge_base', kb_id, 'retrieve')
    if operation == 'knowledge.edit':
        return await knowledge_tools.execute_document_tool(
            ap, execution, session, {**data.get('arguments', {}), 'kb_uuid': kb_id, 'action': 'edit'}
        )
    kb = await ap.rag_mgr.get_knowledge_base_by_uuid(execution, kb_id)
    if not kb:
        raise FileNotFoundError
    if operation == 'knowledge.read':
        request = ReadKnowledgePassages.model_validate(data)
        if request.query_id is not None or request.query_uuid is not None:
            raise PermissionError('Query identity is fixed')
        return await kb.read_passages(execution, **request.model_dump(exclude_unset=True, exclude={'kb_id'}))
    text = data['query']
    if not isinstance(text, str) or not text.strip():
        raise ValueError('Missing query')
    query = session['execution_query']
    settings = {'top_k': _number(data.get('top_k', 5), 1, 100), 'filters': {}}
    source = getattr(query, 'session', None)
    if source:
        settings.update(
            session_name=f'{source.launcher_type.value}_{source.launcher_id}',
            bot_uuid=query.bot_uuid or '',
            sender_id=str(query.sender_id),
        )
    entries = await kb.retrieve(execution, text, settings=settings)
    return {'results': [item.model_dump(mode='json') for item in entries]}


async def _tool(ap, execution, session, data, *, describe=False):
    from ...plugin.handler import _validate_frozen_tool_source_identity

    name = data['name']
    _grant(session['authorization'], 'tool', name, 'detail' if describe else 'call')
    source, error = _validate_frozen_tool_source_identity(session, name, ap)
    if error or not source:
        raise PermissionError('Tool origin no longer available')
    if describe:
        from ...provider.tools.loader import ToolExecutionContext

        if data.keys() != {'name'}:
            raise ValueError('Only the selected tool name may be supplied')
        detail = await ap.tool_mgr.get_tool_detail(
            ToolExecutionContext(execution_context=execution, run_session=session), name, source_ref=source
        )
        if not detail:
            raise FileNotFoundError
        return {key: detail[key] for key in ('name', 'description', 'parameters') if key in detail}
    params = data.get('arguments', {})
    if not isinstance(params, dict):
        raise ValueError('Expected tool arguments')
    if source['source'] == 'platform':
        result = await platform_tools.execute_platform_tool(ap, execution, session, name, params)
    elif source['source'] == 'knowledge':
        result = await knowledge_tools.execute_knowledge_tool(
            ap, execution, session, session['execution_query'], name, params
        )
    else:
        result = await ap.tool_mgr.execute_func_call(
            name=name, parameters=params, query=session['execution_query'], source_ref=source
        )
    return {'result': TypeAdapter(Any).dump_python(result, mode='json')}


async def _workspace(ap, execution, session, data, *, describe=False):
    auth = session['authorization']
    selected = {item['id'] for item in auth['workspace_operations']}
    op = data['operation_id']
    if not isinstance(op, str) or op not in selected:
        raise PermissionError('Operation not selected')
    context = await build_processor_request_context(
        ap,
        workspace_uuid=execution.workspace_uuid,
        processor_kind=auth['processor_type'],
        processor_uuid=auth['processor_id'],
        run_id=session['run_id'],
        operation_ids=selected,
        trigger_actor=auth.get('trigger_actor'),
    )
    if (context.instance_uuid, context.placement_generation) != (
        execution.instance_uuid,
        execution.placement_generation,
    ):
        raise PermissionError('Workspace placement changed')
    if describe:
        if data.keys() != {'operation_id'}:
            raise ValueError('Only the selected operation ID may be supplied')
        allowed = granted_operations.list_granted(ap, context, consumer='processor', granted=[op])
        if not allowed:
            raise PermissionError('Operation no longer available')
        return allowed[0].as_dict()
    args = data.get('arguments', {})
    if not isinstance(args, dict):
        raise ValueError('Expected operation arguments')
    return await granted_operations.call(ap, context, op, args, consumer='processor', granted=selected)


async def _interaction(ap, execution, session, data):
    auth = session['authorization']
    if not auth.get('interactions_enabled') or not auth.get('interactions_authorized') or not auth.get('bot_id'):
        raise PermissionError('Interactions are unavailable')
    bot = await ap.platform_mgr.get_bot_by_uuid(execution, auth['bot_id'])
    if bot is None:
        raise PermissionError('No interaction target')
    options = data['options']
    if not isinstance(options, list) or not 1 <= len(options) <= 20:
        raise ValueError('Expected 1 to 20 actions')
    result = await ap.agent_run_orchestrator.interaction_manager.request_interaction(
        session=session,
        adapter=bot.adapter,
        request_payload={
            'interaction_id': uuid.uuid4().hex,
            'kind': 'choice',
            'title': data['question'],
            'actions': [{'id': v['id'], 'label': v['label']} for v in options],
        },
        timeout=240,
        on_unsupported='error',
        responders='actor',
    )
    choice = (result.get('submission') or {}).get('action_id')
    if result.get('status') != 'submitted' or choice not in {v['id'] for v in options}:
        raise PermissionError('No approved response')
    return {'option_id': choice}


def _package(package):
    digest, manifest = validate_tree_manifest(package['manifest'], max_files=2048, max_total_bytes=32 << 20)
    if digest != package['revision']:
        raise ValueError('Invalid skill revision')
    files = []
    with zipfile.ZipFile(io.BytesIO(package['content'])) as archive:
        for entry in manifest['files']:
            info = archive.getinfo(entry['path'])
            if info.file_size != entry['size']:
                raise ValueError('Invalid Skill member size')
            content = archive.read(info)
            if hashlib.sha256(content).hexdigest() != entry['sha256']:
                raise ValueError('Invalid Skill digest')
            files.append(
                dict(
                    path=entry['path'],
                    executable=entry['executable'],
                    content_base64=base64.b64encode(content).decode('ascii'),
                )
            )
    return {'digest': digest, 'files': files}


async def invoke(ap, execution, session, operation, data):
    auth = session['authorization']
    if operation in ('resources.list', 'skill.list', 'knowledge.list'):
        resources = listed_resources(session)
        if operation == 'resources.list':
            return resources
        return {'items': resources['skills' if operation == 'skill.list' else 'knowledge_bases']}
    if operation == 'input.read':
        return await runtime_files.read_input(ap, execution, session, data)
    if operation == 'output.commit':
        if not can_commit_outputs(session):
            raise PermissionError('No output publication grant')
        if data.keys() != {'file_ids'}:
            raise ValueError('Only registered file IDs may be supplied')
        result = await output_files.commit_run_files(
            ap, session['execution_query'], data['file_ids'], run_id=session['run_id']
        )
        return {'items': [{'id': item['id'], 'artifact_id': item['artifact_id']} for item in result['items']]}
    if operation in ('output.upload', 'reply.files'):
        if not auth['available_apis'].get('run_outputs'):
            raise PermissionError('No output destination')
        if operation == 'output.upload':
            return await output_files.register_output_bytes(
                ap,
                session['execution_query'],
                session['run_id'],
                data['filename'],
                data['content'],
                data['mime_type'],
                data['upload_id'],
            )
        if not auth['available_apis'].get('output_reply'):
            raise PermissionError('No conversation reply destination')
        if data.keys() != {'file_ids'}:
            raise ValueError('Only registered file IDs may be supplied')
        if auth['processor_type'] != 'pipeline':
            _grant(auth, 'tool', 'event_reply', 'call')
        return await runtime_files.reply(ap, execution, session, data['file_ids'])
    if operation in ('knowledge.search', 'knowledge.read', 'knowledge.edit'):
        return await _knowledge(ap, execution, session, operation, data)
    if operation == 'result.read':
        return await runtime_results.read(ap, session, data)
    if operation in ('tool.call', 'tool.describe', 'workspace.call', 'workspace.describe'):
        handler = _tool if operation.startswith('tool.') else _workspace
        describe = operation.endswith('.describe')
        result = await handler(ap, execution, session, data, describe=describe)
        if describe:
            return result
        return await runtime_results.fit(ap, session, operation, data, result)
    if operation == 'interaction.request':
        return await _interaction(ap, execution, session, data)
    if operation == 'history.list':
        if not auth['available_apis'].get('history_page') or not auth.get('conversation_id'):
            raise PermissionError('No history access')
        before_cursor, after_cursor = data.get('before_cursor'), data.get('after_cursor')
        if before_cursor is not None and after_cursor is not None:
            raise ValueError('Only one cursor may be used')
        for cursor in (before_cursor, after_cursor):
            if cursor is not None and (
                type(cursor) not in (str, int)
                or not str(cursor).isascii()
                or not str(cursor).isdecimal()
                or int(cursor) > 2**63 - 1
            ):
                raise ValueError('Invalid history cursor')
        items, after, before, more = await TranscriptStore(ap.persistence_mgr.get_db_engine()).page_transcript(
            conversation_id=auth['conversation_id'],
            bot_id=auth.get('bot_id'),
            workspace_id=execution.workspace_uuid,
            thread_id=auth.get('thread_id'),
            strict_thread=True,
            direction='forward' if after_cursor is not None else 'backward',
            before_seq=int(before_cursor) if before_cursor is not None else None,
            after_seq=int(after_cursor) if after_cursor is not None else None,
            limit=_number(data.get('limit', 50), 1, 100),
        )
        return dict(items=items, next_cursor=after, prev_cursor=before, has_more=more)
    if operation == 'skill.read':
        name = data['name']
        _grant(auth, 'skill', name, 'activate')
        skill = await ap.skill_repository.get_skill(execution, name, snapshot=True)
        if not skill or not skill.get('revision'):
            raise FileNotFoundError
        revision = await RunLedgerStore(ap.persistence_mgr.get_db_engine()).pin_skill_revision(
            session['run_id'], execution.workspace_uuid, name, skill['revision']
        )
        package = await ap.skill_repository.get_skill_package(execution, name, revision=revision)
        return await asyncio.to_thread(_package, package)
    raise PermissionError('Unknown run operation')
