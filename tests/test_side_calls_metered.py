"""Model calls the bridge makes beside the runner count in the session's cost.

The skill review sends the whole conversation through the session's own
provider, and its cost reached no total: not the session's, not the
metrics' rows, not a scheduled run's. One session ran six such reviews and
has no row for any of them. The goal judge, its synthesis and calibrator
calls, and the session-title call were also never reported.
"""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from engine.providers import StructuredResponse
from engine.session import Session
from engine.types import APIUsage


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


async def test_the_skill_review_call_is_metered_into_the_session_and_its_turn(tmp_path, monkeypatch):
    import engine.providers as providers
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    monkeypatch.setattr(providers, "compute_cost", lambda _model, **kw: kw["cache_write_tokens"] / 10_000)
    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession("test-review", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                          reasoning_level="auto", coordination_strategy="bus", state=state)
    sess._bridge_loop = asyncio.get_running_loop()
    sess.session = Session.create(system_prompt="t", session_id=sess.id)
    sess.session.add_user_message("hello")
    sess.current_turn_id = "turn-7"

    class _Provider:
        model = "claude-sonnet-5-5"

        async def complete_structured(self, **_kw):
            return StructuredResponse(
                data={"decisions": []},
                usage=APIUsage(input_tokens=5, output_tokens=40, cache_write_tokens=341_000),
            )

    sess.runner = SimpleNamespace(provider=_Provider(), fallback_chain=None)
    sess.skill_store = object()
    sess._should_run_skill_maintenance = lambda _tokens: True
    emitted: list[dict] = []

    with patch("bridge.freyja_bridge.emit", side_effect=emitted.append):
        await sess._run_skill_maintenance(341_000)
        for _ in range(3):
            await asyncio.sleep(0)

    metrics = [e for e in emitted if e.get("type") == "llm_call_metric"]
    assert [(m["callKind"], m["turnId"], m["cacheWriteTokens"]) for m in metrics] == [
        ("skill_maintenance", "turn-7", 341_000),
    ]
    assert sess.cumulative_cost == pytest.approx(34.1)


async def test_the_skill_outcome_classifier_call_reports_its_usage(monkeypatch):
    # The classifier builds its own provider per load; its calls reached no
    # total. The session's watcher now passes a meter through.
    import bridge.freyja_bridge as fb
    from bridge.knowledge.learning import outcome_classifier

    class _Provider:
        async def complete_structured(self, **_kw):
            return StructuredResponse(
                data={"category": "clean", "evidence": "ok"},
                usage=APIUsage(input_tokens=900, output_tokens=30),
            )

    monkeypatch.setattr(fb, "build_provider", lambda *_a, **_k: _Provider())
    seen: list[tuple] = []
    result = await outcome_classifier.classify(
        skill_name="release-ops", skill_body="# Steps", post_load_window="user: hi",
        on_usage=lambda model, response, started: seen.append((model, response.usage.input_tokens)),
    )
    assert result is not None
    assert seen == [(outcome_classifier._classifier_model(), 900)]
