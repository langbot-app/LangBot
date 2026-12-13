"""Host-authorized tool surface for handing work from a conversation to a team."""

from hashlib import sha256
import json
from secrets import token_hex
import time
import unicodedata


def conversation(session):
    # The host enforces installation and tool grants. Session fields narrow the
    # view within that grant, they do not confer a Workspace permission.
    if getattr(session, 'host_trigger', None) == 'member_schedule':
        task = getattr(session, 'schedule_task_uuid', None)
        run = getattr(session, 'schedule_run_uuid', None)
        occurrence = getattr(session, 'schedule_occurrence_key', None)
        agent = getattr(session, 'scheduled_agent_id', None)
        if not (
            task
            and run
            and occurrence
            and agent
            and str(session.sender_id) == 'scheduler'
            and str(session.launcher_id) == 'schedule_' + task
        ):
            raise ValueError('Missing scheduled task identity.')
        # A retried occurrence retains the same identity, a later occurrence cannot read it.
        return sha256(json.dumps(['member_schedule', task, occurrence, agent]).encode()).hexdigest()
    return scope_key(
        session.bot_uuid,
        session.launcher_type.value,
        session.launcher_id,
        session.sender_id,
        allow_debug=getattr(session, 'host_trigger', None) is None,
    )


def scope_key(bot, kind, room, actor, *, allow_debug=False):
    sender = str(actor or '')
    launcher = str(room or '')
    if (
        (not bot and not allow_debug)
        or kind not in ('person', 'group')
        or not launcher
        or not sender
        or sender in ('scheduler', '0')
        or launcher.startswith('schedule_')
        or sender.startswith('schedule:')
    ):
        raise ValueError('A non-scheduled conversation with a sender is required.')
    key = [bot, kind, launcher, sender]
    return sha256(json.dumps(key, separators=(',', ':')).encode()).hexdigest()


def reference(card):
    return f'AT-{card["number"]:03d}'


def _normalized(value):
    return unicodedata.normalize('NFKC', value).strip().casefold()


def choose_team(teams, requested):
    """Only resolve explicit identities. Task prose is never a routing instruction."""
    if requested in teams:
        return teams[requested]
    matches = [t for t in teams.values() if not requested or _normalized(requested) == _normalized(t['name'])]
    if len(matches) != 1:
        raise ValueError('Choose a team by its exact ID from agent_team_list_teams.')
    return matches[0]


def chat_delivery(card):
    """A board-only handoff or follow-up ends the chat's view of deliverables."""
    return (
        card.get('tool_dispatch')
        and card['state'] in ('review', 'done')
        and (card['attempts'] or card.get('flow'))
        and all(a.get('source') == 'tool' for a in card['attempts'])
    )


def describe(card, detail=False):
    result = {'task': reference(card), 'title': card['title'], 'state': card['state'], 'team': card['team']}
    if card.get('parent_number'):
        result['parent'] = f'AT-{card["parent_number"]:03d}'
    if card.get('pending_notes'):
        result['feedback'] = 'queued'
    if card.get('notification'):
        result['notification'] = card['notification']
    if not detail:
        return result
    result['brief'] = card['brief']
    result['comments'] = [c['text'] for c in card.get('comments', []) if c.get('source') == 'tool'][-5:]
    if card.get('flow') and card.get('tool_dispatch'):
        result['steps'] = [
            {'step': s['key'], 'member': s['member']['name'], 'state': s['state']} for s in card['flow']['steps']
        ]
    if chat_delivery(card):
        if not card['attempts']:
            result['output'] = card['flow'].get('summary', '')
        else:
            last = card['attempts'][-1]
            result.update(output=last.get('output', ''), truncated=last.get('truncated', False))
            if last.get('workflow'):
                result.update(
                    workflow=last['workflow']['name'], execution=last.get('execution'), steps=last.get('nodes', [])
                )
    return result


def view(board, scope, *, bot_chat=False, member=None):
    teams = {t['id']: t for t in board['teams'] if member is None or any(m['id'] == member for m in t['members'])}
    cards = {
        reference(c): c
        for c in board['cards']
        if c.get('origin') == scope and c['team'] in teams and c.get('_bot_origin') is bot_chat
    }
    return teams, cards


def lookup(rows, key):
    if key not in rows:
        raise ValueError('Item not available to this conversation. Check the team and task number.')
    return rows[key]


def roster(teams):
    return [
        {
            'team': t['id'],
            'name': t['name'],
            'leader': t.get('leader'),
            'members': t['members'],
            'description': t['description'],
            'collaboration': t['collaboration'],
        }
        for t in teams.values()
    ]


def supplement(card, key, note):
    """Extend the input of an unstarted task exactly once, without dispatching it."""
    existing = card.get('_supplements', {})
    digest = sha256(note.encode()).hexdigest()
    if key in existing:
        if existing[key] != digest:
            raise ValueError('Request ID already used for a different supplement.')
        return
    if card['state'] != 'todo' or card.get('tool_dispatch') or card['attempts']:
        raise ValueError('Only an unstarted task can be supplemented. Use a comment for active work.')
    brief = card['brief'] + '\n\n' + note
    if len(brief) > 4000 or len(existing) >= 100:
        raise ValueError('The brief can contain up to 4000 characters and 100 supplements.')
    card.setdefault('_initial_brief', sha256(card['brief'].encode()).hexdigest())
    card['brief'] = brief
    card.setdefault('_supplements', {})[key] = digest


def review_snapshot(board, card, team):
    if not chat_delivery(card) or card['state'] != 'review' or card.get('pending_notes'):
        raise ValueError('This delivery cannot be reviewed from chat. Check the board.')
    if any(c.get('parent') == card['id'] and c['state'] != 'done' for c in board['cards']):
        raise ValueError('Complete the linked subtasks first.')
    delivery = describe(card, detail=True)
    if delivery.get('truncated') or not delivery.get('output', '').strip():
        raise ValueError('Check the full delivery on the board before reviewing.')
    # Ignore unrelated board changes, but invalidate a draft if the delivery or recipient changes.
    attempt = card['attempts'][-1]['ref'] if card['attempts'] else card['flow']['reviews'][-1]['attempts'][-1]['ref']
    snapshot = [card['id'], card.get('owner'), attempt, delivery['output'], team]
    return sha256(json.dumps(snapshot, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


WORDS = {'accept': ('ACCEPT', '验收', '承認'), 'revise': ('REVISE', '返工', '修正')}


def propose(board, card, team, session, decision, key, note):
    """Tools can request a review. Only an inbound message can confirm one."""
    if getattr(session, 'host_trigger', None) != 'bot_message' or card.get('_bot_origin') is not True:
        raise ValueError('Review requires the original bot chat.')
    if key in card.get('_reviewed', ()):
        raise ValueError('This review request was already confirmed. Check the current delivery.')
    snapshot = review_snapshot(board, card, team)
    pending = card.get('_chat_review')
    if pending and pending['request_id'] == key:
        if (pending['decision'], pending['note'], pending['snapshot']) != (decision, note, snapshot):
            raise ValueError('Review request changed. Use a new request ID.')
    if not pending or pending['request_id'] != key or pending['expires'] <= time.time():
        pending = card['_chat_review'] = {
            'request_id': key,
            'decision': decision,
            'note': note,
            'snapshot': snapshot,
            'code': token_hex(4).upper(),
            'expires': int(time.time()) + 600,
        }
    return {
        **describe(card),
        'confirmation_required': True,
        'expires_at': pending['expires'],
        'reply_options': [f'{reference(card)} {word} {pending["code"]}' for word in WORDS[decision]],
        **({'revision': note} if note else {}),
    }
