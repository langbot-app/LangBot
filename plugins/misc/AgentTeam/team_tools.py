"""Host-authorized tool surface for handing work from a conversation to a team."""

from hashlib import sha256
import json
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
    if not card.get('tool_dispatch') or card.get('history') or card.get('pending_notes') or card['state'] != 'done':
        return False
    if card['attempts']:
        return card['attempts'][-1]['status'] == 'completed' and all(
            a.get('source') == 'tool' for a in card['attempts']
        )
    return (card.get('flow') or {}).get('phase') == 'ready'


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
    if card.get('flow') and card.get('tool_dispatch') and not card.get('history'):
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
    if (
        card['state'] not in ('todo', 'in_progress')
        or card.get('tool_dispatch')
        or card['attempts']
        or card.get('flow')
        or card.get('history')
    ):
        raise ValueError('Only an unstarted task can be supplemented. Use a comment for active work.')
    brief = card['brief'] + '\n\n' + note
    if len(brief) > 4000 or len(existing) >= 100:
        raise ValueError('The brief can contain up to 4000 characters and 100 supplements.')
    card.setdefault('_initial_brief', sha256(card['brief'].encode()).hexdigest())
    card['brief'] = brief
    card.setdefault('_supplements', {})[key] = digest
