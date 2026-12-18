"""Slack approval cards: who sees them, who can answer, and when they end.

A gateway session runs at the ``low`` tier, so a step above LOW waits for
the owner. The card shows the exact tool call, goes to the owner (in the
thread only when it is the owner's own DM, else as a DM), and only the
owner's click on that card, before the deadline, settles it. Before this,
every allowed member could click Approve on a card posted in a shared
channel, and the card showed the model's summary of a bash command, not
the command.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import pytest

from bridge.gateway import approval
from bridge.gateway.config import SlackConfig
from bridge.gateway.permission_listener import SlackPermissionListener
from bridge.gateway.platforms.base import MessageSource, Platform, SendResult
from bridge.gateway.platforms.slack import SlackAdapter

OWNER, MEMBER = "U0OWNER", "U0MEMBER"
CONFIG = SlackConfig(allowed_user_ids={"T1": [OWNER, MEMBER]}, owner_user_ids={"T1": OWNER})


@pytest.fixture(autouse=True)
def _clean_registry():
    approval._PENDING.clear()
    yield
    approval._PENDING.clear()


class _Respond:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, **kw) -> None:
        self.calls.append(kw)


def _click(user: str, value: str, *, channel: str = "DOWNER", ts: str = "9.9", team: str = "T1") -> dict:
    return {
        "actions": [{"value": value}],
        "user": {"id": user, "team_id": team},
        "team": {"id": team},
        "channel": {"id": channel},
        "message": {"ts": ts},
    }


def _pending(answers: list, *, timeout: float = 60.0) -> None:
    approval.open_request(
        "req-1", team_id="T1", owner_id=OWNER,
        resolve=lambda ok, how: answers.append(ok) or True, timeout_sec=timeout,
    )
    approval.attach_card("req-1", "DOWNER", "9.9")


async def test_a_member_on_the_allowlist_cannot_approve():
    answers: list[bool] = []
    _pending(answers)
    respond = _Respond()
    adapter = SlackAdapter(slack_config=CONFIG)
    await adapter._handle_approval_click(_click(MEMBER, "req-1"), respond, approved=True)
    assert answers == []
    assert respond.calls[0]["response_type"] == "ephemeral"
    assert not respond.calls[0]["replace_original"]


async def test_the_owners_click_answers_only_on_its_own_card():
    answers: list[bool] = []
    _pending(answers)
    adapter = SlackAdapter(slack_config=CONFIG)
    await adapter._handle_approval_click(_click(OWNER, "req-1", ts="1.1"), _Respond(), approved=True)
    assert answers == []
    respond = _Respond()
    await adapter._handle_approval_click(_click(OWNER, "req-1"), respond, approved=True)
    assert answers == [True]
    assert respond.calls[0]["replace_original"] is True
    # A second click finds nothing open.
    await adapter._handle_approval_click(_click(OWNER, "req-1"), _Respond(), approved=False)
    assert answers == [True]


async def test_a_click_after_the_deadline_denies():
    answers: list[bool] = []
    _pending(answers)
    approval.get_request("req-1").deadline = time.monotonic() - 1
    await SlackAdapter(slack_config=CONFIG)._handle_approval_click(
        _click(OWNER, "req-1"), _Respond(), approved=True,
    )
    assert answers == [False]


# ── the listener: where the card goes ──


class _Adapter:
    slack_config = CONFIG

    def __init__(self) -> None:
        self.cards: list[dict[str, Any]] = []
        self.notes: list[tuple[str, str]] = []
        self.updated: list[tuple[str, str, str]] = []

    async def open_dm(self, user_id: str, team_id: str | None = None) -> str:
        return "D" + user_id

    async def send_approval_request(self, **kw: Any) -> SendResult:
        self.cards.append(kw)
        return SendResult(ok=True, message_id="9.9")

    async def send(self, chat_id: str, text: str, **kw: Any) -> SendResult:
        self.notes.append((chat_id, text))
        return SendResult(ok=True, message_id="5.5")

    async def set_session_status(self, *a: Any, **kw: Any) -> SendResult:
        return SendResult(ok=True)

    async def update_message_blocks(self, chat_id: str, ts: str, *, blocks: Any, text: str) -> SendResult:
        self.updated.append((chat_id, ts, text))
        return SendResult(ok=True)


class _Handler:
    def __init__(self) -> None:
        self.resolved: list[tuple[str, bool, str]] = []

    def resolve(self, request_id: str, approved: bool, how: str = "") -> bool:
        self.resolved.append((request_id, approved, how))
        return True


def _listener(adapter: _Adapter, handler: _Handler, *, chat_type: str, chat_id: str, user: str):
    import asyncio

    source = MessageSource(
        platform=Platform.SLACK, workspace_id="T1", chat_type=chat_type,
        chat_id=chat_id, user_id=user, thread_id="1.1",
    )
    return SlackPermissionListener(
        adapter=adapter, session_ref=SimpleNamespace(permission_handler=handler),
        source=source, reply_thread_id="1.1", loop=asyncio.get_running_loop(),
    )


EVENT = {
    "type": "permission_request", "requestId": "req-1", "level": "high",
    "prompt": "Execute command: tidy up", "toolName": "bash",
    "arguments": {"command": "rm -rf ~/work", "summary": "tidy up"}, "timeoutSec": 60,
}


async def test_the_card_shows_the_exact_command_in_the_owners_own_dm():
    adapter, handler = _Adapter(), _Handler()
    await _listener(adapter, handler, chat_type="dm", chat_id="DOWNER", user=OWNER)._handle_request(EVENT)
    card = adapter.cards[0]
    assert card["chat_id"] == "DOWNER" and card["thread_id"] == "1.1"
    assert "rm -rf ~/work" in str(card["blocks"])
    assert approval.get_request("req-1").message_ts == "9.9"
    assert adapter.notes == []


async def test_a_shared_thread_sends_the_card_to_the_owner_privately():
    adapter, handler = _Adapter(), _Handler()
    await _listener(adapter, handler, chat_type="channel", chat_id="C1", user=MEMBER)._handle_request(EVENT)
    assert adapter.cards[0]["chat_id"] == "D" + OWNER
    assert adapter.cards[0]["thread_id"] is None
    # The thread hears that approval is pending, not what the command is.
    assert adapter.notes and adapter.notes[0][0] == "C1"
    assert "rm -rf" not in adapter.notes[0][1]


async def test_without_an_owner_the_step_is_denied_at_once():
    adapter, handler = _Adapter(), _Handler()
    adapter.slack_config = SlackConfig(allowed_user_ids={"T1": ["*"]})
    await _listener(adapter, handler, chat_type="channel", chat_id="C1", user=MEMBER)._handle_request(EVENT)
    assert adapter.cards == []
    assert handler.resolved and handler.resolved[0][1] is False


async def test_a_timeout_closes_the_card_as_denied():
    import asyncio

    adapter, handler = _Adapter(), _Handler()
    listener = _listener(adapter, handler, chat_type="dm", chat_id="DOWNER", user=OWNER)
    await listener._handle_request(EVENT)
    listener._on_resolved({"requestId": "req-1", "approved": False, "reason": "timeout"})
    for _ in range(5):
        await asyncio.sleep(0)
    assert approval.get_request("req-1") is None
    assert adapter.updated and "denied" in adapter.updated[0][2]


@pytest.mark.parametrize("action", ["promote", "discard"])
async def test_a_skill_card_click_from_anyone_but_the_owner_does_nothing(monkeypatch, action):
    from bridge.knowledge.learning import confirmation

    calls: list[str] = []
    monkeypatch.setattr(confirmation, "promote", lambda cid, **_kw: calls.append(cid))
    monkeypatch.setattr(confirmation, "discard", lambda cid, **_kw: calls.append(cid))
    respond = _Respond()
    await SlackAdapter(slack_config=CONFIG)._handle_skill_candidate_click(
        _click(MEMBER, "cand-1"), respond, action=action,
    )
    assert calls == []
    assert respond.calls and respond.calls[0]["response_type"] == "ephemeral"
