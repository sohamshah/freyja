"""Agent-facing `summarize_context` tool — the cooperative compaction primitive.

Phase 2 of the cooperative early-trigger compaction architecture (see
``docs/COMPACTION-DECISION-DRAFT.md``). The agent calls this when the
pressure ladder's awareness/soft/strong/fallback signals (Channels 1-3)
tell it to. Runtime executes the requested compaction and persists a
``summarize_context_call`` telemetry row so the agent's judgment becomes
training data for a future trained decision policy (Dataset 1).

Why this isn't just a thin wrapper around ``SummaryCompaction.compact()``:
the agent expresses *semantic intent* via ``scope`` (e.g.
"tool_results_only", "exploration_only"), the runtime resolves that to
a concrete transcript slice, and applies the iterative-vs-fresh prompt
path based on whether a prior compaction exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Callable

from bridge.tools.base import ToolDefinition, ToolResult, ToolTier
from engine.constants import CONTEXT_COMPACTION_THRESHOLD
from engine.providers import price_step_pressure

logger = logging.getLogger(__name__)


# Resolved scope: a *split point index* over the current message list.
# Messages at index < split_point are summarized; messages at index >=
# split_point are kept verbatim in the tail. The result of every scope
# resolution is one of these integers.
ScopeResolver = Callable[[Any], int]

# The preview a cheap scope replaces a result with, before and after it named
# the file holding the whole result.
_CONDENSED_RE = re.compile(r"\[(?:tool|exploration) result condensed\b")
# About what naming the file adds to the preview, with the file's path.
_CONDENSED_FILE_ROOM = 300

# Every scope rewrites history, so the request after it writes the whole
# prompt to the provider's cache again. A cache write costs 12.5x a cached
# read on Claude and 25x on GPT-6.2, so a prune that frees a share s of a
# cached prompt pays back after about (1 - s) / s * 11.5 calls on Claude and
# twice that on GPT: about 45 and 100 calls at 20%. In one session an agent
# pruned nine times right after its turn's first call, at 10-31% pressure;
# five of the prunes freed under 20% (one freed 62 tokens), and the calls
# after those five cost $49, nearly all of it cache writes. While the prompt
# is cached and pressure is low, a prune that frees less than this share of
# the prompt is declined.
PRUNE_MIN_FREED_SHARE = 0.20
# At or past this pressure any prune goes through: room matters more than
# the rewrite, and it can put off a full compaction.
PRUNE_ANY_FROM_PRESSURE_PCT = 50.0
_CHEAP_SCOPES = ("tool_results_only", "exploration_only")


class SummarizeContextTool:
    """The agent-facing compaction primitive.

    Wires into the same ``SummaryCompaction`` machinery the runtime uses
    for forced-fallback compaction, but with a semantic-scope front-end
    so the agent doesn't have to reason about message indices.
    """

    SCOPE_VALUES = (
        "all",
        "early",
        "tool_results_only",
        "exploration_only",
        "since_last_compaction",
    )
    LEVEL_VALUES = ("episode", "chapter", "auto")

    # The exploration-pruning scope considers these tool names "exploratory"
    # — agents call them to look around; their results rarely carry
    # information that's load-bearing for downstream work the way an
    # edit or shell write does.
    EXPLORATION_TOOLS = frozenset({
        "read_file",
        "grep",
        "glob",
        "list_directory",
        "web_search",
        "web_fetch",
        "web_task",
        "twitter_search",
    })

    def __init__(
        self,
        *,
        get_session: Callable[[], Any],
        get_provider: Callable[[], Any],
        get_compactor: Callable[[], Any],
        on_summarize_call: Callable[[dict[str, Any]], None] | None = None,
        get_current_pressure_pct: Callable[[], float | None] | None = None,
        get_effective_window: Callable[[], int | None] | None = None,
        on_system_event: Callable[[dict[str, Any]], None] | None = None,
        on_pin_changed: Callable[[dict[str, Any]], None] | None = None,
        on_summarizer_llm_call: Callable[[dict[str, Any]], None] | None = None,
        on_pinned_facts: Callable[[str], None] | None = None,
        get_ground_truth: Callable[[], str | None] | None = None,
        on_working_memory_upserts: Callable[[dict[str, Any] | None], None] | None = None,
        get_working_memory_state: Callable[[], str | None] | None = None,
    ) -> None:
        self._get_session = get_session
        self._get_provider = get_provider
        self._get_compactor = get_compactor
        self._on_summarize_call = on_summarize_call
        self._get_current_pressure_pct = get_current_pressure_pct
        # The runner's window less the reply's reserve: the events' pressure
        # before and after is their size over it, as the runtime's are.
        self._get_effective_window = get_effective_window
        # Persists preserve_facts to the durable action ledger when a cheap
        # scope leaves them nowhere to attach (the silent-no-op fix). And a
        # reader for the runtime ledger's confirmed actions, seeded into the
        # summarizer so the produced summary can't omit them.
        self._on_pinned_facts = on_pinned_facts
        self._get_ground_truth = get_ground_truth
        # Folds compaction's dedicated working-memory extraction (Call B) into
        # the session's working memory on the agent-driven LLM compaction path
        # — the primary cooperative path. Receives the full structured dict.
        self._on_working_memory_upserts = on_working_memory_upserts
        # Provides the CURRENT working-memory state to seed Call B so it
        # updates/extends the existing memory rather than re-deriving it.
        self._get_working_memory_state = get_working_memory_state
        # System-event emit so agent-driven compactions show up inline
        # in the conversation timeline alongside runtime-driven ones
        # (Gap N). Bridge wires this to its renderer emit channel.
        self._on_system_event = on_system_event
        # Pin-change emit so the renderer's pin badge appears when the
        # agent pins via pin_entries on this tool (Gap M).
        self._on_pin_changed = on_pin_changed
        # Forwarded to ``compactor.compact(..., on_summarizer_call=...)``
        # so the summarizer's input/output tokens land in the runner's
        # on_llm_call hook tagged as compaction overhead (Gap 4).
        # Without this the agent-path summarizer is invisible to spend
        # metrics.
        self._on_summarizer_llm_call = on_summarizer_llm_call
        # One call at a time: see execute.
        self._lock = asyncio.Lock()
        # Saves each result a cheap scope condenses; built on first use.
        self._truncator: Any = None

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="summarize_context",
            summary="Compact conversation history at a moment of your choosing",
            tier=ToolTier.WARM,
            description=(
                "Compact older conversation history into a structured summary so the "
                "active context window has room for more work. The summary is written in "
                "the background while you go on. The runtime also starts one by itself when "
                "the context is about 70% full, so you seldom need this tool.\n\n"
                "COST — every scope rewrites history, so the next request writes the "
                "whole prompt to the provider's cache again. That costs as much as "
                "12-25 cached reads of the prompt: on a 300k-token prompt, dollars "
                "rather than cents. Call it when that pays: when context pressure is "
                "high, when "
                "a phase of work is done and most of history is no longer needed, or "
                "after a pause long enough for the cache to have expired anyway. Do not "
                "call it as routine hygiene at the start of a turn.\n\n"
                "SCOPE — pick the slice you want compacted:\n"
                "  • since_last_compaction (default): summarize everything before your "
                "newest steps, together with the previous summary. The newest steps "
                "(about 80k tokens) stay as they are. The user's messages, your confirmed "
                "actions and the paths of pictures are kept exactly, next to the summary.\n"
                "  • all, early: the same as since_last_compaction.\n"
                "  • tool_results_only: leave assistant reasoning intact, only condense "
                "tool outputs. No summary call, but the same cache rewrite.\n"
                "  • exploration_only: condense read/grep/glob/web_search calls but "
                "keep edits and shell writes. Best after a long discovery phase.\n"
                "  The two condensing scopes are declined while the prompt is cached and "
                "pressure is under 50% if they would free less than 20% of the prompt: "
                "the rewrite would cost more than the space saves.\n\n"
                "LEVEL — granularity of the summary (defaults to auto):\n"
                "  • episode: ~800-2000 tokens, full 9-section template. Single task.\n"
                "  • chapter: ~1500-3000 tokens, narrative-flavored. A phase of work.\n"
                "  • auto: runtime picks based on the compacted range size.\n\n"
                "PRESERVE_FACTS — strings the runtime keeps word for word next to the "
                "summary: error messages, exact paths, values you will need.\n\n"
                "REASON — short free-form explanation of why you're compacting now. "
                "This becomes labeled training data for a future compaction policy."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "scope": {
                        "type": "string",
                        "enum": list(self.SCOPE_VALUES),
                        "description": "Which slice of history to compact.",
                    },
                    "level": {
                        "type": "string",
                        "enum": list(self.LEVEL_VALUES),
                        "description": "Summary granularity. Defaults to auto.",
                    },
                    "preserve_facts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Short strings to keep word for word next to the "
                            "summary: exact paths, error messages, values."
                        ),
                    },
                    "pin_entries": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": (
                            "Message ordinals (0-indexed across user+assistant "
                            "message-bearing entries) to PIN before compaction "
                            "runs. Pinned messages are excluded from the "
                            "summarized slice and survive verbatim through "
                            "this and every future compaction. Use when a "
                            "specific tool result or user message is "
                            "load-bearing for ongoing work."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "Why compact now? Free-form. Becomes a supervised "
                            "training label for a future decision policy."
                        ),
                    },
                },
                "required": [],
            },
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        # The compaction runs in a worker thread (see _execute), so two calls
        # in one parallel tool batch would rewrite the transcript at once. On
        # the event loop they ran one after the other; the lock keeps that.
        async with self._lock:
            return await self._execute(call_id, arguments)

    async def _execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        scope = str(arguments.get("scope") or "since_last_compaction").strip()
        if scope not in self.SCOPE_VALUES:
            return _err(call_id, f"Unknown scope `{scope}`. "
                                  f"Valid: {', '.join(self.SCOPE_VALUES)}")
        level = str(arguments.get("level") or "auto").strip()
        if level not in self.LEVEL_VALUES:
            return _err(call_id, f"Unknown level `{level}`. "
                                  f"Valid: {', '.join(self.LEVEL_VALUES)}")
        preserve_raw = arguments.get("preserve_facts") or []
        preserve_facts: list[str] = []
        if isinstance(preserve_raw, list):
            for item in preserve_raw:
                if isinstance(item, str) and item.strip():
                    preserve_facts.append(item.strip())
        pin_raw = arguments.get("pin_entries") or []
        pin_ordinals: list[int] = []
        if isinstance(pin_raw, list):
            for item in pin_raw:
                try:
                    n = int(item)
                except (TypeError, ValueError):
                    continue
                if n >= 0:
                    pin_ordinals.append(n)
        reason = str(arguments.get("reason") or "").strip()

        session = self._get_session()
        provider = self._get_provider()
        compactor = self._get_compactor()
        if session is None or provider is None or compactor is None:
            return _err(call_id, "summarize_context unavailable (session not ready)")

        transcript = getattr(session, "transcript", None)
        if transcript is None:
            return _err(call_id, "summarize_context unavailable (no transcript)")

        if scope in _CHEAP_SCOPES:
            declined = self._decline_small_prune(scope, session, transcript, compactor, reason)
            if declined is not None:
                return ToolResult(call_id=call_id, content=declined, is_error=False)

        # Apply pin_entries BEFORE the compactor runs so _honor_pins
        # sees the new flags. We pin by message ordinal (the same
        # addressing scheme used by edit/rerun/delete IPC commands)
        # rather than transcript-entry id since the agent doesn't have
        # entry-id visibility. Each ordinal maps to the Nth entry that
        # holds a Message, tool results included.
        pinned_now: list[int] = []
        if pin_ordinals:
            try:
                pinned = _apply_pins_by_ordinal(transcript, pin_ordinals)
                pinned_now = list(pinned)
                # Notify the renderer for each successful pin so the pin
                # badge appears without waiting for a session reload
                # (Gap M). It shows a turn's steps and tool results as one
                # reply, so it counts messages differently: the event names
                # the entry by its stamp, and the renderer marks the message
                # holding it.
                session_id_for_pin = getattr(session, "id", "") or ""
                for entry in pinned.values():
                    self._emit_pin_changed({
                        "type": "entry_pin_changed",
                        "sessionId": session_id_for_pin,
                        "entryId": entry.id,
                        "at": entry.timestamp * 1000,
                        "pinned": True,
                        "source": "agent_summarize_context",
                    })
            except Exception:
                logger.exception("pin_entries application failed")

        # Written while the agent goes on, when its runner can do that.
        start = getattr(compactor, "in_background", None)
        if scope not in _CHEAP_SCOPES and callable(start):
            return await self._start_in_background(
                call_id, start, session, transcript, scope=scope, level=level,
                reason=reason, preserve_facts=preserve_facts, pinned=pinned_now,
            )

        # The request's size, as the runtime's compactions count it: the system
        # prompt and the tools go with every request and no compaction removes
        # them, so the transcript alone read the share saved too high.
        tokens_before = _request_tokens(session, transcript)
        pressure_pct = (
            self._get_current_pressure_pct() if self._get_current_pressure_pct else None
        )
        window = self._effective_window()
        started_at = time.time()

        # Gap N: emit a compaction_start system event so the agent-driven
        # compaction shows up inline in the conversation timeline (same
        # way runtime-driven compactions do via _attempt_compaction).
        # Best-effort — telemetry errors must never block the actual
        # compaction.
        self._emit_system_event({
            "type": "system_event",
            "sessionId": getattr(session, "id", "") or "",
            "subtype": "compaction_start",
            "message": (
                f"Agent-driven compaction started "
                f"(scope={scope}, {tokens_before:,} tokens before)"
            ),
            "details": {
                "trigger": "agent_summarize_context",
                "scope": scope,
                "tokens_before": tokens_before,
                "effective_window": window,
                "pressure_pct_before": _pressure_pct(tokens_before, window),
                "reason": reason[:240] if reason else None,
                "pressure_pct_at_call": pressure_pct,
            },
        })

        from engine.runner import run_off_loop

        try:
            # Worker thread, NOT the event loop: compaction blocks on the
            # provider for minutes, and on the loop it froze the whole
            # process (see run_off_loop).
            result = await run_off_loop(
                self._dispatch,
                scope, level, compactor, transcript, provider,
                on_summarizer_call=self._on_summarizer_llm_call,
                preserve_facts=preserve_facts,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("summarize_context dispatch failed")
            self._emit_system_event({
                "type": "system_event",
                "sessionId": getattr(session, "id", "") or "",
                "subtype": "compaction_skipped",
                "message": f"Agent-driven compaction failed: {exc}",
                "details": {
                    "trigger": "agent_summarize_context",
                    "scope": scope,
                    "error": str(exc),
                },
            })
            return _err(call_id, f"Compaction failed: {exc}")

        # The facts the agent named are in the note after a summary, word for
        # word (engine.carry). The cheap scopes write no summary: their facts
        # go to the durable action ledger, which the standing reminder shows.
        missing: list[str] = []
        if result.success and preserve_facts:
            missing = [fact for fact in preserve_facts if fact not in (result.summary or "")]
            if scope in _CHEAP_SCOPES and self._on_pinned_facts is not None:
                for fact in missing:
                    try:
                        self._on_pinned_facts(fact)
                    except Exception:
                        logger.exception("preserve_facts ledger persist failed")

        tokens_after = _request_tokens(session, transcript)

        # Always emit telemetry, even on failure — the bad outcomes are
        # part of the training corpus.
        # Two rows per call:
        #   1. summarize_context_call (the trigger-decision corpus) —
        #      via the on_summarize_call callback; the bridge writes it.
        #   2. compaction_event (the aggregate-metrics row) — written
        #      directly here so the existing dashboard surfaces
        #      (trigger-source bar, savings trend, per-session compaction
        #      count) include agent-driven compactions alongside the
        #      runtime-driven ones. Without this, the Profiles + Sessions
        #      views under-count compactions on cooperative sessions.
        # compaction_event JSONL rows are written by the bridge's
        # _emit_summarize_event handler when it sees the
        # compaction_complete / context_pruning system_event above —
        # that path also enriches the row with scope/reason/excerpt.
        # Writing here would double-count.

        try:
            if self._on_summarize_call is not None:
                self._on_summarize_call({
                    "scope": scope,
                    "level_requested": level,
                    "level_used": _classify_level(level, result),
                    "preserve_facts_count": len(preserve_facts),
                    "preserve_facts_missing": missing,
                    "pinned_ordinals": pinned_now,
                    "reason": reason[:1000],
                    "pressure_pct_at_call": pressure_pct,
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                    "resumed_from_previous": getattr(result, "resumed_from_previous", False),
                    "entries_removed": result.entries_removed,
                    "success": result.success,
                    "error": result.error,
                    "elapsed_ms": int((time.time() - started_at) * 1000),
                })
        except Exception:  # noqa: BLE001
            logger.exception("summarize_context telemetry failed")

        if not result.success:
            self._emit_system_event({
                "type": "system_event",
                "sessionId": getattr(session, "id", "") or "",
                "subtype": "compaction_skipped",
                "message": (
                    f"Agent-driven compaction skipped: "
                    f"{result.error or 'unknown reason'}"
                ),
                "details": {
                    "trigger": "agent_summarize_context",
                    "scope": scope,
                    "reason": result.error,
                    "tokens_before": tokens_before,
                    "tokens_after": tokens_after,
                },
            })
            return _err(
                call_id,
                f"Compaction failed: {result.error or 'unknown'}",
            )

        # Emit a compaction_complete inline marker so the UI shows the
        # agent's compaction at the right place in the timeline.
        completion_subtype = (
            "context_pruning"
            if scope in ("tool_results_only", "exploration_only")
            else "compaction_complete"
        )
        self._emit_system_event({
            "type": "system_event",
            "sessionId": getattr(session, "id", "") or "",
            "subtype": completion_subtype,
            "message": (
                f"Agent-driven compaction complete "
                f"({tokens_before:,} → {tokens_after:,} tokens; "
                f"scope={scope})"
            ),
            "details": {
                "trigger": "agent_summarize_context",
                "scope": scope,
                "mechanism": (
                    scope if scope in ("tool_results_only", "exploration_only")
                    else "summary_iterative"
                    if getattr(result, "resumed_from_previous", False)
                    else "summary"
                ),
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                # The sizes the chat's compacted card reads, as the runtime's
                # events carry them (Runner._compaction_event_details).
                "context_tokens_before": tokens_before,
                "context_tokens_after": tokens_after,
                "effective_window": window,
                "pressure_pct_before": _pressure_pct(tokens_before, window),
                "pressure_pct_after": _pressure_pct(tokens_after, window),
                "entries_removed": result.entries_removed,
                "resumed_from_previous": getattr(result, "resumed_from_previous", False),
                # Whether the summary continued the session's cached prompt
                # (engine.compaction.PromptPrefix) and what that call read.
                "summary_continued_prompt": getattr(result, "summary_continued_prompt", False),
                "summarizer_input_tokens": getattr(result, "summarizer_input_tokens", 0),
                "summarizer_cache_read_tokens": getattr(result, "summarizer_cache_read_tokens", 0),
                "summarizer_output_tokens": getattr(result, "summarizer_output_tokens", 0),
                "summarizer_duration_ms": getattr(result, "summarizer_duration_ms", 0),
                "summarizer_cost_usd": getattr(result, "summarizer_cost_usd", None),
                "summary_tokens": getattr(result, "summary_tokens", 0),
                "reason": reason or None,
                # Excerpt for the inline glance, FULL text for the
                # expand panel and dashboard detail view.
                "summary_excerpt": (result.summary or "")[:240],
                "summary_text": result.record,
            },
        })

        body: dict[str, Any] = {
            "tokens_freed": max(0, tokens_before - tokens_after),
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "entries_removed": result.entries_removed,
            "resumed_from_previous": getattr(result, "resumed_from_previous", False),
            "level_used": _classify_level(level, result),
            "summary_excerpt": (result.summary or "")[:240],
        }
        if pinned_now:
            body["pinned_ordinals"] = pinned_now
        if preserve_facts:
            body["preserve_facts"] = (
                "written to the session's action ledger, which is shown to you"
                if scope in _CHEAP_SCOPES
                else "kept word for word in the note after the summary"
            )

        return ToolResult(
            call_id=call_id,
            content=json.dumps(body, indent=2),
            is_error=False,
        )

    async def _start_in_background(
        self, call_id: str, start: Callable[..., Any], session: Any, transcript: Any, *,
        scope: str, level: str, reason: str, preserve_facts: list[str], pinned: list[int],
    ) -> ToolResult:
        """Have the runner write the summary while the agent goes on. The
        runner reports how it ends (its compaction events)."""
        tokens_before = _request_tokens(session, transcript)
        why_not = await start(
            session, facts=preserve_facts,
            details={"scope": scope, "reason": reason[:240] or None},
        )
        try:
            if self._on_summarize_call is not None:
                self._on_summarize_call({
                    "scope": scope,
                    "level_requested": level,
                    "preserve_facts_count": len(preserve_facts),
                    "pinned_ordinals": pinned,
                    "reason": reason[:1000],
                    "pressure_pct_at_call": (
                        self._get_current_pressure_pct() if self._get_current_pressure_pct else None
                    ),
                    "tokens_before": tokens_before,
                    "background": True,
                    "success": why_not is None,
                    "error": why_not,
                })
        except Exception:  # noqa: BLE001
            logger.exception("summarize_context telemetry failed")
        if why_not is not None:
            return _err(call_id, f"No summary: {why_not}")
        body: dict[str, Any] = {
            "status": "started",
            "what_happens": (
                "The older part of the conversation is being summarized in the background. "
                "Go on with your work now. The summary goes in by itself before one of your "
                "next requests, usually within a few minutes, and your newest steps stay as "
                "they are. Do not call summarize_context again for this."
            ),
        }
        if pinned:
            body["pinned_ordinals"] = pinned
        if preserve_facts:
            body["preserve_facts"] = "kept word for word in the note after the summary"
        return ToolResult(call_id=call_id, content=json.dumps(body, indent=2), is_error=False)

    def _decline_small_prune(
        self, scope: str, session: Any, transcript: Any, compactor: Any, reason: str,
    ) -> str | None:
        """Why a condensing scope is not run, or None to run it: the prompt is
        still cached, pressure is under PRUNE_ANY_FROM_PRESSURE_PCT, and the
        prune would free less than PRUNE_MIN_FREED_SHARE of the prompt. The
        rewrite would then cost more than the space saves (see
        PRUNE_MIN_FREED_SHARE). Records the declined call as telemetry."""
        if not _prompt_cached(compactor, transcript):
            return None
        tokens = _request_tokens(session, transcript)
        pressure = self._get_current_pressure_pct() if self._get_current_pressure_pct else None
        window = self._effective_window()
        if pressure is None:
            pressure = _pressure_pct(tokens, window)
        if pressure is None or tokens <= 0:
            return None
        # A long-prompt price step nearer than the window's limit is the limit
        # the pressure counts toward, as in the runtime's notes: near it, a
        # prune that keeps the prompt under the step pays back on every call.
        step = None
        if window:
            step = price_step_pressure(
                str(getattr(self._get_provider(), "model_id", "") or ""),
                max(tokens, int(pressure * window / 100)),
                window,
            )
        if step is not None:
            pressure = max(pressure, step.ratio * 100)
        if pressure >= PRUNE_ANY_FROM_PRESSURE_PCT:
            return None
        freed = self._condensable_tokens(transcript, scope)
        if freed >= tokens * PRUNE_MIN_FREED_SHARE:
            return None
        where = step.describe() if step is not None else f"context pressure is {pressure:.0f}%"
        why = (
            f"declined: scope={scope} would free about {freed:,} tokens "
            f"({freed / tokens:.0%} of the {tokens:,}-token prompt) while the prompt is "
            f"cached and {where}"
        )
        try:
            if self._on_summarize_call is not None:
                self._on_summarize_call({
                    "scope": scope,
                    "reason": reason[:1000],
                    "pressure_pct_at_call": pressure,
                    "tokens_before": tokens,
                    "tokens_after": tokens,
                    "success": False,
                    "error": why,
                })
        except Exception:  # noqa: BLE001
            logger.exception("summarize_context telemetry failed")
        if step is not None:
            allowed_from = step.compact_at * PRUNE_ANY_FROM_PRESSURE_PCT / 100 / CONTEXT_COMPACTION_THRESHOLD
            when = f"the prompt passes {int(allowed_from):,} tokens"
        else:
            when = f"pressure passes {PRUNE_ANY_FROM_PRESSURE_PCT:.0f}%"
        return (
            f"Nothing was changed: {why}. Any change to history makes the next "
            "request write the whole prompt to the cache again, which costs as much "
            "as 12-25 cached reads of it, so this prune would take many calls to pay "
            f"back. Condense when {when} "
            "or after a pause long enough for the cache to expire, or use "
            "scope=since_last_compaction when a phase of work is done."
        )

    def _effective_window(self) -> int | None:
        """The runner's window less the reply's reserve, when wired. Never
        raises: the pressure is telemetry."""
        if self._get_effective_window is None:
            return None
        try:
            return self._get_effective_window()
        except Exception:
            logger.exception("summarize_context effective window read failed")
            return None

    def _emit_system_event(self, event: dict[str, Any]) -> None:
        """Fire the on_system_event callback if wired. Swallows all
        exceptions — UI plumbing must never block a real compaction."""
        if self._on_system_event is None:
            return
        try:
            self._on_system_event(event)
        except Exception:
            logger.exception("summarize_context system_event emit failed")

    def _emit_pin_changed(self, payload: dict[str, Any]) -> None:
        """Fire the on_pin_changed callback if wired (Gap M)."""
        if self._on_pin_changed is None:
            return
        try:
            self._on_pin_changed(payload)
        except Exception:
            logger.exception("summarize_context pin_changed emit failed")

    def _dispatch(
        self,
        scope: str,
        level: str,
        compactor: Any,
        transcript: Any,
        provider: Any,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None = None,
        preserve_facts: list[str] | None = None,
    ):
        """Execute the requested scope by invoking the compactor.

        ``since_last_compaction``, ``all`` and ``early`` are one call: the
        compactor picks the cut. The condensing scopes
        (``tool_results_only``, ``exploration_only``) are in ``_condense``.

        ``on_summarizer_call`` is forwarded into ``compactor.compact``
        so the summarizer LLM call gets tagged in the dashboard as
        compaction overhead (Gap 4). The in-place rewrite scopes
        (tool_results_only / exploration_only) don't make any LLM call,
        so the callback isn't passed there.
        """
        ground_truth = None
        if self._get_ground_truth is not None:
            try:
                ground_truth = self._get_ground_truth()
            except Exception:
                ground_truth = None
        working_memory_state = None
        if self._get_working_memory_state is not None:
            try:
                working_memory_state = self._get_working_memory_state()
            except Exception:
                working_memory_state = None
        if scope in _CHEAP_SCOPES:
            return self._condense(transcript, scope)
        return compactor.compact(
            transcript, provider, on_summarizer_call=on_summarizer_call,
            ground_truth=ground_truth,
            on_working_memory_upserts=self._on_working_memory_upserts,
            working_memory_state=working_memory_state,
            preserve_facts=preserve_facts,
        )

    def _save_original(self, text: str, tool_name: str | None) -> str | None:
        """Write a result whole where the truncator saves the results it cuts
        (``~/.freyja/truncated``) and return the file, or None if it failed."""
        if self._truncator is None:
            from engine.tools import ToolResultTruncator
            from engine.types import AgentConfig

            self._truncator = ToolResultTruncator(AgentConfig())
        return self._truncator.write_full_content(text, tool_name)

    def _condensed(
        self, text: str, label: str, tool_name: str | None, content: Any = None
    ) -> str | None:
        """The preview that replaces ``text``, naming the file that holds it
        whole. None when the text stays: it was condensed before, the preview
        would not shorten it, or it could not be saved. ``content`` is the
        result's block list, when it is one: the images in it leave the
        context with the text, and the preview says how many."""
        parts = _condensed_parts(text, label, content)
        if parts is None:
            return None
        head, tail = parts
        saved = self._save_original(text, tool_name)
        if not saved:
            return None
        return (
            f"{head} · full output saved to: {saved} (read it from that file, "
            f"e.g. with grep or sed){tail}"
        )

    def _condense_candidates(self, transcript: Any, scope: str):
        """``(message, text, label, tool_name)`` for each result ``scope``
        condenses: every tool result for ``tool_results_only``, the
        exploration tools' results for ``exploration_only``."""
        tool_name_by_id = _tool_name_by_id(transcript)
        for entry in transcript.entries:
            msg = entry.message
            if msg is None or msg.role not in ("tool", "tool_result"):
                continue
            tool_name = tool_name_by_id.get(getattr(msg, "tool_call_id", "") or "")
            if scope == "exploration_only":
                if tool_name not in self.EXPLORATION_TOOLS:
                    continue
                label = f"exploration result condensed ({tool_name})"
            else:
                label = "tool result condensed"
            text = _result_text(msg.content)
            if text:
                yield msg, text, label, tool_name

    def _condensable_tokens(self, transcript: Any, scope: str) -> int:
        """About how many tokens ``scope`` would free, without changing or
        saving anything."""
        from engine.tokenizer import count_tokens

        freed = 0
        for msg, text, label, _tool_name in self._condense_candidates(transcript, scope):
            parts = _condensed_parts(text, label, msg.content)
            if parts is not None:
                kept = count_tokens(parts[0] + parts[1]) + _CONDENSED_FILE_ROOM // 4
                freed += max(0, count_tokens(text) - kept)
        return freed

    def _condense(self, transcript: Any, scope: str):
        """Replace each result ``scope`` condenses with a 1-liner.

        No LLM call: the transcript is rewritten in place. Each result is
        saved whole first, and the 1-liner names the file.
        ``tool_results_only`` keeps the assistant's reasoning and condenses
        every tool output; ``exploration_only`` condenses only read, grep,
        glob and web results and keeps edits and shell writes.
        """
        from engine.compaction import CompactionResult

        before = transcript.estimate_tokens()
        rewritten = 0
        for msg, text, label, tool_name in list(self._condense_candidates(transcript, scope)):
            replacement = self._condensed(text, label, tool_name, msg.content)
            if replacement is not None:
                msg.content = replacement
                rewritten += 1

        after = transcript.estimate_tokens()
        kind = "exploration results" if scope == "exploration_only" else "tool results"
        return CompactionResult(
            success=rewritten > 0,
            summary=f"[scope={scope} · rewrote {rewritten} {kind}]",
            tokens_before=before,
            tokens_after=after,
            entries_removed=0,
            error=None if rewritten > 0 else f"no {kind} were condensable",
        )


def _condensed_parts(text: str, label: str, content: Any) -> tuple[str, str] | None:
    """The head and tail of the preview that would replace ``text`` (the file
    it is saved to goes between them), or None when the text stays: it was
    condensed before, or the preview would not shorten it."""
    if _CONDENSED_RE.match(text):
        return None
    preview = text.strip().splitlines()[0][:200] if text.strip() else ""
    head = f"[{label}: {len(text):,} chars"
    tail = f"{_media_removed_note(content)} · preview: {preview!r}]"
    # Only condense if it actually shrinks; some results are already short.
    if len(head) + _CONDENSED_FILE_ROOM + len(tail) >= len(text):
        return None
    return head, tail


def _prompt_cached(compactor: Any, transcript: Any) -> bool:
    """Whether the last request's prompt is still in the provider's cache and
    this transcript continues it, as the compactor's ``prompt_source`` (bound
    by the runner) knows."""
    source = getattr(compactor, "prompt_source", None)
    if source is None:
        return False
    try:
        prompt = source(transcript)
        return prompt is not None and prompt.cached
    except Exception:  # noqa: BLE001
        return False


def _result_text(content: Any) -> str:
    """A tool result's text: the string, or its text blocks joined."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            t for t in (getattr(block, "text", None) for block in content) if isinstance(t, str)
        )
    return ""


def _request_tokens(session: Any, transcript: Any) -> int:
    """The tokenizer's count of the request: the system prompt, the transcript
    and the tool definitions (``Session.estimate_tokens``)."""
    try:
        return int(session.estimate_tokens())
    except Exception:
        return int(transcript.estimate_tokens())


def _pressure_pct(tokens: int, window: int | None) -> float | None:
    """``tokens`` as a percent of the usable window, as
    ``Runner._compaction_event_details`` rounds it."""
    return round(tokens / window * 100, 1) if window and window > 0 else None


def _media_removed_note(content: Any) -> str:
    """What a condensed result says of the images (and documents, videos) in
    its block list: the saved file holds only the text, so they leave the
    context. The raw message log keeps the result as it came, with them."""
    if not isinstance(content, list):
        return ""
    counts: dict[str, int] = {}
    for block in content:
        kind = getattr(block, "type", None)
        if kind in ("image", "document", "video"):
            counts[kind] = counts.get(kind, 0) + 1
    if not counts:
        return ""
    removed = " and ".join(
        f"{n} {kind}{'s' if n != 1 else ''}" for kind, n in counts.items()
    )
    return (
        f" · {removed} removed from context (the file has the text only; the "
        "raw message log keeps them)"
    )


def _tool_name_by_id(transcript: Any) -> dict[str, str]:
    """Each tool call's name, by call id."""
    tool_name_by_id: dict[str, str] = {}
    for entry in transcript.entries:
        msg = entry.message
        if msg is None or not getattr(msg, "tool_calls", None):
            continue
        for call in msg.tool_calls:
            tool_name_by_id[call.id] = call.name
    return tool_name_by_id


def _apply_pins_by_ordinal(transcript: Any, ordinals: list[int]) -> dict[int, Any]:
    """Mark transcript entries pinned, addressed by message ordinal.

    Ordinal indexing matches the bridge's IPC convention used by edit /
    rerun / delete commands: 0-indexed across entries that carry a
    Message (i.e. excluding compaction-only entries). Returns the
    entries that were successfully pinned, by ordinal.
    """
    seen = set(ordinals)
    pinned: dict[int, Any] = {}
    idx = 0
    for entry in transcript.entries:
        if entry.message is None:
            continue
        if idx in seen:
            try:
                transcript.set_entry_pinned(entry.id, True)
                pinned[idx] = entry
            except Exception:
                pass
        idx += 1
    return pinned


def _err(call_id: str, message: str) -> ToolResult:
    return ToolResult(call_id=call_id, content=f"Error: {message}", is_error=True)


def _classify_level(level_requested: str, result: Any) -> str:
    """Map (level_requested, result) → the level that was effectively used.

    For ``auto`` we infer from how many entries were summarized:
    small slices → episode, larger → chapter. Numeric thresholds match
    the doc's level template table.
    """
    if level_requested in ("episode", "chapter"):
        return level_requested
    entries = int(getattr(result, "entries_removed", 0) or 0)
    if entries >= 30:
        return "chapter"
    return "episode"
