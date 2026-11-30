"""A session's turn ids do not repeat across runtimes.

Each new runtime of a session (an app or gateway restart, a restore) counted
its turns from turn-1 again, so one session's event log held turn-1..turn-3,
then turn-1 again. Turn ids key a turn's turn_complete and llm_call_metric
events, a stop aimed at one turn, a scheduled run's cost and the dashboard's
per-turn spend, so a repeated id merged two turns.
"""

from __future__ import annotations

import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from engine.session import Session

SID = "test-turn-ids"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def _bridge_session(tmp_path):
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession(SID, workspace=str(tmp_path), model_id="claude-sonnet-5-5",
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


async def test_a_new_runtime_numbers_its_turns_on_from_the_highest_the_session_used(tmp_path):
    import bridge.transcript_persistence as tp

    # The log of a session from before the fix: a restart after turn-3.
    log = tp._events_path(SID)
    log.parent.mkdir(parents=True)
    log.write_text("".join(
        json.dumps({"type": "turn_start", "sessionId": SID, "turnId": f"turn-{n}"}) + "\n"
        for n in (1, 2, 3, 1, 2)
    ))
    first = _bridge_session(tmp_path)
    with patch("bridge.freyja_bridge.emit"):
        await first.try_restore_transcript()
    assert first.turn_counter == 3

    # The saved count covers turns the log does not show (another process
    # held the log); a model switch's reset does not start the count over.
    await first.initialize()
    first.session.add_user_message("a turn")
    first.turn_counter = 7
    first._save_transcript()
    first.reset()
    assert first.turn_counter == 7

    second = _bridge_session(tmp_path)
    with patch("bridge.freyja_bridge.emit"):
        assert await second.try_restore_transcript()
    assert second.turn_counter == 7
