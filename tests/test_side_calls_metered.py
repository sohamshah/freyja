"""Model calls the bridge makes beside the runner count in the session's cost.

The skill review sends the whole conversation through the session's own
provider, and its cost reached no total: not the session's, not the
metrics' rows, not a scheduled run's. One session ran six such reviews and
has no row for any of them. The goal judge, its synthesis and calibrator
calls, and the session-title call were also never reported.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from engine.providers import StructuredResponse
from engine.types import APIUsage


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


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
