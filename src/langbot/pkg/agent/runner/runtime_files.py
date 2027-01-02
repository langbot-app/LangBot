"""Read and deliver only the resources of this authenticated invocation."""

from ...box.binding import run_context
from . import output_files, platform_tools
from .run_inputs import InputReadError


class RuntimeDeliveryError(Exception):
    """The platform did not confirm a direct file reply."""


async def read_input(ap, execution, session, data):
    ref = data['ref']
    query = session['execution_query']
    if not isinstance(ref, str) or not session['authorization']['available_apis'].get('input_attachments'):
        raise PermissionError('Attachment not granted')
    try:
        payload, metadata = await run_context(query).inputs.read(
            ap,
            query,
            session['run_id'],
            execution,
            ref,
            offset=data.get('offset', 0),
            length=data.get('length', ...),
            exact=True,
        )
        return payload, metadata['size']
    except InputReadError as exc:
        raise PermissionError('Attachment not granted or read budget exhausted') from exc


async def reply(ap, execution, session, ids):
    query = session['execution_query']
    async with output_files.locked_outputs(query, run_id=session['run_id']) as registry:
        if not ids:
            raise ValueError('Missing files')
        registry.select(ids)
        if session['authorization']['processor_type'] == 'pipeline':
            # Pipeline attachments must be emitted with the completed message.
            selected = session.setdefault('runtime_reply_files', [])
            combined = [*selected, *ids]
            registry.select(combined)
            await output_files.authorize_output_delivery(ap, query, registry)
            selected.extend(ids)
            return {'status': 'queued', 'file_ids': ids}
        files = await output_files.exported_message(ap, query, ids)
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
                require_delivery=True,
            )
        except RuntimeError as exc:
            if not sending:
                raise
            # The platform monitor keeps the original failure. Do not expose
            # adapter details to the child or replay a potentially sent reply.
            raise RuntimeDeliveryError from exc
        registry.submitted.update(ids)
        return {'status': 'delivered', 'file_ids': ids}
