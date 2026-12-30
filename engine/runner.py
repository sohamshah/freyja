"""
Core agent runner implementing the retry/recovery state machine.

This is the heart of the engine, implementing the resilience patterns
from OpenClaw's runEmbeddedPiAgent() function (run.ts:400-1100).

Key behaviors:
1. No per-run step ceiling by default (StopCondition.max_iterations opts in)
2. Three-tier overflow cascade for context management
3. Auth profile rotation with cooldown awareness
4. Model fallback chain with primary probing
5. Error classification for appropriate recovery actions
"""

from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from dataclasses import dataclass, field, replace as dataclass_replace
from enum import Enum, auto
from typing import Any, AsyncIterator, Awaitable, Callable

from engine.compaction import (
    CompactionResult,
    CompactionStrategy,
    NoOpCompaction,
    PromptPrefix,
    SummaryPlan,
    WrittenSummary,
    message_signature,
    value_signature,
)
from engine.constants import (
    CACHE_KEEPALIVE_LEAD_S,
    CACHE_KEEPALIVE_PINGS,
    CONSECUTIVE_IDENTICAL_CALL_THRESHOLD,
    CONTEXT_COMPACTION_THRESHOLD,
    DEFAULT_THINKING_BUDGET_TOKENS,
    KEEP_RECENT_COMPUTER_IMAGES,
    ERROR_LOG_TRUNCATION,
    MAX_REQUEST_IMAGES_SAFETY,
    MEDIA_COMPACTION_FRACTION,
    LOOP_DETECTION_EXEMPT_TOOLS,
    PROMPT_CACHE_TTL_MARGIN_S,
    SUMMARY_REQUEST_HEADROOM_TOKENS,
    SUMMARY_RETRY_FRACTION,
    SUMMARY_WAIT_FRACTION,
    PRICE_STEP_COMPACTION_FRACTION,
    PRIMARY_PROBE_MAX_TOKENS,
    STEERING_TAG_CLOSE,
    STEERING_TAG_OPEN,
    TOOL_ARGS_LOG_PREVIEW,
    TOOL_RESULT_LOG_PREVIEW,
    VERIFICATION_CONSECUTIVE_THRESHOLD,
    VERIFICATION_ITERATION_THRESHOLD,
)
from engine.errors import (
    classify_failover_reason,
    is_context_overflow_error,
    is_retryable_error,
)
from engine.providers import (
    AuthProfileManager,
    ContextOverflowError,
    FastModeUnavailableError,
    ImageDimensionsTooLargeError,
    ImagePayloadTooLargeError,
    MediaLimits,
    ModelFallbackChain,
    ModelProvider,
    ProviderError,
    PriceStepPressure,
    ProviderResponse,
    long_prompt_threshold,
    media_limits,
    price_step_pressure,
)
from engine.session import ImageFitResult, Session
from engine.tools import ToolRegistry, ToolResultTruncator
from engine.types import (
    AgentConfig,
    AgentError,
    AgentResult,
    ContentBlock,
    FailoverReason,
    ImageBlock,
    Message,
    RedactedThinkingBlock,
    StreamEvent,
    SystemEvent,
    TextDeltaEvent,
    ThinkingBlock,
    ThinkingConfig,
    ThinkingDeltaEvent,
    ToolCall,
    ToolInputDeltaEvent,
    ToolUseStartEvent,
)
from engine.usage import UsageAccumulator

logger = logging.getLogger(__name__)

# The provider changed what it will send after these errors, so the same
# request is sent again at once: not a reason to back off or to fall back.
_RESEND_CODES = (
    "file_not_found", "invalid_fallback", "fast_mode_unavailable", "compaction_block_refused",
)


# ============================================================================
# Runner State
# ============================================================================

class RunnerState(Enum):
    """State machine states for the agent runner."""

    IDLE = auto()
    """Not running."""

    RUNNING = auto()
    """Actively processing."""

    AWAITING_TOOL = auto()
    """Waiting for tool execution."""

    RECOVERING = auto()
    """In error recovery."""

    COMPACTING = auto()
    """Performing context compaction."""

    COMPLETED = auto()
    """Successfully completed."""

    FAILED = auto()
    """Failed after exhausting retries."""


@dataclass
class RunnerContext:
    """
    Mutable context for a single agent run.

    Tracks iteration counts, compaction attempts, and recovery state.
    """

    iteration: int = 0
    """Current iteration number."""

    compaction_attempts: int = 0
    """Number of compaction attempts this run."""

    consecutive_errors: int = 0
    """Consecutive errors without progress."""

    last_error: ProviderError | None = None
    """Most recent error encountered."""

    last_failover_reason: FailoverReason | None = None
    """Reason for last failover."""

    tool_results_truncated: int = 0
    """Number of tool results truncated this run."""

    state: RunnerState = RunnerState.IDLE
    """Current runner state."""

    # Turn Completion Verification
    consecutive_same_tool: int = 0
    """Count of consecutive iterations using the same tool(s) (name-only)."""

    last_tool_names: tuple[str, ...] = field(default_factory=tuple)
    """Sorted tool names from the last iteration (for end-turn verification)."""

    consecutive_identical_call: int = 0
    """Count of consecutive iterations with identical tool calls (name + args)."""

    last_call_keys: tuple[str, ...] = field(default_factory=tuple)
    """Sorted call keys (name:args_hash) from the last iteration."""

    verification_injected: bool = False
    """Whether turn verification has been injected this run (prevents re-injection)."""

    loop_break_injected: bool = False
    """Whether a loop-break correction has been injected this run."""

    lost_output_noted: bool = False
    """Whether the model was told this run that a reply hit the output
    limit with nothing arriving (see AsyncAgentRunner._note_lost_output)."""

    # Anti-thrash tracking: when consecutive compactions each save very
    # little (the compactor is going in circles), skip further compaction
    # attempts and surface the condition. Same pattern as hermes-agent
    # (`_ineffective_compression_count >= 2` -> bail).
    last_compaction_savings_pct: float = 100.0
    """Percent of tokens removed by the most recent compaction (0..100)."""

    ineffective_compaction_count: int = 0
    """Count of consecutive compactions that saved < 10% — when this
    reaches 2, further compactions are skipped until the agent does
    something that resets the count (e.g. user sends a fresh message)."""

    price_step_compacted: bool = False
    """The last pre-request check compacted at the model's price step."""

    price_step_off: bool = False
    """A compaction at the price step left the context past it: this run
    compacts at the window threshold only (see _ensure_context_room)."""

    media_compaction_off: bool = False
    """A compaction for the provider's image limits left the images near them."""


@dataclass
class _SentPrompt:
    """What the runner's last successful model call sent. A summary can
    continue that prompt while the provider still caches it (see
    engine.compaction.PromptPrefix)."""

    session: Session
    provider: Any
    system_prompt: str | None
    tools_signature: int
    thinking: ThinkingConfig | None
    message_count: int
    message_signature: int
    sent_at: float
    """time.monotonic() when the request went out."""
    compaction_id: str | None = None
    """The transcript's newest compaction entry when the request went out."""


@dataclass
class _RoomNeeded:
    """Why the context should get smaller."""

    used_tokens: int
    must_wait: bool
    """The next request may not fit, so it waits for the summary."""
    price_step: int | None = None
    media: str | None = None


@dataclass
class _PendingSummary:
    """A summary that is being written while the conversation goes on."""

    session: Session
    plan: SummaryPlan
    work: asyncio.Future
    """Resolves to the ``WrittenSummary``."""
    trigger: str
    trigger_tokens: int
    price_step: int | None = None
    media: str | None = None
    facts: list[str] = field(default_factory=list)
    """What the agent asked to keep word for word."""
    memory: list[dict[str, Any] | None] = field(default_factory=list)
    """The working memory extracted with it, applied when it is put in."""
    details: dict[str, Any] = field(default_factory=dict)
    """More for its events."""


def _latest_compaction_id(session: Session) -> str | None:
    """The id of the session transcript's newest compaction entry, or None."""
    try:
        for entry in reversed(session.transcript.entries):
            if entry.is_compaction:
                return entry.id
    except Exception:  # noqa: BLE001
        return None
    return None


def _describe_refusal(response: ProviderResponse) -> tuple[str, dict[str, Any]]:
    """Format a safety-classifier refusal for logs, events, and the user.

    Returns ``(message, details)``: `message` is a compact human-readable
    line carrying the FULL real reason the API gave (category and
    explanation from `stop_details`, or an explicit note that the API sent
    none); `details` is the structured payload for diagnostic events.
    """
    details = response.stop_details or {}
    category = details.get("category") or None
    explanation = details.get("explanation") or None
    partial = response.content or ""

    parts: list[str] = []
    if category:
        parts.append(f"category={category}")
    if explanation:
        parts.append(f"explanation: {explanation}")
    if not details:
        parts.append("the API returned no stop_details for this refusal")
    elif not category and not explanation:
        parts.append(f"stop_details: {details}")
    if partial.strip():
        parts.append(
            f"{len(partial)} chars of partial output were cut off mid-stream "
            "and discarded from the model's context"
        )
    message = "; ".join(parts)

    info: dict[str, Any] = {
        "stop_details": response.stop_details,
        "category": category,
        "explanation": explanation,
        "model": response.model,
        "partial_output_chars": len(partial),
        "partial_output_discarded": bool(partial.strip()),
    }
    return message, info


def _call_key(name: str, arguments: dict) -> str:
    """Stable key for a (tool_name, arguments) pair."""
    import hashlib, json as _json
    args_str = _json.dumps(arguments, sort_keys=True, default=str)
    h = hashlib.md5(args_str.encode()).hexdigest()[:12]
    return f"{name}:{h}"


# ============================================================================
# Stop Condition
# ============================================================================


def _fmt_cap(max_iterations: int) -> str:
    """Render a step ceiling for logs; the uncapped default is sys.maxsize."""
    return "∞" if max_iterations >= sys.maxsize else str(max_iterations)


# Tool results written when request_interrupt() cuts a tool batch short.
# Every tool_use still needs a paired tool_result or the next request 400s,
# and the model has to be able to tell "ran and was stopped" (side effects
# possible) from "never started" (safe to re-issue).
INTERRUPTED_TOOL_RESULT = (
    "[interrupted] The operator sent a message while this tool was running, "
    "so it was stopped before it finished. It may have partially run — check "
    "its effects before re-running it."
)
SKIPPED_TOOL_RESULT = (
    "[not run] The operator sent a message before this tool started, so it "
    "was skipped. Re-issue it if it is still needed after reading the message."
)


def _describe_transport_error(exc: BaseException) -> str:
    """``TypeName: message`` for classifying a raw (non-ProviderError)
    failure. The type name carries the signal the message often lacks:
    ``str(httpx.ReadTimeout())`` is empty, so a stream that stalled for ten
    minutes read as a non-retryable error and killed the turn (the
    scheduled morning briefing, twice) instead of being retried."""
    return f"{type(exc).__name__}: {exc}"


async def _reap(task: "asyncio.Future[Any]", baseline: int | None) -> None:
    """Await a task we just cancelled (or that already finished), dropping
    its outcome — but never swallow a cancellation aimed at US: if the
    current task's pending-cancel count rose above ``baseline`` (its value
    when the race began), re-raise so the stop propagates.

    Comparing to a baseline rather than to zero matters: a turn loop that
    caught an earlier stop without ``uncancel()`` leaves the count at 1 for
    the rest of the task, and every later interrupt would look like a stop.
    ``baseline=None`` never re-raises (the caller re-raises itself)."""
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if (
            baseline is not None
            and current is not None
            and current.cancelling() > baseline
        ):
            raise
    except BaseException:  # noqa: BLE001
        pass


async def run_off_loop(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run blocking ``fn`` in a worker thread, so the event loop keeps serving
    while it waits.

    For compaction: it makes blocking provider calls (the summary deadline is
    180 s to 600 s) and then rewrites the transcript. Run on the loop it froze
    the whole process: the gateway missed Slack's Socket Mode pings and Slack
    redelivered the message; the desktop bridge sent no events and queued
    every command.

    A thread can't be stopped. So a cancel (the operator's stop, or an
    interrupt cutting a tool short) waits for ``fn`` to finish and then lands
    at the caller's next await, as it did while ``fn`` ran on the loop. The
    caller still records what ``fn`` did, and nothing else (the next turn, an
    edit, a save) touches the transcript while the worker writes it.
    """
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    stopped = False
    while not work.done():
        try:
            await asyncio.wait({work})
        except asyncio.CancelledError:
            stopped = True
    if stopped:
        # Hand the caught cancel back, to be raised at the next await.
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
            task.cancel()
    return work.result()


def run_in_background(fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> asyncio.Future:
    """Run blocking ``fn`` in a thread of its own; the future has its result.

    A daemon thread, not one of the pool's: the process waits for those when
    it exits, and a summary takes minutes."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def settle(result: Any, error: BaseException | None) -> None:
        if done.done():
            return
        if error is not None:
            done.set_exception(error)
        else:
            done.set_result(result)

    def work() -> None:
        result, error = None, None
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            error = exc
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:
            pass  # the loop closed meanwhile

    threading.Thread(target=work, name="summary", daemon=True).start()
    return done


# When the operator cuts in while a tool that can step aside is running
# (bash: it moves its command to the background), the runner waits this long
# for the tool to return its own result before cancelling it.
TOOL_YIELD_GRACE_S = 2.0


class TurnInterrupted(Exception):
    """An in-flight provider call was cut short by request_interrupt().

    Carries the text that had already streamed so the loop can keep it in
    the transcript — the operator saw it, so the model should too.
    """

    def __init__(self, partial_text: str = "") -> None:
        super().__init__("turn interrupted")
        self.partial_text = partial_text

@dataclass
class StopCondition:
    """
    Defines when the agent should stop.

    From OpenClaw run.ts:300-350: the agent stops when:
    1. Model returns end_turn without tool calls
    2. A stop phrase is detected
    3. Maximum iterations reached
    4. Unrecoverable error occurs
    """

    stop_phrases: list[str] = field(default_factory=list)
    """Phrases that trigger stop (e.g., "TASK COMPLETE")."""

    max_iterations: int | None = None
    """Override for maximum iterations (None uses config default)."""

    def should_stop(self, response: ProviderResponse, iteration: int, max_iter: int) -> bool:
        """Check if the agent should stop based on response."""
        # Check iteration limit
        if iteration >= max_iter:
            logger.info(f"Stopping: reached max iterations ({max_iter})")
            return True

        # Safety-classifier refusal (HTTP 200 + stop_reason="refusal",
        # Fable-class models). NEVER continue the loop on a refusal: there
        # are no tool calls to run, and re-calling with the transcript
        # ending in the (partial) assistant message is an assistant
        # prefill — rejected with a 400 by Fable 5 / the 4.6+ family.
        # The run loops handle refusals explicitly before reaching this
        # check; this is the backstop for any path that doesn't.
        if response.stop_reason == "refusal":
            logger.warning(
                "Stopping: model refusal (stop_details=%s)",
                response.stop_details or "(none provided)",
            )
            return True

        # Check for end_turn without tool calls
        if response.stop_reason == "end_turn" and not response.tool_calls:
            logger.debug("Stopping: end_turn without tool calls")
            return True

        # Check for max_tokens without tool calls
        if response.stop_reason == "max_tokens" and not response.tool_calls:
            logger.warning(
                "Stopping: max_tokens without tool calls. "
                "Text generation was truncated."
            )
            return True

        # Check stop phrases
        content_lower = response.content.lower()
        for phrase in self.stop_phrases:
            if phrase.lower() in content_lower:
                logger.info(f"Stopping: detected stop phrase '{phrase}'")
                return True

        return False


# ============================================================================
# Agent Runner (Sync)
# ============================================================================

class AgentRunner:
    """
    Core agent runner implementing the retry/recovery state machine.

    Mirrors OpenClaw's runEmbeddedPiAgent() with:
    - Dynamic retry calculation based on auth profiles
    - Three-tier overflow cascade
    - Auth profile rotation on failures
    - Model fallback chain support
    - Compaction integration for context management
    """

    def __init__(
        self,
        provider: ModelProvider,
        config: AgentConfig | None = None,
        *,
        auth_manager: AuthProfileManager | None = None,
        fallback_chain: ModelFallbackChain | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tool_registry: ToolRegistry | None = None,
        on_tool_call: Callable[[ToolCall], str | None] | None = None,
        on_llm_call: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.provider = provider
        self.config = config or AgentConfig()
        self.auth_manager = auth_manager
        self.fallback_chain = fallback_chain
        self.compaction = compaction_strategy or NoOpCompaction()
        self.tool_registry = tool_registry or ToolRegistry()
        self.on_tool_call = on_tool_call
        # Compaction reports its summary calls here (see _attempt_compaction).
        self.on_llm_call = on_llm_call

        # Tool result truncator
        self.truncator = ToolResultTruncator(self.config)

        # Usage tracking with "last value" semantics
        self.usage = UsageAccumulator()

    def _compute_truncation_budget(self, session: Session) -> int:
        """Compute a context-aware token budget for truncating a tool result."""
        tool_defs = self.tool_registry.list_definitions()
        session.tool_tokens = self.truncator.estimate_tool_definition_tokens(tool_defs)

        budget = self.truncator.compute_dynamic_budget(
            context_window=self.provider.context_window,
            session_tokens=session.estimate_tokens(),
        )
        return budget

    def run(
        self,
        session: Session,
        user_message: str | list[ContentBlock],
        *,
        stop_condition: StopCondition | None = None,
    ) -> AgentResult:
        """Run the agent loop for a user message."""
        ctx = RunnerContext(state=RunnerState.RUNNING)
        stop = stop_condition or StopCondition()

        num_profiles = len(self.auth_manager.profiles) if self.auth_manager else 1
        max_iterations = stop.max_iterations or self.config.compute_max_iterations(num_profiles)

        logger.info(
            f"Starting agent run: max_iterations={_fmt_cap(max_iterations)}, "
            f"num_profiles={num_profiles}"
        )

        self.usage.reset()
        session.add_user_message(user_message)

        try:
            return self._run_loop(session, ctx, stop, max_iterations)
        except Exception as e:
            logger.exception(f"Unexpected error in agent run: {e}")
            ctx.state = RunnerState.FAILED
            return AgentResult(
                success=False,
                error=AgentError(
                    reason="unknown",
                    message=str(e),
                    retryable=False,
                    code="unexpected_error",
                ),
                usage=self.usage.to_stats(),
                iterations=ctx.iteration,
            )

    def _run_loop(
        self,
        session: Session,
        ctx: RunnerContext,
        stop: StopCondition,
        max_iterations: int,
    ) -> AgentResult:
        """Main agent loop with retry/recovery."""
        final_response: str = ""

        while ctx.iteration < max_iterations and ctx.state == RunnerState.RUNNING:
            ctx.iteration += 1
            self.current_iteration = ctx.iteration
            logger.debug(f"Iteration {ctx.iteration}/{_fmt_cap(max_iterations)}")

            try:
                response = self._call_provider(session)
                self.usage.update(response.usage)
                self._handle_context_pressure(session, ctx)

                ctx.consecutive_errors = 0
                ctx.last_error = None

                # Safety-classifier refusal — same handling as the async
                # loop: discard the (partial) output instead of committing
                # it, and end the run with the full refusal diagnostics.
                if response.stop_reason == "refusal":
                    refusal_msg, refusal_info = _describe_refusal(response)
                    logger.error(
                        "Model refusal | session=%s | model=%s | %s",
                        session.id, response.model, refusal_msg,
                    )
                    ctx.state = RunnerState.FAILED
                    return AgentResult(
                        success=False,
                        error=AgentError(
                            reason="refusal",
                            message=refusal_msg,
                            retryable=False,
                            model=response.model,
                            code="refusal",
                        ),
                        usage=self.usage.to_stats(),
                        iterations=ctx.iteration,
                        metadata={"refusal": refusal_info},
                        stop_reason="refusal",
                    )

                if response.tool_calls:
                    tool_calls_for_message = [
                        ToolCall(
                            id=tc.id,
                            name=tc.name,
                            arguments=tc.arguments,
                            provider_kind=getattr(tc, "provider_kind", None),
                            provider_data=getattr(tc, "provider_data", {}) or {},
                        )
                        for tc in response.tool_calls
                    ]

                    session.add_assistant_message(
                        response.content,
                        tool_calls=tool_calls_for_message,
                        thinking_blocks=response.thinking_blocks,
                        input_tokens=response.usage.input_tokens if response.usage else 0,
                        output_tokens=response.usage.output_tokens if response.usage else 0,
                        cache_read_tokens=getattr(response.usage, "cache_read_tokens", 0) or 0,
                        cache_write_tokens=getattr(response.usage, "cache_write_tokens", 0) or 0,
                    )

                    if response.stop_reason == "max_tokens":
                        logger.warning(
                            "Tool call may be truncated: stop_reason=max_tokens."
                        )
                        for tc in response.tool_calls:
                            truncation_msg = (
                                "Error: Your tool call was truncated due to output token limits. "
                                "The tool arguments were incomplete. For large content, use "
                                "edit_file with incremental changes instead of write_file with "
                                "the entire content at once."
                            )
                            session.add_tool_result(tc.id, truncation_msg, is_error=True)
                        continue

                    ctx.state = RunnerState.AWAITING_TOOL
                    self._handle_tool_calls(session, response.tool_calls, ctx)
                    ctx.state = RunnerState.RUNNING

                    tracked_calls = [
                        tc for tc in response.tool_calls
                        if tc.name not in LOOP_DETECTION_EXEMPT_TOOLS
                    ]

                    if tracked_calls:
                        current_tools = tuple(sorted(tc.name for tc in tracked_calls))
                        if current_tools == ctx.last_tool_names:
                            ctx.consecutive_same_tool += 1
                        else:
                            ctx.consecutive_same_tool = 1
                            ctx.last_tool_names = current_tools

                        current_keys = tuple(sorted(
                            _call_key(tc.name, tc.arguments)
                            for tc in tracked_calls
                        ))
                        if current_keys == ctx.last_call_keys:
                            ctx.consecutive_identical_call += 1
                        else:
                            ctx.consecutive_identical_call = 1
                            ctx.last_call_keys = current_keys

                        if (
                            ctx.consecutive_identical_call >= CONSECUTIVE_IDENTICAL_CALL_THRESHOLD
                            and not ctx.loop_break_injected
                        ):
                            tool_names_str = ", ".join(
                                sorted(set(tc.name for tc in tracked_calls))
                            )
                            loop_msg = (
                                f"You have called {tool_names_str} "
                                f"{ctx.consecutive_identical_call} times in a row with "
                                f"the exact same arguments. The call already succeeded "
                                f"-- repeating it will not change the result. Move on "
                                f"to the next step."
                            )
                            logger.warning(
                                "Identical-call loop: %s x%d",
                                tool_names_str, ctx.consecutive_identical_call,
                            )
                            session.add_user_message(
                                f"{STEERING_TAG_OPEN}{loop_msg}{STEERING_TAG_CLOSE}"
                            )
                            ctx.loop_break_injected = True
                            continue

                elif (response.content or "").strip() or response.thinking_blocks:
                    session.add_assistant_message(
                        response.content,
                        thinking_blocks=response.thinking_blocks,
                        input_tokens=response.usage.input_tokens if response.usage else 0,
                        output_tokens=response.usage.output_tokens if response.usage else 0,
                        cache_read_tokens=getattr(response.usage, "cache_read_tokens", 0) or 0,
                        cache_write_tokens=getattr(response.usage, "cache_write_tokens", 0) or 0,
                    )
                else:
                    # Empty response with no tool calls and no thinking —
                    # committing it would append an empty assistant turn the
                    # API later rejects (whitespace-only text block / prefill).
                    logger.warning(
                        "Skipping transcript commit of empty assistant response "
                        "| stop=%s | session=%s",
                        response.stop_reason, session.id,
                    )

                if stop.should_stop(response, ctx.iteration, max_iterations):
                    # The iteration ceiling is a truncation, not a finish.
                    # Leave ctx.state RUNNING and break so the post-loop
                    # `elif ctx.iteration >= max_iterations` branch builds
                    # the max_iterations result — keeping `final_response`
                    # so the partial work still reaches the caller.
                    final_response = response.content
                    if ctx.iteration >= max_iterations:
                        break
                    ctx.state = RunnerState.COMPLETED
                    break

                if not response.tool_calls:
                    final_response = response.content

                if self.fallback_chain and self.fallback_chain.should_probe_primary():
                    self._probe_primary()

            except ProviderError as e:
                ctx.state = RunnerState.RECOVERING

                # An uploaded image is gone; the provider dropped the file IDs
                # this request used, so resend at once (those images inline).
                # Likewise a refusal fallback the API refused, or a fast tier
                # the org has no quota for: the provider dropped it. Not a
                # reason to back off or fall back to another model.
                if (
                    getattr(e, "code", None)
                    in _RESEND_CODES
                    and e.retryable
                ):
                    ctx.state = RunnerState.RUNNING
                    continue

                # Per-image pixel cap — shrink the history's images to the
                # cap the provider named and resend.
                if isinstance(e, ImageDimensionsTooLargeError):
                    if session.transcript.fit_images_to_dim(e.max_dim).changed:
                        ctx.consecutive_errors = 0
                        ctx.state = RunnerState.RUNNING
                        continue

                # Per-image payload-size cap — handled before the generic
                # provider-error path because the right remedy is pruning
                # the oversized block, not retrying the same payload.
                if isinstance(e, ImagePayloadTooLargeError):
                    max_bytes = e.max_bytes or 5 * 1024 * 1024
                    stats = session.transcript.prune_oversized_images(
                        max_bytes=max_bytes,
                    )
                    if stats.changed:
                        ctx.consecutive_errors = 0
                        ctx.state = RunnerState.RUNNING
                        continue

                should_continue = self._handle_provider_error(e, session, ctx)
                if not should_continue:
                    ctx.state = RunnerState.FAILED
                    return AgentResult(
                        success=False,
                        error=AgentError(
                            reason=classify_failover_reason(str(e)),
                            message=str(e),
                            retryable=e.retryable,
                            code=e.code or "provider_error",
                        ),
                        usage=self.usage.to_stats(),
                        iterations=ctx.iteration,
                    )
                ctx.state = RunnerState.RUNNING

        if ctx.state == RunnerState.COMPLETED:
            return AgentResult(
                success=True,
                response=final_response,
                usage=self.usage.to_stats(),
                iterations=ctx.iteration,
            )
        elif ctx.iteration >= max_iterations:
            logger.warning(f"Agent reached max iterations ({max_iterations})")
            return AgentResult(
                success=False,
                response=final_response,
                error=AgentError(
                    reason="unknown",
                    message=f"Reached maximum iterations ({max_iterations})",
                    retryable=True,
                    code="max_iterations",
                ),
                usage=self.usage.to_stats(),
                iterations=ctx.iteration,
            )
        else:
            return AgentResult(
                success=False,
                error=AgentError(
                    reason="unknown",
                    message="Agent loop exited unexpectedly",
                    retryable=False,
                ),
                usage=self.usage.to_stats(),
                iterations=ctx.iteration,
            )

    def _call_provider(self, session: Session) -> ProviderResponse:
        """Make a completion call to the provider."""
        provider = (
            self.fallback_chain.current if self.fallback_chain else self.provider
        )
        limits = media_limits(provider)
        session.transcript.max_image_tokens = limits.image_tokens
        session.transcript.fit_images_to_dim(limits.image_px)
        session.transcript.place_note()

        tool_defs = None
        if self.tool_registry and len(self.tool_registry) > 0:
            tool_defs = self.tool_registry.list_definitions()

        return provider.complete(
            messages=session.get_messages(),
            tools=tool_defs,
            system_prompt=session.system_prompt,
            max_tokens=self.config.max_tokens_per_turn,
        )

    def _handle_tool_calls(
        self,
        session: Session,
        tool_calls: list,
        ctx: RunnerContext,
    ) -> None:
        """Execute tool calls and add results to session."""
        for tc in tool_calls:
            tool_call = ToolCall(
                id=tc.id,
                name=tc.name,
                arguments=tc.arguments,
            )

            if self.on_tool_call:
                result_content = self.on_tool_call(tool_call)
                if result_content is None:
                    result_content = f"Tool {tc.name} not found"
                    is_error = True
                else:
                    is_error = False
            elif self.tool_registry and tc.name in self.tool_registry:
                result = self.tool_registry.execute_sync(tool_call)
                result_content = result.content
                is_error = result.is_error
            else:
                result_content = f"Unknown tool: {tc.name}"
                is_error = True

            if isinstance(result_content, str):
                dynamic_budget = self._compute_truncation_budget(session)
                truncated_content, was_truncated = self.truncator.truncate_if_needed(
                    result_content, max_tokens=dynamic_budget, tool_name=tc.name
                )
                if was_truncated:
                    ctx.tool_results_truncated += 1
                    session_tokens = session.estimate_tokens()
                    logger.info(
                        "Truncated tool result for %s (budget=%dk, context_window=%dk, session=%dk)",
                        tc.name, dynamic_budget // 1000,
                        self.provider.context_window // 1000, session_tokens // 1000,
                    )
                result_content = truncated_content

            session.add_tool_result(tc.id, result_content, is_error=is_error)

    def _handle_provider_error(
        self,
        error: ProviderError,
        session: Session,
        ctx: RunnerContext,
    ) -> bool:
        """Handle provider errors with appropriate recovery."""
        ctx.consecutive_errors += 1
        ctx.last_error = error

        reason = classify_failover_reason(str(error))
        ctx.last_failover_reason = reason

        logger.warning(
            f"Provider error (attempt {ctx.consecutive_errors}): "
            f"{error} (reason: {reason})"
        )

        if is_context_overflow_error(str(error)) or isinstance(error, ContextOverflowError):
            return self._handle_overflow_cascade(session, ctx)

        if not is_retryable_error(str(error)) and not error.retryable:
            logger.error(f"Non-retryable error: {error}")
            return False

        if reason in ("auth", "rate_limit", "billing") and self.auth_manager:
            if self.auth_manager.advance():
                logger.info(f"Rotated to new auth profile: {self.auth_manager.current.id}")
                if ctx.last_failover_reason:
                    self.auth_manager.mark_cooldown(
                        self.auth_manager.current.id,
                        ctx.last_failover_reason,
                    )
                return True

        if self.fallback_chain:
            if self.fallback_chain.advance():
                logger.info(
                    f"Fell back to: {self.fallback_chain.current.name}/"
                    f"{self.fallback_chain.current.model_id}"
                )
                return True

        if ctx.consecutive_errors >= self.config.max_consecutive_errors:
            logger.error(
                f"Too many consecutive errors ({ctx.consecutive_errors})"
            )
            return False

        return True

    def _handle_overflow_cascade(
        self,
        session: Session,
        ctx: RunnerContext,
    ) -> bool:
        """Handle context overflow with three-tier cascade.

        Same order as the async path: image-byte elision first (cheap,
        no LLM call), then text summarization, then fallback chain
        advance. See the async ``_handle_overflow_cascade`` docstring
        for the rationale.
        """
        logger.warning(
            f"Context overflow detected - attempting summarization "
            f"(attempt {ctx.compaction_attempts + 1}/{self.config.max_compaction_attempts})"
        )

        if ctx.compaction_attempts >= self.config.max_compaction_attempts:
            logger.error("Exhausted compaction attempts")
            return False

        # Tier 1 — image-byte elision before paying for summarization.
        try:
            image_prune = session.transcript.prune_cumulative_image_payload(
                target_bytes=4 * 1024 * 1024,
            )
        except Exception:  # noqa: BLE001
            logger.exception("image elision raised")
            image_prune = None
        if image_prune is not None:
            elided = image_prune.images_before - image_prune.images_after
            if elided > 0:
                logger.warning(
                    "Pruned %d oldest image block(s) to free payload "
                    "(images: %d → %d) — retrying without summarization",
                    elided,
                    image_prune.images_before,
                    image_prune.images_after,
                )
                ctx.consecutive_errors = 0
                return True

        ctx.state = RunnerState.COMPACTING
        result = self._attempt_compaction(session, ctx)
        ctx.state = RunnerState.RECOVERING

        if result.success:
            logger.warning(
                f"Summarization complete: {result.tokens_before:,} -> "
                f"{result.tokens_after:,} tokens ({result.entries_removed} entries summarized)"
            )
            return True

        if self.fallback_chain and self.fallback_chain.advance():
            logger.warning(
                f"Summarization failed ({result.error}), falling back to: "
                f"{self.fallback_chain.current.name}/{self.fallback_chain.current.model_id}"
            )
            return True

        if ctx.compaction_attempts < self.config.max_compaction_attempts:
            logger.warning(f"Summarization failed: {result.error}, will retry")
            return True

        return False

    def _attempt_compaction(
        self,
        session: Session,
        ctx: RunnerContext,
    ) -> CompactionResult:
        """Attempt context compaction with anti-thrash protection.

        Skips compaction when the last 2 attempts each saved < 10% — the
        agent is in a loop where compaction can't free meaningful space
        and the right action is to halt with a clear signal rather than
        burn API calls on summaries that don't help.
        """
        if ctx.ineffective_compaction_count >= 2:
            tokens = session.estimate_tokens()
            logger.warning(
                "Compaction skipped — last %d attempts each saved <10%% "
                "(thrash detector tripped) | session=%s",
                ctx.ineffective_compaction_count, session.id,
            )
            # Surface to the telemetry stream so the metrics dashboard
            # can count thrash-skip events. A sub-agent's session names its
            # profile and parent in its metadata; a root session's names
            # neither, as the bridge's rows say.
            try:
                from bridge.compaction_telemetry import append_telemetry  # type: ignore[import-not-found]

                provider = self.fallback_chain.current if self.fallback_chain else self.provider
                append_telemetry({
                    "type": "compaction_event",
                    "session_id": session.id,
                    "agent_type": session.metadata.get("agent_type"),
                    "parent_session_id": session.metadata.get("parent_session_id"),
                    "model": provider.model_id,
                    "subtype": "thrash_skip",
                    "mechanism": "thrash_skip",
                    "trigger": "thrash_detector",
                    "tokens_before": tokens,
                    "tokens_after": tokens,
                    "ineffective_run": ctx.ineffective_compaction_count,
                })
            except Exception:  # noqa: BLE001
                pass
            return CompactionResult(
                success=False,
                summary=None,
                tokens_before=tokens,
                tokens_after=tokens,
                error=(
                    f"Compaction thrash detected ({ctx.ineffective_compaction_count} "
                    f"ineffective compactions in a row). Recommend starting a fresh "
                    f"session or branching from an earlier message."
                ),
            )

        ctx.compaction_attempts += 1
        session.compaction_count += 1

        try:
            # Thread the runner's on_llm_call hook into the compactor so
            # the summarizer's input/output tokens land in the dashboard
            # tagged as compaction overhead (Gap 4). Without this the
            # summarizer call goes straight to provider.complete() and
            # bypasses every measurement we have — its cost would be
            # invisible.
            def _on_sum_call(payload: dict[str, Any]) -> None:
                if self.on_llm_call is None:
                    return
                try:
                    self.on_llm_call({
                        "provider": payload.get("provider", "unknown"),
                        "model": payload.get("model", "unknown"),
                        "duration_ms": payload.get("duration_ms", 0),
                        "streaming": False,
                        "input_tokens": payload.get("input_tokens", 0),
                        "output_tokens": payload.get("output_tokens", 0),
                        "cache_read_tokens": payload.get("cache_read_tokens", 0),
                        "cache_write_tokens": payload.get("cache_write_tokens", 0),
                        "reasoning_tokens": payload.get("reasoning_tokens", 0),
                        "stop_reason": "end_turn",
                        "tool_calls": 0,
                        "thinking_blocks": 0,
                        "error": None,
                        "call_kind": payload.get("call_kind", "summarizer"),
                        "iterative": payload.get("iterative", False),
                    })
                except Exception:  # noqa: BLE001
                    logger.exception("forwarding summarizer call to on_llm_call failed")

            _ground_truth = None
            _gct = getattr(self, "get_compaction_ground_truth", None)
            if _gct is not None:
                try:
                    _ground_truth = _gct()
                except Exception:  # noqa: BLE001
                    _ground_truth = None
            _wm_state = None
            _gws = getattr(self, "get_working_memory_state", None)
            if _gws is not None:
                try:
                    _wm_state = _gws()
                except Exception:  # noqa: BLE001
                    _wm_state = None
            result = self.compaction.compact(
                session.transcript,
                self.provider,
                on_summarizer_call=_on_sum_call,
                ground_truth=_ground_truth,
                on_working_memory_upserts=getattr(self, "apply_working_memory_upserts", None),
                working_memory_state=_wm_state,
            )
            # Track savings for the thrash detector. <10% savings on
            # this attempt counts toward the cooldown counter.
            if result.success and result.tokens_before > 0:
                savings_pct = (
                    (result.tokens_before - result.tokens_after)
                    / result.tokens_before * 100
                )
                ctx.last_compaction_savings_pct = savings_pct
                if savings_pct < 10:
                    ctx.ineffective_compaction_count += 1
                else:
                    ctx.ineffective_compaction_count = 0
            return result
        except Exception as e:
            logger.error(f"Compaction failed with exception: {e}")
            return CompactionResult(
                success=False,
                summary=None,
                tokens_before=session.estimate_tokens(),
                tokens_after=session.estimate_tokens(),
                error=str(e),
            )

    def _handle_context_pressure(self, session: Session, ctx: RunnerContext) -> None:
        """Handle context pressure using REAL token count from API response."""
        context_window = self.provider.context_window
        used_tokens = self.usage.effective_context_tokens()
        usage_fraction = used_tokens / max(1, context_window - self.config.max_tokens_per_turn)

        if usage_fraction > CONTEXT_COMPACTION_THRESHOLD:
            ctx.state = RunnerState.COMPACTING
            compaction_result = self._attempt_compaction(session, ctx)
            if not compaction_result.success:
                logger.warning("Compaction failed under context pressure | session=%s", session.id)
            ctx.state = RunnerState.RUNNING

    def _probe_primary(self) -> None:
        """Probe the primary provider to check if it's available."""
        if not self.fallback_chain:
            return

        try:
            primary = self.fallback_chain.primary
            primary.complete(
                messages=[Message(role="user", content="ping")],
                max_tokens=PRIMARY_PROBE_MAX_TOKENS,
            )
            logger.info("Primary provider probe succeeded, resetting")
            self.fallback_chain.reset_to_primary()
        except ProviderError:
            logger.debug("Primary provider still unavailable")


# ============================================================================
# Stream Callback Types
# ============================================================================

StreamCallback = Callable[[StreamEvent], None]
"""Callback for stream events (sync)."""

AsyncStreamCallback = Callable[[StreamEvent], Awaitable[None]]
"""Callback for stream events (async)."""

SystemEventCallback = Callable[[SystemEvent], None]
"""Callback for system events (compaction, truncation, etc.)."""

AsyncSystemEventCallback = Callable[[SystemEvent], Awaitable[None]]
"""Callback for system events (async)."""


# ============================================================================
# Async Agent Runner
# ============================================================================

@dataclass(frozen=True)
class ContextOutlook:
    """What the next request will meet: the prompt size the runner acts
    on, the window left for input, whether it will wait for a summary,
    and whether the provider still holds the last prompt in its cache. The
    Slack gateway reads it to say something true about a slow reply."""

    used_tokens: int
    effective_window: int
    will_compact: bool
    prompt_cached: bool

    @property
    def fraction(self) -> float:
        if self.effective_window <= 0:
            return 0.0
        return self.used_tokens / self.effective_window


class AsyncAgentRunner:
    """
    Async agent runner with streaming support.

    Extends the sync AgentRunner with async/await operations and
    streaming callbacks for real-time output.
    """

    def __init__(
        self,
        provider: Any,  # ModelProvider with async methods
        config: AgentConfig | None = None,
        *,
        auth_manager: AuthProfileManager | None = None,
        fallback_chain: ModelFallbackChain | None = None,
        compaction_strategy: CompactionStrategy | None = None,
        tool_registry: ToolRegistry | None = None,
        on_tool_call: Callable[[ToolCall], str | None] | None = None,
        async_tool_call: Callable[[ToolCall], Awaitable[str | None]] | None = None,
        on_stream: StreamCallback | AsyncStreamCallback | None = None,
        on_system_event: SystemEventCallback | AsyncSystemEventCallback | None = None,
        on_llm_call: Callable[[dict[str, Any]], None] | None = None,
        on_tool_metric: Callable[[dict[str, Any]], None] | None = None,
        thinking: ThinkingConfig | None = None,
        on_pre_iteration: Callable[[Any, int], Awaitable[None]] | None = None,
        # Domain-specific system-reminder source. The bridge wires this
        # to supply (e.g.) stale-task reminders that ride alongside the
        # runner-managed context-pressure note. Called once per provider
        # request; returns a list of `<system-reminder>` blocks to append
        # to the trailing user message. Empty list = nothing to add.
        # Errors are swallowed so a bad callback can't break the runner.
        get_extra_system_reminders: Callable[[], list[str]] | None = None,
        # Optional provider of a deterministic "confirmed actions" string
        # (the action ledger) seeded into the summarizer so a runtime-forced
        # compaction can't drop the agent's own write-actions. Returns None
        # when unavailable. Kept as a plain-string callback so the engine
        # stays ignorant of the bridge's ledger.
        get_compaction_ground_truth: Callable[[], str | None] | None = None,
        # Optional sink for the structured working memory produced by
        # compaction's dedicated extraction call (Call B). Receives the full
        # ``{summary, actions_completed, entities}`` dict (or None); the bridge
        # folds it into the session's working memory. Engine stays ignorant of
        # the bridge store — it just forwards the result.
        apply_working_memory_upserts: Callable[[dict[str, Any] | None], None] | None = None,
        # Optional provider of the session's CURRENT working-memory state as a
        # rendered string, fed to compaction's extraction call (Call B) so it
        # updates/extends the existing memory rather than re-deriving it.
        # Returns None when unavailable.
        get_working_memory_state: Callable[[], str | None] | None = None,
        # Whether input the pre-iteration hook would inject is waiting
        # (an operator follow-up, a sub-agent memo, an inter-agent
        # message). Checked when the model ends its turn: if something
        # arrived while the final response streamed, the loop runs one
        # more iteration so the hook can slide it in, instead of the
        # turn ending with the message unread.
        has_pending_input: Callable[[], bool] | None = None,
        # Between turns, re-read the cached prompt just before the provider's
        # cache expires, so a reply after a short pause still finds it (see
        # _keep_cache_warm). For sessions a person replies to; a sub-agent's
        # calls come seconds apart.
        keep_cache_warm: bool = False,
    ):
        self.provider = provider
        self.config = config or AgentConfig()
        self.auth_manager = auth_manager
        self.fallback_chain = fallback_chain
        self.compaction = compaction_strategy or NoOpCompaction()
        self.tool_registry = tool_registry or ToolRegistry()
        self.on_tool_call = on_tool_call
        self.async_tool_call = async_tool_call
        self.on_stream = on_stream
        self.on_system_event = on_system_event
        self.on_llm_call = on_llm_call
        self.on_tool_metric = on_tool_metric
        self.thinking = thinking or ThinkingConfig()
        # Pre-iteration hook: invoked at the top of every iteration in
        # the async loop, BEFORE _ensure_context_room and BEFORE the
        # provider call. Bridge wires this to drain the session's inbox
        # and prepend incoming messages as attributed user turns.
        # Signature: async (session, iteration_index) -> None
        self.on_pre_iteration = on_pre_iteration
        self.has_pending_input = has_pending_input
        # Mid-turn interrupt (see request_interrupt). The event is created
        # lazily so the runner can be constructed outside a running loop.
        self._interrupt: asyncio.Event | None = None
        # True from the start of run() until it returns. The bridge reads
        # it to decide whether a follow-up can be slid into this turn or
        # has to start a new one.
        self.turn_active: bool = False
        # What the most recent interrupt cut short, for the hook that
        # injects the message that caused it: {"phase": "llm"|"tools",
        # "partial_chars": int, "tools": [names]}. Consumed (reset to
        # None) by consume_interrupt_note().
        self._last_interrupt: dict[str, Any] | None = None
        # The same, for a turn the operator STOPPED (task cancelled):
        # consumed by the bridge so the next turn can be told. The text a
        # stopped stream had produced is kept in the transcript — the
        # operator read it, so the model should remember writing it.
        self._stop_note: dict[str, Any] | None = None
        self._stream_partial: list[str] = []
        # A streamed attempt failed after showing something. The next
        # attempt (a retry) first tells listeners to drop it: see
        # _call_provider_stream.
        self._stream_needs_reset = False

        # Tool result truncator
        self.truncator = ToolResultTruncator(self.config)

        # Usage tracking
        self.usage = UsageAccumulator()
        # Live iteration count — readable after a cancel/fail so callers
        # (e.g. sub_agent_tool's cancellation paths) can attribute partial
        # work to the agent before the AgentResult was produced.
        self.current_iteration: int = 0
        # Pressure-band crossing detector for Channel 3 (mid-stream
        # advisory). Tracks the band as observed at the start of the
        # *current* turn so that mid-turn tool-result wrappers can
        # decide whether the band escalated *during* the turn. Use
        # ``None`` as the "not yet recorded this turn" sentinel; ``0``
        # is a valid band (clean) and would conflate uninitialized
        # with "actually-clean" if used as the sentinel.
        self._turn_start_pressure_band: int | None = None
        self._channel3_advisory_pending: str = ""
        # User messages that already carry their reminder block, by id(). The
        # value holds the message so its id can't be reused while listed.
        # Cleared at the start of every run; only that run's retries need it.
        self._reminder_tailed: dict[int, Message] = {}
        self.get_extra_system_reminders = get_extra_system_reminders
        self.get_compaction_ground_truth = get_compaction_ground_truth
        self.apply_working_memory_upserts = apply_working_memory_upserts
        self.get_working_memory_state = get_working_memory_state
        # The last call's prompt, so a summary can continue it while it is
        # still cached. Every caller of this compactor gets that: the runner's
        # own compactions, the agent's summarize_context, a manual compact.
        self._sent_prompt: _SentPrompt | None = None
        # The summary being written in the background, if any.
        self._pending: _PendingSummary | None = None
        # After one failed: the context size from which the next may start.
        self._no_summary_below = 0
        # Why one is wanted whatever the size (see summarize_after_reply).
        self._summary_wanted: str | None = None
        # The session this runner serves, so that a compaction before its first
        # call (a restore, a manual one) can read the conversation itself too.
        self.current_session: Session | None = None
        # The provider refused the prompt as too large (see summary_prompt).
        self._prompt_refused = False
        if hasattr(self.compaction, "prompt_source"):
            self.compaction.prompt_source = self.summary_prompt
        if self._writes_in_background():
            # The agent's summarize_context finds it on the compactor.
            self.compaction.in_background = self.summarize_in_background
        self.keep_cache_warm = keep_cache_warm
        self._cache_keeper: asyncio.Future | None = None
        # The transcript a compaction between turns or a restore left, as
        # (session, message count, signature): see mark_context_compacted.
        self._compacted_prompt: tuple[Session, int, int] | None = None
        # (last sent prompt, newest compaction id) when the measure was last
        # set from a compaction: see _remeasure_after_compaction.
        self._remeasured: tuple[_SentPrompt | None, str | None] | None = None

    def _compute_truncation_budget(self, session: Session) -> int:
        """Compute a context-aware token budget for truncating a tool result."""
        tool_defs = self.tool_registry.list_definitions()
        session.tool_tokens = self.truncator.estimate_tool_definition_tokens(tool_defs)

        budget = self.truncator.compute_dynamic_budget(
            context_window=self.provider.context_window,
            session_tokens=session.estimate_tokens(),
        )
        return budget

    async def _emit_system_event(self, event: SystemEvent) -> None:
        """Emit a system event to the callback if registered."""
        if self.on_system_event:
            result = self.on_system_event(event)
            if asyncio.iscoroutine(result):
                await result

    # ------------------------------------------------------------------
    # Mid-turn interrupts
    # ------------------------------------------------------------------

    def request_interrupt(self) -> bool:
        """Cut the in-flight provider call or tool batch short.

        The loop then reaches its next iteration boundary right away, where
        ``on_pre_iteration`` injects whatever the caller queued (the caller
        pushes the message first, then interrupts). Streamed text is kept;
        tools that were running are stopped and get an ``[interrupted]``
        result, tools that had not started get ``[not run]``.

        Returns False when no turn is running — there is nothing to cut, and
        the caller has to start a turn instead.
        """
        if not self.turn_active:
            return False
        if self._interrupt is None:
            self._interrupt = asyncio.Event()
        self._interrupt.set()
        return True

    def consume_interrupt_note(self) -> dict[str, Any] | None:
        """Return and clear what the last interrupt cut short (or None)."""
        note, self._last_interrupt = self._last_interrupt, None
        return note

    def consume_stop_note(self) -> dict[str, Any] | None:
        """Return and clear what the operator's stop cut short (or None)."""
        note, self._stop_note = self._stop_note, None
        return note

    def _pending_input(self) -> bool:
        if self.has_pending_input is None:
            return False
        try:
            return bool(self.has_pending_input())
        except Exception:  # noqa: BLE001
            logger.exception("has_pending_input hook raised")
            return False

    def _tool_yields(self, name: str) -> bool:
        """Whether a tool steps aside on its own when the operator cuts in
        (``yields_on_interrupt``), so it deserves a grace period instead of
        an immediate cancel."""
        registry = self.tool_registry
        try:
            tool = registry.get(name) if registry is not None else None
        except Exception:  # noqa: BLE001
            tool = None
        return bool(getattr(tool, "yields_on_interrupt", False))

    async def _race_interrupt(
        self, aw: Awaitable[Any], *, grace_s: float = 0.0,
    ) -> tuple[bool, Any]:
        """Await ``aw`` unless request_interrupt() fires first.

        Returns ``(interrupted, result)``. On interrupt the work is cancelled
        and awaited, so nothing keeps running behind the loop's back. When
        the work finishes at the same moment the interrupt lands, the result
        wins — throwing away a completed response helps nobody. Exceptions
        from ``aw`` propagate unchanged.

        ``grace_s``: on interrupt, give the work that long to finish on its
        own first (a tool that steps aside by itself); its result then
        counts as a normal completion.
        """
        current = asyncio.current_task()
        baseline = current.cancelling() if current is not None else 0
        task = asyncio.ensure_future(aw)
        if self._interrupt is None:
            self._interrupt = asyncio.Event()
        if self._interrupt.is_set():
            task.cancel()
            await _reap(task, baseline)
            return True, None
        waiter = asyncio.ensure_future(self._interrupt.wait())
        try:
            done, _ = await asyncio.wait(
                {task, waiter}, return_when=asyncio.FIRST_COMPLETED,
            )
        except asyncio.CancelledError:
            # The whole turn was cancelled (operator stop). asyncio.wait
            # does not cancel what it waits on, so do it here.
            task.cancel()
            waiter.cancel()
            await _reap(task, None)
            await _reap(waiter, None)
            raise
        if task in done:
            waiter.cancel()
            await _reap(waiter, baseline)
            return False, task.result()
        if grace_s > 0:
            try:
                done, _ = await asyncio.wait({task}, timeout=grace_s)
            except asyncio.CancelledError:
                task.cancel()
                await _reap(task, None)
                raise
            if task in done:
                return False, task.result()
        task.cancel()
        await _reap(task, baseline)
        return True, None

    def _interrupt_pending(self) -> bool:
        return self._interrupt is not None and self._interrupt.is_set()

    async def run(
        self,
        session: Session,
        user_message: str | list[ContentBlock],
        *,
        stop_condition: StopCondition | None = None,
        stream: bool = True,
    ) -> AgentResult:
        """Run the agent loop asynchronously."""
        self.turn_active = True
        self.stop_keeping_cache()
        self._stop_note = None
        self._stream_partial = []
        self._stream_needs_reset = False
        try:
            result = await self._run(
                session, user_message, stop_condition=stop_condition, stream=stream,
            )
            if not self.keep_cache_warm:
                await self._drop_pending(session, "the run ended before it was needed")
            elif result.success:
                # The best time for one: nobody waits for the agent.
                await self._start_summary_if_due(session, self._run_ctx)
            return result
        except asyncio.CancelledError:
            # The operator stopped the turn. Keep what the model had already
            # said (only text — an unfinished tool call or unsigned thinking
            # can't be replayed), and note what was cut for the next turn.
            partial = "".join(self._stream_partial)
            if partial.strip():
                try:
                    session.add_assistant_message(partial)
                except Exception:  # noqa: BLE001
                    logger.exception("could not keep the stopped reply")
                self._stop_note = {"phase": "llm", "partial_chars": len(partial.strip())}
            elif self._stop_note is None:
                self._stop_note = {"phase": "other"}
            raise
        finally:
            self.turn_active = False
            if self._interrupt is not None:
                self._interrupt.clear()
            if not self.keep_cache_warm:
                self.drop_summary()
            elif self._pending is not None and self._pending.work.done():
                # It came during the turn's last reply: no request follows
                # that would put it in.
                self._summary_written(self._pending)
            self._keep_cache_after_turn(session)

    # ------------------------------------------------------------------
    # Keeping the prompt cached between turns
    # ------------------------------------------------------------------

    def stop_keeping_cache(self) -> None:
        """Cancel a pending keep-alive (a turn starts, or the runner is dropped)."""
        task, self._cache_keeper = self._cache_keeper, None
        if task is not None and not task.done():
            task.cancel()

    def _keep_cache_after_turn(self, session: Session) -> None:
        provider = self._sent_prompt.provider if self._sent_prompt else None
        if not self.keep_cache_warm or not hasattr(provider, "keep_prompt_cached"):
            return
        self.stop_keeping_cache()
        self._cache_keeper = asyncio.ensure_future(self._keep_cache_warm(session))

    async def _keep_cache_warm(self, session: Session) -> None:
        """While no turn runs, re-read the cached prompt just before it
        expires, at most CACHE_KEEPALIVE_PINGS times.

        Anthropic keeps a prompt 5 minutes after its last use. A reply after a
        longer pause wrote the whole conversation again at 1.25x the input
        rate; a keep-alive reads it at 0.1x and writes only the turn's last
        reply. Measured alternatives were worse: an hour-long lifetime doubles
        the price of every write within a turn, and a 1-hour breakpoint can't
        reuse the 5-minute entries, so it can't be switched on at a pause.
        """
        try:
            for _ in range(CACHE_KEEPALIVE_PINGS):
                sent = self._sent_prompt
                ttl = getattr(sent.provider, "prompt_cache_ttl_s", None) if sent else None
                if not ttl:
                    return
                await asyncio.sleep(max(0.0, sent.sent_at + ttl - CACHE_KEEPALIVE_LEAD_S - time.monotonic()))
                if self.turn_active or self._sent_prompt is not sent:
                    return
                found = self._cached_prompt(session)
                if found is None:
                    return
                provider, messages, tools = found
                # Nothing but the turn's last reply may follow the cached
                # prompt (after the first keep-alive, the prompt ends with it).
                after = messages[sent.message_count:]
                last = messages[-1]
                if last.role != "assistant" or last.tool_calls or len(after) > 1:
                    return
                start, started_at = time.perf_counter(), time.monotonic()
                response = await provider.keep_prompt_cached(
                    messages, tools=tools, system_prompt=sent.system_prompt, thinking=sent.thinking,
                )
                if response is None:
                    return
                self._notify_llm_call(
                    provider, start, streaming=False, response=response, error=None,
                    call_kind="cache_keepalive",
                )
                if self.turn_active or self._sent_prompt is not sent:
                    return
                self._sent_prompt = self._record_prompt(
                    session, provider, messages, tools, sent.thinking, sent_at=started_at,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.info("cache keep-alive failed | session=%s", session.id, exc_info=True)

    async def _run(
        self,
        session: Session,
        user_message: str | list[ContentBlock],
        *,
        stop_condition: StopCondition | None,
        stream: bool,
    ) -> AgentResult:
        self.current_session = session
        ctx = RunnerContext(state=RunnerState.RUNNING)
        # The pressure notes read its price_step_off (_price_step_pressure).
        self._run_ctx = ctx
        stop = stop_condition or StopCondition()

        num_profiles = len(self.auth_manager.profiles) if self.auth_manager else 1
        max_iterations = stop.max_iterations or self.config.compute_max_iterations(num_profiles)

        # Propagate session ID to provider for log correlation
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        if hasattr(provider, "session_id"):
            provider.session_id = session.id

        logger.info(
            "Starting agent run | session=%s | max_iterations=%s | streaming=%s | model=%s",
            session.id, _fmt_cap(max_iterations), stream,
            getattr(provider, "model_id", "unknown"),
        )

        # The last call's size measures the context until this turn's first
        # call reports. Zeroed here, every turn's first call read 0%: it went
        # out without the pressure note, a reply past 55% raised a crossing
        # "from band 0", and the pre-request check fell back to the tokenizer
        # estimate. A transcript rewritten since that call (an edit, a
        # delete) starts from zero. After a compaction between turns or a
        # restore the size it left stands, while the transcript starts with
        # what it left.
        if self._continues_sent_prompt(session) or self._continues_compacted(session):
            self.usage.start_turn()
        else:
            self.usage.reset()
        self._compacted_prompt = None
        self._reminder_tailed = {}
        session.add_user_message(user_message)

        try:
            return await self._run_loop(session, ctx, stop, max_iterations, stream)
        except Exception as e:
            logger.exception("Unexpected error in agent run | session=%s: %s", session.id, e)
            ctx.state = RunnerState.FAILED
            usage_stats = self.usage.to_stats()
            return AgentResult(
                success=False,
                error=AgentError(
                    reason="unknown",
                    message=str(e),
                    retryable=False,
                    code="unexpected_error",
                ),
                usage=usage_stats,
                iterations=ctx.iteration,
            )

    async def _run_loop(
        self,
        session: Session,
        ctx: RunnerContext,
        stop: StopCondition,
        max_iterations: int,
        stream: bool,
    ) -> AgentResult:
        """Main async agent loop with streaming."""
        final_response: str = ""
        pre_verification_response: str = ""
        # Replies that ended a step but not the turn, because input arrived
        # as they finished; they are part of this turn's answer too.
        extended_response: str = ""
        last_stop_reason: str | None = None

        while ctx.iteration < max_iterations and ctx.state == RunnerState.RUNNING:
            ctx.iteration += 1
            self.current_iteration = ctx.iteration
            # Reset the Channel 3 start-of-turn band snapshot. Each
            # iteration is a fresh "turn" for the purposes of detecting
            # mid-turn pressure escalation.
            self.reset_turn_pressure_state()
            logger.info(
                "Agent iteration %d/%s | session=%s",
                ctx.iteration, _fmt_cap(max_iterations), session.id,
            )

            # An interrupt exists to get a queued message in front of the
            # model; this is the boundary where that happens, so it is
            # spent. Cleared BEFORE the drain: a message pushed after the
            # drain re-arms it and cuts the upcoming call short, which is
            # what it should do — that message was not injected yet.
            if self._interrupt is not None:
                self._interrupt.clear()

            # Pre-iteration hook: lets the bridge drain the session's
            # inbox and prepend any new operator/agent messages as
            # attributed user turns before this iteration's LLM call.
            # Runs even on iteration 1 — a force-message can arrive
            # before the first provider call.
            if self.on_pre_iteration is not None:
                try:
                    await self.on_pre_iteration(session, ctx.iteration)
                except Exception:
                    logger.exception("on_pre_iteration hook raised")

            try:
                # Pre-request safety check: compact BEFORE sending
                await self._ensure_context_room(session, ctx)

                try:
                    if stream:
                        response = await self._call_provider_stream(session)
                    else:
                        response = await self._call_provider_async(session)
                except TurnInterrupted as ti:
                    # Keep what already streamed — the operator read it and
                    # is replying to it. Only when there IS input to inject
                    # next, though: a transcript that ends on an assistant
                    # message is a prefill, which the 4.6+/Fable models 400.
                    partial = ti.partial_text
                    pending = self._pending_input()
                    if partial.strip() and pending:
                        session.add_assistant_message(partial)
                    self._last_interrupt = {
                        "phase": "llm",
                        "partial_chars": len(partial.strip()) if pending else 0,
                        "tools": [],
                    }
                    logger.info(
                        "Provider call interrupted for injected input "
                        "(%d chars streamed) | session=%s",
                        len(partial), session.id,
                    )
                    await self._emit_system_event(SystemEvent(
                        type="turn_interrupted",
                        message="Stopped mid-response to take your message",
                        details={"phase": "llm", "partial_chars": len(partial)},
                    ))
                    continue

                last_stop_reason = response.stop_reason
                # Channel 3 (mid-stream advisory): now that usage is
                # updated and the band is current, see if pressure
                # crossed mid-turn so the next tool result wrapper can
                # surface the advisory. Compaction itself waits for the
                # next request's _ensure_context_room, where the reply and
                # its tool results are in the transcript and the summary
                # can continue the cached prompt.
                self.mark_channel3_crossing()

                ctx.consecutive_errors = 0
                ctx.last_error = None

                # Safety-classifier refusal (HTTP 200, stop_reason="refusal";
                # Fable-class models — server-side fallbacks in the provider
                # rescue most of these, so reaching here means the whole
                # chain refused). Handled BEFORE the assistant message is
                # committed: per Anthropic guidance the partial output of a
                # mid-stream refusal must be discarded, and committing it is
                # what used to poison the transcript (truncated/empty
                # assistant turns → assistant-prefill 400s and
                # whitespace-only text blocks on every subsequent call).
                if response.stop_reason == "refusal":
                    refusal_msg, refusal_info = _describe_refusal(response)
                    logger.error(
                        "Model refusal | session=%s | model=%s | %s",
                        session.id, response.model, refusal_msg,
                    )
                    ctx.state = RunnerState.FAILED
                    return AgentResult(
                        success=False,
                        error=AgentError(
                            reason="refusal",
                            message=refusal_msg,
                            retryable=False,
                            model=response.model,
                            code="refusal",
                        ),
                        usage=self.usage.to_stats(),
                        iterations=ctx.iteration,
                        metadata={"refusal": refusal_info},
                        stop_reason="refusal",
                    )

                if response.tool_calls:
                    tool_calls_for_message = [
                        ToolCall(
                            id=tc.id,
                            name=tc.name,
                            arguments=tc.arguments,
                            provider_kind=getattr(tc, "provider_kind", None),
                            provider_data=getattr(tc, "provider_data", {}) or {},
                        )
                        for tc in response.tool_calls
                    ]

                    session.add_assistant_message(
                        response.content,
                        tool_calls=tool_calls_for_message,
                        thinking_blocks=response.thinking_blocks,
                        input_tokens=response.usage.input_tokens if response.usage else 0,
                        output_tokens=response.usage.output_tokens if response.usage else 0,
                        cache_read_tokens=getattr(response.usage, "cache_read_tokens", 0) or 0,
                        cache_write_tokens=getattr(response.usage, "cache_write_tokens", 0) or 0,
                    )

                    if response.stop_reason == "max_tokens":
                        logger.warning(
                            "Tool call may be truncated: stop_reason=max_tokens | session=%s",
                            session.id,
                        )
                        tool_names = [tc.name for tc in response.tool_calls]
                        await self._emit_system_event(SystemEvent(
                            type="tool_truncation",
                            message=f"Tool call truncated (hit output limit): {', '.join(tool_names)}",
                            details={"tool_names": tool_names},
                        ))
                        for tc in response.tool_calls:
                            truncation_msg = (
                                "Error: Your tool call was truncated due to output token limits. "
                                "The tool arguments were incomplete. For large content, use "
                                "edit_file with incremental changes instead of write_file with "
                                "the entire content at once."
                            )
                            session.add_tool_result(tc.id, truncation_msg, is_error=True)
                        continue

                    await self._start_summary_if_due(session, ctx)

                    ctx.state = RunnerState.AWAITING_TOOL
                    interrupted_tools = await self._handle_tool_calls(
                        session, response.tool_calls, ctx,
                    )
                    ctx.state = RunnerState.RUNNING

                    if interrupted_tools:
                        # Every call already has a result (interrupted / not
                        # run). Skip loop detection — a cut-short batch says
                        # nothing about repetition — and go straight to the
                        # boundary where the message gets injected.
                        await self._emit_system_event(SystemEvent(
                            type="turn_interrupted",
                            message="Stopped the running tools to take your message",
                            details={
                                "phase": "tools",
                                "tools": [c["name"] for c in interrupted_tools],
                                "cut": interrupted_tools,
                            },
                        ))
                        continue

                    tracked_calls = [
                        tc for tc in response.tool_calls
                        if tc.name not in LOOP_DETECTION_EXEMPT_TOOLS
                    ]

                    if tracked_calls:
                        current_tools = tuple(sorted(tc.name for tc in tracked_calls))
                        if current_tools == ctx.last_tool_names:
                            ctx.consecutive_same_tool += 1
                        else:
                            ctx.consecutive_same_tool = 1
                            ctx.last_tool_names = current_tools

                        current_keys = tuple(sorted(
                            _call_key(tc.name, tc.arguments)
                            for tc in tracked_calls
                        ))
                        if current_keys == ctx.last_call_keys:
                            ctx.consecutive_identical_call += 1
                        else:
                            ctx.consecutive_identical_call = 1
                            ctx.last_call_keys = current_keys

                        if (
                            ctx.consecutive_identical_call >= CONSECUTIVE_IDENTICAL_CALL_THRESHOLD
                            and not ctx.loop_break_injected
                        ):
                            tool_names_str = ", ".join(
                                sorted(set(tc.name for tc in tracked_calls))
                            )
                            loop_msg = (
                                f"You have called {tool_names_str} "
                                f"{ctx.consecutive_identical_call} times in a row with "
                                f"the exact same arguments. The call already succeeded "
                                f"-- repeating it will not change the result. Move on "
                                f"to the next step."
                            )
                            logger.warning(
                                "Identical-call loop: %s x%d | session=%s",
                                tool_names_str, ctx.consecutive_identical_call,
                                getattr(session, 'session_id', '-'),
                            )
                            session.add_user_message(
                                f"{STEERING_TAG_OPEN}{loop_msg}{STEERING_TAG_CLOSE}"
                            )
                            ctx.loop_break_injected = True
                            continue

                elif (response.content or "").strip() or response.thinking_blocks:
                    session.add_assistant_message(
                        response.content,
                        thinking_blocks=response.thinking_blocks,
                        input_tokens=response.usage.input_tokens if response.usage else 0,
                        output_tokens=response.usage.output_tokens if response.usage else 0,
                        cache_read_tokens=getattr(response.usage, "cache_read_tokens", 0) or 0,
                        cache_write_tokens=getattr(response.usage, "cache_write_tokens", 0) or 0,
                    )
                else:
                    # Empty response with no tool calls and no thinking —
                    # committing it would append an empty assistant turn the
                    # API later rejects (whitespace-only text block / prefill).
                    logger.warning(
                        "Skipping transcript commit of empty assistant response "
                        "| stop=%s | session=%s",
                        response.stop_reason, session.id,
                    )

                if await self._note_lost_output(session, response, ctx):
                    continue

                if stop.should_stop(response, ctx.iteration, max_iterations):
                    if response.stop_reason == "max_tokens" and not response.tool_calls:
                        await self._emit_system_event(SystemEvent(
                            type="output_truncation",
                            message="Response truncated (hit output token limit)",
                            details={"content_length": len(response.content)},
                        ))
                        final_response = response.content
                        ctx.state = RunnerState.COMPLETED
                        break

                    # The iteration ceiling is a truncation, not a finish.
                    # Break with ctx.state still RUNNING so the post-loop
                    # `elif ctx.iteration >= max_iterations` branch reports
                    # success=False / code="max_iterations". Without this the
                    # run is indistinguishable from the model choosing to
                    # stop, and the operator sees the agent announce a plan
                    # and then go silent with no explanation.
                    if ctx.iteration >= max_iterations:
                        final_response = response.content
                        await self._emit_system_event(SystemEvent(
                            type="iteration_limit",
                            message=(
                                f"Stopped at the step limit ({max_iterations} "
                                "iterations) — the task was not finished"
                            ),
                            details={"iterations": ctx.iteration},
                        ))
                        break

                    # Turn verification before ending
                    if (
                        response.stop_reason == "end_turn"
                        and ctx.consecutive_same_tool >= VERIFICATION_CONSECUTIVE_THRESHOLD
                        and ctx.iteration >= VERIFICATION_ITERATION_THRESHOLD
                        and not ctx.verification_injected
                    ):
                        tool_names_str = ", ".join(ctx.last_tool_names) if ctx.last_tool_names else "unknown"
                        verification_msg = (
                            f"You made {ctx.consecutive_same_tool} consecutive {tool_names_str} calls. "
                            f"Before finishing, verify all items from the original task/error were addressed. "
                            f"Continue if there's remaining work, or confirm completion."
                        )
                        pre_verification_response = response.content
                        session.add_user_message(
                            f"{STEERING_TAG_OPEN}{verification_msg}{STEERING_TAG_CLOSE}"
                        )
                        ctx.verification_injected = True
                        # The nudge is a hidden message, so say it happened:
                        # the transcript shows a chip, and the reply that
                        # follows starts a new paragraph instead of running
                        # on from the one the model meant to end with.
                        await self._emit_system_event(SystemEvent(
                            type="verification_nudge",
                            message=(
                                f"Asked to check its work before finishing "
                                f"({ctx.consecutive_same_tool} {tool_names_str} calls in a row)"
                            ),
                            details={
                                "consecutive": ctx.consecutive_same_tool,
                                "tools": list(ctx.last_tool_names),
                                "iteration": ctx.iteration,
                                "prompt": verification_msg,
                            },
                        ))
                        continue

                    # Input arrived while the final response streamed (a
                    # follow-up, a sub-agent memo). Keep the turn going so
                    # the pre-iteration hook slides it in — ending here would
                    # leave it unread until something else started a turn.
                    # An end_turn response was committed above, so the next
                    # request ends on the injected user message, not on a
                    # prefill.
                    if response.stop_reason == "end_turn" and self._pending_input():
                        if (response.content or "").strip():
                            extended_response += response.content + "\n\n"
                        logger.info(
                            "Input arrived during the final response — "
                            "extending the turn | session=%s",
                            session.id,
                        )
                        await self._emit_system_event(SystemEvent(
                            type="turn_extended",
                            message="Picking up a message that arrived as the reply finished",
                            details={"iteration": ctx.iteration},
                        ))
                        continue

                    if ctx.verification_injected and pre_verification_response:
                        final_response = pre_verification_response + "\n\n" + response.content
                    else:
                        final_response = response.content
                    final_response = extended_response + final_response
                    ctx.state = RunnerState.COMPLETED
                    break

                if not response.tool_calls:
                    final_response = response.content

            except ProviderError as e:
                ctx.state = RunnerState.RECOVERING
                _err_reason = classify_failover_reason(str(e))
                _is_rate_limit = _err_reason == "rate_limit"
                _is_too_much_media = "too much media" in str(e).lower()

                # Fast mode is not enabled for this model on the org: the
                # API answered 429 "rate limit of 0 fast mode input tokens
                # per minute". It reads like a rate limit but never clears,
                # so the provider dropped the fast tier for good. Resend at
                # once at standard speed, and say so in the chat: the
                # operator chose the tier and would otherwise wait through
                # three backoffs for a "provider overloaded" verdict.
                if isinstance(e, FastModeUnavailableError) and e.retryable:
                    await self._emit_system_event(SystemEvent(
                        type="fast_mode_dropped",
                        message=(
                            f"Fast mode is not enabled for {e.model} on this "
                            "API key (the org's fast-mode quota is 0 tokens "
                            f"per minute). Continuing on {e.model} at standard "
                            f"speed and price; pick {e.model} in the model "
                            "picker to stop this notice."
                        ),
                        details={
                            "model": e.model,
                            "tierModel": e.tier_model_id,
                            "trigger": "provider_error",
                            "chatVisible": True,
                        },
                    ))
                    ctx.state = RunnerState.RUNNING
                    continue

                # An uploaded image is gone; the provider dropped the file IDs
                # this request used, so resend at once (those images inline).
                # Likewise a refusal fallback the API refused: the provider
                # dropped it. Not a reason to back off or fall back to
                # another model.
                if getattr(e, "code", None) in _RESEND_CODES and e.retryable:
                    ctx.state = RunnerState.RUNNING
                    continue

                # Per-image pixel cap (8000px, or 2000px past 20 images).
                # The pre-request fit normally prevents this; it lands when
                # the provider counts differently (Bedrock/Vertex count PDFs
                # toward the 20) or the cap changes. Shrink to the cap the
                # provider named and resend.
                if isinstance(e, ImageDimensionsTooLargeError):
                    fit = session.transcript.fit_images_to_dim(e.max_dim)
                    if fit.changed:
                        await self._emit_image_fit_event(fit, trigger="provider_error")
                        ctx.consecutive_errors = 0
                        ctx.state = RunnerState.RUNNING
                        continue

                # Per-image payload-size cap (Anthropic: 5 MB, OpenAI: 20 MB).
                # Distinct from context overflow — summarization keeps the
                # offending image in the recent tail, so we have to prune
                # the specific oversized block. Retry once the transcript
                # is rewritten; if nothing was prunable we fall through to
                # the standard error handler.
                if isinstance(e, ImagePayloadTooLargeError):
                    max_bytes = e.max_bytes or 5 * 1024 * 1024
                    stats = session.transcript.prune_oversized_images(
                        max_bytes=max_bytes,
                    )
                    if stats.changed:
                        await self._emit_system_event(SystemEvent(
                            type="media_pruning",
                            message=(
                                f"Provider rejected image payload ({stats.omitted_images} "
                                f"image{'s' if stats.omitted_images != 1 else ''} exceeded "
                                f"{max_bytes // (1024 * 1024)} MB); pruned oversized blocks and retrying."
                            ),
                            details={
                                **stats.to_details(),
                                "trigger": "provider_error",
                                "strategy": "oversized_image_prune",
                                "max_bytes": max_bytes,
                            },
                        ))
                        ctx.consecutive_errors = 0
                        ctx.state = RunnerState.RUNNING
                        continue

                if _is_too_much_media:
                    stats = session.transcript.prune_old_tool_result_images(
                        keep_recent=max(1, min(KEEP_RECENT_COMPUTER_IMAGES, 2)),
                        hard_limit=min(MAX_REQUEST_IMAGES_SAFETY, 60),
                    )
                    if stats.changed:
                        await self._emit_system_event(SystemEvent(
                            type="media_pruning",
                            message=(
                                f"Provider rejected media payload; omitted "
                                f"{stats.omitted_images} older screenshot image"
                                f"{'s' if stats.omitted_images != 1 else ''} and retrying."
                            ),
                            details={
                                **stats.to_details(),
                                "trigger": "provider_error",
                                "strategy": "recent_computer_screenshots_retry",
                            },
                        ))
                        ctx.state = RunnerState.RUNNING
                        continue

                if _is_rate_limit:
                    try:
                        await self._ensure_context_room(session, ctx)
                    except Exception as ce:  # noqa: BLE001
                        logger.debug("pre-retry compaction skipped: %s", ce)

                should_continue = await self._handle_provider_error(e, session, ctx)
                if should_continue:
                    attempt = ctx.consecutive_errors
                    if _is_rate_limit:
                        delay = min(60.0, 5.0 * (2 ** (attempt - 1)))
                    else:
                        delay = min(8.0, 0.5 * (2 ** (attempt - 1)))
                    logger.info(
                        "Retrying after provider error in %.1fs (attempt %d, reason=%s) | session=%s",
                        delay, attempt, _err_reason, session.id,
                    )
                    try:
                        await asyncio.sleep(delay)
                    except asyncio.CancelledError:
                        raise
                if not should_continue:
                    ctx.state = RunnerState.FAILED
                    usage_stats = self.usage.to_stats()
                    error_reason = classify_failover_reason(str(e))
                    return AgentResult(
                        success=False,
                        error=AgentError(
                            reason=error_reason,
                            message=str(e),
                            retryable=e.retryable,
                            code=e.code or "provider_error",
                        ),
                        usage=usage_stats,
                        iterations=ctx.iteration,
                    )
                ctx.state = RunnerState.RUNNING

        # Determine final state and build result
        usage_stats = self.usage.to_stats()

        if ctx.state == RunnerState.COMPLETED:
            result = AgentResult(
                success=True,
                response=final_response,
                usage=usage_stats,
                iterations=ctx.iteration,
                stop_reason=last_stop_reason,
            )
        elif ctx.iteration >= max_iterations:
            logger.warning("Agent reached max iterations (%d) | session=%s", max_iterations, session.id)
            result = AgentResult(
                success=False,
                response=final_response,
                error=AgentError(
                    reason="unknown",
                    message=f"Reached maximum iterations ({max_iterations})",
                    retryable=True,
                    code="max_iterations",
                ),
                usage=usage_stats,
                iterations=ctx.iteration,
            )
        else:
            logger.warning("Agent loop exited unexpectedly | session=%s", session.id)
            result = AgentResult(
                success=False,
                error=AgentError(
                    reason="unknown",
                    message="Agent loop exited unexpectedly",
                    retryable=False,
                ),
                usage=usage_stats,
                iterations=ctx.iteration,
            )

        logger.info(
            "Agent run complete | session=%s | success=%s | iterations=%d | input_tokens=%d | output_tokens=%d | cache_read=%d",
            session.id, result.success, ctx.iteration,
            usage_stats.input_tokens, usage_stats.output_tokens,
            usage_stats.cache_read_tokens,
        )
        return result

    def _request_tool_definitions(self) -> list | None:
        if self.tool_registry and len(self.tool_registry) > 0:
            return self.tool_registry.list_definitions()
        return None

    def _record_prompt(
        self,
        session: Session,
        provider: Any,
        request_messages: list[Message],
        tool_defs: list | None,
        thinking: ThinkingConfig | None,
        *,
        sent_at: float | None = None,
    ) -> _SentPrompt:
        """Fingerprint a request before it goes out (see cached_prompt_prefix).
        Taken before the send, so it records what the provider received."""
        return _SentPrompt(
            session=session,
            provider=provider,
            system_prompt=session.system_prompt,
            tools_signature=value_signature(tool_defs),
            thinking=thinking,
            message_count=len(request_messages),
            message_signature=message_signature(request_messages),
            sent_at=time.monotonic() if sent_at is None else sent_at,
            compaction_id=_latest_compaction_id(session),
        )

    def _continues_sent_prompt(self, session: Session) -> bool:
        """Whether the session's messages still start with what the last call
        sent: the transcript only grew since."""
        sent = self._sent_prompt
        if sent is None or sent.session is not session:
            return False
        messages = session.get_messages()
        return (
            len(messages) >= sent.message_count
            and message_signature(messages[:sent.message_count]) == sent.message_signature
        )

    def _continues_compacted(self, session: Session) -> bool:
        """Whether the session's messages still start with what a compaction
        between turns left: the transcript only grew since."""
        compacted = self._compacted_prompt
        if compacted is None or compacted[0] is not session:
            return False
        _, count, signature = compacted
        messages = session.get_messages()
        return len(messages) >= count and message_signature(messages[:count]) == signature

    def _cached_prompt(self, session: Session) -> tuple[Any, list[Message], list | None] | None:
        """``(provider, messages, tools)`` while the last call's prompt is
        still in the provider's cache and the session would send it again
        unchanged: same provider, system prompt, tools and thinking, and a
        transcript that starts with the same messages. Else None."""
        sent = self._sent_prompt
        if sent is None or sent.session is not session:
            return None
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        ttl = getattr(provider, "prompt_cache_ttl_s", None)
        if provider is not sent.provider or not ttl:
            return None
        if time.monotonic() - sent.sent_at > ttl - PROMPT_CACHE_TTL_MARGIN_S:
            return None
        if session.system_prompt != sent.system_prompt:
            return None
        if (self.thinking if self.thinking.enabled else None) != sent.thinking:
            return None
        tools = self._request_tool_definitions()
        if value_signature(tools) != sent.tools_signature:
            return None
        messages = session.get_messages()
        if len(messages) < sent.message_count:
            return None
        if message_signature(messages[:sent.message_count]) != sent.message_signature:
            return None
        return provider, messages, tools

    def cached_prompt_prefix(self, transcript: Any) -> PromptPrefix | None:
        """The prompt the last call sent, for a summary that continues it, or
        None when the summary would not read it from the provider's cache.

        A summary that continues the prompt reads it at the cache-read rate,
        where a digest is billed in full (see engine.compaction.PromptPrefix).
        """
        sent = self._sent_prompt
        if sent is None or sent.session.transcript is not transcript:
            return None
        found = self._cached_prompt(sent.session)
        if found is None:
            return None
        provider, messages, tools = found
        # The instruction must start a new turn after the cached prompt. Added
        # to the user turn a cached prompt ends with, it would make Anthropic
        # read nothing from the cache (measured on Opus 5.5 and Sonnet 5.5).
        # A keep-alive's prompt ends with the reply, so anything after it is a
        # new turn.
        n = sent.message_count
        ends_with_reply = n > 0 and messages[n - 1].role == "assistant"
        if not ends_with_reply and (len(messages) <= n or messages[n].role != "assistant"):
            return None
        if not self._summary_fits(provider, sent.session):
            return None
        return PromptPrefix(
            provider=provider,
            system_prompt=sent.system_prompt,
            tools=tools,
            messages=messages,
            thinking=sent.thinking,
            max_tokens=self.config.max_tokens_per_turn,
            cached_messages=n if ends_with_reply else n + 1,
        )

    def _summary_fits(self, provider: Any, session: Session) -> bool:
        window = int(getattr(provider, "context_window", 0) or 0)
        needed = self._current_context_tokens(session) + SUMMARY_REQUEST_HEADROOM_TOKENS
        return 0 < needed <= window - self.config.max_tokens_per_turn

    def summary_prompt(self, transcript: Any) -> PromptPrefix | None:
        """The session's prompt, for a summary that reads the conversation
        itself; None when it does not fit. Bound to this runner's compactor as
        ``prompt_source``.

        Also when the provider no longer has it in its cache. That costs the
        full input rate, but the digest it replaces holds each long message cut
        to 1,800 characters, and no picture.
        """
        cached = self.cached_prompt_prefix(transcript)
        if cached is not None:
            return cached
        session = self.current_session
        if session is None or session.transcript is not transcript or self._prompt_refused:
            return None
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        if not self._summary_fits(provider, session):
            return None
        return PromptPrefix(
            provider=provider,
            system_prompt=session.system_prompt,
            tools=self._request_tool_definitions(),
            messages=session.get_messages(),
            thinking=self.thinking if self.thinking.enabled else None,
            max_tokens=self.config.max_tokens_per_turn,
            cached=False,
        )

    async def _call_provider_async(self, session: Session) -> ProviderResponse:
        """Make an async completion call without streaming."""
        provider = (
            self.fallback_chain.current if self.fallback_chain else self.provider
        )

        tool_defs = self._request_tool_definitions()

        start = time.perf_counter()
        # Channel 2 of the cooperative protocol: snapshot the pressure
        # band before the call, then tail-append the pressure note to
        # the last user message (not the system prompt — see
        # ``_augment_messages_with_pressure_note``).
        self._snapshot_turn_start_band()
        request_messages = self._augment_messages_with_pressure_note(
            session.get_messages(),
        )
        thinking = self.thinking if self.thinking.enabled else None
        sent = self._record_prompt(session, provider, request_messages, tool_defs, thinking)
        try:
            interrupted, response = await self._race_interrupt(provider.complete_async(
                messages=request_messages,
                tools=tool_defs,
                system_prompt=session.system_prompt,
                max_tokens=self.config.max_tokens_per_turn,
                thinking=thinking,
            ))
        except Exception as exc:
            self._notify_llm_call(provider, start, streaming=False, response=None, error=exc)
            # A raw transport error (e.g. httpx RemoteProtocolError) isn't a
            # ProviderError, so the loop's `except ProviderError` retry path
            # never sees it — it escapes to the top-level catch-all and fails the
            # turn non-retryably. Re-cast transient ones so the retry machine
            # re-issues the call.
            if not isinstance(exc, ProviderError):
                described = _describe_transport_error(exc)
                if is_retryable_error(described):
                    raise ProviderError(described, retryable=True) from exc
            raise
        if interrupted:
            raise TurnInterrupted("")
        self._sent_prompt = sent
        # Before the report: the bridge's pressure telemetry reads the
        # accumulator from on_llm_call.
        self.usage.update(response.usage)
        self._notify_llm_call(provider, start, streaming=False, response=response, error=None)
        return response

    async def _emit_stream_marker(self, kind: str) -> None:
        """Send a `stream_start` / `stream_reset` marker to the stream listener."""
        if not self.on_stream:
            return
        try:
            result = self.on_stream(StreamEvent(type=kind))
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # noqa: BLE001
            logger.debug("stream marker %s failed", kind, exc_info=True)

    async def _note_lost_output(self, session: Session, response: ProviderResponse, ctx) -> bool:
        """Tell the model, once per run, that its reply hit the output limit
        and nothing of it arrived, and keep the run going. True when it did.

        Gemini drops an unfinished function call whole, so a write_file that
        runs past the limit comes back as no text and no tool call. The
        runner used to end the turn there ("Response truncated") with the
        file unwritten and the model unaware of why. Other providers return
        the cut call itself, which the tool_truncation path answers."""
        if (
            response.stop_reason != "max_tokens"
            or response.tool_calls
            or (response.content or "").strip()
            or ctx.lost_output_noted
        ):
            return False
        ctx.lost_output_noted = True
        limit = int(getattr(self.config, "max_tokens_per_turn", 0) or 0)
        limit_text = f"the {limit:,}-token output limit" if limit else "the output limit"
        note = (
            f"Your last reply reached {limit_text} before it finished, and none of "
            "it arrived: an unfinished tool call is dropped whole, so nothing was "
            "written or run. Do the work in smaller pieces. For a large file, "
            "create it with the first part, then add the rest with edit_file, "
            "keeping each call well under the limit."
        )
        session.add_user_message(f"{STEERING_TAG_OPEN}{note}{STEERING_TAG_CLOSE}")
        logger.warning(
            "Reply hit max_tokens with nothing returned; asked the model to work in "
            "parts | session=%s", session.id,
        )
        await self._emit_system_event(SystemEvent(
            type="output_truncation",
            message="Reply hit the output limit before anything arrived; asked the model to work in parts",
            details={"limit": limit, "output_tokens": getattr(response.usage, "output_tokens", 0)},
        ))
        return True

    async def _call_provider_stream(self, session: Session) -> ProviderResponse:
        """Make a streaming completion call."""
        provider = (
            self.fallback_chain.current if self.fallback_chain else self.provider
        )

        tool_defs = self._request_tool_definitions()

        # Text streamed so far, so an interrupt (or a stop) can keep what
        # the operator already saw (see TurnInterrupted / run()).
        streamed_text: list[str] = []
        self._stream_partial = streamed_text

        # Listeners (the bridge, the renderer, Slack) append every delta to
        # what they show. `stream_start` marks where this attempt begins;
        # `stream_reset` tells them to cut back to that mark. A retry after
        # a failed attempt that streamed sends the reset first, so the
        # failed partial is not followed by the whole reply again. A final
        # failure sends none: its partial stays beside the error.
        if self._stream_needs_reset:
            self._stream_needs_reset = False
            await self._emit_stream_marker("stream_reset")
        await self._emit_stream_marker("stream_start")
        streamed_any = False

        async def _handle_event(event: StreamEvent) -> None:
            nonlocal streamed_any
            etype = getattr(event, "type", None)
            if etype == "text_delta":
                streamed_text.append(getattr(event, "text", "") or "")
            elif etype == "text_reset":
                # The provider switched models mid-stream (refusal
                # fallback); what this attempt streamed is not the reply.
                streamed_text.clear()
                await self._emit_stream_marker("stream_reset")
                return
            if etype in ("text_delta", "thinking_delta", "tool_use_start", "tool_input_delta"):
                streamed_any = True
            if self.on_stream:
                result = self.on_stream(event)
                if asyncio.iscoroutine(result):
                    await result

        start = time.perf_counter()
        # Channel 2 of the cooperative protocol — see the non-stream
        # ``_call_provider_async`` for rationale.
        self._snapshot_turn_start_band()
        request_messages = self._augment_messages_with_pressure_note(
            session.get_messages(),
        )
        thinking = self.thinking if self.thinking.enabled else None
        sent = self._record_prompt(session, provider, request_messages, tool_defs, thinking)
        try:
            interrupted, response = await self._race_interrupt(provider.stream_to_response(
                messages=request_messages,
                tools=tool_defs,
                system_prompt=session.system_prompt,
                max_tokens=self.config.max_tokens_per_turn,
                thinking=thinking,
                on_event=_handle_event,
            ))
        except Exception as exc:
            # A failed attempt's text is not the reply (the retry streams a
            # new one), so a stop during the backoff must not keep it.
            self._stream_partial = []
            if streamed_any:
                self._stream_needs_reset = True
            self._notify_llm_call(provider, start, streaming=True, response=None, error=exc)
            # See _call_provider_async: re-cast a raw transient transport error
            # (e.g. httpx RemoteProtocolError "peer closed connection" mid-stream)
            # as a retryable ProviderError so the retry machine re-issues it
            # instead of the turn dying in the top-level catch-all.
            if not isinstance(exc, ProviderError):
                described = _describe_transport_error(exc)
                if is_retryable_error(described):
                    raise ProviderError(described, retryable=True) from exc
            raise
        self._stream_partial = []
        if interrupted:
            raise TurnInterrupted("".join(streamed_text))
        self._sent_prompt = sent
        # Before the report: see _call_provider_async.
        self.usage.update(response.usage)
        self._notify_llm_call(provider, start, streaming=True, response=response, error=None)
        return response

    def _current_pressure_ratio(self) -> float:
        """Live pressure ratio = effective context tokens / effective window,
        or the ratio toward the model's long-prompt price step when that is
        the nearer limit (_price_step_pressure), so the bands escalate toward
        whichever compaction point comes first.

        ``effective_window`` = ``context_window - max_tokens_per_turn`` —
        the same math used by `_emit_pressure_telemetry_if_changed` in the
        bridge. Returns 0.0 when the math underflows (e.g. before the
        first call's usage lands).
        """
        try:
            provider = (
                self.fallback_chain.current if self.fallback_chain else self.provider
            )
            window = int(getattr(provider, "context_window", 0) or 0)
            if window <= 0:
                return 0.0
            reserved = int(getattr(self.config, "max_tokens_per_turn", 0) or 0)
            effective = max(1, window - reserved)
            used = int(self.usage.effective_context_tokens())
            step = self._price_step_pressure()
            return max(used / effective, step.ratio if step else 0.0)
        except Exception:  # noqa: BLE001
            return 0.0

    def _price_step_pressure(self) -> PriceStepPressure | None:
        """The prompt against the model's long-prompt price step, or None when
        the window's compaction point comes first (providers.PriceStepPressure).
        The pressure notes then name the step instead of the window, and say
        when this run's compaction at the step fell short (price_step_off)."""
        try:
            provider = self.fallback_chain.current if self.fallback_chain else self.provider
            window = int(getattr(provider, "context_window", 0) or 0)
            if window <= 0:
                return None
            reserved = int(getattr(self.config, "max_tokens_per_turn", 0) or 0)
            effective = max(1, window - reserved)
            used = int(self.usage.effective_context_tokens())
            step = price_step_pressure(str(getattr(provider, "model_id", "") or ""), used, effective)
            # Compacted at the step and still past it: the next check turns
            # the step off for this run (_ensure_context_room), or did.
            run_ctx = getattr(self, "_run_ctx", None)
            fell_short = getattr(run_ctx, "price_step_off", False) or (
                getattr(run_ctx, "price_step_compacted", False)
                and step is not None and used > step.compact_at
            )
            if (
                step is not None
                and fell_short
                and used / effective <= CONTEXT_COMPACTION_THRESHOLD
            ):
                step = dataclass_replace(step, fell_short=True)
            return step
        except Exception:  # noqa: BLE001
            return None

    def _build_pressure_note(self, ratio: float) -> str:
        """Channel 2: pressure-aware advisory text.

        Empty below 40% (soft band). Above 40% the percentage is
        *quantized* into 10-point bands so the text is stable within
        each band and changes only on band crossings.

        Why ``<system-reminder>`` framing: the note lives in the last
        user-role message (cache-friendly — see
        ``_augment_messages_with_pressure_note``), but a plain
        TextBlock at the tail of a 50KB tool_results blob is easy to
        miss. Anthropic-family models are trained to attend to
        ``<system-reminder>...</system-reminder>`` blocks as automated
        runtime guidance — not user intent, not the model's own
        thought, just a side-channel notification. OpenAI/Fireworks
        models read it as plain text with a clearly demarcated
        wrapper, which still works. This dodges the awkwardness of
        pretending to be the user (the previous framing) or trying
        to inject a synthetic assistant message (Anthropic's prefill
        mode contaminates the response and bills at output rate).

        Why NOT the system prompt: injecting into ``system`` would
        evict the cache_control breakpoint on the static system block
        every band crossing, billing the cache_write rate (1.25× input
        on Anthropic) for a ~30k token block to deliver ~200 bytes of
        dynamic guidance.
        """
        if ratio < 0.40:
            return ""
        # Quantize: ratio 0.42 → "40-49%", 0.55 → "50-59%", 0.61 → "60-69%".
        decile_low = int(ratio * 10) * 10
        decile_high = min(99, decile_low + 9)
        band_label = f"{decile_low}-{decile_high}%"
        step = self._price_step_pressure()
        if step is not None:
            state = f"The prompt is {step.used:,} tokens, {step.describe()}."
        else:
            state = f"Context window is at {band_label} of capacity."
        if ratio >= 0.70 and step is not None and step.fell_short:
            advice = f"Recommendation: {step.fell_short_advice()}."
        else:
            advice = self._summary_advice(step)
        return f"\n\n<system-reminder>\n{state} {advice}\n</system-reminder>"

    def _summary_advice(self, step: PriceStepPressure | None) -> str:
        """What the agent should know about the space that is left. Until
        2026-12-29 it was urged to call summarize_context before its next tool
        call: each summary stopped its work for minutes, and some freed
        nothing."""
        if self._pending is not None:
            return (
                "The older part is being summarized in the background, and the summary "
                "goes in before one of your next requests. Go on with your work."
            )
        if not self._writes_in_background():
            return "Call summarize_context() at the next natural break."
        start = f"{step.compact_at:,} tokens" if step is not None else "70%"
        return (
            f"From {start} on, the runtime summarizes the older part in the background "
            "while you work, so go on. Call summarize_context() yourself only when a "
            "phase of work is done and most of the history is no longer needed, or to "
            "name facts that must be kept word for word."
        )

    @staticmethod
    def _classify_pressure_band(ratio: float) -> int:
        """Coarse band: 0 clean, 1 awareness, 2 soft, 3 strong, 4 fallback.

        Bands align with the constants in engine/constants.py — pulling
        the forced band from 0.80 down to 0.70 (Phase 2.5) shifts the
        strong band down to 0.55 so there's still meaningful daylight
        between strong-suggest and forced.
        """
        if ratio >= 0.70:
            return 4
        if ratio >= 0.55:
            return 3
        if ratio >= 0.40:
            return 2
        if ratio >= 0.25:
            return 1
        return 0

    def _snapshot_turn_start_band(self) -> None:
        """Snapshot the pressure band at turn start for Channel 3.

        Called once per iteration before the provider call. Records the
        band so ``mark_channel3_crossing`` (run after the response)
        can detect an upward crossing into ≥ strong during the turn.
        Subsequent calls within the same iteration leave the snapshot
        alone — only the FIRST call sets it.
        """
        if self._turn_start_pressure_band is None:
            self._turn_start_pressure_band = self._classify_pressure_band(
                self._current_pressure_ratio(),
            )

    def _gather_extra_reminders(self) -> str:
        """Call the bridge-supplied reminder source and concatenate
        whatever it returns. Swallow exceptions so a bad source
        callback can't break the request pipeline — we'd rather miss
        a reminder than fail the turn."""
        cb = self.get_extra_system_reminders
        if cb is None:
            return ""
        try:
            entries = cb() or []
        except Exception:  # noqa: BLE001
            return ""
        chunks = [str(e).strip() for e in entries if str(e).strip()]
        if not chunks:
            return ""
        # Each entry is expected to be a complete `<system-reminder>`
        # block; we just join with blank lines so they don't run
        # together visually if multiple sources fire on the same turn.
        return "\n\n" + "\n\n".join(chunks)

    def _augment_messages_with_pressure_note(
        self, messages: list[Message],
    ) -> list[Message]:
        """Channel 2: append the pressure note and the bridge's reminders to
        the user message the request ends with, and keep them there.

        Why not the system prompt: changing ``system`` invalidates the cached
        prefix behind it, so every call re-reads the whole context at the
        cache-write rate (1.25× input) to deliver ~200 bytes of guidance.
        Appended after the newest message, the reminders cost only their own
        tokens.

        Why the block stays in the transcript: OpenAI resumes a cached prefix
        only at the end of an earlier request. A reminder sent once and then
        dropped means the turn's first request is never a prefix of the
        second, so the second re-reads everything after the previous turn.
        Writing the block into the message makes every later request repeat
        it exactly. Anthropic is unaffected: its breakpoint sits before the
        block either way.

        Only a user-role tail gets reminders: the turn's message, or a message
        that arrived mid-turn. Requests that end in a tool result skip the
        producers entirely, so one-shot reminders wait for the next user
        message instead of being built and thrown away. A retry of the same
        request reuses the block it already has.
        """
        if not messages:
            return messages
        tailed = getattr(self, "_reminder_tailed", None)
        if tailed is None:
            tailed = self._reminder_tailed = {}
        last = messages[-1]
        if last.role != "user" or id(last) in tailed:
            return messages
        if not isinstance(last.content, (str, list)):
            return messages
        ratio = self._current_pressure_ratio()
        note = self._build_pressure_note(ratio)
        # Bridge-supplied extras (stale-task reminders, etc) ride
        # alongside the pressure note via the same tail-append path so
        # they share the same cache cost — one user-message suffix per
        # turn instead of multiple injection mechanisms.
        extras = self._gather_extra_reminders()
        combined = (note or "") + (extras or "")
        if not combined:
            return messages
        # Always land the reminders in their OWN trailing block, even when the
        # message's content is a plain string. The Anthropic provider marks the
        # last non-reminder block of the tail message as a cache breakpoint,
        # which it can only find if the reminders are separable from the text.
        from engine.types import TextBlock as _TextBlock

        if isinstance(last.content, str):
            last.content = [_TextBlock(text=last.content), _TextBlock(text=combined)]
        else:
            last.content = list(last.content) + [_TextBlock(text=combined)]
        tailed[id(last)] = last
        return messages

    def mark_channel3_crossing(self) -> None:
        """Channel 3 (Approach A): detect mid-turn band escalation.

        Call this after a provider response lands. If the band crossed
        upward into ≥ strong during the turn, stash an advisory string
        that the bridge's tool-result wrapper will prepend to the *next*
        tool result. Piggybacks on the natural reactor cadence (no
        stream interruption) per the design doc's preferred Approach A.
        """
        try:
            ratio = self._current_pressure_ratio()
            band_now = self._classify_pressure_band(ratio)
            band_then = self._turn_start_pressure_band
            # If the snapshot wasn't taken (very first call after reset)
            # treat it as 0 — we can't claim "escalation" against an
            # unknown baseline, so the comparison naturally short-circuits.
            if band_then is None:
                band_then = band_now
            # Only fire on a real escalation INTO ≥ strong (3) — soft
            # already has Channel 2 nudging via the pre-turn system note;
            # mid-turn injection earns its keep at strong+.
            if band_now >= 3 and band_now > band_then:
                # Quantized window label keeps the advisory cache-friendly
                # if it ever ends up in a cached prefix.
                decile_low = int(ratio * 10) * 10
                decile_high = min(99, decile_low + 9)
                step = self._price_step_pressure()
                if step is not None:
                    crossed = (
                        f"during this turn the prompt grew to {step.used:,} tokens, "
                        f"{step.describe()}"
                    )
                else:
                    crossed = f"window crossed {decile_low}-{decile_high}% during this turn"
                if step is not None and step.fell_short:
                    advice = f"Recommendation: {step.fell_short_advice()}."
                else:
                    advice = self._summary_advice(step)
                self._channel3_advisory_pending = (
                    f"[!CTX PRESSURE: {crossed} "
                    f"(was band {band_then} at turn start). {advice}]"
                )
        except Exception:  # noqa: BLE001
            pass

    def consume_channel3_advisory(self) -> str:
        """Pop the pending Channel 3 advisory (one-shot).

        Called by the bridge's tool-result wrapper to inject the
        advisory into the *first* tool result after the crossing. Once
        consumed, the slot is cleared so we don't spam advisories for
        every tool call in a multi-tool turn.
        """
        advisory = self._channel3_advisory_pending
        self._channel3_advisory_pending = ""
        return advisory

    def reset_turn_pressure_state(self) -> None:
        """Reset start-of-turn band snapshot at the top of each iteration."""
        self._turn_start_pressure_band = None
        # Don't clear _channel3_advisory_pending here — it may have been
        # set during the previous turn and not yet consumed.

    def _notify_llm_call(
        self,
        provider: Any,
        start: float,
        *,
        streaming: bool,
        response: ProviderResponse | None,
        error: Exception | None,
        call_kind: str | None = None,
    ) -> None:
        """Fire the on_llm_call hook with structured per-call diagnostics."""
        if self.on_llm_call is None:
            return
        usage = response.usage if response and response.usage else None
        payload: dict[str, Any] = {
            "provider": getattr(provider, "name", "unknown"),
            "model": getattr(provider, "model_id", "unknown"),
            "duration_ms": int((time.perf_counter() - start) * 1000),
            "streaming": streaming,
            "input_tokens": usage.input_tokens if usage else 0,
            "output_tokens": usage.output_tokens if usage else 0,
            "cache_read_tokens": usage.cache_read_tokens if usage else 0,
            "cache_write_tokens": usage.cache_write_tokens if usage else 0,
            "reasoning_tokens": usage.reasoning_tokens if usage else 0,
            "stop_reason": response.stop_reason if response else None,
            # Set when another model answered: a server-side refusal
            # fallback or its sticky routing. The bridge says so in the
            # chat — otherwise the swap shows up only in the log.
            "served_by": getattr(response, "served_by", None) if response else None,
            # `stop_details` is the structured refusal categorization
            # Anthropic Opus 4.7+ returns alongside stop_reason="refusal".
            # Surfaced here so a consumer (the bridge) can route a refusal
            # differently from a normal end_turn — currently the bridge
            # emits a `refusal_detected` system_event for the UI.
            "stop_details": response.stop_details if response else None,
            "tool_calls": len(response.tool_calls or []) if response else 0,
            "thinking_blocks": len(response.thinking_blocks or []) if response else 0,
            "error": None if error is None else f"{type(error).__name__}: {error}",
        }
        if call_kind:
            payload["call_kind"] = call_kind
        try:
            self.on_llm_call(payload)
        except Exception:  # noqa: BLE001
            logger.exception("on_llm_call hook failed")

    async def _handle_tool_calls(
        self,
        session: Session,
        tool_calls: list,
        ctx: RunnerContext,
    ) -> list[dict[str, Any]]:
        """Execute tool calls and add results to session.

        Returns the calls request_interrupt() cut short — ``{"id", "name",
        "started"}`` each; ``started`` False means it never ran — or an
        empty list when the batch ran to completion. Every call gets
        exactly one result either way.
        """
        if self.config.parallel_tool_execution and len(tool_calls) > 1:
            cut = await self._handle_tool_calls_parallel(session, tool_calls, ctx)
        else:
            cut = await self._handle_tool_calls_sequential(session, tool_calls, ctx)
        if cut:
            names = [c["name"] for c in cut]
            self._last_interrupt = {"phase": "tools", "partial_chars": 0, "tools": names}
            logger.info(
                "Tool batch interrupted for injected input (%s) | session=%s",
                ", ".join(names), session.id,
            )
        return cut

    async def _handle_tool_calls_sequential(
        self,
        session: Session,
        tool_calls: list,
        ctx: RunnerContext,
    ) -> list[dict[str, Any]]:
        """Execute tool calls sequentially."""
        for i, tc in enumerate(tool_calls):
            if self._interrupt_pending():
                for rest in tool_calls[i:]:
                    session.add_tool_result(rest.id, SKIPPED_TOOL_RESULT, is_error=True)
                return [
                    {"id": rest.id, "name": rest.name, "started": False}
                    for rest in tool_calls[i:]
                ]
            try:
                interrupted, outcome = await self._race_interrupt(
                    self._execute_single_tool(tc, ctx, session),
                    grace_s=TOOL_YIELD_GRACE_S if self._tool_yields(tc.name) else 0.0,
                )
            except asyncio.CancelledError:
                self._stop_note = {
                    "phase": "tools",
                    "tools": [rest.name for rest in tool_calls[i:]],
                }
                raise
            if interrupted:
                session.add_tool_result(tc.id, INTERRUPTED_TOOL_RESULT, is_error=True)
                for rest in tool_calls[i + 1:]:
                    session.add_tool_result(rest.id, SKIPPED_TOOL_RESULT, is_error=True)
                return [{"id": tc.id, "name": tc.name, "started": True}] + [
                    {"id": rest.id, "name": rest.name, "started": False}
                    for rest in tool_calls[i + 1:]
                ]
            result_content, is_error = outcome
            session.add_tool_result(tc.id, result_content, is_error=is_error)
        return []

    async def _handle_tool_calls_parallel(
        self,
        session: Session,
        tool_calls: list,
        ctx: RunnerContext,
    ) -> list[dict[str, Any]]:
        """Execute tool calls in parallel with concurrency limit."""
        semaphore = asyncio.Semaphore(self.config.max_parallel_tools)
        started: set[str] = set()

        async def execute_with_semaphore(tc):
            async with semaphore:
                started.add(tc.id)
                return tc.id, await self._execute_single_tool(tc, ctx, session)

        tasks = [asyncio.ensure_future(execute_with_semaphore(tc)) for tc in tool_calls]
        try:
            # asyncio.wait never cancels what it waits on, so an interrupt
            # leaves the tool tasks running for the triage below.
            interrupted, _ = await self._race_interrupt(asyncio.wait(tasks))
            if interrupted:
                # Tools that step aside by themselves (bash → background)
                # get a moment to do it; everything else stops now.
                patient = [
                    t for tc, t in zip(tool_calls, tasks)
                    if not t.done() and self._tool_yields(tc.name)
                ]
                for t in tasks:
                    if not t.done() and t not in patient:
                        t.cancel()
                if patient:
                    await asyncio.wait(patient, timeout=TOOL_YIELD_GRACE_S)
                for t in patient:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            self._stop_note = {
                "phase": "tools",
                "tools": [tc.name for tc, t in zip(tool_calls, tasks) if not t.done()],
            }
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        cut: list[dict[str, Any]] = []
        for tc, task in zip(tool_calls, tasks):
            if task.cancelled():
                cut.append({"id": tc.id, "name": tc.name, "started": tc.id in started})
                session.add_tool_result(
                    tc.id,
                    INTERRUPTED_TOOL_RESULT if tc.id in started else SKIPPED_TOOL_RESULT,
                    is_error=True,
                )
                continue
            exc = task.exception()
            if exc is not None:
                logger.error("Tool execution error for %s: %s", tc.name, exc)
                session.add_tool_result(tc.id, f"Tool execution error: {exc}", is_error=True)
                continue
            _tc_id, (result_content, is_error) = task.result()
            session.add_tool_result(tc.id, result_content, is_error=is_error)
        return cut

    async def _execute_single_tool(
        self,
        tc: Any,
        ctx: RunnerContext,
        session: Session | None = None,
    ) -> tuple[str, bool]:
        """Execute a single tool and return (result_content, is_error)."""
        tool_call = ToolCall(
            id=tc.id,
            name=tc.name,
            arguments=tc.arguments,
        )

        # Log tool invocation with args preview
        args_preview = ""
        if tc.arguments:
            import json as _json
            try:
                args_str = _json.dumps(tc.arguments) if isinstance(tc.arguments, dict) else str(tc.arguments)
                args_preview = args_str[:TOOL_ARGS_LOG_PREVIEW]
            except Exception:
                args_preview = str(tc.arguments)[:TOOL_ARGS_LOG_PREVIEW]
        sid = session.id if session else "-"
        logger.info(
            "TOOL CALL [iter=%d] %s(%s) call_id=%s | session=%s",
            ctx.iteration, tc.name, args_preview, tc.id, sid,
        )
        _tool_start = time.time()

        # Execute tool
        if self.async_tool_call:
            result_content = await self.async_tool_call(tool_call)
            if result_content is None:
                result_content = f"Tool {tc.name} not found"
                is_error = True
            else:
                is_error = False
        elif self.on_tool_call:
            loop = asyncio.get_event_loop()
            result_content = await loop.run_in_executor(
                None, self.on_tool_call, tool_call
            )
            if result_content is None:
                result_content = f"Tool {tc.name} not found"
                is_error = True
            else:
                is_error = False
        elif self.tool_registry and tc.name in self.tool_registry:
            result = await self.tool_registry.execute(tool_call)
            result_content = result.content
            is_error = result.is_error
        else:
            result_content = f"Unknown tool: {tc.name}"
            is_error = True

        # Log tool result
        _tool_duration = (time.time() - _tool_start) * 1000
        if isinstance(result_content, str):
            result_preview = result_content[:TOOL_RESULT_LOG_PREVIEW].replace("\n", " ")
        elif isinstance(result_content, list):
            text_parts = [
                getattr(b, "text", "")
                for b in result_content
                if hasattr(b, "text")
            ]
            preview_text = " ".join(t for t in text_parts if t)[:TOOL_RESULT_LOG_PREVIEW]
            non_text = sum(
                1 for b in result_content if not hasattr(b, "text")
            )
            result_preview = (
                preview_text.replace("\n", " ")
                + (f" [+{non_text} non-text blocks]" if non_text else "")
            )
        else:
            result_preview = ""
        if is_error:
            logger.warning(
                "TOOL ERROR [%s] %s (%.0fms) | session=%s: %s",
                tc.id, tc.name, _tool_duration, sid, result_preview,
            )
        else:
            logger.info(
                "TOOL OK [%s] %s (%.0fms) %d chars | session=%s: %s",
                tc.id, tc.name, _tool_duration,
                len(result_content) if isinstance(result_content, str) else 0,
                sid, result_preview,
            )

        # Fire the per-tool telemetry hook. Lets the bridge persist a
        # tool_call_metric JSONL row that powers the dashboard's
        # per-profile tool histograms and re-fetch detection.
        if self.on_tool_metric is not None:
            try:
                if isinstance(result_content, str):
                    result_bytes = len(result_content.encode("utf-8", errors="ignore"))
                else:
                    result_bytes = 0
                self.on_tool_metric({
                    "tool_call_id": tc.id,
                    "tool_name": tc.name,
                    "duration_ms": int(_tool_duration),
                    "ok": not is_error,
                    "result_bytes": result_bytes,
                    "arguments_preview": args_preview,
                })
            except Exception:
                logger.exception("on_tool_metric hook failed")

        # Truncate if needed
        if isinstance(result_content, str):
            if session is not None:
                dynamic_budget = self._compute_truncation_budget(session)
            else:
                dynamic_budget = self.truncator.max_tokens
            truncated_content, was_truncated = self.truncator.truncate_if_needed(
                result_content, max_tokens=dynamic_budget, tool_name=tc.name
            )
            if was_truncated:
                ctx.tool_results_truncated += 1
                session_tokens = session.estimate_tokens() if session else 0
                logger.info(
                    "Truncated tool result for %s (budget=%dk, context_window=%dk, session_tokens=%dk) | session=%s",
                    tc.name, dynamic_budget // 1000,
                    self.provider.context_window // 1000, session_tokens // 1000, sid,
                )

                await self._emit_system_event(SystemEvent(
                    type="tool_truncation",
                    message=f"Truncated {tc.name} result (budget={dynamic_budget:,}, context_window={self.provider.context_window:,})",
                    details={
                        "tool_name": tc.name,
                        "was_truncated": True,
                        "budget_tokens": dynamic_budget,
                        "context_window": self.provider.context_window,
                        "session_tokens": session_tokens,
                        "original_chars": len(result_content),
                    },
                ))

            result_content = truncated_content

        return result_content, is_error

    async def _handle_provider_error(
        self,
        error: ProviderError,
        session: Session,
        ctx: RunnerContext,
    ) -> bool:
        """Handle provider errors (same logic as sync runner)."""
        ctx.consecutive_errors += 1
        ctx.last_error = error

        reason = classify_failover_reason(str(error))
        ctx.last_failover_reason = reason

        logger.warning(
            "Provider error (attempt %d) | session=%s | reason=%s: %s",
            ctx.consecutive_errors, session.id, reason, error,
        )

        if is_context_overflow_error(str(error)) or isinstance(error, ContextOverflowError):
            return await self._handle_overflow_cascade(session, ctx)

        if not is_retryable_error(str(error)) and not error.retryable:
            logger.error("Non-retryable error | session=%s: %s", session.id, error)
            return False

        if reason in ("auth", "rate_limit", "billing") and self.auth_manager:
            if self.auth_manager.advance():
                logger.info("Rotated to new auth profile: %s | session=%s", self.auth_manager.current.id, session.id)
                if ctx.last_failover_reason:
                    self.auth_manager.mark_cooldown(
                        self.auth_manager.current.id,
                        ctx.last_failover_reason,
                    )
                return True

        if self.fallback_chain:
            if self.fallback_chain.advance():
                logger.info(
                    "Fell back to: %s/%s | session=%s",
                    self.fallback_chain.current.name,
                    self.fallback_chain.current.model_id,
                    session.id,
                )
                return True

        if ctx.consecutive_errors >= self.config.max_consecutive_errors:
            logger.error("Too many consecutive errors (%d) | session=%s", ctx.consecutive_errors, session.id)
            return False

        return True

    async def _handle_overflow_cascade(
        self,
        session: Session,
        ctx: RunnerContext,
    ) -> bool:
        """Handle context overflow with three-tier cascade.

        Order of attempts:
          1. Image-byte elision (cheap, no LLM call). When the bloat
             is image bytes — common after browser_screenshot,
             generate_image, or a user dragging in a 3-4 MiB
             attachment — text summarization can't help because the
             tiny older slice has little to summarize and the bulk of
             the bytes is in the recent-tail that the compactor
             preserves verbatim. Image elision walks oldest-first and
             replaces the heavy blocks with text placeholders.
          2. Text summarization via the compactor.
          3. Fallback chain advance.

        Emits compaction_start before the attempt and compaction_complete /
        compaction_skipped after — without these the dashboard's compaction
        count + savings trend + trigger-source breakdown all under-count
        any session that hit context overflow (Gap 1).
        """
        logger.warning(
            "Context overflow detected | session=%s | attempt %d/%d",
            session.id, ctx.compaction_attempts + 1, self.config.max_compaction_attempts,
        )
        # The provider refused the request as too large, so a summary that
        # continues it would be refused too: summarize the digest.
        self._sent_prompt = None
        self._prompt_refused = True

        if ctx.compaction_attempts >= self.config.max_compaction_attempts:
            logger.error("Exhausted compaction attempts | session=%s", session.id)
            return False

        # One that is being written already makes the room.
        written = await self.finish_summary()
        if written is not None and written.success:
            self._prompt_refused = False
            return True

        # Tier 1 — image-byte elision before paying for an LLM
        # summarization round-trip. Anthropic's request-body cap is
        # tighter than the context window, so a session can hit
        # request_too_large at well-under-window token counts when a
        # single image attachment is heavy. Drop to 8 MiB so even
        # one ~4 MiB user attachment triggers elision before we
        # spend on summarization.
        try:
            image_prune = session.transcript.prune_cumulative_image_payload(
                target_bytes=4 * 1024 * 1024,
            )
        except Exception:  # noqa: BLE001
            logger.exception("image elision raised | session=%s", session.id)
            image_prune = None
        if image_prune is not None:
            elided = image_prune.images_before - image_prune.images_after
            if elided > 0:
                # An image prune, as the other image recoveries report
                # theirs: no summary ran. As a compaction_complete it was
                # counted and shown as a summary.
                await self._emit_system_event(SystemEvent(
                    type="media_pruning",
                    message=(
                        f"Overflow-cascade image elision: pruned "
                        f"{elided} oldest image block(s) to free request "
                        "payload before retrying"
                    ),
                    details={
                        "trigger": "overflow_cascade_image_elision",
                        "strategy": "cumulative_image_prune",
                        "images_before": image_prune.images_before,
                        "images_after": image_prune.images_after,
                        "omitted_images": elided,
                        "elided": elided,
                        "target_bytes": image_prune.hard_limit,
                    },
                ))
                ctx.consecutive_errors = 0
                return True

        trigger_tokens = self._current_context_tokens(session)
        # The size after can only be the tokenizer's count (no call has
        # measured the compacted transcript), so the size before is too.
        try:
            tokens_before = int(session.estimate_tokens())
        except Exception:  # noqa: BLE001
            tokens_before = trigger_tokens
        await self._emit_system_event(SystemEvent(
            type="compaction_start",
            message=(
                f"Overflow-cascade compaction starting "
                f"({tokens_before:,} context tokens)"
            ),
            details={
                "tokens_before": tokens_before,
                "trigger_tokens": trigger_tokens,
                "trigger": "overflow_cascade",
                "attempt": ctx.compaction_attempts + 1,
                "max_attempts": self.config.max_compaction_attempts,
            },
        ))

        ctx.state = RunnerState.COMPACTING
        result = await self._attempt_compaction(session, ctx)
        ctx.state = RunnerState.RECOVERING
        self._prompt_refused = not result.success

        if result.success:
            try:
                tokens_after = int(session.estimate_tokens())
            except Exception:  # noqa: BLE001
                tokens_after = result.tokens_after
            self._mark_context_compacted(tokens_after)
            logger.warning(
                "Summarization complete: %s -> %s tokens (%d entries) | session=%s",
                f"{result.tokens_before:,}", f"{result.tokens_after:,}",
                result.entries_removed, session.id,
            )
            await self._emit_system_event(SystemEvent(
                type="compaction_complete",
                message=(
                    f"Overflow-cascade compaction complete: "
                    f"{tokens_before:,} → {tokens_after:,} tokens"
                ),
                details=self._compaction_event_details(
                    result,
                    trigger="overflow_cascade",
                    tokens_before=tokens_before,
                    tokens_after=tokens_after,
                    trigger_tokens=trigger_tokens,
                ),
            ))
            return True

        # Compaction failed — surface so the dashboard / UI know.
        await self._emit_system_event(SystemEvent(
            type="compaction_skipped",
            message=f"Overflow-cascade compaction failed: {result.error or 'unknown'}",
            details={
                "trigger": "overflow_cascade",
                "reason": result.error or "unknown",
                "tokens_before": tokens_before,
                "trigger_tokens": trigger_tokens,
                "attempt": ctx.compaction_attempts,
                "max_attempts": self.config.max_compaction_attempts,
            },
        ))

        if self.fallback_chain and self.fallback_chain.advance():
            logger.warning(
                "Summarization failed (%s), falling back to: %s/%s | session=%s",
                result.error, self.fallback_chain.current.name,
                self.fallback_chain.current.model_id, session.id,
            )
            return True

        if ctx.compaction_attempts < self.config.max_compaction_attempts:
            logger.warning("Summarization failed: %s, will retry | session=%s", result.error, session.id)
            return True

        return False

    def _report_summary_call(self, payload: dict[str, Any]) -> None:
        """A summary's model call, reported as one of the session's calls and
        tagged by its call_kind: compaction overhead, not main-loop spend."""
        if self.on_llm_call is None:
            return
        try:
            self.on_llm_call({
                "provider": payload.get("provider", "unknown"),
                "model": payload.get("model", "unknown"),
                "duration_ms": payload.get("duration_ms", 0),
                "streaming": False,
                "input_tokens": payload.get("input_tokens", 0),
                "output_tokens": payload.get("output_tokens", 0),
                "cache_read_tokens": payload.get("cache_read_tokens", 0),
                "cache_write_tokens": payload.get("cache_write_tokens", 0),
                "reasoning_tokens": payload.get("reasoning_tokens", 0),
                "stop_reason": "end_turn",
                "tool_calls": 0,
                "thinking_blocks": 0,
                "error": None,
                "call_kind": payload.get("call_kind", "summarizer"),
                "iterative": payload.get("iterative", False),
            })
        except Exception:  # noqa: BLE001
            logger.exception("forwarding summarizer call to on_llm_call failed")

    def _summary_inputs(self) -> dict[str, Any]:
        """The confirmed actions and the working memory a summary starts from."""
        def read(name: str) -> Any:
            source = getattr(self, name, None)
            try:
                return source() if source is not None else None
            except Exception:  # noqa: BLE001
                return None

        return {
            "ground_truth": read("get_compaction_ground_truth"),
            "working_memory_state": read("get_working_memory_state"),
        }

    @staticmethod
    def _note_savings(ctx: RunnerContext, result: CompactionResult) -> None:
        """For the thrash detector: under 10% saved counts towards it."""
        if not result.success or result.tokens_before <= 0:
            return
        saved = (result.tokens_before - result.tokens_after) / result.tokens_before * 100
        ctx.last_compaction_savings_pct = saved
        if saved < 10:
            ctx.ineffective_compaction_count += 1
        else:
            ctx.ineffective_compaction_count = 0

    # ------------------------------------------------------------------
    # Summaries written while the work goes on
    # ------------------------------------------------------------------

    @property
    def summary_pending(self) -> bool:
        """Whether a summary is being written, or waits to be put in."""
        return self._pending is not None

    def _writes_in_background(self) -> bool:
        return all(hasattr(self.compaction, step) for step in ("plan", "write", "apply"))

    def summarize_after_reply(self, reason: str) -> None:
        """Write a summary after the next reply, whatever the size: that reply
        need not wait for it, and its request leaves the conversation in the
        provider's cache for the summary to read."""
        self._summary_wanted = reason

    async def summarize_in_background(
        self, session: Session, *, facts: list[str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> str | None:
        """Start a summary the agent asked for. None when one is on its way
        (this one, or one already started, which then keeps ``facts`` too),
        else why there is none."""
        if self._pending is not None:
            self._pending.facts.extend(facts or [])
            return None
        if not self._writes_in_background():
            return "this session cannot summarize in the background"
        return await self._start_summary(
            session, trigger="agent_summarize_context", facts=facts, details=details,
        )

    async def _start_summary_if_due(self, session: Session, ctx: RunnerContext) -> None:
        """Called after a reply is in the transcript. The provider then has
        the whole conversation in its cache, so the summary reads it cheaply,
        and the agent has the time until SUMMARY_WAIT_FRACTION to go on."""
        if self._pending is not None or not self._writes_in_background():
            return
        try:
            need = await self._room_needed(session, ctx)
            wanted, self._summary_wanted = self._summary_wanted, None
            if need is None and not wanted:
                return
            if ctx.ineffective_compaction_count >= 2:
                return
            if need is not None and need.used_tokens < self._no_summary_below:
                return
            await self._start_summary(
                session, trigger="pre_request", need=need,
                details={"reason": need.media if need is not None else wanted},
            )
        except Exception:  # noqa: BLE001
            logger.exception("could not start a summary | session=%s", session.id)

    async def _start_summary(
        self,
        session: Session,
        *,
        trigger: str,
        need: _RoomNeeded | None = None,
        facts: list[str] | None = None,
        details: dict[str, Any] | None = None,
    ) -> str | None:
        """Start writing one. None when it started, else why not."""
        plan = self.compaction.plan(session.transcript, self.provider)
        if isinstance(plan, str):
            logger.info("No summary: %s | session=%s", plan, session.id)
            self._hold_summaries(session)
            return plan
        pending = _PendingSummary(
            session=session,
            plan=plan,
            work=None,  # type: ignore[arg-type]
            trigger=trigger,
            trigger_tokens=self._current_context_tokens(session),
            price_step=need.price_step if need is not None else None,
            media=need.media if need is not None else None,
            facts=list(facts or []),
            details={k: v for k, v in (details or {}).items() if v is not None},
        )
        pending.work = run_in_background(
            self.compaction.write, plan,
            on_summarizer_call=self._report_summary_call,
            on_working_memory_upserts=(
                pending.memory.append
                if getattr(self, "apply_working_memory_upserts", None) is not None else None
            ),
            last_resort=False,
            **self._summary_inputs(),
        )
        self._pending = pending
        pending.work.add_done_callback(lambda _: self._summary_written(pending))
        logger.info("Summary started in the background | session=%s", session.id)
        tokens_before = int(session.estimate_tokens())
        window = max(
            0, int(getattr(self.provider, "context_window", 0) or 0)
            - self.config.max_tokens_per_turn,
        )
        await self._emit_system_event(SystemEvent(
            type="compaction_start",
            message="Summarizing the older part of the conversation in the background",
            details={
                "tokens_before": tokens_before,
                "effective_window": window or None,
                "pressure_pct_before": (
                    round(tokens_before / window * 100, 1) if window else None
                ),
                "trigger_tokens": pending.trigger_tokens,
                "trigger": trigger,
                "price_step_tokens": pending.price_step,
                "background": True,
                "chatVisible": True,
                **pending.details,
            },
        ))
        return None

    def _summary_written(self, pending: _PendingSummary) -> None:
        """Between turns, put the summary in at once: the next message then
        starts from it, and it is saved. During a turn the next request does."""
        if self._pending is pending and not self.turn_active:
            asyncio.ensure_future(self._put_in_summary())

    async def _put_in_summary(self) -> CompactionResult | None:
        """Put the summary in the transcript, when it is written. None when
        there is none yet."""
        pending = self._pending
        if pending is None or not pending.work.done():
            return None
        self._pending = None
        session, ctx = pending.session, getattr(self, "_run_ctx", None) or RunnerContext()
        # No await from here until the transcript is changed: a turn could
        # start in between.
        tokens_before = int(session.estimate_tokens())
        try:
            result = self.compaction.apply(
                session.transcript, pending.plan, pending.work.result(),
                ground_truth=self._summary_inputs()["ground_truth"],
                preserve_facts=pending.facts,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("putting in a summary failed | session=%s", session.id)
            result = CompactionResult(
                success=False, summary=None, tokens_before=tokens_before,
                tokens_after=tokens_before, error=str(exc),
            )
        store = getattr(self, "apply_working_memory_upserts", None)
        for memory in pending.memory if store is not None else []:
            try:
                store(memory)
            except Exception:  # noqa: BLE001
                logger.debug("working_memory sink failed", exc_info=True)
        if not result.success:
            if self.compaction.still_applies(session.transcript, pending.plan):
                # The model calls failed, not an edit in the part it covers.
                self._hold_summaries(session)
            await self._emit_system_event(SystemEvent(
                type="compaction_skipped",
                message=f"No summary: {result.error or 'unknown'}",
                details={
                    "trigger": pending.trigger,
                    "reason": result.error or "unknown",
                    "tokens_before": tokens_before,
                    "trigger_tokens": pending.trigger_tokens,
                    "background": True,
                    "chatVisible": True,
                },
            ))
            return result
        self._no_summary_below = 0
        session.compaction_count += 1
        self._note_savings(ctx, result)
        ctx.price_step_compacted = pending.price_step is not None
        tokens_after = int(session.estimate_tokens())
        if self.turn_active:
            self._mark_context_compacted(tokens_after)
        else:
            self.mark_context_compacted(session, tokens_after)
        if pending.media:
            ctx.media_compaction_off = await self._media_pressure(session) is not None
        await self._emit_system_event(SystemEvent(
            type="compaction_complete",
            message=f"Summary put in: {tokens_before} -> {tokens_after} tokens",
            details={
                **self._compaction_event_details(
                    result,
                    trigger=pending.trigger,
                    tokens_before=tokens_before,
                    tokens_after=tokens_after,
                    trigger_tokens=pending.trigger_tokens,
                ),
                "price_step_tokens": pending.price_step,
                "background": True,
                "chatVisible": True,
                **pending.details,
            },
        ))
        return result

    async def finish_summary(self) -> CompactionResult | None:
        """Wait for the summary that is being written, and put it in. None
        when there is none. A stop ends the wait, not the summary."""
        pending = self._pending
        if pending is None:
            return None
        if not pending.work.done():
            started = time.monotonic()
            await self._emit_system_event(SystemEvent(
                type="compaction_waiting",
                message="Waiting for the summary: the context is nearly full",
                details={"trigger": pending.trigger, "chatVisible": True},
            ))
            await asyncio.wait({pending.work})
            logger.info(
                "Waited %.1fs for a summary | session=%s",
                time.monotonic() - started, pending.session.id,
            )
        # Between turns the done callback may have been first.
        return await self._put_in_summary()

    def _hold_summaries(self, session: Session) -> None:
        """After one that did not work: not again until the context has grown."""
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        window = int(getattr(provider, "context_window", 0) or 0)
        self._no_summary_below = int(
            self._current_context_tokens(session) + window * SUMMARY_RETRY_FRACTION
        )

    def drop_summary(self) -> bool:
        """Forget the summary that is being written: the session is reset, or
        its run is over. Its model calls still finish, and are reported."""
        pending, self._pending = self._pending, None
        return pending is not None

    async def _drop_pending(self, session: Session, why: str) -> None:
        pending = self._pending
        if self.drop_summary() and pending is not None:
            await self._emit_system_event(SystemEvent(
                type="compaction_skipped",
                message=f"No summary: {why}",
                details={"trigger": pending.trigger, "reason": why, "background": True},
            ))

    async def _attempt_compaction(
        self,
        session: Session,
        ctx: RunnerContext,
    ) -> CompactionResult:
        """Attempt context compaction with anti-thrash protection.

        Skips compaction when the last 2 attempts each saved < 10% — the
        agent is in a loop where compaction can't free meaningful space
        and the right action is to halt with a clear signal rather than
        burn API calls on summaries that don't help.
        """
        if ctx.ineffective_compaction_count >= 2:
            tokens = session.estimate_tokens()
            logger.warning(
                "Compaction skipped — last %d attempts each saved <10%% "
                "(thrash detector tripped) | session=%s",
                ctx.ineffective_compaction_count, session.id,
            )
            # Surface to the telemetry stream so the metrics dashboard
            # can count thrash-skip events. A sub-agent's session names its
            # profile and parent in its metadata; a root session's names
            # neither, as the bridge's rows say.
            try:
                from bridge.compaction_telemetry import append_telemetry  # type: ignore[import-not-found]

                provider = self.fallback_chain.current if self.fallback_chain else self.provider
                append_telemetry({
                    "type": "compaction_event",
                    "session_id": session.id,
                    "agent_type": session.metadata.get("agent_type"),
                    "parent_session_id": session.metadata.get("parent_session_id"),
                    "model": provider.model_id,
                    "subtype": "thrash_skip",
                    "mechanism": "thrash_skip",
                    "trigger": "thrash_detector",
                    "tokens_before": tokens,
                    "tokens_after": tokens,
                    "ineffective_run": ctx.ineffective_compaction_count,
                })
            except Exception:  # noqa: BLE001
                pass
            return CompactionResult(
                success=False,
                summary=None,
                tokens_before=tokens,
                tokens_after=tokens,
                error=(
                    f"Compaction thrash detected ({ctx.ineffective_compaction_count} "
                    f"ineffective compactions in a row). Recommend starting a fresh "
                    f"session or branching from an earlier message."
                ),
            )

        ctx.compaction_attempts += 1
        session.compaction_count += 1

        try:
            inputs = self._summary_inputs()
            # Worker thread, NOT the event loop (see run_off_loop).
            _t0 = time.monotonic()
            logger.info("Compaction started | session=%s", session.id)
            try:
                result = await run_off_loop(
                    self.compaction.compact,
                    session.transcript,
                    self.provider,
                    on_summarizer_call=self._report_summary_call,
                    on_working_memory_upserts=getattr(self, "apply_working_memory_upserts", None),
                    **inputs,
                )
            finally:
                logger.info(
                    "Compaction finished in %.1fs | session=%s",
                    time.monotonic() - _t0, session.id,
                )
            self._note_savings(ctx, result)
            return result
        except Exception as e:
            logger.error(f"Compaction failed with exception: {e}")
            return CompactionResult(
                success=False,
                summary=None,
                tokens_before=session.estimate_tokens(),
                tokens_after=session.estimate_tokens(),
                error=str(e),
            )

    def _current_context_tokens(self, session: Session) -> int:
        """Best-effort estimate of how big the NEXT request will be."""
        api_based = self.usage.effective_context_tokens()
        try:
            tokenizer_based = session.estimate_tokens()
        except Exception:  # noqa: BLE001
            tokenizer_based = 0
        return max(api_based, tokenizer_based)

    def context_outlook(self, session: Session) -> ContextOutlook:
        """The measure ``_ensure_context_room`` will act on, read before a
        turn. ``will_compact`` is the prediction from the numbers as they
        stand. ``prompt_cached`` means the last
        prompt is still in the provider's cache and would be sent unchanged,
        so the reply starts fast whatever the size."""
        if (
            self.turn_active
            or self._continues_sent_prompt(session)
            or self._continues_compacted(session)
        ):
            used = int(self._current_context_tokens(session))
        else:
            # The next turn drops a measure the transcript no longer starts
            # with (an edit, a delete; see run()) and reads the tokenizer.
            used = int(session.estimate_tokens())
        context_window = int(getattr(self.provider, "context_window", 0) or 0)
        effective = (
            max(1, context_window - self.config.max_tokens_per_turn)
            if context_window > 0 else 0
        )
        try:
            cached = self._cached_prompt(session) is not None
        except Exception:  # noqa: BLE001
            cached = False
        return ContextOutlook(
            used_tokens=used,
            effective_window=effective,
            will_compact=effective > 0 and used / effective > (
                SUMMARY_WAIT_FRACTION if self._writes_in_background()
                else CONTEXT_COMPACTION_THRESHOLD
            ),
            prompt_cached=cached,
        )

    def _price_step(self) -> int | None:
        """The prompt size past which the model bills a call at its
        long-prompt card, or None when it has none. The runtime compacts at
        PRICE_STEP_COMPACTION_FRACTION of it (see _ensure_context_room)."""
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        try:
            return long_prompt_threshold(str(getattr(provider, "model_id", "") or ""))
        except Exception:  # noqa: BLE001
            return None

    def mark_context_compacted(self, session: Session, context_tokens_after: int) -> None:
        """A compaction between turns (a manual one) or a restore rewrote
        the transcript: measure the context by the size it left until the
        next call reports, the next turn's first check included."""
        self._mark_context_compacted(context_tokens_after)
        messages = session.get_messages()
        self._compacted_prompt = (session, len(messages), message_signature(messages))
        self._remeasured = (self._sent_prompt, _latest_compaction_id(session))

    def _remeasure_after_compaction(self, session: Session) -> None:
        """Measure the context by the compacted transcript when a compaction
        the runner did not run replaced what the last call measured.

        The agent's summarize_context compacts in a tool call, mid-turn, and
        left the last call's measure in place. In one session it cut the
        context from about 415k measured tokens to about 111k, and the next
        pre-request check still read 415k (44% of the window): it rewrote
        history once more on a context at 12%. The
        runner's own compactions set the measure to the size they left; this
        does the same for the others. Only a new compaction entry counts: an
        in-place rewrite (condensed results) keeps most of what
        the call measured, and the tokenizer would miss its images.
        """
        sent = self._sent_prompt
        if sent is None or sent.session is not session:
            return
        latest = _latest_compaction_id(session)
        if latest == sent.compaction_id:
            return
        done = self._remeasured
        if done is not None and done[0] is sent and done[1] == latest:
            return
        try:
            tokens = int(session.estimate_tokens())
        except Exception:  # noqa: BLE001
            return
        self.mark_context_compacted(session, tokens)

    def _mark_context_compacted(self, context_tokens_after: int) -> None:
        """Drop stale last-call context counters after compaction."""
        try:
            self.usage.last_input = max(0, context_tokens_after)
            self.usage.last_output = 0
            self.usage.last_cache_read = 0
            self.usage.last_cache_write = 0
            self.usage.cache_read = 0
            self.usage.cache_write = 0
        except Exception:  # noqa: BLE001
            return

    async def _emit_image_fit_event(self, fit: ImageFitResult, *, trigger: str) -> None:
        parts = []
        if fit.resized:
            parts.append(f"Resized {fit.resized} image{'s' if fit.resized != 1 else ''}")
        if fit.omitted:
            parts.append(
                f"dropped {fit.omitted} image{'s' if fit.omitted != 1 else ''} "
                "that could not be resized"
            )
        await self._emit_system_event(SystemEvent(
            type="media_pruning",
            message=(
                f"{' and '.join(parts)} to fit the {fit.max_dim}px per-side limit "
                f"({fit.image_count} images in history)."
            ),
            details={**fit.to_details(), "trigger": trigger, "strategy": "image_dim_fit"},
        ))

    async def _fit_media(self, session: Session) -> None:
        """Resize new images to what the provider takes, before they are first
        sent. An image already sent fits, so history is not rewritten."""
        limits = self._media_limits()
        session.transcript.max_image_tokens = limits.image_tokens
        fit = session.transcript.fit_images_to_dim(limits.image_px)
        if fit.changed:
            await self._emit_image_fit_event(fit, trigger="pre_request")

    def _media_limits(self) -> MediaLimits:
        return media_limits(self.fallback_chain.current if self.fallback_chain else self.provider)

    def _sends_inline(self) -> Callable[[ImageBlock], bool] | None:
        """Which images the next request carries in its body; None for all."""
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        return getattr(provider, "sends_inline", None)

    async def _media_pressure(self, session: Session) -> str | None:
        """What in the history's images is near the provider's request limits,
        or None. A compaction then makes room, as it does for tokens.

        Only images inside the request count towards its size. Uploaded ones
        counted too until 2026-12-29, and a session that made pictures was
        summarized every few minutes at a third of its window."""
        limits = self._media_limits()
        count = session.transcript.count_images()
        if count > limits.images * MEDIA_COMPACTION_FRACTION:
            return f"{count} images, and the provider takes {limits.images} per request"
        most = limits.image_bytes * MEDIA_COMPACTION_FRACTION
        inline = self._sends_inline()
        size = session.transcript.cumulative_image_bytes(inline)
        if size > most and inline is not None:
            provider = self.fallback_chain.current if self.fallback_chain else self.provider
            await provider.upload_images(session.transcript.get_messages())
            size = session.transcript.cumulative_image_bytes(inline)
        if size > most:
            return (
                f"{size / 2**20:.0f} MB of images, and a request holds "
                f"{limits.image_bytes / 2**20:.0f} MB"
            )
        return None

    def _media_over_limit(self, session: Session) -> bool:
        limits, transcript = self._media_limits(), session.transcript
        return (
            transcript.count_images() > limits.images
            or transcript.cumulative_image_bytes(self._sends_inline()) > limits.image_bytes
        )

    async def _drop_media_over_limit(self, session: Session) -> None:
        """Take out the oldest images when a compaction could not: the request
        would be refused with them."""
        limits = self._media_limits()
        transcript = session.transcript
        dropped = 0
        if transcript.count_images() > limits.images:
            dropped += transcript.prune_old_tool_result_images(
                keep_recent=limits.images // 2, hard_limit=limits.images,
            ).omitted_images
        inline = self._sends_inline()
        if transcript.cumulative_image_bytes(inline) > limits.image_bytes:
            stats = transcript.prune_cumulative_image_payload(limits.image_bytes, inline)
            dropped += stats.images_before - stats.images_after
        if dropped:
            await self._emit_system_event(SystemEvent(
                type="media_pruning",
                message=(
                    f"Took {dropped} older image{'s' if dropped != 1 else ''} out of the "
                    "model's history: the request was over the provider's limit."
                ),
                details={
                    "omitted_images": dropped,
                    "trigger": "pre_request",
                    "strategy": "request_limit",
                },
            ))

    def _compaction_event_details(
        self,
        result: CompactionResult,
        *,
        trigger: str,
        tokens_before: int | None = None,
        tokens_after: int | None = None,
        effective_window: int | None = None,
        trigger_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Canonical details dict for every compaction system_event.

        Standardized across all triggers (Gap 5). The dashboard and
        renderer pull the same keys regardless of which path produced
        the event; the old per-path variations (request_tokens vs
        context_tokens vs transcript_tokens) are still computed
        downstream but are derived from these canonical fields.
        ``tokens_before`` and ``tokens_after`` must be one measure, as the
        saving is their difference; ``trigger_tokens`` is the reading that
        set the compaction off.
        """
        # canonical pre/post sizes — transcript.estimate_tokens
        # measured before and after append_compaction.
        tx_before = result.tokens_before
        tx_after = result.tokens_after
        # Caller's perspective (e.g. ``_current_context_tokens`` for the
        # runtime path). Falls back to the transcript measurement.
        before = tokens_before if tokens_before is not None else tx_before
        after = tokens_after if tokens_after is not None else tx_after
        # Effective window for pressure-pct math. Defaults to the
        # runner's current provider window minus reserved output budget
        # so any path that doesn't pass effective_window explicitly
        # still ends up with the same denominator.
        if effective_window is None:
            try:
                provider = (
                    self.fallback_chain.current
                    if self.fallback_chain else self.provider
                )
                window = int(getattr(provider, "context_window", 0) or 0)
                reserved = int(getattr(self.config, "max_tokens_per_turn", 0) or 0)
                effective_window = max(1, window - reserved) if window > 0 else None
            except Exception:  # noqa: BLE001
                effective_window = None
        pct_before = (
            round((before / effective_window) * 100, 1)
            if effective_window and effective_window > 0 else None
        )
        pct_after = (
            round((after / effective_window) * 100, 1)
            if effective_window and effective_window > 0 else None
        )
        pct_trigger = (
            round((trigger_tokens / effective_window) * 100, 1)
            if trigger_tokens is not None and effective_window and effective_window > 0
            else None
        )
        return {
            # Canonical token fields (Gap 5).
            "tokens_before": before,
            "tokens_after": after,
            "transcript_tokens_before": tx_before,
            "transcript_tokens_after": tx_after,
            # Back-compat aliases — the renderer's inline marker reads
            # context_tokens_*; remove once that callsite is migrated.
            "context_tokens_before": before,
            "context_tokens_after": after,
            "effective_window": effective_window,
            "pressure_pct_before": pct_before,
            "pressure_pct_after": pct_after,
            "trigger_tokens": trigger_tokens,
            "trigger_pressure_pct": pct_trigger,
            # Counts.
            "entries_removed": result.entries_removed,
            "messages_before": result.messages_before,
            "messages_after": result.messages_after,
            "images_before": result.images_before,
            "images_after": result.images_after,
            # Summary content + size.
            "summary_chars": len(result.summary or ""),
            "summary_preview": (result.summary or "")[:700],
            "summary_text": result.record,
            "summary_signed": getattr(result, "summary_signed", False),
            "summary_tokens": getattr(result, "summary_tokens", 0),
            # Summarizer call accounting (Gap 4) — pass through so the
            # dashboard can show compaction overhead distinct from
            # main-loop spend even before the on_llm_call mirror runs.
            "summarizer_input_tokens": getattr(result, "summarizer_input_tokens", 0),
            "summarizer_output_tokens": getattr(result, "summarizer_output_tokens", 0),
            "summarizer_duration_ms": getattr(result, "summarizer_duration_ms", 0),
            "summarizer_model": getattr(result, "summarizer_model", None),
            "summarizer_cost_usd": getattr(result, "summarizer_cost_usd", None),
            "summarizer_cache_read_tokens": getattr(result, "summarizer_cache_read_tokens", 0),
            "summary_continued_prompt": getattr(result, "summary_continued_prompt", False),
            "resumed_from_previous": getattr(result, "resumed_from_previous", False),
            "trigger": trigger,
            "strategy": "llm_summary",
        }

    async def _ensure_context_room(
        self, session: Session, ctx: RunnerContext
    ) -> None:
        """Before each request: put in the summary that was written meanwhile,
        and wait for one only when the request may not fit without it."""
        await self._fit_media(session)
        # The agent's own compaction leaves its note until its call has a result.
        session.transcript.place_note()
        self._remeasure_after_compaction(session)

        # A summary is the one thing that makes room. Halving old tool results
        # and dropping old screenshots, as this did until 2026-12-28, took away
        # what the agent might still need, and each time rewrote history: the
        # provider reads nothing from its cache past the first changed message,
        # and Claude loses its thinking from there on.
        await self._put_in_summary()
        need = await self._room_needed(session, ctx)
        if need is not None and need.must_wait and self._pending is not None:
            ctx.state = RunnerState.COMPACTING
            await self.finish_summary()
            ctx.state = RunnerState.RUNNING
            need = await self._room_needed(session, ctx)
        if need is not None and (need.must_wait or not self._writes_in_background()):
            await self._compact_now(session, ctx, need)
        if ctx.media_compaction_off or (need is not None and need.media):
            await self._drop_media_over_limit(session)

    async def _room_needed(self, session: Session, ctx: RunnerContext) -> _RoomNeeded | None:
        """Whether the context is large enough to be summarized, and why."""
        provider = self.fallback_chain.current if self.fallback_chain else self.provider
        context_window = int(getattr(provider, "context_window", 0) or 0)
        if context_window <= 0:
            return None
        # The provider rejects a request whose input and max_tokens_per_turn
        # together pass the window, so the space for input is what counts.
        effective_window = max(1, context_window - self.config.max_tokens_per_turn)
        used_tokens = self._current_context_tokens(session)
        usage_fraction = used_tokens / effective_window

        # Past a model's long-prompt price step every call bills at the
        # higher card, so the step is the compaction point when it comes
        # before the window's. A compaction at the step that leaves the
        # context still past it (the system prompt and tools can fill it) is
        # not repeated this run: each one is a summary call and a cache
        # rewrite, and the window's threshold still holds.
        step = None if ctx.price_step_off else self._price_step()
        step_point = int(step * PRICE_STEP_COMPACTION_FRACTION) if step else None
        if step_point is not None and ctx.price_step_compacted:
            ctx.price_step_compacted = False
            if used_tokens > step_point:
                ctx.price_step_off = True
                step_point = None
                logger.info(
                    "Compaction at the price step left %d tokens; compacting at "
                    "the window threshold only for the rest of this run | session=%s",
                    used_tokens, session.id,
                )
        past_window = usage_fraction > CONTEXT_COMPACTION_THRESHOLD
        at_price_step = step_point is not None and used_tokens > step_point and not past_window
        media = None if ctx.media_compaction_off else await self._media_pressure(session)
        if not (past_window or at_price_step or media):
            return None
        return _RoomNeeded(
            used_tokens=used_tokens,
            # Not for the price step: a few calls at the higher card cost less
            # than minutes of waiting.
            must_wait=usage_fraction > SUMMARY_WAIT_FRACTION
            or (media is not None and self._media_over_limit(session)),
            price_step=step if at_price_step else None,
            media=media,
        )

    async def _compact_now(
        self, session: Session, ctx: RunnerContext, need: _RoomNeeded,
    ) -> None:
        """Summarize before the next request goes out, and wait for it."""
        used_tokens, price_step, media = need.used_tokens, need.price_step, need.media
        ctx.state = RunnerState.COMPACTING
        ctx.price_step_compacted = price_step is not None
        # The size after can only be the tokenizer's count (no call has
        # measured the compacted transcript), so the size before is too:
        # the reading that crossed the threshold set against it showed
        # the gap between the two measures as saved.
        try:
            tokens_before = int(session.estimate_tokens())
        except Exception:  # noqa: BLE001
            tokens_before = used_tokens
        await self._emit_system_event(SystemEvent(
            type="compaction_start",
            message=(
                f"Pre-request compaction before the {price_step:,}-token price step..."
                if price_step
                else f"Pre-request compaction ({media})..." if media
                else "Pre-request compaction..."
            ),
            details={
                "tokens_before": tokens_before,
                "trigger_tokens": used_tokens,
                "trigger": "pre_request",
                "price_step_tokens": price_step,
                # The telemetry and the session's compaction log keep it.
                "reason": media,
            },
        ))
        compaction_result = await self._attempt_compaction(session, ctx)
        if compaction_result.success:
            try:
                tokens_after = int(session.estimate_tokens())
            except Exception:  # noqa: BLE001
                tokens_after = compaction_result.tokens_after
            self._mark_context_compacted(tokens_after)
            details = self._compaction_event_details(
                compaction_result,
                trigger="pre_request",
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                trigger_tokens=used_tokens,
            )
            details["price_step_tokens"] = price_step
            await self._emit_system_event(SystemEvent(
                type="compaction_complete",
                message=(
                    f"Pre-request compaction complete: "
                    f"{tokens_before} -> {tokens_after} tokens"
                ),
                details=details,
            ))
        else:
            logger.warning(
                "Pre-request compaction failed | session=%s: %s",
                session.id, compaction_result.error,
            )
            # Say so, as the overflow path does: the bridge holds its
            # compaction-in-flight flag from compaction_start until it
            # hears how the compaction ended.
            await self._emit_system_event(SystemEvent(
                type="compaction_skipped",
                message=f"Pre-request compaction failed: {compaction_result.error or 'unknown'}",
                details={
                    "trigger": "pre_request",
                    "reason": compaction_result.error or "unknown",
                    "tokens_before": tokens_before,
                    "trigger_tokens": used_tokens,
                },
            ))
        ctx.state = RunnerState.RUNNING
        if media:
            # Images that the newest steps alone hold stay: do not try again
            # before each request of this run.
            ctx.media_compaction_off = await self._media_pressure(session) is not None


# ============================================================================
# Convenience Functions
# ============================================================================

async def run_agent_async(
    provider: Any,
    system_prompt: str,
    user_message: str,
    *,
    config: AgentConfig | None = None,
    tools: ToolRegistry | None = None,
    on_stream: StreamCallback | None = None,
    thinking: ThinkingConfig | None = None,
) -> AgentResult:
    """Convenience function to run a single async agent turn with streaming."""
    session = Session.create(
        system_prompt=system_prompt,
        tools=list(tools._tools.values()) if tools else None,
    )
    runner = AsyncAgentRunner(
        provider=provider,
        config=config,
        tool_registry=tools,
        on_stream=on_stream,
        thinking=thinking,
    )
    return await runner.run(session, user_message)


def run_agent(
    provider: ModelProvider,
    system_prompt: str,
    user_message: str,
    *,
    config: AgentConfig | None = None,
    tools: ToolRegistry | None = None,
) -> AgentResult:
    """Convenience function to run a single agent turn."""
    session = Session.create(
        system_prompt=system_prompt,
        tools=list(tools._tools.values()) if tools else None,
    )
    runner = AgentRunner(
        provider=provider,
        config=config,
        tool_registry=tools,
    )
    return runner.run(session, user_message)
