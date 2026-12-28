"""The threshold for a compaction is a fraction of the EFFECTIVE window: the
context window minus the output reserved for the reply, since the provider
rejects a request whose input plus max_tokens exceeds the window.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from engine.compaction import CompactionResult
from engine.session import Session
from engine.types import AgentConfig


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


class _Provider:
    name = "anthropic"
    model_id = "claude-sonnet-5-5"
    context_window = 100_000


class _Compactor:
    prompt_source = None

    def compact(self, transcript, provider, **_kw):
        return CompactionResult(success=False, summary=None, tokens_before=0, tokens_after=0,
                                error="test stub")


def test_the_sync_runner_reads_pressure_against_the_usable_window():
    # The old synchronous AgentRunner checks pressure after each call. 40k is
    # 80% of the 50k usable but 40% of the raw 100k window.
    from engine.providers import APIUsage, ProviderResponse
    from engine.runner import AgentRunner

    class _SyncProvider(_Provider):
        def complete(self, **_kw):
            return ProviderResponse(content="done", stop_reason="end_turn", usage=APIUsage(input_tokens=40_000))

    compacted = []

    class _CountingCompactor(_Compactor):
        def compact(self, transcript, provider, **kw):
            compacted.append(True)
            return super().compact(transcript, provider, **kw)

    runner = AgentRunner(_SyncProvider(), config=AgentConfig(max_tokens_per_turn=50_000),
                         compaction_strategy=_CountingCompactor())

    runner.run(Session.create(system_prompt="t"), "a task")

    assert compacted == [True]


def test_the_sync_runner_reports_its_summary_calls():
    # The sync runner's compaction forwards the summarizer's calls to
    # self.on_llm_call, which it never set: the AttributeError was logged
    # inside the compactor's hook and the call never reported.
    from engine.providers import APIUsage, ProviderResponse
    from engine.runner import AgentRunner

    class _SyncProvider(_Provider):
        def complete(self, **_kw):
            return ProviderResponse(content="done", stop_reason="end_turn", usage=APIUsage(input_tokens=40_000))

    class _ReportingCompactor(_Compactor):
        def compact(self, transcript, provider, *, on_summarizer_call=None, **kw):
            on_summarizer_call({"call_kind": "summarizer", "model": "claude-sonnet-5-5", "output_tokens": 900})
            return super().compact(transcript, provider, **kw)

    calls: list[dict] = []
    runner = AgentRunner(_SyncProvider(), config=AgentConfig(max_tokens_per_turn=50_000),
                         compaction_strategy=_ReportingCompactor(), on_llm_call=calls.append)

    runner.run(Session.create(system_prompt="t"), "a task")

    assert [(c["call_kind"], c["output_tokens"]) for c in calls] == [("summarizer", 900)]
