"""Run-scoped steering (follow-up input) turn loop for native CLI runners.

Steering lets a runner absorb follow-up user messages that arrive while a run is
still active. When the runner declares ``capabilities.steering: true`` in its
manifest, the Host queues those messages against the active run (keyed by
``run_id``) instead of starting a new run. The runner drains them at turn
boundaries via ``RunnerAPIProxy.steering_pull``.

``run_with_steering`` wraps a single-turn executor and re-invokes it once per
pulled follow-up input, reusing the runner's own session-resume mechanism so
each follow-up continues the same agent session. It forwards every per-turn
result except the intermediate ``run.completed`` events, emitting exactly one
terminal ``run.completed`` after all follow-ups are drained.

The helper is intentionally defensive: if the Host did not authorize steering
for this run (e.g. no conversation scope), or ``steering_pull`` fails, it falls
back to single-turn behavior and never breaks an otherwise-successful run.
"""

from __future__ import annotations

import collections
import typing

from langbot_plugin.api.entities.builtin.runner import (
    InteractionField,
    InteractionNotSupportedError,
    InteractionRequest,
    RunnerContext,
    RunnerResult,
)
from langbot_plugin.api.entities.builtin.runner.result import RunnerResultType
from langbot_plugin.api.proxies.runner import (
    PermissionDeniedError,
    RunnerAPIProxy,
)

# run_turn(prompt, resume_session_id) -> async generator of RunnerResult for one turn.
RunTurn = typing.Callable[[str, str], typing.AsyncGenerator[RunnerResult, None]]
GetRunApi = typing.Callable[[], RunnerAPIProxy]

# Upper bound on follow-up turns per run. Far above any realistic interactive
# session; the Host steering queue is itself capped (100 items), so this only
# guards against pathological loops.
DEFAULT_MAX_FOLLOWUPS = 256


def steering_enabled(ctx: RunnerContext) -> bool:
    """Return whether the Host authorized ``steering_pull`` for this run."""
    try:
        return bool(ctx.context.available_apis.steering_pull)
    except AttributeError:
        return False


def resume_checkpoint(ctx: RunnerContext, key: str) -> str | None:
    """Resolve the source attempt's session, never another conversation run's state."""
    recovery = ctx.runtime.metadata.get("recovery", {})
    if recovery.get("mode") != "resume":
        return None
    for event in reversed(recovery.get("events", [])):
        data = event.get("data", {})
        if (
            event.get("type") == "state.updated"
            and data.get("key") == key
            and data.get("scope") == "conversation"
        ):
            session_id = str(data.get("value") or "").strip()
            if session_id:
                return session_id
    raise ValueError("Source run has no committed native session checkpoint")


async def _pull_followup_prompts(
    api: RunnerAPIProxy, mode: str, attachment_notice: str
) -> list[tuple[str, str | None]]:
    capabilities = getattr(
        getattr(getattr(api, "ctx", None), "context", None), "available_apis", None
    )
    claim = getattr(capabilities, "steering_ack", False) is True
    # Lease only the next turn. A long vendor call must not consume the
    # remaining messages' lease before the runner is ready to send them.
    for _ in range(DEFAULT_MAX_FOLLOWUPS):
        result = (
            await api.steering_pull(mode=mode, limit=1, claim=True)
            if claim
            else await api.steering_pull(mode=mode)
        )
        prompts: list[tuple[str, str | None]] = []
        skipped_blank = False
        for item in result.items:
            try:
                text = item.input.to_text().strip()
            except Exception:
                continue
            attachments = getattr(item.input, "attachments", None)
            if attachment_notice and attachments:
                text = f"{text}\n\n{attachment_notice}".strip()
            if text:
                prompts.append((text, item.delivery_id if claim else None))
            elif (
                claim
                and item.delivery_id
                and not attachments
                and all(
                    part.type == "text" and not (part.text or "").strip()
                    for part in item.input.contents
                )
            ):
                # An old blank lease must not block the next real message.
                ack = await api.steering_ack([item.delivery_id])
                skipped_blank = item.delivery_id in ack.acknowledged
        if prompts or not skipped_blank:
            return prompts
    return []


async def run_with_steering(
    ctx: RunnerContext,
    get_run_api: GetRunApi,
    run_turn: RunTurn,
    *,
    initial_prompt: str,
    initial_resume_session_id: str,
    session_state_key: str,
    attachment_notice: str = "",
    steering_mode: str = "all",
    max_followups: int = DEFAULT_MAX_FOLLOWUPS,
) -> typing.AsyncGenerator[RunnerResult, None]:
    """Drive ``run_turn`` once per turn, injecting steering follow-ups between turns.

    Args:
        ctx: The current run context.
        get_run_api: Lazily returns the run-scoped API proxy. Only called when
            steering is authorized, so runners that disable Host assets in tests
            are unaffected.
        run_turn: Executes one agent turn for ``(prompt, resume_session_id)`` and
            yields its ``RunnerResult`` stream, terminated by ``run.completed``
            or ``run.failed``.
        initial_prompt: Prompt text for the first turn.
        initial_resume_session_id: Session id to resume for the first turn (may be
            empty to start a fresh session).
        session_state_key: ``state.updated`` key under which the executor reports
            the session id; captured so follow-up turns resume the same session.
        attachment_notice: Optional warning for follow-ups with inaccessible files.
        steering_mode: Pull mode for legacy Hosts. Leased pulls are limited
            to one follow-up at a time.
        max_followups: Safety cap on the number of follow-up turns.
    """
    checkpoint = resume_checkpoint(ctx, session_state_key)
    if checkpoint is not None:
        initial_resume_session_id = checkpoint
        initial_prompt = (
            "Continue the interrupted task in this session. Keep completed actions and their results; "
            "do not repeat them. Original request:\n" + initial_prompt
        )
        question = ctx.runtime.metadata["recovery"].get("interrupted_question")
        if question:
            # Resume only a free-text question. The new run owns a fresh request and deadline.
            request = InteractionRequest(
                title=question["title"],
                fields=[
                    InteractionField(
                        id="answer", label=question["label"], type="text", required=True
                    )
                ],
            )
            try:
                reply = await ctx.request_interaction(
                    request, responders="actor", on_unsupported="degrade"
                )
            except InteractionNotSupportedError as exc:
                yield RunnerResult.run_failed(
                    ctx.run_id, error=str(exc), code="resume.question_unsupported"
                )
                return
            if reply.status == "cancelled":
                yield RunnerResult.run_cancelled(
                    ctx.run_id, reason="Question cancelled", cleanup_confirmed=True
                )
                return
            submission = reply.submission
            answer = submission.values.get("answer") if submission else None
            if (
                reply.status != "submitted"
                or submission is None
                or submission.interaction_id != request.interaction_id
                or not isinstance(answer, str)
                or not answer.strip()
            ):
                yield RunnerResult.run_failed(
                    ctx.run_id,
                    error="No answer to the resumed question",
                    code="resume.question_unanswered",
                )
                return
            initial_prompt += (
                f"\n\nPrevious question: {question['label']}\nUser answer: {answer}"
            )

    enabled = steering_enabled(ctx)
    pending: collections.deque[tuple[str, str | None]] = collections.deque()
    delivery_id = None
    prompt = initial_prompt
    resume_session_id = initial_resume_session_id
    followups = 0

    while True:
        terminal: RunnerResult | None = None
        async for result in run_turn(prompt, resume_session_id):
            result_type = (
                result.type.value
                if isinstance(result.type, RunnerResultType)
                else str(result.type)
            )
            if result_type == RunnerResultType.STATE_UPDATED.value:
                if result.data.get("key") == session_state_key:
                    new_session_id = str(result.data.get("value") or "").strip()
                    if new_session_id:
                        resume_session_id = new_session_id
                yield result
                continue
            if result_type in (
                RunnerResultType.RUN_FAILED.value,
                RunnerResultType.RUN_CANCELLED.value,
                RunnerResultType.ACTION_REQUESTED.value,
            ):
                yield result
                return
            if result_type == RunnerResultType.RUN_COMPLETED.value:
                # Hold back: only the final turn's completion terminates the run.
                terminal = result
                continue
            yield result

        if delivery_id:
            # A failed, interrupted or incomplete turn leaves its lease with
            # the Host. Never acknowledge another buffered turn in advance.
            if terminal is None:
                yield RunnerResult.run_failed(
                    ctx.run_id,
                    error="Follow-up ended without completion",
                    code="steering.incomplete",
                )
                return
            ack = await get_run_api().steering_ack([delivery_id])
            if delivery_id not in ack.acknowledged:
                yield RunnerResult.run_failed(
                    ctx.run_id,
                    error="Host did not acknowledge follow-up",
                    code="steering.ack_failed",
                )
                return

        if followups >= max_followups:
            break
        # The turn completed successfully. Drain any pending follow-ups; only
        # pull more from the Host once the local buffer is empty.
        if not pending:
            if not enabled:
                break
            try:
                pending.extend(
                    await _pull_followup_prompts(
                        get_run_api(), steering_mode, attachment_notice
                    )
                )
            except PermissionDeniedError:
                enabled = False
            except Exception:
                # Steering is best-effort and must never break a good run.
                enabled = False
        if not pending:
            break
        prompt, delivery_id = pending.popleft()
        followups += 1

    if terminal is not None:
        yield terminal
    else:
        yield RunnerResult.run_completed(ctx.run_id, finish_reason="stop")
