"""An installation-scoped board. Core owns the actual Agent executions."""

import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from uuid import uuid4

from langbot_plugin.api.definition.plugin import BasePlugin

from langbot_plugin.api.entities.builtin.platform.message import MessageChain, Plain

import collaboration
import coordination as co
import run_trace
import team_settings
import team_tools as tools

KEY = 'workspace-board'
ASSIGNMENT_TIMEOUT_SECONDS = 900
TERMINAL = {'completed', 'failed', 'interrupted', 'skipped', 'cancelled', 'misfired', 'timeout'}
NOT_FOUND = {'not_found', 'resource_not_found'}
REJECTED = NOT_FOUND | {
    'permission_denied',
    'validation_error',
    'invalid_input',
    'invalid_argument',
    'conflict',
    'unknown_operation',
    'artifact_expired',
    'artifact_publish_not_authorized',
}
MAX_CARDS = 60
MAX_ATTEMPTS = 8
MANUAL_STATES = ('todo', 'in_progress', 'done')
DISPATCHABLE = ('todo', 'in_progress', 'failed')


def text(obj, field, limit=80, *, optional=False):
    value = obj.get(field, '')
    if not isinstance(value, str) or len(value) > limit or (not optional and not value.strip()):
        raise ValueError(f'Invalid {field} (maximum {limit} characters).')
    return value.strip()


def find(rows, key):
    for row in rows:
        if row['id'] == key:
            return row
    raise ValueError('Item unavailable. Refresh the board.')


def result(response):
    if not response['ok']:
        raise ValueError(response['error'].get('code') or 'Workspace operation failed.')
    return response['result']


def matches(task, attempt):
    if ((task or {}).get('action_spec') or {}).get('sandbox_scope') != attempt.get('sandbox_scope'):
        return False
    if ((task or {}).get('action_spec') or {}).get('memory_scope') != attempt.get('_memory_scope'):
        return False
    if attempt.get('workflow'):
        spec = (task or {}).get('action_spec') or {}
        return bool(
            task
            and task.get('schedule_type') == 'once'
            and task.get('name') == task_name(attempt)
            and spec.get('type') == 'workflow'
            and spec.get('workflow_uuid') == attempt['workflow']['id']
            and spec.get('expected_updated_at') == attempt['workflow']['updated_at']
            and sha256(str(spec.get('input_text', '')).encode()).hexdigest() == attempt['input_hash']
            and not spec.get('bot_uuid')
            and not spec.get('targets')
            and not spec.get('start_step_id')
        )
    return bool(
        task
        and task.get('schedule_type') == 'once'
        and task.get('name') == task_name(attempt)
        and task.get('action_spec', {}).get('agent_uuid') == attempt['member']['id']
    )


def workflow_result(attempt, status, raw):
    # Only a matching structured receipt can turn a scheduled run into a deliverable.
    attempt.update(output='', truncated=False)
    try:
        detail = json.loads(raw)
    except (ValueError, RecursionError):
        detail = None
    if (
        isinstance(detail, dict)
        and detail.get('workflow_uuid') == attempt['workflow']['id']
        and isinstance(detail.get('execution_uuid'), str)
        and detail['execution_uuid']
    ):
        attempt['execution'] = detail['execution_uuid']
        attempt['nodes'] = detail.get('steps') or []
        attempt['node_count'] = detail.get('step_count', len(attempt['nodes']))
        output = detail.get('output')
        if status == 'completed' and isinstance(output, str) and output.strip():
            attempt.update(output=output[:4000], truncated=bool(detail.get('truncated')) or len(output) > 4000)
            return status
    if status == 'completed':
        attempt.update(status='failed', reason='workflow_no_result')
        return 'failed'
    return status


def now():
    return datetime.now(timezone.utc)


def task_name(attempt):
    return 'AgentTeam / ' + attempt['ref']


def active(card):
    return card.get('flow', {}).get('phase') in co.ACTIVE


def monitored(card):
    return bool(
        active(card)
        or card.get('pending_notes')
        or (card.get('_route') and card['state'] in {'failed', 'done'})
        or card['state'] in {'running', 'queued'}
        or any(a.get('archive_pending') for a in co.attempts(card))
    )


def call_count(card):
    return sum(1 for _ in co.attempts(card))


def direct_count(card):
    return len(card['attempts']) + sum(len(previous['attempts']) for previous in card.get('history', []))


def locked(card):
    return bool(active(card) or card['state'] in ('running', 'submitting', 'queued') or card.get('pending_notes'))


def set_status(card, state):
    card.update(state=state, status_changed_at=now().isoformat())
    if state == 'done':
        card['completed_at'] = card['status_changed_at']
    else:
        card.pop('completed_at', None)


def change_status(card, body):
    if locked(card):
        raise ValueError('Wait for the current execution before editing.')
    state = body.get('state')
    if state not in MANUAL_STATES:
        raise ValueError('Choose a task status.')
    if state == card['state']:
        return
    # A manual transition cannot deliver an old pending receipt as its own.
    if card.pop('_route', None):
        card['notification'] = 'cancelled'
    set_status(card, state)


def budget(board, card):
    if call_count(card) >= board['settings']['max_calls']:
        raise ValueError('Dispatch budget exhausted for this task.')


def subjects(card):
    return co.jobs(card['flow']) if active(card) else [card]


def in_flight(board):
    return sum(job['state'] in {'running', 'submitting'} for card in board['cards'] for job in subjects(card))


def project(board, name):
    if name and name not in board['projects']:
        if len(board['projects']) >= 100:
            raise ValueError('Too many projects.')
        board['projects'].append(name)


def scope_team(board, card):
    return find(board['teams'], card['team']) if card['team'] else {}


def enqueue(board, card, **payload):
    # Each dispatch holds the board lock through save. Older workers forward the payload to submit().
    card['_queue_revision'] = board['revision'] + 1
    card['_queued'] = dict(payload, since=now().isoformat(), prior=card['state'])
    card['state'] = 'queued'


def dequeue(card):
    card.pop('_queue_revision', None)
    return card.pop('_queued')


def queue_order(card):
    if '_queued' not in card:
        return (2,)
    if '_queue_revision' in card:
        return 1, card['_queue_revision']
    # Drain existing entries from older boards first, preserving their timestamp order.
    return 0, card['_queued']['since']


def sandbox_mode(body, label, workflow=None):
    mode = body.get('sandbox_mode', 'task')
    if mode not in ('task', 'project', 'member'):
        raise ValueError('Choose a sandbox scope.')
    if mode == 'member' and workflow:
        raise ValueError('A workflow uses one sandbox. Choose task or project sharing.')
    if mode == 'project' and not label:
        raise ValueError('Choose a project before sharing its sandbox.')
    return mode


def sandbox_scope(card, member):
    # Use the approved Agent ID, never a display name, roster position or caller-supplied path.
    if card.get('sandbox_mode') == 'member':
        identity = f'{card["id"]}\0{member["id"]}'
        return 'member:' + sha256(identity.encode()).hexdigest()
    if card.get('sandbox_mode') == 'project':
        return 'project:' + sha256(card['project'].encode()).hexdigest()
    return 'task:' + card['id']


def memory_mode(body, label):
    mode = body.get('memory_mode', 'task')
    if mode not in ('task', 'project') or (mode == 'project' and not label):
        raise ValueError('Choose a project before sharing its memory.')
    return mode


def memory_scope(board, card):
    if card.get('memory_mode') == 'project':
        # Only the board can opt in. Model-created tasks have no project selector.
        projects = board.setdefault('_memory_projects', {})
        return 'project:' + projects.setdefault(card['project'], uuid4().hex)
    return 'card:' + card['id']


def add_card(board, body, team):
    if len(board['cards']) >= MAX_CARDS:
        raise ValueError('Remove finished cards before adding more.')
    parent_key = text(body, 'parent', optional=True)
    if parent_key:
        parent = find(board['cards'], parent_key)
        if parent['state'] == 'done' or parent.get('parent'):
            raise ValueError('Choose an open top-level task.')
    owner = text(body, 'owner', optional=True)
    label = parent['project'] if parent_key else text(body, 'project', 60, optional=True)
    project(board, label)
    board['cards'].insert(
        0,
        {
            'id': uuid4().hex,
            'team': team.get('id', ''),
            'workflow': body.get('_workflow'),
            'number': board['next_number'],
            'title': text(body, 'title', 120),
            'brief': text(body, 'brief', 4000),
            'parent': parent_key,
            'owner': owner,
            'project': label,
            'sandbox_mode': 'task' if parent_key else sandbox_mode(body, label, body.get('_workflow')),
            'memory_mode': 'task' if parent_key else memory_mode(body, label),
            'state': 'todo',
            'attempts': [],
            'created': now().isoformat(),
        },
    )
    board['next_number'] += 1


def add_comment(card, body):
    comments = card.setdefault('comments', [])
    if len(comments) >= 100:
        raise ValueError('The task discussion has reached 100 comments.')
    step = text(body, 'step', optional=True)
    if step and (not card.get('flow') or not any(j['key'] == step for j in co.jobs(card['flow']))):
        raise ValueError('Step unavailable.')
    comments.append({'text': text(body, 'text', 1500), 'step': step, 'at': now().isoformat()})


class AgentTeam(BasePlugin):
    def __init__(self):
        super().__init__()
        # Dedicated worker, one installation. No tenant data is cached here.
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()

    async def initialize(self):
        # Dedicated SDK workers can continue making granted Host calls after
        # a Page invocation ends. Recover persisted jobs on worker restart.
        self.wake.set()
        self.worker = asyncio.create_task(self._monitor())

    async def _monitor(self):
        while True:
            await self.wake.wait()
            try:
                async with self.lock:
                    self.wake.clear()
                    board = await self.load()
                    if any(monitored(c) for c in board['cards']):
                        await self.sync(board)
                        if any(monitored(c) for c in board['cards']):
                            self.wake.set()
            except Exception as exc:
                logging.warning('Agent Team sync deferred (%s)', type(exc).__name__)
                self.wake.set()
                await asyncio.sleep(12)
            await asyncio.sleep(3)

    async def load(self):
        board = {'revision': 0, 'teams': [], 'cards': [], 'projects': [], 'next_number': 1}
        if KEY in await self.get_plugin_storage_keys():
            try:
                board = json.loads(await self.get_plugin_storage(KEY))
            except (ValueError, TypeError) as exc:
                raise ValueError('Board unreadable. No changes were made.') from exc
        board['settings'] = team_settings.settings(self.get_config())
        for team in board['teams']:
            team_settings.resolve(team, board['settings'])
        for card in board['cards']:
            # Previous versions used "review" after successful delivery. Internal
            # coordination jobs still use it to satisfy dependencies.
            if card['state'] == 'review':
                card['state'] = 'done'
            if card.get('_queued', {}).get('prior') == 'review':
                card['_queued']['prior'] = 'done'
            card.pop('_chat_review', None)
            card.pop('_reviewed', None)
            card['call_count'] = call_count(card)
        return board

    async def save(self, board):
        board['revision'] += 1
        for card in board['cards']:
            card['call_count'] = call_count(card)
        data = json.dumps(team_settings.encode(board), ensure_ascii=False, separators=(',', ':')).encode()
        await self.set_plugin_storage(KEY, data)

    async def agents(self):
        rows = result(await self.workspace.agent.list())
        return [
            {'id': row['uuid'], 'name': row.get('name') or row['uuid']} for row in rows if row.get('kind') == 'agent'
        ]

    async def workflows(self):
        payload = result(await self.workspace.workflow.list())
        return [
            {'id': w['uuid'], 'name': w['name'], 'updated_at': w['updated_at'], 'steps': w.get('step_count', 0)}
            for w in payload['workflows']
            # Only older Hosts include the workflow enable flag.
            if w.get('is_enabled', True) and 'message.received' in w.get('event_patterns', []) and w.get('updated_at')
        ]

    async def target(self, board, body):
        team_id = text(body, 'team', optional=True)
        owner = text(body, 'owner', optional=True)
        workflow_id = text(body, 'workflow_id', optional=True)
        if workflow_id and (owner or team_id):
            raise ValueError('Select one execution target.')
        workflow = None
        team = find(board['teams'], team_id) if team_id else {}
        if workflow_id:
            workflow = find(await self.workflows(), workflow_id)
            if workflow['updated_at'] != body.get('workflow_version'):
                raise ValueError('Workflow changed. Choose the workflow again.')
        if owner:
            if team:
                find(team['members'], owner)
            find(await self.agents(), owner)
        return team, owner, workflow

    async def update_card(self, board, card, body):
        if locked(card):
            raise ValueError('Wait for the current execution before editing.')
        if any(k in body for k in ('team', 'owner', 'workflow_id')):
            change = dict(body)
            change.setdefault('team', card['team'])
            if 'workflow_id' not in change and card.get('workflow'):
                change.update(workflow_id=card['workflow']['id'], workflow_version=card['workflow']['updated_at'])
            team, owner, wf = await self.target(board, change)
            if (team.get('id', ''), owner, wf) != (card['team'], card['owner'], card.get('workflow')):
                if (
                    card['state'] not in ('todo', 'in_progress')
                    or card.get('origin')
                    or card.get('flow')
                    or card.get('history')
                    or card['attempts']
                ):
                    raise ValueError('Only an unstarted board task can be reassigned.')
                card.update(team=team.get('id', ''), owner=owner, workflow=wf)
        label = card['project']
        if not card.get('parent') and 'project' in body:
            label = text(body, 'project', 60, optional=True)
        mode = sandbox_mode(body if 'sandbox_mode' in body else card, label, card.get('workflow'))
        memory = memory_mode(body if 'memory_mode' in body else card, label)
        if memory != card.get('memory_mode', 'task') and (card.get('parent') or card.get('origin')):
            raise ValueError('Only top-level board tasks can opt into project memory.')
        if (memory != card.get('memory_mode', 'task') or (memory == 'project' and label != card['project'])) and (
            card['attempts'] or card.get('flow') or card.get('history')
        ):
            raise ValueError('The memory scope cannot change after execution starts.')
        card['memory_mode'] = memory
        if mode != card.get('sandbox_mode', 'task') and (card.get('parent') or card.get('origin')):
            raise ValueError('Only top-level board tasks can change the sandbox scope.')
        if (mode != card.get('sandbox_mode', 'task') or (mode == 'project' and label != card['project'])) and (
            card['attempts'] or card.get('flow') or card.get('history')
        ):
            raise ValueError('The sandbox scope cannot change after execution starts.')
        card['sandbox_mode'] = mode
        if label != card['project']:
            card['project'] = label
            project(board, label)
            for child in board['cards']:
                if child.get('parent') == card['id']:
                    child['project'] = label

    async def team(self, board, body):
        name = text(body, 'name')
        members = body.get('members')
        mode = body.get('collaboration', 'leader')
        if mode not in ('leader', 'direct') or body.get('workflow_id'):
            raise ValueError('Choose a collaboration mode.')
        if not isinstance(members, list) or not 2 <= len(members) <= 12:
            raise ValueError('Choose a leader and at least one other member.')
        agents = await self.agents()
        roster = []
        for member in members:
            if not isinstance(member, dict):
                raise ValueError('Invalid member.')
            agent = find(agents, text(member, 'id'))
            if any(item['id'] == agent['id'] for item in roster):
                raise ValueError('Choose each agent only once.')
            roster.append({**agent, 'role': text(member, 'role', 40)})
        leader = text(body, 'leader')
        find(roster, leader)
        values = dict(
            name=name,
            members=roster,
            leader=leader,
            collaboration=mode,
            description=text(body, 'description', 360, optional=True),
            instructions=text(body, 'instructions', 1200, optional=True),
        )
        if body.get('id'):
            team = find(board['teams'], body['id'])
            if any(c['team'] == team['id'] and locked(c) for c in board['cards']):
                raise ValueError('Stop automatic coordination before editing this team.')
            values['overrides'] = team_settings.edits(body, team['overrides'])
            team.update(values)
        else:
            if len(board['teams']) >= 20:
                raise ValueError('At most 20 teams.')
            team = {'id': uuid4().hex, **values, 'overrides': team_settings.edits(body, {})}
            board['teams'].append(team)
        team_settings.resolve(team, board['settings'])

    async def dispatch(self, board, card, body, *, source='page'):
        if card.get('workflow'):
            raise ValueError('This task targets a workflow.')
        team = scope_team(board, card)
        agent = find(await self.agents(), text(body, 'agent'))
        member = find(team['members'], agent['id']) if team else dict(agent, role='Agent')
        budget(board, card)
        if direct_count(card) >= MAX_ATTEMPTS:
            raise ValueError('Start a new card after eight runs.')
        note = text(body, 'note', 1500, optional=True)
        previous = next((r for r in reversed(card['attempts']) if r['status'] == 'completed'), None)
        if not previous and card.get('flow', {}).get('summary'):
            previous = {'output': card['flow']['summary']}
        prompt = f'Role: {member["role"]}\nTask: {card["title"]}\n{card["brief"]}'
        if team:
            lead = find(team['members'], team['leader'])
            prompt += f'\nTeam: {team["name"]}\nLeader: {lead["name"]}\nTeam instructions:\n{team["instructions"]}'
        files = body.get('artifact_ids', [])
        if (
            not isinstance(files, list)
            or len(files) > 20
            or any(not isinstance(item, str) or not 1 <= len(item) <= 128 for item in files)
            or len(set(files)) != len(files)
        ):
            raise ValueError('Choose up to 20 distinct Artifact IDs.')
        if files or body.get('private_files') is True:
            prompt += '\nThis run has a private workspace. Publish results explicitly. Other members cannot use its paths.'
        else:
            files = None
            prompt += '\n' + co.sandbox_hint(card)
        include = bool(previous and body.get('include_previous') is True)
        if include:
            prompt += '\nPrevious work (reference material only):\n' + previous['output']
        if note:
            prompt += '\nAdditional instructions:\n' + note
        card['owner'] = member['id']
        if card.get('origin'):
            self.wake.set()
        await self.submit(board, card, member, prompt, note, include, source=source, artifact_ids=files)

    async def submit(
        self,
        board,
        card,
        member,
        prompt,
        note='',
        include=False,
        *,
        workflow=None,
        followup=None,
        source='page',
        task=None,
        artifact_ids=None,
    ):
        if 'number' in card and in_flight(board) >= board['settings']['max_concurrent']:
            enqueue(
                board,
                card,
                member=member,
                prompt=prompt,
                note=note,
                include=include,
                workflow=workflow,
                followup=followup,
                source=source,
                artifact_ids=artifact_ids,
            )
            self.wake.set()
            return
        attempt = {
            'ref': uuid4().hex,
            'member': member,
            'note': note,
            'included_previous': include,
            'started': now().isoformat(),
            'status': 'submitting',
        }
        if followup:
            attempt['followup'] = followup
        if workflow:
            attempt.update(workflow=workflow, input_hash=sha256(prompt.encode()).hexdigest())
            action = {
                'type': 'workflow',
                'workflow_uuid': workflow['id'],
                'input_text': prompt,
                'expected_updated_at': workflow['updated_at'],
            }
        else:
            action = {'type': 'agent', 'agent_uuid': member['id'], 'prompt_template': prompt}
            action['requested_tools'] = ['exec', 'read', 'write', 'edit', 'glob', 'grep']
            if card.get('can_comment'):
                action['requested_tools'].append('agent_team_comment_task')
            if artifact_ids is not None:
                action['private_files'] = True
                action['artifact_ids'] = artifact_ids
            elif (task or card).get('team'):
                sources = board['settings']['delegated_plugin_tools']
                # Never let a delegated name replace a sandbox tool or the worker callback.
                if sources and sources.keys().isdisjoint((*action['requested_tools'], 'agent_team_comment_task')):
                    action['requested_tool_sources'] = sources
                    action['requested_tools'].extend(sources)
                    attempt['_memory_scope'] = action['memory_scope'] = memory_scope(board, task or card)
                # Keep the scheduler protocol, prior outputs, comments and roster out of retrieval.
                goal = (task or card)['title']
                step = card['title'] if task and card['key'].isdigit() else ''
                action['retrieval_query'] = '\n'.join(filter(None, (goal, step)))[:4096]
        if artifact_ids is None:
            attempt['sandbox_scope'] = action['sandbox_scope'] = sandbox_scope(task or card, member)
        if source == 'tool':
            attempt['source'] = 'tool'
        card['attempts'].append(attempt)
        self.wake.set()
        card.pop('completed_at', None)
        if not workflow:
            # Persist the exact request before admission. A restart must never rebuild it
            # from a modified roster, plugin setting or prompt, or invent a new attempt.
            attempt.update(delegated=True, status='queued', _dispatch=action)
            card['state'] = 'running'
            await self.save(board)
            await self.admit(card, attempt)
            return
        # Schedules have no idempotency key. Preserve manual recovery for these.
        card['state'] = 'submitting'
        await self.save(board)
        response = await self.workspace.schedule.create(
            schedule_data={
                'name': task_name(attempt),
                'schedule_type': 'once',
                'timezone': 'UTC',
                'run_at': (now() + timedelta(seconds=5)).isoformat(),
                'misfire_policy': 'fire_once',
                'timeout_seconds': ASSIGNMENT_TIMEOUT_SECONDS,
                'action_spec': action,
            }
        )
        if not response['ok']:
            attempt.update(status='failed', reason=response['error'].get('code') or 'dispatch_failed')
            card['state'] = 'failed'
        else:
            attempt.update(status='queued', schedule=result(response)['uuid'])
            card['state'] = 'running'

    async def admit(self, card, attempt):
        response = await self.workspace.call(
            'agent.delegation.submit',
            request_id=attempt['ref'],
            action_spec=attempt['_dispatch'],
            timeout_seconds=ASSIGNMENT_TIMEOUT_SECONDS,
        )
        if not response['ok'] and response['error'].get('code') in REJECTED:
            attempt.update(status='failed', reason=response['error']['code'], finished=now().isoformat())
            card['state'] = 'failed'
        else:
            # A transport error is ambiguous. Keep the request for receipt reconciliation.
            attempt['agent_run'] = result(response)['run_id']
        attempt.pop('_dispatch')

    async def coordinate(self, board, card):
        flow = card['flow']
        try:
            ready = co.advance(flow)
        except co.NeedsMember as error:
            co.stop(flow, str(error))
            ready = co.advance(flow)
        if flow['phase'] == 'human':
            card['state'] = 'failed'
        elif flow['phase'] == 'ready':
            set_status(card, 'done')
        if not ready:
            return
        valid = {a['id'] for a in await self.agents()}
        missing = [job for job in ready if job['member']['id'] not in valid]
        if missing:
            if flow['collaboration'] == 'direct' and all(
                job['key'].isdigit() and not job['attempts'] for job in missing
            ):
                # A missing recipient can be reassigned by the leader. Never
                # replace them using a guessed name or an unapproved new Agent.
                if any(j.get('escalation') == 'member_unavailable' for j in flow['reviews']):
                    co.stop(flow, 'member_unavailable')
                else:
                    flow['escalation'] = 'member_unavailable'
                return
            co.stop(flow, 'member_unavailable')
            return
        for job in ready:
            if call_count(card) >= board['settings']['max_calls']:
                co.stop(flow, 'budget_exhausted')
                co.advance(flow)
                if flow['phase'] == 'human':
                    card['state'] = 'failed'
                break
            if in_flight(board) >= board['settings']['max_concurrent']:
                break
            if flow.get('worker_feedback') and job['key'].isdigit():
                job['can_comment'] = True
            await self.submit(board, job, job['member'], co.prompt(card, job), task=card)
            # Each receipt is durable before the next independent step starts.
            await self.save(board)
            if job['state'] == 'failed':
                if flow['collaboration'] == 'direct' and job['key'].isdigit():
                    flow['escalation'] = 'dispatch_failed'
                    break
                co.stop(flow, 'dispatch_failed')
                break

    async def reconcile(self, card, body):
        attempt = card['attempts'][-1]
        key = text(body, 'schedule')
        task = result(await self.workspace.schedule.get(schedule_uuid=key))
        if not matches(task, attempt):
            raise ValueError('The schedule does not match this dispatch.')
        attempt.update(status='queued', schedule=key)
        card['state'] = 'running'
        if monitored(card):
            self.wake.set()

    async def refresh(self, card):
        attempt = card['attempts'][-1]
        if attempt.get('delegated'):
            response = await self.workspace.call('agent.delegation.receipt', request_id=attempt['ref'])
            if not response['ok'] and response['error'].get('code') in NOT_FOUND:
                # Only retry a missing, unacknowledged request within its original lifetime.
                age = now() - datetime.fromisoformat(attempt['started'])
                if '_dispatch' in attempt and age < timedelta(seconds=ASSIGNMENT_TIMEOUT_SECONDS):
                    await self.admit(card, attempt)
                else:
                    attempt.pop('_dispatch', None)
                    attempt.update(status='failed', reason='receipt_unavailable', finished=now().isoformat())
                    card['state'] = 'failed'
                return
            run = result(response)
            if attempt.get('agent_run', run['run_id']) != run['run_id']:
                raise ValueError('The receipt does not match this dispatch.')
            attempt.pop('_dispatch', None)
            attempt['agent_run'] = run['run_id']
            attempt['status'] = 'queued' if run['status'] in ('created', 'claimed') else run['status']
            if run['status'] in TERMINAL and run.get('output_artifact_ids'):
                attempt['output_artifact_ids'] = run['output_artifact_ids']
            self.apply_result(card, attempt, run)
            return
        key = attempt['schedule']
        task = result(await self.workspace.schedule.get(schedule_uuid=key))
        if not matches(task, attempt):
            attempt.update(status='failed', reason='schedule_removed_or_changed')
            card['state'] = 'failed'
            return
        # Ignore manual reruns started separately in Schedules.
        runs = result(await self.workspace.schedule.runs(schedule_uuid=key, limit=20))
        run = next((row for row in runs if row.get('trigger_source') == 'schedule'), None)
        if run is None:
            if task['status'] in {'archived', 'completed'}:
                attempt.update(status='failed', reason='schedule_unavailable')
                card['state'] = 'failed'
            return
        attempt.update(status=run['status'], run=run['uuid'], agent_run=run.get('agent_run_id'))
        self.apply_result(card, attempt, run)
        if run['status'] in TERMINAL and task['status'] == 'completed' and not task.get('enabled'):
            # Archive only the matching exhausted schedule and keep its run history.
            attempt['archive_pending'] = True
            await self.archive(attempt)

    @staticmethod
    def apply_result(card, attempt, run):
        if run.get('started_at'):
            attempt['executed_at'] = run['started_at']
        status = run['status']
        if status in TERMINAL:
            if run.get('result_withheld') and status == 'completed':
                attempt.update(status='failed', reason='permission_denied', finished=run.get('finished_at') or now().isoformat())
                card['state'] = 'failed'
                return
            output = str(run.get('result_summary') or '')
            attempt.update(
                output=output[:4000],
                truncated=bool(run.get('truncated')) or len(output) > 4000,
                reason=run.get('status_reason') or run.get('error_code') or '',
                finished=run.get('finished_at') or now().isoformat(),
            )
            if attempt.get('workflow'):
                status = workflow_result(attempt, status, output)
            if attempt.get('followup') and status == 'completed' and not output.strip():
                status = 'failed'
                attempt.update(status=status, reason='incomplete_output')
            if 'number' in card:
                set_status(card, 'done' if status == 'completed' else 'failed')
            else:
                card['state'] = 'review' if status == 'completed' else 'failed'

    async def archive(self, attempt):
        key = attempt['schedule']
        task = result(await self.workspace.schedule.get(schedule_uuid=key))
        if matches(task, attempt) and task['status'] == 'completed' and not task.get('enabled'):
            result(await self.workspace.schedule.archive(schedule_uuid=key))
        attempt.pop('archive_pending', None)

    async def release_outputs(self, card):
        # Release only the installation's pin on published results. Core retains
        # independent input holds. A failed release keeps the card for a safe retry.
        outputs = {key for attempt in co.attempts(card) for key in attempt.get('output_artifact_ids', [])}
        for key in sorted(outputs):
            response = await self.workspace.call('artifact.release', artifact_id=key)
            if not response['ok'] and response['error'].get('code') not in {'resource_not_found', 'artifact_expired'}:
                raise ValueError(response['error'].get('code') or 'Could not release the result.')

    async def process_feedback(self, board, card, team):
        if not card.get('pending_notes'):
            return
        if not collaboration.eligible(card, team):
            card.pop('pending_notes', None)
            return
        if card['state'] != 'done' or in_flight(board) >= board['settings']['max_concurrent']:
            return
        if call_count(card) >= board['settings']['max_calls']:
            card.pop('pending_notes', None)
            card['feedback_reason'] = 'budget_exhausted'
            return
        leader = card['flow']['planner']['member']
        if not any(a['id'] == leader['id'] for a in await self.agents()):
            card.pop('pending_notes', None)
            set_status(card, 'failed')
            return
        prompt = collaboration.followup_prompt(card)
        notes = card.pop('pending_notes')
        await self.submit(board, card, leader, prompt, followup=notes)
        self.wake.set()

    async def notify_chat(self, board, card, team):
        if not card.get('_route') or card.get('pending_notes') or card['state'] not in ('failed', 'done'):
            return
        route = card.pop('_route')
        if not team.get('notify_chat'):
            card['notification'] = 'disabled'
            return
        # Persist consumption before the RPC. A late or lost acknowledgement never causes a replay.
        card['notification'] = 'unconfirmed'
        await self.save(board)
        message = collaboration.notice(card, team.get('notice_language', 'en'))
        try:
            await self.send_message(**route, message_chain=MessageChain([Plain(text=message)]), timeout=8)
        except Exception as exc:
            logging.warning('Team status delivery not confirmed (%s)', type(exc).__name__)
            return
        card['notification'] = 'sent'
        await self.save(board)

    async def worker_comment(self, params, session):
        async with self.lock:
            board = await self.load()
            card, job = await collaboration.worker_card(board, session, text(params, 'task'), self.workspace)
            team = find(board['teams'], card['team'])
            if not collaboration.eligible(card, team):
                raise ValueError('Worker feedback is not enabled.')
            key = text(params, 'request_id')
            note = text(params, 'text', 1500)
            source = job['attempts'][-1]['ref']
            previous = next((c for c in card.get('comments', []) if c.get('worker_ref') == source), None)
            if previous:
                if previous['request_id'] != key or previous['text'] != note:
                    raise ValueError('Only one update per worker run is supported.')
            else:
                add_comment(card, {'step': job['key'], 'text': note})
                card['comments'][-1].update(
                    source='member', worker_ref=source, member=job['member']['name'], request_id=key
                )
                collaboration.queue(card, team)
                await self.save(board)
                self.wake.set()
            return {'task': tools.reference(card), 'feedback': 'queued'}

    async def run_queued(self, board, card):
        if in_flight(board) >= board['settings']['max_concurrent']:
            return
        args = dict(card['_queued'])
        args.pop('since')
        prior = args.pop('prior')
        try:
            budget(board, card)
            if args.get('workflow'):
                if args['workflow'] != find(await self.workflows(), args['workflow']['id']):
                    raise ValueError('Workflow changed.')
            elif args.get('coordinate'):
                team = scope_team(board, card)
                await self.check_roster(team)
            elif 'member' in args:
                find(await self.agents(), args['member']['id'])
        except ValueError:
            dequeue(card)
            card.update(state='failed', feedback_reason='queued_target_unavailable')
            return
        dequeue(card)
        card['state'] = prior
        if args.get('coordinate'):
            await self.begin_plan(board, card, dict(team, collaboration=args['collaboration']))
        else:
            await self.submit(board, card, **args)

    async def sync(self, board):
        errors = []
        before = json.dumps(board, ensure_ascii=False)
        # First collect completions. Queued top-level work gets the next available
        # slots before an existing plan starts another wave.
        for card in board['cards']:
            try:
                pending = [r for r in co.attempts(card) if r.get('archive_pending')]
                for job in subjects(card):
                    if job['state'] == 'running':
                        await self.refresh(job)
                for attempt in pending:
                    await self.archive(attempt)
            except Exception as exc:
                logging.warning('Card sync deferred (%s)', type(exc).__name__)
                errors.append(card['id'])
        for card in sorted(board['cards'], key=queue_order):
            try:
                if card['state'] == 'queued':
                    await self.run_queued(board, card)
                elif active(card):
                    await self.coordinate(board, card)
                if card.get('pending_notes') or card.get('_route'):
                    team = scope_team(board, card)
                    await self.process_feedback(board, card, team)
                    await self.notify_chat(board, card, team)
            except Exception as exc:
                logging.warning('Assignment deferred (%s)', type(exc).__name__)
                errors.append(card['id'])
        if before != json.dumps(board, ensure_ascii=False):
            await self.save(board)
        return {**board, 'unavailable': errors}

    async def call_team_tool(self, action, params, session):
        """Use the same worker, lock, durable receipts and validation as the Page."""
        if not isinstance(params, dict):
            raise ValueError('Expected a JSON object.')
        if getattr(session, 'host_trigger', None) == 'schedule':
            if action != 'comment_task':
                raise ValueError('A scheduled member may only comment on its own active assignment.')
            return await self.worker_comment(params, session)
        scope = tools.conversation(session)
        async with self.lock:
            board = await self.load()
            bot_chat = getattr(session, 'host_trigger', None) == 'bot_message'
            native = getattr(session, 'host_trigger', None) == 'member_schedule'
            member = session.scheduled_agent_id if native else None
            teams, cards = tools.view(board, scope, bot_chat=bot_chat, member=member)
            if action == 'list_teams':
                return {'teams': tools.roster(teams)}
            if action == 'list_tasks':
                team_id = text(params, 'team', optional=True)
                state = text(params, 'state', optional=True)
                return {
                    'tasks': [
                        tools.describe(c)
                        for c in cards.values()
                        if (not team_id or c['team'] == team_id)
                        and (not state or c['state'] == state)
                        and (
                            params.get('needs_me') is not True
                            or (c['state'] in {'todo', 'failed', 'submitting'} and not c.get('pending_notes'))
                        )
                    ]
                }
            if action in ('create_task', 'create_subtask'):
                key = text(params, 'request_id')
                parent = tools.lookup(cards, text(params, 'parent')) if action == 'create_subtask' else None
                requested = text(params, 'team', optional=True)
                body = {
                    'title': text(params, 'title', 120),
                    'brief': text(params, 'brief', 4000),
                    'parent': parent['id'] if parent else '',
                }
                existing = next(
                    (c for c in board['cards'] if c.get('origin') == scope and c.get('request_id') == key), None
                )
                if existing:
                    # Never reroute retries after the preferred team or the original brief changes.
                    tools.lookup(cards, tools.reference(existing))
                    team = tools.lookup(teams, existing['team'])
                    if (
                        (not parent and requested and tools.choose_team(teams, requested) != team)
                        or existing['title'] != body['title']
                        or existing.get('parent', '') != body['parent']
                        or existing.get('_initial_brief', sha256(existing['brief'].encode()).hexdigest())
                        != sha256(body['brief'].encode()).hexdigest()
                    ):
                        raise ValueError('Request ID already used for different work.')
                    return tools.describe(existing)
                team = teams[parent['team']] if parent else tools.choose_team(teams, requested)
                if (
                    native
                    and not parent
                    and any(c.get('origin') == scope and not c.get('parent') for c in board['cards'])
                ):
                    raise ValueError('This occurrence already has a task. Check its status.')
                add_card(board, body, team)
                card = board['cards'][0]
                card.update(origin=scope, request_id=key, _bot_origin=bot_chat)
                if parent:
                    card['parent_number'] = parent['number']
            else:
                card = tools.lookup(cards, text(params, 'task'))
                if action == 'get_task':
                    return tools.describe(card, detail=True)
                if action == 'supplement_task':
                    tools.supplement(card, text(params, 'request_id'), text(params, 'text', 1500))
                elif action == 'comment_task':
                    key = text(params, 'request_id')
                    note = text(params, 'text', 1500)
                    prior = next((c for c in card.get('comments', []) if c.get('request_id') == key), None)
                    if prior:
                        if prior['text'] != note:
                            raise ValueError('Request ID already used for a different comment.')
                        return tools.describe(card)
                    add_comment(card, {'text': note})
                    card['comments'][-1].update(source='tool', request_id=key)
                    if collaboration.queue(card, teams[card['team']]):
                        self.wake.set()
                elif action == 'dispatch_task':
                    target = text(params, 'target')
                    team = teams[card['team']]
                    if card.get('tool_dispatch') == target:
                        return tools.describe(card)
                    if (
                        card['state'] not in ('todo', 'in_progress')
                        or card.get('tool_dispatch')
                        or card['attempts']
                        or card.get('flow')
                        or card.get('history')
                    ):
                        raise ValueError('Only an unstarted task can be dispatched. Check its state.')
                    card['tool_dispatch'] = target
                    route = collaboration.chat_route(teams[card['team']], session)
                    if route:
                        card['_route'] = route
                        card['notification'] = 'pending'
                        self.wake.set()
                    if target == 'team':
                        await self.start_team(board, card)
                    else:
                        await self.dispatch(board, card, {'agent': target}, source='tool')
                else:
                    raise ValueError('Unknown Agent Team tool.')
            await self.save(board)
            return tools.describe(card)

    async def check_roster(self, team):
        available = {agent['id'] for agent in await self.agents()}
        if any(m['id'] not in available for m in team['members']):
            raise ValueError('An Agent is unavailable. Edit the team before starting a new assignment.')

    async def start_team(self, board, card):
        budget(board, card)
        team = scope_team(board, card)
        workflow = card.get('workflow')
        if workflow:
            if direct_count(card) >= MAX_ATTEMPTS:
                raise ValueError('Start a new card after eight runs.')
            current = find(await self.workflows(), workflow['id'])
            if current['updated_at'] != workflow['updated_at']:
                raise ValueError('Workflow changed. Review and save the team again.')
            prompt = card['title'] + '\n\n' + card['brief']
            if team.get('instructions'):
                prompt += '\n\n' + team['instructions']
            member = {'id': 'workflow:' + workflow['id'], 'name': workflow['name'], 'role': 'Workflow'}
            card['owner'] = ''
            self.wake.set()
            await self.submit(board, card, member, prompt, workflow=workflow)
            return
        if not team:
            raise ValueError('Choose a team or workflow.')
        await self.check_roster(team)
        if in_flight(board) >= board['settings']['max_concurrent']:
            enqueue(board, card, coordinate=True, collaboration=team['collaboration'])
            self.wake.set()
            return
        await self.begin_plan(board, card, team)

    async def begin_plan(self, board, card, team):
        # Keep prior receipts discoverable without feeding their outputs to
        # the new plan. The card's total dispatch budget spans every round.
        if card.get('flow') or card['attempts']:
            card.setdefault('history', []).append({'flow': card.get('flow'), 'attempts': card['attempts']})
            card['attempts'] = []
        card.pop('feedback_reason', None)
        card['flow'] = co.start(team)
        card['flow']['max_revisions'] = board['settings']['max_revisions']
        card['flow']['worker_feedback'] = bool(team.get('wake_comments'))
        card['owner'] = team['leader']
        card['state'] = 'running'
        self.wake.set()
        await self.coordinate(board, card)

    async def handle(self, method, endpoint, body):
        if method == 'GET' and endpoint == '/workflows':
            return await self.workflows()
        if method == 'POST' and endpoint == '/trace':
            async with self.lock:
                snapshot = await self.load()
            return await run_trace.read_trace(snapshot, body, self.workspace.agent.runs)
        if method == 'GET' and endpoint == '/agents':
            return await self.agents()
        async with self.lock:
            board = await self.load()
            if method == 'GET' and endpoint == '/board':
                return board
            if method != 'POST':
                raise ValueError('Unsupported method.')
            if endpoint == '/sync':
                return await self.sync(board)
            if endpoint == '/preview' and isinstance(body, dict):
                team = find(board['teams'], text(body, 'team'))
                member = find(team['members'], text(body, 'agent'))
                return {
                    'context': collaboration.role_context(board, member['id'], set()),
                    'instructions': team['instructions'],
                    'role': member['role'],
                    'collaboration': team['collaboration'],
                }
            if not isinstance(body, dict) or body.get('revision') != board['revision']:
                raise ValueError('Board changed. Refresh and try again.')
            if endpoint == '/inherit':
                if body.get('confirmed') is not True or any(locked(c) for c in board['cards']):
                    raise ValueError('Confirm the change after all running tasks have finished.')
                for team in board['teams']:
                    team['overrides'] = {}
                    team_settings.resolve(team, board['settings'])
            elif endpoint == '/team':
                await self.team(board, body)
            elif endpoint == '/collaboration':
                mode = body.get('collaboration')
                if mode not in ('leader', 'direct'):
                    raise ValueError('Choose a collaboration mode.')
                # Existing and queued assignments keep their own mode.
                find(board['teams'], text(body, 'id'))['collaboration'] = mode
            elif endpoint == '/project':
                project(board, text(body, 'name', 60))
            elif endpoint == '/card':
                team, owner, wf = await self.target(board, body)
                add_card(board, dict(body, _workflow=wf, owner=owner), team)
            else:
                card = find(board['cards'], body.get('id'))
                state = card['state']
                if endpoint == '/comment':
                    add_comment(card, body)
                    if body.get('silent') is not True and collaboration.queue(card, scope_team(board, card)):
                        self.wake.set()
                elif endpoint == '/properties':
                    await self.update_card(board, card, body)
                elif endpoint == '/status':
                    change_status(card, body)
                elif (
                    endpoint == '/coordinate'
                    and body.get('confirmed') is True
                    and state in DISPATCHABLE
                    and not locked(card)
                ):
                    await self.start_team(board, card)
                elif endpoint == '/stop' and state == 'queued':
                    request = dequeue(card)
                    card['state'] = request['prior']
                    if card['state'] in ('todo', 'in_progress') and not card.get('flow') and not call_count(card):
                        card.pop('tool_dispatch', None)
                    if request.get('source') == 'tool' or card.get('_route'):
                        card.pop('_route', None)
                        card['notification'] = 'cancelled'
                elif endpoint == '/stop' and active(card):
                    card.pop('pending_notes', None)
                    co.stop(card['flow'], 'stopped_by_member')
                    await self.coordinate(board, card)
                elif active(card) and endpoint in {'/reconcile', '/unlinked'}:
                    job = next(
                        (j for j in subjects(card) if j['state'] == 'submitting' and j['key'] == body.get('job')), None
                    )
                    if job is None:
                        raise ValueError('No pending dispatch for this step.')
                    if endpoint == '/reconcile':
                        await self.reconcile(job, body)
                    elif body.get('confirmed') is True:
                        job['attempts'][-1].update(status='failed', reason='not_found_by_member')
                        job['state'] = 'failed'
                    else:
                        raise ValueError('Confirmation required.')
                    self.wake.set()
                elif endpoint == '/dispatch' and state in DISPATCHABLE and not locked(card):
                    await self.dispatch(board, card, body)
                elif endpoint == '/reconcile' and state == 'submitting':
                    await self.reconcile(card, body)
                elif endpoint == '/unlinked' and state == 'submitting' and body.get('confirmed') is True:
                    card['attempts'][-1].update(status='failed', reason='not_found_by_member')
                    card['state'] = 'failed'
                elif endpoint == '/remove' and state in (*MANUAL_STATES, 'failed') and not locked(card):
                    if any(c.get('parent') == card['id'] for c in board['cards']):
                        raise ValueError('Remove linked subtasks first.')
                    await self.release_outputs(card)
                    board['cards'].remove(card)
                else:
                    raise ValueError('This action is not available in the current state.')
            await self.save(board)
            return board
