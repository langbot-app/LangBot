"""Workflow-owned identity for one private Host handoff, not a second task queue."""

import hashlib
import json
from datetime import datetime, timezone

import sqlalchemy as sa

from ..entity.persistence.workflow import WorkflowExecutionStep
from ..i18n import t
from ..persistence.dialect import upsert_insert
from .agents import agent_request_id, submit_agent


def _caller(runtime):
    if runtime.agent_caller is None or runtime.test or runtime.simulate:
        raise PermissionError(t('Start the workflow with a named API key to dispatch an Agent.'))
    return runtime.agent_caller


async def dispatch(ap, runtime, data):
    occurrence = json.dumps([data.step_id, data.loop_path], separators=(',', ':'))
    request_id = agent_request_id(runtime.workflow_uuid, runtime.run_id, occurrence)
    if runtime.test or runtime.simulate:
        return {'request_id': request_id, 'run_id': '', 'status': 'simulated'}
    caller = _caller(runtime)
    workspace = caller.workspace_uuid
    inputs = json.dumps([data.target_uuid, data.text, data.artifact_ids], separators=(',', ':'))
    checkpoint = {
        'api_key_uuid': caller.principal.api_key_uuid,
        'occurrence_id': occurrence,
        'request_id': request_id,
        'input_digest': hashlib.sha256(inputs.encode()).hexdigest(),
    }
    # Commit the step before submit. The parent execution already owns the workflow UUID.
    step = WorkflowExecutionStep
    async with ap.persistence_mgr.tenant_write_uow(workspace, operation='workflow.dispatch') as uow:
        inserted = (
            await uow.execute(
                upsert_insert(ap.persistence_mgr, step)
                .values(
                    workspace_uuid=workspace,
                    execution_uuid=runtime.run_id,
                    seq=data.seq,
                    node_type='call',
                    node_id=data.step_id,
                    node_name=data.step_id,
                    status='running',
                    started_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    inputs='{}',
                    outputs='{}',
                    agent_dispatch=checkpoint,
                )
                .on_conflict_do_nothing(index_elements=[step.execution_uuid, step.seq])
                .returning(step.id)
            )
        ).scalar_one_or_none()
        if inserted is None:
            prior = (
                await uow.execute(
                    sa.select(step.agent_dispatch).where(
                        step.workspace_uuid == workspace, step.execution_uuid == runtime.run_id, step.seq == data.seq
                    )
                )
            ).scalar_one_or_none()
            if prior != checkpoint:
                raise ValueError(t('Workflow dispatch does not match the original call.'))
    runtime.agent_requests[data.seq] = request_id
    if inserted is not None:
        try:
            return await submit_agent(
                ap,
                runtime,
                caller,
                occurrence_id=occurrence,
                processor_id=data.target_uuid,
                text=data.text,
                artifact_ids=data.artifact_ids,
            )
        except (TimeoutError, ConnectionError):
            # Acceptance may already have committed. Never issue a new request on an uncertain outcome.
            pass
    receipt = await ap.agent_run_orchestrator.handoffs.receipt(caller, request_id)
    return {'request_id': request_id, 'run_id': receipt['run_id'], 'status': receipt['status']}


async def receipt(ap, runtime, data):
    if runtime.test or runtime.simulate:
        return {'run_id': '', 'status': 'simulated', 'output_artifact_ids': []}
    caller = _caller(runtime)
    if data.request_id not in runtime.agent_requests.values():
        raise ValueError(t('Unknown Agent request in this workflow execution.'))
    handoffs = ap.agent_run_orchestrator.handoffs
    action = handoffs.cancel if data.action == 'cancel' else handoffs.receipt
    return await action(caller, data.request_id)
