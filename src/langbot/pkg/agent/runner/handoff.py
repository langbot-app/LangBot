"""Durable, host-only dispatch of isolated Agent events through the existing run ledger."""

from __future__ import annotations

import asyncio
from collections import Counter
import hashlib
import json
import math
import time
from weakref import WeakValueDictionary

from langbot_plugin.api.entities.builtin.runner.delivery import DeliveryContext
from langbot_plugin.api.entities.builtin.runner.event import ActorContext
from langbot_plugin.api.entities.builtin.runner.input import AgentInput

from ...api.application.plugin_permissions import effective_grants, installation_request, load_installation
from ...api.authz import Permission, PermissionDeniedError, require_permission
from ...api.context import ExecutionContext, PrincipalType, RequestContext
from ...entity.persistence.agent_run import HANDOFF_ID_PREFIX
from ...storage.artifact_references import InputHold
from ...storage.artifacts import DelegationPublication
from ..delegation import resolve_delegation
from .config_resolver import RunnerConfigResolver
from .host_models import AgentBinding, AgentEventEnvelope, BindingScope, DeliveryPolicy, ResourcePolicy, StatePolicy
from .run_inputs import InputGrant
from .run_ledger_store import HandoffConflict, RunLedgerStore, TERMINAL_STATUSES
from .runtime_access import require_runtime_access


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _identity(context: RequestContext, request_id: str, *, plugin=False):
    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
        raise ValueError('Expected a stable request ID of 1 to 128 characters')
    if not isinstance(context, RequestContext):
        raise PermissionError('An authenticated caller is required')
    actor = context.principal
    if actor.run_id or actor.actor_account_uuid or actor.support_session_id or actor.processor_uuid:
        if plugin:
            raise PermissionDeniedError('agent.delegation')
        raise PermissionError('An independent dispatch principal is required')
    if plugin:
        if actor.principal_type != PrincipalType.PLUGIN or not actor.installation_uuid:
            raise PermissionDeniedError('agent.delegation')
        identity = actor.installation_uuid
    else:
        identity = {PrincipalType.ACCOUNT: actor.account_uuid, PrincipalType.API_KEY: actor.api_key_uuid}.get(
            actor.principal_type
        )
    if not identity:
        raise PermissionError('An account or named API key is required')
    owner = [actor.principal_type.value, identity]
    # Artifact.owner_id is limited to 36 characters. Keep the full fingerprint separately.
    return HANDOFF_ID_PREFIX + _digest([context.workspace_uuid, owner, request_id])[:32], owner


def _require_dispatch(caller):
    require_permission(caller, Permission.RESOURCE_MANAGE)
    require_permission(caller, Permission.RUNTIME_OPERATE)
    require_permission(caller, Permission.RESOURCE_VIEW)


class EventHandoff:
    """The receipt is the run itself. A notification only wakes the consumer."""

    # A slot covers discovery, claim and execution. AgentConcurrency still owns
    # the saved per-Agent limit, including calls from other sources.
    MAX_ACTIVE = 4
    MAX_PER_WORKSPACE = 2
    RECONCILE_SECONDS = 60

    def __init__(self, ap, orchestrator):
        self.ap = ap
        self.orchestrator = orchestrator
        self._wake = asyncio.Event()
        # Keep idle discovery to one read at a time. Never wait on a Runner under this lock.
        self._probe = asyncio.Lock()
        self._ready: dict[str, None] = {}
        # Only the active parent Host materializes IM input. Serialize conflicting retries
        # before publishing files. The durable queue still arbitrates acceptance.
        self._file_submissions: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    def from_run(self, caller, query, occurrence_id):
        """Create an explicit Host-only step; never expose a manager identity to the Runner."""
        from .file_handoff import RunFileHandoff

        return RunFileHandoff(self, caller, query, occurrence_id)

    def _notify(self, workspace):
        self._ready[workspace] = None
        self._wake.set()

    @property
    def store(self) -> RunLedgerStore:
        return self.orchestrator.journal._get_run_ledger_store()

    async def _authorized_caller(self, caller):
        _require_dispatch(caller)
        sender = await self.ap.artifact_service.resolve_manager_context(ExecutionContext.from_request(caller), caller)
        _require_dispatch(sender)
        return sender

    async def _binding(self, caller, agent_id):
        agent = await self.ap.agent_service.get_agent(caller, agent_id)
        if not agent or agent['kind'] != 'agent':
            raise ValueError('Agent unavailable')
        config, runner_id, settings = RunnerConfigResolver.resolve_agent_config(agent['config'])
        if not runner_id:
            raise ValueError('Agent has no configured Runner')
        # Recheck the original caller at admission and activation. A stored binding
        # does not itself let another account dispatch to a private machine.
        await require_runtime_access(self.ap, caller, runner_id)
        # Neither the submitter nor a serialized event may provide tool, reply, or session grants.
        return AgentBinding(
            binding_id=f'eba:{agent_id}',
            scope=BindingScope(scope_type='agent', scope_id=agent_id),
            event_types=['message.received'],
            runner_id=runner_id,
            runner_config=settings,
            max_concurrent_runs=config.get('max_concurrent_runs', 0),
            agent_id=agent_id,
            processor_id=agent_id,
            processor_type='agent',
            resource_policy=ResourcePolicy(allowed_skill_names=[], allow_plugin_storage=False),
            state_policy=StatePolicy(enable_state=False, state_scopes=[]),
            delivery_policy=DeliveryPolicy(enable_streaming=False, enable_reply=False, enable_interactions=False),
        )

    async def submit(
        self,
        caller,
        request_id,
        agent_id,
        text,
        *,
        source,
        artifact_ids=None,
        ttl_seconds=300,
        execution=None,
        workflow_policy=None,
        expected_target=None,
    ):
        """Acknowledge only after the ledger row and independent input references commit."""
        run_id, owner = _identity(caller, request_id)
        if execution is not None and execution != ExecutionContext.from_request(
            caller, bot_uuid=execution.bot_uuid, pipeline_uuid=execution.pipeline_uuid, query_uuid=execution.query_uuid
        ):
            raise PermissionError('Dispatch requires the original live caller')
        if not isinstance(text, str) or not text.strip() or len(text) > 20_000:
            raise ValueError('Invalid dispatch instruction')
        if (
            not isinstance(source, str)
            or not source
            or len(source) > 64
            or not isinstance(agent_id, str)
            or not agent_id
        ):
            raise ValueError('Invalid event source or target')
        ids = [] if artifact_ids is None else artifact_ids
        if not isinstance(ids, list):
            raise ValueError('Expected a file selection')
        ids = ids.copy()
        request = dict(source=source, text=text, artifact_ids=ids)
        sender = await self._authorized_caller(caller)
        binding = await self._binding(sender, agent_id)
        if workflow_policy is not None:
            if (
                source != 'workflow'
                or agent_id != workflow_policy['target']
                or _digest(binding.model_dump(mode='json')) != expected_target['binding']
            ):
                raise PermissionError('Workflow dispatch target changed')
            request['workflow_policy'] = workflow_policy
        return await self._accept(sender, run_id, owner, request_id, request, binding, run_id, ttl_seconds)

    async def delegate(self, caller, request_id, action_spec, *, timeout_seconds=300):
        """Admit an installation-owned assignment without exposing the Host submission API."""
        run_id, owner = _identity(caller, request_id, plugin=True)
        if not {'agent.list', 'agent.delegation.submit', 'agent.delegation.receipt'}.issubset(
            caller.allowed_operation_ids or ()
        ):
            raise PermissionDeniedError('agent.delegation.submit')
        binding, event, adapter = await resolve_delegation(
            self.ap, ExecutionContext.from_request(caller), owner[1], action_spec, run_id
        )
        request = {'action_spec': adapter['_isolated_schedule'].action_spec}
        if request['action_spec']['private_files']:
            await self.ap.artifact_service.authorize_delegation_files(caller)
        return await self._accept(caller, run_id, owner, request_id, request, binding, event.event_id, timeout_seconds)

    async def _accept(self, sender, run_id, owner, request_id, request, binding, event_id, ttl_seconds):
        if type(ttl_seconds) is not int or not 1 <= ttl_seconds <= 86400:
            raise ValueError('Invalid dispatch lifetime')
        agent_id = binding.agent_id
        fingerprint = _digest([request_id, agent_id, request, ttl_seconds])
        files = self.ap.artifact_service
        ids = request.get('action_spec', request)['artifact_ids']

        async def hold(session):
            await files.replace_input_holds(session, sender, InputHold.queued(run_id), ids)

        row, _ = await self.store.accept_handoff(
            run_id=run_id,
            workspace_id=sender.workspace_uuid,
            runner_id=binding.runner_id,
            agent_id=agent_id,
            event_id=event_id,
            binding_id=binding.binding_id,
            payload=dict(
                owner=owner,
                **(
                    {'parent_run_id': request['parent_run_id'], 'selection': request['selection']}
                    if 'parent_run_id' in request
                    else {}
                ),
                fingerprint=fingerprint,
                request=request,
                target=_digest(binding.model_dump(mode='json')),
                with_files=bool(request.get('action_spec', {}).get('private_files')),
            ),
            deadline_at=time.time() + ttl_seconds,
            hold=hold,
        )
        if row['status'] == 'queued':
            self._notify(sender.workspace_uuid)
        return {'run_id': run_id, 'status': row['status']}

    async def _finish(self, context, run_id, status, reason, token=None):
        async def release(session):
            await self.ap.artifact_service.replace_input_holds(session, context, InputHold.queued(run_id), [])

        return await self.store.finish_handoff(
            workspace_id=context.workspace_uuid,
            run_id=run_id,
            status=status,
            status_reason=reason,
            release=release,
            claim_token=token,
        )

    async def receipt(self, caller, request_id):
        run_id, owner = _identity(caller, request_id)
        files = self.ap.artifact_service
        sender = await self._authorized_caller(caller)
        row = await self.store.get_run(run_id)
        if not row or row['workspace_id'] != sender.workspace_uuid:
            raise FileNotFoundError('Dispatch not found')
        auth = await self.store.get_run_authorization(run_id)
        if auth.get('handoff', {}).get('owner') != owner:
            raise FileNotFoundError('Dispatch not found')
        outputs = await files.published_outputs(sender, [run_id])
        return dict(run_id=run_id, status=row['status'], output_artifact_ids=outputs.get(run_id, []))

    async def wait_for_receipt(self, caller, request_id, deadline):
        """Recheck the durable receipt after a restart or lost notification, without replaying effects.

        The deadline is an absolute Unix timestamp. Even after it passes a confirmed
        terminal result wins. Lack of a final receipt never implies cancellation.
        """
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise ValueError('Expected a finite receipt deadline')
        delay = 0.1
        while True:
            receipt = await self.receipt(caller, request_id)
            if receipt['status'] in TERMINAL_STATUSES:
                return receipt
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError('Assignment did not reach a confirmed terminal state')
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 1.5, 2.0)

    async def cancel(self, caller, request_id):
        receipt = await self.receipt(caller, request_id)
        await self._cancel(caller, receipt['run_id'])
        return await self.receipt(caller, request_id)

    async def _cancel(self, caller, run_id):
        if not await self._finish(caller, run_id, 'cancelled', 'caller_cancelled'):
            await self.store.request_cancel(run_id=run_id, status_reason='caller_cancelled')

    async def delegation_receipt(self, caller, request_id, *, cancel=False):
        run_id, owner = _identity(caller, request_id, plugin=True)
        setting = await load_installation(self.ap, caller.workspace_uuid, owner[1])
        granted = set(effective_grants(self.ap, setting)['workspace_operations']) & (
            caller.allowed_operation_ids or set()
        )
        required = {'agent.delegation.receipt'}
        if cancel:
            required.add('agent.delegation.cancel')
        if not setting.enabled or setting.tombstoned_at or not required <= granted:
            raise PermissionDeniedError('agent.delegation.receipt')
        can_read = {'artifact.read', 'artifact.get'} <= granted
        receipt = await self.store.delegation_receipt(caller.workspace_uuid, run_id, owner, can_read_files=can_read)
        if cancel:
            await self._cancel(caller, run_id)
            return await self.delegation_receipt(caller, request_id)
        outputs = {}
        if receipt.pop('with_files') and can_read:
            outputs = await self.ap.artifact_service.published_outputs(caller, [run_id])
        return {**receipt, 'output_artifact_ids': outputs.get(run_id, [])}

    async def _execute(self, execution, claim, deadline):
        run_id = claim['run_id']
        payload = claim['handoff']
        request = payload['request']
        files = self.ap.artifact_service
        delegated = payload['owner'][0] == 'plugin'
        if delegated:
            installation = payload['owner'][1]
            request = request['action_spec']
            binding, event, adapter = await resolve_delegation(self.ap, execution, installation, request, run_id)
            grants = {'workspace_operations': adapter['_schedule_plugin'].workspace_operations, 'capabilities': ()}
            sender = installation_request(self.ap, execution, installation, grants)
            adapter['_delegation_publication'] = (
                DelegationPublication(run_id, sender) if request['private_files'] else None
            )
        else:
            sender = await files.resolve_owner(execution, *payload['owner'])
            _require_dispatch(sender)
            binding = await self._binding(sender, claim['agent_id'])
            event = self._host_event(claim, request, sender)
            adapter = {}
            if 'workflow_policy' in request:
                principal, approved = await self.ap.workflow_service.authorize_assignment(
                    execution, request['workflow_policy']
                )
                if _identity(principal, 'workflow')[1] != payload['owner'] or approved['target'] != claim['agent_id']:
                    raise PermissionError('Workflow assignment no longer authorized')
                adapter['_expected_publication'] = approved['publication']
            if payload.get('parent_run_id'):
                adapter['_expected_publication'] = request['publication']
        if _digest(binding.model_dump(mode='json')) != payload['target']:
            raise PermissionError('Agent definition changed while queued')
        if not delegated or request['private_files']:
            adapter['_input_grant'] = await InputGrant.for_task(
                files,
                execution,
                sender,
                request['artifact_ids'],
                event.input,
                hold=InputHold.queued(run_id),
                required_permission=Permission.RUNTIME_OPERATE,
            )
        adapter['_execution_context'] = ExecutionContext.from_request(sender, query_uuid=run_id)
        adapter['_handoff'] = (run_id, claim['claim_token'], deadline)
        async for _ in self.orchestrator.run(event, binding, adapter_context=adapter):
            pass

    @staticmethod
    def _host_event(claim, request, sender):
        run_id = claim['run_id']
        return AgentEventEnvelope(
            event_id=claim['event_id'],
            event_type='message.received',
            event_time=int(claim['created_at']),
            source=request['source'],
            workspace_id=sender.workspace_uuid,
            conversation_id=run_id,
            actor=ActorContext(actor_type='system', actor_id=run_id),
            input=AgentInput(text=request['text'], contents=[{'type': 'text', 'text': request['text']}]),
            delivery=DeliveryContext(surface='api', automatic_reply=False, supports_streaming=False),
        )

    async def process_next(self, execution: ExecutionContext) -> bool:
        claim = await self.store.claim_handoff(workspace_id=execution.workspace_uuid)
        if not claim:
            return False
        # Put this workspace at the back before consuming a potentially long stream.
        self._notify(execution.workspace_uuid)
        run_id, token = claim['run_id'], claim['claim_token']
        try:
            remaining = claim['deadline_at'] - time.time()
            if remaining <= 0:
                raise TimeoutError
            async with asyncio.timeout(remaining) as deadline:
                await self._execute(execution, claim, deadline)
        except HandoffConflict:
            # A stale claim cannot touch the winner, including its input references.
            if claim['deadline_at'] <= time.time():
                await self._finish(execution, run_id, 'timeout', 'expired', token)
        except TimeoutError:
            await self._finish(execution, run_id, 'timeout', 'expired', token)
        except Exception as exc:
            # Once running, only the orchestrator and execution lease own the final outcome.
            await self._finish(execution, run_id, 'failed', 'dispatch_rejected', token)
            self.ap.logger.warning(f'Agent dispatch {run_id} failed ({type(exc).__name__})')
        return True

    async def _poll_workspace(self, workspace):
        async with self.ap.persistence_mgr.tenant_scope(workspace):
            async with self._probe:
                if not await self.store.has_pending_handoffs(workspace):
                    return
            binding = await self.ap.workspace_service.get_execution_binding(workspace)
            execution = ExecutionContext(binding.instance_uuid, workspace, binding.placement_generation)
            await self.process_next(execution)

    async def serve(self):
        """Coalesce local wakeups and reconcile missed notifications on startup and periodically."""
        active = Counter()

        async def poll(workspace):
            try:
                await self._poll_workspace(workspace)
            except Exception as exc:
                self.ap.logger.warning(f'Agent handoff poll failed ({type(exc).__name__})')
            finally:
                active[workspace] -= 1
                if not active[workspace]:
                    del active[workspace]
                self._wake.set()

        loop = asyncio.get_running_loop()
        scan_at = 0
        async with asyncio.TaskGroup() as workers:
            while True:
                self._wake.clear()
                if loop.time() >= scan_at:
                    scan_at = loop.time() + self.RECONCILE_SECONDS
                    try:
                        self._ready.update(
                            dict.fromkeys(await self.ap.workspace_service.list_active_execution_workspace_uuids())
                        )
                    except Exception as exc:
                        self.ap.logger.warning(f'Agent handoff discovery failed ({type(exc).__name__})')
                for workspace in tuple(self._ready):
                    if active.total() >= self.MAX_ACTIVE:
                        break
                    if active[workspace] < self.MAX_PER_WORKSPACE:
                        del self._ready[workspace]
                        active[workspace] += 1
                        workers.create_task(poll(workspace), name='agent-event-dispatch')
                try:
                    async with asyncio.timeout_at(scan_at):
                        await self._wake.wait()
                except TimeoutError:
                    pass
