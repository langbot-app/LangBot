"""Fast deterministic Box interleavings without a server or daemon."""

import asyncio
from contextlib import redirect_stdout
import importlib.util
import io
import json
import unittest
from unittest.mock import patch

from tools.base.deterministic_clock import VirtualClock
from tools.base.deterministic_scheduler import CheckpointScheduler

_HAS_BOX_DST_DEPS = all(importlib.util.find_spec(pkg) is not None for pkg in ('pytest', 'pydantic', 'aiohttp'))
if _HAS_BOX_DST_DEPS:
    from tools.capabilities.box.lifecycle_driver import LifecycleDriver
    from tools.cases.box.lifecycle_scenarios import SCENARIOS, simulate
    from tools.runners import box_dst


class BoxDstTests(unittest.TestCase):
    def test_clock(self):
        clock = VirtualClock()
        self.assertEqual(clock.advance(5), 5)
        self.assertEqual(clock.monotonic(), 5)
        with self.assertRaises(ValueError):
            clock.advance(-1)

    def run_cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            status = box_dst.main([*args, '--json'])
        return status, json.loads(output.getvalue())

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    def test_cli(self):
        status, report = self.run_cli('--seeds', '3', '--steps', str(len(SCENARIOS)))
        self.assertEqual(status, 0, report)
        self.assertIs(report['ok'], True)

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    def test_cli_invariant_failure(self):
        with patch.object(LifecycleDriver, 'check', side_effect=AssertionError('slot mismatch')):
            status, result = self.run_cli('--seed', '19', '--scenario', 'create')
        self.assertEqual(status, 1)
        self.assertEqual(result['seed'], 19)
        self.assertEqual(result['step'], 1)
        self.assertEqual(result['trace'][0], '[create]')
        self.assertIn('slot mismatch', result['error'])
        self.assertIn('--steps 1 --scenario create', result['replay'])

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    def test_delayed_retirement_reply(self):
        status, report = self.run_cli('--seed', '0', '--steps', '1', '--scenario', 'same-binding')
        self.assertEqual(status, 0, report)
        self.assertIs(report['ok'], True)


class BoxDstAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler(self):
        async def race(seed, script=()):
            controller = CheckpointScheduler(seed, script)
            order = []

            async def actor(name):
                await controller.checkpoint(name)
                order.append(name)

            await asyncio.gather(*(actor(name) for name in 'abcd'))
            controller.assert_drained()
            self.assertEqual(order, controller.trace)
            return order

        self.assertEqual(await race(0, 'dcba'), list('dcba'))
        first = await race(7)
        self.assertEqual(first, await race(7))
        self.assertNotEqual(first, await race(43))

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    async def test_p1(self):
        for seed, scenario in enumerate(SCENARIOS):
            with self.subTest(seed=seed, scenario=scenario):
                trace = await simulate(seed, 1, scenario=scenario)
                self.assertEqual(trace[0], f'[{scenario}]')
                self.assertGreater(len(trace), 1)

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    async def test_seed_replay(self):
        trace = await simulate(23, 18)
        self.assertIn('[same-binding]', trace)
        self.assertIn('retired.reply', trace)
        self.assertEqual(trace, await simulate(23, 18))

    @unittest.skipUnless(_HAS_BOX_DST_DEPS, 'Box DST runtime dependencies are unavailable')
    async def test_scripted_interleavings(self):
        cases = [
            ('cancel', ['start_session']),
            ('failed-live', ['start_session', 'probe_failed_start']),
            ('upload-delete-reap', ['start_session', 'stop_session', 'start_session', 'upload.finalize']),
            ('finish-acquire', ['start_session', 'acquire.reply', 'pause_managed_session']),
            ('reconnect-verify', ['backoff', '_verify_cloud_runtime']),
            (
                'sibling-timeout',
                [
                    '_sync_runtime_max_sessions',
                    'start_session',
                    '_sync_runtime_max_sessions',
                    '_sync_runtime_max_sessions',
                    'exec',
                    'stop_session',
                    'sibling.1',
                    'sibling.0',
                ],
            ),
        ]
        for scenario, prefix in cases:
            with self.subTest(scenario=scenario):
                trace = await simulate(17, 1, scenario=scenario, script=prefix)
                self.assertEqual(trace[1 : 1 + len(prefix)], prefix)
