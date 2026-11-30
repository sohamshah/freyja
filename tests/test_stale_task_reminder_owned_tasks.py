"""The stale-task reminder leaves out tasks a running sub-agent works on.

The reminder tells the agent to heartbeat, complete or cancel the open
tasks nobody touched for a while. A task handed to a sub-agent that is
still at work is not the agent's to close, and it was named again and
again (three times for one task) while its sub-agent worked.
"""

from __future__ import annotations

import sys
import time
from types import ModuleType
from unittest.mock import patch

import pytest


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


async def test_tasks_of_running_sub_agents_are_not_named_stale(tmp_path):
    from bridge.freyja_bridge import _BridgeSession, _BridgeState
    from bridge.tools.sub_agent_registry import SubAgentRegistry
    from bridge.tools.task_board import SessionTaskBoard

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession("test-stale", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                          reasoning_level="auto", coordination_strategy="bus", state=state)
    board = SessionTaskBoard()
    given = await board.create(title="Write the runbook")       # sub_agent(task_id=...)
    claimed = await board.create(title="Check the alerts", assignee="alerts")  # claimed by it
    forgotten = await board.create(title="Tell the operator")
    for task in (given, claimed, forgotten):
        task.updated_at = time.time() - 3600
    sess.task_board = board
    sess._tool_call_index = 20
    registry = SubAgentRegistry()
    writer = registry.register(id="sub_1", label="writer", task="write it", mode="background")
    writer.task_id = given.id
    registry.register(id="sub_2", label="alerts", task="check them", mode="background")
    sess.subagent_registry = registry

    with patch("bridge.freyja_bridge.emit"):
        [reminder] = sess._build_stale_task_reminders()

    assert f"#{forgotten.id}" in reminder
    assert f"#{given.id}" not in reminder
    assert f"#{claimed.id}" not in reminder
