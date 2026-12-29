"""Explore outbound IM limits and LINE mention offsets using only local peers.

The default CLI is strict. Daily also publishes observations of known gaps
while their product fixes are pending, separately from mandatory contracts.
"""

import argparse
import asyncio
import json
from pathlib import Path
import random
import sys

from langbot.pkg.platform.adapters.line.message_converter import LineMessageConverter
from tests.daily.semantic.im_peers import (
    chain,
    line_mentions,
    kook_posts,
    lark_payloads,
    matrix_payloads,
    slack_posts,
    units,
    wecom_bot_posts,
)


def json_size(body):
    # A compact UTF-8 payload is a lower bound. Full envelopes can be larger.
    return len(json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


async def inspect(seed):
    rng = random.Random(seed)
    results = {}

    def record(name, ok, detail):
        # Trial zero is a fixed reproducer for each known gap. Once it passes,
        # related failures in the random trials must fail Daily too.
        row = results.setdefault(name, dict(checked=0, violations=0, known_case_failed=not ok))
        row['checked'] += 1
        if not ok:
            row['violations'] += 1
            row.setdefault('first', detail)

    def sizes(name, parts, limit, measure):
        assert parts and all(parts)
        lengths = list(map(measure, parts))
        record(name, max(lengths) <= limit, {'limit': limit, 'measured': lengths})

    # Each trial includes a short control or a boundary case. No platform
    # accepts arbitrary text on the basis of another platform's counting rule.
    for i in range(40):
        mark = rng.choice(['😀', '𠀋', '🚚', '中', 'a', 'e\u0301', '👩‍💻'])
        delta = rng.randint(-8, 8)
        line = mark * rng.randint(1, 10) if i > 1 else ''
        line += 'x' * (5000 + delta - units(line) - units(mark)) + mark
        if i == 0:
            line = '😀' * 3000
        if i == 1:
            line = 'a' * 4999 + '😀' + 'b'
        outgoing = await LineMessageConverter.yiri2target(chain(line))
        texts = [item.text for item in outgoing]
        assert ''.join(texts) == line
        sizes('LINE text / UTF-16', texts, 5000, units)

        prefix = '😀 ' if i == 0 else mark * rng.randint(1, 3) + ' '
        tail = '' if not i % 2 else ' ok'
        label = '@bot' if i % 3 == 0 else '@bot' + mark
        actual, expected = await line_mentions(prefix, label, tail)
        record(
            'LINE mention / UTF-16',
            actual == expected,
            {'prefix': prefix, 'label': label, 'suffix': tail, 'actual': actual, 'expected': expected},
        )

        # Use ASCII for unambiguous character counts.
        over = 1 if i == 0 else delta
        for name, post, limit in [('Slack text', slack_posts, 40000), ('KOOK channel guidance', kook_posts, 8000)]:
            body = 'k' * (limit + over)
            chunks = await post(body)
            assert ''.join(chunks) == body
            sizes(name, chunks, limit, len)

        # The AI bot sends Markdown by default, unlike the two text APIs.
        text = '界' * 6826 + 'x' * (2 + max(-2, over))
        bot_posts = await wecom_bot_posts(text)
        assert ''.join(bot_posts) == text
        sizes('WeCom AI Markdown / UTF-8', bot_posts, 20480, lambda s: len(s.encode()))

        offset = 1 if i == 0 else rng.randint(-200, 60)
        for mention, kind, limit in [(False, 'text', 150 * 1024), (True, 'post', 30 * 1024)]:
            # Include mixed-width and JSON-escaped input near each limit.
            piece = '中' if i == 0 else rng.choice([mark, '"', '\\'])
            body = piece * (limit // (json_size(piece) - 2) + offset)
            payloads = await lark_payloads(body, mention)
            assert payloads and all(t == kind for t, _ in payloads)
            if mention:
                entries = [item for _, p in payloads for row in p['zh_Hans']['content'] for item in row]
                assert [item['user_id'] for item in entries if item['tag'] == 'at'] == ['ou_parcel']
                assert ''.join(item.get('text', '') for item in entries) == body
            else:
                assert ''.join(p['text'] for _, p in payloads) == body
            sizes('Lark ' + kind + ' / UTF-8 JSON', [p for _, p in payloads], limit, json_size)

        # Matrix caps the signed event, so a content object larger than that
        # alone is conclusive. An object below it does not prove acceptance.
        body = '中' * (65536 // 3 + offset)
        payloads = await matrix_payloads(body)
        assert ''.join(p['body'] for p in payloads) == body
        sizes('Matrix content lower bound', payloads, 65536, json_size)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--seed', required=True, type=int)
    parser.add_argument('--output', type=Path)
    parser.add_argument(
        '--observe', action='store_true', help='Warn only while the pinned case for that check still fails'
    )
    args = parser.parse_args()
    results = asyncio.run(inspect(args.seed))
    if args.output:
        args.output.write_text(json.dumps({'seed': args.seed, 'results': results}, ensure_ascii=False, indent=2) + '\n')
    print(f'### IM protocol probes (seed {args.seed})\n')
    print('| Check | Violations | Cases | First observation |')
    print('| --- | ---: | ---: | --- |')
    for key, row in results.items():
        example = json.dumps(row['first'], ensure_ascii=False) if 'first' in row else '—'
        print(f'| {key} | {row["violations"]} | {row["checked"]} | {example} |')
    if args.observe:
        for name, row in results.items():
            if row['violations']:
                print(
                    f'::warning title=IM boundary probe::{name} differed from its reference in {row["violations"]}/{row["checked"]} samples (seed {args.seed}).',
                    file=sys.stderr,
                )
    if any(row['violations'] and not (args.observe and row['known_case_failed']) for row in results.values()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
