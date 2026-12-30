"""What a compaction keeps, and where it cuts.

Until 2026-12-28 a compaction kept everything from the newest user message on,
so in a turn that ran for hours it freed nothing, and what it removed was only
in the summary: 9% of the user's messages came through word for word.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from engine.compaction import SummaryCompaction
from engine.providers import APIUsage, ContextOverflowError, MediaLimits, ProviderResponse
from engine.runner import AsyncAgentRunner
from engine.session import Session, TranscriptManager
from engine.types import AgentConfig, ImageBlock, Message, TextBlock, ToolCall

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


class _Summarizer:
    name = "anthropic"
    model_id = "claude-sonnet-5-5"
    context_window = 200_000

    def complete(self, *_a, **_k):
        return ProviderResponse(content="<summary>We read the files.</summary>", usage=APIUsage())


def _step(tm: TranscriptManager, i: int, *, name="read_file", arguments=None, result=None):
    call = ToolCall(id=f"c{i}", name=name, arguments=arguments or {"path": f"/src/{i}.py"})
    tm.append_message(Message(role="assistant", content="", tool_calls=[call]))
    tm.append_message(Message(role="tool_result", tool_call_id=call.id, content=result or f"r{i} " + "zip " * 1_000))


def _compact(tm: TranscriptManager, **kw) -> str:
    """Compact, and return the text of the note after it."""
    result = SummaryCompaction(**kw).compact(tm, _Summarizer())
    assert result.success, result.error
    return next(e.message.get_text() for e in tm.entries if e.is_note)


def test_a_long_turn_is_cut_between_its_steps_and_the_request_is_kept_exactly():
    tm = TranscriptManager()
    asked = "Port the parser.\n\n  Keep `--strict` OFF, and <b>never</b> touch /etc."
    tm.append_message(Message(role="user", content=[
        TextBlock(text=asked), TextBlock(text="<system-reminder>the date is Monday</system-reminder>"),
    ]))
    for i in range(20):
        _step(tm, i)
    before = tm.estimate_tokens()

    note = _compact(tm)

    messages = tm.get_messages()
    assert tm.estimate_tokens() < before * 0.4
    assert asked in note and "the date is Monday" not in note
    # The newest steps are as they were, each call with its result, and the
    # summary is followed by a step of the agent's, never by a lone result.
    assert messages[1].role == "assistant"
    kept = [m for m in messages if m.role == "tool_result"]
    assert kept and kept[-1].get_text().startswith("r19 ")
    assert {m.tool_call_id for m in kept} == {c.id for m in messages for c in m.tool_calls or []}


def test_everything_carried_survives_a_second_compaction_and_a_restart():
    tm = TranscriptManager()
    said = ["build the site", "no, blue. The key is in /k.pem", "and ship it on Friday"]
    for turn, text in enumerate(said):
        tm.append_message(Message(role="user", content=text))
        for i in range(8):
            _step(tm, turn * 10 + i)
        if turn == 0:
            _step(tm, 100, name="load_skill", arguments={"name": "deploys"})
            _step(tm, 101, name="screenshot", result=[ImageBlock.from_base64(PNG, "image/png")])
        tm.append_message(Message(role="assistant", content=f"done {turn}"))
        if turn:
            note = _compact(tm)
        # What a restart does: the note stays the runtime's, not the user's.
        tm = TranscriptManager.from_dict(json.loads(json.dumps(tm.to_dict())))
        assert not tm.place_note(), "the note is in the transcript once"

    assert [note.count(text) for text in said] == [1, 1, 1]
    assert note.index(said[0]) < note.index(said[1]) < note.index(said[2])
    assert "deploys" in note
    path = next(line for line in note.splitlines() if "/media/images/" in line).split(" · ")[0].removeprefix("- ")
    with open(path, "rb") as f:
        assert f.read(4) == b"\x89PNG"


def test_the_note_waits_for_open_tool_calls_and_comes_back_after_a_rewind():
    tm = TranscriptManager()
    tm.append_message(Message(role="user", content="read it all"))
    for i in range(12):
        _step(tm, i)
    # The agent asked for the compaction: its call has no result yet.
    call = ToolCall(id="sc", name="summarize_context", arguments={})
    tm.append_message(Message(role="assistant", content="", tool_calls=[call]))
    assert SummaryCompaction().compact(tm, _Summarizer()).success
    assert not any(e.is_note for e in tm.entries)
    tm.append_message(Message(role="tool_result", tool_call_id="sc", content="done"))
    tm.append_message(Message(role="user", content="and now?"))
    assert tm.place_note()
    assert [m.get_text()[:8] for m in tm.get_messages()[-3:]] == ["done", "<system-", "and now?"]

    # The user goes back to a step before the note: it is put in again.
    note = next(e for e in tm.entries if e.is_note)
    first_step = tm.entries[2]
    tm.branch_from(first_step.id)
    assert not any(e.is_note for e in tm.entries)
    assert tm.place_note()
    assert next(e for e in tm.entries if e.is_note).message.get_text() == note.message.get_text()


async def test_a_request_near_the_providers_image_limit_is_compacted_not_pruned():
    # Screenshots past the newest 4 were taken out of history while the agent
    # still worked with them. Now only a summary removes any.
    events: list = []
    provider = SimpleNamespace(
        name="fake", model_id="fake", context_window=1_000_000, media_limits=MediaLimits(images=20),
        complete=_Summarizer().complete,
    )
    runner = AsyncAgentRunner(provider, config=AgentConfig(), compaction_strategy=SummaryCompaction(),
                              on_system_event=events.append)
    session = Session.create(system_prompt="t")
    session.add_user_message("watch the page")

    def look(n):
        for _ in range(n):
            i = len(session.transcript.entries)
            _step(session.transcript, i, name="screenshot", result=[
                TextBlock(text="zip " * 1_000), ImageBlock.from_base64(PNG, "image/png")])

    from engine.runner import RunnerContext

    look(18)
    ctx = RunnerContext()
    await runner._start_summary_if_due(session, ctx)
    await runner._ensure_context_room(session, ctx)
    assert session.transcript.count_images() == 18 and not events
    look(1)
    await runner._start_summary_if_due(session, ctx)
    assert [e.type for e in events] == ["compaction_start"]
    # Under the limit the next request keeps all of them and does not wait.
    assert session.transcript.count_images() == 19
    look(3)
    await runner._ensure_context_room(session, ctx)
    assert events[-1].type == "compaction_complete"
    assert 3 < session.transcript.count_images() < 13


def test_a_failed_summary_never_costs_the_one_before_it():
    tm = TranscriptManager()
    tm.append_message(Message(role="user", content="read them all"))
    for i in range(12):
        _step(tm, i)
    _compact(tm)
    for i in range(12, 24):
        _step(tm, i)
    before = tm.get_messages()

    class _Fails(_Summarizer):
        def __init__(self, error):
            self.error = error

        def complete(self, *_a, **_k):
            raise self.error

    # A next try can work: a slow call, a reply that ran out of room.
    for error in (TimeoutError("exceeded 619s (319,404 tokens)"), ValueError("no summary (stop reason: max_tokens)")):
        assert not SummaryCompaction().compact(tm, _Fails(error)).success
        assert tm.get_messages() == before

    # No model can read it: a list takes the place of the removed messages,
    # and the summary before it stays.
    result = SummaryCompaction().compact(tm, _Fails(ContextOverflowError("prompt is too long")))
    assert result.success and "We read the files." in result.summary


def test_a_second_reading_adds_what_the_summary_left_out_and_never_costs_the_summary(monkeypatch):
    import threading

    import engine.compaction as compaction
    from engine.compaction import PromptPrefix

    never = threading.Event()

    class Provider(_Summarizer):
        def __init__(self, second):
            self.second, self.calls = second, []

        def complete(self, messages, **_k):
            self.calls.append(messages)
            if len(self.calls) == 1:
                return super().complete()
            return self.second()

    def run(second):
        tm = TranscriptManager()
        tm.append_message(Message(role="user", content="go"))
        for i in range(40):
            _step(tm, i)
        provider = Provider(second)
        compactor = SummaryCompaction()
        compactor.prompt_source = lambda t: PromptPrefix(
            provider=provider, system_prompt="s", tools=None, messages=t.get_messages(),
            thinking=None, max_tokens=50_000,
        )
        calls: list = []
        result = compactor.compact(tm, provider, on_summarizer_call=calls.append)
        assert result.success and result.summary == "We read the files."
        return provider, calls, result.note

    found = ProviderResponse(content="<missing>- The port is 8765.</missing>", usage=APIUsage(output_tokens=7))
    provider, calls, note = run(lambda: found)
    assert "- The port is 8765." in note
    assert [c["call_kind"] for c in calls] == ["summarizer", "summary_check"]
    # It reads what the summary was written from. With less in view it called
    # the newest steps "not done", and the agent stopped there.
    *written_from, _ = provider.calls[0]
    *checked_from, asked = provider.calls[1]
    assert [m.get_text() for m in checked_from] == [m.get_text() for m in written_from]
    assert "We read the files." in asked.get_text() and "(from " in asked.get_text()

    monkeypatch.setattr(compaction, "SUMMARY_CHECK_TIMEOUT_S", 0.05)
    try:
        _, _, late = run(never.wait)
    finally:
        never.set()
    assert "go" in late and "8765" not in late
