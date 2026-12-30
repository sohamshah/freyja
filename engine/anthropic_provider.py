"""
Anthropic Claude provider implementation with streaming and extended thinking.

Implements the ModelProvider protocol for Claude models via the
Anthropic Python SDK, with full support for:
- Async/await operations
- Streaming responses
- Extended thinking (claude-opus-4-5, claude-haiku-4-5) — budget_tokens
- Adaptive thinking (every 4.6+ model, Haiku 5.5, the Fable tiers; see
  ADAPTIVE_THINKING_MODELS) — type="adaptive" + output_config.effort
- Tool use with thinking block preservation
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Awaitable, Callable

try:
    import anthropic
    from anthropic import APIError, APIStatusError
    from anthropic import AuthenticationError as AnthropicAuthError
except ImportError:
    raise ImportError(
        "anthropic package not installed. Install with: uv sync --extra anthropic"
    )

from engine.providers import (
    AuthenticationError,
    BillingError,
    ContextOverflowError,
    FastModeUnavailableError,
    ImageDimensionsTooLargeError,
    ImagePayloadTooLargeError,
    MediaLimits,
    ModelNotFoundError,
    ProviderError,
    ProviderResponse,
    RateLimitError,
    ToolCallResponse,
)
from engine.constants import (
    ANTHROPIC_API_TIMEOUT,
    DEFAULT_CONTEXT_WINDOW,
    DEFAULT_MAX_TOKENS,
    DEFAULT_THINKING_BUDGET_TOKENS,
    MODEL_CONTEXT_WINDOWS,
)
from engine.anthropic_files import AnthropicImageFiles, file_refs_enabled
from engine.image_fit import MANY_IMAGE_MAX_DIM, MAX_IMAGE_DIM
from engine.tools import ToolDefinition
from engine.types import (
    APIUsage,
    DocumentBlock,
    ImageBlock,
    Message,
    RedactedThinkingBlock,
    StreamEvent,
    TextBlock,
    TextDeltaEvent,
    ThinkingBlock,
    ThinkingConfig,
    ThinkingDeltaEvent,
    ToolCall,
    ToolInputDeltaEvent,
    ToolUseStartEvent,
    image_media_type_supported,
    unsupported_image_placeholder_text,
)

logger = logging.getLogger(__name__)


def _anthropic_image_block(
    block: ImageBlock, files: AnthropicImageFiles | None = None
) -> dict[str, Any]:
    """Serialize an ImageBlock for the Anthropic API, swapping any media type
    Anthropic can't accept (e.g. image/svg+xml) for a text placeholder so one
    bad block can't 400 the whole request. See SUPPORTED_IMAGE_MEDIA_TYPES.
    An image already uploaded through ``files`` goes by file ID."""
    if image_media_type_supported(block.media_type):
        source = files.source_for(block) if files is not None else None
        if source is not None:
            return {"type": "image", "source": source}
        return block.to_api_format()
    return {"type": "text", "text": unsupported_image_placeholder_text(block.media_type)}


# Re-export for backward compatibility (some tests/callers import from here)
# Canonical definitions live in engine.constants

# Models that support any form of extended thinking (budget OR adaptive).
# Adaptive-thinking models live in ADAPTIVE_THINKING_MODELS below; the union
# of the two sets gates the `supports_thinking` property. Pre-4.6 Opus/Sonnet
# use the legacy `{type: "enabled", budget_tokens: N}` shape; 4.6+ uses
# `{type: "adaptive"}` and is rejected with 400 if budget_tokens is set.
# When adding a model see docs/ADDING-A-MODEL.md — these three sets +
# `engine/types.py:_ADAPTIVE_THINKING_MODEL_IDS` must move together.
ADAPTIVE_THINKING_MODELS = {
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-sonnet-4-6",
    "claude-opus-4-6",
    "claude-haiku-5-5",
    "claude-opus-4-7",
    "claude-opus-4-8",
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
}
# Models whose "thinking off" setting is `between_tools` instead of
# omitting the `thinking` field. Keep in sync with
# engine/types.py:_BETWEEN_TOOLS_THINKING_MODEL_IDS — that copy is what
# ThinkingConfig actually reads; this one documents the capability next to
# its siblings and is what `supports_thinking_off` reports.
BETWEEN_TOOLS_THINKING_MODELS = {
    "claude-sonnet-5-5",
}
# Models whose API writes a summary on request (beta). It reads the thinking in
# the messages it summarizes, and the thinking in the messages kept after it
# stays valid. After a summary of our own the API drops that thinking (probed on
# Opus 5.6: five blocks kept against five dropped, for the same text).
COMPACTION_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-fable-5",
    "claude-opus-5-6",
    "claude-opus-5-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-5-6",
    "claude-sonnet-5-5",
    "claude-sonnet-5",
    "claude-sonnet-4-6",
    "claude-haiku-5-5",
}
COMPACTION_BETA = "compact-2026-09-04"
COMPACTION_INSTRUCTIONS_MAX_CHARS = 16_384
# Summary room. A summary that hits the limit comes back empty, and thinking
# counts toward it: Anthropic asks for 64,000 at the two highest efforts.
_COMPACTION_MAX_TOKENS = 32_000
_COMPACTION_MAX_TOKENS_HIGH = 64_000

# Haiku 4.5 sat in the adaptive set until 2026-11-17 and answered every
# thinking-on request with 400 "adaptive thinking is not supported on this
# model" (probed); it takes the budget shape and no effort.
LEGACY_THINKING_MODELS = {
    "claude-opus-4-5",
    "claude-haiku-4-5",
}
THINKING_MODELS = ADAPTIVE_THINKING_MODELS | LEGACY_THINKING_MODELS

# Models where thinking cannot be turned off at all — no `disabled`, no
# `budget_tokens`, no `between_tools`. Effort is the only lever. Asking for
# "none" on one of these silently yields full adaptive thinking, which is
# why their reasoning ladders in bridge/freyja_bridge.py omit the rung.
ALWAYS_THINKING_MODELS = {
    # Sonnet 5.6 refuses the `between_tools` that turns thinking off on
    # Sonnet 5.5 (400, probed 2026-12-27).
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-fable-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
}

# Models whose thinking blocks are checked against the conversation that
# produced them on EVERY account. A block replayed after any edit to
# `system`, `tools` or an earlier message is a 400 ("The block is bound to a
# different conversation"), and resending the same body fails the same way.
# Freyja edits history on purpose (compaction, condensed results, retries), so these
# requests ask the API to drop the stale blocks instead:
# `thinking.block_binding.prefix_mismatch_behavior = "drop_block"` under the
# THINKING_BINDING_BETA header. Probed 2026-11-17 on Fable 5.2: an edited
# system prompt gave the 400 without it and a `thinking_dropped` entry in
# `input_transformations` with it. Opus 5.6 and Sonnet 5.6 did the same
# (2026-12-27). Opus 5.5, Sonnet 5.5, Haiku 5.5 and Fable 5.1 run the same
# check only for accounts created on or after 2026-08-31, and sending the
# field would opt this older account in, so they are left out on purpose.
THINKING_BINDING_DROP_MODELS = {
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-fable-5-2",
}
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"

# Models that accept fast mode (speed: "fast" + fast-mode-2026-02-01 beta).
# Per Anthropic docs: 4.6 fast mode is deprecated as of 4.8 launch and falls
# back to standard speed at standard pricing; we still list it so existing
# requests don't silently break. 4.7 is stricter than 4.6 — it *errors* on
# speed:"fast" rather than falling back — but it stays listed for the same
# reason. Only 5.5 gets a distinct `-fast` tier id in AVAILABLE_MODELS.
# Opus 4.8 fast mode ends 2026-11-30 (an error after that, not a fallback).
FAST_MODE_MODELS = {
    # Fable 5.2 fast mode is $16/$80 (2x standard) and needs no allowlist:
    # the docs give it a default fast-mode rate limit in the Start, Build and
    # Scale tiers. Opus 5.6 has fast mode only on Google Cloud, so it is not
    # here. Mythos 5.2 is verified-orgs-only and Freyja does not list it.
    "claude-fable-5-2",
    # Opus 5.5 fast mode is $8/$40 (2x standard).
    "claude-opus-5-5",
    "claude-opus-4-7",
    "claude-opus-4-6",
}
FAST_MODE_BETA = "fast-mode-2026-02-01"
# What an org without fast-mode quota for a model gets on every
# `speed: "fast"` request, as a 429: "This request would exceed your
# organization's rate limit of 0 fast mode input tokens per minute
# (org: …, model: claude-opus-4-8)". A standing condition, not a burst to
# wait out: see _rate_limit_error and _drop_fast_mode. Probed 2026-11-05:
# Opus 5.5 fast served, Opus 4.8 and Opus 5 fast answered this.
_FAST_MODE_NO_QUOTA = re.compile(r"rate limit of 0 fast mode", re.IGNORECASE)

# Models that accept `role: "system"` mid-conversation in the messages
# array (after a user turn). Per Anthropic docs only Opus 4.8 supports
# this at the moment; everything else 400s. The provider's
# _convert_messages path falls back to a `[System context]:` user-prefix
# squash on unsupported models so post-compaction summaries still reach
# the model.
INLINE_SYSTEM_MESSAGE_MODELS = {
    # Both answered with 200 (probed 2026-12-27).
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    # Both answered a user → system message with 200 (probed 2026-11-17).
    "claude-fable-5-2",
    "claude-haiku-5-5",
    # Sonnet 5.5 supports these; plain Sonnet 5 does not, so this is a real
    # gain when moving the Sonnet tier forward — post-compaction summaries
    # reach the model as operator text instead of a squashed user prefix.
    "claude-sonnet-5-5",
    "claude-opus-4-8",
}

# Models that take a per-message effort change while thinking is on: an
# effort-only system message, {"role": "system", "content": [],
# "output_config": {"effort": ...}}, under MESSAGE_EFFORT_BETA. Placed after
# the last user turn, it sets the effort of the reply to that turn. A request
# whose top-level effort differs from the cached request's reads only the
# tools, the system prompt and the messages before the first assistant turn
# from the cache (measured on Opus 5.5 and Sonnet 5.5, 2026-11-30); with the
# per-message change it reads the whole prompt. Opus 5.5 and Sonnet 5.5
# accept it next to their refusal fallbacks (probed the same day), and so do
# Opus 5.6 and Sonnet 5.6 (2026-12-27).
MESSAGE_EFFORT_MODELS = {
    "claude-opus-5-6",
    "claude-sonnet-5-6",
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
}
MESSAGE_EFFORT_BETA = "mid-conversation-output-config-2026-07-01"

# Models that REJECT forced tool_choice ({"type":"tool"} / {"type":"any"}) with
# a 400 "tool_choice forces tool use is not compatible with this model." Their
# always-on (Mythos-class) reasoning makes forced tool use incompatible even
# when the request omits the thinking param. Verified empirically against the
# live API (2026-06): claude-fable-5 rejects both forced modes but reliably
# calls a single tool under tool_choice:"auto"; opus-4-8/4-7, sonnet-4-6, and
# haiku-4-5 all accept forced tool use. complete_structured falls back to
# "auto" for these; the retry-on-400 path covers any future model not listed.
FORCED_TOOL_CHOICE_UNSUPPORTED_MODELS = {
    # Substring match: also covers claude-fable-5-1 and claude-fable-5-2.
    # Haiku 5.5 accepts forced tool use (probed 2026-11-17), so it stays out.
    "claude-fable-5",
    # Opus 5.5 joins the Fable tier here: tool_choice {"type":"any"} and
    # {"type":"tool"} both 400 with
    #   tool_choice: type "tool" and "any" are not supported for this model.
    # on the Messages API *and* count_tokens. Documented at launch
    # (2026-09-22), not inferred from a live probe.
    "claude-opus-5-5",
    # Sonnet 5.5 (2026-09-28) carries the same restriction, also documented
    # at launch. NOTE the substring match below: "claude-sonnet-5-5" does
    # NOT match the still-supported "claude-sonnet-5", so legacy Sonnet 5
    # sessions keep forced tool use.
    "claude-sonnet-5-5",
    # Both answered 400 to `any` and `tool` (probed 2026-12-27).
    "claude-opus-5-6",
    "claude-sonnet-5-6",
}


def _model_rejects_forced_tool_choice(model: str) -> bool:
    """True if `model` 400s on forced tool_choice (substring match tolerates a
    dated/`-fast` suffix on the model id)."""
    m = (model or "").lower()
    return any(base in m for base in FORCED_TOOL_CHOICE_UNSUPPORTED_MODELS)


# Models whose safety classifiers can decline a request with
# stop_reason="refusal" (HTTP 200, possibly cutting the stream mid-output) —
# and false-positive on benign adjacent topics (e.g. a Kindle *device*
# jailbreak discussion tripping the cyber classifier, observed 2026-07-06).
# For these we opt into Anthropic's server-side refusal fallbacks: a declined
# request is transparently re-served by the model's targets below, in order,
# inside the same call. A decline before any output isn't billed; the rescue
# bills at the fallback model's own rates.
#
# A target must be in the model's `allowed_fallback_models` (GET
# /v1/models/{model}). Any other target is a 400 on every request: Sonnet 5.5
# shipped with claude-opus-4-8 and could not answer at all. Checked
# 2026-10-09: Fable 5 / 5.1 and Opus 5.5 allow claude-opus-4-8 and
# claude-opus-5; Sonnet 5.5 allows only claude-sonnet-5. Checked 2026-12-27:
# Opus 5.6 allows claude-opus-5-5, claude-opus-5 and claude-opus-4-8; Sonnet
# 5.6 allows claude-sonnet-5-5 and claude-sonnet-5. If the API refuses a
# target anyway, the provider drops it and retries (see _request_error).
# Fable 5.1 and 5.2 take the claude-fable-5 row through the substring match
# (Fable 5.2 with opus-4-8 and drop_block: 200, probed 2026-11-17). Haiku 5.5
# has no server-side fallback (a fallbacks list is a 400) and matches no row.
REFUSAL_FALLBACK_TARGETS: dict[str, tuple[str, ...]] = {
    "claude-fable-5": ("claude-opus-4-8",),
    "claude-mythos-5": ("claude-opus-4-8",),
    # The 5.6 pair declines more biology, cryptography and LLM-development
    # requests than 5.5, so 5.5 comes first. The older model behind it
    # catches the cyber requests both decline. `general_harms` and
    # `reasoning_extraction` refusals are never retried on either.
    "claude-opus-5-6": ("claude-opus-5-5", "claude-opus-4-8"),
    "claude-sonnet-5-6": ("claude-sonnet-5-5", "claude-sonnet-5"),
    # Opus 5.5 ships classifiers too — a biology one on top of the cyber
    # classifier Opus 5 ran, plus a `reasoning_extraction` category that
    # fires when a prompt pushes the model to restate its own reasoning.
    # Same dead-turn failure mode as Fable 5, so same opt-in.
    "claude-opus-5-5": ("claude-opus-4-8",),
    # Sonnet 5.5 declines in five categories (cyber, bio, frontier_llm,
    # reasoning_extraction, general_harms). Anthropic's own server-side
    # fallback only retries cyber and frontier_llm for this model, so the
    # other three still surface as a refusal to the operator — the opt-in
    # is a partial net here, not a complete one.
    "claude-sonnet-5-5": ("claude-sonnet-5",),
}
SERVER_FALLBACK_BETA = "server-side-fallback-2026-06-01"

# (model, target) → the API's message, for refusal fallbacks refused in this
# process ("'…' is not a valid fallback target for '…'", or a feature the
# target lacks). Requests for that model go without the fallback from then
# on, so a changed allow-list costs one failed call, not every turn.
_REFUSED_FALLBACKS: dict[tuple[str, str], str] = {}

# Signatures of summaries the API wrote and later refused. Those go as text.
_REFUSED_COMPACTION_BLOCKS: set[str] = set()


def _add_beta(request_kwargs: dict[str, Any], beta: str) -> None:
    """Add `beta` to the request's comma-separated `anthropic-beta` header."""
    extra_headers = request_kwargs.get("extra_headers") or {}
    existing = extra_headers.get("anthropic-beta")
    betas = existing.split(",") if existing else []
    if beta not in betas:
        betas.append(beta)
    extra_headers["anthropic-beta"] = ",".join(betas)
    request_kwargs["extra_headers"] = extra_headers


def _api_error_message(error: Exception) -> str:
    """The API's own message for an error, without the per-request id."""
    body = getattr(error, "body", None)
    inner = body.get("error") if isinstance(body, dict) else None
    if isinstance(inner, dict) and isinstance(inner.get("message"), str):
        return inner["message"]
    return re.sub(r"req_\w+", "", str(error))


def _refusal_fallback_targets(model: str) -> tuple[str, ...]:
    """The server-side refusal fallbacks for `model`, first choice first.
    Longest name first, so a model never takes a shorter name's targets."""
    m = (model or "").lower()
    for base in sorted(REFUSAL_FALLBACK_TARGETS, key=len, reverse=True):
        if base in m:
            return REFUSAL_FALLBACK_TARGETS[base]
    return ()


def _model_wants_refusal_fallback(model: str) -> bool:
    """True if `model` should request server-side refusal fallbacks."""
    return bool(_refusal_fallback_targets(model))


def _normalize_stop_details(raw: Any) -> dict[str, Any] | None:
    """Normalize a stop_details value (pydantic model or dict) to a dict.

    The SDK may expose `stop_details` as a typed RefusalStopDetails object,
    an attr bag, or a raw dict depending on which event it came from.
    """
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if hasattr(raw, "model_dump"):
        return raw.model_dump()
    if hasattr(raw, "__dict__"):
        return {k: v for k, v in raw.__dict__.items() if not k.startswith("_")}
    return {"raw": str(raw)}

# Model speed tiers for user selection
# NOTE: currently unreferenced — nothing reads this dict. Kept in sync
# anyway so a future reader doesn't wire up a stale "most capable" alias.
# Keep in step with engine/providers.py:MODEL_SPEED_TIERS, including its
# note on why the 5.5 models hold these seats rather than the 5.6 pair.
MODEL_SPEED_TIERS = {
    "fast": "claude-haiku-5-5",       # Fastest, most cost-effective
    "medium": "claude-sonnet-5-5",    # Balanced speed/capability
    "slow": "claude-opus-5-5",        # Most capable (adaptive thinking, 128k out)
}


@dataclass
class AnthropicConfig:
    """Configuration for Anthropic provider."""

    api_key: str | None = None
    """API key (defaults to ANTHROPIC_API_KEY env var)."""

    model: str = "claude-sonnet-5-5"
    """Model to use."""

    max_tokens: int = DEFAULT_MAX_TOKENS
    """Default max tokens for responses."""

    timeout: float = ANTHROPIC_API_TIMEOUT
    """Request timeout in seconds (longer for thinking)."""

    base_url: str | None = None
    """Optional custom base URL."""

    thinking: ThinkingConfig = field(default_factory=ThinkingConfig)
    """Extended thinking configuration."""


# Type alias for stream event callbacks
StreamCallback = Callable[[StreamEvent], None]


class AnthropicProvider:
    """
    Anthropic Claude model provider with streaming and extended thinking.

    Implements the ModelProvider protocol for the agent harness.

    Example:
        provider = AnthropicProvider(
            config=AnthropicConfig(
                model="claude-sonnet-5-5",
                thinking=ThinkingConfig(enabled=True, budget_tokens=10000),
            )
        )

        # Sync completion
        response = provider.complete(
            messages=[Message(role="user", content="Hello!")],
            system_prompt="You are a helpful assistant.",
        )

        # Async streaming
        async for event in provider.stream(messages, system_prompt=prompt):
            if isinstance(event, TextDeltaEvent):
                print(event.text, end="", flush=True)
    """

    def __init__(self, config: AnthropicConfig | None = None):
        """
        Initialize the Anthropic provider.

        Args:
            config: Provider configuration. If None, uses defaults
                    with API key from environment.
        """
        import os

        self._config = config or AnthropicConfig()

        # Get API key
        api_key = self._config.api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError(
                "Anthropic API key required. Set ANTHROPIC_API_KEY environment "
                "variable or pass api_key in config."
            )

        # Initialize sync client
        self._client = anthropic.Anthropic(
            api_key=api_key,
            base_url=self._config.base_url,
            timeout=self._config.timeout,
        )

        # Initialize async client
        self._async_client = anthropic.AsyncAnthropic(
            api_key=api_key,
            base_url=self._config.base_url,
            timeout=self._config.timeout,
        )

        # Images go by Files API ID once uploaded (engine/anthropic_files.py);
        # first-party API only.
        self._image_files: AnthropicImageFiles | None = (
            AnthropicImageFiles(self._async_client, api_key)
            if file_refs_enabled(self._config.base_url)
            else None
        )

        # The `-fast` suffix is a Freyja-side tier marker, not a real
        # Anthropic model id. Strip it before sending to the API and
        # remember to attach `speed: "fast"` + the fast-mode beta header
        # on every request. Per Anthropic docs, fast mode runs the same
        # weights at higher OTPS, so for context-window lookup and
        # capability gating we treat the base id as authoritative.
        configured_model = self._config.model
        if configured_model.endswith("-fast"):
            self._fast_mode = True
            self._model = configured_model[: -len("-fast")]
            self._public_model_id = configured_model
        else:
            self._fast_mode = False
            self._model = configured_model
            self._public_model_id = configured_model
        if self._fast_mode and self._model not in FAST_MODE_MODELS:
            raise ValueError(
                f"Fast mode requested for {self._model}, but only "
                f"{sorted(FAST_MODE_MODELS)} support it."
            )
        self._context_window = MODEL_CONTEXT_WINDOWS.get(
            self._model, DEFAULT_CONTEXT_WINDOW
        )
        # Mutable session_id set by the runner before each call for log correlation
        self.session_id: str | None = None

    @property
    def name(self) -> str:
        """Provider name."""
        return "anthropic"

    @property
    def model_id(self) -> str:
        """Model identifier as configured, `-fast` suffix included, because
        the cost meter prices each call by it."""
        return self._public_model_id

    @property
    def context_window(self) -> int:
        """Maximum context window size in tokens."""
        return self._context_window

    @property
    def prompt_cache_ttl_s(self) -> float:
        """How long a cache breakpoint lives after its last use. Every
        breakpoint here is `ephemeral` with the default 5-minute lifetime."""
        return 300.0

    @property
    def supports_thinking(self) -> bool:
        """Whether the current model supports extended thinking."""
        return self._model in THINKING_MODELS

    @property
    def supports_thinking_off(self) -> bool:
        """Whether this model can run with up-front thinking turned off.

        False for Opus 5.5 / Fable-class models, where thinking is always
        on and the only lever is `effort`. True for between_tools models
        and for every pre-5.5 model, where omitting `thinking` works.
        """
        if self._model in BETWEEN_TOOLS_THINKING_MODELS:
            return True
        return self._model not in ALWAYS_THINKING_MODELS

    def takes_reply_effort(self, thinking: ThinkingConfig | None) -> bool:
        """Whether a request sent with ``thinking`` can lower the effort of its
        reply alone (``complete(reply_effort=...)``), keeping the cached
        prompt. Only with thinking on (see MESSAGE_EFFORT_MODELS)."""
        think_config = thinking or self._config.thinking
        return self._model in MESSAGE_EFFORT_MODELS and think_config.enabled

    async def close(self) -> None:
        """Close the async client to release resources."""
        if hasattr(self, "_async_client") and self._async_client:
            await self._async_client.close()

    def sends_inline(self, block: ImageBlock) -> bool:
        """Whether the next request carries this image's bytes. An uploaded
        image goes by file ID, and the request size limit does not count it
        (measured 2026-12-29: 145 images, 834 MB as base64, in one request)."""
        return self._image_files is None or self._image_files.source_for(block) is None

    async def upload_images(self, messages: list[Message]) -> None:
        """Upload what is still inline, so that the request gets smaller."""
        if self._image_files is not None:
            await self._image_files.prepare(messages, wait_for_newest=True)

    @property
    def media_limits(self) -> MediaLimits:
        """https://platform.claude.com/docs/en/build-with-claude/vision#request-limits
        600 images at a 1M window, 128 MB per request, and 3,000 px per side
        past 20 images. The model sees 2,576 px at most, so 3,000 px from the
        first image on loses nothing and never rewrites an image already sent."""
        return MediaLimits(
            images=600 if self.context_window >= 1_000_000 else 100,
            image_bytes=100 * 1024 * 1024,
            image_px=MANY_IMAGE_MAX_DIM,
        )

    @property
    def writes_summaries(self) -> bool:
        """Whether ``compact_messages`` works on this model."""
        return self._model in COMPACTION_MODELS

    def compact_messages(
        self,
        messages: list[Message],
        *,
        instructions: str,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        thinking: ThinkingConfig | None = None,
        timeout: float = 600.0,
    ) -> ProviderResponse:
        """Have the API summarize ``messages`` (synchronous).

        The response's ``compaction_block`` takes their place at the start of
        every later request. Send the start of the conversation up to a reply,
        with the conversation's own tools, system prompt and thinking: that is
        a request already sent, so the prompt cache has it, and the messages
        after it keep their thinking. No block comes back when the model
        declined or ran out of room (see ``stop_reason``).
        """
        request_kwargs = self._build_request(
            messages, tools=tools, system_prompt=system_prompt, thinking=thinking,
        )
        effort = (request_kwargs.get("output_config") or {}).get("effort")
        request_kwargs["max_tokens"] = (
            _COMPACTION_MAX_TOKENS_HIGH if effort in ("xhigh", "max") else _COMPACTION_MAX_TOKENS
        )
        request_kwargs["extra_body"] = {
            **(request_kwargs.get("extra_body") or {}),
            "compaction": {
                "type": "summarize",
                "instructions": instructions[:COMPACTION_INSTRUCTIONS_MAX_CHARS],
            },
        }
        _add_beta(request_kwargs, COMPACTION_BETA)
        self._log_request(request_kwargs, "compact_messages")
        # Streamed, because a long one outlives an idle connection. The events
        # are read as JSON, not through the SDK's types: a block sent back with
        # a field the API did not return is refused.
        body: dict[str, Any] = {"content": [], "usage": {}}
        try:
            with self._client.messages.with_streaming_response.create(
                **request_kwargs, stream=True, timeout=timeout,
            ) as raw:
                for line in raw.iter_lines():
                    if not line.startswith("data:"):
                        continue
                    event = json.loads(line[5:])
                    kind = event.get("type")
                    if kind == "message_start":
                        body["model"] = (event.get("message") or {}).get("model")
                    elif kind == "content_block_start":
                        body["content"].append(event.get("content_block") or {})
                    elif kind == "message_delta":
                        body.update(event.get("delta") or {})
                        body["usage"].update(event.get("usage") or {})
                    elif kind == "error":
                        detail = event.get("error") or {}
                        raise ProviderError(
                            str(detail.get("message") or detail), code=detail.get("type"),
                            retryable=True,
                        )
        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e
        usage = APIUsage()
        for call in (body.get("usage") or {}).get("iterations") or []:
            usage.input_tokens += call.get("input_tokens") or 0
            usage.output_tokens += call.get("output_tokens") or 0
            usage.cache_read_tokens += call.get("cache_read_input_tokens") or 0
            usage.cache_write_tokens += call.get("cache_creation_input_tokens") or 0
        block = next(
            (b for b in body.get("content") or [] if b.get("type") == "compaction"), None,
        )
        return ProviderResponse(
            content=str((block or {}).get("content") or ""),
            usage=usage,
            stop_reason=body.get("stop_reason"),
            stop_details=_normalize_stop_details(body.get("stop_details")),
            model=body.get("model"),
            compaction_block=block,
        )

    def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: ThinkingConfig | None = None,
        tool_choice: dict | str | None = None,
        reply_effort: str | None = None,
        cache_tail: bool = True,
    ) -> ProviderResponse:
        """
        Send a completion request to Claude (synchronous).

        Args:
            messages: Conversation history
            tools: Available tool definitions
            system_prompt: System prompt to prepend
            max_tokens: Maximum tokens to generate
            thinking: Override thinking config for this request
            tool_choice: Anthropic's dict, or "none" to answer in text only
            reply_effort: An effort for this reply only, sent as a
                per-message effort change after the last message, so the
                request keeps ``thinking``'s effort and reads a prompt cached
                with it. Ignored unless ``takes_reply_effort(thinking)``.
            cache_tail: Write the conversation up to its end to the prompt
                cache. False for a one-off request that no later request
                continues: the write bills 1.25x input and is never read.

        Returns:
            ProviderResponse with content, usage, and thinking blocks

        Raises:
            ProviderError: On API errors
        """
        # Build request
        request_kwargs = self._build_request(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
            tool_choice=tool_choice,
            reply_effort=reply_effort,
            cache_tail=cache_tail,
        )

        # Make request
        try:
            response = self._client.messages.create(**request_kwargs)
        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e

        # Parse response
        return self._parse_response(response)

    async def complete_async(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: ThinkingConfig | None = None,
        tool_choice: dict | None = None,
    ) -> ProviderResponse:
        """
        Send a completion request to Claude (async).

        Same as complete() but async.
        """
        if self._image_files is not None:
            await self._image_files.prepare(messages)
        request_kwargs = self._build_request(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
            tool_choice=tool_choice,
        )
        self._log_request(request_kwargs, "complete_async")

        try:
            response = await self._async_client.messages.create(**request_kwargs)
        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e

        return self._parse_response(response)

    async def keep_prompt_cached(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        thinking: ThinkingConfig | None = None,
    ) -> ProviderResponse | None:
        """Re-read the cached prompt so it stays cached another 5 minutes.

        ``messages`` is the prompt the last call sent, and the reply that
        ended the turn. ``tools``, ``system_prompt`` and ``thinking`` are what
        that call sent. The request repeats them with the conversation
        breakpoint on the reply, plus a placeholder message, and asks for no
        output. Billed: a cache read of the prompt and a 5-minute write of the
        reply. The entry it leaves ends at the reply, where the next turn's
        request finds it.

        Every setting must be the cached call's. A different effort reads
        only the tools, the system prompt and the messages before the first
        assistant turn: the ping then wrote the whole conversation again, under
        settings the next real call does not use (measured 2026-11-30 on Opus
        5.5; in one live session 87 low-effort pings cost $68 and made no real
        call cheaper). Anthropic documents the same for tool_choice, so the
        ping sends none, as the runner's calls do. max_tokens 0 runs the prompt
        and returns no output. The budget
        thinking shape (Haiku 4.5, Opus 4.5) refuses 0 and needs max_tokens
        above its budget, so there the ping thinks briefly (~130 tokens on
        Haiku 4.5).

        A 1-hour breakpoint can't do this cheaply: it does not reuse 5-minute
        entries, so it writes the whole prompt again at 2x the input rate
        (measured). Returns None when the reply has no block that can carry a
        breakpoint.
        """
        if self._image_files is not None:
            await self._image_files.prepare(messages)
        request_kwargs = self._build_request(
            [*messages, Message(role="user", content=".")],
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=1,
            thinking=thinking,
        )
        if (request_kwargs.get("thinking") or {}).get("type") != "enabled":
            request_kwargs["max_tokens"] = 0
        api_messages = request_kwargs["messages"]
        for block in api_messages[-1].get("content") or []:
            if isinstance(block, dict):
                block.pop("cache_control", None)
        reply = api_messages[-2] if len(api_messages) >= 2 else None
        content = reply.get("content") if reply and reply.get("role") == "assistant" else None
        if isinstance(content, str) and content:
            reply["content"] = content = [{"type": "text", "text": content}]
        carriers = [
            b for b in content or []
            if isinstance(b, dict) and b.get("type") not in ("thinking", "redacted_thinking")
        ]
        if not carriers:
            return None
        carriers[-1]["cache_control"] = {"type": "ephemeral"}
        self._log_request(request_kwargs, "keep_prompt_cached")

        try:
            response = await self._async_client.messages.create(**request_kwargs)
        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e

        return self._parse_response(response)

    async def complete_structured(
        self,
        messages: list[Message],
        *,
        schema: dict,
        schema_name: str = "structured_output",
        schema_description: str | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        strict: bool = True,
        thinking: ThinkingConfig | None = None,
    ) -> "StructuredResponse":
        """
        Generate a structured JSON response matching the given schema.

        Anthropic has no native response_format / json_schema mode — instead,
        this method synthesizes a tool from the schema, forces the tool call
        via tool_choice, and extracts the tool call arguments as the parsed
        structured data. This is the pattern Anthropic documentation recommends
        for structured output.
        """
        from engine.providers import StructuredResponse
        from engine.tools import ToolDefinition, ToolTier

        # Synthesize a tool from the schema
        synthetic_tool = ToolDefinition(
            name=schema_name,
            description=schema_description or f"Emit the {schema_name} structured output",
            summary=schema_name,
            parameters=schema,
            tier=ToolTier.HOT,
            strict=strict,
        )

        # Disable thinking for structured output (the model should just emit
        # the tool call, not reason about it)
        effective_thinking = thinking or ThinkingConfig(enabled=False)

        async def _call(tool_choice: dict) -> ProviderResponse:
            return await self.complete_async(
                messages=messages,
                tools=[synthetic_tool],
                system_prompt=system_prompt,
                max_tokens=max_tokens,
                thinking=effective_thinking,
                tool_choice=tool_choice,
            )

        forced_choice = {"type": "tool", "name": schema_name}
        auto_choice = {"type": "auto"}

        # Some models (e.g. claude-fable-5) 400 on forced tool_choice but call a
        # single tool reliably under "auto" — skip the doomed forced attempt for
        # those. For every other model, force the tool call (guarantees the
        # structured output) and fall back to "auto" only if the model turns out
        # to reject forced use too (future-proofs the list above).
        use_forced = not _model_rejects_forced_tool_choice(self._model)
        try:
            response = await _call(forced_choice if use_forced else auto_choice)
        except ProviderError as exc:
            if use_forced and "forces tool use is not compatible" in str(exc).lower():
                logger.info(
                    "complete_structured: %s rejects forced tool_choice; "
                    "retrying with tool_choice=auto",
                    self._model,
                )
                response = await _call(auto_choice)
            else:
                raise

        # Raw response logging — debugging structured output failures.
        tool_call_names = (
            [tc.name for tc in response.tool_calls] if response.tool_calls else []
        )
        logger.info(
            "complete_structured RAW \u2190 %s | schema=%s | stop=%s | content_len=%d | tool_calls=%s | in=%d out=%d",
            self._model,
            schema_name,
            response.stop_reason,
            len(response.content or ""),
            tool_call_names,
            response.usage.input_tokens,
            response.usage.output_tokens,
        )

        # Extract the tool call arguments as the structured data
        if response.tool_calls:
            for tc in response.tool_calls:
                if tc.name == schema_name:
                    logger.info(
                        "complete_structured PARSED | schema=%s | keys=%s | sample=%.200s",
                        schema_name,
                        list(tc.arguments.keys()) if isinstance(tc.arguments, dict) else "non-dict",
                        str(tc.arguments),
                    )
                    return StructuredResponse(
                        data=tc.arguments,
                        usage=response.usage,
                        stop_reason=response.stop_reason,
                        model=response.model,
                    )

        # Model didn't call the tool — return raw text for caller to handle
        logger.warning(
            "complete_structured FAILED | schema=%s | stop=%s | content=%.500s",
            schema_name,
            response.stop_reason,
            response.content or "<empty>",
        )
        return StructuredResponse(
            data={},
            usage=response.usage,
            stop_reason=response.stop_reason,
            model=response.model,
            raw_text=response.content,
        )

    async def stream(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: ThinkingConfig | None = None,
        on_event: StreamCallback | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """
        Stream a completion response from Claude.

        Yields stream events as they arrive, including:
        - TextDeltaEvent: Text content chunks
        - ThinkingDeltaEvent: Thinking content chunks
        - ToolUseStartEvent: Tool use block started
        - ToolInputDeltaEvent: Tool input JSON chunks

        Args:
            messages: Conversation history
            tools: Available tool definitions
            system_prompt: System prompt to prepend
            max_tokens: Maximum tokens to generate
            thinking: Override thinking config for this request
            on_event: Optional callback for each event

        Yields:
            StreamEvent instances as they arrive
        """
        if self._image_files is not None:
            await self._image_files.prepare(messages)
        request_kwargs = self._build_request(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
        )
        self._log_request(request_kwargs, "stream")

        try:
            async with self._async_client.messages.stream(
                **request_kwargs
            ) as stream:
                current_block_type: str | None = None
                current_tool_id: str = ""
                current_tool_name: str = ""

                async for event in stream:
                    stream_event: StreamEvent | None = None

                    if event.type == "content_block_start":
                        block = event.content_block
                        current_block_type = block.type

                        if block.type == "tool_use":
                            current_tool_id = block.id
                            current_tool_name = block.name
                            stream_event = ToolUseStartEvent(
                                id=block.id,
                                name=block.name,
                            )

                    elif event.type == "content_block_delta":
                        delta = event.delta

                        if delta.type == "text_delta":
                            stream_event = TextDeltaEvent(text=delta.text)

                        elif delta.type == "thinking_delta":
                            stream_event = ThinkingDeltaEvent(
                                thinking=delta.thinking
                            )

                        elif delta.type == "input_json_delta":
                            stream_event = ToolInputDeltaEvent(
                                partial_json=delta.partial_json
                            )

                    if stream_event:
                        if on_event:
                            on_event(stream_event)
                        yield stream_event

        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e

    async def stream_to_response(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: ThinkingConfig | None = None,
        on_event: StreamCallback | None = None,
    ) -> ProviderResponse:
        """
        Stream a completion and return the final response.

        Combines streaming with getting the complete response object.
        Useful when you want to stream events but also need the final
        ProviderResponse with full content and usage.

        Args:
            messages: Conversation history
            tools: Available tool definitions
            system_prompt: System prompt to prepend
            max_tokens: Maximum tokens to generate
            thinking: Override thinking config for this request
            on_event: Optional callback for each event

        Returns:
            ProviderResponse with complete content and usage
        """
        if self._image_files is not None:
            await self._image_files.prepare(messages)
        request_kwargs = self._build_request(
            messages=messages,
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
        )
        self._log_request(request_kwargs, "stream_to_response")

        try:
            async with self._async_client.messages.stream(
                **request_kwargs
            ) as stream:
                # Always iterate the raw events — even without an on_event
                # callback — because the SDK's stream accumulator copies
                # stop_reason from `message_delta` but silently DROPS
                # `stop_details` (verified against anthropic 0.94:
                # lib/streaming/_messages.py accumulate_event). Without this
                # capture, a streamed refusal loses its category/explanation
                # and the diagnostics show a bare stop_reason.
                captured_stop_details: Any = None
                async for event in stream:
                    if event.type == "message_delta":
                        _sd = getattr(
                            getattr(event, "delta", None), "stop_details", None
                        )
                        if _sd is not None:
                            captured_stop_details = _sd

                    if on_event is None:
                        continue

                    stream_event: StreamEvent | None = None

                    if event.type == "content_block_start":
                        block = event.content_block
                        if block.type == "tool_use":
                            stream_event = ToolUseStartEvent(
                                id=block.id,
                                name=block.name,
                            )
                        elif block.type == "fallback":
                            # A server-side refusal fallback: what streamed
                            # before this was the declined model's partial.
                            # Tell listeners to drop the text so far (the
                            # runner keeps a stopped reply's text; this must
                            # not be part of it). See _parse_response.
                            stream_event = StreamEvent(type="text_reset")

                    elif event.type == "content_block_delta":
                        delta = event.delta
                        if delta.type == "text_delta":
                            stream_event = TextDeltaEvent(text=delta.text)
                        elif delta.type == "thinking_delta":
                            stream_event = ThinkingDeltaEvent(
                                thinking=delta.thinking
                            )
                        elif delta.type == "input_json_delta":
                            stream_event = ToolInputDeltaEvent(
                                partial_json=delta.partial_json
                            )

                    if stream_event:
                        # Handle both sync and async callbacks
                        result = on_event(stream_event)
                        if asyncio.iscoroutine(result):
                            await result

                # Get final message
                response = await stream.get_final_message()
                parsed = self._parse_response(response)
                if parsed.stop_details is None and captured_stop_details is not None:
                    parsed.stop_details = _normalize_stop_details(
                        captured_stop_details
                    )
                    if parsed.stop_reason == "refusal":
                        logger.warning(
                            "refusal stop_details recovered from stream delta | "
                            "model=%s | details=%s",
                            self._model, parsed.stop_details,
                        )

                # Log response summary
                tool_names = [tc.name for tc in (parsed.tool_calls or [])]
                text_preview = (parsed.content or "")[:100].replace("\n", " ")
                logger.info(
                    "LLM RESPONSE ← %s | stop=%s | in=%d out=%d tokens | tools=%s | text=%s",
                    request_kwargs.get("model", self._model),
                    parsed.stop_reason,
                    parsed.usage.input_tokens if parsed.usage else 0,
                    parsed.usage.output_tokens if parsed.usage else 0,
                    tool_names if tool_names else "none",
                    text_preview if text_preview else "(empty)",
                )
                return parsed

        except AnthropicAuthError as e:
            raise AuthenticationError(str(e)) from e
        except APIStatusError as e:
            raise self._request_error(e, request_kwargs) from e
        except APIError as e:
            raise ProviderError(str(e), retryable=True) from e

    def _log_request(self, request_kwargs: dict[str, Any], method: str) -> None:
        """Log key details about an outgoing LLM request."""
        model = request_kwargs.get("model", self._model)
        msgs = request_kwargs.get("messages", [])
        tools = request_kwargs.get("tools", [])
        system = request_kwargs.get("system", "")
        max_tokens = request_kwargs.get("max_tokens", 0)
        thinking = request_kwargs.get("thinking")

        # Estimate message payload size (rough char count → ~4 chars/token)
        msg_chars = sum(
            len(json.dumps(m.get("content", ""), default=str)) for m in msgs
        )
        est_tokens = msg_chars // 4

        # Last message role + truncated preview
        last_role = msgs[-1].get("role", "?") if msgs else "?"
        last_content = msgs[-1].get("content", "") if msgs else ""
        if isinstance(last_content, list):
            # Multi-block: grab first text block
            for block in last_content:
                if isinstance(block, dict) and block.get("type") == "text":
                    last_content = block.get("text", "")
                    break
            else:
                last_content = str(last_content)[:80]
        preview = str(last_content)[:500].replace("\n", " ")

        sid = self.session_id or "-"
        logger.info(
            "LLM %s → %s | session=%s | %d msgs (~%dk tok) | %d tools | max_tokens=%d | thinking=%s | last=[%s] %s",
            method,
            model,
            sid,
            len(msgs),
            est_tokens // 1000,
            len(tools) if tools else 0,
            max_tokens,
            "off" if not thinking or thinking.get("type") == "disabled" else "on",
            last_role,
            preview,
        )

    def _build_request(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: ThinkingConfig | None = None,
        tool_choice: dict | str | None = None,
        reply_effort: str | None = None,
        cache_tail: bool = True,
    ) -> dict[str, Any]:
        """Build the API request kwargs."""
        # Convert messages to Anthropic format
        anthropic_messages = self._convert_messages(messages)

        # Convert tools to Anthropic format
        anthropic_tools = None
        if tools:
            anthropic_tools = [self._convert_tool(t) for t in tools]

        # Determine thinking config
        think_config = thinking or self._config.thinking

        # Calculate max_tokens
        effective_max_tokens = max_tokens or self._config.max_tokens

        # Budget-shape models need max_tokens > budget_tokens; adaptive
        # models don't have this constraint.
        if think_config.enabled and self._model in LEGACY_THINKING_MODELS:
            # Ensure max_tokens > budget_tokens for legacy models
            effective_max_tokens = max(
                effective_max_tokens,
                think_config.budget_tokens + 1024,
            )

        # Build request
        request_kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": effective_max_tokens,
            "messages": anthropic_messages,
        }

        if system_prompt:
            # Use block format with cache_control so the system prompt
            # (often ~20k tokens) is cached across iterations within a turn.
            request_kwargs["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        if anthropic_tools:
            # Mark the last tool with cache_control so the full tool
            # definition block is included in the cached prefix.
            anthropic_tools[-1]["cache_control"] = {"type": "ephemeral"}
            request_kwargs["tools"] = anthropic_tools

        # Third cache breakpoint: the most recent compaction summary, if
        # one is in the message list. The summary text is stable across
        # iterations (it changes only when a new compaction happens, by
        # which point the cache reset is unavoidable anyway), so adding
        # a third ephemeral breakpoint here lets long-lived sessions
        # keep cache reuse going past the system + tools prefix.
        # Anthropic allows up to 4 cache_control markers per request.
        _try_cache_compaction_summary(anthropic_messages)

        # Fourth (and last) breakpoint: the conversation tail. Without it the
        # message history after the compaction summary was never written to
        # the cache, so every turn re-processed the entire transcript at full
        # input rate — by far the largest recurring cost in a long session, and
        # the reason a forked session couldn't reuse its parent's prefix.
        if cache_tail:
            _try_cache_conversation_tail(anthropic_messages)

        # Anthropic format: {"type": "tool", "name": "..."}. "none" is the
        # provider-neutral spelling the compactor uses.
        if tool_choice == "none":
            tool_choice = {"type": "none"}
        if tool_choice:
            request_kwargs["tool_choice"] = tool_choice

        # Add thinking if supported. Note this is NOT gated on
        # `think_config.enabled` any more: on a between_tools model
        # (Sonnet 5.5) "off" is an explicit `{"type": "between_tools"}`
        # block, not the absence of one, so to_api_param decides. It still
        # returns None for off-on-every-other-model, which keeps the old
        # behaviour everywhere else.
        if self.supports_thinking:
            thinking_param = think_config.to_api_param(self._model)
            if thinking_param:
                request_kwargs["thinking"] = thinking_param

                # output_config.effort for adaptive models (4.6+). Returns
                # None for between_tools — see ThinkingConfig for why.
                output_config = think_config.get_output_config(self._model)
                if output_config:
                    request_kwargs["output_config"] = output_config

        # A lower effort for this reply only: a per-message effort change after
        # the last message, behind every breakpoint. The top-level effort stays
        # the cached request's, so the prompt is still read from the cache (see
        # MESSAGE_EFFORT_MODELS).
        if reply_effort and self.takes_reply_effort(think_config):
            anthropic_messages.append(
                {"role": "system", "content": [], "output_config": {"effort": reply_effort}}
            )
            _add_beta(request_kwargs, MESSAGE_EFFORT_BETA)

        if any(self._reads_compaction_block(m) for m in messages[:2]):
            _add_beta(request_kwargs, COMPACTION_BETA)

        # Fast mode (research preview). The SDK doesn't know `speed` yet,
        # so we inject it via `extra_body`, and the beta header via
        # `extra_headers`. Per Anthropic docs, fast-mode requests don't
        # share cached prefixes with standard-mode requests, so swapping
        # mode mid-session burns the cache once at the switch — operator-
        # visible as a one-time spike in input_tokens.
        if self._fast_mode:
            extra_body = request_kwargs.get("extra_body") or {}
            extra_body["speed"] = "fast"
            request_kwargs["extra_body"] = extra_body
            _add_beta(request_kwargs, FAST_MODE_BETA)

        # Drop stale thinking blocks instead of failing the turn, on models
        # that check every account (see THINKING_BINDING_DROP_MODELS). Also
        # on a thinking-off call: these models think anyway, and the check
        # runs on every replayed block either way.
        if self._model in THINKING_BINDING_DROP_MODELS:
            thinking = request_kwargs.get("thinking") or {"type": "adaptive"}
            if thinking.get("type") == "adaptive":
                request_kwargs["thinking"] = {
                    **thinking,
                    "block_binding": {"prefix_mismatch_behavior": "drop_block"},
                }
                _add_beta(request_kwargs, THINKING_BINDING_BETA)

        # Server-side refusal fallbacks (beta). Fable-class safety
        # classifiers can decline a request with stop_reason="refusal" —
        # opting in makes the API transparently re-serve the declined
        # request on the model's fallback targets within the same call, so
        # the user gets an answer instead of a dead turn. SDK 0.94 doesn't
        # type `fallbacks` yet, so it's wired via extra_body/extra_headers
        # like fast mode above. Response markers: a `fallback` content
        # block at each switch point and `response.model` naming the model
        # that actually served the message (see _parse_response).
        # The API checks the request against the targets too. Only Sonnet
        # 5.5 takes `between_tools` thinking (its thinking-off), so such a
        # request goes without: with claude-sonnet-5 it is a 400.
        fallback_targets = [
            target
            for target in _refusal_fallback_targets(self._model)
            if (self._model, target) not in _REFUSED_FALLBACKS
        ]
        thinking_type = (request_kwargs.get("thinking") or {}).get("type")
        if fallback_targets and thinking_type != "between_tools":
            extra_body = request_kwargs.get("extra_body") or {}
            extra_body["fallbacks"] = [{"model": target} for target in fallback_targets]
            request_kwargs["extra_body"] = extra_body
            _add_beta(request_kwargs, SERVER_FALLBACK_BETA)

        return request_kwargs

    def _reads_compaction_block(self, msg: Message) -> bool:
        """Whether ``msg`` goes as the summary the API signed: this model takes
        one, and the API has not refused this one."""
        block = msg.compaction_block
        return (
            block is not None
            and self._model in COMPACTION_MODELS
            and block.get("signature") not in _REFUSED_COMPACTION_BLOCKS
        )

    @staticmethod
    def _sanitize_tool_id(tool_id: str) -> str:
        """Sanitize tool_use/tool_result IDs for Anthropic API.

        Anthropic requires IDs to match ^[a-zA-Z0-9_-]+$.
        IDs from other providers (Cerebras/OpenAI) may contain dots,
        colons, or other characters that fail validation.
        """
        return re.sub(r"[^a-zA-Z0-9_-]", "_", tool_id)

    def _convert_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        """Convert internal messages to Anthropic format.

        For most Anthropic models, an inline ``role: "system"`` entry in
        the messages array returns a 400. We squash those into a
        ``role: "user"`` message prefixed with ``[System context]:`` —
        works on every model, even though it weakens the instruction's
        priority. On Opus 4.8+ (per `INLINE_SYSTEM_MESSAGE_MODELS`) we
        pass it through verbatim IF the placement rule is satisfied
        (immediately after a user turn). The 4.8 path preserves prompt-
        cache hits across compaction summaries — every other turn after
        a compaction used to invalidate cache because the user-prefix
        squash changed the prefix hash.
        """
        result = []

        supports_inline_system = self._model in INLINE_SYSTEM_MESSAGE_MODELS

        def _last_is_user_turn() -> bool:
            """Whether the previously-appended message is a real user
            turn — the docs require system messages to immediately
            follow a user turn (or an assistant turn ending in server
            tool use, which Freyja doesn't currently emit). A
            ``tool_result`` is wrapped here as ``role: "user"`` with a
            single tool_result content block; that's not a real user
            turn for placement purposes, so we exclude it explicitly to
            avoid the API returning a 400 on a borderline-legal shape."""
            if not result or result[-1].get("role") != "user":
                return False
            content = result[-1].get("content")
            if isinstance(content, list):
                # Pure tool_result wrapper → not a real user turn.
                if all(
                    isinstance(b, dict) and b.get("type") == "tool_result"
                    for b in content
                ):
                    return False
            return True

        for msg in messages:
            if self._reads_compaction_block(msg):
                result.append({"role": "assistant", "content": [dict(msg.compaction_block)]})
            elif msg.role == "system":
                content_text = (
                    msg.content if isinstance(msg.content, str)
                    else "".join(
                        getattr(b, "text", "") for b in msg.content
                        if isinstance(b, TextBlock)
                    )
                )
                if supports_inline_system and _last_is_user_turn():
                    # 4.8 path. Cache-friendly because it doesn't change
                    # the byte-identical prefix of earlier turns.
                    result.append({
                        "role": "system",
                        "content": content_text,
                    })
                else:
                    # Fallback for every other model OR when placement
                    # doesn't satisfy the 4.8 rule (e.g. a compaction
                    # summary inserted right after a tool_result).
                    result.append({
                        "role": "user",
                        "content": f"[System context]: {content_text}",
                    })
            elif msg.role == "user":
                # Handle user messages with potential image content
                if isinstance(msg.content, str):
                    result.append({
                        "role": "user",
                        "content": msg.content,
                    })
                else:
                    # Convert content blocks to API format
                    api_content: list[dict[str, Any]] = []
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            api_content.append({"type": "text", "text": block.text})
                        elif isinstance(block, ImageBlock):
                            api_content.append(_anthropic_image_block(block, self._image_files))
                        elif isinstance(block, DocumentBlock):
                            api_content.append(block.to_api_format())
                        else:
                            # Fallback for other block types
                            api_content.append({"type": "text", "text": str(block)})
                    result.append({
                        "role": "user",
                        "content": api_content,
                    })
            elif msg.role == "assistant":
                # Build content including thinking and tool_use blocks
                content: list[dict[str, Any]] = []

                # Add thinking blocks first (must be preserved for tool use)
                if msg.thinking_blocks:
                    for block in msg.thinking_blocks:
                        if isinstance(block, ThinkingBlock):
                            content.append({
                                "type": "thinking",
                                "thinking": block.thinking,
                                "signature": block.signature,
                            })
                        elif isinstance(block, RedactedThinkingBlock):
                            content.append({
                                "type": "redacted_thinking",
                                "data": block.data,
                            })

                # Add text content if present. Whitespace-only text blocks
                # are rejected by the API ("text content blocks must contain
                # non-whitespace text"), so they're never emitted.
                if msg.content:
                    text = msg.content if isinstance(msg.content, str) else str(msg.content)
                    if text.strip():
                        content.append({"type": "text", "text": text})

                # Add tool_use blocks if present
                if msg.tool_calls:
                    for tc in msg.tool_calls:
                        content.append({
                            "type": "tool_use",
                            "id": self._sanitize_tool_id(tc.id),
                            "name": tc.name,
                            "input": tc.arguments,
                        })

                # Use list content if we have thinking/tool calls, string otherwise
                if msg.thinking_blocks or msg.tool_calls:
                    result.append({"role": "assistant", "content": content})
                else:
                    text = msg.content if isinstance(msg.content, str) else str(msg.content or "")
                    if not text.strip():
                        # Empty assistant turn — e.g. a refusal stub persisted
                        # by a pre-fix transcript. Serializing it produces an
                        # empty/whitespace text block the API 400s on, and two
                        # in a row used to merge into "\n\n" and permanently
                        # poison the session. Drop it from the request.
                        logger.warning(
                            "dropping empty assistant message from request "
                            "(likely a persisted refusal stub)"
                        )
                        continue
                    result.append({"role": "assistant", "content": text})

            elif msg.role == "tool_result":
                # Tool results go in user message with tool_result block.
                # The Anthropic API accepts either a string or a list of
                # text/image content blocks for the tool_result content
                # field — so a tool that returns a ToolResult whose
                # content is `list[TextBlock | ImageBlock]` (e.g. a
                # screenshot tool) can round-trip the image back to the
                # model.
                tr_content: Any
                if isinstance(msg.content, str):
                    tr_content = msg.content
                elif isinstance(msg.content, list):
                    api_blocks: list[dict[str, Any]] = []
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            api_blocks.append(
                                {"type": "text", "text": block.text}
                            )
                        elif isinstance(block, ImageBlock):
                            api_blocks.append(_anthropic_image_block(block, self._image_files))
                        else:
                            api_blocks.append(
                                {"type": "text", "text": str(block)}
                            )
                    tr_content = api_blocks
                else:
                    tr_content = str(msg.content)
                result.append({
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": self._sanitize_tool_id(msg.tool_call_id or ""),
                            "content": tr_content,
                        }
                    ],
                })

        # Ensure messages alternate properly (user/assistant)
        return self._ensure_alternating(result)

    def _ensure_alternating(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Ensure messages alternate between user and assistant."""
        if not messages:
            return messages

        result = []
        prev_role = None

        for msg in messages:
            role = msg["role"]

            # If same role as previous, merge content
            if role == prev_role and result:
                prev_content = result[-1]["content"]
                curr_content = msg["content"]

                # Merge content. Filter empty string parts so two empty
                # messages can't merge into a whitespace-only "\n\n" body
                # (the API rejects whitespace-only text blocks).
                if isinstance(prev_content, str) and isinstance(curr_content, str):
                    parts = [p for p in (prev_content, curr_content) if p.strip()]
                    result[-1]["content"] = "\n\n".join(parts)
                elif isinstance(prev_content, list) and isinstance(curr_content, list):
                    result[-1]["content"] = prev_content + curr_content
                elif isinstance(prev_content, str) and isinstance(curr_content, list):
                    result[-1]["content"] = [{"type": "text", "text": prev_content}] + curr_content
                elif isinstance(prev_content, list) and isinstance(curr_content, str):
                    result[-1]["content"] = prev_content + [{"type": "text", "text": curr_content}]
            else:
                result.append(msg)
                prev_role = role

        return result

    def _convert_tool(self, tool: ToolDefinition) -> dict[str, Any]:
        """Convert internal tool definition to Anthropic format."""
        return {
            "name": tool.name,
            "description": tool.description,
            "input_schema": tool.parameters,
        }

    def _parse_response(self, response: Any) -> ProviderResponse:
        """Parse Anthropic response to internal format."""
        # Extract content by type. A server-side refusal fallback inserts a
        # `fallback` content block at each model-switch point — everything
        # BEFORE the last fallback block is the declined model's partial and
        # must not be echoed back on later turns (thinking/tool_use from the
        # refused portion are rejected on replay), so track block positions.
        # Thinking blocks the API dropped (THINKING_BINDING_DROP_MODELS): the
        # model re-thinks where they were, so a run of these shows where the
        # harness edited history. Logged, not acted on.
        dropped = [
            t for t in (getattr(response, "input_transformations", None) or [])
            if (t.get("type") if isinstance(t, dict) else getattr(t, "type", None))
            == "thinking_dropped"
        ]
        if dropped:
            first = dropped[0]
            logger.info(
                "%s dropped %d replayed thinking block(s), first at %s (%s)",
                self._model, len(dropped),
                first.get("path") if isinstance(first, dict) else getattr(first, "path", "?"),
                first.get("reason") if isinstance(first, dict) else getattr(first, "reason", "?"),
            )

        text_parts = []
        tool_calls = []
        thinking_blocks = []
        fallback_boundary = -1  # index of the last `fallback` block, if any
        fallback_switches: list[str] = []

        for idx, block in enumerate(response.content):
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    (idx, ToolCallResponse(
                        id=block.id,
                        name=block.name,
                        arguments=block.input,
                    ))
                )
            elif block.type == "thinking":
                thinking_blocks.append(
                    (idx, ThinkingBlock(
                        thinking=block.thinking,
                        signature=getattr(block, "signature", ""),
                    ))
                )
            elif block.type == "redacted_thinking":
                thinking_blocks.append(
                    (idx, RedactedThinkingBlock(
                        data=block.data,
                    ))
                )
            elif block.type == "fallback":
                fallback_boundary = idx
                try:
                    raw = (
                        block.model_dump() if hasattr(block, "model_dump")
                        else dict(block.__dict__)
                    )
                except Exception:  # noqa: BLE001
                    raw = {}
                from_model = (raw.get("from") or {}).get("model", "?")
                to_model = (raw.get("to") or {}).get("model", "?")
                fallback_switches.append(f"{from_model} declined → {to_model}")

        served_by: str | None = None
        if fallback_switches:
            served_by = str(getattr(response, "model", "") or "") or None
            logger.warning(
                "refusal fallback engaged | requested=%s | %s | served_by=%s",
                self._model,
                "; ".join(fallback_switches),
                served_by or "?",
            )
        elif getattr(response, "model", None) and self._model not in str(response.model):
            served_by = str(response.model)
            # Sticky fallback routing serves the turn directly on the
            # fallback model with no fallback block — the model name on
            # the response is the only signal.
            logger.info(
                "request served by %s (requested %s — sticky refusal-fallback routing)",
                response.model, self._model,
            )

        # Drop thinking/tool_use blocks from before the fallback boundary
        # (the refused model's partial); keep everything after it. Text
        # blocks are kept in full — the API itself uses the partial text
        # as continuation context for the fallback model.
        thinking_blocks = [b for i, b in thinking_blocks if i > fallback_boundary]
        tool_calls = [tc for i, tc in tool_calls if i > fallback_boundary]

        # Build usage
        usage = APIUsage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            cache_read_tokens=getattr(response.usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(response.usage, "cache_creation_input_tokens", 0) or 0,
        )

        # When the request asked for fast mode, the response's
        # `usage.speed` field tells us which speed was actually used.
        # Per the Opus 4.8 launch notes, 4.6 with `speed: "fast"` will
        # eventually fall back to standard at standard pricing — log the
        # actual mode so a silent fallback is visible in the bridge log
        # instead of hiding under the cost panel.
        actual_speed = getattr(response.usage, "speed", None)
        if self._fast_mode and actual_speed and actual_speed != "fast":
            logger.warning(
                "fast mode requested but response usage.speed=%s | model=%s",
                actual_speed, self._model,
            )

        # Capture `stop_details` (Opus 4.7+ refusal categorization)
        # straight through, normalized to a dict for downstream consumers.
        # ALWAYS log a refusal — with the full details when the API sent
        # them, and an explicit "(none provided)" when it didn't, so the
        # bridge log never shows a refusal that just looks like a silent
        # early stop.
        stop_details = _normalize_stop_details(
            getattr(response, "stop_details", None)
        )
        if response.stop_reason == "refusal":
            logger.warning(
                "refusal stop | model=%s | served_by=%s | stop_details=%s",
                self._model,
                getattr(response, "model", "?"),
                stop_details if stop_details else "(none provided)",
            )

        return ProviderResponse(
            content="\n".join(text_parts),
            tool_calls=tool_calls if tool_calls else None,
            usage=usage,
            stop_reason=response.stop_reason,
            stop_details=stop_details,
            model=response.model,
            served_by=served_by,
            thinking_blocks=thinking_blocks if thinking_blocks else None,
        )

    def _request_error(
        self, error: APIStatusError, request_kwargs: dict[str, Any]
    ) -> ProviderError:
        """Convert an API error from a request. A missing upload drops the
        file IDs that request used; the error is retryable only if some were
        dropped, so the resend (images inline) can't loop. A refused refusal
        fallback is dropped the same way: the resend goes without it."""
        converted = self._convert_api_error(error)
        block = _sent_compaction_block(request_kwargs)
        if block is not None and getattr(error, "status_code", None) == 400 and (
            "compaction" in f"{_api_error_message(error)} {getattr(error, 'body', '')}".lower()
        ):
            _REFUSED_COMPACTION_BLOCKS.add(str(block.get("signature")))
            logger.warning("API refused the signed summary; sending it as text: %s", error)
            return ProviderError(
                str(error), status=400, code="compaction_block_refused", retryable=True,
            )
        if converted.code == "file_not_found":
            dropped = (
                self._image_files.forget_request_files(request_kwargs)
                if self._image_files is not None
                else 0
            )
            logger.warning("Uploaded image missing (%s); dropped %d file IDs", error, dropped)
            converted.retryable = dropped > 0
        elif converted.code == "invalid_fallback":
            reason = _api_error_message(error)
            sent = [
                fb.get("model")
                for fb in (request_kwargs.get("extra_body") or {}).get("fallbacks") or []
                if isinstance(fb, dict) and fb.get("model")
            ]
            for target in sent:
                _REFUSED_FALLBACKS[(self._model, target)] = reason
            if sent:
                logger.warning(
                    "API refused refusal fallback %s for %s; sending without it: %s",
                    sent, self._model, error,
                )
            else:
                # The same refusal without a fallback: the model itself lacks
                # the feature, so the fallback was not the cause. Keep it.
                for pair, why in list(_REFUSED_FALLBACKS.items()):
                    if pair[0] == self._model and why == reason:
                        del _REFUSED_FALLBACKS[pair]
            # Without a fallback in the request, resending changes nothing.
            converted.retryable = bool(sent)
        elif converted.code == "fast_mode_unavailable":
            self._drop_fast_mode(converted)
        return converted

    def _rate_limit_error(
        self, message: str, retry_after: float | None = None
    ) -> ProviderError:
        """A 429. One kind never clears: the org has no fast-mode quota for
        the model ("rate limit of 0 fast mode input tokens per minute"). On
        a fast-tier provider that is the tier being refused, not a burst to
        wait out, and _request_error drops the tier for it."""
        if self._fast_mode and _FAST_MODE_NO_QUOTA.search(message):
            return FastModeUnavailableError(
                message, model=self._model, tier_model_id=self._public_model_id
            )
        return RateLimitError(message, retry_after=retry_after)

    def _drop_fast_mode(self, error: ProviderError) -> None:
        """Run the rest of this provider's life at standard speed.

        The org has no fast-mode quota for the model, so every further
        `speed: "fast"` request would get the same 429. From here requests
        go without `speed` and the beta header, and `model_id` is the base
        id, so the cost meter prices the calls the API actually serves.
        The error stays retryable: the resend goes at standard speed. A
        fresh provider on the same `-fast` id tries fast once more, which
        costs one refused request and keeps the notice honest when the
        quota does arrive."""
        if not self._fast_mode:
            return
        logger.warning(
            "fast mode is not enabled for %s on this org; continuing at "
            "standard speed as %s | session=%s | %s",
            self._public_model_id, self._model, self.session_id, error,
        )
        self._fast_mode = False
        self._public_model_id = self._model

    def _convert_api_error(self, error: APIStatusError) -> ProviderError:
        """Convert Anthropic API error to internal error type."""
        message = str(error)
        status = error.status_code

        # Mid-stream SSE error events are raised by the SDK with the
        # status of the already-connected stream response (200), so the
        # status switch below can't see their real nature. The SDK
        # preserves the body's error type — dispatch on it when the
        # status carries no error signal. (getattr: APIStatusError.type
        # only exists since anthropic 0.87 — never crash in the error
        # converter on an older SDK.)
        error_type = getattr(error, "type", None)
        if status < 400 and error_type:
            if error_type in ("api_error", "overloaded_error", "timeout_error"):
                # Transient server-side faults; their HTTP-level twins
                # (500/529) take the retryable branch below.
                return ProviderError(
                    message, status=status, code=error_type, retryable=True
                )
            if error_type == "rate_limit_error":
                return self._rate_limit_error(message)

        if status == 401:
            return AuthenticationError(message)
        elif status == 402:
            return BillingError(message)
        elif status == 429:
            retry_after = None
            if hasattr(error, "response") and error.response:
                retry_after_str = error.response.headers.get("retry-after")
                if retry_after_str:
                    try:
                        retry_after = float(retry_after_str)
                    except ValueError:
                        pass
            return self._rate_limit_error(message, retry_after=retry_after)
        elif status == 404:
            if _is_missing_file_error(message):
                # A referenced upload is gone (see _request_error).
                return ProviderError(message, status=404, code="file_not_found", retryable=True)
            return ModelNotFoundError(message)
        elif status == 400:
            lower = message.lower()
            # The fallback target isn't in the model's allowed_fallback_models,
            # or lacks a feature the request uses (the API checks the request
            # against the target too). Nothing in the history is wrong; when
            # the request had a fallback, _request_error drops it.
            if "not a valid fallback target" in lower or "not supported for this model" in lower:
                return ProviderError(
                    message, status=status, code="invalid_fallback", retryable=False
                )
            # Per-image pixel caps: 8000px per side, or 2000px once the
            # request carries more than 20 images. Examples:
            #   "…image.source.base64.data: At least one of the image
            #    dimensions exceed max allowed size for many-image
            #    requests: 2000 pixels"
            #   "…image dimensions exceed max allowed size: 8000 pixels"
            # The cap is read from the message so a changed limit still
            # recovers; the fallback matches the documented values.
            if "image dimensions exceed" in lower:
                m = re.search(r"(\d+)\s*pixels", lower)
                if m:
                    max_dim = int(m.group(1))
                elif "many-image" in lower:
                    max_dim = MANY_IMAGE_MAX_DIM
                else:
                    max_dim = MAX_IMAGE_DIM
                return ImageDimensionsTooLargeError(message, max_dim=max_dim)
            # Per-image payload-size errors. Match these BEFORE the
            # generic "exceeds" heuristic — they share the word "exceeds"
            # but represent a different problem and need image-specific
            # recovery, not summarization. Example:
            #   "messages.2.content.1.tool_result.content.1.image.source.
            #    base64: image exceeds 5 MB maximum: 5433096 bytes >
            #    5242880 bytes"
            if "image" in lower and (
                ("exceeds" in lower and "bytes" in lower)
                or "image exceeds" in lower
            ):
                max_bytes: int | None = None
                m = re.search(r">\s*(\d+)\s*bytes", message)
                if m:
                    try:
                        max_bytes = int(m.group(1))
                    except ValueError:
                        max_bytes = None
                return ImagePayloadTooLargeError(message, max_bytes=max_bytes)
            # Context overflow heuristic.
            if any(
                term in lower
                for term in (
                    "context",
                    "token",
                    "too long",
                    "too large",
                    "too much media",
                    "exceeds",
                )
            ):
                return ContextOverflowError(message)
            return ProviderError(message, status=status, retryable=False)
        elif status >= 500:
            return ProviderError(message, status=status, retryable=True)
        else:
            return ProviderError(message, status=status, retryable=False)


def _sent_compaction_block(request_kwargs: dict[str, Any]) -> dict[str, Any] | None:
    messages = request_kwargs.get("messages") or [{}]
    content = messages[0].get("content")
    if isinstance(content, list) and content and content[0].get("type") == "compaction":
        return content[0]
    return None


def _is_missing_file_error(message: str) -> bool:
    """The Files API's 404 for a deleted/expired upload: "File `file_…` not found." """
    lower = message.lower()
    return "file" in lower and "not found" in lower and "not_found_error" in lower


_COMPACTION_SUMMARY_MARKER = "[Previous conversation summary]"


def _try_cache_compaction_summary(anthropic_messages: list[dict[str, Any]]) -> None:
    """Mark the most-recent compaction summary message as a cache breakpoint.

    `engine.session.TranscriptManager.get_messages` injects compaction
    summaries as system-role messages, which Anthropic's API doesn't
    support inside ``messages`` — the provider's message-builder rewrites
    them as ``role=user`` with a ``[System context]: [Previous
    conversation summary]\n...`` prefix. This helper walks the rewritten
    message list from the end forward, finds the latest such message,
    and attaches ``cache_control: ephemeral`` to its content so the
    summary text is part of the cached prefix. No-op if no summary is
    present.

    Caps to one cache_control per call to stay under Anthropic's 4-marker
    limit (system + last tool + here + conversation tail = 4).
    """
    first = anthropic_messages[0].get("content") if anthropic_messages else None
    if isinstance(first, list) and first and first[0].get("type") == "compaction":
        first[0]["cache_control"] = {"type": "ephemeral"}
        return
    for msg in reversed(anthropic_messages):
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            if _COMPACTION_SUMMARY_MARKER not in content:
                continue
            msg["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
            return
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and _COMPACTION_SUMMARY_MARKER in (block.get("text") or ""):
                    block["cache_control"] = {"type": "ephemeral"}
                    return


#: Marker for the guidance the runner appends to the user message a request
#: ends with (pressure notes, write-ledger ground truth, the clock, the turn's
#: memories and skills). The conversation breakpoint sits BEFORE these blocks.
#: They stay in the message once sent, so the next request re-reads only their
#: few hundred tokens.
_EPHEMERAL_REMINDER_MARKER = "<system-reminder>"

#: Anthropic's hard cap. system + last tool + compaction summary + tail.
MAX_CACHE_BREAKPOINTS = 4


def _count_cache_breakpoints(anthropic_messages: list[dict[str, Any]]) -> int:
    n = 0
    for msg in anthropic_messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("cache_control"):
                n += 1
    return n


def _try_cache_conversation_tail(anthropic_messages: list[dict[str, Any]]) -> None:
    """Mark the end of the STABLE conversation as a cache breakpoint.

    Why this is worth a marker
    ──────────────────────────
    The other three breakpoints cover tools, the system prompt, and the latest
    compaction summary. Everything after the summary — which in a long-running
    session is the great majority of the transcript — was never written to the
    cache at all, so every turn paid full input rate to re-send history that
    had not changed since the previous turn. Marking the tail turns each turn's
    prefix into the next turn's cache hit, which is the standard incremental
    conversation pattern.

    Why the LAST NON-REMINDER block, not simply the last block
    ─────────────────────────────────────────────────────────
    ``AsyncAgentRunner._augment_messages_with_pressure_note`` appends
    ``<system-reminder>`` blocks to the user message a request ends with.
    Placing the breakpoint on the last block that is NOT a reminder caches
    everything durable; the next request re-processes only the few hundred
    tokens of guidance, which is the cost shape the tail-append seam was
    designed for.

    When the tail message has no such block
    ───────────────────────────────────────
    Some user messages carry the marker in their own text: an operator
    follow-up that arrives mid-turn starts with a reminder header, and so does
    the first message after a stop. With no breakpoint at all, such a request
    read only up to the compaction summary (one call billed 156,448 tokens
    uncached). The breakpoint then goes on the nearest earlier block that can
    carry one, such as the reply before the follow-up, so the request reads
    what the previous request cached and writes only what came since.

    No-ops when the block it would mark is already marked (the compaction
    summary), when there is no marker budget left, or when no block can carry
    a marker.
    """
    if not anthropic_messages:
        return
    if _count_cache_breakpoints(anthropic_messages) >= MAX_CACHE_BREAKPOINTS - 2:
        # -2 accounts for the system block and the last tool definition, which
        # are marked outside the messages list and so aren't counted here.
        return

    for message in reversed(anthropic_messages):
        if message.get("role") == "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            if content.strip() and _EPHEMERAL_REMINDER_MARKER not in content:
                message["content"] = [
                    {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
                ]
                return
            continue
        for block in reversed(content if isinstance(content, list) else []):
            if not isinstance(block, dict):
                continue
            if block.get("cache_control"):
                # Already the compaction-summary breakpoint — one is enough.
                return
            if block.get("type") in ("thinking", "redacted_thinking"):
                continue  # the API takes no cache_control on these
            if block.get("type") == "text" and _EPHEMERAL_REMINDER_MARKER in (
                block.get("text") or ""
            ):
                continue
            block["cache_control"] = {"type": "ephemeral"}
            return


def create_anthropic_provider(
    api_key: str | None = None,
    model: str = "claude-sonnet-5-5",
    thinking: ThinkingConfig | None = None,
    **kwargs,
) -> AnthropicProvider:
    """
    Convenience function to create an Anthropic provider.

    Args:
        api_key: API key (defaults to ANTHROPIC_API_KEY env var)
        model: Model to use
        thinking: Thinking configuration
        **kwargs: Additional config options

    Returns:
        Configured AnthropicProvider
    """
    config = AnthropicConfig(
        api_key=api_key,
        model=model,
        thinking=thinking or ThinkingConfig(),
        **kwargs,
    )
    return AnthropicProvider(config)
