"""Run-authorized input reads, backed by Artifact storage on first model read."""

from __future__ import annotations

import base64
from typing import Any

from langbot_plugin.api.entities.builtin.runner.input import valid_input_batch
from langbot_plugin.entities.io.actions.enums import PluginToRuntimeAction as Action
from langbot_plugin.runtime.io.handler import ActionResponse

from ..agent.runner.input_spool import MAX_CHUNK_BYTES, SpoolError
from ..agent.runner.run_inputs import InputReadError
from ..agent.runner.run_context import run_context
from .agent_run_support import _resolve_action_query, _validate_agent_run_session


def _item(ref, metadata, payload, *, offset=None):
    return {
        'ref': ref,
        'name': metadata['name'],
        'mime_type': metadata['mime_type'],
        'size': metadata.get('size', len(payload)),
        **({} if offset is None else {'offset': offset}),
        'content': base64.b64encode(payload).decode('ascii'),
    }


def register(h):
    async def handle(data, *, render):
        run_id, ref = data.get('run_id'), data.get('ref')
        if not run_id:
            return ActionResponse.error('run_id is required')
        batch = 'refs' in data
        if batch and (render or not valid_input_batch(data['refs'], data)):
            return ActionResponse.error('Expected distinct whole input references')
        if not batch and (not isinstance(ref, str) or not ref):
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
        if batch and not session['authorization']['available_apis'].get('input_attachment_batches'):
            return ActionResponse.error('Input attachment batches not authorized')
        query = _resolve_action_query({}, session, h.ap, action_context)
        if query is None:
            return ActionResponse.error('The current execution context has expired')
        state = run_context(query)
        inputs = state.inputs
        args = h.ap, query, run_id, state.execution_context
        try:
            if batch:
                assets, results = await inputs.read_batch(*args, data['refs'])
                items = {key: _item(key, result['metadata'], result['content']) for key, result in results.items()}
                ordered = [dict(items[key], ref=ref) for ref, key in zip(data['refs'], assets, strict=True)]
                return ActionResponse.success({'items': ordered})
            if render:
                options = {
                    key: data[key] for key in ('mode', 'offset', 'max_chars', 'page_start', 'page_end') if key in data
                }
                return ActionResponse.success({'contents': await inputs.read_content(*args, ref, **options)})
            offset = data.get('offset')
            length = data.get('length') or MAX_CHUNK_BYTES
            if offset is not None and (type(offset) is not int or offset < 0 or type(length) is not int or length < 1):
                return ActionResponse.error('offset and length must be non-negative and positive integers')
            payload, metadata = await inputs.read(*args, ref, offset=offset, length=length)
            return ActionResponse.success(_item(ref, metadata, payload, offset=offset))
        except InputReadError as exc:
            return ActionResponse.error(str(exc))
        except SpoolError as exc:
            return ActionResponse.error(f'Input attachment {ref or "batch"} cannot be read: {exc}')

    @h.action(Action.READ_INPUT_ATTACHMENT)
    async def read_input_attachment(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=False)

    @h.action(Action.READ_INPUT_ATTACHMENT_CONTENT)
    async def read_input_attachment_content(data: dict[str, Any]) -> ActionResponse:
        return await handle(data, render=True)
