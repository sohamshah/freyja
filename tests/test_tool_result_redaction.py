"""Keys a tool prints never reach the model, the transcript, the events
log or a Slack card (security review K4). Incidents behind this: an agent
printed the owner's gh and git credentials, a sub-agent put a token in a
`git clone https://x-access-token:...@github.com/...` URL, and an agent
read the project .env."""

from __future__ import annotations

import io
import json
import sys

import bridge.freyja_bridge as fb
from bridge.inbox import InboxMessage, SessionInbox, new_message_id
from engine.tools import SimpleTool, ToolRegistry
from engine.types import ImageBlock, TextBlock, ToolCall, ToolResult

GH_TOKEN = "gho_" + "Ab1" * 12
APP_TOKEN = "ghs_" + "Zy9" * 12
CLONE_URL = f"https://x-access-token:{APP_TOKEN}@github.com/acme/app.git"
GH_OUTPUT = (
    "github.com\n  ✓ Logged in to github.com account someone (keyring)\n"
    f"  - Token: {GH_TOKEN}\n"
    f"protocol=https\nhost=github.com\nusername=someone\npassword={GH_TOKEN}\n"
    f"Cloning into 'app'... {CLONE_URL}\n"
    "ANTHROPIC_API_KEY=sk-ant-api03-" + "k" * 95 + "\n"
)


async def test_a_tool_result_loses_its_keys_before_anyone_sees_it():
    registry = ToolRegistry()
    registry.register(SimpleTool("gh_status", "prints credentials", {"type": "object"}, lambda: GH_OUTPUT))

    text = await registry.execute(ToolCall(id="c1", name="gh_status", arguments={}))

    for secret in (GH_TOKEN, APP_TOKEN, "k" * 95):
        assert secret not in text.content
    assert "github.com/acme/app.git" in text.content and "Logged in" in text.content

    # Block results too: text is redacted, images pass through untouched.
    registry.register(_BlocksTool("shot", "returns blocks", {"type": "object"}, lambda: ""))
    out = await registry.execute(ToolCall(id="c2", name="shot", arguments={}))
    assert GH_TOKEN not in out.content[0].text and out.content[1] is IMAGE


IMAGE = ImageBlock(source_type="base64", media_type="image/png", data="iVBORw0KGgo=")


class _BlocksTool(SimpleTool):
    async def execute(self, call_id, arguments):
        return ToolResult(call_id=call_id, content=[TextBlock(text=GH_OUTPUT), IMAGE])


def test_bridge_events_carry_no_keys_on_any_sink(monkeypatch, tmp_path):
    """Codex results and the model's own tool arguments do not pass the
    registry; emit() redacts them for the renderer, the debug log, the
    session's events file and the Slack listeners alike."""
    monkeypatch.setattr(fb, "_DEBUG_LOG_PATH", tmp_path / "bridge-events.jsonl")
    monkeypatch.setattr(fb, "_DEBUG_LOG_ENABLED", True)
    monkeypatch.setattr(fb, "_SESSION_EVENT_DIR", tmp_path / "sessions")
    monkeypatch.setattr(fb, "_SESSION_EVENT_FILES", fb._OrderedDict())
    stdout = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stdout)
    heard: list[dict] = []
    monkeypatch.setitem(fb._SESSION_EVENT_LISTENERS, "s1", [heard.append])

    fb.emit({"type": "tool_input_end", "sessionId": "s1", "id": "t1",
             "arguments": {"command": f"git clone {CLONE_URL}"}})
    fb.emit({"type": "tool_result", "sessionId": "s1", "id": "t1", "preview": GH_OUTPUT})
    fb.log("warn", f"retrying {CLONE_URL}")

    sinks = [stdout.getvalue(), (tmp_path / "bridge-events.jsonl").read_text(),
             (tmp_path / "sessions" / "s1.events.jsonl").read_text(), json.dumps(heard)]
    for sink in sinks:
        assert APP_TOKEN not in sink and GH_TOKEN not in sink
    assert "github.com/acme/app.git" in sinks[0]


def test_a_background_command_memo_is_redacted_before_the_model_reads_it():
    inbox = SessionInbox(session_id="s1")
    inbox.push(InboxMessage(
        id=new_message_id(), from_session="bg1", from_label="clone", from_role="agent",
        content=f"[background command memo]\n<command-output>{GH_OUTPUT}</command-output>",
        kind="memo",
    ))
    (memo,) = inbox.unread
    assert GH_TOKEN not in memo.content and APP_TOKEN not in memo.content
