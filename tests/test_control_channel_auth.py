"""The gateway takes an approval, a raised tier or a skill promotion from
the control file only when the desktop app signed it.

Any process that runs as the owner can append to
~/.freyja/control/commands.jsonl. A script could approve its own pending
step, set a Slack session to yolo, or install a skill. The app now signs
these commands with a key it makes at each launch (control_auth.py).
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

from bridge.gateway import control_auth
from bridge.gateway.run import GatewayDaemon

SID = "freyja:slack:T1:dm:D1:1.1"


def _key() -> bytes:
    key = os.urandom(32)
    path = control_auth.key_path()
    path.write_text(key.hex() + "\n")
    path.chmod(0o600)
    return key


class _Handler:
    def __init__(self) -> None:
        self.resolved: list[tuple[str, bool]] = []
        self.policy: list[str] = []

    def resolve(self, request_id: str, approved: bool, _text: str = "") -> bool:
        self.resolved.append((request_id, approved))
        return True

    def set_policy(self, tier: str) -> None:
        self.policy.append(tier)


def _daemon() -> tuple[GatewayDaemon, Any]:
    daemon = GatewayDaemon.__new__(GatewayDaemon)
    sess = SimpleNamespace(permission_handler=_Handler(), permission_tier="low")
    daemon.state = SimpleNamespace(sessions={SID: sess})
    return daemon, sess


def _approve(request_id: str) -> dict[str, Any]:
    return {"type": "permission_response", "sessionId": SID, "requestId": request_id, "approved": True}


def test_an_approval_needs_the_apps_signature_and_a_deny_does_not():
    key = _key()
    daemon, sess = _daemon()
    daemon._on_permission_response(_approve("forged"))
    daemon._on_permission_response({**_approve("denied"), "approved": False})
    signed = control_auth.sign(_approve("real"), key)
    daemon._on_permission_response(signed)
    # The same signed line again is a replay.
    daemon._on_permission_response(signed)
    assert sess.permission_handler.resolved == [("denied", False), ("real", True)]


def test_a_signature_under_another_key_or_too_old_is_refused():
    _key()
    daemon, sess = _daemon()
    daemon._on_permission_response(control_auth.sign(_approve("other key"), os.urandom(32)))
    daemon._on_permission_response(control_auth.sign(_approve("old"), _key(), ts=1.0))
    assert sess.permission_handler.resolved == []


def test_a_key_others_can_read_is_not_trusted():
    key = _key()
    control_auth.key_path().chmod(0o644)
    daemon, sess = _daemon()
    daemon._on_permission_response(control_auth.sign(_approve("r1"), key))
    assert sess.permission_handler.resolved == []


def test_raising_a_tier_needs_the_signature_and_lowering_does_not():
    key = _key()
    daemon, sess = _daemon()
    raise_to_yolo = {"type": "set_permission_policy", "sessionId": SID, "autoApprove": "yolo"}
    daemon._on_set_permission_policy(raise_to_yolo)
    assert sess.permission_tier == "low"
    daemon._on_set_permission_policy({**raise_to_yolo, "autoApprove": "none"})
    assert sess.permission_tier == "none"
    daemon._on_set_permission_policy(control_auth.sign(raise_to_yolo, key))
    assert sess.permission_tier == "yolo"


async def test_a_skill_promotion_needs_the_signature(monkeypatch):
    from bridge.knowledge.learning import confirmation

    promoted: list[str] = []
    monkeypatch.setattr(confirmation, "promote", lambda cid, **_k: promoted.append(cid) or {"ok": True})
    monkeypatch.setattr("bridge.freyja_bridge.emit", lambda _e: None)
    key = _key()
    daemon, _sess = _daemon()
    cmd = {"type": "skill_candidate_resolve", "sessionId": SID, "candidateId": "c1", "action": "promote"}
    await daemon._on_skill_candidate_resolve(cmd)
    assert promoted == []
    await daemon._on_skill_candidate_resolve(control_auth.sign(cmd, key))
    assert promoted == ["c1"]
