"""Generate reproducible, bounded WebUI operations on a disposable Core."""

from random import Random


def plan(seed: int) -> dict[str, list[list]]:
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError('Expected a nonnegative 63-bit browser seed')
    rng = Random(seed)

    def interleave(left, right):
        # Shuffle between tabs without violating either tab's action preconditions.
        streams = [list(left), list(right)]
        operations = []
        while any(streams):
            tab = rng.choice([i for i, stream in enumerate(streams) if stream])
            operations.append([tab, streams[tab].pop(0)])
        return operations

    def edits():
        return [
            action
            for final in rng.sample(['save', 'reload'], 2)
            for action in ['draft', *rng.sample(['rename', 'cancel'], 2), final]
        ]

    def messages():
        # A reset always has something to clear, and every tab continues afterward.
        return ['send', *rng.sample(['reload', 'send'], 2), 'reset', 'send', 'reload']

    # Targets are indices in the live list. Index zero is the immutable source.
    copies = []
    size = 1
    for _ in range(3):
        copies.append([rng.randrange(size), 'copy'])
        size += 1
        copies.append([rng.randrange(1, size), rng.choice(['cancel-copy', 'cancel-delete'])])
    copies.append([0, 'restart'])
    for _ in range(2):
        copies.append([rng.randrange(1, size), 'delete'])
        size -= 1
    return {'edits': interleave(edits(), edits()), 'messages': interleave(messages(), messages()), 'copies': copies}


def expected_steps(operations):
    return [
        f'{case}-{step}:{index}:{operation}'
        for case, actions in operations.items()
        for step, (index, operation) in enumerate(actions)
    ]
