"""
Centralised constants for the engine.

Every tuneable threshold, limit, timeout, budget, and magic number lives here
so they can be found, reviewed, and adjusted in one place.

Stripped of EMA-specific, server, sandbox, Redis, gRPC, and other
platform-specific constants. Retains only core engine constants for
context pressure, compaction, loop detection, and token estimation.
"""

# ============================================================================
# Context Window & Token Budgets
# ============================================================================

DEFAULT_CONTEXT_WINDOW = 200_000
"""Fallback context window when the model isn't recognised."""

MAX_TOOL_RESULT_TOKENS = 60_000
"""Hard cap on a single tool result before truncation."""

DEFAULT_MAX_TOKENS = 64_000
"""Default max output tokens per LLM call.

Claude Opus 4.7 supports up to 128k output (adaptive thinking, no extended thinking).
Claude Sonnet 4.6 / Haiku 4.5 support up to 64k output with extended thinking.
Claude 4.5 models support up to 16k (bumped when thinking is on).
"""

DEFAULT_THINKING_BUDGET_TOKENS = 10_000
"""Default thinking budget when extended thinking is enabled."""

SUBAGENT_MAX_TOKENS = 16_000
"""Max output tokens for sub-agent LLM calls."""

SUMMARY_MAX_TOKENS = 32_000
"""Max tokens for the LLM-generated compaction summary.

Generous on purpose — a heavy session (150k+ transcript) routinely produces
3-4k tokens of summary, and we don't want the model to clip mid-bullet.
Was 8k, which gpt-5.5 maxed out on a single PR-review session and left the
inline summary visibly truncated. All providers accept this; OpenAI's default
is 50k so 32k is well within reach."""

SUMMARY_TARGET_WORDS = 7_000
"""What a summary is asked to stay under, about 12k tokens, however many came
before it (3% of the window on a small model). The first long summaries that
were asked for every detail had that size and answered 96% of 96 questions
about removed details; the later ones grew to 63k tokens and 6 minutes."""

# ============================================================================
# Context Window -- Per-model Overrides
# ============================================================================

# NOTE: when you add a model here, 13 other codepoints need matching
# updates. See docs/ADDING-A-MODEL.md for the full checklist — the
# missing-from-here case silently falls back to DEFAULT_CONTEXT_WINDOW
# (200k) and Opus 4.8 sessions compacted 5× early before this dict
# learned about it.
MODEL_CONTEXT_WINDOWS: dict[str, int] = {
    # Fable 5 (Mythos-class, GA 2026-06-09); Fable 5.2 GA 2026-11-09
    "claude-fable-5-2": 1_000_000,
    "claude-fable-5-2-fast": 1_000_000,
    "claude-fable-5-1": 1_000_000,
    "claude-fable-5": 1_000_000,
    # Claude 5.6 (both GA 2026-12-21). Neither has a fast tier.
    "claude-opus-5-6": 1_000_000,
    "claude-sonnet-5-6": 1_000_000,
    # Claude 5.5 (GA 2026-09-22). Fast mode is a request flag, not a
    # separate model, but the `-fast` tier id needs its own entry here
    # because this dict is looked up before the suffix is stripped.
    "claude-opus-5-5": 1_000_000,
    "claude-opus-5-5-fast": 1_000_000,
    # Claude Sonnet 5.5 (GA 2026-09-28)
    "claude-sonnet-5-5": 1_000_000,
    # Claude 4.8
    "claude-opus-4-8": 1_000_000,
    # Claude 4.7
    "claude-opus-4-7": 1_000_000,
    # Claude 5
    "claude-sonnet-5": 1_000_000,
    # Claude 4.6
    "claude-opus-4-6": 1_000_000,
    "claude-sonnet-4-6": 1_000_000,
    # Claude Haiku 5.5 (GA 2026-10-07). 1M ctx, up from Haiku 4.5's 200k.
    "claude-haiku-5-5": 1_000_000,
    # Claude 4.5
    "claude-haiku-4-5": 200_000,
    "claude-opus-4-5": 200_000,
    # OpenAI. The `-ultrafast` ids are the ultrafast service tier of the
    # same model, listed for the same reason as the `-fast` ids above.
    "gpt-6.3-astra": 1_050_000,
    "gpt-6.2-astra": 1_050_000,
    "gpt-6.2-astra-ultrafast": 1_050_000,
    "gpt-6.2-sol": 1_050_000,
    "gpt-6.2-sol-ultrafast": 1_050_000,
    "gpt-6.1-terra": 1_050_000,
    "gpt-6-astra": 1_050_000,
    "gpt-6-astra-ultrafast": 1_050_000,
    "gpt-6.1-sol": 1_050_000,
    "gpt-6.1-sol-ultrafast": 1_050_000,
    "gpt-6-luna": 1_050_000,
    "gpt-5.6-sol": 1_050_000,
    "gpt-5.6-terra": 1_050_000,
    "gpt-5.6-luna": 1_050_000,
    "gpt-5.5": 1_050_000,
    # 5.4 family was missing here — the bridge pressure-trigger path reads
    # this dict and silently capped them at DEFAULT_CONTEXT_WINDOW (200k),
    # the exact failure mode docs/ADDING-A-MODEL.md warns about.
    "gpt-5.4": 1_050_000,
    "gpt-5.4-pro": 1_050_000,
    "gpt-5.4-mini": 400_000,
    # Fireworks
    "deepseek-v4p1-flash": 1_048_576,
    "minimax-m3": 524_288,
    "minimax-m3.1-flash": 1_040_000,
    "kimi-k3.1-pro": 1_048_576,
    "kimi-k3": 1_048_576,
    "kimi-k3-fast": 1_048_576,
    # Google Gemini — keep in sync with engine/providers.py MODEL_REGISTRY.
    "glm-5.3": 1_048_576,
    "glm-5.3-flash": 1_048_576,
    "glm-5.3-fireworks": 1_048_576,
    "glm-5.3-flash-fireworks": 1_048_576,
    "gemini-4-neon": 1_048_576,
    "gemini-4-carbon": 1_048_576,
    "gemini-4-hydrogen": 1_048_576,
    "gemini-4-argon": 1_048_576,
    "gemini-3.1-pro-preview": 1_048_576,
    "gemini-3.8-flash": 1_048_576,
    "gemini-3.6-flash": 1_048_576,
    "gemini-3.5-flash-lite": 1_048_576,
    "gemini-3.1-flash-lite": 1_048_576,
}

# ============================================================================
# Context Pressure & Compaction
# ============================================================================

CONTEXT_COMPACTION_THRESHOLD = 0.70
"""Fraction of EFFECTIVE context window from which the runtime writes a
summary in the background (AsyncAgentRunner._start_summary_if_due).

History: this constant was lowered to 0.40 in the original Phase-1
ship, but that put the runtime on top of the soft-band pressure note
(Channel 2 also activates at 0.40). The runtime preempted the agent
every time → Channels 2 and 3 were inert. Restored to 0.80 for Phase 2
so the agent had a real 40–80% cooperation window: pressure notes at
40%, strong-band advisory at 60%, and runtime fallback at 80%.

Dropped to 0.70 for Phase 2.5 (May 2026) after Slack-session observation
showed the agent almost never self-calls summarize_context — strong-band
notes get ignored and long DMs cruise from ~60% up past 80% without
compacting. 0.70 narrows the cooperation window enough that the runtime
takes over before the model has time to drift into another long tool
chain in a near-full context. See docs/COMPACTION-DECISION-DRAFT.md."""

PRICE_STEP_COMPACTION_FRACTION = 0.90
"""Fraction of a model's long-prompt price step past which the runtime
writes a summary in the background, when that comes before
CONTEXT_COMPACTION_THRESHOLD of the window. Some models bill a whole call at
a second, higher card once its prompt passes a size
(``providers.MODEL_LONG_PROMPT_PRICING_PER_M``): GPT-6.x at 272k (2x input,
1.5x output) on a 1.05M window, Haiku 5.5 at 100k (5x). Read against the
window alone, compaction waited until about 735k on GPT-6.x, so a long
session ran most of its calls on the higher card. The 10% margin covers what
the next request adds before it is measured, so the summary call and the
call after stay under the step."""

SUMMARY_WAIT_FRACTION = 0.85
"""Fraction of the effective window past which a request waits for the summary
that is being written. It starts at CONTEXT_COMPACTION_THRESHOLD (or the price
step), and the agent goes on working meanwhile: writing one took 2 to 6.5
minutes on 2026-12-29, in which the agent did nothing. The 15% between the two
is 142k tokens of new work on a 1M window."""

SUMMARY_RETRY_FRACTION = 0.03
"""After a summary failed, the context grows by this much of the window before
the next one starts."""

CONTEXT_AWARENESS_THRESHOLD = 0.25
"""Fraction at which we start appending per-observation token-usage
tags so the agent has continuous pressure visibility."""

KEEP_RECENT_COMPUTER_IMAGES = 4
"""Recent computer-use screenshots kept as image blocks in model history."""

MAX_REQUEST_IMAGES_SAFETY = 80
"""Soft request-level image ceiling; leaves provider headroom for attachments."""

PROMPT_CACHE_TTL_MARGIN_S = 30.0
"""A sent prompt counts as cached until this long before the provider's cache
lifetime runs out (5 minutes on Anthropic, 30 on OpenAI's GPT-5.6 and later)."""

CACHE_KEEPALIVE_LEAD_S = 60.0
"""A keep-alive goes out this long before the prompt's cache would expire:
4 minutes after the last call on Anthropic's 5-minute cache."""

CACHE_KEEPALIVE_PINGS = 2
"""Keep-alives per pause between turns, so a reply within about 13 minutes
finds the prompt still cached. Each costs a cache read of the prompt (0.1x
input); a reply after an expired cache writes it all again at 1.25x. Two was
the cheapest cap on three weeks of main sessions: 11.5% below no keep-alive,
against 7.3% for a 1-hour cache lifetime and 10.2% for four keep-alives."""

SUMMARY_REQUEST_HEADROOM_TOKENS = 4_096
"""Room for the instruction a summary adds when it continues the session's
prompt (see engine.compaction.PromptPrefix)."""

MEDIA_COMPACTION_FRACTION = 0.9
"""Compact when the history's images pass this part of what the provider takes
in one request (count or bytes, see engine.providers.MediaLimits)."""

KEEP_RECENT_TOKENS = 80_000
"""The newest steps a compaction keeps as they are, in tokens, images counted.
Was 10 messages until 2026-12-28, whatever they held: the agent then read again
what it had just read (read_file calls in the 20 calls after a compaction went
from 78 to 150)."""

KEEP_RECENT_WINDOW_FRACTION = 0.2
KEEP_RECENT_TRANSCRIPT_FRACTION = 0.25
"""And never more than these parts of the model's window and of the transcript,
so that a compaction frees most of the room."""

MIN_TOKENS_TO_SUMMARIZE = 2_000
"""Minimum estimated tokens of *summarizable* content (messages NOT in
the kept recent tail) before ``Compactor.compact()`` will run. Not a count of
messages: a short session with one giant result can need a compaction too."""

MAX_COMPACTION_ATTEMPTS = 3
"""How many times compaction can be retried in a single turn."""

MAX_CHARS_TO_SUMMARIZE = 400_000
"""Maximum characters of transcript fed to the compaction LLM."""

# ============================================================================
# Mid-session Working Memory Trigger (Call B between compactions)
# ============================================================================

WM_EXTRACT_TURN_DEBOUNCE = 3
"""Minimum turn gap between consecutive mid-session working-memory extractions
(Call B fires triggered by session_memory mutations or other primitive signals).
The trigger is skipped if fewer than this many turns have elapsed since the
last Call B OR since the last compaction-driven Call B. Prevents runaway
LLM spend when the agent appends to session_memory several times in one turn."""

# ============================================================================
# Content Truncation Ratios
# ============================================================================

TRUNCATION_HEAD_RATIO = 0.70
"""When truncating long content, keep this fraction from the start."""

TRUNCATION_TAIL_RATIO = 0.25
"""When truncating long content, keep this fraction from the end."""

MIN_CONTENT_LENGTH_FOR_TRUNCATION = 500
"""Don't truncate content shorter than this (characters)."""

# ============================================================================
# Compaction Budget Allocation
# ============================================================================

COMPACTION_START_BUDGET_RATIO = 0.40
"""Fraction of compaction budget allocated to start of conversation."""

COMPACTION_END_BUDGET_RATIO = 0.40
"""Fraction of compaction budget allocated to end of conversation."""

COMPACTION_BUFFER_RATIO = 0.20
"""Fraction of compaction budget reserved as buffer."""

COMPACTION_CONTENT_TRUNCATION_THRESHOLD = 2_000
"""Content blocks larger than this get head/tail truncated during compaction."""

COMPACTION_CONTENT_HEAD = 1_200
"""Characters kept from the head of large content blocks."""

COMPACTION_CONTENT_TAIL = 600
"""Characters kept from the tail of large content blocks."""

COMPACTION_RECENT_MESSAGES_FOR_FOOTER = 3
"""Number of recent messages included in compaction summary footer."""

# ============================================================================
# Agent Loop -- Iterations
# ============================================================================

BASE_ITERATIONS = 24
"""Base number of iterations in the dynamic max_iterations formula."""

ITERATIONS_PER_AUTH_PROFILE = 8
"""Extra iterations added per auth profile."""

MIN_ITERATIONS = 100
"""Floor for max_iterations regardless of auth profiles."""

MAX_ITERATIONS = 160
"""Ceiling for max_iterations regardless of auth profiles."""

MAX_CONSECUTIVE_ERRORS = 3
"""Consecutive provider errors before the agent gives up."""

# ============================================================================
# Agent Loop -- Loop Detection
# ============================================================================

CONSECUTIVE_IDENTICAL_CALL_THRESHOLD = 2
"""Same tool+args called this many times in a row triggers a loop-break."""

VERIFICATION_CONSECUTIVE_THRESHOLD = 6
"""Same tool (name-only) called this many times triggers end-turn verification."""

VERIFICATION_ITERATION_THRESHOLD = 10
"""Minimum total iterations before end-turn verification can fire."""

STEERING_TAG_OPEN = "<agent-steering>"
STEERING_TAG_CLOSE = "</agent-steering>"
"""Wrap injected steering messages so the API layer can identify and redact them."""

RUNTIME_MESSAGE_OPENINGS: tuple[str, ...] = (
    "[sub-agent memo",
    "[message from agent",
    "[background command memo",
    "[system]",
    "[monitor ",
    "[Previous conversation summary",
    "[This session began as a spoken",
    STEERING_TAG_OPEN,
)
"""Openings of user-role messages the user did not write: a sub-agent's memo,
another agent's message, a wake prompt ("[system] ..."), a monitor's event, a
runtime nudge, and the summaries a session can be seeded with."""

LOOP_DETECTION_EXEMPT_TOOLS: frozenset[str] = frozenset({
    # Computer-use / UI manipulation tools -- repeating the same action
    # with the same args is a NORMAL pattern for direct screen control.
    "screenshot",
    "click",
    "move_mouse",
    "type_text",
    "press_key",
    "key_down",
    "key_up",
    "scroll",
    "focus_window",
    "list_windows",
    "list_displays",
    "read_ax_tree",
    "find_element",
    "cursor_position",
    "wait",
    "inspect_region",
    "appshot",
    "computer_use",
})
"""Tools exempt from consecutive-call loop detection.

Computer-control / UI manipulation tools where repetition is the normal
idiom -- the screen state changes between calls even when arguments are
identical, so the 'you already called this' injection is a false positive
that breaks legitimate multi-step UI workflows.

When a batch contains only exempt tools, loop-tracking counters are left
untouched so the model can call freely without tripping either the
loop-break or verification injections."""

# ============================================================================
# Timeouts (seconds)
# ============================================================================

ANTHROPIC_API_TIMEOUT = 300.0
"""Timeout for Anthropic API calls."""

# Compaction runs two parallel calls. The SDK timeout above is 300 s, which
# is far too long to hold a Slack turn on a best-effort call. Call B (working
# memory) is dropped after this; Call A (the summary) must exist, so it gets
# longer before the compaction is declared failed.
WORKING_MEMORY_CALL_TIMEOUT_S = 90.0
SUMMARY_CALL_TIMEOUT_S = 300.0
"""Floor of the summary deadline. Summaries think at the session's own effort. A long transcript needs more: on
2026-10-25 and 10-26 the summary of a 190k-token DM transcript (Opus 5.5,
cold cache) answered about 235 s in, 10 s past the deadline, twice, so the
compaction failed and the operator had waited four minutes for nothing.
``engine.compaction.summary_call_timeout_s`` grows the deadline with the
size: the floor, plus SUMMARY_CALL_TIMEOUT_PER_KTOKEN_S per 1,000 tokens
summarized, capped at SUMMARY_CALL_TIMEOUT_MAX_S."""
SUMMARY_CALL_TIMEOUT_PER_KTOKEN_S = 1.0
SUMMARY_CALL_TIMEOUT_MAX_S = 900.0

SUMMARY_CHECK_TIMEOUT_S = 180.0
"""For the second reading, which lists what the summary left out."""
SUMMARY_CHECK_MIN_TOKENS = 20_000
"""A smaller removed part is not read a second time."""

DEFAULT_BASH_TIMEOUT = 120.0
"""Default timeout for bash command execution."""

# ============================================================================
# Session Management
# ============================================================================

MAX_SESSION_EVENTS = 10_000
"""Max events kept per session before trimming."""

# ============================================================================
# Display & Formatting
# ============================================================================

PARALLEL_TOOL_LIMIT = 5
"""Default parallel tool execution limit in system prompt."""

# ============================================================================
# Tool Result Display
# ============================================================================

TOOL_ARGS_LOG_PREVIEW = 200
"""Truncation for tool args in log messages."""

TOOL_RESULT_LOG_PREVIEW = 200
"""Truncation for tool results in log messages."""

ERROR_LOG_TRUNCATION = 500
"""Error text truncation for metrics/logging."""

# ============================================================================
# Token Estimation
# ============================================================================

CHARS_PER_TOKEN_ESTIMATE = 3
"""Conservative chars-per-token for fallback estimation."""

CHARS_PER_TOKEN_DEFAULT = 3.5
"""Default chars-per-token for token-to-char conversion."""

MESSAGE_TOKEN_OVERHEAD = 4
"""Overhead tokens per message (structural markers)."""

# ============================================================================
# Errors & Retry
# ============================================================================

TRANSIENT_HTTP_CODES = frozenset({500, 502, 503, 504, 521, 522, 523, 524, 529})
"""HTTP status codes treated as transient/retryable."""

ERROR_MESSAGE_TRUNCATION = 600
"""Max error message length in error responses."""

# ============================================================================
# Primary Probe (Fallback Recovery)
# ============================================================================

PRIMARY_PROBE_MAX_TOKENS = 1
"""Max tokens for the lightweight primary-provider probe request."""
