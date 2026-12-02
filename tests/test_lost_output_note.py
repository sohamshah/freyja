"""A reply that hits the output limit with nothing returned is not the end.

Gemini drops an unfinished function call whole. When Gemini 4 Neon wrote a
long HTML document in one write_file call and ran past the 50,000-token
limit (probed live 2026-12-01), the response had no text and no tool call,
and the runner ended the turn with the file unwritten and the model unaware
of why. Now the model is told once and the run continues.
"""

from __future__ import annotations

from engine.providers import APIUsage, ProviderResponse, ToolCallResponse
from engine.runner import AsyncAgentRunner
from engine.session import Session
from engine.tools import ToolDefinition, ToolRegistry, ToolResult
from engine.types import AgentConfig


class _ScriptedProvider:
    name = "fake"
    model_id = "fake-model"
    context_window = 1_000_000

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[list] = []

    async def stream_to_response(self, *, messages, on_event=None, **_kw):
        self.requests.append(list(messages))
        return self.steps.pop(0)

    async def complete_async(self, *, messages, **_kw):
        return await self.stream_to_response(messages=messages)


class _Write:
    def __init__(self):
        self.calls = 0

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(name="write_file", description="write", summary="write")

    async def execute(self, call_id: str, arguments: dict) -> ToolResult:
        self.calls += 1
        return ToolResult(call_id=call_id, content="written", is_error=False)


def _lost() -> ProviderResponse:
    return ProviderResponse(content="", stop_reason="max_tokens", usage=APIUsage(output_tokens=50_000))


async def _run(steps):
    events = []

    async def on_system_event(ev):
        events.append(ev)

    writer = _Write()
    registry = ToolRegistry()
    registry.register(writer)
    provider = _ScriptedProvider(steps)
    runner = AsyncAgentRunner(
        provider, config=AgentConfig(), tool_registry=registry, on_system_event=on_system_event,
    )
    result = await runner.run(Session.create(system_prompt="t"), "write the doc")
    return result, provider, writer, [e for e in events if e.type == "output_truncation"]


async def test_the_model_hears_its_reply_was_lost_and_writes_in_parts():
    part = ProviderResponse(
        content="", stop_reason="tool_use", usage=APIUsage(),
        tool_calls=[ToolCallResponse(id="w1", name="write_file", arguments={"path": "a.html", "content": "<p>"})],
    )
    done = ProviderResponse(content="Done: a.html", stop_reason="end_turn", usage=APIUsage())
    result, provider, writer, notices = await _run([_lost(), part, done])

    assert result.success and writer.calls == 1
    told = "".join(str(m.content) for m in provider.requests[1])
    assert "none of it arrived" in told and "edit_file" in told
    assert len(notices) == 1


async def test_it_is_said_once_per_run_so_a_second_loss_ends_the_turn():
    result, provider, writer, notices = await _run([_lost(), _lost()])
    assert len(provider.requests) == 2 and writer.calls == 0
    assert len(notices) == 2  # the note, then the ordinary truncation notice
