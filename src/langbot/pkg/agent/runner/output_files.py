"""Temporary output handles owned by one authenticated Runner invocation."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field, replace

from langbot_plugin.box.errors import BoxValidationError

from ...api.context import ExecutionContext, PrincipalContext, PrincipalType
from ...box.binding import run_context
from ...i18n import t
from ...storage.artifacts import MAX_ARTIFACT_BYTES


MAX_RUN_OUTPUT_BYTES = 50 * 1024 * 1024
MAX_RUN_OUTPUT_FILES = 100


@dataclass
class RunOutputs:
    run_id: str
    exported: dict = field(default_factory=dict)
    submitted: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    uploads: dict = field(default_factory=dict)
    read_content_bytes: int = 0
    closed: bool = False

    def require_current(self, query) -> None:
        """Keep a queued action or delayed callback bound to the registry it locked."""
        if outputs_for(query, run_id=self.run_id) is not self:
            raise BoxValidationError(t('Run file access has ended.'))


def can_register_outputs(delivery, tools, publication):
    if publication:
        return True
    target = delivery.get('reply_target') or {}
    if not (target.get('target_type') and target.get('target_id')):
        return False
    return delivery.get('automatic_reply') is True or any(
        tool.get('tool_name') == 'event_reply'
        and tool.get('tool_type') == 'platform'
        and (not tool.get('operations') or 'call' in tool['operations'])
        for tool in tools
    )


def outputs_for(query, *, run_id=None, create=False, allow_closed=False):
    state = run_context(query)
    binding = state.binding
    if not allow_closed:
        state.require_open()
        if getattr(binding, 'closing', False):
            raise BoxValidationError(t('Run file access has ended.'))
    bound_outputs = getattr(binding, 'outputs', None)
    outputs = state.outputs or bound_outputs
    if outputs is None and (not create or not run_id):
        raise BoxValidationError('No output files are registered for this run')
    owner = outputs.run_id if outputs is not None else run_id
    # A copied Query may still reference the previous run's handles after a rebind.
    owners = (run_id, state.run_id, getattr(binding, 'run_id', None))
    if (bound_outputs is not None and outputs is not bound_outputs) or any(
        value is not None and value != owner for value in owners
    ):
        raise BoxValidationError('Output file does not belong to this run')
    if outputs is None:
        outputs = RunOutputs(run_id)
        state.outputs = outputs
        state.run_id = run_id
    if not allow_closed and outputs.closed:
        raise BoxValidationError(t('Run file access has ended.'))
    return outputs


def run_artifact_context(query, *, allow_closed=False):
    outputs = outputs_for(query, allow_closed=allow_closed)
    context = run_context(query).execution_context
    if not isinstance(context, ExecutionContext):
        raise BoxValidationError('Output files require a trusted execution context')
    return replace(context, trigger_principal=PrincipalContext(PrincipalType.PROCESSOR, run_id=outputs.run_id))


async def authorize_output_delivery(ap, query, outputs: RunOutputs):
    """The last bytes may have arrived after the run was cancelled or lost its lease."""
    outputs.require_current(query)
    await ap.artifact_service.authorize_output_delivery(run_artifact_context(query))
    outputs.require_current(query)


def _decode_upload(encoded):
    if not isinstance(encoded, str) or len(encoded) > 4 * ((MAX_ARTIFACT_BYTES + 2) // 3):
        raise BoxValidationError('Output exceeds the single-file limit or has invalid base64')
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise BoxValidationError('Invalid output base64') from None
    if len(content) > MAX_ARTIFACT_BYTES:
        raise BoxValidationError('Output exceeds the single-file limit')
    return content, hashlib.sha256(content).hexdigest()


async def register_run_output(ap, query, run_id, filename, encoded, mime_type, upload_id):
    return await _register_output(ap, query, run_id, filename, encoded, mime_type, upload_id, raw=False)


async def register_output_bytes(ap, query, run_id, filename, content, mime_type, upload_id):
    if not isinstance(content, bytes) or len(content) > MAX_ARTIFACT_BYTES:
        raise BoxValidationError('Output exceeds the single-file limit')
    return await _register_output(ap, query, run_id, filename, content, mime_type, upload_id, raw=True)


async def _register_output(ap, query, run_id, filename, encoded, mime_type, upload_id, *, raw):
    if not isinstance(upload_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', upload_id):
        raise BoxValidationError('Invalid upload_id')
    outputs = outputs_for(query, run_id=run_id, create=True)
    async with outputs.lock:
        outputs.require_current(query)
        context = run_artifact_context(query)
        if raw:
            content = encoded
            digest = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
        else:
            content, digest = await asyncio.to_thread(_decode_upload, encoded)
        outputs.require_current(query)
        previous = outputs.uploads.get(upload_id)
        if previous is not None:
            item = outputs.exported[previous]
            await ap.artifact_service.get_run_output_metadata(context, item['artifact_id'])
            outputs.require_current(query)
            if (item['name'], item['mime_type'], item['digest']) != (filename, mime_type, digest):
                raise BoxValidationError('upload_id was already used for different output')
            return {'file': dict(item)}
        if (
            len(outputs.exported) >= MAX_RUN_OUTPUT_FILES
            or sum(item['size'] for item in outputs.exported.values()) + len(content) > MAX_RUN_OUTPUT_BYTES
        ):
            raise BoxValidationError('Output exceeds the run file count or byte limit')

        async def store():
            async with ap.persistence_mgr.tenant_uow(context.workspace_uuid):
                metadata = await ap.artifact_service.create_run_output(context, filename, content, mime_type)
                if outputs.closed or run_context(query).closing:
                    raise BoxValidationError(t('Run file access has ended.'))
            if outputs.closed or run_context(query).closing:
                # Finalization may have timed out waiting for the storage write.
                await ap.artifact_service.expire_run_outputs(context)
                raise BoxValidationError(t('Run file access has ended.'))
            key = str(uuid.uuid4())
            kind = {'image': 'Image', 'audio': 'Voice'}.get(mime_type.split('/', 1)[0].lower(), 'File')
            item = {**metadata, 'artifact_id': metadata['id'], 'id': key, 'type': kind}
            outputs.exported[key] = item
            outputs.uploads[upload_id] = key
            return item

        # Finish recording a possibly committed Artifact before a cancelled RPC
        # releases the lock to a retry or to run finalization.
        task = asyncio.create_task(store())
        try:
            item = await asyncio.shield(task)
        except asyncio.CancelledError:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise
        outputs.require_current(query)
        return {'file': dict(item)}


def validate_exported_files(query, file_ids: list[str], *, allow_submitted=False, allow_closed=False):
    binding = outputs_for(query, allow_closed=allow_closed)
    if (
        not isinstance(file_ids, list)
        or len(file_ids) > MAX_RUN_OUTPUT_FILES
        or any(type(x) is not str for x in file_ids)
    ):
        raise BoxValidationError('file_ids must contain at most 100 exported file IDs')
    if len(set(file_ids)) != len(file_ids):
        raise BoxValidationError('Duplicate exported file ID')
    if any(key not in binding.exported or (not allow_submitted and key in binding.submitted) for key in file_ids):
        raise BoxValidationError('Output file does not belong to this run or has already been submitted')
    return [binding.exported[key] for key in file_ids]


def _content_bytes(contents: list[dict]) -> int:
    # The reader generates ASCII data URLs with no JSON escapes. Measure only
    # the envelope with empty strings and add the payload lengths directly.
    envelope = []
    payload_bytes = 0
    for part in contents:
        key = part['type']
        if key in {'image_base64', 'file_base64'}:
            payload_bytes += len(part[key])
            part = {**part, key: ''}
        envelope.append(part)
    return payload_bytes + len(json.dumps(envelope, ensure_ascii=False).encode('utf-8'))


async def read_run_file(ap, query, file_id, *, max_total_bytes=MAX_RUN_OUTPUT_BYTES, **options):
    from ...storage.artifact_reader import read_artifact_content

    outputs = outputs_for(query)
    async with outputs.lock:
        outputs.require_current(query)
        if outputs.read_content_bytes >= max_total_bytes:
            raise BoxValidationError(t('Run file content budget is exhausted.'))
        item = validate_exported_files(query, [file_id], allow_submitted=True)[0]
        result = await ap.artifact_service.read_run_output(
            run_artifact_context(query),
            item['artifact_id'],
        )
        outputs.require_current(query)
        contents = await read_artifact_content(result['content'], result['metadata'], **options)
        returned_bytes = await asyncio.to_thread(_content_bytes, contents)
        outputs.require_current(query)
        if outputs.read_content_bytes + returned_bytes > max_total_bytes:
            raise BoxValidationError(t('Run file content budget is exhausted.'))
        outputs.read_content_bytes += returned_bytes
        return {'contents': contents}


async def commit_run_files(ap, query, file_ids):
    outputs = outputs_for(query)
    async with outputs.lock:
        outputs.require_current(query)
        items = validate_exported_files(query, file_ids, allow_submitted=True)
        if not items:
            raise BoxValidationError('file_ids must contain at least one exported file ID')
        context = run_artifact_context(query)
        result = await ap.artifact_service.commit_run_outputs(
            context,
            [item['artifact_id'] for item in items],
            publication=getattr(query, '_output_publication', None),
        )
        for item, metadata in zip(items, result, strict=True):
            item.update({**metadata, 'id': item['id'], 'artifact_id': metadata['id']})
        return {'items': [dict(item) for item in items]}
