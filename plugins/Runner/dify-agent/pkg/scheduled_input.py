"""Plain provider inputs for independently distributed Runner packages."""

from langbot_plugin.api.entities.builtin.runner import RunnerContext


def _scheduled_task(ctx: RunnerContext) -> tuple[str, str] | None:
    event = getattr(ctx, "event", None)
    if getattr(event, "event_type", None) != "schedule.triggered":
        return None
    # SDK 0.7.37+ honors the Host's projection, including an explicit rejection.
    project = getattr(ctx, "get_scheduled_task", None)
    if project is not None:
        task = project()
        return (task.instruction, task.task_mode) if task is not None else None

    # Older SDKs expose the envelope only. Keep this check in sync with ScheduledTurn.
    if not (
        event.source == ctx.trigger.source == "scheduler"
        and ctx.trigger.type == event.event_type
        and getattr(ctx, "session_control", None) is None
        and ctx.actor
        and ctx.actor.actor_type == "system"
        and ctx.actor.actor_id == "scheduler"
    ):
        return None
    data = event.data
    schedule = data.get("schedule")
    run = schedule.get("run_uuid") if isinstance(schedule, dict) else None
    instruction = data.get("instruction")
    author = data.get("instruction_author")
    mode = data.get("task_mode", "conversation")
    if (
        not isinstance(run, str)
        or not run.strip()
        or event.event_id != f"schedule:{run}"
        or author not in ("member", "agent", "end_user")
        or mode not in ("conversation", "isolated", "internal")
        or (mode == "internal" and author != "agent")
        or not isinstance(instruction, str)
        or not instruction.strip()
    ):
        return None
    return instruction, mode


def scheduled_input(ctx: RunnerContext) -> str | None:
    task = _scheduled_task(ctx)
    if task is None:
        return None
    # Provider workflows consume the literal instruction, not a rendered chat prompt.
    # Keep explicit text and append any pinned MCP context exactly once.
    if ctx.input.text:
        return ctx.input.text
    instruction, _ = task
    context = ctx.input.to_text()
    return f"{instruction}\n\n{context}" if context else instruction


def scheduled_session(ctx: RunnerContext) -> str | None:
    """Only scheduled conversations have a Host-frozen target in lieu of a launcher."""
    task = _scheduled_task(ctx)
    if task is None or task[1] != "conversation" or ctx.delivery.surface != "scheduler":
        return None
    target = ctx.delivery.reply_target or {}
    kind, identifier = target.get("target_type"), target.get("target_id")
    if kind in ("group", "person") and isinstance(identifier, str) and identifier.strip():
        return f"{kind}_{identifier}"
    return None
