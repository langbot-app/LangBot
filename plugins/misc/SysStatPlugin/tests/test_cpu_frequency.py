"""SysStat: a host that reports no CPU frequency still gets its status."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import components.commands.sysstat as sysstat  # noqa: E402


class CpuFrequencyTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self):
        command = sysstat.SysStat()
        return [
            item
            async for item in command.registered_subcommands[""].subcommand(
                command, SimpleNamespace()
            )
        ]

    async def test_status_without_a_cpu_frequency(self) -> None:
        # psutil answers None on many ARM hosts and virtual machines.
        with mock.patch.object(sysstat.psutil, "cpu_freq", return_value=None):
            results = await self._run()

        self.assertEqual(len(results), 1)
        self.assertIsNone(results[0].error)
        self.assertIn("CPU当前频率: 未知", results[0].text)
        self.assertIn("总内存", results[0].text)
        self.assertIn("磁盘使用率", results[0].text)

    async def test_status_on_a_platform_without_the_function(self) -> None:
        # psutil defines cpu_freq only where the platform supports it.
        with mock.patch.object(sysstat, "psutil", mock.Mock(wraps=sysstat.psutil)) as psutil:
            del psutil.cpu_freq
            results = await self._run()

        self.assertIn("CPU当前频率: 未知", results[0].text)

    async def test_status_with_a_cpu_frequency(self) -> None:
        frequency = SimpleNamespace(current=2100.0)
        with mock.patch.object(sysstat.psutil, "cpu_freq", return_value=frequency):
            results = await self._run()

        self.assertIn("CPU当前频率: 2100.00MHz", results[0].text)


if __name__ == "__main__":
    unittest.main()
