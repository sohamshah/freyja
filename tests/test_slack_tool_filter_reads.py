"""With `slack.enable_tool_filter` on, the read tools and send_attachment
reach only the session's project output dir and the files people sent.

They read the whole workspace, which is the owner's home folder by
default, so anyone on the allowlist could have `~/.ssh` or a `.env` read
into the reply, or posted as a file with send_attachment.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bridge.gateway.config import config_path
from bridge.gateway.platforms.base import MessageSource, Platform
from engine.types import ToolCall

SLACK = "freyja:slack:T1:channel:C1:5.5"


async def _slack_session(monkeypatch, tmp_path, *, filter_on: bool = True):
    import bridge.freyja_bridge as fb

    monkeypatch.setattr(fb, "emit", lambda _e: None)
    config_path().write_text(f"slack:\n  enable_tool_filter: {str(filter_on).lower()}\n")
    state = fb._BridgeState(workspace=str(Path.home()), default_model="claude-sonnet-5-5")
    sess = fb._BridgeSession(
        SLACK, workspace=str(Path.home()), model_id="claude-sonnet-5-5",
        reasoning_level="auto", coordination_strategy="bus", state=state,
    )
    sess.gateway_source = MessageSource(
        platform=Platform.SLACK, workspace_id="T1", chat_type="channel", chat_id="C1",
        user_id="U0OPERATOR", thread_id="5.5", message_id="5.5", sender_trust="operator",
    )
    await sess.initialize()
    return sess


async def _run(sess, name: str, arguments: dict):
    return await sess.tool_registry.execute(ToolCall(id="c1", name=name, arguments=arguments))


@pytest.mark.parametrize("filter_on", [True, False])
async def test_the_read_tools_stay_in_the_project_dir_under_the_filter(monkeypatch, tmp_path, filter_on):
    secret = Path.home() / ".ssh" / "id_test"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("PRIVATE-KEY-STAND-IN\n")
    sess = await _slack_session(monkeypatch, tmp_path, filter_on=filter_on)
    inside = Path(sess.path_resolver.project_dir) / "notes.md"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("hello\n")

    calls = {
        "read_file": {"path": str(secret)},
        "list_directory": {"path": str(secret.parent)},
        "grep": {"pattern": "PRIVATE", "path": str(secret.parent)},
        "glob": {"pattern": "../../.ssh/*"},
    }
    for name, arguments in calls.items():
        result = await _run(sess, name, arguments)
        if filter_on:
            assert result.is_error and "PRIVATE-KEY" not in result.content, name
            assert "tool filter" in result.content, name
    assert "hello" in (await _run(sess, "read_file", {"path": "notes.md", "base": "project"})).content
    if not filter_on:
        assert "PRIVATE-KEY" in (await _run(sess, "read_file", {"path": str(secret)})).content


async def test_send_attachment_sends_only_files_from_the_project_dir(monkeypatch, tmp_path):
    secret = Path.home() / ".ssh" / "id_test"
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("PRIVATE-KEY-STAND-IN\n")
    sess = await _slack_session(monkeypatch, tmp_path)
    result = await _run(sess, "send_attachment", {"paths": [str(secret)]})
    assert result.is_error and "Nothing was sent" in result.content
    assert "tool filter" in json.dumps(result.content)
