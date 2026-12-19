"""Plain provider input for a Host-scheduled turn. Each Runner ships independently."""

from langbot_plugin.api.entities.builtin.runner import RunnerContext


def _instruction(ctx: RunnerContext) -> str | None:
    """Use only the instruction from a verified scheduler event, never arbitrary event data."""
    event = getattr(ctx, "event", None)
    if getattr(event, "event_type", None) != "schedule.triggered":
        return None
    if not (
        event.source == ctx.trigger.source == "scheduler"
        and ctx.trigger.type == event.event_type
        and ctx.actor
        and ctx.actor.actor_type == "system"
        and ctx.actor.actor_id == "scheduler"
    ):
        return None
    schedule = event.data.get("schedule")
    run = schedule.get("run_uuid") if isinstance(schedule, dict) else None
    instruction = event.data.get("instruction")
    if (
        not isinstance(run, str)
        or not run.strip()
        or event.event_id != f"schedule:{run}"
        or event.data.get("instruction_author") not in ("member", "agent", "end_user")
        or not isinstance(instruction, str)
        or not instruction.strip()
    ):
        return None
    return instruction


def scheduled_input(ctx: RunnerContext) -> str | None:
    instruction = _instruction(ctx)
    if instruction is None:
        return None
    # Explicit text takes precedence. Core may append pinned MCP context to
    # the otherwise empty contents of a scheduled turn.
    if ctx.input.text:
        return ctx.input.text
    context = ctx.input.to_text()
    return f"{instruction}\n\n{context}" if context else instruction


def scheduled_session(ctx: RunnerContext) -> str | None:
    """Only scheduled conversations have a Host-frozen target in lieu of a launcher."""
    if _instruction(ctx) is None or ctx.delivery.surface != "scheduler":
        return None
    target = ctx.delivery.reply_target or {}
    kind, identifier = target.get("target_type"), target.get("target_id")
    if kind in ("group", "person") and isinstance(identifier, str) and identifier.strip():
        return f"{kind}_{identifier}"
    return None
