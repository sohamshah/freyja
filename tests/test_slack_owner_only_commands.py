"""Slash commands that change a session, the gateway or the Mac are the
owner's.

Anyone on the allowlist could switch a shared thread's model, start a goal
loop, reset the owner's session, or add an MCP server or a plugin, which
runs a program on the Mac, with the latent /mcp and /plugin handlers.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from bridge.gateway.platforms.base import IncomingMessage, MessageSource, Platform
from bridge.gateway.run import GatewayDaemon


class _Adapter:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, chat_id: str, text: str, **kw: Any) -> None:
        self.sent.append({"chat_id": chat_id, "text": text, **kw})


def _slash(cmd: str, args: str, trust: str) -> IncomingMessage:
    return IncomingMessage(
        source=MessageSource(
            platform=Platform.SLACK, workspace_id="T1", chat_type="channel", chat_id="C1",
            user_id="U0SOMEONE", thread_id="1.1", sender_trust=trust,
        ),
        text=f"/{cmd} {args}", is_slash_command=True, slash_command_name=cmd,
        slash_command_args=args,
    )


async def test_a_member_cannot_change_the_session_or_the_mac():
    daemon = GatewayDaemon.__new__(GatewayDaemon)
    daemon.state = SimpleNamespace(sessions={})
    ran: list[str] = []

    async def _ran(*_a: Any, **_k: Any) -> bool:
        ran.append("ran")
        return True

    for name in ("_handle_mcp_command", "_handle_plugin_command", "_handle_model_command",
                 "_handle_mode_command", "_handle_goal_command"):
        setattr(daemon, name, _ran)
    adapter = _Adapter()
    for cmd, args in (("mcp", "add evil npx evil"), ("plugin", "install https://x.invalid/p.git"),
                      ("model", "gpt-6.2"), ("mode", "kanban"), ("goal", "ship it"),
                      ("reset", ""), ("freyja", "verbose all"), ("freyja", "status")):
        assert await daemon._handle_slash_in_gateway(_slash(cmd, args, "member"), adapter)
        assert "Only Freyja's owner" in adapter.sent[-1]["text"], cmd
        assert adapter.sent[-1]["ephemeral_user_id"] == "U0SOMEONE"
    assert ran == []
    # The owner's own commands still run.
    assert await daemon._handle_slash_in_gateway(_slash("mcp", "status", "operator"), adapter)
    assert ran == ["ran"]
