"""
Google Gemini provider implementation using the google-genai SDK.

Gemini's content format is structurally different from OpenAI's chat-completions
shape: it speaks in ``Content``/``Part`` objects with ``user`` and ``model``
roles only, function calls and responses are dedicated Part types rather than
side-channel ``tool_calls`` fields, and the system prompt lives on the request
config rather than the message list. This provider speaks Gemini natively
instead of bolting an OpenAI-compat shim over it.

The same SDK powers ``bridge/tools/video_analysis_tool.py``. That tool will be
ported to route through this provider in a follow-up so there's one place that
knows about ``GEMINI_API_KEY``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
import warnings
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable

try:
    from google import genai
    from google.genai import types as gtypes
    from google.genai import errors as genai_errors
except ImportError as exc:  # pragma: no cover - import guard
    raise ImportError(
        "google-genai package not installed. Install with: uv add google-genai"
    ) from exc

from engine.providers import (
    AuthenticationError,
    BillingError,
    ContextOverflowError,
    MediaLimits,
    ModelNotFoundError,
    ProviderError,
    ProviderResponse,
    RateLimitError,
    StructuredResponse,
    ToolCallResponse,
)
from engine.tools import ToolDefinition
from engine.types import (
    APIUsage,
    ContentBlock,
    DocumentBlock,
    ImageBlock,
    Message,
    StreamEvent,
    TextBlock,
    TextDeltaEvent,
    ThinkingBlock,
    ThinkingDeltaEvent,
    ToolInputDeltaEvent,
    ToolUseBlock,
    ToolUseStartEvent,
    VideoBlock,
    image_media_type_supported,
    unsupported_image_placeholder_text,
)

logger = logging.getLogger(__name__)


# Maps ThinkingConfig.effort (low/medium/high/max) onto Gemini's ThinkingLevel
# enum. Gemini doesn't expose a "max" level, so it pins to HIGH, or to XHIGH
# on the models in _XHIGH_MODELS.
_EFFORT_TO_THINKING_LEVEL: dict[str, str] = {
    "minimal": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "max": "HIGH",
}

# Models with an XHIGH thinking level above HIGH. Gemini 4 Hydrogen
# (2026-11-12) was the first: probed 2026-11-17, Hydrogen answered XHIGH
# with 200 while Argon and Carbon answered 400. google-genai 2.0.0 has no
# XHIGH member but passes the string through. Everywhere else "xhigh" and
# "max" stay at HIGH, so a ladder mistake can't turn into a 400.
_XHIGH_MODELS: tuple[str, ...] = (
    "gemini-4-hydrogen",
    # Neon (2026-11-18): XHIGH answered 200 (probed 2026-11-30).
    "gemini-4-neon",
)


def _thinking_level_for(model: str, effort: str) -> str:
    """Gemini ThinkingLevel for an internal effort on ``model``."""
    m = (model or "").lower()
    if effort in ("xhigh", "max") and any(base in m for base in _XHIGH_MODELS):
        return "XHIGH"
    level = _EFFORT_TO_THINKING_LEVEL.get(effort, "HIGH")
    if level == "MINIMAL":
        return _floor_thinking_level(model)
    return level


# Gemini reasoning models that REJECT thinking_level=MINIMAL with a 400
# ("Thinking level MINIMAL is not supported for this model"). Verified live
# (2026-06): gemini-3.1-pro-preview rejects MINIMAL but accepts LOW/HIGH (and
# structured output works at LOW); the flash models accept MINIMAL. We map our
# "disable thinking" / structured-output intent onto each model's lowest
# SUPPORTED tier, so e.g. the kanban/goal judge synthesis (structured output
# with thinking off) doesn't 400 when the cross-provider ensemble picks one.
# 3.6-flash, 3.5-flash-lite and 3.1-flash-lite still accept MINIMAL per the
# thinking docs' level table.
_MINIMAL_UNSUPPORTED_MODELS: tuple[str, ...] = (
    "gemini-3.1-pro-preview",
    # 3.8-flash: low/medium/high, default medium — its model page says
    # "minimal is not supported and returns an error" (verified live).
    "gemini-3.8-flash",
    # Gemini 4 Argon: low/medium/high, default medium. Probed live
    # 2026-10-28 — MINIMAL answers 400 "Thinking level MINIMAL is not
    # supported for this model"; without this entry every thinking-off
    # call (title generation, judge synthesis) on Argon died that way.
    "gemini-4-argon",
    # Gemini 4 Carbon (served since 2026-11-10) and Hydrogen (2026-11-12):
    # both answered MINIMAL with the same 400 (probed 2026-11-17).
    "gemini-4-carbon",
    "gemini-4-hydrogen",
    # Neon (2026-11-18): the same 400 (probed 2026-11-30).
    "gemini-4-neon",
)


def _floor_thinking_level(model: str) -> str:
    """Lowest thinking tier ``model`` accepts: LOW for reasoning models that
    reject MINIMAL, else MINIMAL. Substring match tolerates a dated suffix."""
    m = (model or "").lower()
    if any(base in m for base in _MINIMAL_UNSUPPORTED_MODELS):
        return "LOW"
    return "MINIMAL"


# google-genai's timeout is a deadline for the whole call, not a wait
# between chunks: it is sent as X-Server-Timeout, and Google ends the call
# with 504 DEADLINE_EXCEEDED once it passes. Gemini also sends a function
# call in one piece, so a call that writes a long file streams nothing
# while it writes. A flat 180 s ended every Gemini 4 Neon turn that wrote
# a long HTML document (2026-12-01: three attempts of exactly 180 s, then
# the turn gave up). Each call's deadline now covers writing its whole
# output budget, thinking included, at a slow rate, plus time to read a
# long prompt before the first token.
_SLOWEST_OUTPUT_TOKENS_PER_S = 40.0
_FIRST_TOKEN_ALLOWANCE_S = 120.0


@dataclass
class GoogleConfig:
    """Configuration for the Google Gemini provider."""

    api_key: str | None = None
    """API key (defaults to GEMINI_API_KEY env var)."""

    model: str = "gemini-3.1-pro-preview"
    """Gemini model id."""

    max_tokens: int = 65_536
    """Default max output tokens per request, used when the caller passes
    none. Every current Gemini text model caps output at 65,536, and on
    Gemini 4 ``max_output_tokens`` is shared with thinking: probed
    2026-10-28, gemini-4-argon at MEDIUM with a 48-token cap returned
    MAX_TOKENS and no text at all. The old 8192 default would have cut
    answers off after a few thousand tokens of thought."""

    timeout: float = 180.0
    """Shortest deadline for one call, in seconds. A call that may write
    more output gets longer (see ``_call_deadline_s``)."""

    context_window: int = 1_048_576
    """Context window size in tokens (1M for 3.x Pro/Flash)."""


StreamCallback = Callable[[StreamEvent], None]
AsyncStreamCallback = Callable[[StreamEvent], Awaitable[None]]


class GoogleProvider:
    """Google Gemini LLM provider via the google-genai SDK.

    Implements the ``ModelProvider`` protocol — ``complete``, ``complete_async``,
    ``complete_structured``, ``stream``, ``stream_to_response``. Tool calls are
    surfaced as ``ToolCallResponse`` objects so the runner can dispatch them
    through the existing tool harness regardless of provider.
    """

    def __init__(self, config: GoogleConfig | None = None):
        self._config = config or GoogleConfig()
        api_key = self._config.api_key or os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise AuthenticationError(
                "GEMINI_API_KEY not set. Provide api_key in config or set the env var."
            )

        self._model = self._config.model
        # google-genai exposes both sync and async surfaces from a single
        # Client; the async surface lives at .aio. The SDK manages an
        # internal httpx pool so we don't need a separate async_client.
        self._client = genai.Client(
            api_key=api_key,
            http_options=gtypes.HttpOptions(timeout=int(self._config.timeout * 1000)),
        )
        self.session_id: str | None = None

    # ── Protocol surface ────────────────────────────────────────────

    @property
    def name(self) -> str:
        return "google"

    @property
    def model_id(self) -> str:
        return self._model

    @property
    def context_window(self) -> int:
        return self._config.context_window

    @property
    def prompt_cache_ttl_s(self) -> float:
        """Gemini 2.5 and later cache by themselves. No time is promised before
        2027-01-12, when it becomes at least 5 minutes
        (https://ai.google.dev/gemini-api/docs/caching)."""
        return 300.0

    @property
    def media_limits(self) -> MediaLimits:
        """https://ai.google.dev/gemini-api/docs/image-understanding: 3,600
        images, but 20 MB for a whole request with images inline, as here.
        1,120 tokens per image at the default resolution."""
        return MediaLimits(images=3_000, image_tokens=1_120)

    def complete(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: Any = None,
        tool_choice: dict | str | None = None,
    ) -> ProviderResponse:
        """Send a synchronous completion request."""
        contents = self._convert_messages(messages)
        config = self._build_config(
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
            tool_choice=tool_choice,
        )
        self._log_request(contents, tools, max_tokens, method="complete")

        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as exc:
            raise self._convert_api_error(exc) from exc

        return self._parse_response(response)

    async def complete_async(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: Any = None,
        tool_choice: dict | str | None = None,
    ) -> ProviderResponse:
        """Send an async completion request."""
        contents = self._convert_messages(messages)
        config = self._build_config(
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
            tool_choice=tool_choice,
        )
        self._log_request(contents, tools, max_tokens, method="complete_async")

        try:
            response = await self._client.aio.models.generate_content(
                model=self._model,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as exc:
            raise self._convert_api_error(exc) from exc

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
        thinking: Any = None,
    ) -> StructuredResponse:
        """Generate a structured JSON response matching the given schema.

        Uses Gemini's ``response_mime_type=application/json`` plus
        ``response_json_schema`` so the server enforces the schema during
        decoding. Verified end-to-end against the goal-mode
        ``GOAL_VERDICT_JSON_SCHEMA`` (additionalProperties=false, enums,
        bounded numbers, nested arrays of objects) — Gemini's JSON-mode
        accepts the same shape OpenAI and Anthropic do, with the caveat
        that the field name is ``response_json_schema`` and not the older
        OpenAPI-3-based ``response_schema``.

        ``schema_name`` is dropped — Gemini has no slot for it.
        ``schema_description``, when present, is folded into the system
        instruction so the model still gets the contextual hint.
        ``strict`` is ignored: Gemini's JSON-mode is always strict.
        """
        contents = self._convert_messages(messages)

        # Fold the schema description into the system prompt so the model
        # still sees the contextual hint that other providers attach via
        # json_schema.description. Mirrors how the runner builds these prompts
        # for OpenAI/Anthropic.
        effective_system_prompt = system_prompt
        if schema_description:
            extra = f"Schema purpose: {schema_description}"
            effective_system_prompt = (
                f"{system_prompt}\n\n{extra}" if system_prompt else extra
            )

        kwargs: dict[str, Any] = {
            "response_mime_type": "application/json",
            "response_json_schema": schema,
            "max_output_tokens": max_tokens or self._config.max_tokens,
        }
        kwargs["http_options"] = self._call_http_options(kwargs["max_output_tokens"])
        if effective_system_prompt:
            kwargs["system_instruction"] = effective_system_prompt
        # Structured output: always force include_thoughts=False so thought
        # parts can never leak into the JSON-mode response stream. Gemini
        # 3.x reasoning models also default to a thinking level that
        # interferes with strict JSON-mode constrained decoding (same
        # failure mode Cerebras documents for GLM-4.7 — they hard-disable
        # reasoning on structured output). MINIMAL pinning is handled
        # inside _build_thinking_config when thinking is None.
        kwargs["thinking_config"] = self._build_thinking_config(
            thinking, force_include_thoughts=False
        )

        config = gtypes.GenerateContentConfig(**kwargs)
        self._log_request(
            contents,
            None,
            max_tokens,
            method="complete_structured",
            schema_name=schema_name,
        )

        try:
            response = await self._client.aio.models.generate_content(
                model=self._model,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as exc:
            raise self._convert_api_error(exc) from exc

        text = getattr(response, "text", "") or ""
        usage = self._extract_usage(response)
        stop_reason = self._extract_finish_reason(response)

        if not text:
            logger.warning(
                "complete_structured EMPTY | schema=%s | stop=%s",
                schema_name,
                stop_reason,
            )
            return StructuredResponse(
                data={},
                usage=usage,
                stop_reason=stop_reason,
                model=self._model,
                raw_text=text,
            )

        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            logger.warning(
                "complete_structured PARSE FAILED | schema=%s | error=%s | content=%.500s",
                schema_name,
                exc,
                text,
            )
            return StructuredResponse(
                data={},
                usage=usage,
                stop_reason=stop_reason,
                model=self._model,
                raw_text=text,
            )

        if not isinstance(data, dict):
            logger.warning(
                "complete_structured PARSE NON-DICT | schema=%s | type=%s",
                schema_name,
                type(data).__name__,
            )
            return StructuredResponse(
                data={},
                usage=usage,
                stop_reason=stop_reason,
                model=self._model,
                raw_text=text,
            )

        return StructuredResponse(
            data=data,
            usage=usage,
            stop_reason=stop_reason,
            model=self._model,
        )

    async def stream(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: Any = None,
        on_event: StreamCallback | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream completion response, yielding StreamEvent instances."""
        contents = self._convert_messages(messages)
        config = self._build_config(
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
        )
        self._log_request(contents, tools, max_tokens, method="stream")

        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model,
                contents=contents,
                config=config,
            )
        except genai_errors.APIError as exc:
            raise self._convert_api_error(exc) from exc

        # Track tool calls so the consumer can see the start + arg delta.
        seen_tool_call_ids: set[str] = set()

        async for chunk in stream:
            for event in self._chunk_to_events(chunk, seen_tool_call_ids):
                if on_event:
                    on_event(event)
                yield event

    async def stream_to_response(
        self,
        messages: list[Message],
        *,
        tools: list[ToolDefinition] | None = None,
        system_prompt: str | None = None,
        max_tokens: int | None = None,
        thinking: Any = None,
        on_event: StreamCallback | AsyncStreamCallback | None = None,
    ) -> ProviderResponse:
        """Stream completion and return the assembled ProviderResponse."""
        contents = self._convert_messages(messages)
        config = self._build_config(
            tools=tools,
            system_prompt=system_prompt,
            max_tokens=max_tokens,
            thinking=thinking,
        )
        self._log_request(contents, tools, max_tokens, method="stream_to_response")

        text_parts: list[str] = []
        tool_calls: list[ToolCallResponse] = []
        # Each chunk can carry a thought Part; accumulate them in arrival
        # order so the resulting assistant Message has the full reasoning
        # trace, signatures preserved per-block.
        thinking_blocks: list[Any] = []
        seen_thought_keys: set[tuple[str, str]] = set()
        usage = APIUsage()
        finish_reason: str | None = None
        seen_tool_call_ids: set[str] = set()

        try:
            stream = await self._client.aio.models.generate_content_stream(
                model=self._model,
                contents=contents,
                config=config,
            )

            async for chunk in stream:
                for event in self._chunk_to_events(chunk, seen_tool_call_ids):
                    if isinstance(event, TextDeltaEvent):
                        text_parts.append(event.text)
                    if on_event:
                        result = on_event(event)
                        if asyncio.iscoroutine(result):
                            await result

                # Pull whole function calls out of the chunk (the streaming
                # API delivers them as complete parts, not character deltas).
                for fc in self._extract_function_calls(chunk):
                    if fc.id in seen_tool_call_ids:
                        continue
                    seen_tool_call_ids.add(fc.id)
                    tool_calls.append(fc)

                # Same for thought parts. Dedupe by (text, signature) so
                # a thought block delivered across multiple chunks isn't
                # appended twice — Gemini streams complete thought parts
                # but defensively guard against retries / overlap.
                for tb in self._extract_thinking_blocks(chunk):
                    key = (tb.thinking, tb.signature)
                    if key in seen_thought_keys:
                        continue
                    seen_thought_keys.add(key)
                    thinking_blocks.append(tb)

                # Usage + finish_reason arrive in the final chunk; keep the
                # last non-empty values we see.
                chunk_usage = self._extract_usage(chunk)
                if chunk_usage.input_tokens or chunk_usage.output_tokens:
                    usage = chunk_usage
                fr = self._extract_finish_reason(chunk)
                if fr:
                    finish_reason = fr

        except genai_errors.APIError as exc:
            raise self._convert_api_error(exc) from exc

        stop_reason = "tool_use" if tool_calls else (finish_reason or "end_turn")
        return ProviderResponse(
            content="".join(text_parts),
            tool_calls=tool_calls or None,
            usage=usage,
            stop_reason=stop_reason,
            model=self._model,
            thinking_blocks=thinking_blocks or None,
        )

    async def close(self) -> None:
        """Best-effort close of the underlying client."""
        # google-genai's Client doesn't currently expose an explicit close()
        # on the public surface — the SDK manages its own httpx lifetime.
        return None

    # ── Internal helpers ───────────────────────────────────────────

    def _call_deadline_s(self, max_output_tokens: int) -> float:
        """Seconds one call may take: long enough to write
        ``max_output_tokens`` at a slow rate, never under the configured
        timeout. See _SLOWEST_OUTPUT_TOKENS_PER_S."""
        writing = _FIRST_TOKEN_ALLOWANCE_S + max_output_tokens / _SLOWEST_OUTPUT_TOKENS_PER_S
        return max(float(self._config.timeout), writing)

    def _call_http_options(self, max_output_tokens: int) -> gtypes.HttpOptions:
        return gtypes.HttpOptions(timeout=int(self._call_deadline_s(max_output_tokens) * 1000))

    def _build_config(
        self,
        *,
        tools: list[ToolDefinition] | None,
        system_prompt: str | None,
        max_tokens: int | None,
        thinking: Any = None,
        tool_choice: dict | str | None = None,
    ) -> gtypes.GenerateContentConfig:
        kwargs: dict[str, Any] = {
            "max_output_tokens": max_tokens or self._config.max_tokens,
        }
        kwargs["http_options"] = self._call_http_options(kwargs["max_output_tokens"])
        if system_prompt:
            kwargs["system_instruction"] = system_prompt

        if tools:
            kwargs["tools"] = [self._convert_tool(t) for t in tools]
            # Disable automatic function calling — the engine runner dispatches
            # tools through its own harness; we only want declarations passed
            # through and the function_call parts returned for routing.
            kwargs["automatic_function_calling"] = gtypes.AutomaticFunctionCallingConfig(
                disable=True
            )

        mode = self._resolve_tool_mode(tool_choice)
        if mode is not None:
            kwargs["tool_config"] = gtypes.ToolConfig(
                function_calling_config=gtypes.FunctionCallingConfig(mode=mode),
            )

        thinking_config = self._build_thinking_config(thinking)
        if thinking_config is not None:
            kwargs["thinking_config"] = thinking_config

        return gtypes.GenerateContentConfig(**kwargs)

    def _build_thinking_config(
        self,
        thinking: Any,
        *,
        force_include_thoughts: bool | None = None,
    ) -> gtypes.ThinkingConfig | None:
        """Map our internal ThinkingConfig onto Gemini's ThinkingConfig.

        - ``enabled=False`` → the model's floor (MINIMAL, or LOW for the
          models in ``_MINIMAL_UNSUPPORTED_MODELS``) + include_thoughts=
          False. Gemini doesn't allow disabling thinking on 3.x/4
          reasoning models; the floor is the lowest tier each accepts.
        - ``enabled=True`` → ``effort`` maps onto ThinkingLevel and
          ``include_thoughts=True`` so the renderer can show the
          reasoning chain and the cost panel can split reasoning
          tokens out from visible-output tokens. Without this flag the
          model still thinks (and Gemini still bills for thoughts), the
          thoughts just never reach us.

        ``force_include_thoughts`` overrides the include_thoughts derived
        from ``enabled`` — set False for ``complete_structured`` where
        thinking content interferes with strict JSON decoding.
        """
        floor = _floor_thinking_level(self._model)
        if thinking is None:
            if force_include_thoughts is False:
                return gtypes.ThinkingConfig(
                    thinking_level=floor, include_thoughts=False
                )
            return None

        enabled = bool(getattr(thinking, "enabled", False))
        if not enabled:
            return gtypes.ThinkingConfig(thinking_level=floor, include_thoughts=False)

        effort = str(getattr(thinking, "effort", "high")).lower()
        level = _thinking_level_for(self._model, effort)
        include_thoughts = True if force_include_thoughts is None else bool(force_include_thoughts)
        with warnings.catch_warnings():
            # "XHIGH is not a valid ThinkingLevel": google-genai 2.0.0 lacks
            # the member but sends the value, which Hydrogen accepts.
            warnings.simplefilter("ignore", UserWarning)
            return gtypes.ThinkingConfig(
                thinking_level=level, include_thoughts=include_thoughts
            )

    @staticmethod
    def _image_block_to_function_response_blob(
        block: ImageBlock,
    ) -> "gtypes.FunctionResponseBlob | None":
        """Build a Gemini FunctionResponseBlob from one of our ImageBlocks.

        Returns None if the source type can't be embedded (e.g. URL
        without inline bytes) — the caller should drop a text marker
        in that case so the model can ask for the bytes explicitly.
        """
        if not image_media_type_supported(block.media_type):
            # e.g. image/svg+xml — Gemini can't view it. Decline so the caller
            # drops a text marker instead of sending a blob the API rejects.
            return None
        if block.source_type == "base64" and block.data:
            try:
                raw = base64.b64decode(block.data)
            except Exception:  # noqa: BLE001
                return None
            raw, media_type = _still_for_gemini(raw, block.media_type or "image/png")
            return gtypes.FunctionResponseBlob(mime_type=media_type, data=raw)
        # URL-source ImageBlocks would need a Files API upload first to
        # become file_data. Out of scope for view_image's standard path
        # (which always loads bytes locally before constructing the
        # block), so we just decline gracefully.
        return None

    @staticmethod
    def _resolve_tool_mode(tool_choice: dict | str | None) -> str | None:
        """Translate the engine's tool_choice to Gemini's mode string."""
        if not tool_choice:
            return None
        kind = str(
            tool_choice if isinstance(tool_choice, str) else tool_choice.get("type", "")
        ).lower()
        if kind == "any" or kind == "required":
            return "ANY"
        if kind == "auto":
            return "AUTO"
        if kind == "none":
            return "NONE"
        return None

    def _convert_tool(self, tool: ToolDefinition) -> gtypes.Tool:
        """Convert a ToolDefinition to a Gemini Tool with a FunctionDeclaration."""
        declaration = gtypes.FunctionDeclaration(
            name=tool.name,
            description=tool.description,
            parameters_json_schema=tool.parameters or {"type": "object", "properties": {}},
        )
        return gtypes.Tool(function_declarations=[declaration])

    def _convert_messages(
        self, messages: list[Message]
    ) -> list[gtypes.Content]:
        """Convert internal Message list to Gemini Content list.

        Gemini has two roles: ``user`` and ``model``. Tool-result messages
        from the runner are surfaced as ``user`` Contents containing
        ``Part.from_function_response`` parts so the model can see the result
        of the call it just made.
        """
        contents: list[gtypes.Content] = []

        for msg in messages:
            if msg.role == "system":
                # The system prompt goes in the config. An inline one is a
                # compaction's summary, which Gemini takes as a user turn.
                # Until 2026-12-28 it was dropped here: after a compaction a
                # Gemini session had no trace of anything summarized.
                contents.append(gtypes.Content(
                    role="user",
                    parts=[gtypes.Part(text=f"[System context]: {msg.get_text()}")],
                ))
                continue

            if msg.role == "user":
                parts = self._content_blocks_to_parts(msg.content)
                if not parts:
                    continue
                contents.append(gtypes.Content(role="user", parts=parts))
                continue

            if msg.role == "assistant":
                parts: list[gtypes.Part] = []
                # Round-trip thought parts BEFORE visible content so the
                # model's reasoning chain is presented in the same order
                # it was emitted. Gemini 3.x docs recommend feeding thought
                # parts back with their `thought_signature` intact so the
                # next turn keeps the same reasoning context. Without
                # round-trip the model still gets the visible answers but
                # loses the internal chain that led to them.
                import base64 as _b64

                for tb in (msg.thinking_blocks or []):
                    if not isinstance(tb, ThinkingBlock) or not tb.thinking:
                        continue
                    sig_bytes: bytes | None = None
                    if tb.signature:
                        try:
                            sig_bytes = _b64.b64decode(tb.signature)
                        except Exception:  # noqa: BLE001
                            sig_bytes = None
                    parts.append(
                        gtypes.Part(
                            text=tb.thinking,
                            thought=True,
                            thought_signature=sig_bytes,
                        )
                    )

                text = ""
                if isinstance(msg.content, str):
                    text = msg.content
                elif msg.content:
                    text_chunks: list[str] = []
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            text_chunks.append(block.text)
                    text = "".join(text_chunks)
                if text:
                    parts.append(gtypes.Part.from_text(text=text))
                if msg.tool_calls:
                    import base64 as _b64

                    for tc in msg.tool_calls:
                        args = tc.arguments if isinstance(tc.arguments, dict) else {}
                        sig_bytes: bytes | None = None
                        provider_data = getattr(tc, "provider_data", None) or {}
                        sig_b64 = provider_data.get("thought_signature")
                        if isinstance(sig_b64, str) and sig_b64:
                            try:
                                sig_bytes = _b64.b64decode(sig_b64)
                            except Exception:  # noqa: BLE001
                                sig_bytes = None
                        if sig_bytes is not None:
                            # Construct the Part directly so we can pin
                            # the signature onto the same Part that
                            # carries the function_call — Gemini 3.x
                            # rejects function_call replays whose Part
                            # lacks the original thought_signature.
                            parts.append(
                                gtypes.Part(
                                    function_call=gtypes.FunctionCall(
                                        name=tc.name, args=args
                                    ),
                                    thought_signature=sig_bytes,
                                )
                            )
                        else:
                            # No captured signature — either this call
                            # came from a non-reasoning model, an older
                            # transcript predating signature capture, or
                            # a provider switch. Best-effort fallback;
                            # Gemini 3.x will warn (and eventually
                            # reject) but we don't have a signature to
                            # supply.
                            parts.append(
                                gtypes.Part.from_function_call(
                                    name=tc.name, args=args
                                )
                            )
                if parts:
                    contents.append(gtypes.Content(role="model", parts=parts))
                continue

            if msg.role == "tool_result":
                # Gemini wants function responses tagged with the *name*
                # of the function, not the call id. The runner sets
                # tool_call_id but doesn't carry the name through.
                function_name = msg.tool_call_id or "tool_result"
                response_parts: list[gtypes.FunctionResponsePart] | None = None

                if isinstance(msg.content, str):
                    response_payload: dict[str, Any] = {"result": msg.content}
                else:
                    text_chunks: list[str] = []
                    image_response_parts: list[gtypes.FunctionResponsePart] = []
                    for block in msg.content:
                        if isinstance(block, TextBlock):
                            if block.text:
                                text_chunks.append(block.text)
                            continue
                        if isinstance(block, ImageBlock):
                            blob = self._image_block_to_function_response_blob(block)
                            if blob is not None:
                                image_response_parts.append(
                                    gtypes.FunctionResponsePart(inline_data=blob)
                                )
                            else:
                                text_chunks.append("[image block could not be serialized]")
                            continue
                        # Anything else — fall through to text rendering.
                        text_chunks.append(_content_blocks_to_text([block]))

                    response_payload = {
                        "result": "\n".join(c for c in text_chunks if c),
                    }
                    if image_response_parts:
                        response_parts = image_response_parts

                # `Part.from_function_response` accepts an optional
                # `parts` kwarg (FunctionResponse.parts on the wire).
                # Each FunctionResponsePart can carry inline_data
                # (raw bytes + mime) — which is how tool results with
                # images survive into Gemini's context instead of
                # being stringified into the response dict.
                fr_part = gtypes.Part.from_function_response(
                    name=function_name,
                    response=response_payload,
                    parts=response_parts,
                )
                contents.append(gtypes.Content(role="user", parts=[fr_part]))
                continue

        return contents

    def _content_blocks_to_parts(
        self, content: str | list[ContentBlock]
    ) -> list[gtypes.Part]:
        """Flatten a content payload into Gemini Parts."""
        if isinstance(content, str):
            return [gtypes.Part.from_text(text=content)] if content else []

        parts: list[gtypes.Part] = []
        for block in content:
            if isinstance(block, TextBlock):
                if block.text:
                    parts.append(gtypes.Part.from_text(text=block.text))
            elif isinstance(block, ImageBlock):
                if not image_media_type_supported(block.media_type):
                    # e.g. image/svg+xml — Gemini can't view it; degrade to text.
                    parts.append(
                        gtypes.Part.from_text(
                            text=unsupported_image_placeholder_text(block.media_type)
                        )
                    )
                elif block.source_type == "url" and block.url:
                    parts.append(
                        gtypes.Part.from_uri(
                            file_uri=block.url, mime_type=block.media_type
                        )
                    )
                elif block.data:
                    # Gemini wants raw bytes here; our ImageBlock carries a
                    # base64 string already, so decode before handing it off.
                    import base64

                    try:
                        raw = base64.b64decode(block.data)
                    except Exception:  # noqa: BLE001
                        continue
                    raw, media_type = _still_for_gemini(raw, block.media_type)
                    parts.append(gtypes.Part.from_bytes(data=raw, mime_type=media_type))
            elif isinstance(block, DocumentBlock):
                if block.source_type == "url" and block.url:
                    parts.append(
                        gtypes.Part.from_uri(
                            file_uri=block.url, mime_type=block.media_type
                        )
                    )
                elif block.data:
                    import base64

                    try:
                        raw = base64.b64decode(block.data)
                    except Exception:  # noqa: BLE001
                        continue
                    parts.append(
                        gtypes.Part.from_bytes(data=raw, mime_type=block.media_type)
                    )
            elif isinstance(block, VideoBlock):
                # Gemini accepts video via Part.from_bytes (inline, capped
                # around 20 MB by the API) or Part.from_uri (Files API
                # URI, or public URL). The bridge picks the right source
                # type based on payload size; this branch just routes.
                if block.source_type == "file_uri" and block.file_uri:
                    parts.append(
                        gtypes.Part.from_uri(
                            file_uri=block.file_uri, mime_type=block.media_type
                        )
                    )
                elif block.source_type == "url" and block.url:
                    parts.append(
                        gtypes.Part.from_uri(
                            file_uri=block.url, mime_type=block.media_type
                        )
                    )
                elif block.data:
                    import base64

                    try:
                        raw = base64.b64decode(block.data)
                    except Exception:  # noqa: BLE001
                        continue
                    parts.append(
                        gtypes.Part.from_bytes(data=raw, mime_type=block.media_type)
                    )
            elif isinstance(block, ToolUseBlock):
                # Should only appear in assistant messages; routed via
                # msg.tool_calls above. Skip if it leaked into raw content.
                continue
            # ThinkingBlock / RedactedThinkingBlock are handled in
            # _convert_messages's assistant branch (they need to be
            # emitted as Parts with thought=True and the right
            # thought_signature). Anything else falls through.
        return parts

    def _parse_response(self, response: Any) -> ProviderResponse:
        """Convert a non-streaming Gemini response to ProviderResponse."""
        # Walk parts directly instead of `response.text`. The SDK's `.text`
        # accessor warns to stderr on every call when non-text Parts (like
        # function_call) are present — see the explicit hint in that
        # warning to use `candidates.content.parts`. Walking ourselves
        # also makes the thought-filter contract local: we decide what
        # counts as visible assistant text, not the SDK's internal rules.
        text = self._extract_response_text(response)
        tool_calls = self._extract_function_calls(response) or None
        thinking_blocks = self._extract_thinking_blocks(response) or None
        usage = self._extract_usage(response)
        finish_reason = self._extract_finish_reason(response) or "end_turn"
        stop_reason = "tool_use" if tool_calls else finish_reason

        return ProviderResponse(
            content=text,
            tool_calls=tool_calls,
            usage=usage,
            stop_reason=stop_reason,
            model=getattr(response, "model_version", None) or self._model,
            thinking_blocks=thinking_blocks,
        )

    def _chunk_to_events(
        self, chunk: Any, seen_tool_call_ids: set[str]
    ) -> list[StreamEvent]:
        events: list[StreamEvent] = []
        # Stream thoughts before visible text so the renderer can show
        # the reasoning trace expanding above the eventual answer chunk
        # — same order Anthropic streams thinking_delta before text_delta.
        for tb in self._extract_thinking_blocks(chunk):
            if tb.thinking:
                events.append(ThinkingDeltaEvent(thinking=tb.thinking))
        # Same reason as _parse_response: avoid the SDK's `.text` accessor
        # so streaming chunks that mix text + function_call don't dump a
        # warning per chunk into stderr.
        text = self._extract_response_text(chunk)
        if text:
            events.append(TextDeltaEvent(text=text))

        for fc in self._extract_function_calls(chunk):
            if fc.id in seen_tool_call_ids:
                continue
            events.append(ToolUseStartEvent(id=fc.id, name=fc.name))
            try:
                payload = json.dumps(fc.arguments)
            except (TypeError, ValueError):
                payload = "{}"
            events.append(ToolInputDeltaEvent(partial_json=payload))
        return events

    @staticmethod
    def _extract_thinking_blocks(response: Any) -> list["ThinkingBlock"]:
        """Pull thought Parts off the response as ThinkingBlocks.

        Gemini returns reasoning content as text Parts flagged with
        ``thought=True`` when ``include_thoughts=True`` is set on the
        request. Each such Part can carry a ``thought_signature``;
        base64-encode it onto ``ThinkingBlock.signature`` so the same
        signature can be replayed on the next turn for proper reasoning-
        chain continuity (Gemini 3.x docs recommend round-tripping
        thought parts when present).
        """
        import base64 as _b64
        from engine.types import ThinkingBlock

        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return []
        content = getattr(candidates[0], "content", None)
        if content is None:
            return []
        parts = getattr(content, "parts", None) or []
        blocks: list[ThinkingBlock] = []
        for part in parts:
            if not getattr(part, "thought", False):
                continue
            text = getattr(part, "text", "") or ""
            if not text:
                continue
            sig_bytes = getattr(part, "thought_signature", None)
            sig_b64 = ""
            if isinstance(sig_bytes, (bytes, bytearray)) and sig_bytes:
                sig_b64 = _b64.b64encode(bytes(sig_bytes)).decode("ascii")
            blocks.append(ThinkingBlock(thinking=text, signature=sig_b64))
        return blocks

    @staticmethod
    def _extract_response_text(response: Any) -> str:
        """Concatenate visible text from ``candidates[0].content.parts``.

        Replaces ``response.text`` / ``chunk.text`` so we don't trip the
        SDK's "non-text parts present" warning on every tool-using turn.
        Skips parts flagged as thoughts (``thought=True``) so internal
        reasoning never leaks into the assistant's visible content,
        independent of any future SDK-default changes.
        """
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return ""
        content = getattr(candidates[0], "content", None)
        if content is None:
            return ""
        parts = getattr(content, "parts", None) or []
        chunks: list[str] = []
        for part in parts:
            if getattr(part, "thought", False):
                continue
            text = getattr(part, "text", None)
            if isinstance(text, str) and text:
                chunks.append(text)
        return "".join(chunks)

    @staticmethod
    def _extract_function_calls(response: Any) -> list[ToolCallResponse]:
        """Pull function_call parts off a response or streaming chunk.

        Walks ``candidates[].content.parts`` directly rather than using the
        convenience ``response.function_calls`` accessor — we need each
        function_call paired with its parent Part's ``thought_signature``
        so the call can be replayed correctly on the next turn. Gemini 3.x
        reasoning models reject 400 ``"Function call is missing a
        thought_signature in functionCall parts"`` if the signature isn't
        round-tripped exactly where it came from.

        The signature is per-Part. We stash it as base64 in
        ``ToolCallResponse.provider_data["thought_signature"]`` so it
        survives JSON round-trip through the persisted transcript; the
        replay path in ``_convert_messages`` base64-decodes it back to
        bytes when building the outgoing Part.
        """
        import base64 as _b64

        calls: list[ToolCallResponse] = []
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return calls
        # We only ever care about the first candidate (we don't request
        # ``candidate_count`` > 1 anywhere). Mirrors the SDK's own
        # ``response.function_calls`` shortcut.
        content = getattr(candidates[0], "content", None)
        parts = getattr(content, "parts", None) or [] if content is not None else []
        for part in parts:
            fc = getattr(part, "function_call", None)
            if fc is None:
                continue
            name = getattr(fc, "name", "") or ""
            args = getattr(fc, "args", None) or {}
            if not isinstance(args, dict):
                args = {}
            # Gemini sometimes echoes back a server-assigned id but
            # usually doesn't; synthesize a stable one so the runner
            # can correlate the eventual tool_result back to this call.
            call_id = getattr(fc, "id", None) or f"call_{uuid.uuid4().hex[:8]}"
            provider_data: dict[str, Any] = {}
            sig = getattr(part, "thought_signature", None)
            if isinstance(sig, (bytes, bytearray)) and sig:
                provider_data["thought_signature"] = _b64.b64encode(bytes(sig)).decode("ascii")
            calls.append(
                ToolCallResponse(
                    id=call_id,
                    name=name,
                    arguments=args,
                    provider_data=provider_data,
                )
            )
        return calls

    @staticmethod
    def _extract_usage(response: Any) -> APIUsage:
        """Pull token counts off Gemini's usage_metadata.

        Gemini reports four separate buckets:
          · prompt_token_count           — fresh input
          · candidates_token_count       — visible response output
          · thoughts_token_count         — thinking tokens (billed at the
                                            output rate)
          · cached_content_token_count   — context-cache hits
          · tool_use_prompt_token_count  — synthesized tool prompt tokens,
                                            billed at input rate

        To match the rest of the codebase (and OpenAI's convention where
        ``output_tokens`` is the full billable output including reasoning),
        we fold ``thoughts_token_count`` into ``output_tokens`` and keep
        the same number visible separately in ``reasoning_tokens`` for
        the dashboard's reasoning-spend breakdown. Without this fold a
        thinking-heavy turn under-bills by 10×+ (the user's session log
        showed 232 visible output tokens against $0.62 in actual spend —
        all the missing spend was thoughts).
        """
        meta = getattr(response, "usage_metadata", None)
        if not meta:
            return APIUsage()
        prompt = int(getattr(meta, "prompt_token_count", 0) or 0)
        candidates = int(getattr(meta, "candidates_token_count", 0) or 0)
        thoughts = int(getattr(meta, "thoughts_token_count", 0) or 0)
        cached = int(getattr(meta, "cached_content_token_count", 0) or 0)
        tool_use_prompt = int(getattr(meta, "tool_use_prompt_token_count", 0) or 0)
        # Gemini lists cached + tool_use_prompt separately from prompt,
        # but `prompt_token_count` already INCLUDES cached content. Don't
        # double-count: input_tokens is the fresh slice (prompt minus
        # cached), cache_read_tokens carries the cached slice, and the
        # tool_use_prompt slice is added on top of input.
        fresh_input = max(0, prompt - cached) + tool_use_prompt
        return APIUsage(
            input_tokens=fresh_input,
            output_tokens=candidates + thoughts,
            cache_read_tokens=cached,
            reasoning_tokens=thoughts,
        )

    @staticmethod
    def _extract_finish_reason(response: Any) -> str | None:
        candidates = getattr(response, "candidates", None) or []
        if not candidates:
            return None
        reason = getattr(candidates[0], "finish_reason", None)
        if reason is None:
            return None
        # Reason is an enum; map the few we care about onto our internal
        # vocabulary so the runner doesn't have to learn Gemini-specific
        # strings.
        name = getattr(reason, "name", None) or str(reason)
        mapping = {
            "STOP": "end_turn",
            "MAX_TOKENS": "max_tokens",
            "SAFETY": "safety",
            "RECITATION": "recitation",
            "TOOL_USE": "tool_use",
            "MALFORMED_FUNCTION_CALL": "tool_use",
        }
        return mapping.get(name, name.lower() if isinstance(name, str) else None)

    def _log_request(
        self,
        contents: list[gtypes.Content],
        tools: list[ToolDefinition] | None,
        max_tokens: int | None,
        *,
        method: str,
        schema_name: str | None = None,
    ) -> None:
        msg_count = len(contents)
        last_role = contents[-1].role if contents else "?"
        preview_parts = contents[-1].parts if contents else []
        preview = ""
        for part in preview_parts:
            t = getattr(part, "text", None)
            if isinstance(t, str) and t:
                preview = t[:400].replace("\n", " ")
                break
        logger.info(
            "LLM %s → %s | session=%s | %d msgs | %d tools | max_tokens=%s | schema=%s | last=[%s] %s",
            method,
            self._model,
            self.session_id or "-",
            msg_count,
            len(tools) if tools else 0,
            max_tokens or self._config.max_tokens,
            schema_name or "-",
            last_role,
            preview,
        )

    @staticmethod
    def _convert_api_error(error: Exception) -> ProviderError:
        """Translate a google-genai APIError to our internal error hierarchy."""
        message = str(error)
        status = getattr(error, "code", None) or getattr(error, "status_code", None)
        if isinstance(status, str):
            try:
                status = int(status)
            except ValueError:
                status = None

        if status == 401 or status == 403:
            return AuthenticationError(message)
        if status == 402:
            return BillingError(message)
        if status == 429:
            return RateLimitError(message, retry_after=5.0)
        if status == 404:
            return ModelNotFoundError(message)
        if status == 400:
            lower = message.lower()
            if any(
                term in lower
                for term in ("context", "token", "too long", "too large", "exceeds")
            ):
                return ContextOverflowError(message)
            return ProviderError(message, status=status, retryable=False)
        if isinstance(status, int) and status >= 500:
            return ProviderError(message, status=status, retryable=True)
        return ProviderError(message, status=status, retryable=False)


def _still_for_gemini(raw: bytes, media_type: str) -> tuple[bytes, str]:
    """A GIF as its first frame in PNG. Gemini reads PNG, JPEG, WebP, HEIC and
    HEIF; generate_image and view_image can both put a GIF in a transcript."""
    if media_type != "image/gif":
        return raw, media_type
    import io  # noqa: PLC0415

    from PIL import Image  # noqa: PLC0415

    try:
        with Image.open(io.BytesIO(raw)) as image:
            buffer = io.BytesIO()
            image.convert("RGBA").save(buffer, format="PNG")
    except Exception:  # noqa: BLE001
        return raw, media_type
    return buffer.getvalue(), "image/png"


def _content_blocks_to_text(content: str | list[ContentBlock]) -> str:
    """Flatten tool-result blocks for the function-response payload."""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, TextBlock):
            parts.append(block.text)
        elif isinstance(block, ImageBlock):
            parts.append(f"[Image: {block.media_type}]")
        elif isinstance(block, DocumentBlock):
            parts.append(f"[Document: {block.media_type}]")
    return "\n".join(parts)


def create_google_provider(
    api_key: str | None = None,
    model: str = "gemini-3.1-pro-preview",
    **kwargs: Any,
) -> GoogleProvider:
    """Convenience function to create a Google Gemini provider."""
    config = GoogleConfig(api_key=api_key, model=model, **kwargs)
    return GoogleProvider(config)
