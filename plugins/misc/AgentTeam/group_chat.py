"""Explicit team rooms. Addresses come only from the board, never from a model."""

from uuid import uuid4

import team_tools as tools


def _id(value):
    if not isinstance(value, str) or not 0 < len(value) <= 200 or not value.isprintable() or value.strip() != value:
        raise ValueError('Invalid group or platform user ID.')
    return value


def configure(team, body, bots):
    """Replace all private routes together. Changing a binding never republishes old cards."""
    mode = body.get('mode') if isinstance(body, dict) else None
    if mode == 'off':
        team.pop('_room', None)
        team.pop('room_mode', None)
        return
    routes = body.get('routes') if isinstance(body, dict) else None
    if mode not in ('single', 'multi') or not isinstance(routes, dict):
        raise ValueError('Choose a group mode.')
    expected = {team['leader']} if mode == 'single' else {m['id'] for m in team['members']}
    if set(routes) != expected:
        raise ValueError('Select a bot for every role.')
    available = {b['id']: b['adapter'] for b in bots}
    channels = {}
    adapters = set()
    for agent, route in routes.items():
        bot = route.get('bot') if isinstance(route, dict) else None
        if not isinstance(bot, str) or not available.get(bot) or bot in channels:
            raise ValueError('Choose distinct, enabled bots from this workspace.')
        adapters.add(available[bot])
        users = route.get('users', [])
        if not isinstance(users, list) or len(users) > 50:
            raise ValueError('Use up to 50 platform user IDs per bot.')
        channels[bot] = {'group': _id(route.get('group')), 'users': [_id(u) for u in users], 'agent': agent}
    if len(adapters) != 1:
        raise ValueError('Choose bots on the same adapter.')
    team['_room'] = {'key': uuid4().hex, 'channels': channels}
    team['room_mode'] = mode


def channel(team, session):
    if getattr(session, 'host_trigger', None) != 'bot_message' or session.launcher_type.value != 'group':
        return None
    route = team.get('_room', {}).get('channels', {}).get(session.bot_uuid)
    if route and route['group'] == str(session.launcher_id):
        return route
    return None


def access(teams, cards, board, session, action):
    """A peer may inspect status or comment, never see another person's delivery or dispatch."""
    if getattr(session, 'host_trigger', None) != 'bot_message' or session.launcher_type.value != 'group':
        return teams, cards, set()
    teams = {k: t for k, t in teams.items() if not t.get('_room') or channel(t, session)}
    cards = {k: c for k, c in cards.items() if c['team'] in teams}
    peers = set()
    if action in ('get_task', 'comment_task', 'list_tasks'):
        for card in board['cards']:
            team = teams.get(card['team'])
            key = tools.reference(card)
            if not team or key in cards or not card.get('_room_key') or not card.get('_bot_origin'):
                continue
            route = channel(team, session)
            if route and card['_room_key'] == team['_room']['key'] and str(session.sender_id) in route['users']:
                cards[key] = card
                peers.add(key)
    return teams, cards, peers


def status(card):
    return {'task': tools.reference(card), 'state': card['state'], 'team': card['team']}


def recipient(team, card, session, member):
    route = channel(team, session)
    if not route or card.get('_room_key') != team['_room']['key']:
        if member:
            raise ValueError('This task has no active group binding.')
        return None
    if team['room_mode'] == 'multi' and route['agent'] != team['leader']:
        if member and member != route['agent']:
            raise ValueError('Address the bot for this member.')
        member = route['agent']
    if not member:
        return None
    if not any(m['id'] == member for m in team['members']):
        raise ValueError('Choose a member of this team.')
    return member


# Only fixed phrases, roster names and step numbers may leave the board.
_LABELS = {
    'plan': ('Planning', '正在规划', '計画中'),
    'assigned': ('Assigned', '已接单', '担当決定'),
    'submitted': ('Submitted', '已提交', '提出済み'),
    'review': ('Reviewing', '正在复核', '確認中'),
    'revision': ('Revising', '正在返工', '修正中'),
    'handoff': ('Handoff', '已交接', '引き継ぎ'),
    'failed': ('Needs attention', '需要人工处理', '要対応'),
    'done': ('Completed', '已完成', '完了'),
}


def events(card, team):
    """Derive a bounded set of milestones from durable receipts, including fast completions."""
    room = team.get('_room')
    if not room or room['key'] != card.get('_room_key') or not card.get('_broadcast'):
        return
    lang = {'zh': 1, 'ja': 2}.get(room.get('language', team.get('notice_language')), 0)
    destinations = {v['agent']: (k, v['group']) for k, v in room['channels'].items()}
    names = {m['id']: m['name'] for m in team['members']}
    leader = team['leader']

    def event(key, member, phase, step=''):
        bot, group = destinations[member if team['room_mode'] == 'multi' else leader]
        label = names[member].replace('@', '＠').replace('\n', ' ')[:60]
        message = f'{tools.reference(card)} · {label} · {_LABELS[phase][lang]}{step}'
        return key, bot, group, message

    flow = card.get('flow') or {}
    jobs = [flow['planner'], *flow['steps'], *flow['reviews']] if flow else []
    milestones = []
    for job in [*jobs, card]:
        key = job.get('key', '')
        for index, attempt in enumerate(job['attempts']):
            suffix = f' #{key}' if key.isdigit() else ''
            if not attempt.get('schedule'):
                continue
            mid = attempt['member']['id']
            ref = attempt['ref']
            phase = 'assigned'
            if key == 'plan':
                phase = 'plan'
            elif key.startswith('check') or attempt.get('followup'):
                phase = 'review'
            elif index:
                phase = 'revision'
            elif job.get('from_step'):
                phase = 'handoff'
                suffix = f' #{job["from_step"]} → #{key}'
            milestones.append((attempt['started'], event(ref, mid, phase, suffix)))
            if attempt['status'] == 'completed' and key.isdigit():
                milestones.append((attempt.get('finished', ''), event(ref + ':done', mid, 'submitted', suffix)))
    for _, item in sorted(milestones, key=lambda row: row[0]):
        yield item
    if card['state'] in ('done', 'failed') and not card.get('pending_notes'):
        yield event('end:' + str(len(card['attempts'])), leader, card['state'])


def instructions(card, member, *, leader=False):
    """Apply addressed input at the next turn. Running schedules are immutable."""
    return [
        {'member': n.get('recipient'), 'text': n['text']}
        for n in card.get('comments', [])
        if n.get('_instruction') and (leader or not n.get('recipient') or n['recipient'] == member)
    ][-8:]
