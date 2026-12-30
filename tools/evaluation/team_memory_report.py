"""Read evidence from a disposable Team Memory calibration. Never export raw sessions."""

from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import sqlite3
from uuid import UUID

from .pipeline import save
from .team_memory import plan, score


def short_id(value):
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def decode(v):
    """Unwrap JSON text items; only protocol results are eligible evidence."""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return
    if isinstance(v, list):
        for item in v:
            yield from decode(item)
    elif isinstance(v, dict):
        if v.get('type') in ('input_text', 'text', 'output_text') and 'text' in v:
            yield from decode(v['text'])
        elif 'exit_code' in v or 'result' in v or 'box_id' in v or ('id' in v and 'status' in v):
            yield v


def inspect_trace(path, history, writer):
    """Use only this test's matching CLI session and the fields needed by the scorer."""
    usage = {}
    results = []
    models = set()
    tags = [item.split()[-1] for item in history]
    inputs = []
    answers = []
    with path.open(encoding='utf-8') as trace:
        for line in trace:
            head = line[:240]
            if '"type":"turn_context"' in head:
                models.add(json.loads(line)['payload']['model'])
            elif '"type":"token_usage_record"' in head:
                item = json.loads(line)['payload']
                counts = {
                    k: item['usage'][k]
                    for k in ('input_tokens', 'output_tokens', 'cached_input_tokens', 'total_tokens')
                }
                assert usage.setdefault(item['response_id'], counts) == counts
            elif '"type":"response_item"' in head:
                if '"type":"custom_tool_call_output"' in head:
                    results.extend(decode(json.loads(line)['payload']['output']))
                elif '"type":"message"' in head and '"role":"user"' in head:
                    inputs.append(''.join(x.get('text', '') for x in json.loads(line)['payload']['content']))
                elif '"role":"assistant"' in head and '"phase":"final_answer"' in line:
                    answers.append(''.join(x.get('text', '') for x in json.loads(line)['payload']['content']).strip())
    assert models == {'gpt-6.3-astra'} and len(answers) == 1 and inputs
    assert all(any(tag in msg for msg in inputs) == writer for tag in tags)
    (box,) = set(row['box_id'] for row in results if 'box_id' in row)
    responses = [row['result'] for row in results if 'result' in row]
    totals = Counter()
    for counts in usage.values():
        totals.update(counts)
    return short_id(box), responses, answers[0], dict(totals) if usage else None


def report(directory: Path, trace_dir: Path, embedding_log: Path):
    dataset = plan()
    history = dataset['history']
    expected = {q['id']: q for q in dataset['questions']}
    events = [json.loads(line) for line in (directory / 'memory-receipts.jsonl').read_text().splitlines()]
    if [row['mode'] for row in events] != ['write', *expected]:
        raise ValueError('Incomplete calibration. Inspect card receipts before any additional dispatch.')
    db = sqlite3.connect((directory / 'instance/data/langbot.db').resolve().as_uri() + '?mode=ro', uri=True)
    pc = events[0]['backend'] == 'langbot-team/PowerContext'
    cards = []
    for row in events:
        case = row['mode']
        writer = case == 'write'
        assert row['dataset_sha256'] == dataset['dataset_sha256'] and row['state'] == 'done'
        assert row['backend'] == events[0]['backend'] and row['agent'] == events[0 if writer else 1]['agent']
        assert row['project'] == (dataset['history_project'] if writer else expected[case]['project'])
        (run,) = db.execute(
            "select agent_run_id from scheduled_task_runs where task_uuid=? and status='completed'", (row['schedule'],)
        ).fetchall()
        (run_id,) = run
        (sid,) = db.execute(
            "select json_extract(data_json,'$.value') from agent_run_event where run_id=? and type='state.updated' and json_extract(data_json,'$.key')='external.codex_session_id'",
            (run_id,),
        ).fetchone()
        (trace,) = trace_dir.glob(f'*{UUID(sid)}.jsonl')
        box, replies, answer, recorded = inspect_trace(trace, history, writer)
        assert hashlib.sha256(answer.encode()).hexdigest() == row['reply_sha256']
        matched = (answer == 'SAVED') if writer else score(expected[case], answer)
        assert matched == row['match']
        ranks = []
        if writer:
            assert len(replies) == len(history)
            for text, reply in zip(history, replies):
                assert ('Artifacts:' in reply) if pc else (text in reply)
        else:
            (reply,) = replies
            if reply not in ('No relevant memories found.', 'No relevant PowerContext memories found.'):
                data = json.loads(reply)
                if pc:
                    assert data['mode'] == 'vector'
                    for hit in data['hits']:
                        assert hit['matched_by'] == ['vector']
                        memory = hit['memory']
                        ranks.append(
                            {
                                'history_index': history.index(memory['text']),
                                'ref': short_id(memory['artifact']['artifact_id']),
                                'revision': memory['artifact']['revision'],
                            }
                        )
                else:
                    for hit in data['episodes']:
                        assert hit['sender_id'] == 'agent:' + events[0]['agent']
                        ranks.append({'history_index': history.index(hit['content']), 'ref': short_id(hit['id'])})
        with embedding_log.open() as log:
            requests = [
                x
                for x in map(json.loads, log)
                if x['client'] == ('pc' if pc else 'ltm') and row['start'] <= x['time'] <= row['finish']
            ]
        assert all(r['dimensions'] == 384 and r['norms'] == [1.0] for r in requests)
        if not writer and requests:
            assert all(
                r['sha256'] == [hashlib.sha256(expected[case]['question'].encode()).hexdigest()] for r in requests
            )
        allowed = {'SAVED', 'UNKNOWN', *(item.split()[-1] for item in history)}
        cards.append(
            dict(
                id=case,
                status=row['state'],
                answer=answer if answer in allowed else '[redacted]',
                exact=matched,
                run=short_id(run_id),
                schedule=short_id(row['schedule']),
                thread=short_id(sid),
                box=box,
                seconds=round(row['finish'] - row['start'], 2),
                retained_usage=recorded,
                tool_results=len(replies),
                embedding_requests=len(requests),
                ranked_hits=ranks,
                trace_sha256=hashlib.sha256(trace.read_bytes()).hexdigest(),
            )
        )
    assert len({c['box'] for c in cards}) == len(cards) == len({c['thread'] for c in cards})
    return dict(
        schema='langbot.team-memory-results.v1',
        dataset_sha256=dataset['dataset_sha256'],
        question_set_sha256=dataset['question_set_sha256'],
        backend=events[0]['backend'],
        runner=events[0]['runner'],
        model='gpt-6.3-astra',
        embedding='all-MiniLM-L6-v2',
        usage_complete=False,
        correct=sum(c['exact'] for c in cards[1:]),
        cards=cards,
    )


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ['directory', 'trace_dir', 'embedding_log', 'output']:
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    save(args.output, report(args.directory, args.trace_dir, args.embedding_log))
