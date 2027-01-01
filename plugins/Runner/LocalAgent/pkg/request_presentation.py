"""Model-facing presentation, separate from the run's capability grants."""

from __future__ import annotations

from dataclasses import replace

from langbot_plugin.api.entities.builtin.provider.message import Message

from pkg.context_pipeline import ContextCompactor, ContextFrame, ContextTokenCounterRequiredError
from pkg.messages import build_rag_context_message, build_skills_system_message, normalize_provider_message_roles
from pkg.rag import format_rag_chunks, prune_redundant_memory_records
from pkg.workspace_tools import PROGRESSIVE_GUIDANCE, format_domains_overview

_DISCOVERY_OVERHEAD_DIVISOR = 8
# For a single operation, progressive disclosure forces search + describe + call
# and still loads that exact schema into history when used; only defer it when
# exposing it directly would consume an excessive share (>40%) of input headroom.
_SINGLE_OP_HEADROOM_NUMERATOR = 2
_SINGLE_OP_HEADROOM_DENOMINATOR = 5


def _guidance(frame, note):
    if not note:
        return frame
    return replace(
        frame, prompt=normalize_provider_message_roles([*frame.prompt, Message(role="system", content=note)])
    )


async def _largest_prefix(length, materialize, count, ceiling):
    """Prefer complete higher-ranked units. Always return a tested fitting prefix and its count."""
    full = materialize(length)
    if not length or await count(full.to_messages()) <= ceiling:
        return full, length
    lo, hi = 0, length - 1
    best, best_count = materialize(0), 0
    while lo < hi:
        mid = (lo + hi + 1) // 2
        attempt = materialize(mid)
        if await count(attempt.to_messages()) <= ceiling:
            best, best_count, lo = attempt, mid, mid
        else:
            hi = mid - 1
    return best, best_count


class CandidateToolPresentation:
    """Bind one stable presentation per candidate, before any tool can execute."""

    # Internal policy: a share of *remaining* space, never a user-configured token quota.
    injection_percent = 25

    def __init__(
        self, ctx, tools, presentations, contexts, base_grants, executor, request_options, *, load_chunks=None
    ):
        self.ctx = ctx
        self.tools = tools
        self.presentations = presentations
        self.contexts = contexts
        self.base_grants = base_grants
        self.executor = executor
        self.selected = {}
        self.inject_sources = {}
        self._pinned_system = {}
        self._retained_rag = {}
        self.request_options = request_options
        self._load_chunks = load_chunks
        self._loaded_chunks = None

    async def __call__(self, compactor: ContextCompactor, frame: ContextFrame) -> ContextFrame:
        counter = compactor.token_counter
        mid = counter.model_id
        hints = self.contexts.get(mid, {})
        choices = self.presentations if compactor.budget.enabled else self.presentations[:1]
        if mid in self.selected:
            choices = [self.selected[mid]]
        # Budget optional retrieval separately: it should not trigger a switch away
        # from a usable direct route. Both candidates pay for actual schema + mandatory guidance.
        base = replace(frame, rag=[], rag_chunks=[])
        projections = []
        for manager in choices:
            funcs = self.tools + manager.tools
            if hints.get("supports_tools") is False:
                funcs = [t for t in funcs if t.name in hints.get("tool_names", ())]
            visible = {t.name for t in funcs}
            complete = manager.covers_operations(visible)
            progressive = manager.mode == "progressive" and complete
            if len(choices) > 1 and manager.mode == "progressive" and not progressive:
                continue
            shown = _guidance(base, PROGRESSIVE_GUIDANCE if progressive else None)
            projections.append((manager, funcs, shown, progressive, complete))
        # A cheap schema is not a saving if it loses an authorized route. If
        # neither projection is complete, keep the existing restricted direct view.
        eligible = [p for p in projections if p[-1]] or projections
        candidates = []
        for manager, funcs, shown, progressive, _ in eligible:
            counter.bind_tools(funcs)
            cost = await counter.count(shown.to_messages()) if len(eligible) > 1 else 0
            candidates.append((manager, funcs, shown, progressive, cost))
        if len(candidates) == 2 and counter.using_estimate:
            for i, (manager, funcs, shown, progressive, _) in enumerate(candidates):
                counter.bind_tools(funcs)
                cost = await counter.count(shown.to_messages())
                candidates[i] = manager, funcs, shown, progressive, cost
        if len(candidates) == 2:
            direct, deferred = sorted(candidates, key=lambda c: c[0].mode != "direct")
            headroom = max(0, compactor.budget.input_tokens - deferred[-1])
            if len(direct[0].operations) <= 1:
                allowed_overhead = headroom * _SINGLE_OP_HEADROOM_NUMERATOR // _SINGLE_OP_HEADROOM_DENOMINATOR
            else:
                allowed_overhead = headroom // _DISCOVERY_OVERHEAD_DIVISOR
            chosen = direct if direct[-1] <= deferred[-1] + allowed_overhead else deferred
        else:
            chosen = candidates[0]
        manager, funcs, shown, progressive, _ = chosen
        self.selected[mid] = manager
        counter.bind_tools(funcs)
        self.executor.workspace_manager = manager
        self.executor.allowed_tools = (self.base_grants | manager._tool_names) & {tool.name for tool in funcs}
        self.inject_sources[mid] = (frame.rag_chunks, manager.domains if progressive else [])
        return shown

    async def render_request(self, compactor, messages, protected_batches, *, suppress_optional: bool = False):
        """Late-bind optional units on *every* turn; never write them to AgentLoop.messages."""
        counter = compactor.token_counter
        mid = counter.model_id
        chunks, domains = self.inject_sources[mid]
        skills = getattr(self.ctx.resources, "skills", []) or []
        negotiated = self.contexts.get(mid, {}).get("request_budget_supported") is True and compactor.budget.enabled
        frame = None
        if not suppress_optional and self.injection_percent and self._load_chunks is not None:
            if self._loaded_chunks is None:
                frame = ContextFrame.from_turn(messages, protected_tool_batches=protected_batches)
                # The prepared turn already went through compaction. A fresh
                # retrieval may use free space, but cannot evict existing turns
                # or summary records. Only previously admitted RAG (already
                # cached below) can reclaim generated checkpoint headroom.
                can_fetch = True
                if compactor.budget.enabled:
                    ceiling = compactor.budget.input_tokens
                    base_cost = await counter.count(frame.to_messages())
                    if base_cost >= ceiling:
                        can_fetch = False
                    else:
                        fixed = replace(frame, summaries=[], history=[])
                        room = ceiling - await counter.count(fixed.to_messages())
                        can_fetch = room * self.injection_percent // 100 > 0
                if can_fetch:
                    self._loaded_chunks = await self._load_chunks()
            chunks = self._loaded_chunks or []
        if suppress_optional or not (chunks or domains or skills):
            if negotiated:
                self._finish(compactor, await counter.count(messages), 0, suppress_optional=suppress_optional)
            return messages
        frame = frame or ContextFrame.from_turn(messages, protected_tool_batches=protected_batches)
        shown, spent = await self._inject(frame, chunks, domains, compactor)
        result = shown.to_messages()
        if negotiated:
            self._finish(compactor, await counter.count(result), spent)
        return result

    async def _inject(self, frame, chunks, domains, compactor):
        # Stable priority: retrieved task evidence, skill index, optional domain descriptions.
        skills = getattr(self.ctx.resources, "skills", []) or []
        count = compactor.token_counter.count
        mid = compactor.token_counter.model_id
        if self.injection_percent == 0:
            return frame, 0
        if not compactor.budget.enabled:
            ceiling = None
        else:
            base_cost = await count(frame.to_messages())
            room = compactor.budget.input_tokens - base_cost
            if room <= 0 and not (chunks and frame.history):
                return frame, 0
            ceiling = base_cost + room * self.injection_percent // 100

        def rag(limit):
            kept = chunks[:limit]
            msg = build_rag_context_message(format_rag_chunks(kept))
            return replace(frame, rag=[msg] if msg else [], rag_chunks=kept)

        if chunks:
            if ceiling is None:
                frame = rag(len(chunks))
            else:
                # Honor the share of space left after truly fixed input, including
                # this turn's tools and receipts. Older history is reclaimable;
                # even so, never admit a request beyond the hard input ceiling.
                fixed = replace(frame, summaries=[], history=[])
                headroom = max(0, compactor.budget.input_tokens - await count(fixed.to_messages()))
                grant = headroom * self.injection_percent // 100
                admitted, n = await _largest_prefix(
                    len(chunks), rag, count, min(compactor.budget.input_tokens, base_cost + grant)
                )
                previous = self._retained_rag.get(mid, 0)
                if previous > n:
                    # Only previously admitted complete chunks get hysteresis.
                    # Try a smaller history summary before throwing away task
                    # evidence the model may already have decided to use.
                    pinned = rag(previous)
                    cost = await count(pinned.to_messages())
                    if cost - base_cost <= max(grant, headroom // 2):
                        if cost > compactor.budget.input_tokens:
                            pinned = await compactor.fit_replayed_summaries(pinned)
                        if await count(pinned.to_messages()) <= compactor.budget.input_tokens:
                            admitted, n = pinned, previous
                if admitted.history is not frame.history:
                    # Charge the actual injection, not its *net* cost after
                    # reclaiming history. The Host shares this same allowance.
                    base_cost = await count(replace(frame, history=admitted.history).to_messages())
                    room = compactor.budget.input_tokens - base_cost
                    ceiling = base_cost + room * self.injection_percent // 100
                frame = admitted
                self._retained_rag[mid] = n
            # Do not discard prompt memory on the strength of a chunk that was never admitted.
            frame = replace(frame, prompt=prune_redundant_memory_records(frame.prompt, frame.rag_chunks))

        def apply_system(base_frame, skill_limit, domain_limit):
            updated = base_frame
            if skills and skill_limit:
                note = build_skills_system_message(self.ctx, limit=skill_limit)
                updated = _guidance(updated, note.content if note else None)
            if domains and domain_limit:
                updated = _guidance(
                    updated,
                    format_domains_overview(domains[:domain_limit], max_chars=None if ceiling is not None else 1500),
                )
            return updated

        if skills or domains:
            if ceiling is None:
                frame = apply_system(frame, len(skills), len(domains))
            else:
                # Pin system-level optional sections (skills & domain overview) across tool turns
                # to preserve prefix KV cache stability unless remaining headroom is genuinely tight.
                # The 50% headroom floor below is intentional hysteresis so small tool outputs do
                # not churn the system prompt when injection_percent is below 50%, while still
                # respecting the admission ceiling if it is larger.
                pinned = self._pinned_system.get(mid)
                reused = False
                if pinned is not None:
                    pinned_skills = min(pinned[0], len(skills))
                    pinned_domains = min(pinned[1], len(domains))
                    candidate = apply_system(frame, pinned_skills, pinned_domains)
                    candidate_cost = await count(candidate.to_messages())
                    hysteresis_ceiling = max(ceiling, base_cost + room // 2)
                    if candidate_cost <= compactor.budget.input_tokens and candidate_cost <= hysteresis_ceiling:
                        frame = candidate
                        reused = True
                if not reused:
                    kept_skills = 0
                    kept_domains = 0
                    if skills:

                        def skill(limit):
                            note = build_skills_system_message(self.ctx, limit=limit)
                            return _guidance(frame, note.content if note else None)

                        frame, kept_skills = await _largest_prefix(len(skills), skill, count, ceiling)
                    if domains:

                        def overview(limit):
                            return _guidance(frame, format_domains_overview(domains[:limit], max_chars=None))

                        frame, kept_domains = await _largest_prefix(len(domains), overview, count, ceiling)
                    if kept_skills or kept_domains:
                        self._pinned_system[mid] = (kept_skills, kept_domains)
                    else:
                        self._pinned_system.pop(mid, None)

        return frame, max(0, await count(frame.to_messages()) - base_cost) if ceiling is not None else 0

    def has_host_injection_budget(self, model_id: str) -> bool:
        """Return whether the last negotiated request offered optional headroom to the Host."""
        opts = self.request_options.get(model_id)
        directive = (opts or {}).get("extra_args", {}).get("_langbot_request_budget")
        return isinstance(directive, dict) and (directive.get("max_injection_tokens") or 0) > 0

    def _finish(self, compactor, input_tokens, spent, *, suppress_optional: bool = False):
        """Share unspent optional headroom with the Host that appends visual KB previews."""
        mid = compactor.token_counter.model_id
        args = compactor.budget.invocation_args(self.contexts.get(mid, {}))
        if not args:
            return
        directive = args["extra_args"]["_langbot_request_budget"]
        available = directive["window_tokens"] - input_tokens
        if compactor.budget.reserve_tokens and input_tokens > compactor.budget.input_tokens:
            msg = (
                "Prepared input would displace the reserved output budget"
                if suppress_optional
                else "Optional context would displace the reserved output budget"
            )
            raise ContextTokenCounterRequiredError(msg)
        if available <= 0:
            raise ContextTokenCounterRequiredError("No output space remains after preparing the complete model input")
        floor = max(1, compactor.budget.min_output_tokens)
        if min(available, directive["max_output_tokens"]) < floor:
            raise ContextTokenCounterRequiredError(
                "Prepared input cannot preserve the provider's minimum output budget"
            )
        if suppress_optional:
            directive["max_output_tokens"] = min(directive["max_output_tokens"], available)
            directive["max_injection_tokens"] = 0
        elif compactor.budget.reserve_tokens == 0:
            # No fixed output reserve: share remaining window with Host optional media
            # without displacing the provider's negotiated reasoning/output floor.
            remaining_injection = max(0, (available + spent) * self.injection_percent // 100 - spent)
            remaining_injection = min(remaining_injection, available - floor)
            directive["max_output_tokens"] = min(directive["max_output_tokens"], available - remaining_injection)
            directive["max_injection_tokens"] = remaining_injection
        else:
            directive["max_output_tokens"] = min(directive["max_output_tokens"], available)
            free = max(0, available - directive["max_output_tokens"])
            directive["max_injection_tokens"] = min(
                free, max(0, (free + spent) * self.injection_percent // 100 - spent)
            )
        self.request_options[mid] = args
