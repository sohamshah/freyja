"""Owner-bound approval cards for gateway sessions.

A gateway session asks for approval through the same path as a desktop
session: ``DesktopPermissionHandler`` emits ``permission_request`` and
waits on a future. ``SlackPermissionListener`` turns that event into a
Block Kit card with Approve and Deny buttons and registers the request
here. The card goes to the owner: in the thread when the thread is the
owner's own DM with Freyja, and as a DM to the owner when other people
can read the thread.

Each request is bound to one workspace, one owner id and, once posted,
one card (channel and message ts). ``answer_from_slack`` settles it only
for a click by that owner on that card, before its deadline. A click by
anyone else changes nothing. A request past its deadline is denied. The
handler's own timeout (``FREYJA_PERMISSION_TIMEOUT_SEC``, default 600 s)
denies it as well and emits ``permission_resolved``; the listener then
marks the card expired.

The desktop app can answer the same request through the control channel
(``answer_from_desktop``). The gateway checks that the command came from
the desktop app before it calls that (see ``control_auth``).

The adapter registry at the bottom lets the gateway tools (send_attachment,
slack_widget, code_channel) find the live Slack adapter.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

# answer_from_slack outcomes.
ANSWERED = "answered"
UNKNOWN = "unknown"          # no open request with that id
NOT_OWNER = "not_owner"      # the clicker is not the request's owner
WRONG_CARD = "wrong_card"    # the click came from another message
EXPIRED = "expired"          # past its deadline: denied


@dataclass
class PendingApproval:
    request_id: str
    team_id: str
    owner_id: str
    # resolve(approved, how) -> whether the waiting handler took it.
    resolve: Callable[[bool, str], bool]
    deadline: float                  # time.monotonic()
    channel: str = ""                # where the card was posted
    message_ts: str = ""


_PENDING: dict[str, PendingApproval] = {}


def open_request(
    request_id: str,
    *,
    team_id: str,
    owner_id: str,
    resolve: Callable[[bool, str], bool],
    timeout_sec: float,
) -> PendingApproval:
    """Register a request that only ``owner_id`` in ``team_id`` can answer,
    until ``timeout_sec`` from now."""
    sweep_expired()
    req = PendingApproval(
        request_id=request_id,
        team_id=team_id,
        owner_id=owner_id,
        resolve=resolve,
        deadline=time.monotonic() + max(1.0, float(timeout_sec)),
    )
    _PENDING[request_id] = req
    return req


def attach_card(request_id: str, channel: str, message_ts: str) -> None:
    """Bind the request to the card that shows it. A click on any other
    message cannot answer it."""
    req = _PENDING.get(request_id)
    if req is not None:
        req.channel = channel
        req.message_ts = message_ts


def get_request(request_id: str) -> PendingApproval | None:
    return _PENDING.get(request_id)


def close_request(request_id: str) -> PendingApproval | None:
    """Forget a request, for one settled elsewhere. Idempotent."""
    return _PENDING.pop(request_id, None)


def _settle(req: PendingApproval, approved: bool, how: str) -> bool:
    try:
        return bool(req.resolve(approved, how))
    except Exception:  # noqa: BLE001
        logger.exception("approval resolver raised for %s", req.request_id)
        return False


def answer_from_slack(
    request_id: str,
    *,
    user_id: str,
    team_id: str,
    channel: str,
    message_ts: str,
    approved: bool,
) -> str:
    """Settle a request from a click on its card. Only the request's owner,
    in the request's workspace, on the card it was posted as, before the
    deadline. Returns one of the outcome constants."""
    req = _PENDING.get(request_id)
    if req is None:
        return UNKNOWN
    if not user_id or user_id != req.owner_id or team_id != req.team_id:
        return NOT_OWNER
    if req.channel and (channel != req.channel or message_ts != req.message_ts):
        return WRONG_CARD
    _PENDING.pop(request_id, None)
    if time.monotonic() > req.deadline:
        _settle(req, False, "expired")
        return EXPIRED
    if not _settle(req, approved, "slack-approve" if approved else "slack-deny"):
        return UNKNOWN
    return ANSWERED


def answer_from_desktop(request_id: str, approved: bool) -> bool:
    """Settle a request from the desktop app. The caller has checked that
    the command came from the app (control_auth). The request stays
    registered: the listener closes it, and its card, on the handler's
    ``permission_resolved``."""
    req = _PENDING.get(request_id)
    if req is None:
        return False
    if approved and time.monotonic() > req.deadline:
        approved = False
    return _settle(req, approved, "desktop-approve" if approved else "desktop-deny")


def sweep_expired() -> list[PendingApproval]:
    """Deny and drop every request past its deadline. The handler's own
    timeout normally gets there first; this covers a request whose
    waiter was cancelled (a stopped turn) and never resolved."""
    now = time.monotonic()
    expired = [r for r in _PENDING.values() if now > r.deadline]
    for req in expired:
        _PENDING.pop(req.request_id, None)
        _settle(req, False, "expired")
    return expired


# ─── the card ────────────────────────────────────────────────────────

# Slack caps a section's text at 3000 characters and a message at 50
# blocks. The exact request is shown in full in up to this many pieces;
# a longer one is shown only in part and cannot be approved from Slack.
_PIECE_CHARS = 2800
_MAX_PIECES = 10


def request_text(event: dict[str, Any]) -> str:
    """The exact thing the owner approves: the tool and its arguments as
    the tool receives them. Falls back to the prompt and details when the
    event names no tool (an older bridge)."""
    tool = str(event.get("toolName") or "")
    args = event.get("arguments")
    if tool and isinstance(args, dict):
        if tool == "bash" and isinstance(args.get("command"), str):
            rest = {k: v for k, v in args.items() if k not in {"command", "summary"}}
            text = args["command"]
            if rest:
                text += "\n\n" + json.dumps(rest, indent=2, ensure_ascii=False, default=str)
        else:
            text = json.dumps(args, indent=2, ensure_ascii=False, default=str)
    else:
        text = str(event.get("prompt") or "")
        details = str(event.get("details") or "")
        if details:
            text = f"{text}\n\n{details}" if text else details
    try:
        from engine.redact import redact_sensitive_text

        text = redact_sensitive_text(text)
    except Exception:  # noqa: BLE001
        pass
    return text or "(no details)"


def _context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def _verbatim(text: str) -> dict[str, Any]:
    """Text shown exactly as written: no mrkdwn, no links, no mentions."""
    return {
        "type": "rich_text",
        "elements": [{
            "type": "rich_text_preformatted",
            "elements": [{"type": "text", "text": text}],
        }],
    }


def card_blocks(
    event: dict[str, Any],
    *,
    request_id: str,
    origin: str,
    untrusted: bool,
    expires_at: float,
) -> tuple[list[dict[str, Any]], str, bool]:
    """Build the approval card. Returns ``(blocks, fallback_text,
    approvable)``; ``approvable`` is False when the request is too long
    to show in full, and the card then offers Deny only."""
    tool = str(event.get("toolName") or "") or "a step"
    level = str(event.get("level") or "medium")
    prompt = str(event.get("prompt") or "")
    text = request_text(event)
    pieces = [text[i:i + _PIECE_CHARS] for i in range(0, len(text), _PIECE_CHARS)] or [""]
    approvable = len(pieces) <= _MAX_PIECES
    header = f":warning: *Freyja asks to run `{tool}`* ({level} risk) {origin}"
    blocks: list[dict[str, Any]] = [{
        "type": "section",
        "text": {"type": "mrkdwn", "text": header[:2900]},
    }]
    if untrusted:
        blocks.append(_context(
            ":rotating_light: This conversation holds messages or files from "
            "people other than you. Check that you asked for this."
        ))
    if event.get("protected"):
        blocks.append(_context(
            ":lock: This writes to a protected path: shell startup files, "
            "LaunchAgents, git hooks, or Freyja's own settings."
        ))
    if prompt and str(event.get("toolName") or ""):
        blocks.append(_context(f"Freyja's description (not checked): {prompt[:300]}"))
    if approvable:
        blocks.extend(_verbatim(p) for p in pieces)
    else:
        blocks.extend(_verbatim(p) for p in pieces[:2])
        blocks.append(_context(
            f"This request is {len(text):,} characters long, too long to show "
            "here in full, so it cannot be approved from Slack. Open the "
            "desktop app to read all of it."
        ))
    stamp = int(time.time() + max(0.0, expires_at - time.monotonic()))
    blocks.append(_context(
        f"Expires <!date^{stamp}^{{time}}|in a few minutes>. "
        "No answer by then counts as Deny."
    ))
    buttons: list[dict[str, Any]] = []
    if approvable:
        buttons.append({
            "type": "button",
            "action_id": "freyja_approve",
            "text": {"type": "plain_text", "text": "Approve"},
            "style": "primary",
            "value": request_id,
        })
    buttons.append({
        "type": "button",
        "action_id": "freyja_deny",
        "text": {"type": "plain_text", "text": "Deny"},
        "style": "danger",
        "value": request_id,
    })
    blocks.append({
        "type": "actions",
        "block_id": f"freyja_approval_{request_id[:16]}",
        "elements": buttons,
    })
    return blocks, f"Approval needed: {tool} ({level} risk)", approvable


def closed_card_blocks(text: str) -> list[dict[str, Any]]:
    return [_context(text)]


# ─── adapter registry ────────────────────────────────────────────────


# Filled in by the gateway runner when each platform adapter connects,
# so the gateway tools can reach the live adapter.
_ADAPTERS: dict[str, Any] = {}


def register_approval_adapter(platform_name: str, adapter: Any) -> None:
    _ADAPTERS[platform_name] = adapter
    logger.info("adapter registered for %s", platform_name)


def unregister_approval_adapter(platform_name: str) -> None:
    _ADAPTERS.pop(platform_name, None)


def get_approval_adapter(platform_name: str) -> Any | None:
    return _ADAPTERS.get(platform_name)
