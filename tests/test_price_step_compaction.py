"""A model that bills long prompts at a higher card compacts before the step.

GPT-6.x bills a whole call at 2x input and 1.5x output once its prompt passes
272k, on a 1.05M window. The runtime compacted at 70% of the window (about
735k), so a long session ran most of its calls past the step: in one, 359 of
899 calls, $567 of $855, half of it the higher card alone.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from engine.compaction import CompactionResult
from engine.providers import APIUsage, ProviderResponse, ToolCallResponse
from engine.runner import AsyncAgentRunner
from engine.session import Session
from engine.tools import ToolDefinition, ToolRegistry, ToolResult
from engine.types import AgentConfig

WINDOW = 1_050_000
RESERVED = 128_000


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def _end(input_tokens: int) -> ProviderResponse:
    return ProviderResponse(content="done", stop_reason="end_turn",
                            usage=APIUsage(input_tokens=input_tokens))


def _tools(call_id: str, input_tokens: int) -> ProviderResponse:
    return ProviderResponse(
        content="", stop_reason="tool_use", usage=APIUsage(input_tokens=input_tokens),
        tool_calls=[ToolCallResponse(id=call_id, name="read", arguments={})],
    )


class _Provider:
    name = "openai"
    context_window = WINDOW

    def __init__(self, model_id, steps):
        self.model_id = model_id
        self.steps = list(steps)

    async def stream_to_response(self, **_kw):
        return self.steps.pop(0)


class _ReadTool:
    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(name="read", description="read a file", summary="read")

    async def execute(self, call_id: str, arguments: dict) -> ToolResult:
        return ToolResult(call_id=call_id, content="contents", is_error=False)


class _Compactor:
    """Reports a compaction from 250k to 100k without touching the transcript."""

    prompt_source = None

    def __init__(self):
        self.calls = 0

    def compact(self, transcript, provider, **_kw):
        self.calls += 1
        return CompactionResult(success=True, summary="We read the files.", tokens_before=250_000,
                                tokens_after=100_000)


async def _second_turn_compactions(model_id, steps) -> int:
    """The first turn ends at 260k measured, 28% of the usable window. Returns
    how many times the second turn compacted."""
    compactor = _Compactor()
    registry = ToolRegistry()
    registry.register(_ReadTool())
    runner = AsyncAgentRunner(_Provider(model_id, [_end(260_000), *steps]),
                              config=AgentConfig(max_tokens_per_turn=RESERVED),
                              tool_registry=registry, compaction_strategy=compactor)
    session = Session.create(system_prompt="t")
    await runner.run(session, "first task")
    assert compactor.calls == 0

    await runner.run(session, "second task")
    return compactor.calls


@pytest.mark.parametrize(("model_id", "compactions"), [
    ("gpt-6.2-astra", 1),
    ("gpt-6.2-astra-ultrafast", 1),  # a speed tier has its base model's step
    ("claude-opus-5-5", 0),  # no step: the window's 70% still decides
])
async def test_a_prompt_near_the_price_step_compacts_first(model_id, compactions):
    assert await _second_turn_compactions(model_id, [_end(110_000)]) == compactions


async def test_a_compaction_that_leaves_the_prompt_past_the_step_is_not_repeated():
    # The compaction keeps a long turn's tail, and the next call still
    # measures 258k: compacting again would only rewrite the cache.
    steps = [_tools("c1", 258_000), _tools("c2", 259_000), _end(260_000)]
    assert await _second_turn_compactions("gpt-6.2-astra", steps) == 1


async def test_after_a_compaction_that_left_the_prompt_past_the_step_the_tag_says_so():
    # The tag said "the runtime compacts the history before its next
    # request", which it does not do again this turn.
    from bridge.freyja_bridge import _build_pressure_tag

    tags: list[str] = []

    class _TaggedRead(_ReadTool):
        async def execute(self, call_id: str, arguments: dict) -> ToolResult:
            tags.append(_build_pressure_tag(runner))
            return await super().execute(call_id, arguments)

    registry = ToolRegistry()
    registry.register(_TaggedRead())
    steps = [_end(260_000), _tools("c1", 258_000), _tools("c2", 259_000), _end(260_000)]
    runner = AsyncAgentRunner(_Provider("gpt-6.2-astra", steps),
                              config=AgentConfig(max_tokens_per_turn=RESERVED),
                              tool_registry=registry, compaction_strategy=_Compactor())
    session = Session.create(system_prompt="t")
    await runner.run(session, "first task")

    await runner.run(session, "second task")

    assert len(tags) == 2
    for tag in tags:
        assert "compaction this turn could not bring the prompt under 244,800 tokens" in tag
        assert "before its next request" not in tag
