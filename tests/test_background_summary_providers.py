"""What a summary written beside the session needs from the providers that are
not Claude: time for a long reply, a second try when the provider is busy, the
prompt cache, and the reasoning of the steps that stay."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from engine import compaction
from engine.compaction import PromptPrefix, SummaryCompaction
from engine.fireworks_provider import FireworksConfig, FireworksProvider
from engine.openai_provider import OpenAIConfig, OpenAIProvider
from engine.providers import ContextOverflowError, ProviderResponse, RateLimitError
from engine.types import APIUsage, Message, ThinkingBlock, ThinkingConfig, ToolCall
from engine.zai_provider import ZaiConfig, ZaiProvider

HI = [Message(role="user", content="hi")]


class _Provider:
    """Answers each summary call with the next item of ``replies``."""

    name = "openai"

    def __init__(self, replies, model_id="gpt-6.2-sol"):
        self.model_id, self.replies, self.sent = model_id, list(replies), []

    def complete(self, messages, **_kw):
        self.sent.append(messages)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return ProviderResponse(content=reply, usage=APIUsage(), stop_reason="end_turn")


def _summarize(provider, messages, kept):
    prefix = PromptPrefix(
        provider=provider, system_prompt="s", tools=None, messages=messages, thinking=None, max_tokens=50_000,
    )
    return SummaryCompaction()._continue_for_summary(
        prefix, kept=kept, previous_summary=None, carried_before=True, actions_kept=False, stats_out=None,
        on_summarizer_call=None,
    )


def test_a_busy_provider_is_asked_again_before_the_digest_takes_over(monkeypatch):
    waits: list[float] = []
    monkeypatch.setattr(compaction.time, "sleep", waits.append)
    provider = _Provider([RateLimitError("busy", retry_after=9.0), "<summary>all of it</summary>"])
    assert "all of it" in _summarize(provider, HI, [])
    assert waits == [9.0]

    too_long = _Provider([ContextOverflowError("too long")])
    with pytest.raises(ContextOverflowError):
        _summarize(too_long, HI, [])
    assert len(too_long.sent) == 1


def test_a_summary_request_stays_under_the_long_prompt_price_when_it_can(monkeypatch):
    monkeypatch.setattr(compaction, "estimate_message_tokens", lambda m, *_: int(m.content.split()[0]))
    older = [Message(role="user", content="200000 tokens"), Message(role="assistant", content="10 tokens")]

    def sent(newer: str) -> list[list[Message]]:
        kept = [Message(role="user", content=newer)]
        provider = _Provider(["<summary>ok</summary>", "<missing></missing>"])
        messages = [*older, *kept]
        _summarize(provider, messages, kept)
        SummaryCompaction()._missing_from(
            "ok", PromptPrefix(provider, "s", None, messages, None, 50_000), kept, {}, None, saw_kept=True,
        )
        return provider.sent

    # The summary and its second reading, each followed by its instruction.
    assert [len(m) for m in sent("30000 tokens")] == [len(older) + 2] * 2, "under the step, they see everything"
    over = sent("90000 tokens")
    assert [m[:-1] for m in over] == [older, older]
    assert "newer messages" in over[0][-1].content


def _chat(provider, **usage):
    """``provider`` with a stand-in client; returns what each call was given."""
    calls: list[dict] = []
    message = SimpleNamespace(content="ok", reasoning_content=None, tool_calls=None)
    reply = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(
            prompt_tokens=1000, completion_tokens=5, completion_tokens_details=None,
            prompt_tokens_details=SimpleNamespace(cached_tokens=900),
        ),
    )
    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(
        create=lambda **kw: calls.append(kw) or reply,
    )))
    return calls


@pytest.mark.parametrize("make", [
    lambda: FireworksProvider(FireworksConfig(api_key="k", model="kimi-k3")),
    lambda: ZaiProvider(ZaiConfig(api_key="k", model="glm-5.3")),
], ids=["fireworks", "zai"])
def test_a_long_reply_gets_its_time_and_cached_tokens_are_counted_apart(make):
    provider = make()
    calls = _chat(provider)
    usage = provider.complete(HI, max_tokens=50_000).usage
    provider.complete(HI, max_tokens=500)
    assert [c["timeout"] for c in calls] == [900.0, 120.0]
    assert (usage.input_tokens, usage.cache_read_tokens) == (100, 900)


def test_a_long_openai_reply_gets_its_time():
    provider = OpenAIProvider(OpenAIConfig(api_key="k", model="gpt-6.2-sol"))
    calls: list[dict] = []

    def create(**kw):
        calls.append(kw)
        raise InterruptedError

    provider._client = SimpleNamespace(responses=SimpleNamespace(create=create))
    with pytest.raises(InterruptedError):
        provider.complete(HI, max_tokens=50_000)
    assert calls[0]["timeout"] == 900.0


@pytest.mark.parametrize("model", ["minimax-m3", "minimax-m3.1-flash"])
def test_minimax_keeps_the_reasoning_of_a_turn_when_a_note_is_added_to_it(model):
    provider = FireworksProvider(FireworksConfig(api_key="k", model=model))
    request = provider._build_request(
        [
            *HI,
            Message(
                role="assistant", content="", tool_calls=[ToolCall(id="c1", name="read", arguments={})],
                thinking_blocks=[ThinkingBlock(thinking="the code is 41")],
            ),
            Message(role="tool_result", tool_call_id="c1", content="text"),
            Message(role="user", content="<system-reminder>\na note\n</system-reminder>"),
        ],
        thinking=ThinkingConfig(enabled=True, effort="medium"),
    )
    assert request["extra_body"]["reasoning_history"] == "preserved"
    assert request["messages"][1]["reasoning_content"] == "the code is 41"
