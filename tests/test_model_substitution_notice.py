"""The chat says when a model other than the chosen one answered.

Anthropic's server-side refusal fallback (REFUSAL_FALLBACK_TARGETS) retries a
declined request on an older model and then keeps serving the thread there.
Both were log-only: a turn sent to Opus 5.6 could come back from Opus 5.5 —
different knowledge, different price — with nothing in the transcript to say
so. The provider now marks the response and the bridge says it once.
"""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from engine.anthropic_provider import AnthropicConfig, AnthropicProvider


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-dummy")
    monkeypatch.setenv("HOME", str(tmp_path))
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def _response(*, model: str, blocks: list) -> SimpleNamespace:
    return SimpleNamespace(
        content=blocks,
        stop_reason="end_turn",
        model=model,
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )


_TEXT = SimpleNamespace(type="text", text="answered")


def test_a_refusal_fallback_names_the_model_that_answered():
    provider = AnthropicProvider(AnthropicConfig(model="claude-opus-5-6"))
    switch = SimpleNamespace(**{
        "type": "fallback",
        "from": {"model": "claude-opus-5-6"},
        "to": {"model": "claude-opus-5-5"},
    })
    parsed = provider._parse_response(
        _response(model="claude-opus-5-5", blocks=[switch, _TEXT])
    )
    assert parsed.served_by == "claude-opus-5-5"


def test_sticky_routing_to_another_model_is_marked_too():
    """No fallback block: the API served the whole turn on the fallback
    model, and the response's model id is the only signal."""
    provider = AnthropicProvider(AnthropicConfig(model="claude-sonnet-5-6"))
    parsed = provider._parse_response(
        _response(model="claude-sonnet-5-5", blocks=[_TEXT])
    )
    assert parsed.served_by == "claude-sonnet-5-5"


def test_the_requested_model_answering_is_not_a_substitution():
    """Including a dated id, which the API may return for the same model."""
    provider = AnthropicProvider(AnthropicConfig(model="claude-opus-5-6"))
    for served in ("claude-opus-5-6", "claude-opus-5-6-20261221"):
        parsed = provider._parse_response(_response(model=served, blocks=[_TEXT]))
        assert parsed.served_by is None, served


async def test_the_chat_is_told_once_per_substitution(tmp_path):
    import bridge.freyja_bridge as fb
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-opus-5-6")
    sess = _BridgeSession("test-served-by", workspace=str(tmp_path),
                          model_id="claude-opus-5-6", reasoning_level="auto",
                          coordination_strategy="bus", state=state)
    sess._bridge_loop = asyncio.get_running_loop()
    call = {"provider": "anthropic", "model": "claude-opus-5-6",
            "input_tokens": 10, "output_tokens": 5}

    with patch.object(fb, "emit") as emit:
        sess._on_llm_call({**call, "served_by": "claude-opus-5-5"})
        # Sticky routing re-serves every later turn on the same model; the
        # operator does not need telling again.
        sess._on_llm_call({**call, "served_by": "claude-opus-5-5"})
        notices = [c.args[0] for c in emit.call_args_list
                   if c.args and c.args[0].get("subtype") == "model_substituted"]
        assert len(notices) == 1
        assert notices[0]["details"]["chatVisible"] is True
        assert notices[0]["details"]["servedBy"] == "claude-opus-5-5"
        assert "claude-opus-5-5 answered this turn" in notices[0]["message"]

        # A turn that reached the model asked for says nothing at all.
        emit.reset_mock()
        sess._on_llm_call(call)
        assert not [c for c in emit.call_args_list
                    if c.args and c.args[0].get("subtype") == "model_substituted"]

        # A different pair is news again.
        sess._on_llm_call({**call, "served_by": "claude-opus-4-8"})
        again = [c.args[0] for c in emit.call_args_list
                 if c.args and c.args[0].get("subtype") == "model_substituted"]
        assert len(again) == 1 and again[0]["details"]["servedBy"] == "claude-opus-4-8"
