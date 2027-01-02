"""Temporary output handles owned by one authenticated Runner invocation."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from langbot_plugin.api.entities.builtin.platform import message as pm
from langbot_plugin.box.async_utils import wait_shielded_completion
from langbot_plugin.box.errors import BoxValidationError

from ...api.context import ExecutionContext
from ...box.binding import run_context
from ...box.export_errors import export_error
from ...i18n import t
from ...storage.artifacts import MAX_ARTIFACT_BYTES

if TYPE_CHECKING:
    from ...box.binding import BoxRunGuard


MAX_RUN_OUTPUT_BYTES = 50 * 1024 * 1024
MAX_RUN_OUTPUT_FILES = 100


@dataclass(frozen=True, slots=True)
class OutputFile:
    """Bytes from an authorized source, never retained in the run receipt."""

    name: str
    content: bytes = field(repr=False)
    mime_type: str
    kind: str
    digest: str
    upload_id: str | None = None
    source_path: str | None = None

    @property
    def key(self) -> str | tuple[str, str, str]:
        if self.upload_id is not None:
            return self.upload_id
        return self.source_path or self.name, self.kind, self.digest


@dataclass
class RunOutputs:
    run_id: str
    exported: dict = field(default_factory=dict)
    submitted: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    receipts: dict[str | tuple[str, str, str], str] = field(default_factory=dict)
    read_content_bytes: int = 0
    closed: bool = False

    def require_current(self, query) -> None:
        """Keep a queued action or delayed callback bound to the registry it locked."""
        if outputs_for(query, run_id=self.run_id) is not self:
            raise BoxValidationError(t('Run file access has ended.'))

    def select(self, file_ids: list[str], *, allow_submitted=False):
        if (
            not isinstance(file_ids, list)
            or len(file_ids) > MAX_RUN_OUTPUT_FILES
            or any(type(x) is not str for x in file_ids)
        ):
            raise BoxValidationError('file_ids must contain at most 100 exported file IDs')
        if len(set(file_ids)) != len(file_ids):
            raise BoxValidationError('Duplicate exported file ID')
        if any(key not in self.exported or (not allow_submitted and key in self.submitted) for key in file_ids):
            raise BoxValidationError('Output file does not belong to this run or has already been submitted')
        return [self.exported[key] for key in file_ids]

    def _check_quota(self, new: list[OutputFile], byte_limit: int) -> None:
        if not new:
            return
        counts = (
            ('run_files', MAX_RUN_OUTPUT_FILES, len(self.exported), len(new)),
            ('run_bytes', byte_limit, sum(x['size'] for x in self.exported.values()), sum(len(x.content) for x in new)),
        )
        for kind, limit, used, added in counts:
            if used + added <= limit:
                continue
            if new[0].upload_id is not None:
                raise BoxValidationError('Output exceeds the run file count or byte limit')
            raise export_error(
                kind,
                limit=limit,
                actual=used + added,
                remaining=max(0, limit - used),
                path=new[0].source_path or new[0].name,
                absolute_path=True,
            )

    async def check_committed(self, ap, query, context, guard: BoxRunGuard | None = None):
        """Finalization may have timed out during commit or best-effort cleanup."""
        try:
            self.require_current(query)
            if guard is not None:
                guard.check()
        except BoxValidationError:
            try:
                await ap.artifact_service.expire_run_outputs(context)
            except Exception as exc:
                ap.logger.warning(f'Failed to expire outputs from a closed run: {exc}')
            raise BoxValidationError(t('Run file access has ended.')) from None

    async def register_batch(
        self, ap, query, files: list[OutputFile], *, guard: BoxRunGuard | None = None, byte_limit: int | None = None
    ) -> list[str]:
        """Called under the run lock, from source selection through receipt publication."""
        self.require_current(query)
        if not files or len({file.key for file in files}) != len(files):
            raise BoxValidationError('Expected a non-empty batch of distinct output files')
        context = run_artifact_context(query)
        new = [file for file in files if file.key not in self.receipts]
        self._check_quota(new, MAX_RUN_OUTPUT_BYTES if byte_limit is None else min(byte_limit, MAX_RUN_OUTPUT_BYTES))
        pending = {}
        receipts = {}
        writing = guard is not None

        async def stage():
            # An accepted receipt does not outlive the grant. Check all replays before writing.
            retries = [
                self.exported[self.receipts[file.key]]['artifact_id'] for file in files if file.key in self.receipts
            ]
            if retries:
                await ap.artifact_service.authorize_run_outputs(context, retries)
                self.require_current(query)
            for file in files:
                previous = self.receipts.get(file.key)
                if previous is not None:
                    item = self.exported[previous]
                    if (item['name'], item['mime_type'], item['digest']) != (
                        file.name,
                        file.mime_type,
                        file.digest,
                    ):
                        if file.upload_id is None:
                            raise BoxValidationError('The selected file no longer matches its receipt')
                        raise BoxValidationError('upload_id was already used for different output')
            for file in new:
                metadata = await ap.artifact_service.create_run_output(context, file.name, file.content, file.mime_type)
                if metadata['digest'] != file.digest or metadata['size'] != len(file.content):
                    raise BoxValidationError('Output does not match the selected file')
                key = str(uuid.uuid4())
                pending[key] = {**metadata, 'artifact_id': metadata['id'], 'id': key, 'type': file.kind}
                receipts[file.key] = key
            self.require_current(query)
            if guard is not None:
                guard.check()

        async def store():
            nonlocal writing
            async with ap.persistence_mgr.tenant_uow(context.workspace_uuid):
                try:
                    await stage()
                finally:
                    writing = False
            await self.check_committed(ap, query, context, guard)
            self.exported.update(pending)
            self.receipts.update(receipts)

        def cancel_write():
            # Interrupt Box writes once. Never interrupt rollback, COMMIT or
            # receipt publication. Runner upload retries always drain the write.
            nonlocal writing
            if writing:
                writing = False
                task.cancel()

        task = asyncio.create_task(store())
        interrupted = await wait_shielded_completion(task, on_cancel=cancel_write)
        if interrupted is not None:
            if not task.cancelled():
                task.exception()
            raise interrupted
        task.result()
        self.require_current(query)
        if guard is not None:
            guard.check()
        return [self.receipts[file.key] for file in files]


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


def outputs_for(query, *, run_id=None, create=False):
    state = run_context(query)
    if create and run_id and state.outputs is None:
        state.require_open(run_id)
        state.run_id = run_id
        state.outputs = RunOutputs(run_id)
    return state.require_outputs(run_id)


@asynccontextmanager
async def locked_outputs(query, *, run_id=None, create=False):
    """Pin the registry before queueing. A reused Query cannot redirect a waiter."""
    outputs = outputs_for(query, run_id=run_id, create=create)
    async with outputs.lock:
        outputs.require_current(query)
        yield outputs


def run_artifact_context(query):
    outputs = outputs_for(query)
    context = run_context(query).execution_context
    if not isinstance(context, ExecutionContext):
        raise BoxValidationError('Output files require a trusted execution context')
    return context.for_run(outputs.run_id)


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
    async with locked_outputs(query, run_id=run_id, create=True) as outputs:
        if raw:
            content = encoded
            digest = (await asyncio.to_thread(hashlib.sha256, content)).hexdigest()
        else:
            content, digest = await asyncio.to_thread(_decode_upload, encoded)
        outputs.require_current(query)
        if not isinstance(mime_type, str):
            raise BoxValidationError('Invalid artifact MIME type')
        kind = {'image': 'Image', 'audio': 'Voice'}.get(mime_type.split('/', 1)[0].lower(), 'File')
        file = OutputFile(filename, content, mime_type, kind, digest, upload_id=upload_id)

        (key,) = await outputs.register_batch(ap, query, [file])
        return {'file': dict(outputs.exported[key])}


def _encode_attachment(content: bytes, item: dict) -> str:
    encoded = base64.b64encode(content).decode('ascii')
    if item['type'] in {'Image', 'Voice'}:
        return f'data:{item["mime_type"]};base64,{encoded}'
    return encoded


async def exported_message(ap, query, file_ids: list[str], *, consume: bool = False) -> pm.MessageChain:
    outputs = outputs_for(query)
    items = outputs.select(file_ids)
    selected = tuple(file_ids)
    context = run_artifact_context(query)
    components = []
    for item in items:
        result = await ap.artifact_service.read_run_output(context, item['artifact_id'])
        outputs.require_current(query)
        encoded = await asyncio.to_thread(_encode_attachment, result['content'], item)
        outputs.require_current(query)
        if item['type'] == 'Image':
            components.append(pm.Image(base64=encoded))
        elif item['type'] == 'Voice':
            components.append(pm.Voice(base64=encoded))
        else:
            components.append(pm.File(name=item['name'], base64=encoded))
    if consume:
        await authorize_output_delivery(ap, query, outputs)
        outputs.submitted.update(selected)
    return pm.MessageChain(components)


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

    async with locked_outputs(query) as outputs:
        if outputs.read_content_bytes >= max_total_bytes:
            raise BoxValidationError(t('Run file content budget is exhausted.'))
        item = outputs.select([file_id], allow_submitted=True)[0]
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


async def commit_run_files(ap, query, file_ids, *, run_id=None):
    async with locked_outputs(query, run_id=run_id) as outputs:
        items = outputs.select(file_ids, allow_submitted=True)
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
