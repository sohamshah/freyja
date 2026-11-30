"""summarize_context declines a small prune of a cached prompt at low pressure.

Any change to history makes the next request write the whole prompt to the
cache again. An agent pruned tool results right after its turn's first call,
nine times in one session at 10-31% pressure, once to free 62 tokens: each
prune paid a full cache rewrite for little room.
"""

from __future__ import annotations

import pytest

from bridge.tools.summarize_context_tool import SummarizeContextTool
from engine.session import Session
from engine.types import Message, ToolCall

NOTES = "one line of the notes\n" * 3000
RESULT = "".join(f"line {i} of the output\n" for i in range(400))


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    # The truncator's directory is read from HOME when it is built.
    monkeypatch.setenv("HOME", str(tmp_path))


class _Provider:
    name = "anthropic"
    model_id = "claude-sonnet-5-5"
    context_window = 100_000


class _Compactor:
    """``prompt_source`` answers whether the last prompt is still cached."""

    def __init__(self, cached: bool):
        self.prompt_source = (lambda _transcript: object()) if cached else None


@pytest.mark.parametrize("cached", [True, False])
async def test_a_small_prune_runs_only_once_the_cache_is_cold(cached):
    # The one result is about an eighth of the prompt; pressure is 20%.
    session = Session.create(system_prompt="t")
    session.add_user_message(NOTES)
    call = ToolCall(id="c1", name="bash", arguments={})
    session.transcript.append_message(Message(role="assistant", content="", tool_calls=[call]))
    session.transcript.append_message(
        Message(role="tool_result", content=RESULT, tool_call_id="c1")
    )
    tool = SummarizeContextTool(
        get_session=lambda: session, get_provider=_Provider,
        get_compactor=lambda: _Compactor(cached), get_current_pressure_pct=lambda: 20.0,
    )

    result = await tool.execute("sc1", {"scope": "tool_results_only"})

    assert not result.is_error, result.content
    kept = session.get_messages()[-1].content == RESULT
    assert kept is cached
    assert ("Nothing was changed" in result.content) is cached
