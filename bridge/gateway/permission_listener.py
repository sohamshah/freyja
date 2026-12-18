"""Per-session permission-request → Slack Block Kit bridge.

Distinct from ``SlackStreamConsumer`` (which is per-TURN): a
``SlackPermissionListener`` is registered once when a gateway session
first receives a message and stays registered for the life of the
daemon. This matters for **background-mode sub-agents** — they keep
running after their parent's turn completes, and any
``permission_request`` they emit fires AFTER the parent's consumer is
already finalized + unregistered.

With this listener in place, the permission flow on the Slack side
looks identical regardless of whether the request comes from the
parent's foreground tool call or a background child's:

  · daemon emits ``permission_request`` (with the tool name and its
    exact arguments)
  · listener posts a Block Kit Approve/Deny card to the owner: in the
    thread when the thread is the owner's own DM with Freyja, else as a
    DM to the owner, with a short note in the thread
  · the request is registered in ``approval``, bound to the owner's id,
    the workspace and, once posted, the card itself
  · owner clicks → ``slack.py:_handle_approval_click`` →
    ``approval.answer_from_slack`` → ``session.permission_handler.resolve``
  · no click before the handler's timeout → deny, and the card says so

Permission events scoped to the same ``sessionId`` route here exactly
once (no duplicate Block Kit posts) because the consumer no longer
handles ``permission_request`` / ``permission_resolved`` — those event
types were removed from its ``on_event`` filter.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class SlackPermissionListener:
    """Owns the permission-prompt lifecycle for one gateway session.

    Hold-once semantics: register a single instance per session via
    ``bridge.freyja_bridge.register_session_listener`` and don't
    unregister. The daemon process is the listener's lifetime; the
    closure costs a few hundred bytes.

    The listener captures the originating ``MessageSource`` from the
    first inbound message in the session and uses it for every future
    Block Kit post. Slack threads don't move, and a session's
    chat_id / thread_ts pair is stable for the session's lifetime, so
    the captured source stays valid even as new messages arrive.
    """

    def __init__(
        self,
        adapter: Any,
        session_ref: Any,
        source: Any,
        reply_thread_id: str | None,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        self.adapter = adapter
        self.session_ref = session_ref
        self.source = source
        self.reply_thread_id = reply_thread_id
        self._loop = loop

    # ── sync entry point fired by emit() ──

    def on_event(self, event: dict[str, Any]) -> None:
        etype = event.get("type")
        if etype == "permission_request":
            try:
                asyncio.run_coroutine_threadsafe(
                    self._handle_request(event), self._loop,
                )
            except RuntimeError:
                # Loop is shut down; nothing we can do.
                pass
        elif etype == "permission_resolved":
            # Synchronous: just drop the resolver entry — no Slack
            # round-trip needed. The Block Kit message was already
            # replaced with an approved/denied footer by the click
            # handler in slack.py.
            self._on_resolved(event)
        elif etype == "skill_candidate":
            # Drafter produced a candidate while the session was
            # gateway-routed. Post a Block Kit card so the operator
            # can promote/discard from Slack.
            try:
                asyncio.run_coroutine_threadsafe(
                    self._handle_skill_candidate(event), self._loop,
                )
            except RuntimeError:
                pass
        elif etype == "session_renamed" and event.get("source") != "slack":
            # The bridge's Haiku auto-title (or a desktop rename): give
            # the Slack thread the same name. Slack-originated renames
            # come from Slack already and are not echoed back.
            try:
                asyncio.run_coroutine_threadsafe(
                    self._mirror_title(event), self._loop,
                )
            except RuntimeError:
                pass

    async def _mirror_title(self, event: dict[str, Any]) -> None:
        title = str(event.get("title") or "").strip()
        rename = getattr(self.adapter, "rename_session", None)
        if not title or rename is None:
            return
        source = getattr(self.session_ref, "gateway_source", None) or self.source
        chat_id = str(getattr(source, "chat_id", "") or "")
        if not chat_id:
            return
        if getattr(source, "chat_type", "") == "code":
            thread: str | None = None
        else:
            thread = getattr(source, "thread_id", None) or getattr(source, "message_id", None) or self.reply_thread_id
        try:
            await rename(chat_id, thread, title, by_user=(event.get("source") == "user"))
        except Exception:  # noqa: BLE001
            logger.debug("title mirror to Slack failed", exc_info=True)

    # ── implementation ──

    def _owner(self) -> tuple[str, str | None]:
        """(workspace id, the owner's user id there or None)."""
        team = str(getattr(self.source, "workspace_id", "") or "")
        config = getattr(self.adapter, "slack_config", None)
        owner = config.owner_for(team) if config is not None else None
        return team, owner

    def _in_owner_dm(self, owner: str) -> bool:
        """True when the session is the owner's own 1:1 DM with Freyja,
        where nobody else can read a card. A group DM, a channel and a
        code channel are shared."""
        return (
            getattr(self.source, "chat_type", "") == "dm"
            and str(getattr(self.source, "chat_id", "") or "").startswith("D")
            and getattr(self.source, "user_id", None) == owner
        )

    def _origin_label(self) -> str:
        chat_id = str(getattr(self.source, "chat_id", "") or "")
        if not chat_id or chat_id.startswith("D"):
            return ""
        return f"in <#{chat_id}>"

    async def _note_in_thread(self, text: str) -> None:
        try:
            await self.adapter.send(
                self.source.chat_id, text, thread_id=self.reply_thread_id,
            )
        except Exception:  # noqa: BLE001
            logger.debug("thread note failed", exc_info=True)

    async def _handle_request(self, event: dict[str, Any]) -> None:
        from bridge.gateway import approval

        request_id = str(event.get("requestId") or "")
        if not request_id:
            return
        handler = getattr(self.session_ref, "permission_handler", None)
        if handler is None:
            logger.warning(
                "permission_request %s arrived for session with no handler",
                request_id,
            )
            return

        def _deny(how: str) -> None:
            try:
                handler.resolve(request_id, False, how)
            except Exception:  # noqa: BLE001
                logger.debug("deny of %s failed", request_id, exc_info=True)

        team, owner = self._owner()
        tool = str(event.get("toolName") or "a step")
        if not owner:
            # Nobody's click can count, so waiting would only stall the turn.
            _deny("no owner is set for this workspace")
            await self._note_in_thread(
                f"I needed approval to run `{tool}`, but no owner is set for "
                "this workspace, so the step was denied. Set "
                "`slack.owner_user_ids` in `~/.freyja/gateway.yaml`."
            )
            return
        timeout = float(event.get("timeoutSec") or 600.0)
        req = approval.open_request(
            request_id,
            team_id=team,
            owner_id=owner,
            resolve=lambda ok, how: bool(handler.resolve(request_id, ok, how)),
            timeout_sec=timeout,
        )
        blocks, text, _approvable = approval.card_blocks(
            event,
            request_id=request_id,
            origin=self._origin_label(),
            untrusted=bool(event.get("untrusted")),
            expires_at=req.deadline,
        )
        card_chat: str | None
        if self._in_owner_dm(owner):
            card_chat = self.source.chat_id
            card_thread = self.reply_thread_id
        else:
            card_chat = await self.adapter.open_dm(owner, team)
            card_thread = None
        result = None
        if card_chat:
            try:
                result = await self.adapter.send_approval_request(
                    chat_id=card_chat,
                    request_id=request_id,
                    blocks=blocks,
                    text=text,
                    thread_id=card_thread,
                    status_chat_id=self.source.chat_id,
                    status_thread_id=self.reply_thread_id,
                )
            except Exception:  # noqa: BLE001
                logger.exception("send_approval_request raised for %s", request_id)
        if result is None or not getattr(result, "ok", False) or not result.message_id:
            logger.warning(
                "approval card for %s was not posted: %s",
                request_id, getattr(result, "error", None) or "no DM with the owner",
            )
            approval.close_request(request_id)
            _deny("the approval card could not be posted")
            return
        approval.attach_card(request_id, card_chat, str(result.message_id))
        if card_chat != self.source.chat_id:
            await self._note_in_thread(
                f"Waiting for <@{owner}> to approve a step (`{tool}`). "
                "I sent the request to them privately."
            )

    def _on_resolved(self, event: dict[str, Any]) -> None:
        """The handler settled a request: a click on the card (already
        closed by the click handler), the desktop app, or its timeout.
        Close the card for the last two and set the thread working again."""
        from bridge.gateway import approval

        request_id = str(event.get("requestId") or "")
        if not request_id:
            return
        req = approval.close_request(request_id)
        try:
            asyncio.run_coroutine_threadsafe(
                self._after_resolved(event, req), self._loop,
            )
        except RuntimeError:
            pass

    async def _after_resolved(self, event: dict[str, Any], req: Any) -> None:
        try:
            await self.adapter.set_session_status(
                self.source.chat_id, thread_id=self.reply_thread_id, status="processing",
            )
        except Exception:  # noqa: BLE001
            logger.debug("status after approval failed", exc_info=True)
        if req is None or not req.channel or not req.message_ts:
            return
        from bridge.gateway import approval

        approved = bool(event.get("approved"))
        if event.get("reason") == "timeout":
            text = ":hourglass: Expired with no answer, so it was denied."
        elif event.get("reason") == "daemon_restart":
            text = "The gateway restarted before an answer, so it was denied."
        else:
            mark = ":white_check_mark: Approved" if approved else ":x: Denied"
            text = f"{mark} from the desktop app."
        try:
            await self.adapter.update_message_blocks(
                req.channel, req.message_ts,
                blocks=approval.closed_card_blocks(text), text=text,
            )
        except Exception:  # noqa: BLE001
            logger.debug("closing the approval card failed", exc_info=True)

    async def _handle_skill_candidate(self, event: dict[str, Any]) -> None:
        candidate_id = str(event.get("candidateId") or "")
        if not candidate_id:
            return
        name = str(event.get("name") or "(unnamed)")
        description = str(event.get("description") or "")
        body_preview = str(event.get("bodyPreview") or "")
        guard_verdict = str(event.get("guardVerdict") or "safe")
        guard_summary = str(event.get("guardSummary") or "")
        try:
            result = await self.adapter.send_skill_candidate(
                chat_id=self.source.chat_id,
                candidate_id=candidate_id,
                name=name,
                description=description,
                body_preview=body_preview,
                guard_verdict=guard_verdict,
                guard_summary=guard_summary,
                thread_id=self.reply_thread_id,
            )
            if not getattr(result, "ok", False):
                logger.warning(
                    "Block Kit skill_candidate post failed for %s: %s",
                    candidate_id, getattr(result, "error", "?"),
                )
        except Exception:  # noqa: BLE001
            logger.exception("send_skill_candidate raised for %s", candidate_id)
