from __future__ import annotations

import asyncio
import datetime as _dt
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .service import BoxService

_UTC = _dt.timezone.utc


class BoxUsageReporterCoordinator:
    def __init__(self, box: BoxService):
        self._box = box

    async def flush_cloud_sandbox_usage(self) -> int:
        box = self._box
        return await box._billing.flush() if box._available else 0

    async def usage_report_loop(self) -> None:
        from . import service as _service_mod

        box = self._box
        while not box._closing:
            try:
                await _service_mod.asyncio.sleep(30)
                if box._closing:
                    break
                acked = await box.flush_cloud_sandbox_usage()
                box._usage_stats['flushes'] += 1
                box._usage_stats['last_error'] = None
                if acked:
                    box._usage_stats['acked_total'] += acked
                    box._usage_stats['last_acked_at'] = _dt.datetime.now(_UTC).isoformat()
            except asyncio.CancelledError:
                break
            except Exception as err:
                box._usage_stats['failures'] += 1
                box._usage_stats['last_error'] = type(err).__name__
                box.ap.logger.warning(f'Cloud sandbox usage report failed ({type(err).__name__})')
