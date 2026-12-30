"""
Model provider abstraction and authentication management.

Provides:
- ModelProvider protocol for LLM provider implementations
- AuthProfile and AuthProfileManager for credential rotation
- ModelFallbackChain for multi-model failover

Key behaviors from OpenClaw:
1. Profile lock: user-specified profiles are never rotated away from
2. Cooldown skip: failing profiles are temporarily excluded
3. Timeout exception: timeouts don't trigger cooldown (run.ts:990)
"""

from __future__ import annotations

import logging
import time
from abc import abstractmethod
from datetime import date, datetime, timezone
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING, Literal, Protocol, runtime_checkable

from engine.constants import (
    CONTEXT_COMPACTION_THRESHOLD,
    PRICE_STEP_COMPACTION_FRACTION,
    SUMMARY_CALL_TIMEOUT_MAX_S,
)
from engine.types import (
    APIUsage,
    FailoverReason,
    Message,
    ThinkingBlock,
    ThinkingConfig,
    RedactedThinkingBlock,
)

if TYPE_CHECKING:
    from engine.tools import ToolDefinition

logger = logging.getLogger(__name__)


# ============================================================================
# Provider Response
# ============================================================================

@dataclass
class ProviderResponse:
    """Response from a model provider completion call."""

    content: str
    """The text content of the response."""

    tool_calls: list["ToolCallResponse"] | None = None
    """Tool calls requested by the model, if any."""

    usage: APIUsage = field(default_factory=APIUsage)
    """Token usage for this call."""

    stop_reason: str | None = None
    """Why the model stopped generating (e.g., 'end_turn', 'tool_use')."""

    stop_details: dict[str, Any] | None = None
    """Provider-native structured stop details when present.

    Anthropic Opus 4.7+ returns a ``stop_details`` object on refusal
    responses describing the category of refusal (e.g. ``safety``,
    ``policy``, ``capability``). Surfaced here so the bridge / UI can
    route differently than a bare ``stop_reason="refusal"``.
    """

    model: str | None = None
    """The model that generated this response."""

    served_by: str | None = None
    """Set when a DIFFERENT model answered than the one requested: the id
    that served the turn. A server-side refusal fallback (the API retries a
    declined request on a target from REFUSAL_FALLBACK_TARGETS) and its
    sticky routing both do this, and the only other sign is the bridge log.
    The bridge turns this into a chat-visible notice — an operator who asked
    for Opus 5.6 and was answered by Opus 5.5 can see which model replied."""

    thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] | None = None
    """Extended thinking blocks from the response, if any."""

    compaction_block: dict[str, Any] | None = None
    """The signed summary of a ``compact_messages`` call, as the API returned it."""


@dataclass(frozen=True)
class MediaLimits:
    """What one request may carry. History is not edited to stay under these:
    the runner compacts when it comes near them."""

    images: int = 80
    image_bytes: int = 12 * 1024 * 1024
    """All images sent inside the request together, as base64. Images that go
    by reference do not count (``sends_inline`` on the provider)."""
    image_px: int = 8_000
    """Per side. An image over it is resized before it is first sent."""
    image_tokens: int | None = None
    """The most one image is billed, where the provider has a lower cap than
    Claude's (see engine.session.estimate_image_tokens)."""


def media_limits(provider: Any) -> MediaLimits:
    limits = getattr(provider, "media_limits", None)
    return limits if isinstance(limits, MediaLimits) else MediaLimits()


@dataclass
class ToolCallResponse:
    """A tool call from the model."""

    id: str
    name: str
    arguments: dict
    provider_kind: str | None = None
    """Provider-native protocol marker, e.g. ``openai.computer_call``."""

    provider_data: dict[str, Any] = field(default_factory=dict)
    """Raw provider metadata needed to round-trip native tool calls."""


@dataclass
class StructuredResponse:
    """
    Response from a structured-output completion call.

    Returned by ModelProvider.complete_structured(). The `data` field holds
    the parsed JSON conforming to the requested schema. On parse failure or
    when the model didn't produce structured output, `data` is an empty dict
    and `raw_text` holds whatever the model actually returned for debugging.
    """

    data: dict
    """Parsed structured output. Empty dict if generation/parsing failed."""

    usage: APIUsage = field(default_factory=APIUsage)
    """Token usage for this call."""

    stop_reason: str | None = None
    """Why the model stopped generating."""

    model: str | None = None
    """The model that generated this response."""

    raw_text: str | None = None
    """Raw text output when parsing failed. None on success."""

    @property
    def success(self) -> bool:
        """True if structured data was returned."""
        return bool(self.data)


# ============================================================================
# Provider Errors
# ============================================================================

class ProviderError(Exception):
    """Base exception for provider errors."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        retryable: bool = False,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


class AuthenticationError(ProviderError):
    """Authentication or authorization failure."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status=401, **kwargs)


class RateLimitError(ProviderError):
    """Rate limit or quota exceeded."""

    def __init__(self, message: str, retry_after: float | None = None, **kwargs):
        super().__init__(message, status=429, retryable=True, **kwargs)
        self.retry_after = retry_after


class FastModeUnavailableError(ProviderError):
    """Fast mode is not enabled for this model on the organization.

    The API answers a ``speed: "fast"`` request with a 429 whose message
    is "rate limit of 0 fast mode input tokens per minute". It looks like
    a rate limit but it is a standing condition: the org has no fast-mode
    quota for the model, and no amount of waiting changes that. The
    provider drops the fast tier for the rest of its life when it sees
    this, so the request is retryable at once, at standard speed.

    ``model`` is the base model and ``tier_model_id`` the ``-fast`` id the
    caller configured.
    """

    def __init__(self, message: str, *, model: str, tier_model_id: str, **kwargs):
        kwargs.setdefault("retryable", True)
        super().__init__(message, status=429, code="fast_mode_unavailable", **kwargs)
        self.model = model
        self.tier_model_id = tier_model_id


class BillingError(ProviderError):
    """Billing or payment required."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status=402, **kwargs)


class ContextOverflowError(ProviderError):
    """Context window exceeded."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status=400, retryable=True, **kwargs)


class ImagePayloadTooLargeError(ProviderError):
    """A single image block exceeds the provider's per-image payload limit.

    Distinct from ``ContextOverflowError`` — this is *not* about message
    count or aggregate token usage. Recovery is to prune the oversized
    image specifically; running summarization will not help because the
    offending image is typically pinned in the recent-tail of the
    transcript that summarization keeps verbatim.
    """

    def __init__(self, message: str, max_bytes: int | None = None, **kwargs):
        super().__init__(message, status=400, retryable=True, **kwargs)
        self.max_bytes = max_bytes


class ImageDimensionsTooLargeError(ProviderError):
    """An image in the request has a side over the provider's pixel cap.

    The cap is 8000px, or 2000px once a request carries more than 20
    images. Recovery is to shrink the history's images to ``max_dim`` and
    resend; resending unchanged fails identically, so this isn't retryable
    on its own.
    """

    def __init__(self, message: str, max_dim: int, **kwargs):
        super().__init__(message, status=400, retryable=False, **kwargs)
        self.max_dim = max_dim


class ModelNotFoundError(ProviderError):
    """Model does not exist."""

    def __init__(self, message: str, **kwargs):
        super().__init__(message, status=404, **kwargs)


# ============================================================================
# Model Provider Protocol
# ============================================================================

@runtime_checkable
class ModelProvider(Protocol):
    """Abstract interface for LLM providers."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Provider name (e.g., 'anthropic', 'openai')."""
        ...

    @property
    @abstractmethod
    def model_id(self) -> str:
        """Model identifier (e.g., 'claude-sonnet-4-6')."""
        ...

    @property
    @abstractmethod
    def context_window(self) -> int:
        """Maximum context window size in tokens."""
        ...

    @abstractmethod
    def complete(
        self,
        messages: list[Message],
        *,
        tools: list["ToolDefinition"] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: Any = None,
        tool_choice: dict | str | None = None,
    ) -> ProviderResponse:
        """
        Send a completion request to the model.

        Args:
            messages: Conversation history
            tools: Available tool definitions
            system_prompt: System prompt to prepend
            max_tokens: Maximum tokens to generate
            thinking: Reasoning for this call (a ThinkingConfig); None keeps
                the provider's own setting
            tool_choice: "none" to turn tool use off for this call. A summary
                sends both of these, so every provider must take them.

        Returns:
            ProviderResponse with content and usage

        Raises:
            ProviderError: On API errors
        """
        ...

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
        thinking: Any = None,
    ) -> StructuredResponse:
        """Generate a structured JSON response matching the given schema."""
        ...


# ============================================================================
# Authentication Profile
# ============================================================================

@dataclass
class AuthProfile:
    """An authentication profile for a model provider."""

    id: str
    api_key: str
    source: Literal["config", "user"] = "config"
    cooldown_until: float | None = None
    last_used: float | None = None
    failure_count: int = 0

    def is_in_cooldown(self, now: float | None = None) -> bool:
        """Check if this profile is currently in cooldown."""
        if self.cooldown_until is None:
            return False
        return (now or time.time()) < self.cooldown_until

    def mark_cooldown(self, duration_seconds: float) -> None:
        """Put this profile into cooldown."""
        self.cooldown_until = time.time() + duration_seconds
        self.failure_count += 1

    def clear_cooldown(self) -> None:
        """Clear cooldown and reset failure count."""
        self.cooldown_until = None
        self.failure_count = 0

    def mark_used(self) -> None:
        """Mark this profile as successfully used."""
        self.last_used = time.time()
        self.clear_cooldown()


# ============================================================================
# Auth Profile Manager
# ============================================================================

class AuthProfileManager:
    """Manages rotation through authentication profiles."""

    def __init__(
        self,
        profiles: list[AuthProfile],
        *,
        locked_profile_id: str | None = None,
        default_cooldown_seconds: float = 60.0,
    ):
        if not profiles:
            raise ValueError("At least one authentication profile is required")

        self._profiles = list(profiles)
        self._current_index = 0
        self._locked_profile_id = locked_profile_id
        self._default_cooldown = default_cooldown_seconds

    @property
    def current(self) -> AuthProfile:
        """Get the current active profile."""
        return self._profiles[self._current_index]

    @property
    def profiles(self) -> list[AuthProfile]:
        """Get all profiles (read-only view)."""
        return list(self._profiles)

    @property
    def is_locked(self) -> bool:
        """Check if profile rotation is locked."""
        return self._locked_profile_id is not None

    def advance(self) -> bool:
        """Rotate to next non-cooldown profile."""
        if self._locked_profile_id:
            logger.debug(f"Profile locked to {self._locked_profile_id}, not rotating")
            return False

        now = time.time()
        start_index = self._current_index

        for _ in range(len(self._profiles)):
            next_index = (self._current_index + 1) % len(self._profiles)

            if next_index == start_index:
                logger.warning("All auth profiles exhausted")
                return False

            candidate = self._profiles[next_index]
            self._current_index = next_index

            if candidate.is_in_cooldown(now):
                logger.debug(f"Skipping profile {candidate.id} (in cooldown)")
                continue

            logger.info(f"Rotated to auth profile {candidate.id}")
            return True

        return False

    def mark_cooldown(
        self,
        profile_id: str,
        reason: FailoverReason,
        duration_seconds: float | None = None,
    ) -> None:
        """Mark a profile as in cooldown."""
        if reason == "timeout":
            logger.debug(f"Not marking cooldown for {profile_id} (timeout)")
            return

        duration = duration_seconds or self._default_cooldown

        for profile in self._profiles:
            if profile.id == profile_id:
                profile.mark_cooldown(duration)
                logger.info(
                    f"Profile {profile_id} in cooldown for {duration}s "
                    f"(reason: {reason}, failures: {profile.failure_count})"
                )
                break

    def mark_success(self, profile_id: str) -> None:
        """Mark a profile as successfully used."""
        for profile in self._profiles:
            if profile.id == profile_id:
                profile.mark_used()
                logger.debug(f"Profile {profile_id} marked successful")
                break

    def get_profile(self, profile_id: str) -> AuthProfile | None:
        """Get a profile by ID."""
        for profile in self._profiles:
            if profile.id == profile_id:
                return profile
        return None

    def available_count(self) -> int:
        """Count profiles not in cooldown."""
        now = time.time()
        return sum(1 for p in self._profiles if not p.is_in_cooldown(now))


# ============================================================================
# Model Fallback Chain
# ============================================================================

class ModelFallbackChain:
    """Manages fallback between model providers."""

    def __init__(
        self,
        providers: list[ModelProvider],
        *,
        default_cooldown_seconds: float = 60.0,
        probe_interval_seconds: float = 30.0,
    ):
        if not providers:
            raise ValueError("At least one provider is required")

        self._providers = list(providers)
        self._current_index = 0
        self._default_cooldown = default_cooldown_seconds
        self._probe_interval = probe_interval_seconds
        self._cooldowns: dict[str, float] = {}
        self._last_probe: dict[str, float] = {}

    @property
    def current(self) -> ModelProvider:
        """Get the current active provider."""
        return self._providers[self._current_index]

    @property
    def primary(self) -> ModelProvider:
        """Get the primary (first) provider."""
        return self._providers[0]

    @property
    def is_on_fallback(self) -> bool:
        """Check if currently using a fallback provider."""
        return self._current_index > 0

    def advance(self) -> bool:
        """Move to next provider in the chain."""
        now = time.time()

        for _ in range(len(self._providers) - 1):
            next_index = self._current_index + 1
            if next_index >= len(self._providers):
                logger.warning("All fallback providers exhausted")
                return False

            provider = self._providers[next_index]
            cooldown_until = self._cooldowns.get(provider.name, 0)

            if now < cooldown_until:
                logger.debug(f"Skipping provider {provider.name} (in cooldown)")
                self._current_index = next_index
                continue

            self._current_index = next_index
            logger.info(f"Fell back to provider {provider.name}/{provider.model_id}")
            return True

        return False

    def mark_cooldown(
        self,
        provider_name: str,
        duration_seconds: float | None = None,
    ) -> None:
        """Put a provider into cooldown."""
        duration = duration_seconds or self._default_cooldown
        self._cooldowns[provider_name] = time.time() + duration
        logger.info(f"Provider {provider_name} in cooldown for {duration}s")

    def should_probe_primary(self) -> bool:
        """Check if we should probe the primary provider."""
        if not self.is_on_fallback:
            return False

        primary_name = self.primary.name
        last_probe = self._last_probe.get(primary_name, 0)
        now = time.time()

        if now - last_probe >= self._probe_interval:
            self._last_probe[primary_name] = now
            return True

        return False

    def reset_to_primary(self) -> None:
        """Reset to primary provider (after successful probe)."""
        if self._current_index != 0:
            logger.info(f"Resetting to primary provider {self.primary.name}")
            self._current_index = 0
            self._cooldowns.pop(self.primary.name, None)

    def clear_cooldowns(self) -> None:
        """Clear all cooldowns."""
        self._cooldowns.clear()
        self._current_index = 0


# ============================================================================
# Model Registry & Provider Factory
# ============================================================================

# NOTE: see docs/ADDING-A-MODEL.md — 14 codepoints to keep in sync when
# adding a model. This registry is the engine-side authority for
# provider routing + context window + thinking flag.
MODEL_REGISTRY: dict[str, dict[str, object]] = {
    # Anthropic models
    "claude-fable-5-2": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-fable-5-2-fast": {
        "provider": "anthropic", "context_window": 1_000_000, "thinking": True,
    },
    "claude-fable-5-1": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-fable-5": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-5-6": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-5-5": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-5-5-fast": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-4-8": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-4-7": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-sonnet-5-6": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-sonnet-5-5": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-sonnet-5": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-sonnet-4-6": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-opus-4-6": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-haiku-5-5": {"provider": "anthropic", "context_window": 1_000_000, "thinking": True},
    "claude-haiku-4-5": {"provider": "anthropic", "context_window": 200_000, "thinking": True},
    "claude-opus-4-5": {"provider": "anthropic", "context_window": 200_000, "thinking": True},
    # OpenAI models (Responses API)
    "gpt-6.3-astra": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.2-astra": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.2-sol": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.2-astra-ultrafast": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.2-sol-ultrafast": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.1-terra": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6-astra": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6-astra-ultrafast": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.1-sol": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6.1-sol-ultrafast": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-6-luna": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.6-sol": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.6-terra": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.6-luna": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.5": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.4": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.4-pro": {"provider": "openai", "context_window": 1_050_000, "thinking": True},
    "gpt-5.4-mini": {"provider": "openai", "context_window": 400_000, "thinking": True},
    # Cerebras: no model at present. zai-glm-4.7 was archived by Cerebras
    # (404 "model_archived", probed 2026-10-28); the provider class stays.
    # Fireworks models
    # DeepSeek V4.1 Flash — the replacement Fireworks names for the retired
    # deepseek-v4-pro line. 552B MoE, native image input, 1M ctx.
    "deepseek-v4p1-flash": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("none", "low", "medium", "high", "max"),
        "reasoning_default": "high",
    },
    "glm-5.3-fireworks": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "required",
        "reasoning_levels": ("low", "high", "max"),
        "reasoning_default": "high",
    },
    "glm-5.3-flash-fireworks": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "required",
        "reasoning_levels": ("low", "high", "max"),
        "reasoning_default": "high",
    },
    "minimax-m3": {
        "provider": "fireworks",
        "context_window": 524_288,
        "thinking": True,
        "reasoning_mode": "required",
        "reasoning_levels": ("low", "medium", "high"),
        "reasoning_default": "medium",
    },
    "minimax-m3.1-flash": {
        "provider": "fireworks",
        "context_window": 1_040_000,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("none", "low", "medium", "high", "max"),
        "reasoning_default": "medium",
    },
    "kimi-k3.1-pro": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("none", "low", "medium", "high", "max"),
        "reasoning_default": "high",
    },
    "kimi-k3": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("none", "low", "medium", "high", "max"),
        "reasoning_default": "high",
    },
    "kimi-k3-fast": {
        "provider": "fireworks",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("none", "low", "medium", "high", "max"),
        "reasoning_default": "high",
    },
    # Z.ai first-party (ZAI_API_KEY). Reasoning is mandatory across the
    # GLM 5.3 family: ladder is low/high/max, no off. The same two models
    # are also reachable via Fireworks below — separate key + quota pool.
    "glm-5.3": {
        "provider": "zai",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "required",
        "reasoning_levels": ("low", "high", "max"),
        "reasoning_default": "high",
    },
    "glm-5.3-flash": {
        "provider": "zai",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "required",
        "reasoning_levels": ("low", "high", "max"),
        "reasoning_default": "high",
    },
    # Google Gemini (GEMINI_API_KEY)
    # Gemini 4 Neon (2026-11-18): low/medium/high/xhigh, default high.
    # Probed 2026-11-30: MINIMAL 400s, XHIGH answers, and neither
    # thinkingBudget 0 nor any level turns its thinking off.
    "gemini-4-neon": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("low", "medium", "high", "xhigh"),
        "reasoning_default": "high",
    },
    "gemini-4-argon": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        # low/medium/high, default medium; MINIMAL 400s (probed 2026-10-28).
        "reasoning_levels": ("low", "medium", "high"),
        "reasoning_default": "medium",
    },
    # Gemini 4 Carbon: announced 2026-10-28 and gated until the API served
    # it (GA 2026-11-10). Argon's ladder: MINIMAL and XHIGH 400 (probed
    # 2026-11-17).
    "gemini-4-carbon": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("low", "medium", "high"),
        "reasoning_default": "medium",
    },
    # Hydrogen (2026-11-12) is the only Gemini with an "xhigh" rung (probed
    # 2026-11-17: Argon and Carbon answer 400 to XHIGH, all three to MINIMAL).
    # Its API default is "high".
    "gemini-4-hydrogen": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("low", "medium", "high", "xhigh"),
        "reasoning_default": "high",
    },
    # 3.1 Pro has no MINIMAL rung (400, probed 2026-11-30, and the thinking
    # docs list low/medium/high). The picker offered "minimal" anyway, and
    # the provider quietly sent LOW for it.
    "gemini-3.1-pro-preview": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("low", "medium", "high"),
        "reasoning_default": "high",
    },
    "gemini-3.8-flash": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        # Same ladder as 3.7-flash: no "minimal" rung (400s on MINIMAL).
        "reasoning_levels": ("low", "medium", "high"),
        "reasoning_default": "medium",
    },
    "gemini-3.6-flash": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("minimal", "low", "medium", "high"),
        "reasoning_default": "medium",
    },
    "gemini-3.5-flash-lite": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("minimal", "low", "medium", "high"),
        "reasoning_default": "low",
    },
    "gemini-3.1-flash-lite": {
        "provider": "google",
        "context_window": 1_048_576,
        "thinking": True,
        "reasoning_mode": "effort",
        "reasoning_levels": ("minimal", "low", "medium", "high"),
        "reasoning_default": "low",
    },
}

MODEL_SPEED_TIERS = {
    "fast": "claude-haiku-5-5",
    "medium": "claude-sonnet-5-5",
    # 5.5, not 5.6: this tier is what a caller gets when it asks for
    # "the capable Claude" without naming one, and Opus 5.6 declines
    # research the 5.5 models answer (see FALLBACK_CHAINS below).
    "slow": "claude-opus-5-5",
    "openai": "gpt-6.3-astra",   # OpenAI flagship (GPT-6.3 Astra, 2026-12-11)
    # gpt-5.3-codex was deprecated 2026-10-01 (shutdown 2027-04-01); OpenAI
    # points Codex users at the Sol line.
    "codex": "gpt-6.2-sol",
    # No "cerebras" tier: zai-glm-4.7 was archived by Cerebras (2026-10-28).
    # Retargeted 2026-09-29: kimi-k2.6, glm-5.1, deepseek-v4-pro and
    # minimax-m2.7 were all removed from Fireworks serverless and 404.
    "kimi": "kimi-k3",
    "glm5": "glm-5.3-fireworks",
    "deepseek": "deepseek-v4p1-flash",
    "minimax": "minimax-m3",
}

ALL_MODEL_CHOICES = list(MODEL_REGISTRY.keys())


# Approximate USD per 1M tokens. Tuple = (input, output, cache_read, cache_write).
# `cache_write` defaults to 1.25× input when omitted (Anthropic-style markup).
# Numbers are best-effort; missing entries make compute_cost() return None
# rather than mislead the diagnostics panel with a wrong figure.
# See docs/ADDING-A-MODEL.md for the full per-model checklist.
MODEL_PRICING_PER_M: dict[str, tuple[float, float, float] | tuple[float, float, float, float]] = {
    # Anthropic — 4.6/4.7/4.8 Opus are $5/$25 per Anthropic's models overview
    # (the migration guide for 4.7 says "at the same $5/$25 per MTok pricing"
    # as 4.6; 4.5 keeps the legacy $15/$75 tier). Cache_read = 10% of input.
    # Fable 5 is a premium $10/$50 tier (cache_read $1, cache_write $12.50).
    # Fable 5.2 (2026-11-09) cuts it to $8/$40, cache reads $0.20 (still
    # 0.025x input), 5m cache writes $10.
    "claude-fable-5-2": (8.0, 40.0, 0.20, 10.0),
    # Fast mode doubles every rate, the long-context ones included.
    "claude-fable-5-2-fast": (16.0, 80.0, 0.40, 20.0),
    # Fable 5.1 is the same $10/$50 tier as Fable 5, but cache reads bill at
    # 0.025x input ($0.25/MTok) instead of the usual 0.1x — the only models
    # with that multiplier. Cache write is unchanged at 1.25x ($12.50).
    "claude-fable-5-1": (10.0, 50.0, 0.25, 12.5),
    "claude-fable-5": (10.0, 50.0, 1.0, 12.5),
    # Opus 5.6 (2026-12-21) keeps Opus 5.5's card. Sonnet 5.6, the same day:
    # $2/$10, cache reads 0.05x input ($0.10), 5m cache writes $2.50.
    "claude-opus-5-6": (4.0, 20.0, 0.20, 5.0),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10, 2.5),
    # Opus 5.5 undercuts Opus 5's $5/$25 at $4/$20, and its cache reads are
    # 0.05x input ($0.20) rather than the usual 0.1x — the Fable-5.1-style
    # discount, one tier down. 5m cache write is $5 (1h writes are $8; this
    # tuple only models the 5m TTL the provider actually requests).
    "claude-opus-5-5": (4.0, 20.0, 0.20, 5.0),
    # Fast mode is a flat 2x multiplier on standard rates ($8/$40), and the
    # caching multipliers stack on top of it, so cache_read stays 0.05x input
    # and cache_write stays 1.25x input.
    "claude-opus-5-5-fast": (8.0, 40.0, 0.40, 10.0),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-opus-4-5": (15.0, 75.0, 1.50),
    # Sonnet 5.5 has Sonnet 5's $2/$10 but reads the cache at 0.05x input
    # ($0.10), not 0.1x; this row said $0.20 until 2026-12-27. 5m cache
    # write $2.50, 1h write $4.
    "claude-sonnet-5-5": (2.0, 10.0, 0.10, 2.5),
    # CORRECTION (2026-09-29): this row said (3.0, 15.0, 0.30), which is
    # Sonnet 4.6's tier, not Sonnet 5's. Sonnet 5 has always been $2/$10
    # with $0.20 cache reads, so the cost meter over-reported every Sonnet 5
    # session by 50%.
    "claude-sonnet-5": (2.0, 10.0, 0.20, 2.5),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    # Haiku 5.5 (2026-10-07): $0.10/$0.50 for a prompt of 100k tokens or
    # fewer, $0.50/$2.50 above (MODEL_LONG_PROMPT_PRICING_PER_M). Cache
    # reads 0.1x input, 5m writes 1.25x.
    "claude-haiku-5-5": (0.10, 0.50, 0.01, 0.125),
    # Was (0.80, 4.0, 0.08): Haiku 3.5's card. Haiku 4.5 is $1/$5.
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
    # OpenAI Responses API. GPT-5.6 (Sol/Terra/Luna): cache_read is 10% of
    # input; cache_write defaults to 1.25× input (OpenAI's stated markup).
    # The 5.4, 5.5, 5.6 Terra and 5.6 Luna rows were corrected against the
    # pricing page on 2026-12-27; 5.5 output is $30, the same as 5.6 Sol's,
    # not $15, and 5.4 Pro has no cached rate. All of these but 5.4 Mini
    # also bill 2x input and 1.5x output above 272K, from
    # MODEL_LONG_PROMPT_PRICING_PER_M (same page, same day), which is also
    # what moves their runtime compaction point to the step.
    # GPT-6 Astra publishes cached input ($1) and cache writes ($12.50)
    # explicitly rather than leaving them to the 0.1x / 1.25x defaults.
    # GPT-6.2 Astra (2026-11-17) is 20% cheaper with cached input at 0.05x;
    # 6.2 Sol keeps 6.1 Sol's card. Prompts over 272K input tokens bill 2x
    # input and cache rates and 1.5x output on all four, priced from
    # MODEL_LONG_PROMPT_PRICING_PER_M (developers.openai.com pricing,
    # 2026-11-17; the cache-write column is the 30m write).
    # GPT-6.3 Astra (2026-12-11) keeps 6.2 Astra's two cards.
    "gpt-6.3-astra": (8.0, 40.0, 0.40, 10.0),
    "gpt-6.2-astra": (8.0, 40.0, 0.40, 10.0),
    "gpt-6.2-sol": (2.0, 10.0, 0.10, 2.5),
    "gpt-6-astra": (10.0, 50.0, 1.0, 12.5),
    "gpt-6.1-sol": (2.0, 10.0, 0.10, 2.5),
    # GPT-6.1 Terra (2026-10-26) and GPT-6 Luna have the same >272K card.
    # The `-ultrafast` ids are priced from SPEED_TIER_PRICE_FACTORS.
    "gpt-6.1-terra": (1.0, 5.0, 0.05, 1.25),
    "gpt-6-luna": (0.10, 0.50, 0.01, 0.125),
    "gpt-5.6-sol": (5.0, 30.0, 0.50),
    "gpt-5.6-terra": (2.0, 12.0, 0.20),
    "gpt-5.6-luna": (0.20, 1.20, 0.02),
    "gpt-5.5": (5.0, 30.0, 0.50),
    "gpt-5.4": (2.5, 15.0, 0.25),
    "gpt-5.4-pro": (30.0, 180.0, 30.0),
    "gpt-5.4-mini": (0.75, 4.50, 0.075),
    # Fireworks
    "deepseek-v4p1-flash": (0.30, 1.20, 0.006),
    # Kimi K3.1 Pro (2026-11-04) is cheaper than K3 (fireworks.ai blog).
    "kimi-k3.1-pro": (2.00, 10.00, 0.20),
    "kimi-k3": (3.00, 15.00, 0.30),
    "kimi-k3-fast": (4.50, 22.50, 0.45),
    "minimax-m3": (0.30, 1.20, 0.06),
    # MiniMax M3.1 Flash: fireworks.ai/models/fireworks/minimax-m3p1-flash
    # (2026-11-18); not yet in the docs' pricing table.
    "minimax-m3.1-flash": (0.15, 0.60, 0.015),
    # Z.ai first-party (same sticker as Fireworks' GLM 5.2).
    # glm-5.3-flash: STANDARD rates. Z.ai ran a launch promo at half
    # these ($0.075/$0.25) that expires 2026-09-09 — too short-lived to
    # encode, and under-reporting spend after it lapses is the worse bug.
    "glm-5.3": (1.40, 4.40, 0.26),
    "glm-5.3-flash": (0.15, 0.50, 0.015),
    # Same two models via Fireworks (cache-read rates differ from Z.ai's)
    "glm-5.3-fireworks": (1.40, 4.40, 0.26),
    "glm-5.3-flash-fireworks": (0.15, 0.50, 0.03),
    # Google Gemini (USD per 1M tokens — input/output/cache_read).
    # Cache write defaults to 1.25× input.
    # Gemini 4 Argon and Carbon: introductory pricing through Nov 30, 2026;
    # both double on Dec 1, 2026 (MODEL_PRICE_CHANGES). Hydrogen has no
    # intro price. Caching is implicit only; thinking tokens bill at the
    # output rate. No prompt-length tiers (aistudio pricing page, 2026-11-17).
    # Neon (2026-11-18): $3/$15, $0.15 cached, flat, no intro price.
    "gemini-4-neon": (3.0, 15.0, 0.15),
    "gemini-4-argon": (2.0, 10.0, 0.10),
    "gemini-4-carbon": (2.0, 10.0, 0.10),
    "gemini-4-hydrogen": (1.50, 7.50, 0.075),
    # 3.1 Pro: the ≤200k-prompt tier; above 200k is in
    # MODEL_LONG_PROMPT_PRICING_PER_M.
    # Was (1.25, 10.0, 0.31) here; the pricing page lists $2/$12 (2026-10-28).
    "gemini-3.1-pro-preview": (2.0, 12.0, 0.20),
    # 3.8/3.6 Flash: introductory pricing through Dec 31, 2026; doubles on
    # Jan 1, 2027 (MODEL_PRICE_CHANGES).
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    # 3.1 Flash-Lite: $0.25 in (text/image/video; audio $0.50), $1.50 out,
    # $0.025 cached (pricing page, 2026-11-30). Was $0.10/$0.40 here.
    "gemini-3.1-flash-lite": (0.25, 1.50, 0.025),
}


_Rates = tuple[float, float, float] | tuple[float, float, float, float]

# Rate cards that replace a model's MODEL_PRICING_PER_M row from a date on,
# so the meter stays right after an introductory price ends without anyone
# editing the table that day. Each entry is ((first_day_utc, rates), ...),
# oldest first. A call is priced on the day it is made.
MODEL_PRICE_CHANGES: dict[str, tuple[tuple[date, _Rates], ...]] = {
    "gemini-4-argon": ((date(2026, 12, 1), (4.0, 20.0, 0.20)),),
    "gemini-4-carbon": ((date(2026, 12, 1), (4.0, 20.0, 0.20)),),
    "gemini-3.8-flash": ((date(2027, 1, 1), (1.50, 7.50, 0.15)),),
    "gemini-3.6-flash": ((date(2027, 1, 1), (1.50, 7.50, 0.15)),),
}

# Speed tiers billed at a multiple of every rate of their base model,
# the long-prompt card included: tier id → ((first_day_utc, factor), ...),
# oldest first. OpenAI's ultrafast tier (pricing page, 2026-11-18): 6x on
# GPT-6 Astra and 6.1 Sol; 3x on the 6.2 pair through Feb 28, 2027, then 6x.
SPEED_TIER_PRICE_FACTORS: dict[str, tuple[tuple[date, float], ...]] = {
    "gpt-6-astra-ultrafast": ((date(2026, 10, 1), 6.0),),
    "gpt-6.1-sol-ultrafast": ((date(2026, 10, 1), 6.0),),
    "gpt-6.2-astra-ultrafast": ((date(2026, 11, 17), 3.0), (date(2027, 3, 1), 6.0)),
    "gpt-6.2-sol-ultrafast": ((date(2026, 11, 17), 3.0), (date(2027, 3, 1), 6.0)),
}

# A model must not be in both tables below: the long-prompt card replaces
# the whole row, so it would hide a dated change. The consistency test
# checks this.

# Models that bill a whole call at a second rate card once its prompt
# (input + cache read + cache write tokens) is larger than a threshold:
# model → (threshold_tokens, long_prompt_rates). Applied only when
# compute_cost is told the counts are ONE call (`single_call=True`); a sum
# over a run would cross the threshold long before any single prompt does.
MODEL_LONG_PROMPT_PRICING_PER_M: dict[str, tuple[int, _Rates]] = {
    "claude-haiku-5-5": (100_000, (0.50, 2.50, 0.05, 0.625)),
    "gpt-6.3-astra": (272_000, (16.0, 60.0, 0.80, 20.0)),
    "gpt-6.2-astra": (272_000, (16.0, 60.0, 0.80, 20.0)),
    "gpt-6.2-sol": (272_000, (4.0, 15.0, 0.20, 5.0)),
    "gpt-6-astra": (272_000, (20.0, 75.0, 2.0, 25.0)),
    "gpt-6.1-sol": (272_000, (4.0, 15.0, 0.20, 5.0)),
    "gpt-6.1-terra": (272_000, (2.0, 7.5, 0.10, 2.5)),
    # Luna's long card shows only under the pricing page's "Long" toggle.
    "gpt-6-luna": (272_000, (0.20, 0.75, 0.02, 0.25)),
    # The GPT-5.x line bills the same way (developers.openai.com pricing,
    # 2026-12-27): 2x input and cache rates, 1.5x output. Their base rows
    # are 3-tuples, so the cache write stays the 1.25x default here too,
    # which is exactly the 30m write the page lists ($12.50 on 5.6 Sol).
    # 5.4 Pro publishes no cached rate, so cache reads bill as input, as in
    # its base row. GPT-5.4 Mini has no long card at all and gets no entry.
    "gpt-5.6-sol": (272_000, (10.0, 45.0, 1.00)),
    "gpt-5.6-terra": (272_000, (4.0, 18.0, 0.40)),
    "gpt-5.6-luna": (272_000, (0.40, 1.80, 0.04)),
    "gpt-5.5": (272_000, (10.0, 45.0, 1.00)),
    "gpt-5.4": (272_000, (5.0, 22.50, 0.50)),
    "gpt-5.4-pro": (272_000, (60.0, 270.0, 60.0)),
    "gemini-3.1-pro-preview": (200_000, (4.0, 18.0, 0.40)),
}


def whole_reply_timeout_s(floor: float, max_tokens: int | None) -> float:
    """How long to wait for a reply that is not streamed. The host sends
    nothing before the last token, so the client's fixed timeout is a limit on
    the length of the reply. Fireworks took 55 to 102 s for 13,000 to 28,000
    tokens (2026-12-29), close to its 120 s limit. 40 tokens a second allows
    for a busy host."""
    return max(floor, min(SUMMARY_CALL_TIMEOUT_MAX_S, (max_tokens or 0) / 40))


def chat_completions_usage(raw: Any) -> APIUsage:
    """The usage of a chat-completions reply. ``prompt_tokens`` includes the
    tokens read from the cache; APIUsage counts those apart from the input."""
    if raw is None:
        return APIUsage()
    prompt = getattr(raw, "prompt_tokens", 0) or 0
    read = getattr(getattr(raw, "prompt_tokens_details", None), "cached_tokens", 0) or 0
    read = min(read, prompt) if isinstance(read, int) else 0
    details = getattr(raw, "completion_tokens_details", None)
    return APIUsage(
        input_tokens=prompt - read,
        output_tokens=getattr(raw, "completion_tokens", 0) or 0,
        cache_read_tokens=read,
        reasoning_tokens=getattr(details, "reasoning_tokens", 0) or 0,
    )


def long_prompt_threshold(model_id: str) -> int | None:
    """The prompt size past which ``model_id`` bills a call at its long-prompt
    card (MODEL_LONG_PROMPT_PRICING_PER_M), or None when it has none. A speed
    tier has its base model's step: compute_cost prices it as the base model
    times a factor."""
    entry = MODEL_LONG_PROMPT_PRICING_PER_M.get(model_id)
    if entry is None and model_id:
        entry = MODEL_LONG_PROMPT_PRICING_PER_M.get(standard_tier_model_id(model_id))
    return entry[0] if entry is not None else None


@dataclass(frozen=True)
class PriceStepPressure:
    """A prompt measured against its model's long-prompt price step, for a
    model whose runtime compaction point at the step (PRICE_STEP_COMPACTION_
    FRACTION of it) comes before the window's (CONTEXT_COMPACTION_THRESHOLD of
    the usable window). The pressure notes then count toward the step: GPT-6.2
    compacts at about 245k of a 1.05M window, so notes read against the window
    said "27% · no action needed" right before every call cost twice as much.

    ``ratio`` puts the prompt on the window bands' scale: the compaction point
    at the step reads as CONTEXT_COMPACTION_THRESHOLD, so the notes escalate
    toward it as they do toward the window's."""

    used: int
    step: int
    compact_at: int
    factor: float | None
    ratio: float
    fell_short: bool = False
    """A compaction at the step this run left the prompt above ``compact_at``
    (the runner's RunnerContext.price_step_off), and the window's limit is not
    reached either: the runtime compacts for the step again only next turn."""

    def fell_short_advice(self) -> str:
        """What to do while ``fell_short``: the runtime will not compact first."""
        return (
            "finish this turn, or condense its tool results with "
            "summarize_context(scope='tool_results_only'): compaction this turn could "
            f"not bring the prompt under {self.compact_at:,} tokens, so the runtime "
            "compacts for the price step again only at the next turn"
        )

    def describe(self) -> str:
        """How far the prompt is from the step and what crossing it costs."""
        cost = f"about {self.factor:g}x" if self.factor else "more"
        if self.used < self.step:
            return (
                f"{self.step - self.used:,} tokens short of the {self.step:,}-token "
                f"price step, past which every call costs {cost}"
            )
        return f"past the {self.step:,}-token price step, so every call costs {cost}"


def price_step_pressure(model_id: str, used: int, effective_window: int) -> PriceStepPressure | None:
    """``used`` prompt tokens against ``model_id``'s long-prompt price step,
    or None when the model has no step or the window's compaction point
    comes first (see PriceStepPressure)."""
    step = long_prompt_threshold(model_id)
    if not step or effective_window <= 0:
        return None
    compact_at = int(step * PRICE_STEP_COMPACTION_FRACTION)
    if compact_at >= effective_window * CONTEXT_COMPACTION_THRESHOLD:
        return None
    base_id = model_id if model_id in MODEL_LONG_PROMPT_PRICING_PER_M else standard_tier_model_id(model_id)
    base = MODEL_PRICING_PER_M.get(base_id)
    long_rates = MODEL_LONG_PROMPT_PRICING_PER_M[base_id][1]
    factor = round(long_rates[0] / base[0], 1) if base and base[0] else None
    return PriceStepPressure(
        used=used,
        step=step,
        compact_at=compact_at,
        factor=factor,
        ratio=used / compact_at * CONTEXT_COMPACTION_THRESHOLD,
    )


def standard_tier_model_id(model_id: str) -> str:
    """The same model at its standard speed and price.

    ``gpt-6-astra-ultrafast`` gives ``gpt-6-astra`` and ``claude-opus-5-5-fast``
    gives ``claude-opus-5-5``. Any other id comes back unchanged. Sub-agents run
    at the standard tier: a premium speed tier is the operator's choice for the
    conversation they are waiting on, and costs 2-6x on every token.
    """
    # Imported here: both provider modules import this one.
    from engine.anthropic_provider import FAST_MODE_MODELS  # noqa: PLC0415
    from engine.openai_provider import ULTRAFAST_MODELS, ULTRAFAST_SUFFIX  # noqa: PLC0415

    for suffix, tiered in ((ULTRAFAST_SUFFIX, ULTRAFAST_MODELS), ("-fast", FAST_MODE_MODELS)):
        if model_id.endswith(suffix) and model_id[: -len(suffix)] in tiered:
            return model_id[: -len(suffix)]
    return model_id


def compute_cost(
    model: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    single_call: bool = False,
    on: date | None = None,
) -> float | None:
    """Estimate USD cost for API usage. Returns None if model is unpriced.

    ``single_call`` says the counts come from one model call, which lets a
    model's long-prompt rate card apply (MODEL_LONG_PROMPT_PRICING_PER_M).
    Totals over a run leave it False and are priced at the base card.
    ``on`` is the day to price for (default: today, UTC).
    """
    day = on or datetime.now(timezone.utc).date()
    factors = SPEED_TIER_PRICE_FACTORS.get(model)
    if factors:
        factor = factors[0][1]
        for first_day, changed_factor in factors:
            if day >= first_day:
                factor = changed_factor
        base = compute_cost(
            standard_tier_model_id(model),
            input_tokens=input_tokens, output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens, cache_write_tokens=cache_write_tokens,
            single_call=single_call, on=day,
        )
        return None if base is None else base * factor
    rates: _Rates | None = MODEL_PRICING_PER_M.get(model)
    if rates is None:
        return None
    for first_day, changed in MODEL_PRICE_CHANGES.get(model, ()):
        if day >= first_day:
            rates = changed
    long_prompt = MODEL_LONG_PROMPT_PRICING_PER_M.get(model)
    if single_call and long_prompt is not None:
        threshold, long_rates = long_prompt
        if input_tokens + cache_read_tokens + cache_write_tokens > threshold:
            rates = long_rates
    in_rate, out_rate, cache_read_rate = rates[0], rates[1], rates[2]
    cache_write_rate = rates[3] if len(rates) >= 4 else in_rate * 1.25
    return (
        input_tokens * in_rate
        + output_tokens * out_rate
        + cache_read_tokens * cache_read_rate
        + cache_write_tokens * cache_write_rate
    ) / 1_000_000

# See docs/ADDING-A-MODEL.md — fallback chain for graceful degradation
# when a primary model 503s or hits its rate limit.
FALLBACK_CHAINS: dict[str, list[str]] = {
    # ── Anthropic ──
    # Every Anthropic chain used to bottom out in kimi-k2.6 / deepseek-v4-pro.
    # Both were removed from Fireworks serverless and now 404, so the whole
    # table was retargeted 2026-09-29 onto models verified live against the
    # Fireworks API that day: glm-5.3-fireworks, kimi-k3(-fast), minimax-m3,
    # glm-5.3-flash-fireworks, deepseek-v4p1-flash.
    # No chain hands a turn to Opus 5.6 or Sonnet 5.6 unless the operator
    # picked that model: the 5.6 pair declines work the 5.5 pair answers,
    # and a provider outage is no reason to swap in a model that refuses
    # the task. Probed 2026-12-27, three calls each at effort low: Opus 5.6
    # declined every pretraining-research prompt (`frontier_llm`) and every
    # prime-gap one (`cryptanalysis`) that Opus 5.5 answered; Sonnet 5.6
    # declined an undergraduate CRISPR question and the same math research
    # that Sonnet 5.5 answered. Both directions of the swap stay available
    # by hand in the model picker.
    "claude-fable-5-2": ["claude-fable-5-1", "claude-opus-5-5", "kimi-k3.1-pro"],
    "claude-fable-5-1": ["claude-fable-5", "claude-opus-5-5", "kimi-k3"],
    "claude-fable-5": ["claude-opus-5-5", "claude-opus-4-8", "kimi-k3"],
    "claude-opus-5-6": ["claude-opus-5-5", "claude-opus-4-8", "kimi-k3.1-pro"],
    "claude-opus-5-5": ["claude-opus-4-8", "claude-opus-4-7", "kimi-k3"],
    "claude-fable-5-2-fast": ["claude-fable-5-2", "claude-opus-5-5"],
    "claude-opus-5-5-fast": ["claude-opus-5-5", "claude-opus-4-8"],
    "claude-opus-4-8": ["claude-opus-5-5", "claude-opus-4-7", "kimi-k3"],
    "claude-opus-4-7": ["claude-opus-5-5", "claude-opus-4-8", "kimi-k3"],
    "claude-opus-4-6": ["claude-opus-5-5", "kimi-k3", "glm-5.3-fireworks"],
    # Sonnet tier degrades within Anthropic first, then off-provider.
    "claude-sonnet-5-6": ["claude-sonnet-5-5", "claude-opus-5-5", "glm-5.3-fireworks"],
    "claude-sonnet-5-5": ["claude-sonnet-5", "glm-5.3-fireworks", "kimi-k3"],
    "claude-sonnet-5": ["claude-sonnet-5-5", "glm-5.3-fireworks", "kimi-k3"],
    "claude-sonnet-4-6": ["claude-sonnet-5-5", "glm-5.3-fireworks", "kimi-k3"],
    # Not Haiku 4.5: a 200k window under Haiku 5.5's 1M, at 10x the price.
    "claude-haiku-5-5": ["glm-5.3-flash-fireworks", "gemini-4-hydrogen"],
    "claude-haiku-4-5": ["claude-haiku-5-5", "glm-5.3-flash-fireworks", "kimi-k3"],
    "claude-opus-4-5": ["claude-opus-5-5", "claude-opus-4-8"],
    # ── OpenAI ──
    "gpt-6.3-astra": ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol"],
    "gpt-6.2-astra": ["gpt-6.3-astra", "gpt-6-astra", "gpt-6.2-sol"],
    "gpt-6.2-sol": ["gpt-6.1-sol", "gpt-6.2-astra", "gpt-6-luna"],
    "gpt-6-astra": ["gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-luna"],
    "gpt-6-astra-ultrafast": ["gpt-6-astra", "gpt-6.1-sol"],
    "gpt-6.2-astra-ultrafast": ["gpt-6.2-astra", "gpt-6.2-sol"],
    "gpt-6.2-sol-ultrafast": ["gpt-6.2-sol", "gpt-6.2-astra"],
    "gpt-6.1-terra": ["gpt-6.2-sol", "gpt-6-luna"],
    "gpt-6.1-sol": ["gpt-6.2-sol", "gpt-6-astra", "gpt-6-luna"],
    "gpt-6.1-sol-ultrafast": ["gpt-6.1-sol", "gpt-6-astra"],
    "gpt-6-luna": ["gpt-6.1-sol", "gpt-5.6-luna"],
    "gpt-5.6-sol": ["gpt-6.1-sol", "gpt-5.6-terra", "gpt-5.6-luna"],
    "gpt-5.6-terra": ["gpt-6.1-terra", "gpt-6.1-sol", "gpt-5.6-luna"],
    "gpt-5.6-luna": ["gpt-6-luna", "gpt-5.6-terra"],
    "gpt-5.5": ["gpt-6.1-sol", "gpt-5.4", "gpt-5.4-mini"],
    "gpt-5.4": ["gpt-6.1-sol", "gpt-5.4-mini"],
    "gpt-5.4-pro": ["gpt-6.1-sol", "gpt-5.4", "gpt-5.4-mini"],
    "gpt-5.4-mini": ["gpt-6-luna", "gpt-5.6-luna"],
    # ── Fireworks (live) ──
    "deepseek-v4p1-flash": ["glm-5.3-fireworks", "kimi-k3"],
    "glm-5.3-fireworks": ["glm-5.3", "kimi-k3", "minimax-m3"],
    "glm-5.3-flash-fireworks": ["glm-5.3-flash", "glm-5.3-fireworks", "kimi-k3"],
    "kimi-k3.1-pro": ["kimi-k3", "glm-5.3-fireworks", "deepseek-v4p1-flash"],
    "kimi-k3": ["kimi-k3.1-pro", "kimi-k3-fast", "glm-5.3-fireworks"],
    "kimi-k3-fast": ["kimi-k3", "glm-5.3-fireworks", "deepseek-v4p1-flash"],
    "minimax-m3": ["kimi-k3", "glm-5.3-fireworks"],
    "minimax-m3.1-flash": ["glm-5.3-flash-fireworks", "deepseek-v4p1-flash"],
    # ── Z.ai first-party ──
    # Cross-provider first (same weights, separate key and quota pool).
    "glm-5.3": ["glm-5.3-fireworks", "kimi-k3", "minimax-m3"],
    "glm-5.3-flash": ["glm-5.3-flash-fireworks", "glm-5.3", "kimi-k3"],
    # ── Google Gemini ──
    # Retired Gemini ids (3.7/3.5 Flash routed to 3.8/3.6, 3.1 Flash 404,
    # the access-limited 2.5 models) live in RETIRED_MODEL_REPLACEMENTS
    # below, not here.
    # Neon scores level with Carbon and above Argon for less, so it is the
    # first stand-in for both; Argon now costs Carbon's price.
    "gemini-4-neon": ["gemini-4-carbon", "gemini-4-hydrogen"],
    "gemini-4-carbon": ["gemini-4-neon", "gemini-4-hydrogen"],
    "gemini-4-hydrogen": ["gemini-4-neon", "gemini-3.8-flash"],
    "gemini-4-argon": ["gemini-4-hydrogen", "gemini-4-neon"],
    "gemini-3.1-pro-preview": ["gemini-4-neon", "gemini-4-hydrogen"],
    "gemini-3.8-flash": ["gemini-3.6-flash", "gemini-3.5-flash-lite"],
    "gemini-3.6-flash": ["gemini-3.8-flash", "gemini-3.5-flash-lite"],
    "gemini-3.5-flash-lite": ["gemini-3.1-flash-lite", "gemini-3.6-flash"],
    "gemini-3.1-flash-lite": ["gemini-3.5-flash-lite", "gemini-3.6-flash"],
}


# Ids this registry once carried and no longer does, each mapped to the
# model that stands in for it. The provider retired them outright (Fireworks
# dropped nine from serverless on 2026-09-26; Cerebras archived zai-glm-4.7;
# Google answers 404 for gemini-3.1-flash) or deprecated them with a
# shutdown date (claude-sonnet-4-5 retires 2026-11-30; gpt-5.3-codex and
# gpt-5.4-nano on 2027-04-01; gemini-3.7/3.5-flash are already served as
# 3.8/3.6; the Gemini 2.5 models are access-limited since 2026-09-18 and
# reject thinking_level). All verified by live probe on 2026-10-28.
#
# This map is what keeps an old id from failing at its first request: a
# persisted session's metadata, a scheduler job, a Slack thread binding, a
# sub-agent profile on disk and FREYJA_MODEL all pass through
# resolve_retired_model() before the id reaches a provider. Removing an id
# from MODEL_REGISTRY means adding it here; the consistency test checks that
# no retired id survives in any table and that every replacement is live.
RETIRED_MODEL_REPLACEMENTS: dict[str, str] = {
    # Fast mode on Opus 4.8 ends 2026-11-30, and then `speed: "fast"` is an
    # error. This org never had quota for it, so a session on the id
    # already ran at standard 4.8.
    "claude-opus-4-8-fast": "claude-opus-4-8",
    "claude-sonnet-4-5": "claude-sonnet-5-5",
    "gpt-5.3-codex": "gpt-6.1-sol",
    "gpt-5.4-nano": "gpt-6-luna",
    "zai-glm-4.7": "glm-5.3-flash-fireworks",
    "deepseek-v4-pro": "deepseek-v4p1-flash",
    "glm-5.1": "glm-5.3-fireworks",
    "glm-5.2": "glm-5.3-fireworks",
    "kimi-k2.5": "kimi-k3",
    "kimi-k2.6": "kimi-k3",
    "kimi-k2.7-code": "kimi-k3",
    "minimax-m2.7": "minimax-m3",
    "qwen3.6-plus": "kimi-k3",
    "qwen3.7-plus": "kimi-k3",
    "gemini-3.7-flash": "gemini-3.8-flash",
    "gemini-3.5-flash": "gemini-3.6-flash",
    "gemini-3.1-flash": "gemini-3.8-flash",
    "gemini-2.5-pro": "gemini-4-argon",
    "gemini-2.5-flash": "gemini-3.8-flash",
}


def resolve_retired_model(model_id: str) -> str:
    """The id to run for ``model_id``: itself when registered, its
    replacement when retired (followed through a chain of retirements), and
    otherwise itself untouched — an unknown id is for the caller to reject
    with a message, not for this function to guess at."""
    current = model_id
    seen: set[str] = set()
    while current not in MODEL_REGISTRY and current in RETIRED_MODEL_REPLACEMENTS:
        if current in seen:
            break
        seen.add(current)
        current = RETIRED_MODEL_REPLACEMENTS[current]
    return current


def get_context_window(model: str) -> int:
    """Get context window size for a model."""
    entry = MODEL_REGISTRY.get(model)
    if entry:
        return int(entry["context_window"])  # type: ignore[arg-type]
    return 200_000


def get_provider_name(model: str) -> str:
    """Infer provider from model ID."""
    entry = MODEL_REGISTRY.get(model)
    if entry:
        return str(entry["provider"])
    if model.startswith("gpt-"):
        return "openai"
    if model.startswith("zai-") or model.startswith("cerebras-"):
        return "cerebras"
    if model.startswith("accounts/fireworks/"):
        return "fireworks"
    if model.startswith("gemini-") or model.startswith("models/gemini-"):
        return "google"
    return "anthropic"


def supports_thinking(model: str) -> bool:
    """Check if a model supports extended thinking."""
    entry = MODEL_REGISTRY.get(model)
    if entry:
        return bool(entry["thinking"])
    return False


def _create_single_provider(
    model: str,
    *,
    max_tokens: int = 50_000,
    thinking_config: ThinkingConfig | None = None,
) -> "ModelProvider":
    """Create a single provider instance for a model."""
    provider_name = get_provider_name(model)
    thinking = thinking_config or ThinkingConfig(enabled=False)

    if provider_name == "openai":
        from engine.openai_provider import OpenAIConfig, OpenAIProvider

        return OpenAIProvider(OpenAIConfig(
            model=model,
            max_tokens=max_tokens,
            reasoning=thinking,
        ))
    elif provider_name == "cerebras":
        from engine.cerebras_provider import CerebrasConfig, CerebrasProvider

        return CerebrasProvider(CerebrasConfig(
            model=model,
            max_tokens=max_tokens,
        ))
    elif provider_name == "fireworks":
        from engine.fireworks_provider import FireworksConfig, FireworksProvider

        return FireworksProvider(FireworksConfig(
            model=model,
            max_tokens=max_tokens,
            reasoning=thinking,
        ))
    elif provider_name == "zai":
        from engine.zai_provider import ZaiConfig, ZaiProvider

        return ZaiProvider(ZaiConfig(
            model=model,
            max_tokens=max_tokens,
            reasoning=thinking,
        ))
    elif provider_name == "google":
        from engine.google_provider import GoogleConfig, GoogleProvider

        ctx_window = MODEL_REGISTRY.get(model, {}).get("context_window", 1_048_576)
        return GoogleProvider(GoogleConfig(
            model=model,
            max_tokens=max_tokens,
            context_window=int(ctx_window),
        ))
    else:
        from engine.anthropic_provider import AnthropicConfig, AnthropicProvider

        return AnthropicProvider(AnthropicConfig(
            model=model,
            max_tokens=max_tokens,
            thinking=thinking,
        ))


def create_provider(
    model: str,
    *,
    max_tokens: int = 50_000,
    thinking_config: ThinkingConfig | None = None,
) -> "ModelProvider":
    """Create the appropriate provider for a given model."""
    live = resolve_retired_model(model)
    if live != model:
        logger.warning("%s was retired; running %s instead", model, live)
        model = live
    thinking = thinking_config or ThinkingConfig(enabled=False)

    if thinking.enabled and not supports_thinking(model):
        logger.warning("%s doesn't support thinking -- disabling.", model)
        thinking = ThinkingConfig(enabled=False)

    return _create_single_provider(model, max_tokens=max_tokens, thinking_config=thinking)


def create_provider_with_fallback(
    model: str,
    *,
    max_tokens: int = 50_000,
    thinking_config: ThinkingConfig | None = None,
) -> tuple["ModelProvider", ModelFallbackChain | None]:
    """Create a provider and its fallback chain (if configured)."""
    model = resolve_retired_model(model)
    primary = create_provider(model, max_tokens=max_tokens, thinking_config=thinking_config)

    fallback_models = FALLBACK_CHAINS.get(model, [])
    if not fallback_models:
        return primary, None

    providers: list[ModelProvider] = [primary]
    for fb_model in fallback_models:
        try:
            fb_provider = _create_single_provider(fb_model, max_tokens=max_tokens)
            providers.append(fb_provider)
            logger.info("Fallback provider ready: %s (%s)", fb_model, fb_provider.name)
        except (ProviderError, Exception) as e:
            logger.debug("Skipping fallback %s: %s", fb_model, e)

    if len(providers) < 2:
        return primary, None

    chain = ModelFallbackChain(providers)
    logger.info(
        "Fallback chain for %s: %s",
        model,
        " -> ".join(f"{p.name}/{p.model_id}" for p in providers),
    )
    return primary, chain
