"""Skill maintenance waits for high pressure or a cold cache.

It reviewed the loaded skills after any turn past 50k tokens, re-armed by
every skill load, and replaced the pruned skills with stubs: the next request
wrote the whole prompt to the cache again to free 5-10k tokens. On a 1.05M
window that happened six times in one session at 16-37% pressure, $54 of
cache rewrites.
"""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace

import pytest

from engine.providers import APIUsage, ProviderResponse
from engine.runner import AsyncAgentRunner
from engine.session import Session
from engine.types import AgentConfig


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.freyja_bridge as fb
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(fb, "emit", lambda _e: None)
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


class _Provider:
    name = "anthropic"
    model_id = "claude-sonnet-5-5"
    context_window = 1_000_000
    prompt_cache_ttl_s = 300

    def __init__(self):
        self.reviews = 0

    async def stream_to_response(self, **_kw):
        return ProviderResponse(content="done", stop_reason="end_turn",
                                usage=APIUsage(input_tokens=60_000))

    async def complete_structured(self, **_kw):
        self.reviews += 1
        return SimpleNamespace(success=True, data={"decisions": []})


@pytest.mark.parametrize(("context_tokens", "cache_cold", "reviewed"), [
    (200_000, False, False),  # 21% and cached: pruning would only rewrite the cache
    (200_000, True, True),  # the next request writes the prompt anyway
    (450_000, False, True),  # past 40% the room is worth the rewrite
])
async def test_loaded_skills_are_reviewed_only_when_pruning_pays(
    tmp_path, context_tokens, cache_cold, reviewed,
):
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    provider = _Provider()
    runner = AsyncAgentRunner(provider, config=AgentConfig(max_tokens_per_turn=50_000))
    session = Session.create(system_prompt="t")
    await runner.run(session, "a task")
    if cache_cold:
        runner._sent_prompt.sent_at -= 3600  # noqa: SLF001

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession("test-skills", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                          reasoning_level="auto", coordination_strategy="bus", state=state)
    sess.session, sess.runner, sess.skill_store = session, runner, object()
    sess.loaded_skills = {
        f"skill-{i}": {"turn": 1, "tokens": 2_000, "skill_type": "build"} for i in range(5)
    }

    await sess._run_skill_maintenance(context_tokens)  # noqa: SLF001

    assert (provider.reviews == 1) is reviewed
