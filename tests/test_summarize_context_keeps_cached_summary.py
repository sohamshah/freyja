"""A cheap summarize_context scope leaves an earlier compaction's summary alone.

The summary leads every request after its compaction, so the provider has it
cached. preserve_facts on tool_results_only used to append the facts to that
summary, and the next request read only the system prompt and tools from the
cache. The facts go to the action ledger instead.
"""

from __future__ import annotations

import pytest

from bridge.tools.summarize_context_tool import SummarizeContextTool
from engine.compaction import SummaryCompaction
from engine.session import Session
from engine.types import Message, ToolCall

RESULT = "".join(f"line {i} of the output\n" for i in range(400))
SUMMARY = "## 1. Primary Request and Intent\nThe earlier work."


@pytest.fixture(autouse=True)
def _home(monkeypatch, tmp_path):
    # The truncator's directory is read from HOME when it is built.
    monkeypatch.setenv("HOME", str(tmp_path))


class _Provider:
    name = "openai"
    model_id = "gpt-6.2-astra"
    context_window = 1_050_000


async def test_preserve_facts_on_a_prune_go_to_the_ledger_not_the_summary():
    session = Session.create(system_prompt="t")
    session.add_user_message("earlier work")
    first_kept = session.add_user_message("look around")
    session.transcript.append_compaction(SUMMARY, first_kept, 1000)
    call = ToolCall(id="c1", name="bash", arguments={})
    session.transcript.append_message(Message(role="assistant", content="", tool_calls=[call]))
    session.transcript.append_message(Message(role="tool_result", content=RESULT, tool_call_id="c1"))
    before = session.get_messages()[0].content
    ledger: list[str] = []
    tool = SummarizeContextTool(
        get_session=lambda: session, get_provider=_Provider,
        get_compactor=SummaryCompaction, on_pinned_facts=ledger.append,
    )

    result = await tool.execute(
        "sc1", {"scope": "tool_results_only", "preserve_facts": ["deploy target is staging"]},
    )

    assert not result.is_error, result.content
    assert session.get_messages()[-1].content != RESULT  # the prune ran
    assert session.get_messages()[0].content == before
    assert ledger == ["deploy target is staging"]
