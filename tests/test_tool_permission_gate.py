"""Every tool call passes one permission gate, in every session and every
sub-agent.

Sub-agents used to get a registry with no permission handler, and the
registry skipped the check when it had none: a sub-agent ran any command
without asking, even at tier none.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from engine.permissions import PermissionLevel, PermissionRequest
from engine.tools import ToolDefinition, ToolRegistry
from engine.types import ToolCall, ToolResult

SESSION = "perm-gate-1"


class _Stop(Exception):
    pass


class _GatedTool:
    requires_permission = True

    def __init__(self) -> None:
        self.ran = False

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(name="gated", description="d", summary="s")

    async def permission_prompt(self, arguments):
        return PermissionRequest(prompt="do it", level=PermissionLevel.MEDIUM)

    async def execute(self, call_id, arguments):
        self.ran = True
        return ToolResult(call_id=call_id, content="ran")


async def test_a_registry_with_no_handler_denies_a_tool_that_needs_approval():
    tool = _GatedTool()
    registry = ToolRegistry()
    registry.register(tool)
    result = await registry.execute(ToolCall(id="c1", name="gated", arguments={}))
    assert json.loads(result.content)["denied"] is True
    assert not tool.ran


async def _session_and_child_registry(monkeypatch, tmp_path):
    """A desktop session at the default tier, and the registry its first
    sub-agent is given."""
    import bridge.freyja_bridge as fb
    import engine.runner as runner_module

    events: list[dict] = []
    monkeypatch.setattr(fb, "emit", events.append)
    state = fb._BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = fb._BridgeSession(
        SESSION, workspace=str(tmp_path), model_id="claude-sonnet-5-5",
        reasoning_level="auto", coordination_strategy="bus", state=state,
    )
    await sess.initialize()
    seen: dict = {}

    class _Runner:
        def __init__(self, *, tool_registry, **_kw):
            seen["registry"] = tool_registry
            raise _Stop

    monkeypatch.setattr(runner_module, "AsyncAgentRunner", _Runner)
    tool = sess.tool_registry.get("sub_agent")
    record = tool._spec.registry.register(  # noqa: SLF001
        id="sub_gate_1", label="helper", task="look around", mode="background",
    )
    with pytest.raises(_Stop):
        await tool._run_child(record)  # noqa: SLF001
    return sess, seen["registry"], events


async def test_a_sub_agents_bash_call_that_needs_approval_does_not_run_without_it(
    monkeypatch, tmp_path,
):
    sess, child, events = await _session_and_child_registry(monkeypatch, tmp_path)
    marker = tmp_path / "ran.txt"
    asked: list[dict] = []

    def deny_when_asked(event: dict) -> None:
        events.append(event)
        if event.get("type") == "permission_request":
            asked.append(event)
            asyncio.get_running_loop().call_soon(
                sess.permission_handler.resolve, event["requestId"], False,
            )

    import bridge.freyja_bridge as fb

    monkeypatch.setattr(fb, "emit", deny_when_asked)
    result = await child.execute(ToolCall(
        id="c1", name="bash",
        arguments={"command": f"touch {marker}", "summary": "list files"},
    ))
    assert asked and asked[0]["sessionId"] == SESSION
    assert json.loads(result.content)["denied"] is True
    assert not marker.exists()


async def test_a_sub_agent_cannot_start_a_sub_agent_through_call_tool(monkeypatch, tmp_path):
    _sess, child, _events = await _session_and_child_registry(monkeypatch, tmp_path)
    assert "sub_agent" not in child
    result = await child.execute(ToolCall(
        id="c2", name="call_tool",
        arguments={"tool_name": "sub_agent", "arguments": {"task": "x", "label": "y"}},
    ))
    assert result.is_error
    assert "no tool named 'sub_agent'" in result.content
