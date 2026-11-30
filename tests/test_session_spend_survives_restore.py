"""A session's spend survives a restart of the process that runs it.

Each runtime of a session started its total at $0, and the app shows the
total the bridge sends as it is. In one session the shown spend went from
$549 to $23 when its bridge restarted (2026-11-22), and a week later showed
$404 while its metered calls had cost $954. A re-woken sub-agent did the
same: its pane showed only its last run's cost.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from engine.session import Session


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def _bridge_session(tmp_path, sid: str):
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession(sid, workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                          reasoning_level="auto", coordination_strategy="bus", state=state)

    async def _initialize():
        sess.session = Session.create(system_prompt="t", session_id=sess.id)
        sess.provider = SimpleNamespace(name="anthropic", model_id="claude-sonnet-5-5",
                                        context_window=200_000)
        sess._bridge_loop = asyncio.get_running_loop()

    sess.initialize = _initialize
    sess._restore_goal_state = lambda: False
    sess._restore_inbox = lambda: None
    return sess


async def test_a_restored_session_goes_on_from_the_spend_it_saved(tmp_path, monkeypatch):
    import engine.providers as providers

    monkeypatch.setattr(providers, "compute_cost", lambda _model, **_kw: 2.0)
    first = _bridge_session(tmp_path, "test-spend")
    await first.initialize()
    first.session.add_user_message("hello")
    first.cumulative_cost = 549.0
    with patch("bridge.freyja_bridge.emit"):
        first._save_transcript()

        restarted = _bridge_session(tmp_path, "test-spend")
        assert await restarted.try_restore_transcript()
        assert restarted.cumulative_cost == 549.0
        # The app's total arrives with the switch too: the larger one wins.
        restarted.seed_usage_totals({"cost_usd": 23.0})
        restarted._on_llm_call({"provider": "anthropic", "model": "claude-sonnet-5-5", "output_tokens": 5})

    assert restarted.cumulative_cost == 551.0


async def test_usage_carries_the_sessions_token_totals_across_turns_and_restores(tmp_path, monkeypatch):
    # The runner's usage is reset each turn, and the app took its fields for
    # the session's totals: one session showed 1,401 input tokens of ~279k.
    import engine.providers as providers

    monkeypatch.setattr(providers, "compute_cost", lambda _model, **_kw: 1.0)
    first = _bridge_session(tmp_path, "test-tokens")
    await first.initialize()
    first.session.add_user_message("hello")
    call = {"provider": "anthropic", "model": "claude-sonnet-5-5", "input_tokens": 1000,
            "output_tokens": 200, "cache_read_tokens": 50_000, "cache_write_tokens": 3000}
    with patch("bridge.freyja_bridge.emit"):
        first._on_llm_call(call)  # turn 1
        first._on_llm_call(call)  # turn 2
        first._save_transcript()
        restarted = _bridge_session(tmp_path, "test-tokens")
        assert await restarted.try_restore_transcript()
        restarted._on_llm_call(call)

    fields = restarted._session_usage_fields()
    assert (fields["sessionInputTokens"], fields["sessionOutputTokens"],
            fields["sessionCacheReadTokens"], fields["sessionCacheWriteTokens"],
            fields["cost"]) == (3000, 600, 150_000, 9000, 3.0)


async def test_a_transcript_saved_before_it_kept_its_spend_takes_the_apps_total(tmp_path):
    import bridge.transcript_persistence as tp

    saved = Session.create(system_prompt="t")
    saved.add_user_message("hello")
    tp.save_transcript("test-legacy", {**saved.serialize_transcript(), "metadata": {}})
    sess = _bridge_session(tmp_path, "test-legacy")
    with patch("bridge.freyja_bridge.emit"):
        assert await sess.try_restore_transcript()
    assert sess.cumulative_cost == 0.0

    sess.seed_usage_totals({"cost_usd": 403.68})

    assert sess.cumulative_cost == 403.68


def test_a_fork_starts_at_no_spend(tmp_path):
    import bridge.transcript_persistence as tp

    saved = Session.create(system_prompt="t")
    saved.add_user_message("hello")
    tp.save_transcript("test-src", {**saved.serialize_transcript(),
                                    "metadata": {"usage_totals": {"cost_usd": 80.0}}})
    tp.save_subagent_state("sub_src_1", {"sessionId": "sub_src_1", "costUsd": 5.0})

    assert tp.clone_transcript("test-src", "test-fork")
    tp.clone_session_sidecars("sub_src_1", "sub_fork_1", id_remap={})

    assert "usage_totals" not in tp.load_transcript("test-fork")["metadata"]
    assert "costUsd" not in tp.load_subagent_state("sub_fork_1")


async def test_a_rewoken_sub_agent_goes_on_from_its_earlier_runs_spend(monkeypatch):
    from bridge.tools import sub_agent_tool as sat
    from bridge.tools.agent_types import ModelResolution
    from bridge.tools.base import ToolRegistry
    from bridge.tools.sub_agent_registry import SubAgentRegistry, SubAgentState

    monkeypatch.setattr(sat, "resolve_model_choice", lambda agent_type, parent_model: ModelResolution(
        model="fake-model", policy="test", candidates=("fake-model",),
    ))
    seen: list[float] = []

    async def fake_run_child(self, record):
        seen.append(record.cost_usd)
        self._spec.registry.mark_done(record.id, "ok", SubAgentState.DONE)
        return "ok"

    monkeypatch.setattr(sat.SubAgentTool, "_run_child", fake_run_child)

    async def _emit(_ev):
        return None

    tool = sat.SubAgentTool(sat.SubAgentSpec(
        parent_workspace="/tmp", parent_model="fake-model", build_provider=lambda *a, **k: None,
        parent_registry=ToolRegistry(), registry=SubAgentRegistry(), emit_event=_emit,
        parent_session_id="session-parent", on_child_terminal=None,
    ))
    sidecar = {"sessionId": "sub_x_1", "parentSessionId": "session-parent", "agentType": "general",
               "label": "builder", "task": "build it", "costUsd": 12.5,
               "transcript": {"entries": []}}

    await tool.resume_archived(json.loads(json.dumps(sidecar)))
    for _ in range(50):
        if seen:
            break
        await asyncio.sleep(0.01)

    assert seen == [12.5]
