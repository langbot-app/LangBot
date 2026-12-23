"""Runner-owned Box selection over Host-owned execution and file services."""

from __future__ import annotations

import copy
import asyncio
import base64
import hashlib
import mimetypes
import uuid
from dataclasses import dataclass, field, replace

from langbot_plugin.api.entities.builtin.platform import message as pm
from langbot_plugin.api.entities.builtin.runner.box import BoxAcquireRequest
from langbot_plugin.box.errors import BoxSessionNotFoundError, BoxValidationError
from .binding import BoxScope, SessionHandle
from .compat import box_api
from .export_errors import export_error
from ..agent.runner.output_files import (
    MAX_RUN_OUTPUT_FILES,
    RunOutputs,
    authorize_output_delivery,
    commit_run_files,
    outputs_for,
    read_run_file,
    run_artifact_context,
    validate_exported_files,
)
from ..api.http.service.tenant import require_workspace_uuid
from ..entity.shared_sandbox import SharedSandbox
from ..i18n import t


@dataclass
class RunBoxBinding:
    run_id: str
    session_id: str
    spec: dict = field(repr=False)
    io_scope: str
    session_generation: str | None = None
    imported: dict = field(default_factory=dict)
    outputs: RunOutputs | None = None
    exported_fingerprints: dict = field(default_factory=dict)
    import_scopes: set[str] = field(default_factory=set)
    closing: bool = False
    timed_out_reset: bool = False
    recovery_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    timeout_recovery_supported: bool = False
    backend_name: str | None = None
    sandbox_config_revision: int | None = None
    needs_file_cleanup: bool = True
    recovered_generations: dict[str, str] = field(default_factory=dict)
    imported_generation: str | None = None
    scope: BoxScope | None = None
    pending_inputs: dict[str, dict] = field(default_factory=dict)
    input_digests: dict[str, str] = field(default_factory=dict)
    retains_workspace_on_timeout: bool | None = None

    def __post_init__(self):
        if self.outputs is None:
            self.outputs = RunOutputs(self.run_id)

    @property
    def handle(self) -> SessionHandle | None:
        if self.scope is None or not self.session_generation:
            return None
        return SessionHandle(
            self.scope, self.session_id, self.session_generation, self.backend_name, self.sandbox_config_revision
        )

    def input_scope(self, key: str) -> str:
        return f'{self.io_scope}-{hashlib.sha256(key.encode()).hexdigest()}'

    def is_timeout_recovery_ancestor(self, older: str, newer: str) -> bool:
        """Follow only validated timeout successors recorded on this binding."""
        seen = set()
        while older in self.recovered_generations and older not in seen:
            seen.add(older)
            older = self.recovered_generations[older]
            if older == newer:
                return newer not in seen
        return False

    @property
    def exported(self):
        return self.outputs.exported

    @property
    def submitted(self):
        return self.outputs.submitted

    @property
    def lock(self):
        return self.outputs.lock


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


def mark_exported_files(query, file_ids: list[str]):
    validate_exported_files(query, file_ids, allow_closed=True)
    outputs_for(query, allow_closed=True).submitted.update(file_ids)


def _encode_attachment(content: bytes, item: dict) -> str:
    encoded = base64.b64encode(content).decode('ascii')
    if item['type'] in {'Image', 'Voice'}:
        return f'data:{item["mime_type"]};base64,{encoded}'
    return encoded


async def exported_message(ap, query, file_ids: list[str], *, consume: bool = False) -> pm.MessageChain:
    items = validate_exported_files(query, file_ids)
    context = run_artifact_context(query)
    components = []
    for item in items:
        result = await ap.artifact_service.read_run_output(context, item['artifact_id'])
        encoded = await asyncio.to_thread(_encode_attachment, result['content'], item)
        if item['type'] == 'Image':
            components.append(pm.Image(base64=encoded))
        elif item['type'] == 'Voice':
            components.append(pm.Voice(base64=encoded))
        else:
            components.append(pm.File(name=item['name'], base64=encoded))
    if consume:
        await authorize_output_delivery(ap, query)
        mark_exported_files(query, file_ids)
    return pm.MessageChain(components)


#: The durable workspace of the workspace assistant, see ``assistant.py``.
ASSISTANT_WORKSPACE = 'assistant'


def _require_current_run(query, receipts):
    # The orchestrator replaces the receipt dictionary before reusing a Query.
    # A late await must never install the old selection onto the next run.
    if getattr(query, '_run_files_closing', False) or getattr(query, '_box_acquisitions', None) is not receipts:
        raise BoxValidationError(t('Run file access has ended.'))


async def acquire_run_session(box, context, query, spec, backend, *, scope=None, shared=None):
    """Register the same run both on initial acquisition and after a command timeout."""
    agent_turn = getattr(query, '_agent_box_turn', None)
    if agent_turn is not None:
        return await agent_turn.acquire(box, context, query, spec)
    turn = getattr(query, '_managed_box_turn', None)
    receipts = getattr(query, '_box_acquisitions', None)

    async def create(token=None):
        _require_current_run(query, receipts)
        if turn and turn.closed:
            raise BoxValidationError(t('Run file access has ended.'))
        if shared is not None and shared.receipt is not None:
            spec['expected_session_generation'] = shared.receipt[1]
        elif scope is not None and receipts is not None:
            session_id = spec['session_id']
            # Pin the repeat CREATE itself. Rejecting its reply after a timeout
            # would leave an unrelated VM occupying the slot and break recovery.
            current = getattr(query, '_box_binding', None)
            previous = current.handle if isinstance(current, RunBoxBinding) else None
            if previous is None or not previous.matches_logical_id(session_id):
                previous = next((h for h in receipts.values() if h.matches_logical_id(session_id)), None)
            if previous is not None:
                if previous.scope != scope:
                    raise BoxValidationError(t('Box not found in the current Workspace'))
                spec['expected_session_generation'] = previous.generation
        return await box.create_session(
            context,
            {**spec, 'managed_turn_id': token} if token else spec,
            selected_backend=backend,
            selected_e2b_config=getattr(query, '_sandbox_e2b_config', None),
            selected_limits=getattr(query, '_sandbox_limits', None),
            query=query,
        )

    return await turn.acquire(getattr(box, 'client', None), create) if turn else await create()


class RunnerBoxService:
    def __init__(self, box):
        self.box = box

    @staticmethod
    def _shared_sandbox(context, query) -> SharedSandbox | None:
        shared = getattr(query, '_sandbox_scope', None)
        if shared is None:
            return None
        workspace = require_workspace_uuid(context)
        if isinstance(shared, str) and shared.startswith('scheduled-'):
            # Legacy scheduled queries provide only the host-derived scope.
            shared = SharedSandbox(workspace, shared)
            shared.receipt = getattr(query, '_scheduled_box_receipt', None)
        if not isinstance(shared, SharedSandbox) or getattr(query, '_agent_box_turn', None) is not None:
            raise BoxValidationError('Invalid shared sandbox scope')
        shared.require_workspace(workspace)
        return shared

    @staticmethod
    def _visible(query, item) -> bool:
        # Even when two nodes share one Box, each must acquire it before binding.
        scope = getattr(query, '_sandbox_scope', None)
        if scope is None:
            return not item['session_id'].startswith(('scheduled-', 'workflow-'))
        return (item['session_id'], item.get('session_generation')) == getattr(query, '_scheduled_box_receipt', None)

    async def status(self, context, query=None):
        shared = self._shared_sandbox(context, query)
        status = await self.box.get_status(context)
        capacity = status.get('capacity', {})
        scope = shared.scope if shared else None
        global_only = (
            self.box.managed_admission_required
            and status.get('available')
            and not await self.box.custom_session_scope(context)
        )
        if scope and global_only:
            raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        return {
            'enabled': self.box.enabled,
            'available': status.get('available', False),
            'limit': capacity.get('limit'),
            'used': capacity.get('used'),
            'remaining': capacity.get('remaining'),
            'required_reuse_key': 'global' if global_only else scope,
            'reason': status.get('connector_error'),
        }

    async def sessions(self, context, query=None, *, installation_uuid=None):
        self._shared_sandbox(context, query)
        agent_turn = getattr(query, '_agent_box_turn', None)
        if agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
            if not agent_turn.receipt:
                return []
            return [
                item
                for item in await self._all_sessions(context)
                if item.get('durable_workspace') == agent_turn.name
                and SessionHandle.from_session(BoxScope.for_run(context, query, None), item) == agent_turn.receipt
            ]
        # Do not hide connection failures behind an empty list.
        return [
            item
            for item in await self._all_sessions(context)
            if not item.get('durable_workspace') and self._visible(query, item)
        ]

    async def _all_sessions(self, context):
        context = await self.box.require_workspace_sandbox(context)
        return await self.box.client.get_sessions(action_context=box_api(self.box).action_context(context))

    async def _session(self, context, box_id):
        context = await self.box.require_workspace_sandbox(context)
        action = box_api(self.box).action_context(context)
        get_session = getattr(self.box.client, 'get_session', None)
        if callable(get_session):
            try:
                return await get_session(box_id, action_context=action)
            except BoxSessionNotFoundError:
                return None
        # Compatibility for embedded providers without point lookup. Never
        # downgrade a failed point lookup into a new, unpinned list operation.
        sessions = await self.box.client.get_sessions(action_context=action)
        return next((item for item in sessions if item['session_id'] == box_id), None)

    @staticmethod
    def public_session(item):
        return {'id': item['session_id'], 'status': item.get('status', 'idle')}

    async def _pin_selection(self, context, query):
        if not self.box.managed_admission_required and query is not None and not hasattr(query, '_sandbox_e2b_config'):
            receipts = getattr(query, '_box_acquisitions', None)
            selection = await self.box.resolve_workspace_selection(context)
            _require_current_run(query, receipts)
            if hasattr(query, '_sandbox_e2b_config'):
                # Another acquisition already froze this run's settings.
                return
            if not hasattr(query, '_sandbox_backend'):
                object.__setattr__(query, '_sandbox_backend', selection['backend'])
            object.__setattr__(query, '_sandbox_e2b_config', selection['e2b'])
            object.__setattr__(query, '_sandbox_limits', selection.get('limits', {}))

    async def acquire(self, context, data, query=None, *, installation_uuid=None):
        shared = self._shared_sandbox(context, query)
        scope = BoxScope.for_run(context, query, shared)
        receipts = getattr(query, '_box_acquisitions', None)
        _require_current_run(query, receipts)
        if query is not None and receipts is None:
            receipts = {}
            object.__setattr__(query, '_box_acquisitions', receipts)
        await self._pin_selection(context, query)
        request = BoxAcquireRequest.model_validate(data)
        key = request.reuse_key
        agent_turn = getattr(query, '_agent_box_turn', None)
        if shared is not None:
            if key != shared.scope:
                raise BoxValidationError('The run requires its own sandbox scope')
            if self.box.managed_admission_required and not await self.box.custom_session_scope(context):
                raise BoxValidationError('Isolated sandbox scopes are unavailable on this plan')
        elif agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
        session_id = scope.logical_id(key, managed=self.box.managed_admission_required)
        # Plugin options cannot override policy, host mounts, or execution identity.
        if 'mounts' in request.options or 'local_mounts' in request.options:
            raise BoxValidationError(
                'Local Box mounts are no longer supported; remove mounts from the runner configuration'
            )
        if set(request.options) - {'image'}:
            raise BoxValidationError('Only the Box image can be specified; resource limits are Host-owned')
        spec = {'session_id': session_id, **request.options}
        _require_current_run(query, receipts)
        backend = getattr(query, '_sandbox_backend', None) if query is not None else None
        result = await acquire_run_session(self.box, context, query, spec, backend, scope=scope, shared=shared)
        _require_current_run(query, receipts)
        if shared is not None:
            object.__setattr__(query, '_scheduled_box_receipt', shared.pin(result))
        if receipts is not None:
            # Keep the first receipt, even if a second acquire raced a replacement.
            # A legacy bind sends only the logical ID and cannot disambiguate them.
            handle = SessionHandle.from_session(scope, result)
            if receipts.setdefault(handle.session_id, handle) != handle:
                raise BoxValidationError(
                    t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
                )
        return self.public_session(result)

    async def bind(
        self,
        context,
        query,
        run_id,
        box_id,
        *,
        durable=None,
        installation_uuid=None,
        acquired: SessionHandle | None = None,
    ):
        shared = self._shared_sandbox(context, query)
        scope = BoxScope.for_run(context, query, shared)
        receipts = getattr(query, '_box_acquisitions', None)
        # A durable workspace belongs to its owner alone: nothing else can name it.
        if getattr(query, '_run_files_closing', False):
            raise BoxValidationError(t('Run file access has ended.'))
        await self._pin_selection(context, query)
        agent_turn = getattr(query, '_agent_box_turn', None)
        if agent_turn is not None:
            agent_turn.authorize(context, installation_uuid)
            if run_id != agent_turn.run_id or not agent_turn.receipt or agent_turn.receipt.session_id != box_id:
                raise BoxValidationError(t('Box not found in the current Workspace'))
            durable = agent_turn.name
        current = getattr(query, '_box_binding', None)
        if current is not None:
            binding_for(query)
            if current.run_id != run_id or current.session_id != box_id or (current.scope and current.scope != scope):
                raise BoxValidationError('A run cannot change its Box after binding')
            return self.binding_info(current)
        item = await self._session(context, box_id)
        _require_current_run(query, receipts)
        if (
            item is None
            or item['session_id'] != box_id
            or (item.get('durable_workspace') or None) != durable
            or not self._visible(query, item)
        ):
            raise BoxValidationError(t('Box not found in the current Workspace'))
        if (
            self.box.managed_admission_required
            and item.get('backend_name') == 'opensandbox'
            and (box_id == 'assistant' or item.get('network') == 'on')
            and not (box_id == 'assistant' and getattr(query, '_managed_assistant', False) is True)
        ):
            raise BoxValidationError(t('Box not found in the current Workspace'))
        backend = getattr(query, '_sandbox_backend', None)
        if backend is not None and item.get('backend_name') != backend:
            raise BoxValidationError('Box does not match the task sandbox backend')
        fields = ('image', 'network', 'cpus', 'memory_mb', 'pids_limit', 'read_only_rootfs', 'persistent')
        spec = {key: item[key] for key in fields if key in item}
        if backend is not None:
            spec['backend'] = backend
        if not self.box.managed_admission_required:
            limits = getattr(query, '_sandbox_limits', {}) or {}
            if limits.get('config') and '-limits-' + limits['revision'] not in box_id:
                raise BoxValidationError('Box does not match the task workspace limits')
            if limits.get('config'):
                spec = box_api(self.box).apply_workspace_limits(spec, limits)
            selected_config = getattr(query, '_sandbox_e2b_config', None)
            if item.get('backend_name') == 'e2b' and selected_config is not None:
                suffix = '-backend-e2b' + ('-' + selected_config['revision'] if selected_config else '')
                if not item['session_id'].endswith(suffix):
                    raise BoxValidationError('Box does not match the task E2B configuration')
            if item.get('backend_name') == 'e2b' and selected_config:
                spec['e2b_config'] = selected_config['config']
        handle = SessionHandle.from_session(scope, item)
        generation = handle.generation
        if agent_turn is not None:
            if agent_turn.receipt != handle:
                raise BoxValidationError(t('The Agent workspace session has been replaced'))
            spec.update(
                durable_workspace=agent_turn.name,
                durable_turn_id=agent_turn.id,
                workspace_quota_mb=agent_turn.quota_mb,
            )
        # Selecting a visible pre-existing Box without acquire remains supported.
        # A run which acquired this ID must bind exactly the observed incarnation.
        expected = acquired or (receipts or {}).get(box_id)
        if expected is not None and expected != handle:
            raise BoxValidationError(
                t('Bound Box generation is no longer available; start a new run and explicitly acquire a Box')
            )
        turn = getattr(query, '_managed_box_turn', None)
        managed = bool(turn and item.get('managed_turn_supported') and not durable)
        if managed:
            await turn.bind(self.box.client, run_id, box_id, generation)
            _require_current_run(query, receipts)
        current = getattr(query, '_box_binding', None)
        if current is not None:
            binding_for(query)
            if current.run_id != run_id or current.session_id != box_id or (current.scope and current.scope != scope):
                raise BoxValidationError('A run cannot change its Box after binding')
            return self.binding_info(current)
        binding = RunBoxBinding(
            run_id,
            box_id,
            spec,
            run_id,
            session_generation=generation,
            needs_file_cleanup=not managed,
            timeout_recovery_supported=item.get('timeout_recovery_supported') is True,
            retains_workspace_on_timeout=item.get('retains_workspace_on_timeout'),
            scope=handle.scope,
            backend_name=handle.backend,
            sandbox_config_revision=handle.config_revision,
            outputs=outputs_for(query, run_id=run_id, create=True),
        )
        object.__setattr__(query, '_box_binding', binding)
        return self.binding_info(binding)

    @staticmethod
    def binding_info(binding):
        return {
            'box_id': binding.session_id,
            'outbox': f'/workspace/outbox/{binding.io_scope}',
        }

    async def _import_one(self, query, binding: RunBoxBinding, key, component):
        transfer = copy.copy(query)
        # Each input has a stable directory, including on a verified successor.
        scope = binding.input_scope(key)
        binding.import_scopes.add(scope)
        object.__setattr__(transfer, '_box_binding', replace(binding, io_scope=scope))
        if key in getattr(query, '_input_artifact_ids', frozenset()):
            authorized = await self.box.ap.artifact_service.read_bound_run_input(
                run_artifact_context(query),
                key,
                max_bytes=box_api(self.box).ATTACHMENT_MAX_BYTES,
            )
            return await self.box.materialize_inbound_attachments(transfer, resolved=(component, authorized['content']))
        transfer.message_chain = pm.MessageChain([component])
        return await self.box.materialize_inbound_attachments(transfer)

    async def restore_pending_inputs(self, query, binding: RunBoxBinding) -> None:
        """Under recovery_lock, restore only refs successfully imported into the retired Box."""
        if not binding.pending_inputs:
            return
        generation = binding.session_generation
        available = input_files(query)
        # A retained directory can contain user edits. On older managed OpenSandbox
        # peers the presence of a file pool is unknown, so only verify the file.
        retained = (
            binding.spec.get('durable_workspace')
            or binding.retains_workspace_on_timeout is True
            or (
                binding.retains_workspace_on_timeout is not False
                and self.box.managed_admission_required
                and binding.backend_name == 'opensandbox'
            )
        )
        for key, previous in list(binding.pending_inputs.items()):
            if binding_for(query) is not binding or binding.outputs.closed:
                raise BoxValidationError(t('Run file access has ended.'))
            if key not in available:
                raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            if retained:
                context = await self.box.require_workspace_sandbox(self.box._query_execution_context(query))
                content = await self.box.client.download_file(
                    binding.session_id,
                    previous['path'],
                    action_context=box_api(self.box).action_context(context),
                    expected_session_generation=generation,
                )
                await self.box._validated_execution_context(context)
                scope = binding.input_scope(key)
                if hashlib.sha256(content).hexdigest() != binding.input_digests.get(scope):
                    raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            else:
                items = await self._import_one(query, binding, key, available[key])
                if not items or items[0].get('path') != previous['path']:
                    raise BoxValidationError(t('The Box input could not be restored. Start a new run.'))
            if binding_for(query) is not binding or binding.outputs.closed:
                raise BoxValidationError(t('Run file access has ended.'))
            if generation != binding.session_generation or binding.timed_out_reset:
                raise BoxValidationError(t('The Box generation changed during attachment import'))
            binding.imported[key] = binding.pending_inputs.pop(key)

    async def import_attachments(self, query, attachment_ids):
        binding = binding_for(query)
        available = input_files(query)
        ids = list(available) if attachment_ids is None else attachment_ids
        if not isinstance(ids, list) or any(type(key) is not str or key not in available for key in ids):
            raise BoxValidationError('Unknown input attachment reference')
        if len(ids) != len(set(ids)):
            raise BoxValidationError('Duplicate input attachment reference')
        for _ in range(2):
            if (binding.timed_out_reset or binding.pending_inputs) and binding.session_generation is not None:
                await self.box._recover_timed_out_binding(query, binding)
            async with binding.recovery_lock:
                if binding_for(query) is not binding or binding.outputs.closed:
                    raise BoxValidationError(t('Run file access has ended.'))
                if (binding.timed_out_reset or binding.pending_inputs) and binding.session_generation is not None:
                    continue
                generation = binding.session_generation
                if binding.imported_generation != generation:
                    binding.imported.clear()
                    binding.imported_generation = generation
                results = {}
                retry_generation = False
                for key in ids:
                    if binding.session_generation != generation or binding.timed_out_reset:
                        retry_generation = True
                        break
                    if key in binding.imported:
                        results[key] = binding.imported[key]
                        continue
                    try:
                        items = await self._import_one(query, binding, key, available[key])
                    except BoxSessionNotFoundError:
                        migrated = (
                            generation is not None
                            and binding.session_generation is not None
                            and binding.is_timeout_recovery_ancestor(generation, binding.session_generation)
                        )
                        if migrated or binding.timed_out_reset:
                            retry_generation = True
                            break
                        raise
                    if binding.session_generation != generation or binding.timed_out_reset:
                        retry_generation = True
                        break
                    if binding_for(query) is not binding or binding.outputs.closed:
                        raise BoxValidationError(t('Run file access has ended.'))
                    if not items:
                        raise BoxValidationError(f'Failed to import input attachment {key}')
                    entry = {'id': key, **items[0]}
                    binding.imported[key] = entry
                    results[key] = entry
                if not retry_generation:
                    return {'items': [results[key] for key in ids]}
        raise BoxValidationError(t('The Box generation changed during attachment import'))

    async def export_files(self, query, paths):
        binding = binding_for(query)
        if not isinstance(paths, list) or not paths or len(paths) > box_api(self.box).ATTACHMENT_MAX_FILES:
            raise BoxValidationError(f'paths must contain 1 to {box_api(self.box).ATTACHMENT_MAX_FILES} file paths')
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
            selected = []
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
                selected.append(fingerprint)
                if fingerprint not in binding.exported_fingerprints:
                    unseen[fingerprint] = (item, data, mime_type)
            if len(binding.exported) + len(unseen) > MAX_RUN_OUTPUT_FILES:
                first = next(iter(unseen.values()))[0]
                raise export_error(
                    'run_files',
                    limit=MAX_RUN_OUTPUT_FILES,
                    actual=len(binding.exported) + len(unseen),
                    remaining=max(0, MAX_RUN_OUTPUT_FILES - len(binding.exported)),
                    path=first.get('_outbox_path', first['name']),
                    absolute_path=True,
                )
            total_bytes = sum(x['size'] for x in binding.exported.values())
            batch_bytes = sum(len(data) for _, data, _ in unseen.values())
            if unseen and total_bytes + batch_bytes > box_api(self.box).ATTACHMENT_MAX_TOTAL_BYTES:
                first = next(iter(unseen.values()))[0]
                raise export_error(
                    'run_bytes',
                    limit=box_api(self.box).ATTACHMENT_MAX_TOTAL_BYTES,
                    actual=total_bytes + batch_bytes,
                    remaining=max(0, box_api(self.box).ATTACHMENT_MAX_TOTAL_BYTES - total_bytes),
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
                'selected_ids': [
                    binding.exported_fingerprints[key]
                    for key in selected
                    if binding.exported_fingerprints[key] not in binding.submitted
                ],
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
        return await read_run_file(
            self.box.ap, query, file_id, max_total_bytes=box_api(self.box).ATTACHMENT_MAX_TOTAL_BYTES, **options
        )

    async def commit_files(self, query, file_ids):
        return await commit_run_files(self.box.ap, query, file_ids)
