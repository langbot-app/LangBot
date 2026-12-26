"""Run-authorized input reads, backed by Artifact storage on first model read."""

from __future__ import annotations

import base64
from dataclasses import replace
import mimetypes
from typing import Any

from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse

from ..agent.runner import input_media, input_spool
from ..agent.runner.dashboard_inputs import bound_input
from ..api.context import PrincipalContext, PrincipalType
from ..box.binding import run_context
from ..box.runner import input_files
from ..i18n import t
from ..storage.artifact_reader import read_artifact_content
from .agent_run_support import _validate_agent_run_session


def register(h):
    async def handle(data, *, render):
        from .handler import _resolve_action_query

        run_id, ref = data.get('run_id'), data.get('ref')
        if not run_id:
            return ActionResponse.error('run_id is required')
        if not isinstance(ref, str) or not ref:
            return ActionResponse.error('ref is required')
        action_context, _ = await h._require_plugin_action_context()
        session, error = await _validate_agent_run_session(
            run_id,
            data.get('caller_plugin_identity'),
            h.ap,
            'Input attachment',
            api_capability='input_attachments',
        )
        if error:
            return error
        query = _resolve_action_query(data, session, h.ap, action_context)
        if query is None:
            return ActionResponse.error('The current execution context has expired')
        chunked = not render and data.get('offset') is not None
        if chunked:
            offset, length = data['offset'], data.get('length') or input_spool.MAX_CHUNK_BYTES
            if type(offset) is not int or offset < 0 or type(length) is not int or length < 1:
                return ActionResponse.error('offset and length must be non-negative and positive integers')
        state = run_context(query)
        inputs = state.inputs
        try:
            async with inputs.access(query, run_id, ref):
                return await read(state, query, data, chunked=chunked, render=render)
        except input_spool.SpoolError as exc:
            return ActionResponse.error(f'Input attachment {ref} cannot be read: {exc}')

    async def read(state, query, data, *, chunked, render):
        inputs = state.inputs
        run_id, ref = data['run_id'], data['ref']
        component = input_files(query).get(ref)
        bound = bound_input(query, ref, component)
        if not bound and component is None:
            return ActionResponse.error(f'Unknown input attachment reference: {ref}')
        artifact_context = state.execution_context
        if artifact_context is not None:
            artifact_context = replace(
                artifact_context, trigger_principal=PrincipalContext(PrincipalType.PROCESSOR, run_id=run_id)
            )
        if chunked and not isinstance(bound, str):
            if bound:
                data_bytes, _ = await inputs.read_whole(
                    query,
                    run_id,
                    ref,
                    component,
                    bound=bound,
                    ap=h.ap,
                    context=artifact_context,
                    limit=input_media.MAX_ATTACHMENT_BYTES,
                )
                item = input_spool.Snapshot(len(data_bytes), bound.mime_type, data=data_bytes)
            else:
                item = await inputs.snapshot(ref, component, getattr(query, 'adapter', None), None)
            offset = data['offset']
            payload = await inputs.spool.read(item, offset, data.get('length') or input_spool.MAX_CHUNK_BYTES)
            return ActionResponse.success(
                {
                    'ref': ref,
                    'name': getattr(component, 'name', None) or None,
                    'mime_type': item.mime_type,
                    'size': item.size,
                    'content': base64.b64encode(payload).decode('ascii'),
                    'offset': offset,
                }
            )
        remaining = input_media.MAX_RUN_READ_BYTES - inputs.read_bytes
        charge_source = not render or ref not in inputs.materialized_refs
        if charge_source and remaining <= 0:
            return ActionResponse.error('Input attachment read budget for this run is exhausted')
        returned_bytes = inputs.content_read_bytes
        if render and returned_bytes >= input_media.MAX_RUN_READ_BYTES:
            return ActionResponse.error(t('Input attachment content budget for this run is exhausted'))
        limit = min(input_media.MAX_ATTACHMENT_BYTES, remaining) if charge_source else input_media.MAX_ATTACHMENT_BYTES
        cached = inputs.artifact_refs
        payload, metadata = await inputs.read_whole(
            query, run_id, ref, component, bound=bound, ap=h.ap, context=artifact_context, limit=limit
        )
        if not bound and ref in cached:
            # Recheck the materialized asset without rereading it from object storage.
            result = await h.ap.artifact_service.read_run_input(
                artifact_context, cached[ref], max_bytes=limit, cached_content=payload
            )
            metadata = result['metadata']
        elif render and not bound:
            name, mime_type = metadata['name'], metadata['mime_type']
            name = (name or ref).replace('\\', '/').rsplit('/', 1)[-1]
            mime_type = mime_type.split(';', 1)[0].strip()
            if mime_type == 'application/octet-stream':
                mime_type = mimetypes.guess_type(name)[0] or mime_type
            metadata = await h.ap.artifact_service.create_run_input(artifact_context, name, payload, mime_type)
            inputs.check(query, run_id)
            cached[ref] = metadata['id']

        inputs.check(query, run_id)
        if charge_source:
            inputs.read_bytes += len(payload)
        if render:
            inputs.materialized_refs.add(ref)
            contents = await read_artifact_content(
                payload,
                {**metadata, 'ref': ref},
                **{key: data[key] for key in ('mode', 'offset', 'max_chars', 'page_start', 'page_end') if key in data},
            )
            # Text continuation pays for returned content, not the entire cached source again.
            output_size = sum(len(item['text'].encode('utf-8')) for item in contents if item['type'] == 'text')
            if any(item['type'] != 'text' for item in contents):
                output_size += len(payload)
            if output_size > input_media.MAX_RUN_READ_BYTES - returned_bytes:
                return ActionResponse.error(t('Input attachment content budget for this run is exhausted'))
            inputs.check(query, run_id)
            inputs.content_read_bytes += output_size
            return ActionResponse.success({'contents': contents})
        result = {
            'ref': ref,
            'name': metadata['name'],
            'mime_type': metadata['mime_type'],
            'size': len(payload),
            'content': base64.b64encode(payload).decode('ascii'),
        }
        if chunked:
            # Artifacts are at most 10 MiB: the whole payload is one chunk.
            if data['offset']:
                return ActionResponse.error('Attachment offset is past the end of the file')
            result['offset'] = 0
        return ActionResponse.success(result)

    @h.action(Action.READ_INPUT_ATTACHMENT)
    async def read_input_attachment(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=False)

    @h.action(Action.READ_INPUT_ATTACHMENT_CONTENT)
    async def read_input_attachment_content(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=True)
