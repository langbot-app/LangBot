"""Runner-owned Box selection over Host-owned execution and file services."""

from __future__ import annotations

import asyncio
import copy
import base64
import hashlib
import json
import mimetypes
import uuid
from dataclasses import dataclass, field, replace

from langbot_plugin.api.entities.builtin.platform import message as pm
from langbot_plugin.api.entities.builtin.runner.box import BoxAcquireRequest
from langbot_plugin.box.errors import BoxValidationError
from .export_errors import export_error
from ..i18n import t


@dataclass
class RunBoxBinding:
    run_id: str
    session_id: str
    spec: dict
    io_scope: str
    session_generation: str | None = None
    imported: dict = field(default_factory=dict)
    exported: dict = field(default_factory=dict)
    submitted: set = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    read_only_mounts: list[dict] = field(default_factory=list)
    exported_fingerprints: dict = field(default_factory=dict)
    import_scopes: set[str] = field(default_factory=set)
    read_content_bytes: int = 0
    closing: bool = False


def prepare_input_files(query, agent_input):
    """Register the media a Runner may read or import by ref, without any I/O.

    Platform media keep the refs they were rendered with. Attachments supplied
    by an event envelope are registered from their own payload under their ref,
    or a fresh one. Descriptors never carry inline bytes to Runners.
    Only platform-origin components may carry a Host-local path; a path in an
    event envelope is metadata, never permission to read the Host filesystem.
    """
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment
    from langbot_plugin.api.entities.builtin.provider.message import ContentElement
    from ..agent.runner import input_media

    media = input_media.media_by_ref(query)
    components = {ref: item.component for ref, item in media.items()}
    # Envelope attachments registered by an earlier preparation of this query.
    previous = getattr(query, '_input_components', None)
    components.update(previous if isinstance(previous, dict) else {})
    if not agent_input.attachments:
        agent_input.attachments = [InputAttachment.model_validate(item.to_attachment()) for item in media.values()]

    def source_key(item):
        return item.type, item.url, item.content, item.name

    by_source = {source_key(item): item for item in agent_input.attachments}
    content_attachments = {}
    for index, content in enumerate(agent_input.contents):
        described = _attachments_from_contents([content])
        if not described:
            continue
        candidate = described[0]
        key = source_key(candidate)
        attachment = by_source.get(key)
        if attachment is None:
            attachment = by_source[key] = candidate
            agent_input.attachments.append(attachment)
        content_attachments[index] = attachment

    for attachment in agent_input.attachments:
        attachment.path = None
        if attachment.ref and attachment.ref in components:
            attachment.content = None
            attachment.url = None
            continue
        kind = (attachment.type or 'file').lower()
        cls = {'image': pm.Image, 'voice': pm.Voice}.get(kind, pm.File)
        fields = {'url': attachment.url or '', 'base64': attachment.content or ''}
        if cls is pm.File:
            fields.update(name=attachment.name or '', id=attachment.id or '')
        elif cls is pm.Image:
            fields.update(image_id=attachment.id or '')
        else:
            fields.update(voice_id=attachment.id or '')
        ref = attachment.ref
        if not ref:
            index = len(components) + 1
            while f'att-{index}' in components:
                index += 1
            ref = f'att-{index}'
        components[ref] = cls(**fields)
        attachment.ref, attachment.content, attachment.url = ref, None, None
    object.__setattr__(query, '_input_components', components)

    normalized = []
    for index, content in enumerate(agent_input.contents):
        if content.type not in {'image_url', 'image_base64', 'file_url', 'file_base64'}:
            normalized.append(content)
            continue
        attachment = content_attachments.get(index)
        if attachment is not None:
            label = f'{attachment.type} {attachment.name}' if attachment.name else attachment.type
            normalized.append(ContentElement.from_text(f'[attachment {attachment.ref}: {label}]'))
        else:
            normalized.append(ContentElement.from_text('[attachment unavailable]'))
    agent_input.contents = normalized


def _attachments_from_contents(contents):
    """Describe media that an event envelope carried only in its contents."""
    from langbot_plugin.api.entities.builtin.runner.input import InputAttachment

    attachments = []
    for content in contents or []:
        if content.type == 'image_url' and content.image_url and content.image_url.url:
            attachments.append(InputAttachment(type='image', url=content.image_url.url))
        elif content.type == 'image_base64' and content.image_base64:
            attachments.append(InputAttachment(type='image', content=content.image_base64))
        elif content.type == 'file_url' and content.file_url:
            attachments.append(InputAttachment(type='file', url=content.file_url, name=content.file_name))
        elif content.type == 'file_base64' and content.file_base64:
            attachments.append(InputAttachment(type='file', content=content.file_base64, name=content.file_name))
    return attachments


def input_files(query) -> dict:
    """Components addressable by attachment ref for this query."""
    prepared = getattr(query, '_input_components', None)
    if isinstance(prepared, dict):
        return prepared
    from ..agent.runner import input_media

    return {ref: item.component for ref, item in input_media.media_by_ref(query).items()}


def binding_for(query, *, allow_closed=False) -> RunBoxBinding:
    binding = getattr(query, '_box_binding', None)
    if not isinstance(binding, RunBoxBinding):
        raise BoxValidationError('Runner must bind a Box before using sandbox tools or files')
    if (binding.closing or getattr(query, '_run_files_closing', False)) and not allow_closed:
        raise BoxValidationError(t('Run file access has ended.'))
    return binding


def run_artifact_context(query, *, allow_closed=False):
    """Build the run owner only from the Host's trusted query and Box binding."""
    from ..api.context import ExecutionContext, PrincipalContext, PrincipalType

    binding = binding_for(query, allow_closed=allow_closed)
    context = getattr(query, '_execution_context', None)
    if not isinstance(context, ExecutionContext):
        raise BoxValidationError('Output files require a trusted execution context')
    return replace(context, trigger_principal=PrincipalContext(PrincipalType.PROCESSOR, run_id=binding.run_id))


def validate_exported_files(query, file_ids: list[str], *, allow_submitted=False, allow_closed=False):
    binding = binding_for(query, allow_closed=allow_closed)
    if not isinstance(file_ids, list) or len(file_ids) > 100 or any(type(x) is not str for x in file_ids):
        raise BoxValidationError('file_ids must contain at most 100 exported file IDs')
    if len(set(file_ids)) != len(file_ids):
        raise BoxValidationError('Duplicate exported file ID')
    if any(key not in binding.exported or (not allow_submitted and key in binding.submitted) for key in file_ids):
        raise BoxValidationError('Output file does not belong to this run or has already been submitted')
    return [binding.exported[key] for key in file_ids]


def mark_exported_files(query, file_ids: list[str]):
    validate_exported_files(query, file_ids, allow_closed=True)
    binding_for(query, allow_closed=True).submitted.update(file_ids)


async def exported_message(ap, query, file_ids: list[str], *, consume: bool = False) -> pm.MessageChain:
    items = validate_exported_files(query, file_ids)
    context = run_artifact_context(query)
    components = []
    for item in items:
        result = await ap.artifact_service.read_run_output(context, item['artifact_id'])
        encoded = base64.b64encode(result['content']).decode('ascii')
        if item['type'] in {'Image', 'Voice'}:
            encoded = f'data:{item["mime_type"]};base64,{encoded}'
        if item['type'] == 'Image':
            components.append(pm.Image(base64=encoded))
        elif item['type'] == 'Voice':
            components.append(pm.Voice(base64=encoded))
        else:
            components.append(pm.File(name=item['name'], base64=encoded))
    if consume:
        mark_exported_files(query, file_ids)
    return pm.MessageChain(components)


#: The durable workspace of the workspace assistant, see ``assistant.py``.
ASSISTANT_WORKSPACE = 'assistant'


class RunnerBoxService:
    def __init__(self, box):
        self.box = box

    async def status(self, context):
        status = await self.box.get_status(context)
        capacity = status.get('capacity', {})
        return {
            'enabled': self.box.enabled,
            'available': status.get('available', False),
            'limit': capacity.get('limit'),
            'used': capacity.get('used'),
            'remaining': capacity.get('remaining'),
            'required_reuse_key': 'global' if self.box.managed_admission_required else None,
            'reason': status.get('connector_error'),
        }

    async def sessions(self, context):
        # Do not hide connection failures behind an empty list.
        return [item for item in await self._all_sessions(context) if not item.get('durable_workspace')]

    async def _all_sessions(self, context):
        context = await self.box.require_workspace_sandbox(context)
        return await self.box.client.get_sessions(action_context=self.box._action_context(context))

    @staticmethod
    def public_session(item):
        return {'id': item['session_id'], 'status': item.get('status', 'idle')}

    async def _pin_selection(self, context, query):
        if query is not None and not hasattr(query, '_sandbox_e2b_config'):
            selection = await self.box.resolve_workspace_selection(context)
            if not hasattr(query, '_sandbox_backend'):
                object.__setattr__(query, '_sandbox_backend', selection['backend'])
            object.__setattr__(query, '_sandbox_e2b_config', selection['e2b'])
            object.__setattr__(query, '_sandbox_limits', selection.get('limits', {}))

    async def acquire(self, context, data, query=None):
        await self._pin_selection(context, query)
        request = BoxAcquireRequest.model_validate(data)
        key = request.reuse_key
        if self.box.managed_admission_required:
            if key != 'global':
                raise BoxValidationError('This deployment requires the global Box reuse key')
            session_id = 'global'
        else:
            session_id = 'runner-' + hashlib.sha256(key.encode()).hexdigest()
        # Plugin options cannot override policy, host mounts, or execution identity.
        names = request.options.get('mounts', [])
        if not isinstance(names, list) or len(names) > 16 or any(not isinstance(name, str) for name in names):
            raise BoxValidationError('Box mounts must be a list of at most 16 names')
        if set(request.options) - {'image', 'mounts'}:
            raise BoxValidationError(
                'Only the Box image and mount names can be specified; resource limits are Host-owned'
            )
        if names:
            if self.box.managed_admission_required or self.box.file_transfer_mode != 'network':
                raise BoxValidationError(
                    'Local mounts require self-hosted Docker with box.file_transfer_mode=network '
                    'and box.workspace_mode=private. Save any shared workspace files before switching modes.'
                )
            session_id += '-mounts-' + hashlib.sha256(json.dumps(sorted(names)).encode()).hexdigest()
        spec = {'session_id': session_id, **{key: value for key, value in request.options.items() if key != 'mounts'}}
        if names:
            spec['local_mounts'] = names
        from ..provider.tools.loaders.skill import build_execution_mounts

        mounts = build_execution_mounts(self.box.ap, query) if query is not None else []
        backend = getattr(query, '_sandbox_backend', None) if query is not None else None
        result = await self.box.create_session(
            context,
            spec,
            trusted_read_only_mounts=mounts,
            selected_backend=backend,
            selected_e2b_config=getattr(query, '_sandbox_e2b_config', None) if query is not None else None,
            selected_limits=getattr(query, '_sandbox_limits', None) if query is not None else None,
            query=query,
        )
        return self.public_session(result)

    async def bind(self, context, query, run_id, box_id, *, durable=None):
        # A durable workspace belongs to its owner alone: nothing else can name it.
        if getattr(query, '_run_files_closing', False):
            raise BoxValidationError(t('Run file access has ended.'))
        await self._pin_selection(context, query)
        current = getattr(query, '_box_binding', None)
        if current is not None:
            binding_for(query)
            if current.run_id != run_id or current.session_id != box_id:
                raise BoxValidationError('A run cannot change its Box after binding')
            return self.binding_info(current)
        sessions = await self._all_sessions(context)
        if getattr(query, '_run_files_closing', False):
            raise BoxValidationError(t('Run file access has ended.'))
        item = next(
            (
                item
                for item in sessions
                if item['session_id'] == box_id and (item.get('durable_workspace') or None) == durable
            ),
            None,
        )
        if item is None:
            raise BoxValidationError('Box not found in the current Workspace')
        backend = getattr(query, '_sandbox_backend', None)
        if backend is not None and item.get('backend_name') != backend:
            raise BoxValidationError('Box does not match the task sandbox backend')
        current = getattr(query, '_box_binding', None)
        if current is not None:
            binding_for(query)
            if current.run_id != run_id or current.session_id != box_id:
                raise BoxValidationError('A run cannot change its Box after binding')
            return self.binding_info(current)
        fields = ('image', 'network', 'cpus', 'memory_mb', 'pids_limit', 'read_only_rootfs', 'persistent')
        spec = {key: item[key] for key in fields if key in item}
        if item.get('local_mounts'):
            spec['local_mounts'] = item['local_mounts']
        if backend is not None:
            spec['backend'] = backend
        limits = getattr(query, '_sandbox_limits', {}) or {}
        if limits.get('config') and '-limits-' + limits['revision'] not in box_id:
            raise BoxValidationError('Box does not match the task workspace limits')
        if limits.get('config'):
            spec = self.box._apply_workspace_limits(spec, limits)
        selected_config = getattr(query, '_sandbox_e2b_config', None)
        if item.get('backend_name') == 'e2b' and selected_config is not None:
            suffix = '-backend-e2b' + ('-' + selected_config['revision'] if selected_config else '')
            if not item['session_id'].endswith(suffix):
                raise BoxValidationError('Box does not match the task E2B configuration')
        if item.get('backend_name') == 'e2b' and selected_config:
            spec['e2b_config'] = selected_config['config']
        from ..provider.tools.loaders.skill import build_execution_mounts

        generation = None
        if self.box.file_transfer_mode == 'network':
            generation = item.get('session_generation')
            if not isinstance(generation, str) or not generation:
                raise BoxValidationError(
                    'Box Runtime does not expose session generations; upgrade Core and Box Runtime together'
                )
        binding = RunBoxBinding(
            run_id,
            box_id,
            spec,
            run_id,
            session_generation=generation,
            read_only_mounts=build_execution_mounts(self.box.ap, query),
        )
        object.__setattr__(query, '_box_binding', binding)
        return self.binding_info(binding)

    @staticmethod
    def binding_info(binding):
        return {
            'box_id': binding.session_id,
            'outbox': f'/workspace/outbox/{binding.io_scope}',
        }

    async def import_attachments(self, query, attachment_ids):
        binding = binding_for(query)
        available = input_files(query)
        ids = list(available) if attachment_ids is None else attachment_ids
        if not isinstance(ids, list) or any(type(key) is not str or key not in available for key in ids):
            raise BoxValidationError('Unknown input attachment reference')
        if len(ids) != len(set(ids)):
            raise BoxValidationError('Duplicate input attachment reference')
        async with binding.lock:
            binding_for(query)
            for key in ids:
                if key in binding.imported:
                    continue
                transfer = copy.copy(query)
                # Each input has its own directory: repeated imports cannot erase other files.
                scope = f'{binding.io_scope}-{hashlib.sha256(key.encode()).hexdigest()}'
                binding.import_scopes.add(scope)
                object.__setattr__(transfer, '_box_binding', replace(binding, io_scope=scope))
                component = available[key]
                resolved = None
                if key in getattr(query, '_input_artifact_ids', frozenset()):
                    authorized = await self.box.ap.artifact_service.read_bound_run_input(
                        run_artifact_context(query),
                        key,
                        max_bytes=self.box._ATTACHMENT_MAX_BYTES,
                    )
                    if self.box.file_transfer_mode == 'network':
                        resolved = (component, authorized['content'])
                    else:
                        component = component.model_copy(
                            update={
                                'base64': base64.b64encode(authorized['content']).decode('ascii'),
                                'url': '',
                                'path': '',
                            }
                        )
                if resolved is not None:
                    items = await self.box.materialize_inbound_attachments(transfer, resolved=resolved)
                else:
                    transfer.message_chain = pm.MessageChain([component])
                    items = await self.box.materialize_inbound_attachments(transfer)
                if not items:
                    raise BoxValidationError(f'Failed to import input attachment {key}')
                binding.imported[key] = {'id': key, **items[0]}
            return {'items': [binding.imported[key] for key in ids]}

    async def export_files(self, query, paths):
        binding = binding_for(query)
        if not isinstance(paths, list) or not paths or len(paths) > self.box._ATTACHMENT_MAX_FILES:
            raise BoxValidationError(f'paths must contain 1 to {self.box._ATTACHMENT_MAX_FILES} file paths')
        if any(
            not isinstance(p, str)
            or not p.startswith('/')
            or '\\' in p
            or '\x00' in p
            or any(c in {'', '.', '..'} for c in p.split('/')[1:])
            for p in paths
        ):
            raise BoxValidationError('paths must be normalized absolute sandbox file paths')
        if len(set(paths)) != len(paths):
            raise BoxValidationError('Duplicate export file paths')
        async with binding.lock:
            binding_for(query)
            items = await self.box.collect_selected_files(query, paths)
            unseen = {}
            for item in items:
                if 'content' in item:
                    data, mime_type, digest = item['content'], item['mime_type'], item['digest']
                else:
                    prefix, separator, payload = item['base64'].partition(';base64,')
                    mime_type = (
                        prefix.removeprefix('data:')
                        if separator
                        else (mimetypes.guess_type(item['name'])[0] or 'application/octet-stream')
                    )
                    data = base64.b64decode(payload if separator else prefix, validate=True)
                    digest = hashlib.sha256(data).hexdigest()
                fingerprint = (item.get('_outbox_path', item['name']), item['type'], digest)
                if fingerprint not in binding.exported_fingerprints:
                    unseen[fingerprint] = (item, data, mime_type)
            if len(binding.exported) + len(unseen) > 100:
                first = next(iter(unseen.values()))[0]
                raise export_error(
                    'run_files',
                    limit=100,
                    actual=len(binding.exported) + len(unseen),
                    remaining=max(0, 100 - len(binding.exported)),
                    path=first.get('_outbox_path', first['name']),
                    absolute_path=True,
                )
            total_bytes = sum(x['size'] for x in binding.exported.values())
            batch_bytes = sum(len(data) for _, data, _ in unseen.values())
            if unseen and total_bytes + batch_bytes > self.box._ATTACHMENT_MAX_TOTAL_BYTES:
                first = next(iter(unseen.values()))[0]
                raise export_error(
                    'run_bytes',
                    limit=self.box._ATTACHMENT_MAX_TOTAL_BYTES,
                    actual=total_bytes + batch_bytes,
                    remaining=max(0, self.box._ATTACHMENT_MAX_TOTAL_BYTES - total_bytes),
                    path=first.get('_outbox_path', first['name']),
                    absolute_path=True,
                )
            pending = {}
            fingerprints = {}
            context = run_artifact_context(query)
            # Register the complete batch before accepting handles or removing any source file.
            async with self.box.ap.persistence_mgr.tenant_uow(context.workspace_uuid):
                for fingerprint, (item, data, mime_type) in unseen.items():
                    metadata = await self.box.ap.artifact_service.create_run_output(
                        context,
                        item['name'],
                        data,
                        mime_type,
                    )
                    key = str(uuid.uuid4())
                    pending[key] = {
                        **metadata,
                        'id': key,
                        'artifact_id': metadata['id'],
                        'name': item['name'],
                        'type': item['type'],
                        'size': len(data),
                        'mime_type': metadata['mime_type'],
                        'digest': metadata['digest'],
                    }
                    fingerprints[fingerprint] = key
                if binding.closing or getattr(query, '_run_files_closing', False):
                    raise BoxValidationError(t('Run file access has ended.'))
            # Commit may have awaited across finalization after the last transaction check.
            await self._reject_closed_export(query, binding, context)
            binding.exported.update(pending)
            binding.exported_fingerprints.update(fingerprints)
            try:
                warning = await self.box.clear_selected_files(query, items)
            except Exception:
                warning = 'Files accepted, but cleanup failed; do not repeat delivery.'
            await self._reject_closed_export(query, binding, context)
            return {
                'warning': warning,
                'items': [dict(item) for key, item in binding.exported.items() if key not in binding.submitted],
            }

    async def _reject_closed_export(self, query, binding, context):
        if binding.closing or getattr(query, '_run_files_closing', False):
            try:
                await self.box.ap.artifact_service.expire_run_outputs(context)
            except Exception as exc:
                self.box.ap.logger.warning(f'Failed to expire outputs from a closed run: {exc}')
            raise BoxValidationError(t('Run file access has ended.'))

    async def read_file(self, query, file_id, **options):
        from ..storage.artifact_reader import read_artifact_content

        binding = binding_for(query)
        async with binding.lock:
            binding_for(query)
            if binding.read_content_bytes >= self.box._ATTACHMENT_MAX_TOTAL_BYTES:
                raise BoxValidationError(t('Run file content budget is exhausted.'))
            item = validate_exported_files(query, [file_id], allow_submitted=True)[0]
            result = await self.box.ap.artifact_service.read_run_output(
                run_artifact_context(query),
                item['artifact_id'],
            )
            contents = await read_artifact_content(result['content'], result['metadata'], **options)
            returned_bytes = len(json.dumps(contents, ensure_ascii=False).encode('utf-8'))
            if binding.read_content_bytes + returned_bytes > self.box._ATTACHMENT_MAX_TOTAL_BYTES:
                raise BoxValidationError(t('Run file content budget is exhausted.'))
            binding.read_content_bytes += returned_bytes
            return {'contents': contents}

    async def commit_files(self, query, file_ids):
        binding = binding_for(query)
        async with binding.lock:
            items = validate_exported_files(query, file_ids, allow_submitted=True)
            if not items:
                raise BoxValidationError('file_ids must contain at least one exported file ID')
            context = run_artifact_context(query)
            result = await self.box.ap.artifact_service.commit_run_outputs(
                context,
                [item['artifact_id'] for item in items],
                publication=getattr(query, '_output_publication', None),
            )
            for item, metadata in zip(items, result, strict=True):
                item.update({**metadata, 'id': item['id'], 'artifact_id': metadata['id']})
            return {'items': [dict(item) for item in items]}
