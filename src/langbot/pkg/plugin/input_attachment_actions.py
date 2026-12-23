"""Run-authorized input reads, backed by Artifact storage on first model read."""

from __future__ import annotations

import base64
from dataclasses import replace
import mimetypes
from typing import Any

from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse

from ..agent.runner import input_media, input_spool
from ..api.context import PrincipalContext, PrincipalType
from ..box.binding import BoxRunPhase, run_context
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

        def expired():
            return (
                state.phase is not BoxRunPhase.ACTIVE
                or state.run_id not in (None, run_id)
                or run_context(query) is not state
            )

        async with inputs.lock:
            if expired():
                return ActionResponse.error('The current execution context has expired')
            # Inputs uploaded through the API are stored Artifacts, already bounded below.
            if chunked and ref not in getattr(query, '_input_artifact_ids', frozenset()):
                component = input_files(query).get(ref)
                if component is None:
                    return ActionResponse.error(f'Unknown input attachment reference: {ref}')
                try:
                    spooled, payload = await input_spool.spool_for(query).read(
                        ref,
                        component,
                        getattr(query, 'adapter', None),
                        offset,
                        min(length, input_spool.MAX_CHUNK_BYTES),
                    )
                except input_spool.SpoolError as exc:
                    return ActionResponse.error(f'Input attachment {ref} cannot be read: {exc}')
                if expired():
                    return ActionResponse.error('The current execution context has expired')
                return ActionResponse.success(
                    {
                        'ref': ref,
                        'name': getattr(component, 'name', None) or None,
                        'mime_type': spooled.mime_type,
                        'size': spooled.size,
                        'content': base64.b64encode(payload).decode('ascii'),
                        'offset': offset,
                    }
                )
            already_read = inputs.read_bytes
            remaining = input_media.MAX_RUN_READ_BYTES - already_read
            materialized = inputs.materialized_refs
            charge_source = not render or ref not in materialized
            if charge_source and remaining <= 0:
                return ActionResponse.error('Input attachment read budget for this run is exhausted')
            returned_bytes = inputs.content_read_bytes
            if render and returned_bytes >= input_media.MAX_RUN_READ_BYTES:
                return ActionResponse.error(t('Input attachment content budget for this run is exhausted'))
            limit = (
                min(input_media.MAX_ATTACHMENT_BYTES, remaining) if charge_source else input_media.MAX_ATTACHMENT_BYTES
            )
            uploaded_ids = getattr(query, '_input_artifact_ids', frozenset())
            cached = inputs.artifact_refs
            artifact_context = state.execution_context
            if artifact_context is not None:
                artifact_context = replace(
                    artifact_context, trigger_principal=PrincipalContext(PrincipalType.PROCESSOR, run_id=run_id)
                )
            if ref in uploaded_ids:
                result = await h.ap.artifact_service.read_bound_run_input(artifact_context, ref, max_bytes=limit)
                payload, metadata = result['content'], result['metadata']
            elif ref in cached:
                result = await h.ap.artifact_service.read_run_input(artifact_context, cached[ref], max_bytes=limit)
                payload, metadata = result['content'], result['metadata']
            else:
                component = input_files(query).get(ref)
                if component is None:
                    return ActionResponse.error(f'Unknown input attachment reference: {ref}')
                resolved = await input_media.read_component_bytes(
                    component,
                    max_bytes=limit,
                    adapter=getattr(query, 'adapter', None),
                )
                if expired():
                    return ActionResponse.error('The current execution context has expired')
                if resolved is None:
                    return ActionResponse.error(
                        f'Input attachment {ref} cannot be read: no payload is available or it exceeds the size limit'
                    )
                payload, mime_type = resolved
                name = getattr(component, 'name', None) or None
                metadata = {'ref': ref, 'name': name, 'mime_type': mime_type, 'size': len(payload)}
                if render:
                    name = (name or ref).replace('\\', '/').rsplit('/', 1)[-1]
                    mime_type = mime_type.split(';', 1)[0].strip()
                    if mime_type == 'application/octet-stream':
                        mime_type = mimetypes.guess_type(name)[0] or mime_type
                    metadata = await h.ap.artifact_service.create_run_input(artifact_context, name, payload, mime_type)
                    if expired():
                        return ActionResponse.error('The current execution context has expired')
                    cached[ref] = metadata['id']
            if expired():
                return ActionResponse.error('The current execution context has expired')
            if charge_source:
                inputs.read_bytes += len(payload)
            if render:
                materialized.add(ref)
                contents = await read_artifact_content(
                    payload,
                    {**metadata, 'ref': ref},
                    **{
                        key: data[key]
                        for key in ('mode', 'offset', 'max_chars', 'page_start', 'page_end')
                        if key in data
                    },
                )
                # Text continuation pays for returned content, not the entire cached source again.
                output_size = sum(len(item['text'].encode('utf-8')) for item in contents if item['type'] == 'text')
                if any(item['type'] != 'text' for item in contents):
                    output_size += len(payload)
                if output_size > input_media.MAX_RUN_READ_BYTES - returned_bytes:
                    return ActionResponse.error(t('Input attachment content budget for this run is exhausted'))
                if expired():
                    return ActionResponse.error('The current execution context has expired')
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
                if offset:
                    return ActionResponse.error('Attachment offset is past the end of the file')
                result['offset'] = 0
            return ActionResponse.success(result)

    @h.action(Action.READ_INPUT_ATTACHMENT)
    async def read_input_attachment(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=False)

    @h.action(Action.READ_INPUT_ATTACHMENT_CONTENT)
    async def read_input_attachment_content(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=True)
