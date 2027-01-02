"""Read and deliver only the resources of this authenticated invocation."""

from .run_context import run_context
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
    """The execution machine queues Chat files for its final message."""
    query = session['execution_query']
    if session['authorization']['processor_type'] == 'pipeline':
        if not isinstance(ids, list) or not ids:
            raise ValueError('Missing files')
        async with output_files.locked_outputs(query, run_id=session['run_id']) as registry:
            selected = session.setdefault('runtime_reply_files', [])
            registry.select([*selected, *ids])
            await output_files.authorize_output_delivery(ap, query, registry)
            selected.extend(ids)
            return {'status': 'queued', 'file_ids': ids}
    await reply_to_event(ap, execution, session, query, ids)
    return {'status': 'delivered', 'file_ids': ids}


async def reply_to_event(ap, execution, session, query, ids, *, quote_origin=False):
    """Both transports authenticate first. Only the original event may receive these files."""
    if not isinstance(ids, list) or not ids:
        raise ValueError('Missing files')
    ids = ids.copy()
    async with output_files.locked_outputs(query, run_id=session['run_id']) as registry:
        registry.select(ids)
        files = await output_files.exported_message(ap, query, ids)
        name, parameters, message = platform_tools.resolve_platform_api_call(
            session, None, 'send_message', {'message': files, 'quote_origin': quote_origin}, 'event_reply'
        )
        sending = False

        async def before_delivery():
            nonlocal sending
            await output_files.authorize_output_delivery(ap, query, registry)
            sending = True

        try:
            result = await platform_tools.execute_platform_tool(
                ap,
                execution,
                session,
                name,
                parameters,
                message_chain=message,
                before_delivery=before_delivery,
                require_delivery=True,
            )
        except BaseException as exc:
            if not sending:
                raise
            # The adapter may have accepted the files before cancellation or a lost acknowledgement.
            registry.unconfirmed.update(ids)
            if not isinstance(exc, Exception):
                raise
            raise RuntimeDeliveryError('File delivery was not confirmed. Do not resend.') from exc
        if not sending:
            raise PermissionError('File delivery was not attempted')
        # The Query may already have been reused while the adapter was sending.
        registry.submitted.update(ids)
        return result
