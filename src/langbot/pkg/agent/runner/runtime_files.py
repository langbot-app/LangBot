"""Read and deliver only the resources of this authenticated invocation."""

from ...api.context import PrincipalContext, PrincipalType
from ...box.binding import run_context
from ...box.runner import input_files, exported_message
from . import input_media, input_spool, output_files, platform_tools


class RuntimeDeliveryError(Exception):
    """The platform did not confirm a direct file reply."""


async def read_input(ap, execution, session, data):
    from dataclasses import replace

    ref = data['ref']
    query = session['execution_query']
    run_id = session['run_id']
    if not isinstance(ref, str) or not session['authorization']['available_apis'].get('input_attachments'):
        raise PermissionError('Attachment not granted')
    bound = ref in getattr(query, '_input_artifact_ids', ())
    limit = input_media.MAX_ATTACHMENT_BYTES if bound else input_spool.MAX_CHUNK_BYTES
    offset, length = data.get('offset', 0), data.get('length', limit)
    if type(offset) is not int or offset < 0 or type(length) is not int or not 1 <= length <= limit:
        raise ValueError('Invalid chunk range')
    state = run_context(query)
    async with state.inputs.lock:
        state.require_open(run_id)
        if bound:
            context = replace(execution, trigger_principal=PrincipalContext(PrincipalType.PROCESSOR, run_id=run_id))
            remaining = input_media.MAX_RUN_READ_BYTES - state.inputs.read_bytes
            if remaining <= 0:
                raise PermissionError('Run attachment budget exhausted')
            item = await ap.artifact_service.read_bound_run_input(
                context, ref, max_bytes=input_media.MAX_ATTACHMENT_BYTES
            )
            size = len(item['content'])
            if offset > size:
                raise ValueError('Offset beyond attachment')
            content = item['content'][offset : offset + length]
            if len(content) > remaining:
                raise PermissionError('Run attachment budget exhausted')
            state.inputs.read_bytes += len(content)
        else:
            component = input_files(query).get(ref)
            if component is None:
                raise PermissionError('Unknown attachment')
            entry, content = await input_spool.spool_for(query).read(
                ref, component, getattr(query, 'adapter', None), offset, length
            )
            size = entry.size
        state.require_open(run_id)
        if run_context(query) is not state:
            raise PermissionError('Stale run')
        return content, size


async def reply(ap, execution, session, ids):
    query = session['execution_query']
    registry = output_files.outputs_for(query, run_id=session['run_id'])
    async with registry.lock:
        registry.require_current(query)
        if not ids:
            raise ValueError('Missing files')
        output_files.validate_exported_files(query, ids)
        if session['authorization']['processor_type'] == 'pipeline':
            # Pipeline attachments must be emitted with the completed message.
            selected = session.setdefault('runtime_reply_files', [])
            combined = [*selected, *ids]
            output_files.validate_exported_files(query, combined)
            await output_files.authorize_output_delivery(ap, query, registry)
            selected.extend(ids)
            return {'status': 'queued', 'file_ids': ids}
        files = await exported_message(ap, query, ids)
        name, parameters, message = platform_tools.resolve_platform_api_call(
            session, None, 'send_message', {'message': files.model_dump(mode='json')}, 'event_reply'
        )

        sending = False

        async def before_delivery():
            nonlocal sending
            await output_files.authorize_output_delivery(ap, query, registry)
            sending = True

        try:
            await platform_tools.execute_platform_tool(
                ap,
                execution,
                session,
                name,
                parameters,
                message_chain=message,
                before_delivery=before_delivery,
            )
        except RuntimeError as exc:
            if not sending:
                raise
            # The platform monitor keeps the original failure. Do not expose
            # adapter details to the child or replay a potentially sent reply.
            raise RuntimeDeliveryError from exc
        registry.submitted.update(ids)
        return {'status': 'delivered', 'file_ids': ids}
