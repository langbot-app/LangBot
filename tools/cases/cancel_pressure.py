"""Opt-in isolation with one active tool cancellation and 19 live HTTP neighbors on a local Docker daemon."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import subprocess
import threading
import time

from tools.base.common import require
from tools.base.evidence import checked
from tools.base.ledger import ledger
from tools.cases import execution


def epoch_iso(value):
    t = datetime.fromisoformat(value)
    return (t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)).timestamp()


def docker_id(name):
    require(isinstance(name, str) and re.fullmatch('[A-Za-z0-9][A-Za-z0-9._-]+', name), 'Invalid QA container name')
    ident = subprocess.check_output(
        ['docker', 'inspect', '--type', 'container', '-f', '{{.Id}}', name], text=True, timeout=3
    ).strip()
    require(re.fullmatch('[0-9a-f]{64}', ident), 'Cannot identify this QA session')
    return ident


def verify_old_box(ident, start, close):
    # Filter by the original immutable container ID, never the replacement's reusable session name.
    raw = subprocess.check_output(
        [
            'docker',
            'events',
            '--since',
            str(int(start) - 1),
            '--until',
            str(int(time.time())),
            '--filter',
            'container=' + ident,
            '--format',
            '{{json .}}',
        ],
        text=True,
        timeout=8,
    )
    events = [json.loads(s) for s in raw.splitlines() if s.strip()]

    return check_stop(events, ident, close)


def check_stop(events, ident, close):
    own = [r for r in events if r.get('Actor', {}).get('ID') == ident]
    launched = [
        r
        for r in own
        if r.get('Action', '').startswith('exec_start')
        and 'sleep 8;' in r['Action']
        and 'LATE_SIDE_EFFECT' in r['Action']
    ]
    require(len(launched) == 1, 'No unique delayed exec start in Docker evidence')
    exec_id = launched[0]['Actor']['Attributes']['execID']
    exits = [r for r in own if r['Action'] == 'exec_die' and r['Actor']['Attributes'].get('execID') == exec_id]
    require(exec_id and len(exits) == 1, 'Missing delayed command exit evidence')
    require(int(exits[0]['Actor']['Attributes']['exitCode']) != 0, 'Delayed command was allowed to finish')
    death = [r['timeNano'] / 1e9 for r in own if r['Action'] == 'die']
    require(len(death) == 1, 'No unique old-container stop evidence')
    t, stopped = launched[0]['timeNano'] / 1e9, death[0]
    require(
        t <= close <= exits[0]['timeNano'] / 1e9 <= stopped and 0 < stopped - t < 8,
        'Old Box not stopped before delayed command deadline',
    )
    return dict(
        tool_to_close_ms=round((close - t) * 1000, 2),
        close_to_box_stop_ms=round((stopped - close) * 1000, 2),
        remaining_before_marker_ms=round((t + 8 - stopped) * 1000, 2),
    )


def verify_terminal(events, *, cancelled):
    require(events, 'Missing event evidence')
    terminal = None
    for index, event in enumerate(events, 1):
        require(event['sequence'] == index, 'Event sequence is discontinuous')
        kind = event['type']
        if terminal:
            require(
                event['source'] == 'host' and (kind.startswith('admin.') or kind == 'run.cancel_ack'),
                'Late business event or duplicate terminal',
            )
        if kind == 'run.failed' and str(json.loads(event['data_json']).get('code')).strip() == 'cancelled':
            kind = 'run.cancelled'
        if kind in ('run.completed', 'run.failed', 'run.cancelled', 'run.timeout', 'run.timed_out'):
            terminal = kind
    # Stream disconnect may be finalized solely by the host, without a runner terminal event.
    require(
        terminal in (None, 'run.cancelled') if cancelled else terminal == 'run.completed', 'Terminal event mismatch'
    )


def run_pressure(suite, row, bot):
    from tools.cases.isolation import lane, turn, merge_receipts, verify_blackbox_replies, verify_wire

    n = 19
    peers = [lane(suite, *bot) for _ in range(n)]
    receipts = [{} for _ in peers]
    groups = ['group_' + peer['group'] for peer in peers]
    barrier = threading.Barrier(n + 1)
    start = time.time()
    record = {}
    futures = []
    with ThreadPoolExecutor(max_workers=n) as pool:
        # Complete the ledger setup before starting the eight-second tool deadline.
        for peer, receipt in zip(peers, receipts):
            futures.append(pool.submit(turn, suite, peer, 1, barrier, receipt, barrier_seconds=90))

        def before_cancel():
            box = row['box_before_interrupt']
            require(box['backend_name'] == 'docker', 'Docker expected')
            record['container'] = docker_id(box['backend_session_id'])
            barrier.wait(timeout=suite.timeout(10))
            # Leave room for the close to reach the executor before the delayed write.
            deadline = time.monotonic() + 6.25
            with closing(ledger(suite)) as db:
                while True:
                    sql = (
                        'SELECT conversation_id FROM agent_run WHERE workspace_id=? AND id>? '
                        'AND conversation_id IN (' + ','.join('?' for _ in groups) + ') '
                        'AND started_at IS NOT NULL AND finished_at IS NULL'
                    )
                    rows = db.execute(sql, (suite.variables['workspace_uuid'], row['after_id'], *groups)).fetchall()
                    active = len({r['conversation_id'] for r in rows})
                    if active == n or time.monotonic() >= deadline:
                        break
                    time.sleep(0.04)
            row['observed_neighbors'] = active
            checked(row, 'neighbor_active_at_cancel', lambda: require(active == n, 'Insufficient active neighbors'))
            require(
                execution._sessions(suite).get(row['box_session_id'], {}).get('status') == 'running',
                'Tool stopped before closing stream',
            )

        try:
            execution.run_case(suite, {'scenario': 'execution.cancel_cleanup'}, row, before_cancel=before_cancel)
        finally:
            barrier.abort()
            errors = []
            for f in futures:
                try:
                    f.result(timeout=suite.timeout(70))
                except Exception as exc:
                    errors.append(type(exc).__name__)
            merge_receipts(row, receipts)
            row['pressure_errors'] = errors
        require(len(futures) == n and not errors, 'Neighbor failure or missing request')
    checked(row, 'blackbox_neighbor_reply', lambda: verify_blackbox_replies(receipts, n))
    row['wire'] = checked(row, 'neighbor_identity_once', lambda: verify_wire(suite, row, receipts))
    cancelled = [r for r in row['scenario_runs'] if r['expected_status'] == 'cancelled']
    require(len(cancelled) == 1 and cancelled[0]['status'] == 'cancelled', 'One cancelled target required')
    instant = row['cancel_requested_at']
    target = cancelled[0]
    stop = epoch_iso(target['finished_at'])
    count = sum(
        epoch_iso(r['interval']['started_at']) <= instant < epoch_iso(r['interval']['finished_at']) for r in receipts
    )
    row['observed_overlap'] = count
    row['close_to_terminal_ms'] = round((stop - instant) * 1e3, 3)
    require(stop >= instant, 'Terminal status predated cancellation')
    checked(
        row,
        'cancellation_overlapped_neighbor',
        lambda: require(
            count == n and len({r['interval']['run_id'] for r in receipts}) == n,
            'Not all 19 neighbors were active at cancel',
        ),
    )
    with closing(ledger(suite)) as db:
        for run_id in [target['run_id'], *(r['interval']['run_id'] for r in receipts)]:
            events = db.execute(
                'SELECT sequence,type,source,data_json FROM agent_run_event WHERE run_id=? ORDER BY sequence', (run_id,)
            ).fetchall()
            verify_terminal(events, cancelled=run_id == target['run_id'])
    row['old_box'] = checked(
        row, 'old_box_before_deadline', lambda: verify_old_box(record['container'], start, instant)
    )
