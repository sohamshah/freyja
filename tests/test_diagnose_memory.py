"""/diagnose reports what the bridge holds in memory.

The bridge reached 732 MB after 4 days and nothing said what held it. The
dump now names each loaded session's text and base64, and the transcript
snapshots its finished sub-agents still keep.
"""

from __future__ import annotations

import sys
from types import ModuleType

import pytest

from engine.session import Session
from engine.types import ImageBlock, Message, TextBlock


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def test_the_dump_counts_each_sessions_base64_and_held_snapshots(tmp_path):
    from bridge import freyja_bridge as fb
    from bridge.tools.sub_agent_registry import SubAgentRegistry, SubAgentState

    state = fb._BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = fb._BridgeSession("s-1", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                             reasoning_level="auto", coordination_strategy="bus", state=state)
    state.sessions["s-1"] = sess
    sess.session = Session.create(system_prompt="t", session_id="s-1")
    sess.session.add_user_message("look")
    shot = ImageBlock.from_base64("A" * 2_000_000)
    sess.session.add_user_message([TextBlock(text="a screenshot"), shot])
    sess.subagent_registry = SubAgentRegistry()
    rec = sess.subagent_registry.register(id="sub_1", label="l", task="t", mode="background")
    rec.final_messages = [Message(role="user", content=[ImageBlock.from_base64("B" * 1_000_000)])]
    sess.subagent_registry.mark_done("sub_1", "ok", SubAgentState.DONE)

    dump = fb._diagnose_memory(state)

    assert "rss " in dump.splitlines()[1]
    assert "1 sessions loaded" in dump and "3.0 MB base64" in dump
    assert "s-1: 2 messages" in dump and "1 snapshots held (1.0 MB)" in dump
