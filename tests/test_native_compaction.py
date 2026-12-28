"""Summaries written by Claude's API (beta compact-2026-09-04).

A signed summary block keeps the thinking in the steps after it. A summary we
write ourselves drops it (live probe 2026-12-28: 5 of 5 thinking blocks kept
against 0 of 5).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

from anthropic import BadRequestError

from engine.anthropic_provider import COMPACTION_BETA, AnthropicConfig, AnthropicProvider
from engine.compaction import PromptPrefix, SummaryCompaction
from engine.providers import ProviderError
from engine.session import TranscriptManager
from engine.types import Message, ThinkingConfig, ToolCall

BLOCK = {"type": "compaction", "content": "We read the files.", "signature": "sig-1"}


def _provider(monkeypatch, events) -> tuple[AnthropicProvider, list[dict]]:
    provider = AnthropicProvider(AnthropicConfig(api_key="test", model="claude-opus-5-6"))
    sent: list[dict] = []

    @contextmanager
    def create(**kwargs):
        sent.append(kwargs)
        yield SimpleNamespace(iter_lines=lambda: [f"data: {json.dumps(e)}" for e in events])

    monkeypatch.setattr(provider._client.messages, "with_streaming_response", SimpleNamespace(create=create))
    return provider, sent


def _events(block, stop_reason="end_turn"):
    return [
        {"type": "message_start", "message": {"model": "claude-opus-5-6"}},
        *([{"type": "content_block_start", "index": 0, "content_block": block}] if block else []),
        {"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {
            "iterations": [{"input_tokens": 9, "output_tokens": 50, "cache_read_input_tokens": 9_000}]}},
    ]


def _chat(steps=12) -> TranscriptManager:
    tm = TranscriptManager()
    tm.append_message(Message(role="user", content="read the files"))
    for i in range(steps):
        call = ToolCall(id=f"c{i}", name="read_file", arguments={})
        tm.append_message(Message(role="assistant", content="", tool_calls=[call]))
        tm.append_message(Message(role="tool_result", tool_call_id=call.id, content=f"r{i} " + "zip " * 1_000))
    return tm


def _compact(tm, provider):
    thinking = ThinkingConfig(enabled=True, effort="high")
    compactor = SummaryCompaction()
    compactor.prompt_source = lambda t: PromptPrefix(
        provider=provider, system_prompt="s", tools=None, messages=t.get_messages(),
        thinking=thinking, max_tokens=50_000,
    )
    return compactor.compact(tm, provider), thinking


def test_the_api_summarizes_the_removed_part_and_its_block_leads_every_later_request(monkeypatch):
    provider, sent = _provider(monkeypatch, _events(BLOCK))
    tm = _chat()
    before = provider._build_request(tm.get_messages(), system_prompt="s",
                                     thinking=ThinkingConfig(enabled=True, effort="high"))

    result, thinking = _compact(tm, provider)

    assert result.success and result.summary_signed and result.summary == BLOCK["content"]
    assert result.summarizer_cache_read_tokens == 9_000
    (asked,) = sent
    # What an earlier request sent, up to a tool result: the prompt cache has
    # it. Then the settings of that request, and room for the summary.
    n = len(asked["messages"])
    assert [m["role"] for m in asked["messages"]] == [m["role"] for m in before["messages"][:n]]
    assert asked["messages"][-1]["role"] == "user" and n < len(before["messages"])
    assert asked["output_config"] == before["output_config"]
    assert asked["extra_body"]["compaction"]["type"] == "summarize"
    assert COMPACTION_BETA in asked["extra_headers"]["anthropic-beta"]

    # Also after a restart: byte for byte, first, under the beta.
    restored = TranscriptManager.from_dict(json.loads(json.dumps(tm.to_dict())))
    request = provider._build_request(restored.get_messages(), system_prompt="s", thinking=thinking)
    first = request["messages"][0]
    assert first["role"] == "assistant"
    assert {k: v for k, v in first["content"][0].items() if k != "cache_control"} == BLOCK
    assert COMPACTION_BETA in request["extra_headers"]["anthropic-beta"]
    # A model that does not read blocks gets the text.
    older = AnthropicProvider(AnthropicConfig(api_key="test", model="claude-haiku-4-5"))
    plain = json.dumps(older._build_request(restored.get_messages(), system_prompt="s")["messages"])
    assert BLOCK["content"] in plain and "sig-1" not in plain


def test_without_a_block_from_the_api_the_model_is_asked_for_the_summary(monkeypatch):
    provider, sent = _provider(monkeypatch, _events(None, stop_reason="max_tokens"))
    asked: list = []

    def complete(messages, **_k):
        asked.append(messages[-1].get_text())
        return SimpleNamespace(content="<summary>asked</summary>", tool_calls=[], usage=None, stop_reason="end_turn")

    monkeypatch.setattr(provider, "complete", complete)
    result, _ = _compact(_chat(), provider)
    assert result.success and (result.summary, result.summary_signed) == ("asked", False)
    assert len(sent) == 1 and len(asked) == 1


def test_a_refused_block_is_sent_as_text_from_then_on():
    # Another account, or a block the API no longer accepts: without this
    # every later request of the session would be refused.
    import httpx

    provider = AnthropicProvider(AnthropicConfig(api_key="test", model="claude-opus-5-6"))
    tm = _chat(2)
    tm.append_compaction("We read the files.", first_kept_id=tm.entries[1].id, tokens_before=9,
                         block={**BLOCK, "signature": "sig-refused"})
    request = provider._build_request(tm.get_messages())
    response = httpx.Response(400, request=httpx.Request("POST", "https://x.test"))
    message = "messages.0.content.0: compaction block signature is invalid"
    error = BadRequestError(message, response=response, body={"error": {"message": message}})

    raised = provider._request_error(error, request)

    assert isinstance(raised, ProviderError) and raised.retryable
    again = json.dumps(provider._build_request(tm.get_messages())["messages"])
    assert "sig-refused" not in again and "We read the files." in again


def test_gemini_is_sent_the_summary():
    # Until 2026-12-28 the Google provider left out every system message in
    # the history, and the summary is one: after a compaction Gemini knew
    # nothing of what came before.
    from engine.google_provider import GoogleConfig, GoogleProvider

    tm = _chat(2)
    tm.append_compaction("We read the files.", first_kept_id=tm.entries[1].id, tokens_before=9)
    provider = GoogleProvider(GoogleConfig(model="gemini-4-argon", api_key="dummy-key"))
    assert "We read the files." in str(provider._convert_messages(tm.get_messages()))
