"""Workflow triggers: what starts a run besides a bot message route.

Each ``start`` step of a graph carries one trigger as its config. The
``triggers`` column is derived from them and adds the ``start`` step id.
"""

import copy
import re
import secrets

COMMAND_NAME = re.compile(r'^[^\s/]{1,32}$')
TARGET_TYPES = ('person', 'group')


def _covers(pattern, event_type):
    # Same rules as event routes: "*" or "group.*" cover a family of events.
    if event_type == 'message.received':
        return False
    if pattern == '*' or pattern == event_type:
        return True
    return pattern.endswith('.*') and event_type.startswith(pattern[:-1])


def accepts_event(workflow, event_type):
    for trigger in workflow.get('triggers', [{'type': 'message'}]):
        if trigger['type'] == 'message' and event_type == 'message.received':
            return True
        if trigger['type'] == 'event' and any(_covers(pattern, event_type) for pattern in trigger['events']):
            return True
    return False


def event_patterns(workflow):
    """Event patterns a bot can route to this workflow."""
    patterns = []
    for trigger in workflow.get('triggers', [{'type': 'message'}]) or []:
        if trigger.get('type') == 'message':
            patterns.append('message.received')
        elif trigger.get('type') == 'event':
            patterns.extend(trigger.get('events') or [])
    return list(dict.fromkeys(patterns))


def accepts_route(workflow, route_pattern):
    """Whether a bot event route (possibly a wildcard) can reach this workflow."""
    for pattern in event_patterns(workflow):
        if route_pattern == 'message.received':
            if pattern == route_pattern:
                return True
            continue
        if pattern == route_pattern or route_pattern == '*' or pattern == '*':
            return True
        if route_pattern.endswith('.*') and pattern.startswith(route_pattern[:-1]):
            return True
        if pattern.endswith('.*') and route_pattern.startswith(pattern[:-1]):
            return True
    return False


def triggers_of(workflow, kind):
    return [trigger for trigger in workflow.get('triggers') or [] if trigger.get('type') == kind]


def _cron_field(field, low, high):
    values = set()
    for part in field.split(','):
        step = 1
        has_step = '/' in part
        if has_step:
            part, raw_step = part.split('/', 1)
            step = int(raw_step)
            if step < 1:
                raise ValueError('Cron step must be positive')
        if part == '*':
            start, end = low, high
        elif '-' in part:
            start, end = (int(value) for value in part.split('-', 1))
        else:
            start = int(part)
            # 5/15 starts at 5 and repeats to the end of the field, as cron does.
            end = high if has_step else start
        if not low <= start <= end <= high:
            raise ValueError('Cron value out of range')
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expression):
    """Parse a five-field cron expression into sets of allowed values."""
    fields = str(expression).split()
    if len(fields) != 5:
        raise ValueError('Cron needs five fields: minute hour day month weekday')
    bounds = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
    try:
        minute, hour, day, month, weekday = (
            _cron_field(field, low, high) for field, (low, high) in zip(fields, bounds)
        )
    except ValueError as exc:
        raise ValueError(f'Invalid cron expression: {exc}') from exc
    if 7 in weekday:
        weekday = (weekday - {7}) | {0}
    return minute, hour, day, month, weekday, fields[2] == '*', fields[4] == '*'


def cron_matches(expression, moment):
    minute, hour, day, month, weekday, any_day, any_weekday = parse_cron(expression)
    if moment.minute not in minute or moment.hour not in hour or moment.month not in month:
        return False
    day_ok = moment.day in day
    weekday_ok = (moment.isoweekday() % 7) in weekday
    # Standard cron: when both day fields are restricted, either may match.
    if any_day or any_weekday:
        return day_ok and weekday_ok
    return day_ok or weekday_ok


def every_as_cron(every):
    """The cron expression firing exactly where ``schedule_due`` fires ``every``.

    ``every`` minutes means minute-of-day multiples in the workflow timezone.
    Returns None when no single cron expression can express it (e.g. 45).
    """
    every = int(every)
    if every <= 0:
        raise ValueError('every must be positive')
    if every == 1:
        return '* * * * *'
    if 60 % every == 0:
        return '0 * * * *' if every == 60 else f'*/{every} * * * *'
    if every % 60 == 0:
        hours = every // 60
        if hours >= 24:
            return '0 0 * * *'
        # minute-of-day % every == 0 <=> minute 0 of hours divisible by ``hours``.
        return f'0 */{hours} * * *'
    return None


def next_every_slot(every, timezone_name, after=None):
    """Next UTC instant whose local minute-of-day is a multiple of ``every``."""
    from datetime import datetime, timedelta, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(timezone_name or 'UTC')
    except (ValueError, ZoneInfoNotFoundError):
        zone = timezone.utc
    instant = (after or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(second=0, microsecond=0)
    local = instant.astimezone(zone)
    minute = local.hour * 60 + local.minute
    wait = min(every - minute % every, 1440 - minute)
    candidate = instant + timedelta(minutes=wait)
    if candidate.astimezone(zone).utcoffset() == local.utcoffset():
        return candidate

    # A clock change can skip or repeat slots. Walk real minutes only in that case.
    while True:
        instant += timedelta(minutes=1)
        if schedule_due({'every': every}, instant.astimezone(zone)):
            return instant


def parse_run_at(value):
    """A once trigger's wall time (``YYYY-MM-DDTHH:MM``) in the workflow time zone."""
    from datetime import datetime

    if not isinstance(value, str) or not value.strip():
        raise ValueError('Choose when the schedule runs')
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ValueError('Invalid run time') from exc
    return moment.replace(tzinfo=None, second=0, microsecond=0)


def run_at_instant(value, timezone_name):
    """The UTC instant of a once trigger's wall time."""
    from datetime import timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo(timezone_name or 'UTC')
    except (ValueError, ZoneInfoNotFoundError):
        zone = timezone.utc
    return parse_run_at(value).replace(tzinfo=zone).astimezone(timezone.utc)


def schedule_due(trigger, moment):
    """Whether a schedule trigger fires in the minute of ``moment`` (workflow timezone)."""
    if trigger.get('run_at'):
        return parse_run_at(trigger['run_at']) == moment.replace(tzinfo=None, second=0, microsecond=0)
    if trigger.get('every'):
        every = int(trigger['every'])
        return (moment.hour * 60 + moment.minute) % every == 0
    return cron_matches(trigger['cron'], moment)


def parse_command_args(trigger, text):
    """Split the text after a command into named arguments; the last one takes the rest."""
    declared = [arg for arg in trigger.get('args') or [] if isinstance(arg, dict) and arg.get('name')]
    words = text.split(maxsplit=max(len(declared) - 1, 0)) if declared else []
    args = {arg['name']: (words[index] if index < len(words) else '') for index, arg in enumerate(declared)}
    missing = [arg['name'] for arg in declared if arg.get('required') and not args[arg['name']]]
    return args, missing


def validate_triggers(triggers):
    """Validate triggers in place; webhook triggers receive their secret here."""
    if not isinstance(triggers, list) or not triggers:
        raise ValueError('Choose at least one trigger')
    commands = set()
    for trigger in triggers:
        kind = trigger.get('type') if isinstance(trigger, dict) else None
        if kind == 'message':
            continue
        if kind == 'event':
            events = trigger.get('events')
            if (
                not isinstance(events, list)
                or not events
                or not all(isinstance(event, str) and event and event != 'message.received' for event in events)
            ):
                raise ValueError('Select at least one non-message event')
            continue
        if kind == 'command':
            names = [trigger.get('name'), *(trigger.get('aliases') or [])]
            if not all(isinstance(name, str) and COMMAND_NAME.match(name) for name in names):
                raise ValueError('Command names must be 1-32 characters without spaces or "/"')
            if len(set(names)) != len(names) or commands & set(names):
                raise ValueError('A command name is used twice in this workflow')
            commands.update(names)
            args = trigger.get('args') or []
            if not isinstance(args, list) or not all(
                isinstance(arg, dict) and isinstance(arg.get('name'), str) and arg['name'].strip() for arg in args
            ):
                raise ValueError('Every command argument needs a name')
            bots = trigger.get('bots', 'all')
            if bots != 'all' and not (isinstance(bots, list) and all(isinstance(bot, str) for bot in bots)):
                raise ValueError('Command bots must be "all" or a list of bots')
            continue
        if kind == 'schedule':
            if trigger.get('run_at'):
                parse_run_at(trigger['run_at'])
            elif trigger.get('every'):
                every = trigger['every']
                if not isinstance(every, int) or not 1 <= every <= 1440:
                    raise ValueError('Repeat interval must be 1-1440 minutes')
            else:
                parse_cron(trigger.get('cron', ''))
            if not isinstance(trigger.get('bot_uuid'), str) or not trigger['bot_uuid']:
                raise ValueError('Choose the bot that sends scheduled messages')
            targets = trigger.get('targets')
            if (
                not isinstance(targets, list)
                or not targets
                or not all(
                    isinstance(target, dict)
                    and target.get('type') in TARGET_TYPES
                    and isinstance(target.get('id'), str)
                    and target['id'].strip()
                    for target in targets
                )
            ):
                raise ValueError('Add at least one chat to send scheduled messages to')
            continue
        if kind == 'webhook':
            if not isinstance(trigger.get('bot_uuid'), str) or not trigger['bot_uuid']:
                raise ValueError('Choose the bot that receives the webhook')
            if not isinstance(trigger.get('secret'), str) or len(trigger['secret']) < 16:
                trigger['secret'] = secrets.token_urlsafe(24)
            continue
        raise ValueError('Unsupported workflow trigger')


REF_BLOCK = re.compile(r'\{\{.*?\}\}|\{%.*?%\}', re.S)


def _starts(graph):
    nodes = graph.get('nodes') if isinstance(graph, dict) else None
    return [
        node
        for node in (nodes if isinstance(nodes, list) else [])
        if isinstance(node, dict) and node.get('type') == 'start' and isinstance(node.get('config'), dict)
    ]


def start_error(config):
    """Why a start cannot fire yet, or None."""
    try:
        validate_triggers([dict(config)])
    except (ValueError, TypeError, AttributeError) as exc:
        return str(exc) or 'Invalid trigger'
    return None


def _claims(config):
    """What a start listens to; two starts must not listen to the same thing."""
    kind = config.get('type')
    if kind == 'message':
        return [('event', 'message.received')]
    if kind == 'event':
        return [('event', event) for event in config.get('events') or []]
    if kind == 'command':
        return [('command', name) for name in (config.get('name'), *(config.get('aliases') or [])) if name]
    return []


def start_conflicts(nodes):
    """Ids of starts that repeat an event or command of an earlier start."""
    taken, conflicts = set(), []
    for node in nodes:
        if start_error(node['config']):
            continue
        claims = set(_claims(node['config']))
        if claims & taken:
            conflicts.append(node['id'])
        taken |= claims
    return conflicts


def derive_triggers(graph):
    """Triggers of every usable start; webhook starts receive their secret here."""
    starts = [node for node in _starts(graph) if isinstance(node.get('id'), str)]
    conflicts = set(start_conflicts(starts))
    triggers = []
    for node in starts:
        if node['id'] in conflicts or start_error(node['config']):
            continue
        validate_triggers([node['config']])
        triggers.append({**node['config'], 'start': node['id']})
    return triggers


def upgrade_graph(graph, triggers=None):
    """Give a graph with one unconfigured start a start per trigger, all leading to its first step."""
    starts = _starts(graph)
    if len(starts) != 1 or starts[0]['config'].get('type'):
        return graph
    expanded = []
    for trigger in triggers if isinstance(triggers, list) and triggers else [{'type': 'message'}]:
        trigger = {key: value for key, value in trigger.items() if key != 'start'}
        if trigger.get('type') == 'event' and isinstance(trigger.get('events'), list):
            expanded.extend({**trigger, 'events': [event]} for event in trigger['events'])
        else:
            expanded.append(trigger)
    graph = copy.deepcopy(graph)
    first = _starts(graph)[0]
    ids = {node.get('id') for node in graph['nodes'] if isinstance(node, dict)}
    first['config'] = expanded[0]
    outgoing = [
        edge for edge in graph.get('edges') or [] if isinstance(edge, dict) and edge.get('from') == first.get('id')
    ]
    if len(expanded) > 1:
        # Shared steps read whichever start fired.
        pattern = re.compile(rf'(?<![\w.]){re.escape(str(first.get("id")))}(?=[.\[])')

        def rewrite(value):
            if isinstance(value, str):
                return REF_BLOCK.sub(lambda match: pattern.sub('trigger', match.group(0)), value)
            if isinstance(value, list):
                return [rewrite(item) for item in value]
            if isinstance(value, dict):
                return {key: rewrite(item) for key, item in value.items()}
            return value

        for node in graph['nodes']:
            if isinstance(node, dict) and node.get('type') != 'start' and isinstance(node.get('config'), dict):
                code = node['config'].get('code') if node.get('type') == 'code' else None
                node['config'] = rewrite(node['config'])
                if code is not None:
                    node['config']['code'] = code
        first['name'] = ''
    index = 1
    for trigger in expanded[1:]:
        index += 1
        while f'start_{index}' in ids:
            index += 1
        ident = f'start_{index}'
        ids.add(ident)
        graph['nodes'].append({'id': ident, 'type': 'start', 'name': '', 'config': trigger})
        graph['edges'].extend({**edge, 'from': ident} for edge in outgoing)
    return graph


def start_for_event(triggers, event_type):
    """The start that handles an event; the most specific pattern wins."""
    best = None
    for trigger in triggers or []:
        if trigger.get('type') == 'message':
            patterns = ['message.received'] if event_type == 'message.received' else []
        elif trigger.get('type') == 'event':
            patterns = [pattern for pattern in trigger.get('events') or [] if _covers(pattern, event_type)]
        else:
            continue
        for pattern in patterns:
            if best is None or len(pattern) > best[0]:
                best = (len(pattern), trigger.get('start'))
    return best[1] if best else None
