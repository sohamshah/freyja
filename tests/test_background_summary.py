"""A summary is written while the agent goes on.

On 2026-12-29 an agent stood still for 103 of 251 active minutes while its
summaries were written. The runner now starts one after a reply, sends the
next requests with the full history, and puts the summary in before the first
request after it is there. A request waits only when it may not fit.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from engine.compaction import SummaryCompaction
from engine.providers import APIUsage, ProviderResponse, ToolCallResponse
from engine.runner import AsyncAgentRunner
from engine.session import Session
from engine.tools import ToolDefinition, ToolRegistry, ToolResult
from engine.types import AgentConfig

WINDOW = 100_000  # 50k usable with the 50k output reserve
DUE = 38_000  # 76%: a summary is due, and a request still fits
NEARLY_FULL = 44_000  # 88%: the next request waits


def _tools(call_id: str, size: int, name: str = "read", **arguments) -> ProviderResponse:
    return ProviderResponse(
        content="", stop_reason="tool_use", usage=APIUsage(input_tokens=size),
        tool_calls=[ToolCallResponse(id=call_id, name=name, arguments=arguments or {"n": call_id})],
    )


def _end(text: str, size: int) -> ProviderResponse:
    return ProviderResponse(content=text, stop_reason="end_turn", usage=APIUsage(input_tokens=size))


class _Provider:
    """Plays back the agent's calls. A summary call blocks its thread until
    ``release`` is set."""

    name = "fake"
    model_id = "fake"
    context_window = WINDOW

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests: list[str] = []
        self.release = threading.Event()
        self.summaries = 0
        self.fail = False

    async def stream_to_response(self, *, messages, **_kw):
        self.requests.append("\n".join(m.get_text() for m in messages))
        step = self.steps.pop(0)
        return await step() if callable(step) else step

    def complete(self, messages, **_kw):
        self.summaries += 1
        self.release.wait(5)
        if self.fail:
            raise RuntimeError("the summary call failed")
        return ProviderResponse(content="<summary>We read c1.</summary>", stop_reason="end_turn",
                                usage=APIUsage(input_tokens=40, output_tokens=50))


class _Read:
    definition = ToolDefinition(name="read", description="read a file", summary="read")

    async def execute(self, call_id: str, arguments: dict) -> ToolResult:
        return ToolResult(call_id=call_id, content=f"result of {call_id}\n" + "line of output\n" * 1_000)


def _start(steps, **kw):
    events: list = []

    async def on_event(event):
        events.append(event)

    provider = _Provider(steps)
    registry = ToolRegistry()
    registry.register(_Read())
    runner = AsyncAgentRunner(provider, config=AgentConfig(), tool_registry=registry,
                              compaction_strategy=SummaryCompaction(), on_system_event=on_event, **kw)
    return runner, provider, Session.create(system_prompt="t"), events


def _compactions(events) -> list[str]:
    return [e.type.removeprefix("compaction_") for e in events if e.type.startswith("compaction_")]


async def _until(true) -> None:
    async with asyncio.timeout(5):
        while not true():
            await asyncio.sleep(0.005)


async def test_the_agent_goes_on_while_its_summary_is_written():
    async def the_summary_arrives():
        provider.release.set()
        await _until(lambda: runner._pending.work.done())
        return _tools("c5", DUE)

    runner, provider, session, events = _start([
        _tools("c1", 1_000), _tools("c2", DUE), _tools("c3", DUE), _tools("c4", DUE),
        the_summary_arrives, _end("done", 5_000),
    ])

    result = await runner.run(session, "the task")

    assert result.success
    assert _compactions(events) == ["start", "complete"]
    # Three requests went out with the full history while it was written.
    assert all("result of c1" in r for r in provider.requests[2:5])
    last = provider.requests[5]
    assert "We read c1." in last and "result of c1" not in last
    # What happened meanwhile is all there, word for word, and in order.
    assert [last.index(f"result of c{n}") for n in (3, 4, 5)] == sorted(
        last.index(f"result of c{n}") for n in (3, 4, 5))


async def test_a_request_that_may_not_fit_waits_and_a_stop_ends_the_wait():
    runner, provider, session, events = _start(
        [_tools("c1", 1_000), _tools("c2", 1_000), _tools("c3", NEARLY_FULL), _end("next", 5_000)],
        keep_cache_warm=True,
    )
    turn = asyncio.create_task(runner.run(session, "the task"))
    await _until(lambda: "waiting" in _compactions(events))
    assert len(provider.requests) == 3

    turn.cancel()
    # At once: the thread is still in its summary call.
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 1)
    assert not provider.release.is_set()

    # The summary is not lost: it goes in between turns, and the bridge saves.
    provider.release.set()
    await _until(lambda: "complete" in _compactions(events))
    assert session.transcript.entries[0].is_compaction
    runner.stop_keeping_cache()


async def test_a_summary_that_comes_during_the_last_reply_goes_in_after_the_turn():
    async def the_summary_arrives():
        provider.release.set()
        await _until(lambda: runner._pending.work.done())
        return _end("done", DUE)

    runner, provider, session, events = _start(
        [_tools("c1", 1_000), _tools("c2", 1_000), _tools("c3", DUE), the_summary_arrives], keep_cache_warm=True)

    assert (await runner.run(session, "the task")).success
    runner.stop_keeping_cache()

    # Without a next message, a restart would have lost it.
    await _until(lambda: "complete" in _compactions(events))
    assert session.transcript.entries[0].is_compaction


async def test_a_summary_of_messages_that_changed_meanwhile_is_not_used():
    async def the_user_goes_back():
        session.transcript.remove_entries([session.transcript.entries[1].id, session.transcript.entries[2].id])
        provider.release.set()
        await _until(lambda: runner._pending.work.done())
        return _tools("c4", 1_000)

    runner, provider, session, events = _start([
        _tools("c1", 1_000), _tools("c2", 1_000), _tools("c3", DUE), the_user_goes_back, _end("done", 1_000),
    ])

    assert (await runner.run(session, "the task")).success

    assert _compactions(events) == ["start", "skipped"]
    assert not any(e.is_compaction for e in session.transcript.entries)
    assert "result of c2" in provider.requests[-1]


async def test_after_a_failed_summary_the_next_waits_for_the_context_to_grow():
    steps = [_tools("c1", 1_000)] + [_tools(f"c{n}", DUE + n) for n in range(2, 8)]
    runner, provider, session, events = _start(steps + [_tools("c8", DUE + 4_000), _end("done", DUE)])
    provider.fail = True
    provider.release.set()
    # Each step gives the failed call time to come back.
    provider.steps = [(lambda step: lambda: _after_a_moment(step))(s) for s in provider.steps]

    assert (await runner.run(session, "the task")).success

    # One at 76%, and one when the context had grown by 3% of the window.
    assert _compactions(events).count("start") == 2


async def _after_a_moment(step):
    await asyncio.sleep(0.03)
    return step


async def test_the_agents_own_summarize_context_returns_at_once_and_keeps_its_facts():
    from bridge.tools.summarize_context_tool import SummarizeContextTool

    async def the_summary_arrives():
        assert "Go on with your work" in provider.requests[-1]
        provider.release.set()
        await _until(lambda: runner._pending.work.done())
        return _tools("c4", 1_000)

    runner, provider, session, events = _start([
        _tools("c1", 1_000), _tools("c2", 1_000), _tools("c3", 1_000),
        _tools("s1", 1_000, name="summarize_context", scope="all", preserve_facts=["port 8791"]),
        the_summary_arrives, _end("done", 1_000),
    ])
    runner.tool_registry.register(SummarizeContextTool(
        get_session=lambda: session, get_provider=lambda: provider, get_compactor=lambda: runner.compaction,
    ))

    assert (await runner.run(session, "the task")).success

    assert _compactions(events) == ["start", "complete"]
    last = provider.requests[-1]
    assert "We read c1." in last and "port 8791" in last and "result of c1" not in last
