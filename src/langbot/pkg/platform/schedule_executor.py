"""Scheduled executor for direct bot messages."""

from __future__ import annotations

from typing import Any

from ..schedule.schemas import BotMessageActionSpec
from ..schedule.spi import ErrorBucket, ScheduledExecutionContext, ScheduledExecutionResult
from .schedule_delivery import ScheduleDeliveryError, ScheduleDeliveryService


class BotMessageScheduledExecutor:
    def __init__(self, ap: Any | None = None, *, delivery_service: ScheduleDeliveryService | None = None):
        self.ap = ap
        self.delivery = delivery_service or ScheduleDeliveryService(ap)

    async def execute(self, context: ScheduledExecutionContext) -> ScheduledExecutionResult:
        try:
            spec = BotMessageActionSpec.model_validate(context.action_spec)
            message_id = await self.delivery.deliver(
                context.workspace_uuid,
                spec.bot_uuid,
                spec.target.target_type,
                spec.target.target_id,
                spec.message_chain,
                run_id=context.run_uuid,
            )
        except ScheduleDeliveryError as exc:
            return ScheduledExecutionResult.failure(exc.bucket, reason=str(exc))
        except (ValueError, TypeError) as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.PERMANENT_INVALID, reason='invalid_action_spec', error_message=str(exc)
            )
        except Exception as exc:
            return ScheduledExecutionResult.failure(
                ErrorBucket.DELIVERY_UNKNOWN, reason='delivery_failed', error_message=str(exc)
            )
        return ScheduledExecutionResult.success(monitoring_message_id=message_id)


__all__ = ['BotMessageScheduledExecutor']
