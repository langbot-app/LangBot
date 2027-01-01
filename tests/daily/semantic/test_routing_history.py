"""Exercise the Chat cutover seen by two bots and a second Workspace."""

import asyncio
from dataclasses import dataclass
from unittest.mock import patch

from hypothesis import event, settings, strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
import pytest

from langbot.pkg.api.application.contracts import ApplicationAPIException
from tests.daily.semantic import semantic_examples
from tests.daily.semantic.guidance import Step, guided
from tests.daily.semantic.test_routing_equivalence import _deliver
from tests.daily.semantic.test_workspace_chats import _change, _chats

pytestmark = pytest.mark.daily_semantic
BOTS = ('shop-0', 'shop-1')


@dataclass(frozen=True)
class Cutover:
    candidate: bool = False
    moved: frozenset[int] = frozenset()
    previous: str = 'start'

    def enabled(self, size):
        if self.previous != 'reload':
            yield Step('reload')
        yield Step('blocked retirement' if len(self.moved) < size else 'retire')
        if not self.candidate:
            yield Step('copy')
            return
        if not self.moved:
            yield Step('retire during bind')
        for slot in range(size):
            yield Step('return' if slot in self.moved else 'move', slot)
            if slot in self.moved:
                yield Step('stale bind', slot)

    def advance(self, step):
        action, slot = step
        if action in ('retire', 'retire during bind'):
            return Cutover(previous=action)
        moved = self.moved ^ {slot} if action in ('move', 'return') else self.moved
        return Cutover(self.candidate or action == 'copy', moved, action)


class Routing(RuleBasedStateMachine):
    def __init__(self, record=event):
        super().__init__()
        self.record = record
        self.state = Cutover()
        self.source = 'chat-shop'
        self.candidate = None
        self.retired = set()
        self.labels = {self.source: 'shop'}
        self.previous = {}
        self.loop = asyncio.Runner()
        self.session = _chats(bot_count=len(BOTS))
        try:
            self.ap, self.contexts = self.loop.run(self.session.__aenter__())
        except BaseException:
            self.loop.close()
            raise
        self.ctx = self.contexts['shop']

    def teardown(self):
        try:
            self.loop.run(self.session.__aexit__(None, None, None))
        finally:
            self.loop.close()

    @rule(data=st.data())
    def transition(self, data):
        step = data.draw(st.sampled_from(tuple(self.state.enabled(len(BOTS)))))
        self.apply(step)

    def apply(self, step):
        assert step in self.state.enabled(len(BOTS))
        self.loop.run(self._apply(step))
        self.record(f'{self.state.previous} -> {step.action}')
        self.state = self.state.advance(step)

    async def _apply(self, step):
        action, slot = step
        bots = self.ap.bot_service
        chats = self.ap.pipeline_service
        if action == 'reload':
            await self.ap.pipeline_mgr.load_pipelines_from_db()
        elif action == 'copy':
            self.candidate = await chats.copy_pipeline(self.ctx, self.source)
            label = f'copy{len(self.labels)}'
            await _change(self.ap, self.ctx, self.candidate, ([label], [label], True), '0')
            self.labels[self.candidate] = label
        elif action == 'blocked retirement':
            with pytest.raises(ApplicationAPIException) as error:
                await chats.delete_pipeline(self.ctx, self.source)
            assert error.value.error.code == 'resource_in_use'
            assert error.value.error.details['bots'] == [
                f'Bot {i}' for i in range(len(BOTS)) if i not in self.state.moved
            ]
        elif action == 'retire':
            await chats.delete_pipeline(self.ctx, self.source)
            self.retired.add(self.source)
            self.source, self.candidate = self.candidate, None
        elif action == 'retire during bind':
            # Retire an unbound candidate after route validation but before publication.
            validate = bots._normalize_event_bindings

            async def retire(*args, **kwargs):
                routes = await validate(*args, **kwargs)
                await chats.delete_pipeline(self.ctx, self.candidate)
                return routes

            with (
                patch.object(bots, '_normalize_event_bindings', retire),
                pytest.raises(ValueError, match='Pipeline not found'),
            ):
                await self._bind(0, self.candidate)
            self.retired.add(self.candidate)
            self.candidate = None
        elif action == 'stale bind':
            with pytest.raises(ApplicationAPIException) as error:
                await bots.bind_event_route(self.ctx, BOTS[slot], self.previous[slot], 'pipeline', self.source)
            assert error.value.error.code == 'binding_conflict'
        else:
            await self._bind(slot, self.source if action == 'return' else self.candidate)

    async def _bind(self, slot, target):
        service = self.ap.bot_service
        saved = await service.get_bot(self.ctx, BOTS[slot])
        (self.previous[slot],) = saved['event_bindings']
        result = await service.bind_event_route(self.ctx, BOTS[slot], self.previous[slot], 'pipeline', target)
        assert result['changed']

    @invariant()
    def published_routes_are_deliverable(self):
        self.loop.run(self._check())

    async def _check(self):
        expected = {self.source}
        if self.state.candidate:
            expected.add(self.candidate)
        saved = await self.ap.pipeline_service.get_pipelines(self.ctx)
        assert {p['uuid'] for p in saved} == expected
        for key in self.retired:
            assert await self.ap.pipeline_mgr.get_pipeline_by_uuid(self.ctx, key) is None
        for i, bot_id in enumerate(BOTS):
            target = self.candidate if i in self.state.moved else self.source
            label = self.labels[target]
            assert await _deliver(self.ap, self.ctx, bot_id, 'hello') == (
                target,
                'messages',
                [f'local/{label}'],
                [label],
                True,
            )
        assert await _deliver(self.ap, self.contexts['office'], 'office-0', 'hello') == (
            'chat-office',
            'messages',
            ['local/office'],
            ['office'],
            True,
        )


def replay(path):
    observed = []
    machine = Routing(observed.append)
    try:
        machine.published_routes_are_deliverable()
        for step in path:
            machine.apply(step)
            machine.published_routes_are_deliverable()
    finally:
        machine.teardown()
    return observed


@pytest.mark.contract('semantic_routing_history')
@guided(
    'routing',
    initial=Cutover(),
    replay=replay,
    regression=(Step('copy'), Step('move', 0), Step('return', 0), Step('retire during bind'), Step('reload')),
    size=len(BOTS),
)
class TestRoutingHistory(Routing.TestCase):
    settings = settings(semantic_examples, stateful_step_count=8)
