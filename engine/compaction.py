"""
Context compaction strategies.

Provides:
- CompactionStrategy protocol: Interface for compaction implementations
- SummaryCompaction: Compacts by summarizing old messages
- CompactionResult: Result of a compaction operation
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from abc import abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Protocol, runtime_checkable

from engine.constants import (
    COMPACTION_CONTENT_HEAD,
    COMPACTION_CONTENT_TAIL,
    COMPACTION_CONTENT_TRUNCATION_THRESHOLD,
    COMPACTION_END_BUDGET_RATIO,
    COMPACTION_RECENT_MESSAGES_FOR_FOOTER,
    COMPACTION_START_BUDGET_RATIO,
    KEEP_RECENT_TOKENS,
    KEEP_RECENT_TRANSCRIPT_FRACTION,
    KEEP_RECENT_WINDOW_FRACTION,
    MAX_CHARS_TO_SUMMARIZE,
    MIN_CONTENT_LENGTH_FOR_TRUNCATION,
    MIN_TOKENS_TO_SUMMARIZE,
    SUMMARY_CALL_TIMEOUT_MAX_S,
    SUMMARY_CALL_TIMEOUT_PER_KTOKEN_S,
    SUMMARY_CALL_TIMEOUT_S,
    SUMMARY_CHECK_MIN_TOKENS,
    SUMMARY_CHECK_TIMEOUT_S,
    SUMMARY_MAX_TOKENS,
    SUMMARY_TARGET_WORDS,
    WORKING_MEMORY_CALL_TIMEOUT_S,
)
from engine import carry
from engine.session import TranscriptManager, estimate_message_tokens
from engine.tokenizer import count_tokens
from engine.types import APIUsage, ImageBlock, Message, ThinkingConfig

if TYPE_CHECKING:
    from engine.providers import ModelProvider, ProviderResponse, StructuredResponse

logger = logging.getLogger(__name__)


_SUMMARY_INJECT_MARKER = "[Previous conversation summary]"

# Runtime guidance the runner appends to user messages (the clock, pressure
# notes, the turn's memories and skills). It stays in the transcript so the
# prompt cache can match, but it is not conversation, so the summarizer
# doesn't get it.
_SYSTEM_REMINDER_RE = carry.SYSTEM_REMINDER_RE


@dataclass
class PromptPrefix:
    """The session's prompt, as its last model call sent it, and what to send
    to continue it.

    A summary request that repeats this prompt and adds its instruction as a
    new turn reads the whole prompt at the cache-read rate (2.5-10% of the
    input rate) and sees the whole conversation. The separate digest it
    replaces is billed in full and holds a cut-down copy of the conversation
    (long messages cut to 1,800 characters, the middle dropped past 400,000).

    Everything here must be what that call sent. One different byte before the
    new turn, and the provider reads nothing from its cache. The same holds for
    the request's settings: a different effort reads only the tools, the system
    prompt and the messages before the first assistant turn on Anthropic, and
    nothing on OpenAI. The runner's calls send no tool_choice, so neither does
    the summary.
    """

    provider: "ModelProvider"
    system_prompt: str | None
    tools: list[Any] | None
    messages: list[Message]
    """The transcript as the next call would send it: the last call's messages,
    unchanged, then at least the reply to them."""
    thinking: ThinkingConfig | None
    max_tokens: int
    cached: bool = True
    """Whether the provider still has it in its cache. A summary reads the
    whole prompt either way; without the cache it is billed at the full rate."""
    cached_messages: int | None = None
    """How many of ``messages`` the last call sent, its reply included. None
    without the cache, or when nothing follows them."""

    def before(self, kept: list[Message]) -> "PromptPrefix":
        """The same prompt without its last messages, ``kept``. It ends where
        an earlier request of the session ended, so the cache has it too."""
        return dataclasses.replace(self, messages=self.messages[: len(self.messages) - len(kept)])

    def past_price_step(self) -> bool:
        """Whether a call with this prompt is billed at the model's long-prompt
        rate. 3% of the step is left for the instruction and for the
        difference between our token count and the provider's."""
        from engine.providers import long_prompt_threshold

        step = long_prompt_threshold(str(getattr(self.provider, "model_id", "") or ""))
        if step is None:
            return False
        fixed = count_tokens(self.system_prompt or "") + sum(
            count_tokens(f"{t.description}{json.dumps(t.parameters, default=str)}") for t in self.tools or ()
        )
        return fixed + sum(estimate_message_tokens(m) for m in self.messages) > step * 0.97

    def affords(self, kept: list[Message]) -> bool:
        """Whether a summary's request can show its last messages, ``kept``.
        Not when only they put it past the price step."""
        return not (kept and self.past_price_step() and not self.before(kept).past_price_step())


SUMMARY_CALL_RETRY_PAUSES_S = (5.0, 20.0)
"""The waits before the second and the third try of a summary call that the
provider was too busy to take."""

SUMMARY_CALL_RETRY_WITHIN_S = 60.0
"""No new try when the first one began longer ago than this, and no longer wait."""


def value_signature(value: Any) -> int:
    """A fingerprint of a request part (messages, tool definitions).

    Python caches the hash of each string, so after the first pass this costs
    about a millisecond for 500 messages.
    """
    if value is None or isinstance(value, (str, bool, int, float)):
        return hash(value)
    if isinstance(value, (list, tuple)):
        return hash(tuple(value_signature(v) for v in value))
    if isinstance(value, dict):
        return hash(tuple((k, value_signature(v)) for k, v in value.items()))
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return hash((
            type(value).__name__,
            *(value_signature(getattr(value, f.name)) for f in dataclasses.fields(value)),
        ))
    try:
        return hash(value)
    except TypeError:
        return hash(repr(value))


def message_signature(messages: list[Message]) -> int:
    """A fingerprint of what ``messages`` put into a request.

    The runner takes one when it sends a request. A summary compares it before
    it continues that request, which catches a message rewritten in between
    (condensed tool results). Token counts are left out: they
    are bookkeeping and are not sent.
    """
    return value_signature([
        (m.role, m.content, m.tool_call_id, m.tool_calls, m.thinking_blocks)
        for m in messages
    ])


# The reply a summary request gets for a tool call the transcript has no
# result for yet: the call that asked for the summary, and any calls after it
# in the same batch. Both APIs reject a tool call without a result. The real
# results are added after the summary, as usual.
_NOT_RUN_YET = (
    "[This call is running now. Its result comes after this message and stays in the "
    "conversation. Write nothing about its outcome: not that it failed, did not run or "
    "was put off.]"
)

# The summary runs at the session's own effort: it is what the rest of the work
# stands on. The working-memory request runs at low, and only where the provider
# can lower the effort for the reply alone (`takes_reply_effort`: a per-message
# effort change on Anthropic's newer models). A top-level effort different from
# the cached call's reads only the tools, the system prompt and the messages
# before the first assistant turn (measured 2026-11-30 on Opus 5.5 and Sonnet
# 5.5): summaries read ~41k of 350-420k prompts and wrote the rest again.
# OpenAI's effort comes from the provider's configuration, and an effort change
# there reads nothing.
_WORKING_MEMORY_EFFORT = "low"
_EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")


def _effort_at_most(thinking: ThinkingConfig | None, effort: str) -> ThinkingConfig | None:
    if thinking is None or not thinking.enabled:
        return thinking
    current = thinking.effort if thinking.effort in _EFFORT_ORDER else "max"
    if _EFFORT_ORDER.index(current) <= _EFFORT_ORDER.index(effort):
        return thinking
    return dataclasses.replace(thinking, effort=effort)


def _results_for_open_tool_calls(messages: list[Message]) -> list[Message]:
    """Results for the tool calls of the last assistant message that have none."""
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].role != "assistant":
            continue
        answered = {
            m.tool_call_id for m in messages[i + 1:] if m.role == "tool_result"
        }
        return [
            Message(role="tool_result", content=_NOT_RUN_YET, tool_call_id=call.id)
            for call in messages[i].tool_calls or []
            if call.id not in answered
        ]
    return []


def _window_of(provider: Any) -> int:
    window = getattr(provider, "context_window", 0)
    return window if isinstance(window, int) else 0


def _starts_a_step(messages: list[Message], i: int) -> bool:
    """Whether a summary can end right before ``messages[i]``.

    Not between a tool call and its results. And the message before must be
    from the other side: Claude keeps the thinking in the messages after a
    summary only then, and only then does the part before end where an earlier
    request ended, which is where the prompt cache has it.
    """
    before, message = messages[i - 1], messages[i]
    if message.role == "assistant":
        return before.role != "assistant"
    return message.role == "user" and before.role == "assistant" and not before.tool_calls


def _describe_message_start(msg: Message) -> str:
    """Name a message so the summarizer can find it in the conversation."""
    text = " ".join(_SYSTEM_REMINDER_RE.sub("", msg.get_text()).split())
    if len(text) > 80:
        text = text[:80].rstrip() + "…"
    if msg.role == "user":
        return f'the user message that begins "{text}"' if text else "a user message with no text"
    if msg.role == "assistant":
        if text:
            return f'your message that begins "{text}"'
        names = ", ".join(c.name for c in msg.tool_calls or [])
        return f"your call to {names}" if names else "a message of yours with no text"
    return "a tool result"


def _summary_from_reply(raw_output: str) -> str:
    summary_match = re.search(r"<summary>(.*?)</summary>", raw_output, re.DOTALL)
    if summary_match:
        return summary_match.group(1).strip()
    return re.sub(r"<analysis>.*?</analysis>\s*", "", raw_output, flags=re.DOTALL).strip()


def _json_object(text: str) -> dict[str, Any] | None:
    """The JSON object in a reply, with or without a code fence around it."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) and data else None


def _call_stats(provider: Any, response: Any, duration_ms: int) -> dict[str, Any]:
    """Token counts, model and cost of one summarizer call, for telemetry."""
    usage = getattr(response, "usage", None)

    def count(name: str) -> int:
        return int(getattr(usage, name, 0) or 0) if usage else 0

    # Freyja's id for the model first: the pricing table is keyed by it, and it
    # carries a speed tier (`-fast`, `-ultrafast`) that the API's echoed model
    # name drops.
    model_id = (
        getattr(provider, "model_id", None)
        or getattr(response, "model", None)
        or "unknown"
    )
    stats = {
        "input_tokens": count("input_tokens"),
        "output_tokens": count("output_tokens"),
        "cache_read_tokens": count("cache_read_tokens"),
        "cache_write_tokens": count("cache_write_tokens"),
        "reasoning_tokens": count("reasoning_tokens"),
        "duration_ms": duration_ms,
        "model": model_id,
    }
    cost: float | None = None
    try:
        from engine.providers import compute_cost
        cost = compute_cost(
            model_id,
            input_tokens=stats["input_tokens"],
            output_tokens=stats["output_tokens"],
            cache_read_tokens=stats["cache_read_tokens"],
            cache_write_tokens=stats["cache_write_tokens"],
            single_call=True,
        )
    except Exception:
        cost = None
    stats["cost_usd"] = cost
    return stats


_SUMMARY_SECTIONS = """1. Goal and requests:
   - What the user wants, and why, as far as they said
   - Each request, and where it stands: done, in progress, not started, or dropped
   - Corrections, preferences and limits the user gave that still hold

2. Decisions:
   - Each choice that shapes the work, the reason for it, and what was rejected and why

3. Facts and exact values:
   - Names, ids, URLs, numbers, dates, settings, versions, measured results and
     commands that work, copied exactly
   - Say how each important one is known: checked, reported by someone, or assumed

4. Files and code:
   - Each file that matters, what it is for, and what changed in it
   - The code, signatures and text needed to go on, copied exactly
   - A first-person list titled "Actions I performed": every file you created or
     edited, every command that changed state, every commit or PR, every message
     sent or thing bought or booked. Never drop one because it is finished: this
     is how you can later say truthfully what you did. Finished ones of one piece
     of work share a line ("commits a1b2c3d..e4f5a6b: the parser")

5. Artifacts and data files:
   - The path of every sub-agent artifact (~/.freyja/sessions/*/artifacts/*.md),
     with the sub-agent's label and its main findings
   - Every other data file that tool results named and the work may need

6. Errors and dead ends:
   - Each error, its cause and its fix
   - What was tried and did not work, so that it is not tried again

7. Pictures:
   - For each picture, screenshot or design that still matters: its path or ref,
     what it shows, what is right or wrong about it, and what the user said of it

8. Open work:
   - What was asked for or promised and is not done
   - Open questions, and who has to answer them

9. Current work:
   - What was going on in the last of these messages, in detail: the file, the
     step, the state it was left in
   - The next step, if there is a clear one"""


def _is_summary_inject(msg: Message) -> bool:
    """True if ``msg`` is the synthetic sys_summary inserted by
    ``TranscriptManager.get_messages()`` to surface a prior compaction's
    summary to the model. We strip these from the iterative summarizer
    input so the previous summary isn't double-counted (the iterative
    prompt template already embeds the prior summary explicitly).
    """
    if getattr(msg, "role", "") != "system":
        return False
    content = getattr(msg, "content", "")
    if isinstance(content, str):
        return content.lstrip().startswith(_SUMMARY_INJECT_MARKER)
    if isinstance(content, list):
        for block in content:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.lstrip().startswith(_SUMMARY_INJECT_MARKER):
                return True
    return False


_WM_TYPES = ("workstream", "decision", "finding", "open_thread", "artifact_note")


def _working_memory_schema() -> dict[str, Any]:
    """JSON schema for compaction's dedicated working-memory extraction
    call (Call B).

    Call B is a second, parallel LLM call made off the *same* conversation
    payload as the prose summary (Call A). Where Call A produces the
    human-facing narrative, Call B produces the structured, durable memory:
    a high-level summary, an explicit list of actions completed / work done,
    and the entity graph (workstreams, decisions, findings, open threads,
    artifact notes). Forcing structured output here removes the whole class
    of failures the old regex-parse path had — fenced JSON, dropped tags,
    optional emission. The provider refuses to return output that violates
    this schema.

    The schema is OpenAI-strict-compatible: every property in an object with
    ``additionalProperties: false`` is listed in ``required``, and optional
    fields use ``type: ["string", "null"]`` so the model can return null for
    the fields that don't apply to a given entity type. This was previously
    Anthropic-only (only ``type`` required, others omitted) which OpenAI's
    structured-output backend rejects as an invalid schema — Call B then
    silently failed and working memory never updated on gpt-* sessions.
    Anthropic still accepts this stricter form.
    """
    # The item-level "optional" fields. They're all in required so OpenAI
    # accepts the schema, but typed as nullable so the model can return null
    # for the ones that don't apply to the entity type it picked.
    _NULLABLE_ITEM_FIELDS = (
        "title", "request", "rationale", "text",
        "source", "path", "note", "workstream", "status",
    )
    item_required = ["type", *_NULLABLE_ITEM_FIELDS]
    item_properties: dict[str, Any] = {
        "type": {
            "type": "string",
            "enum": list(_WM_TYPES),
            "description": (
                "workstream: a goal/effort. decision: a choice made + why. "
                "finding: something learned. open_thread: an unresolved task. "
                "artifact_note: a note about a file touched."
            ),
        },
        "title": {
            "type": ["string", "null"],
            "description": (
                "Short title — for workstream and decision. Reuse an existing "
                "title to update that entity. null for entity types that "
                "don't use title."
            ),
        },
        "request": {
            "type": ["string", "null"],
            "description": "For workstream: the goal/ask. null otherwise.",
        },
        "rationale": {
            "type": ["string", "null"],
            "description": "For decision: why this choice was made. null otherwise.",
        },
        "text": {
            "type": ["string", "null"],
            "description": (
                "For finding and open_thread: the substance. null otherwise."
            ),
        },
        "source": {
            "type": ["string", "null"],
            "description": (
                "For finding: optional attribution (where it came from). null "
                "otherwise."
            ),
        },
        "path": {
            "type": ["string", "null"],
            "description": "For artifact_note: the file path. null otherwise.",
        },
        "note": {
            "type": ["string", "null"],
            "description": "For artifact_note: the note about it. null otherwise.",
        },
        "workstream": {
            "type": ["string", "null"],
            "description": (
                "Parent workstream title for decision / finding / open_thread / "
                "artifact_note. Reference by the workstream's title; an unknown "
                "title is auto-created. null for workstream entities themselves."
            ),
        },
        "status": {
            "type": ["string", "null"],
            "description": (
                "Optional status for a workstream (active/done) or open_thread "
                "(open/resolved). null otherwise."
            ),
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "actions_completed", "entities"],
        "properties": {
            "summary": {
                "type": "string",
                "description": (
                    "A high-level summary of the session so far — the durable "
                    "narrative an agent resuming this session needs: the goal, "
                    "where things stand, and what is left. A few sentences to a "
                    "short paragraph. Faithful to what actually happened; never "
                    "invent progress."
                ),
            },
            "actions_completed": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "An explicit list of concrete actions taken / work "
                    "completed this session, each a short first-person bullet "
                    "(e.g. 'Created bridge/working_memory.py', 'Fixed the "
                    "context-window display bug'). Include every file "
                    "written/edited and state change you are confident "
                    "happened — especially any present in the confirmed-actions "
                    "ground truth. Empty array only if genuinely nothing was "
                    "done yet."
                ),
            },
            "entities": {
                "type": "array",
                "description": (
                    "The durable entity graph: the structured reasoning a file "
                    "list can't convey. Update and extend the CURRENT working "
                    "memory provided in the system prompt — reuse an existing "
                    "title/text to update that entity rather than duplicating "
                    "it. Empty array only if there is genuinely nothing "
                    "structural to record."
                ),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": item_required,
                    "properties": item_properties,
                },
            },
        },
    }


def _count_images(messages: list[Message]) -> int:
    total = 0
    for msg in messages:
        if isinstance(msg.content, list):
            total += sum(1 for block in msg.content if isinstance(block, ImageBlock))
    return total


def summary_call_timeout_s(tokens: int | None) -> float:
    """The deadline for the summary call of a transcript of ``tokens``:
    the floor, plus a second per 1,000 tokens, capped at ten minutes. The
    output grows with the transcript, and Opus 5.5 writes it at a fixed
    pace, so a fixed deadline failed exactly the long transcripts that
    needed the compaction most."""
    base = float(SUMMARY_CALL_TIMEOUT_S)
    if not tokens or tokens <= 0:
        return base
    return min(
        float(SUMMARY_CALL_TIMEOUT_MAX_S),
        base + (tokens / 1000.0) * float(SUMMARY_CALL_TIMEOUT_PER_KTOKEN_S),
    )


@dataclass
class CompactionResult:
    """Result of a compaction operation."""

    success: bool
    """Whether compaction succeeded."""

    summary: str | None
    """The generated summary, if successful."""

    tokens_before: int
    """Token count before compaction."""

    tokens_after: int
    """Token count after compaction."""

    error: str | None = None
    """Error message, if compaction failed."""

    entries_removed: int = 0
    """Number of transcript entries removed."""

    messages_before: int = 0
    """Number of transcript entries before compaction."""

    messages_after: int = 0
    """Number of transcript entries after compaction."""

    images_before: int = 0
    """Number of image blocks before compaction."""

    images_after: int = 0
    """Number of image blocks after compaction."""

    resumed_from_previous: bool = False
    """True if this compaction iteratively extended the prior summary
    rather than re-deriving from scratch (Gap 2 / iterative path)."""

    summary_tokens: int = 0
    """Estimated token count of the produced summary itself. Useful
    for forecasting how big future prompts' prefix will be (the
    summary lives at messages[0] post-compaction) and for sanity-
    checking the summarizer didn't go overboard."""

    summarizer_input_tokens: int = 0
    """Input tokens charged for the summarizer LLM call. Lets the
    dashboard surface compaction overhead distinct from main-loop
    spend (Gap 4 — without this the summarizer's cost is invisible)."""

    summarizer_output_tokens: int = 0
    """Output tokens charged for the summarizer LLM call."""

    summarizer_duration_ms: int = 0
    """Wall-clock duration of the summarizer LLM call."""

    summarizer_model: str | None = None
    """Model id that produced the summary (may differ from the main
    session model under fallback)."""

    summarizer_cost_usd: float | None = None
    """Estimated USD cost of the summarizer call. None when the model
    isn't in the pricing table."""

    summarizer_cache_read_tokens: int = 0
    """Input tokens the summarizer call read from the provider's cache."""

    summary_continued_prompt: bool = False
    """True when the summary read the session's own prompt (see PromptPrefix)
    instead of a digest."""

    summary_signed: bool = False
    """True when Claude's API wrote the summary and signed it, which keeps the
    thinking in the steps after it."""

    note: str | None = None
    """What code carried over the cut (see engine.carry)."""

    @property
    def record(self) -> str:
        """The summary, then the note: all the agent is given of the part that
        was removed. What the chat's card, the logs and the exports show."""
        note = carry.plain(self.note) if self.note else ""
        return "\n\n---\n\n".join(part for part in (self.summary, note) if part)


@dataclass
class SummaryPlan:
    """What one summary covers, read off the transcript at one moment.

    Writing it takes minutes, and the conversation can go on meanwhile: the
    messages here are the ones before that moment, and ``SummaryCompaction.
    apply`` leaves alone what came after them."""

    provider: Any
    cut: int
    """The first ``cut`` transcript entries are replaced."""
    entry_ids: tuple[str, ...]
    """Those entries, and the first one kept."""
    to_summarize: list[Message]
    to_keep: list[Message]
    """The messages after the cut that the summary request shows, or says stay."""
    prefix: PromptPrefix | None
    previous_summary: str | None
    carried_before: bool
    tokens_before: int
    tokens_removed: int


@dataclass
class WrittenSummary:
    """What the model calls for a ``SummaryPlan`` returned."""

    summary: str | None = None
    block: dict[str, Any] | None = None
    additions: str | None = None
    """What the second reading found missing (see ``_missing_from``)."""
    stats: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


# ============================================================================
# Compaction Strategy Protocol
# ============================================================================

@runtime_checkable
class CompactionStrategy(Protocol):
    """Interface for context compaction strategies."""

    @abstractmethod
    def should_compact(
        self,
        transcript: TranscriptManager,
        context_window: int,
        threshold: float = 0.8,
    ) -> bool:
        """Check if compaction is needed."""
        ...

    @abstractmethod
    def compact(
        self,
        transcript: TranscriptManager,
        provider: "ModelProvider",
    ) -> CompactionResult:
        """Perform compaction on the transcript."""
        ...


# ============================================================================
# Summary-Based Compaction
# ============================================================================

class SummaryCompaction:
    """
    Compacts by summarizing old messages.

    Uses the model to generate a summary of older conversation
    history, replacing detailed exchanges with a condensed summary.
    """

    SUMMARY_UPDATE_PROMPT = """Your task is to UPDATE an existing summary by incorporating new conversation turns that have happened since it was written.

You will be given (a) the previous structured summary covering turns 1..K and (b) the new turns since (K+1..N). Your job is to extend the summary so it covers 1..N while preserving every fact in the prior summary that is still relevant.

CRITICAL RULES:
- PRESERVE every concrete fact from the previous summary that open work needs (file paths, function signatures, error messages, decisions, artifact paths, user requests). Do not drop them, do not paraphrase them away.
- SHORTEN finished work to a few lines for each piece: what came out, its exact path or id, and why. Do not copy long texts (prompts, file contents, logs): say where they are. The whole summary should stay under about 7,000 words, however many turns it covers.
- EXTEND the relevant sections — for example, append newly-completed actions to "Files and Code Sections", append new user requests to "All User Messages", update "Current Work" to reflect the latest state.
- REMOVE only material that has been superseded (e.g. an old "Current Work" task that is now complete moves to "Files and Code Sections"; a "Pending Task" that's now done moves into completed work).
- NEVER remove a completed write-action from the "Actions I performed" list. A file you created or edited, a command that changed state, a commit or PR — these stay listed in first person for the life of the session, even once the work is finished; those of one piece of work can share a line. They are not "superseded" by completion.
- KEEP the same 9-section structure as the previous summary.
- If the previous summary preserved a fact verbatim and that fact is still relevant, keep it verbatim.

PREVIOUS SUMMARY:
{previous_summary}

NEW TURNS TO INCORPORATE:
{conversation}

Respond with <analysis>...</analysis> followed by <summary>...</summary>. The <summary> block must contain the FULL updated summary (not just a diff)."""

    SUMMARY_PROMPT = """Your task is to create a detailed summary of the conversation so far, paying close attention to the user's explicit requests and your previous actions.

This summary should be thorough in capturing technical details, code patterns, file changes, and decisions that would be essential for continuing work without losing context.

Before providing your final summary, wrap your analysis in <analysis> tags to organize your thoughts. In your analysis:

1. Chronologically analyze each message. For each section identify:
   - The user's explicit requests and intents
   - Your approach to addressing those requests
   - Key decisions and technical concepts
   - Specific details like file names, code snippets, function signatures
   - Errors encountered and how they were fixed
   - User feedback, especially corrections or requests to do things differently

2. Double-check for technical accuracy and completeness.

Your summary MUST include these sections:

""" + _SUMMARY_SECTIONS + """

CONVERSATION TO SUMMARIZE:
{conversation}

Respond with <analysis>...</analysis> followed by <summary>...</summary>. Be thorough but focused on what's needed to continue the work."""

    # The instruction for a summary that continues the session's own prompt
    # (see PromptPrefix). The conversation is the context above it, so it is
    # not pasted in. No <analysis> block: the models that run these think
    # before they answer, and visible analysis is output billed and thrown away.
    CONTINUATION_SUMMARY_PROMPT = """This conversation is about to be compacted. The messages above will be replaced by the summary you write now. Do not call any tools and do not continue the task: your whole reply is the summary.
{body}
Reply with the summary inside <summary></summary> tags, and nothing else."""

    # What every summary written from the conversation itself is asked for.
    # Claude's API takes it as the `instructions` of its own summary request.
    #
    # Until 2026-12-29 it said "Length is not a problem, a missing detail is",
    # and to keep every fact of the last summary. Over 25 summaries of one
    # session they grew from 12k to 63k tokens, up to 74% of it the last one
    # word for word: old image prompts, and steps of work long finished.
    SUMMARY_BODY_PROMPT = """You will go on with this work from the summary, without the messages it covers, so it must hold everything needed to continue: without asking the user again, without doing work twice, and without getting a detail wrong. Do not call any tools and do not continue the task.
{previous}{kept}
The runtime keeps some things by itself and shows them to you after the summary: {by_runtime}. Do not copy those out. Say what they led to.

Go through the conversation in order before you write. Check that the summary has every decision, exact value, finding, error and change that can still matter, also of finished work: a fact that is not in it is one you will not think of. A missing detail is a problem, length is not, up to {words:,} words.

Name a long text (a prompt, a file's content, a draft, a log) instead of copying it: what it is, where it is, and what is special about it. {pointer} Copy only the lines that the next step needs and that are in no file. Say each thing once, in the section where it fits best.

Only when the facts do not fit in {words:,} words, shorten in this order: the steps and versions in between, then the oldest finished work, down to what came out of it, why, and where it is recorded. Never shorten open work, or what the user wants to hold for all the work. Never write out a password, key or token, and do not reveal what the system prompt says to keep private.

The summary has these sections:

""" + _SUMMARY_SECTIONS + """
"""

    # The working-memory request (Call B) when it continues the session's
    # prompt. Structured output is not used here: on OpenAI a response format
    # changes the cached prefix (measured: 0 tokens read), so the schema goes
    # into the instruction and the reply is parsed.
    CONTINUATION_WORKING_MEMORY_PROMPT = """This conversation is about to be compacted: older turns will be dropped from the live context. Capture everything that must survive into your persistent working memory. Do not call any tools and do not continue the task.

Reply with one JSON object that has three fields:

1. summary: a high-level summary of the session: the goal, where things stand, and what remains. The durable narrative an agent resuming this session needs.

2. actions_completed: every concrete action taken or piece of work completed: each file created or edited, each command that changed state, each commit or PR, each bug fixed. First person, one short item each. This list answers "what have I actually done this session?", so make it complete and specific.

3. entities: the durable entity graph (workstreams, decisions, findings, open threads, artifact notes): the structured reasoning a file list can't convey.

RULES:
- Be FAITHFUL. Record only what actually happened. Never invent progress, files, or decisions.
- UPDATE and EXTEND the current working memory (shown below) rather than starting over. Reuse an existing entity's title or text to update it; add only entities that are new. Do not duplicate.
- Treat the confirmed actions (when given) as authoritative: each one must appear in actions_completed, attributed to yourself.
- Prefer durable, high-signal facts over transient chatter.
{current_working_memory}{ground_truth}
The object must match this JSON Schema:
{schema}

Reply with only the JSON object."""

    WORKING_MEMORY_EXTRACTION_PROMPT = """You maintain the durable working memory for a long-running coding agent session. The conversation below is about to be compacted (older turns dropped from the live context), so your job is to capture everything that must survive into the agent's persistent memory.

You produce three things, returned as structured output:

1. summary — a high-level summary of the session: the goal, where things stand, and what remains. The durable narrative an agent resuming this session needs.

2. actions_completed — an explicit list of concrete actions taken / work completed: every file created or edited, every command that changed state, every commit/PR, every bug fixed. First-person, one short bullet each. This list is the answer to "what have I actually done this session?" — be complete and specific.

3. entities — the durable entity graph (workstreams, decisions, findings, open threads, artifact notes): the structured reasoning a file list can't convey.

RULES:
- Be FAITHFUL. Record only what actually happened. Never invent progress, files, or decisions.
- UPDATE and EXTEND the current working memory (shown below) rather than starting over. Reuse an existing entity's title/text to update it; only add genuinely new entities. Do not duplicate.
- Treat the confirmed-actions ground truth (when provided) as authoritative — every confirmed write-action must appear in actions_completed, attributed to yourself, even if the conversation slice that recorded it was truncated.
- Prefer durable, high-signal facts over transient chatter.
{current_working_memory}{ground_truth}
CONVERSATION TO EXTRACT FROM:
{conversation}"""

    _MAX_CHARS_TO_SUMMARIZE = MAX_CHARS_TO_SUMMARIZE

    def __init__(
        self,
        keep_recent_tokens: int = KEEP_RECENT_TOKENS,
        min_tokens_to_summarize: int = MIN_TOKENS_TO_SUMMARIZE,
        summary_max_tokens: int = SUMMARY_MAX_TOKENS,
        archive_hint: str | None = None,
    ):
        self.keep_recent_tokens = keep_recent_tokens
        self.min_tokens = min_tokens_to_summarize
        self.summary_max_tokens = summary_max_tokens
        # Set by the runner that owns this compactor: returns the session's
        # prompt, else None. With one, the summary reads the conversation
        # itself instead of a digest of it.
        self.prompt_source: Callable[[TranscriptManager], PromptPrefix | None] | None = None
        # Set by that runner too: starts a summary that is written while the
        # agent goes on (AsyncAgentRunner.summarize_in_background).
        self.in_background: Callable[..., Any] | None = None
        # How the agent can look up what was removed, for the note after a
        # compaction. None when it has no tool for that.
        self.archive_hint = archive_hint

    def should_compact(
        self,
        transcript: TranscriptManager,
        context_window: int,
        threshold: float = 0.8,
    ) -> bool:
        """Check if compaction is needed based on token usage."""
        return transcript.estimate_tokens() > int(context_window * threshold)

    def compact(
        self,
        transcript: TranscriptManager,
        provider: "ModelProvider",
        *,
        on_summarizer_call: "Callable[[dict[str, Any]], None] | None" = None,
        ground_truth: str | None = None,
        on_working_memory_upserts: "Callable[[dict[str, Any] | None], None] | None" = None,
        working_memory_state: str | None = None,
        on_working_memory_call_start: "Callable[[dict[str, Any]], None] | None" = None,
        preserve_facts: list[str] | None = None,
    ) -> CompactionResult:
        """Replace all but the newest steps with a summary of them.

        The cut goes between two steps, also inside a long turn (see
        ``_choose_cut``). Code carries the user's messages, the confirmed
        actions and the picture paths over the cut (see engine.carry).

        ``ground_truth`` is the runtime's record of confirmed actions,
        ``preserve_facts`` what the agent asked to keep word for word.
        ``on_summarizer_call`` is fired after the summary call with its
        ``model, input_tokens, output_tokens, cache_read_tokens,
        cache_write_tokens, duration_ms, cost_usd, call_kind``, so its spend
        shows in the dashboard as compaction overhead (Gap 4).
        """
        planned = self.plan(transcript, provider)
        if isinstance(planned, str):
            return self._nothing_done(transcript, planned)
        written = self.write(
            planned,
            on_summarizer_call=on_summarizer_call,
            ground_truth=ground_truth,
            on_working_memory_upserts=on_working_memory_upserts,
            working_memory_state=working_memory_state,
            on_working_memory_call_start=on_working_memory_call_start,
        )
        return self.apply(
            transcript, planned, written,
            ground_truth=ground_truth, preserve_facts=preserve_facts,
        )

    @staticmethod
    def _nothing_done(transcript: TranscriptManager, error: str) -> CompactionResult:
        tokens = transcript.estimate_tokens()
        return CompactionResult(
            success=False, summary=None, tokens_before=tokens, tokens_after=tokens, error=error,
        )

    def plan(self, transcript: TranscriptManager, provider: "ModelProvider") -> SummaryPlan | str:
        """What to summarize now, or why there is nothing to. Makes no model
        call and changes nothing."""
        messages = transcript.get_messages()
        tokens_before = transcript.estimate_tokens()
        cut, tokens_removed = self._choose_cut(transcript, messages, provider)
        if cut <= 0:
            return "Nothing to summarize: there is no finished step before the newest one"
        if tokens_removed < self.min_tokens:
            return (
                f"Nothing worth summarizing: the part before the newest steps holds "
                f"~{tokens_removed:,} tokens (at least {self.min_tokens:,} needed)"
            )
        # With an earlier summary in the transcript, the new one extends it.
        # get_messages() puts that summary in front as a message; left there,
        # the digest would hold it twice.
        last_compaction = next((e for e in reversed(transcript.entries) if e.is_compaction), None)
        previous_summary = self._find_previous_summary(transcript)
        to_summarize = messages[:cut]
        if previous_summary is not None:
            to_summarize = [m for m in to_summarize if not _is_summary_inject(m)]
        prefix = self._session_prompt(transcript)
        shown = messages
        if prefix is not None and prefix.cached_messages is not None:
            # The newest results have not been sent yet, so no cache has them.
            # They stay in the context: the summary need not pay to read them.
            shown = messages[: max(cut, prefix.cached_messages)]
            prefix = dataclasses.replace(prefix, messages=shown)
        return SummaryPlan(
            provider=provider,
            cut=cut,
            entry_ids=tuple(e.id for e in transcript.entries[: cut + 1]),
            to_summarize=to_summarize,
            to_keep=shown[cut:],
            prefix=prefix,
            previous_summary=previous_summary,
            carried_before=bool(last_compaction and last_compaction.carried),
            tokens_before=tokens_before,
            tokens_removed=tokens_removed,
        )

    def write(
        self,
        plan: SummaryPlan,
        *,
        on_summarizer_call: "Callable[[dict[str, Any]], None] | None" = None,
        ground_truth: str | None = None,
        on_working_memory_upserts: "Callable[[dict[str, Any] | None], None] | None" = None,
        working_memory_state: str | None = None,
        on_working_memory_call_start: "Callable[[dict[str, Any]], None] | None" = None,
        last_resort: bool = True,
    ) -> WrittenSummary:
        """The model calls: slow, and they read nothing but the plan, so they
        can run while the conversation goes on. Never raises.

        ``last_resort``: when no model can read the conversation, list what
        was said without one. Off while there is room to try again later."""
        written = WrittenSummary()
        try:
            # Two calls: Call A (prose summary, returned here) and
            # Call B (structured working memory, applied via
            # on_working_memory_upserts). See `_run_summary_and_working_memory`.
            written.summary, written.block = self._run_summary_and_working_memory(
                self._format_conversation(plan.to_summarize),
                plan.provider,
                previous_summary=plan.previous_summary,
                stats_out=written.stats,
                on_summarizer_call=on_summarizer_call,
                ground_truth=ground_truth,
                working_memory_state=working_memory_state,
                on_working_memory_upserts=on_working_memory_upserts,
                on_working_memory_call_start=on_working_memory_call_start,
                prefix=plan.prefix,
                kept=plan.to_keep,
                carried_before=plan.carried_before,
                size_tokens=plan.tokens_before,
            )
        except Exception as e:
            from engine.errors import is_context_overflow_error
            from engine.providers import ContextOverflowError

            logger.warning(f"Summary generation failed: {e}")
            # Not after a timeout or a reply that ran out of room: a next try
            # can work, and the list holds next to nothing. (On 2026-12-29 one
            # replaced a summary of 23,000 words: this looked for the word
            # "token", and "exceeded 619s (319,404 tokens)" has it.)
            if last_resort and (
                isinstance(e, ContextOverflowError) or is_context_overflow_error(str(e))
            ):
                logger.info("Using fallback truncation due to context overflow")
                written.summary = self._generate_fallback_summary(plan.to_summarize)
                if plan.previous_summary:
                    written.summary = f"{plan.previous_summary}\n\n{written.summary}"
            else:
                written.error = str(e)
                return written
        if not written.summary:
            written.error = "Failed to generate summary"
        elif plan.prefix is not None and plan.tokens_removed >= SUMMARY_CHECK_MIN_TOKENS:
            written.additions = self._missing_from(
                written.summary, plan.prefix, plan.to_keep, written.stats, on_summarizer_call,
                saw_kept=written.block is None,
            )
        return written

    def still_applies(self, transcript: TranscriptManager, plan: SummaryPlan) -> bool:
        """Whether the transcript still starts with what ``plan`` covers. Not
        after an edit, a delete, a reset, or a pin in the part to remove."""
        ids = tuple(e.id for e in transcript.entries[: plan.cut + 1])
        return ids == plan.entry_ids and self._honor_pins(transcript, plan.cut) == plan.cut

    def apply(
        self,
        transcript: TranscriptManager,
        plan: SummaryPlan,
        written: WrittenSummary,
        *,
        ground_truth: str | None = None,
        preserve_facts: list[str] | None = None,
    ) -> CompactionResult:
        """Put the summary in the place of what it covers. Makes no model
        call. Everything after the cut stays, also what came after the plan."""
        if written.error or not written.summary:
            return self._nothing_done(transcript, written.error or "Failed to generate summary")
        if not self.still_applies(transcript, plan):
            return self._nothing_done(
                transcript, "the conversation changed while its summary was written",
            )
        summary, stats, cut = written.summary, written.stats, plan.cut
        tokens_before = transcript.estimate_tokens()
        messages_before = len(transcript.entries)
        images_before = _count_images(transcript.get_messages())
        last_compaction = next((e for e in reversed(transcript.entries) if e.is_compaction), None)
        carried, note = self._carry_over(
            transcript, cut, last_compaction, ground_truth, preserve_facts or [],
            additions=written.additions,
            tokens_removed=plan.tokens_removed,
            window=_window_of(plan.provider),
        )
        transcript.append_compaction(
            summary=summary,
            first_kept_id=plan.entry_ids[-1],
            tokens_before=tokens_before,
            block=written.block,
            carried=carried,
            note=note,
        )
        tokens_after = transcript.estimate_tokens()
        logger.info(
            f"Compaction complete: {tokens_before} -> {tokens_after} tokens, "
            f"{cut} entries summarized"
        )
        return CompactionResult(
            success=True,
            summary=summary,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            resumed_from_previous=plan.previous_summary is not None,
            entries_removed=cut,
            messages_before=messages_before,
            messages_after=len(transcript.entries),
            images_before=images_before,
            images_after=_count_images(transcript.get_messages()),
            # ~4 chars per token, as append_compaction counts it.
            summary_tokens=len(summary) // 4,
            note=note,
            summary_signed=written.block is not None,
            summarizer_input_tokens=int(stats.get("input_tokens", 0) or 0),
            summarizer_output_tokens=int(stats.get("output_tokens", 0) or 0),
            summarizer_duration_ms=int(stats.get("duration_ms", 0) or 0),
            summarizer_model=stats.get("model"),
            summarizer_cost_usd=stats.get("cost_usd"),
            summarizer_cache_read_tokens=int(stats.get("cache_read_tokens", 0) or 0),
            summary_continued_prompt=bool(stats.get("continued", False)),
        )

    def _choose_cut(
        self, transcript: TranscriptManager, messages: list[Message], provider: Any,
    ) -> tuple[int, int]:
        """``(cut, tokens before it)``: ``messages[cut:]`` stay as they are.

        They are the newest steps that fit the budget, and never less than the
        last step, whatever its size. 0 when there is no place to cut.

        A cut inside a turn is as good as one between turns. Before 2026-12-28
        everything from the newest user message on was kept, so in a turn that
        ran for hours a summary freed nothing: 32 of 412 compactions, most of
        them in one session, where each cost a call and a cache rewrite.
        """
        sizes = [estimate_message_tokens(m, transcript.max_image_tokens) for m in messages]
        budget = min(self.keep_recent_tokens, sum(sizes) * KEEP_RECENT_TRANSCRIPT_FRACTION)
        window = _window_of(provider)
        if window:
            budget = min(budget, window * KEEP_RECENT_WINDOW_FRACTION)
        # Nothing from the first pinned message on is summarized.
        limit = self._honor_pins(transcript, len(messages))
        cuts = [i for i in range(1, len(messages)) if i <= limit and _starts_a_step(messages, i)]
        if not cuts:
            return 0, 0
        cut = next((i for i in cuts if sum(sizes[i:]) <= budget), cuts[-1])
        return cut, sum(
            size for m, size in zip(messages[:cut], sizes) if not _is_summary_inject(m)
        )

    def _carry_over(
        self,
        transcript: TranscriptManager,
        cut: int,
        last_compaction: Any,
        ground_truth: str | None,
        facts: list[str],
        *,
        tokens_removed: int,
        window: int,
        additions: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """What code carries over the cut, and the note that shows it."""
        from engine.redact import redact_sensitive_text

        removed = [e for e in transcript.entries[:cut] if not e.is_compaction]
        actions = redact_sensitive_text(ground_truth) if ground_truth else None
        previous = last_compaction.carried if last_compaction else None
        carried = carry.collect(previous, removed, actions=actions, facts=facts)
        for message in carried["user"]:
            message["text"] = redact_sensitive_text(message["text"])
        # The last note can still be among the steps kept. Then this one lists
        # only what is new.
        shown = carried
        if any(e.is_note for e in transcript.entries[cut:]):
            count = len(carried["user"]) - len((previous or {}).get("user") or [])
            shown = {
                **carry.collect(None, removed, actions=actions, facts=facts),
                "user": carried["user"][len(carried["user"]) - count:],
            }
        budget = min(carry.MAX_USER_TOKENS, tokens_removed // 2)
        if window:
            budget = min(budget, window * 8 // 100)
        return carried, carry.render(
            shown, additions=additions, archive_hint=self.archive_hint, user_budget=budget,
        )

    CHECK_PROMPT = """{removed} are about to be removed. You will go on with this work from the summary below. The runtime also keeps the user's messages word for word, your confirmed file changes, the paths of pictures, and every message after the removed ones.

<summary>
{summary}
</summary>

Check the summary against the messages to be removed, from the first to the last. Write down the facts in them that it leaves out or gets wrong and that you could still need: exact values, names, paths and ids; the reasons for a decision and the options that were rejected; causes of errors and what did not work; what a picture showed; numbers from results. Give each its own short line, complete enough to use without the messages. Do not repeat what the summary already says. The summary leaves out the steps of finished work and long texts on purpose: add from those only a finding, an exact value, a reason or a rejected option that someone may still ask for. Never write out a password, key or token. At most about 800 words, the most needed first.

Write only what those messages say. Leave out what is not done yet and what comes next: later messages may have changed it. Leave out this request, how to answer it, and remarks about the summary. Do not call any tools now.

Reply with the lines inside <missing></missing> tags, and nothing else. When nothing is missing, leave the tags empty."""

    def _missing_from(
        self,
        summary: str,
        prefix: PromptPrefix,
        kept: list[Message],
        stats: dict[str, Any],
        on_summarizer_call: "Callable[[dict[str, Any]], None] | None",
        *,
        saw_kept: bool,
    ) -> str | None:
        """What ``summary`` leaves out of the messages it replaces: a second
        reading, with both in view. Best-effort, and None when it is late.

        ``saw_kept``: the summary was written with the messages that stay in
        view too, so the check gets them as well. Without them it called what
        the summary says about them wrong, and the agent stopped its work.

        Measured 2026-12-28 on 96 questions about removed details of six real
        sessions: 93% answered without it, 96% with it (82% before the changes
        of that day), for about $0.14 and 40 s per compaction.
        """
        from concurrent.futures import ThreadPoolExecutor

        from engine.redact import redact_sensitive_text

        first_kept = next((m for m in kept if not _is_summary_inject(m)), None)
        if saw_kept and first_kept is not None and prefix.affords(kept):
            read = prefix
            removed = (
                f"The messages above, up to the last {len(kept)} (from "
                f"{_describe_message_start(first_kept)}),"
            )
        else:
            read = prefix.before(kept)
            removed = "The messages above"
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="compact-check")
        try:
            response, duration_ms = pool.submit(
                self._continue_prompt, read,
                self.CHECK_PROMPT.format(removed=removed, summary=summary),
            ).result(timeout=SUMMARY_CHECK_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "the check of the summary failed (%s: %s); going on without it",
                type(exc).__name__, exc,
            )
            return None
        finally:
            pool.shutdown(wait=False)
        call = _call_stats(prefix.provider, response, duration_ms)
        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "duration_ms", "cost_usd"):
            stats[name] = (stats.get(name) or 0) + (call.get(name) or 0)
        if on_summarizer_call is not None:
            try:
                on_summarizer_call({"call_kind": "summary_check", **call, "continued": True})
            except Exception:
                logger.debug("on_summarizer_call (check) hook failed", exc_info=True)
        found = re.search(r"<missing>(.*?)</missing>", response.content or "", re.DOTALL)
        return redact_sensitive_text(found.group(1).strip()) if found else None

    @staticmethod
    def _honor_pins(transcript: TranscriptManager, split_point: int) -> int:
        """Pull split_point back to before any pinned (compaction_excluded)
        entry in the to_summarize range.

        Maps transcript-entry indices to message-list indices so the
        returned split_point matches the caller's coordinate system.
        Key subtlety: ``get_messages()`` injects a synthetic system
        message (``[Previous conversation summary]\n...``) right before
        the FIRST real message that follows a compaction entry. The
        messages list therefore has the SAME length as transcript.entries
        — but the inject sits where the compaction entry would have, so
        every real message after a compaction is at a message-list index
        ONE HIGHER than a naive "skip compaction entries" walk would
        give you. We track the inject explicitly via ``inject_pending``.

        Bug history: the previous implementation skipped compaction
        entries entirely and never counted them, so any pin on a message
        right after a prior compaction reported earliest_pin_message_idx=0
        — split_point was forced to 0 and compaction failed with
        "Nothing to summarize after honoring pinned entries" even though
        there were plenty of older messages to compact.
        """
        try:
            entries = transcript.entries
        except Exception:  # noqa: BLE001
            return split_point
        if not entries:
            return split_point

        message_idx = 0
        inject_pending = False
        earliest_pin_message_idx: int | None = None
        for entry in entries:
            if getattr(entry, "is_compaction", False):
                # A compaction entry contributes a sys_summary inject
                # immediately before the NEXT real message — but only
                # if there's a real summary to inject and a real
                # message will follow it. Defer accounting until we see
                # the next real message.
                if entry.compaction_summary:
                    inject_pending = True
                continue
            if entry.message is None:
                # Defensive: ignore non-compaction entries with no
                # message. Don't drop a pending inject — wait for the
                # actual next real message.
                continue
            if inject_pending:
                # The sys_summary occupies this slot; the real message
                # takes the NEXT slot.
                message_idx += 1
                inject_pending = False
            if getattr(entry, "compaction_excluded", False):
                if message_idx < split_point:
                    earliest_pin_message_idx = message_idx
                    break
            message_idx += 1
        if earliest_pin_message_idx is None:
            return split_point
        # Pull back to right BEFORE the earliest pin so the pin stays in
        # the kept tail. Min with the original split_point so we never
        # *expand* the to_summarize range.
        return max(0, min(split_point, earliest_pin_message_idx))

    @staticmethod
    def _find_previous_summary(transcript: TranscriptManager) -> str | None:
        """Return the most recent compaction entry's summary, if any.

        Walks ``transcript.entries`` newest-to-oldest looking for the
        latest ``is_compaction=True`` entry. Used by the iterative
        summary path to extend the prior summary instead of re-deriving
        from scratch. Returns None on a fresh session.
        """
        for entry in reversed(transcript.entries):
            if getattr(entry, "is_compaction", False):
                summary = getattr(entry, "compaction_summary", None)
                if summary:
                    return str(summary)
        return None

    def _format_conversation(
        self,
        messages: list[Message],
        max_chars: int | None = None,
    ) -> str:
        """Format messages as conversation text for summarization."""
        max_chars = max_chars or self._MAX_CHARS_TO_SUMMARIZE

        def format_message(idx: int, msg: Message) -> str:
            role = msg.role.upper()
            content = msg.get_text() if hasattr(msg, "get_text") else str(msg.content)
            if "<system-reminder>" in content:
                content = _SYSTEM_REMINDER_RE.sub("", content).strip()

            tool_info = ""
            if msg.tool_calls:
                tool_names = [tc.name for tc in msg.tool_calls]
                tool_info = f" [tools: {', '.join(tool_names)}]"

            if len(content) > COMPACTION_CONTENT_TRUNCATION_THRESHOLD:
                head = content[:COMPACTION_CONTENT_HEAD]
                tail = content[-COMPACTION_CONTENT_TAIL:]
                content = f"{head}\n... [truncated {len(content)} chars, middle removed] ...\n{tail}"

            return f"[{idx+1}] {role}{tool_info}: {content}"

        all_lines = [format_message(i, msg) for i, msg in enumerate(messages)]
        all_chars = sum(len(line) + 2 for line in all_lines)

        if all_chars <= max_chars:
            return "\n\n".join(all_lines)

        start_budget = int(max_chars * COMPACTION_START_BUDGET_RATIO)
        end_budget = int(max_chars * COMPACTION_END_BUDGET_RATIO)

        start_lines = []
        start_chars = 0
        start_idx = 0
        for i, line in enumerate(all_lines):
            line_chars = len(line) + 2
            if start_chars + line_chars > start_budget:
                break
            start_lines.append(line)
            start_chars += line_chars
            start_idx = i + 1

        end_lines = []
        end_chars = 0
        end_idx = len(all_lines)
        for i in range(len(all_lines) - 1, start_idx - 1, -1):
            line = all_lines[i]
            line_chars = len(line) + 2
            if end_chars + line_chars > end_budget:
                break
            end_lines.insert(0, line)
            end_chars += line_chars
            end_idx = i

        removed_count = end_idx - start_idx
        if removed_count > 0:
            truncation_marker = (
                f"\n[... {removed_count} messages from middle removed "
                f"to fit context limit ...]\n"
            )
        else:
            truncation_marker = ""

        result = "\n\n".join(start_lines) + truncation_marker + "\n\n".join(end_lines)

        # Append an artifact reference footer so artifact paths survive
        # even when the messages containing them get truncated away.
        import re
        artifact_pattern = re.compile(r'[/~][^\s]*?/artifacts/[^\s]+\.md')
        full_text = "\n".join(all_lines)
        artifact_paths = sorted(set(artifact_pattern.findall(full_text)))
        if artifact_paths:
            footer = "\n\n--- ARTIFACT REFERENCES (MUST PRESERVE IN SUMMARY) ---\n"
            for p in artifact_paths:
                footer += f"- {p}\n"
            result += footer

        return result

    def _generate_summary(
        self,
        conversation: str,
        provider: "ModelProvider",
        *,
        previous_summary: str | None = None,
        stats_out: dict[str, Any] | None = None,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None = None,
        ground_truth: str | None = None,
    ) -> str:
        """Generate a summary using the model provider.

        Two-pass redaction: scrub credentials from the input we send to
        the summarizer, then scrub the output the summarizer returns
        (some models echo credentials back verbatim even when prompted
        not to). The summary persists across the session, so a leaked
        key sticks around.

        When ``previous_summary`` is provided this is the iterative
        path (Gap 2): we ask the model to EXTEND the existing summary
        rather than re-derive the whole conversation from scratch.
        Saves the per-compaction summarizer cost for long sessions and
        keeps early-turn facts pinned across many compactions, since the
        model doesn't have to rediscover them from the (now-shorter)
        conversation slice.

        ``stats_out`` is populated with the summarizer call's
        input/output/cache tokens, duration_ms, model id, and cost (if
        priced). Caller is responsible for surfacing these in the
        CompactionResult / telemetry. ``on_summarizer_call`` is fired
        once with the same dict + a ``call_kind: 'summarizer'`` tag so
        downstream hooks (the runner's on_llm_call) can tag the cost
        as compaction overhead instead of regular session spend (Gap 4).
        """
        import time as _time
        from engine.redact import redact_sensitive_text

        safe_conversation = redact_sensitive_text(conversation)
        if previous_summary:
            safe_previous = redact_sensitive_text(previous_summary)
            prompt = self.SUMMARY_UPDATE_PROMPT.format(
                previous_summary=safe_previous,
                conversation=safe_conversation,
            )
        else:
            prompt = self.SUMMARY_PROMPT.format(conversation=safe_conversation)

        # Seed the summarizer with the runtime's deterministic ledger of
        # confirmed write-actions (when the caller supplies one). This makes
        # "I created widget_tools.py" impossible to omit from the summary even
        # if the conversation slice that recorded it was truncated — the model
        # is handed the action list as ground truth rather than having to
        # rediscover it from a lossy transcript.
        if ground_truth:
            safe_gt = redact_sensitive_text(ground_truth)
            prompt = (
                "Confirmed actions (ground truth from the runtime ledger — these "
                "file writes/edits and state changes definitely happened this "
                "session). Your summary must list each in the first-person "
                "'Actions I performed' section, attributed to yourself; do not "
                "omit or soften them:\n"
                f"{safe_gt}\n\n"
            ) + prompt

        start_perf = _time.perf_counter()
        # CRITICAL: explicitly disable thinking on the summarizer call
        # (Anthropic-family providers only — others bake reasoning
        # into the request via config-time settings). The provider's
        # default thinking config (carried from the session's
        # reasoning_level) is "adaptive thinking, high effort" on
        # Opus 4.7+. Without this override, the model spends the full
        # output budget on reasoning tokens and emits zero visible
        # text — the wrapper then sees `response.content` = "" and
        # raises "Empty summary generated". Summarization is a
        # structured-text ask; no thinking needed.
        complete_kwargs: dict[str, Any] = {
            "messages": [Message(role="user", content=prompt)],
            "max_tokens": self.summary_max_tokens,
        }
        try:
            response = provider.complete(
                **complete_kwargs,
                thinking=ThinkingConfig(enabled=False, effort="none"),
            )
        except TypeError:
            # Provider's complete() doesn't accept `thinking` kwarg
            # (non-Anthropic). Fall through with defaults — those
            # providers configure reasoning at provider-construction
            # time, not per-call.
            response = provider.complete(**complete_kwargs)
        duration_ms = int((_time.perf_counter() - start_perf) * 1000)

        # Pull usage off the response so callers can attribute the
        # summarizer's spend (Gap 4). All providers populate APIUsage
        # — when they don't, the fields default to 0.
        self._report_summary_call(
            provider, response, duration_ms,
            continued=False,
            iterative=previous_summary is not None,
            stats_out=stats_out,
            on_summarizer_call=on_summarizer_call,
        )

        raw_output = response.content.strip()
        if not raw_output:
            raise ValueError("Empty summary generated")

        summary = _summary_from_reply(raw_output)
        if not summary:
            raise ValueError("Could not extract summary from model output")

        # Working memory is no longer derived from this call's output. It is
        # produced by a dedicated structured-output call (Call B,
        # `_extract_working_memory`) that runs in parallel off the same
        # conversation payload — see `_run_summary_and_working_memory`. This
        # call (Call A) is now summary-only.
        return redact_sensitive_text(summary)

    @staticmethod
    def _report_summary_call(
        provider: Any,
        response: Any,
        duration_ms: int,
        *,
        continued: bool,
        iterative: bool,
        stats_out: dict[str, Any] | None,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None,
    ) -> None:
        """Record a summary call's tokens and cost (Gap 4)."""
        stats = {**_call_stats(provider, response, duration_ms), "continued": continued}
        if stats_out is not None:
            stats_out.update(stats)
        if on_summarizer_call is not None:
            try:
                on_summarizer_call({
                    "call_kind": "summarizer",
                    "provider": getattr(provider, "name", "unknown"),
                    **stats,
                    "iterative": iterative,
                })
            except Exception:
                logger.exception("on_summarizer_call hook failed")

    def _session_prompt(self, transcript: TranscriptManager) -> PromptPrefix | None:
        if self.prompt_source is None:
            return None
        try:
            return self.prompt_source(transcript)
        except Exception:  # noqa: BLE001
            logger.debug("prompt source failed; summarizing a digest", exc_info=True)
            return None

    @staticmethod
    def _continue_prompt(
        prefix: PromptPrefix, instruction: str, *, effort: str | None = None,
    ) -> tuple["ProviderResponse", int]:
        """Send the session's prompt again with ``instruction`` as a
        new turn after it. Returns the response and the duration in ms.

        The instruction starts a new user turn after the reply: on Anthropic, a
        block added to the cached user turn itself reads nothing from the cache
        (measured on Opus 5.5 and Sonnet 5.5). The request keeps the cached
        call's thinking, effort and tool_choice (see PromptPrefix), and lowers
        the effort to ``effort`` (when given) only where the provider can do it
        for the reply alone. The instruction asks for no tool calls. A reply that
        calls a tool anyway is asked for once more the old way, at the lower
        effort with tool use off; that request writes the prompt to the cache
        again, and the response returned carries both calls' usage.
        """
        messages = [
            *prefix.messages,
            *_results_for_open_tool_calls(prefix.messages),
            Message(role="user", content=instruction),
        ]
        provider = prefix.provider
        lowered = _effort_at_most(prefix.thinking, effort) if effort else prefix.thinking
        reply_effort: dict[str, Any] = {}
        takes_reply_effort = getattr(provider, "takes_reply_effort", None)
        if (
            lowered is not prefix.thinking
            and callable(takes_reply_effort)
            and takes_reply_effort(prefix.thinking)
        ):
            reply_effort["reply_effort"] = lowered.effort
        start = time.perf_counter()
        response = provider.complete(
            messages,
            tools=prefix.tools,
            system_prompt=prefix.system_prompt,
            max_tokens=prefix.max_tokens,
            thinking=prefix.thinking,
            **reply_effort,
        )
        if response.tool_calls:
            logger.info(
                "the reply to a summary request called %s; asking again with tool use off",
                ", ".join(c.name for c in response.tool_calls),
            )
            first = response.usage
            response = provider.complete(
                messages,
                tools=prefix.tools,
                system_prompt=prefix.system_prompt,
                max_tokens=prefix.max_tokens,
                thinking=lowered,
                tool_choice="none" if prefix.tools else None,
            )
            response = dataclasses.replace(response, usage=APIUsage(**{
                name: int(getattr(first, name, 0) or 0) + int(getattr(response.usage, name, 0) or 0)
                for name in (f.name for f in dataclasses.fields(APIUsage))
            }))
        return response, int((time.perf_counter() - start) * 1000)

    def _summary_body(
        self, kept: list[Message], previous_summary: str | None, *, carried_before: bool,
        kept_shown: bool, window: int = 0, actions_kept: bool = False,
    ) -> str:
        """What the summary must hold. ``kept_shown``: the request includes the
        messages that stay after the summary. ``actions_kept``: the note after
        it lists the confirmed file changes."""
        previous = ""
        if previous_summary:
            previous = (
                "\nThe conversation starts with the summary of its earlier part. Your "
                "summary replaces that one too: keep every fact in it that can still "
                "matter, in its exact words where they are exact, and every action under "
                "\"Actions I performed\". Work that was open there may be finished now. "
                "Leave out only what later messages made wrong, and what the limit below "
                "leaves no room for.\n"
            )
            if not carried_before:
                previous += (
                    "That summary was made before the runtime kept the user's messages by "
                    "itself, so also keep every user message it quotes, word for word.\n"
                )
        kept_note = ""
        n = len(kept)
        first_kept = next((m for m in kept if not _is_summary_inject(m)), None)
        if first_kept is not None and kept_shown:
            kept_note = (
                f"\nThe last {n} messages, from {_describe_message_start(first_kept)}, stay "
                "in the context word for word after your summary. Cover them briefly and "
                "give the detail to everything before them.\n"
            )
        elif first_kept is not None:
            kept_note = (
                f"\nThe work went on after the last message you see: {n} newer messages "
                "stay in the context word for word after your summary.\n"
            )
        words = SUMMARY_TARGET_WORDS
        if window:
            words = min(words, max(1_000, window * 3 // 100 // 100 * 100))
        return self.SUMMARY_BODY_PROMPT.format(
            previous=previous,
            kept=kept_note,
            words=words,
            by_runtime=(
                "the user's messages word for word, the path of each picture, and the list of "
                "files you changed" if actions_kept else
                "the user's messages word for word, and the path of each picture"
            ),
            pointer=(
                "For text that is in no file, quote five or six words from its start: recall "
                "finds the whole text with them." if self.archive_hint else ""
            ),
        )

    def _provider_summary(
        self,
        prefix: PromptPrefix,
        *,
        kept: list[Message],
        previous_summary: str | None,
        carried_before: bool,
        actions_kept: bool,
        timeout: float,
        stats_out: dict[str, Any] | None,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None,
    ) -> tuple[str, dict[str, Any]]:
        """Call A, written by Claude's API from the messages before the cut.

        They are what an earlier request of the session sent, so the prompt
        cache has them: each later request read through that point and kept it
        alive (probed: read whole 6.5 minutes after it was written).
        """
        from engine.redact import redact_sensitive_text

        provider: Any = prefix.provider
        start = time.perf_counter()
        response = provider.compact_messages(
            prefix.messages[: len(prefix.messages) - len(kept)],
            instructions=self._summary_body(
                kept, previous_summary, carried_before=carried_before, kept_shown=False,
                window=_window_of(provider), actions_kept=actions_kept,
            ),
            tools=prefix.tools,
            system_prompt=prefix.system_prompt,
            thinking=prefix.thinking,
            timeout=timeout,
        )
        self._report_summary_call(
            provider, response, int((time.perf_counter() - start) * 1000),
            continued=True,
            iterative=previous_summary is not None,
            stats_out=stats_out,
            on_summarizer_call=on_summarizer_call,
        )
        if not response.compaction_block or not response.content.strip():
            raise ValueError(f"the API wrote no summary (stop reason: {response.stop_reason})")
        # The text is for the chat, the logs and other providers. The signed
        # block goes back as it came: a changed one is refused.
        return redact_sensitive_text(response.content.strip()), response.compaction_block

    def _continue_for_summary(
        self,
        prefix: PromptPrefix,
        *,
        kept: list[Message],
        previous_summary: str | None,
        carried_before: bool,
        actions_kept: bool,
        stats_out: dict[str, Any] | None,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None,
    ) -> str:
        """Call A, as a continuation of the session's prompt."""
        from engine.redact import redact_sensitive_text

        kept_shown = prefix.affords(kept)
        if not kept_shown:
            prefix = prefix.before(kept)
        instruction = self.CONTINUATION_SUMMARY_PROMPT.format(body=self._summary_body(
            kept, previous_summary, carried_before=carried_before, kept_shown=kept_shown,
            window=_window_of(prefix.provider), actions_kept=actions_kept,
        ))
        # The session's own requests go on beside this one and use the same
        # rate limits. A busy provider is worth a short wait: the digest that
        # replaces this call holds much less.
        started = time.monotonic()
        for pause in (*SUMMARY_CALL_RETRY_PAUSES_S, None):
            try:
                response, duration_ms = self._continue_prompt(prefix, instruction)
                break
            except Exception as exc:  # noqa: BLE001
                busy = getattr(exc, "retryable", False) and getattr(exc, "status", None) not in (400, 402)
                late = time.monotonic() - started > SUMMARY_CALL_RETRY_WITHIN_S
                if pause is None or not busy or late:
                    raise
                pause = min(max(pause, getattr(exc, "retry_after", None) or 0), SUMMARY_CALL_RETRY_WITHIN_S)
                logger.info("the summary call failed (%s); trying again in %.0f s", exc, pause)
                time.sleep(pause)
        self._report_summary_call(
            prefix.provider, response, duration_ms,
            continued=True,
            iterative=previous_summary is not None,
            stats_out=stats_out,
            on_summarizer_call=on_summarizer_call,
        )
        summary = _summary_from_reply((response.content or "").strip())
        if not summary:
            called = " (it called a tool instead)" if response.tool_calls else ""
            raise ValueError(f"the reply held no summary{called}")
        return redact_sensitive_text(summary)

    def _continue_for_working_memory(
        self,
        prefix: PromptPrefix,
        *,
        working_memory_state: str | None,
        ground_truth: str | None,
        stats_out: dict[str, Any] | None,
        on_call_start: Callable[[dict[str, Any]], None] | None,
    ) -> dict[str, Any] | None:
        """Call B, as a continuation of the session's cached prompt.

        Best-effort like `_extract_working_memory`: None when the call fails or
        the reply holds no JSON object, and the caller's ledger-based refresh
        runs instead.
        """
        wm_section, gt_section = self._working_memory_sections(
            working_memory_state, ground_truth,
        )
        instruction = self.CONTINUATION_WORKING_MEMORY_PROMPT.format(
            current_working_memory=wm_section,
            ground_truth=gt_section,
            schema=json.dumps(_working_memory_schema(), indent=1),
        )
        provider = prefix.provider
        if on_call_start is not None:
            try:
                on_call_start({
                    "provider": getattr(provider, "name", "unknown"),
                    "model": getattr(provider, "model_id", "unknown"),
                    "has_state": bool(wm_section),
                    "has_ground_truth": bool(gt_section),
                    "conversation_chars": 0,
                    "continued": True,
                })
            except Exception:
                logger.debug("on_working_memory_call_start hook failed", exc_info=True)
        try:
            response, duration_ms = self._continue_prompt(
                prefix, instruction, effort=_WORKING_MEMORY_EFFORT,
            )
        except Exception as exc:  # noqa: BLE001
            if stats_out is not None:
                stats_out.update({
                    "call_kind": "working_memory_extraction",
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                    "continued": True,
                })
            logger.debug("working-memory call failed", exc_info=True)
            return None
        raw = (response.content or "").strip()
        data = _json_object(raw)
        if stats_out is not None:
            stats_out.update({
                "call_kind": "working_memory_extraction",
                "status": "ok" if data else "failed",
                "error": None if data else "the reply held no JSON object",
                "provider": getattr(provider, "name", "unknown"),
                **_call_stats(provider, response, duration_ms),
                "continued": True,
                "raw_output": raw if len(raw) <= 24_000 else raw[:24_000] + "\n…(truncated)…",
            })
        if data is None:
            return None
        return self._normalize_working_memory(data)

    @staticmethod
    def _working_memory_sections(
        working_memory_state: str | None, ground_truth: str | None,
    ) -> tuple[str, str]:
        """The current-working-memory and confirmed-actions parts of Call B."""
        from engine.redact import redact_sensitive_text

        wm_section = ""
        if working_memory_state and working_memory_state.strip():
            wm_section = (
                "\nCURRENT WORKING MEMORY (update and extend this — do not "
                "start over):\n"
                f"{redact_sensitive_text(working_memory_state)}\n"
            )
        gt_section = ""
        if ground_truth and ground_truth.strip():
            gt_section = (
                "\nCONFIRMED ACTIONS (ground truth from the runtime ledger — "
                "these file writes/edits and state changes definitely happened "
                "this session; every one must appear in actions_completed):\n"
                f"{redact_sensitive_text(ground_truth)}\n"
            )
        return wm_section, gt_section

    def _extract_working_memory(
        self,
        conversation: str,
        provider: "ModelProvider",
        *,
        working_memory_state: str | None = None,
        ground_truth: str | None = None,
        stats_out: dict[str, Any] | None = None,
        on_call_start: "Callable[[dict[str, Any]], None] | None" = None,
    ) -> dict[str, Any] | None:
        """Call B — extract structured working memory from the conversation.

        A dedicated, schema-constrained LLM call that runs in parallel with
        the prose-summary call (Call A) off the *same* conversation payload.
        Returns the parsed structured dict
        ``{summary, actions_completed, entities}`` or ``None`` if the provider
        can't do structured output / the call fails / the payload is empty.

        Best-effort by contract: callers treat ``None`` as "no LLM-derived
        working memory this round" and fall back to the deterministic
        ledger-based refresh. Quality, not speed, is the priority here (the
        user's explicit ask) — we hand the model the *current* working memory
        and the confirmed-action ground truth so it updates/extends rather
        than re-derives, and we give it a generous token budget.
        """
        import asyncio
        import time as _time

        from engine.redact import redact_sensitive_text

        # Structured output is a provider capability; not every backend has it.
        if not hasattr(provider, "complete_structured"):
            return None

        safe_conversation = redact_sensitive_text(conversation)
        if not safe_conversation.strip():
            return None

        wm_section, gt_section = self._working_memory_sections(
            working_memory_state, ground_truth,
        )

        system_prompt = self.WORKING_MEMORY_EXTRACTION_PROMPT.format(
            current_working_memory=wm_section,
            ground_truth=gt_section,
            conversation=safe_conversation,
        )

        # Run the structured call on an ISOLATED clone of the provider. This
        # call runs inside a ThreadPoolExecutor worker via `asyncio.run`, which
        # spins up a fresh event loop and CLOSES it when done. A real provider's
        # async HTTP client (Anthropic/OpenAI AsyncClient, Gemini `.aio`) binds
        # its connection pool to whatever loop first drives it — so reusing the
        # shared session provider here would seed its pool with connections
        # bound to this throwaway loop, and the next real LLM call on the main
        # loop dies with "RuntimeError: Event loop is closed". A same-config
        # clone gets its own client that lives and dies with this loop, leaving
        # the session provider untouched. Mocks (no `_config`) pass through.
        call_provider = provider
        _cfg = getattr(provider, "_config", None)
        if _cfg is not None:
            try:
                call_provider = type(provider)(_cfg)
            except Exception:
                # Can't isolate → skip rather than risk poisoning the shared
                # client; the ledger-based refresh still updates working memory.
                logger.debug(
                    "working-memory extraction: provider clone failed; skipping",
                    exc_info=True,
                )
                return None

        async def _run() -> "StructuredResponse":
            try:
                return await call_provider.complete_structured(
                    messages=[Message(role="user", content="Extract the working memory.")],
                    schema=_working_memory_schema(),
                    schema_name="working_memory",
                    schema_description=(
                        "High-level summary, actions completed, and the durable "
                        "entity graph for the session."
                    ),
                    system_prompt=system_prompt,
                    max_tokens=self.summary_max_tokens,
                    thinking=ThinkingConfig(enabled=False),
                )
            finally:
                # Close the CLONE's async client on THIS loop, before asyncio.run
                # closes it. Otherwise the unclosed httpx client is GC'd later
                # and its aclose() is scheduled on the now-closed loop, logging
                # "Task exception was never retrieved … Event loop is closed" and
                # leaking the connection. Never close the shared session provider.
                if call_provider is not provider:
                    _close = getattr(call_provider, "close", None)
                    if _close is not None:
                        try:
                            _res = _close()
                            if asyncio.iscoroutine(_res):
                                await _res
                        except Exception:
                            pass

        # Observability — fire the start hook just before the network call so
        # the bridge can emit a `working_memory_start` system event the
        # operator sees in the conversation while Call B is in flight.
        if on_call_start is not None:
            try:
                on_call_start({
                    "provider": getattr(provider, "name", "unknown"),
                    "model": getattr(provider, "model_id", "unknown"),
                    "has_state": bool(working_memory_state and working_memory_state.strip()),
                    "has_ground_truth": bool(ground_truth and ground_truth.strip()),
                    "conversation_chars": len(safe_conversation),
                })
            except Exception:
                logger.debug("on_working_memory_call_start hook failed", exc_info=True)

        start_perf = _time.perf_counter()
        try:
            # Runs in a ThreadPoolExecutor worker (no event loop) — asyncio.run
            # is safe here; the sibling summary call runs concurrently.
            resp = asyncio.run(_run())
        except Exception as exc:
            # Bubble the failure into stats_out so the orchestrator can emit a
            # `working_memory_complete` event with status=failed instead of the
            # whole call going silent. We still return None so the apply path
            # treats it as "best-effort, nothing structural this round".
            if stats_out is not None:
                stats_out.update({
                    "call_kind": "working_memory_extraction",
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                })
            logger.debug("working-memory extraction call failed", exc_info=True)
            return None
        duration_ms = int((_time.perf_counter() - start_perf) * 1000)

        # Capture spend so the orchestrator can attribute it as compaction
        # overhead (same treatment as the summary call).
        if stats_out is not None:
            # Capture the raw structured JSON the model returned so the
            # bridge can ship it in the `working_memory_complete` event for
            # the operator's expandable inspection box. Cap the serialized
            # size so a pathological response can't blow the event payload.
            raw_obj = getattr(resp, "data", None)
            try:
                raw_text = json.dumps(raw_obj, indent=2, ensure_ascii=False)
            except Exception:
                raw_text = str(raw_obj)
            if isinstance(raw_text, str) and len(raw_text) > 24_000:
                raw_text = raw_text[:24_000] + "\n…(truncated)…"
            stats_out.update({
                "call_kind": "working_memory_extraction",
                "status": "ok",
                "provider": getattr(provider, "name", "unknown"),
                **_call_stats(provider, resp, duration_ms),
                "continued": False,
                "raw_output": raw_text,
            })

        data = getattr(resp, "data", None)
        if not isinstance(data, dict) or not data:
            return None
        return self._normalize_working_memory(data)

    @staticmethod
    def _normalize_working_memory(data: dict[str, Any]) -> dict[str, Any]:
        """Coerce Call B's raw structured output into the shape the bridge
        sink expects: ``{summary: str, actions_completed: [str],
        entities: [dict]}``, dropping malformed entries defensively so a
        partial model response never breaks the apply step."""
        summary = data.get("summary")
        summary = summary.strip() if isinstance(summary, str) else ""

        actions = data.get("actions_completed")
        actions_out: list[str] = []
        if isinstance(actions, list):
            for a in actions:
                if isinstance(a, str) and a.strip():
                    actions_out.append(a.strip())

        entities = data.get("entities")
        entities_out: list[dict[str, Any]] = []
        if isinstance(entities, list):
            for ent in entities:
                if isinstance(ent, dict) and ent.get("type") in _WM_TYPES:
                    # Drop null/empty fields so apply_working_memory_upserts
                    # only stores fields the model actually filled.
                    entities_out.append({
                        k: v for k, v in ent.items()
                        if v is not None and v != ""
                    })
        return {
            "summary": summary,
            "actions_completed": actions_out,
            "entities": entities_out[:24],  # bound the per-round graph growth
        }

    def _run_summary_and_working_memory(
        self,
        conversation: str,
        provider: "ModelProvider",
        *,
        previous_summary: str | None = None,
        stats_out: dict[str, Any] | None = None,
        on_summarizer_call: Callable[[dict[str, Any]], None] | None = None,
        ground_truth: str | None = None,
        working_memory_state: str | None = None,
        on_working_memory_upserts: "Callable[[dict[str, Any] | None], None] | None" = None,
        on_working_memory_call_start: "Callable[[dict[str, Any]], None] | None" = None,
        prefix: PromptPrefix | None = None,
        kept: list[Message] | None = None,
        carried_before: bool = False,
        size_tokens: int | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Run the prose-summary call (Call A) and the structured
        working-memory extraction (Call B), and return Call A's summary and,
        when Claude's API wrote it, the signed block.

        The two calls are fully decoupled — quality of each is independent of
        the other (the user's explicit design ask):

        - Call A's result IS the compaction summary; its exceptions propagate
          so ``compact()``'s overflow-fallback path still fires.
        - Call B is best-effort. Its structured result (or ``None``) is handed
          to ``on_working_memory_upserts``, which is ALWAYS invoked when wired
          — even with ``None`` — so the bridge's deterministic ledger-based
          refresh runs on every compaction.

        With a ``prefix``, both calls read the session's own prompt instead of
        ``conversation``, a digest (see PromptPrefix), and ``kept`` names the
        messages that stay word for word after the summary. If that Call A
        fails it summarizes ``conversation`` instead; Call B, being
        best-effort, is not repeated.

        The two run at once, except when the provider no longer has the prompt
        in its cache. Then Call B waits for Call A, which writes it there.

        Telemetry for both calls is fired from this (main) thread after both
        workers have finished, so the ``on_summarizer_call`` hook is never
        invoked concurrently.
        """
        from concurrent.futures import ThreadPoolExecutor, wait
        from concurrent.futures import TimeoutError as FuturesTimeout

        wm_stats: dict[str, Any] = {}

        kept = kept or []
        summary_timeout = summary_call_timeout_s(size_tokens)
        # `is True`: a stand-in provider in a test answers any attribute.
        signs = prefix is not None and getattr(prefix.provider, "writes_summaries", False) is True

        def summarize() -> tuple[str, dict[str, Any] | None]:
            if prefix is not None:
                common = {
                    "kept": kept,
                    "previous_summary": previous_summary,
                    "carried_before": carried_before,
                    "actions_kept": bool(ground_truth),
                    "stats_out": stats_out,
                    "on_summarizer_call": on_summarizer_call,
                }
                if signs:
                    try:
                        return self._provider_summary(prefix, timeout=summary_timeout, **common)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "the API's own summary failed (%s); asking the model for one", exc,
                        )
                try:
                    return self._continue_for_summary(prefix, **common), None
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "summary continuing the session's prompt failed (%s); "
                        "summarizing a digest instead", exc,
                    )
            return self._generate_summary(
                conversation,
                provider,
                previous_summary=previous_summary,
                stats_out=stats_out,
                on_summarizer_call=on_summarizer_call,
                ground_truth=ground_truth,
            ), None

        # What Call B reads. With a cold cache: the part Call A just wrote
        # there and the step after it, or the digest where Call A's request
        # leaves nothing Call B can read.
        wm_prefix = prefix
        if prefix is not None and not prefix.cached:
            wm_prefix = dataclasses.replace(
                prefix, messages=prefix.messages[: len(prefix.messages) - len(kept) + 1],
            ) if signs and kept else None

        def extract_working_memory() -> dict[str, Any] | None:
            if wm_prefix is not None:
                return self._continue_for_working_memory(
                    wm_prefix,
                    working_memory_state=working_memory_state,
                    ground_truth=ground_truth,
                    stats_out=wm_stats,
                    on_call_start=on_working_memory_call_start,
                )
            return self._extract_working_memory(
                conversation,
                provider,
                working_memory_state=working_memory_state,
                ground_truth=ground_truth,
                stats_out=wm_stats,
                on_call_start=on_working_memory_call_start,
            )

        # No working-memory sink wired → nothing to extract; just the summary
        # (single call, on its own thread-free path).
        if on_working_memory_upserts is None:
            return summarize()

        # Not a ``with`` block: leaving one waits for every worker, so a hung
        # Call B would still hold compaction (and the gateway turn behind it)
        # until the SDK's own 300 s timeout fired. 2026-10-05: a stuck Call B
        # held a Slack thread for 5.7 min. We bound both calls below and
        # abandon a hung worker with shutdown(wait=False).
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="compact")
        try:
            # Call A fires on_summarizer_call itself (inside its worker). Both
            # are done before this thread fires Call B's, so the hook never
            # runs twice at once.
            fa = pool.submit(summarize)
            in_turn = prefix is not None and not prefix.cached
            if in_turn:
                wait([fa], timeout=summary_timeout)
            no_summary = in_turn and (not fa.done() or fa.exception() is not None)
            fb = pool.submit((lambda: None) if no_summary else extract_working_memory)

            wm_result: dict[str, Any] | None
            try:
                wm_result = fb.result(timeout=WORKING_MEMORY_CALL_TIMEOUT_S)
            except FuturesTimeout:
                logger.warning(
                    "working-memory extraction exceeded %.0fs — compacting "
                    "without it",
                    WORKING_MEMORY_CALL_TIMEOUT_S,
                )
                wm_result = None
            except Exception:
                logger.debug("working-memory extraction failed", exc_info=True)
                wm_result = None

            # Resolve Call A, capturing (not raising yet) so working memory is
            # applied even when the summary call overflowed.
            summary_exc: Exception | None = None
            summary: tuple[str, dict[str, Any] | None] | None = None
            try:
                summary = fa.result(timeout=0 if in_turn else summary_timeout)
            except FuturesTimeout:
                summary_exc = TimeoutError(
                    f"compaction summary call exceeded {summary_timeout:.0f}s "
                    f"({int(size_tokens or 0):,} tokens)"
                )
            except Exception as e:  # noqa: BLE001
                summary_exc = e
        finally:
            pool.shutdown(wait=False)

        # Both workers are now done — safe to touch shared hooks/state.
        try:
            on_working_memory_upserts(wm_result)
        except Exception:
            logger.debug("working_memory sink failed", exc_info=True)

        # Attribute Call B's spend as compaction overhead (Call A already
        # fired its own hook inside its worker). Carries raw_output / status /
        # error too so the bridge can emit a `working_memory_complete` system
        # event with the full structured response in an expandable box.
        if on_summarizer_call is not None and wm_stats:
            try:
                on_summarizer_call({
                    "call_kind": "working_memory_extraction",
                    "status": wm_stats.get("status", "ok"),
                    "error": wm_stats.get("error"),
                    "raw_output": wm_stats.get("raw_output"),
                    "provider": wm_stats.get("provider", "unknown"),
                    "model": wm_stats.get("model", "unknown"),
                    "input_tokens": wm_stats.get("input_tokens", 0),
                    "output_tokens": wm_stats.get("output_tokens", 0),
                    "cache_read_tokens": wm_stats.get("cache_read_tokens", 0),
                    "cache_write_tokens": wm_stats.get("cache_write_tokens", 0),
                    "reasoning_tokens": wm_stats.get("reasoning_tokens", 0),
                    "duration_ms": wm_stats.get("duration_ms", 0),
                    "cost_usd": wm_stats.get("cost_usd"),
                    "continued": wm_stats.get("continued", False),
                    "iterative": previous_summary is not None,
                })
            except Exception:
                logger.debug("on_summarizer_call (wm) hook failed", exc_info=True)

        if summary_exc is not None:
            raise summary_exc
        return summary  # type: ignore[return-value]

    def _generate_fallback_summary(self, messages: list[Message]) -> str:
        """Generate a simple fallback summary when LLM summarization fails."""
        user_count = sum(1 for m in messages if m.role == "user")
        assistant_count = sum(1 for m in messages if m.role == "assistant")

        tools_used = set()
        for msg in messages:
            if msg.tool_calls:
                for tc in msg.tool_calls:
                    tools_used.add(tc.name)

        first_user = next((m for m in messages if m.role == "user"), None)
        first_user_text = ""
        if first_user:
            content = (
                first_user.get_text()
                if hasattr(first_user, "get_text")
                else str(first_user.content)
            )
            first_user_text = content[:MIN_CONTENT_LENGTH_FOR_TRUNCATION] + "..." if len(content) > MIN_CONTENT_LENGTH_FOR_TRUNCATION else content

        recent_context = []
        for msg in messages[-COMPACTION_RECENT_MESSAGES_FOR_FOOTER:]:
            role = msg.role
            content = (
                msg.get_text() if hasattr(msg, "get_text") else str(msg.content)
            )
            if len(content) > 400:
                truncated = content[:150] + "..." + content[-150:]
            else:
                truncated = content
            recent_context.append(f"- {role}: {truncated}")

        summary_parts = [
            "[Conversation Summary - Auto-generated due to context limits]",
            "",
            f"Messages removed: {len(messages)} ({user_count} user, {assistant_count} assistant)",
            "",
            "Initial context:",
            f"  {first_user_text}" if first_user_text else "  (no user message found)",
            "",
        ]

        if tools_used:
            summary_parts.extend([
                "Tools used:",
                f"  {', '.join(sorted(tools_used))}",
                "",
            ])

        summary_parts.extend([
            "Recent messages before truncation:",
            *recent_context,
        ])

        return "\n".join(summary_parts)


# ============================================================================
# No-Op Compaction (for testing)
# ============================================================================

class NoOpCompaction:
    """A no-op compaction strategy that never compacts."""

    def should_compact(
        self,
        transcript: TranscriptManager,
        context_window: int,
        threshold: float = 0.8,
    ) -> bool:
        return False

    def compact(
        self,
        transcript: TranscriptManager,
        provider: "ModelProvider",
        **_kw: Any,
    ) -> CompactionResult:
        tokens = transcript.estimate_tokens()
        return CompactionResult(
            success=False,
            summary=None,
            tokens_before=tokens,
            tokens_after=tokens,
            error="No-op compaction does not compact",
        )
