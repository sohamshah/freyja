"""Freyja's Slack platform adapter.

Socket Mode via ``slack-bolt``. No public URL required, all connections
outbound — works on home networks, behind NAT, behind corporate
proxies. Mirrors the proven Hermes pattern but focused on what we
need for v1:

  · multi-workspace tokens (comma-split SLACK_BOT_TOKEN, plus optional
    slack_tokens.json file)
  · mention gating in channels (DMs always respond, channels need
    @mention or to be inside a thread the bot already participated in)
  · streaming responses via send-then-edit progressive updates
  · slash command routing with ephemeral acks
  · file download for inbound attachments
  · file upload for outbound images / docs
  · markdown → Slack mrkdwn conversion
  · Socket Mode reconnect handled by slack-bolt; we dedup events to
    avoid double-processing on reconnect

Out of scope for v1 (additions later as needed):
  · Block Kit approval buttons (we don't need them — the agent's
    interactivity is in DMs)
  · Voice messages
  · Slack Assistant AI Cards (typing status workaround)
  · HTTP proxy support
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

try:
    import aiohttp
    from slack_bolt.async_app import AsyncApp
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
    from slack_sdk.web.async_client import AsyncWebClient
    _SLACK_AVAILABLE = True
except ImportError:
    _SLACK_AVAILABLE = False
    aiohttp = None  # type: ignore
    AsyncApp = Any  # type: ignore
    AsyncSocketModeHandler = Any  # type: ignore
    AsyncWebClient = Any  # type: ignore

from bridge.gateway.config import GatewayConfig, SlackConfig
from bridge.gateway.pid import freyja_home
from bridge.gateway.platforms.base import (
    EventCallback,
    IncomingMessage,
    MessageSource,
    Platform,
    PlatformAdapter,
    SendResult,
    UploadItem,
    truncate_for_platform,
)
from bridge.gateway.platforms.slack_manifest import known_slash_command_names
from bridge.gateway import slack_blocks as _blocks
from bridge.gateway.slack_bindings import ThreadBindings

logger = logging.getLogger(__name__)


SLACK_MAX_MESSAGE_LENGTH = 39_000   # Slack hard cap is 40k; leave room


# Map of standard markdown → Slack mrkdwn for the bits where they
# diverge. Slack supports a subset of CommonMark with non-standard
# emphasis markers (`*bold*` vs `**bold**`, `_italic_` vs `__italic__`).
_MD_TO_SLACK_BOLD = re.compile(r"\*\*([^*\n]+?)\*\*")
_MD_TO_SLACK_ITAL = re.compile(r"__([^_\n]+?)__")
_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^\s)]+)\)")
# Standalone "---" line — CommonMark horizontal rule. Slack mrkdwn
# renders it as literal text, which looks like noise. Drop it.
_MD_HR = re.compile(r"^[ \t]*-{3,}[ \t]*$\n?", re.MULTILINE)
# GFM table rows: any line that starts AND ends with a pipe.
_MD_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
# GFM table separator: ``|---|---|`` (optionally with colons for alignment).
_MD_TABLE_SEP = re.compile(r"^\s*\|\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|\s*$")


def extract_text_from_slack_blocks(blocks: list[dict[str, Any]] | None) -> str:
    """Walk Slack's Block Kit ``blocks`` JSON and reconstruct markdown.

    Slack's modern composer sends rich text as a nested ``blocks``
    tree. The raw ``text`` field is lossy — quoted messages, ordered
    lists, and code blocks degrade to plain paragraphs or vanish.
    Reading the structured tree preserves them so the agent gets the
    fidelity the user actually typed.

    Mirrors the Hermes implementation. Outputs:
      · ``rich_text_section`` → inline text (concat children)
      · ``rich_text_quote``   → ``> `` prefix per nesting level
      · ``rich_text_list``    → ``• `` (bullet) or ``1. 2. 3.`` (ordered)
      · ``rich_text_preformatted`` → fenced ``` code blocks
      · plain ``section`` blocks with ``text.text`` → as-is

    Returns "" if blocks is empty / None — the caller should fall
    back to the message's raw ``text`` field in that case.
    """
    if not blocks:
        return ""
    out_lines: list[str] = []

    def render_elements(els: list[dict[str, Any]] | None) -> str:
        if not els:
            return ""
        parts: list[str] = []
        for el in els:
            t = el.get("type")
            if t == "text":
                parts.append(str(el.get("text") or ""))
            elif t == "link":
                url = str(el.get("url") or "")
                label = str(el.get("text") or url)
                parts.append(f"<{url}|{label}>" if label != url else url)
            elif t == "emoji":
                name = str(el.get("name") or "")
                parts.append(f":{name}:" if name else "")
            elif t == "user":
                uid = str(el.get("user_id") or "")
                parts.append(f"<@{uid}>" if uid else "")
            elif t == "channel":
                cid = str(el.get("channel_id") or "")
                parts.append(f"<#{cid}>" if cid else "")
            elif t == "broadcast":
                rng = str(el.get("range") or "channel")
                parts.append(f"<!{rng}>")
            else:
                # Unknown element type — try to extract a text field.
                inner = el.get("text")
                if isinstance(inner, str):
                    parts.append(inner)
        return "".join(parts)

    def walk_rich_text(block: dict[str, Any], quote_depth: int = 0) -> None:
        for inner in block.get("elements") or []:
            t = inner.get("type")
            prefix = ">" * quote_depth + (" " if quote_depth else "")
            if t == "rich_text_section":
                line = render_elements(inner.get("elements"))
                if line:
                    out_lines.append(prefix + line)
            elif t == "rich_text_quote":
                walk_rich_text(inner, quote_depth=quote_depth + 1)
            elif t == "rich_text_list":
                style = inner.get("style") or "bullet"
                ordered = style == "ordered"
                for idx, item in enumerate(inner.get("elements") or [], start=1):
                    line = render_elements(item.get("elements"))
                    bullet = f"{idx}. " if ordered else "• "
                    if line:
                        out_lines.append(prefix + bullet + line)
            elif t == "rich_text_preformatted":
                code = render_elements(inner.get("elements"))
                if code:
                    out_lines.append("```")
                    for ln in code.splitlines() or [""]:
                        out_lines.append(ln)
                    out_lines.append("```")

    for block in blocks:
        btype = block.get("type")
        if btype == "rich_text":
            walk_rich_text(block)
        elif btype == "section":
            txt = (block.get("text") or {}).get("text")
            if isinstance(txt, str) and txt:
                out_lines.append(txt)
    return "\n".join(out_lines).strip()


def _convert_gfm_tables(content: str) -> str:
    """Convert GFM tables to Slack-friendly form.

    Slack mrkdwn has no table primitive. A naive passthrough leaves
    raw pipes on every row, which is unreadable. Wrap the whole
    table in a fenced code block so columns align in monospace and
    the user sees the structure as a table even though Slack can't
    render it as one.

    A GFM table is: a header row, a separator row (``|---|---|``),
    and one or more body rows — all matching ``^|...|$``.
    """
    lines = content.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if (
            i + 1 < len(lines)
            and _MD_TABLE_ROW.match(lines[i])
            and _MD_TABLE_SEP.match(lines[i + 1])
        ):
            header = lines[i]
            j = i + 2
            while j < len(lines) and _MD_TABLE_ROW.match(lines[j]):
                j += 1
            rows = [header] + lines[i + 2 : j]
            rendered: list[str] = []
            for r in rows:
                cells = [c.strip() for c in r.strip().strip("|").split("|")]
                rendered.append(" | ".join(cells))
            out.append("```")
            out.extend(rendered)
            out.append("```")
            i = j
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _markdown_to_slack(content: str) -> str:
    """Convert common CommonMark idioms to Slack mrkdwn.

    Slack uses:
      *bold*        instead of **bold**
      _italic_      instead of __italic__ (single underscores already work)
      <url|text>    instead of [text](url)
      `inline`      same
      ```block```   same

    GFM tables → fenced code block (columns align in monospace).
    Horizontal rules → stripped (Slack has no divider primitive in
    mrkdwn; the literal ``---`` looks like noise).
    """
    # Tables FIRST so the ``|---|`` separators don't get processed
    # by the HR pass (they wouldn't match — the HR regex requires
    # the line to start with ``-``, not ``|`` — but ordering also
    # documents intent).
    content = _convert_gfm_tables(content)
    content = _MD_HR.sub("", content)
    # Replace **bold** with *bold*. Iterate from inside out by
    # operating on non-greedy matches.
    content = _MD_TO_SLACK_BOLD.sub(r"*\1*", content)
    content = _MD_TO_SLACK_ITAL.sub(r"_\1_", content)
    content = _MD_LINK.sub(r"<\2|\1>", content)
    return content


def _safe_token_preview(token: str) -> str:
    if not token:
        return "(empty)"
    if len(token) < 16:
        return f"{token[:4]}…"
    return f"{token[:6]}…{token[-4:]}"


def _slack_error(exc: BaseException) -> str:
    """The Slack error code when the exception carries one, else the
    exception text. Logging the code (``msg_too_long``) instead of the
    SDK's multi-line message and a traceback keeps one failed append to
    one log line, and lets callers match on it exactly."""
    resp = getattr(exc, "response", None)
    try:
        code = resp.get("error") if resp is not None else None
    except Exception:  # noqa: BLE001
        code = None
    return str(code or exc)


# The largest Slack file the gateway downloads. Slack itself allows 1 GB.
_MAX_DOWNLOAD_BYTES = 100 * 1024 * 1024


def _is_slack_file_url(url: str) -> bool:
    """Whether ``url`` is an https URL on files.slack.com, the only host
    the bot token is sent to for a download."""
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() == "files.slack.com"
        and port in (None, 443)
        and not parts.username
        and not parts.password
    )


async def _read_capped(resp: Any, limit: int) -> bytes | None:
    """The response body, or None when it is longer than ``limit``."""
    length = getattr(resp, "content_length", None)
    if length is not None and length > limit:
        return None
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.content.iter_chunked(1 << 16):
        total += len(chunk)
        if total > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


class SlackAdapter:
    """Slack platform adapter. Owns one ``slack-bolt`` AsyncApp +
    Socket Mode handler + N AsyncWebClient instances (one per
    authenticated workspace)."""

    name = Platform.SLACK.value

    # Per the PlatformAdapter contract: hard cap on a single
    # outbound message in formatted form. The consumer must chunk
    # below this before calling send/edit.
    max_message_chars = SLACK_MAX_MESSAGE_LENGTH

    def format_content(self, content: str) -> str:
        """CommonMark → Slack mrkdwn. Idempotent (re-running on
        already-converted text leaves it unchanged), so it's safe
        for ``send``/``edit`` to call as a defensive last pass on
        whatever the caller hands them."""
        return _markdown_to_slack(content)

    # Cap to prevent unbounded growth of tracking sets — old entries
    # get evicted when we hit these limits.
    _BOT_TS_MAX = 5000
    _MENTIONED_THREADS_MAX = 1000
    _DEDUP_MAX = 5000
    # TTLs in seconds. Past these, entries are considered stale and
    # safe to drop. Dedup uses the platform's redelivery window —
    # Slack's Socket Mode replays at most ~1 minute back on
    # reconnect, so 10 min is generous. Slash contexts use Slack's
    # response_url expiration (30 min); past that the stash is
    # useless anyway.
    _DEDUP_TTL_SEC = 600
    _SLASH_CTX_TTL_SEC = 1800
    # How long we wait after an app_mention event before processing it,
    # to give a possibly-richer message.channels twin (with file
    # attachments) a chance to arrive. Slack delivers the pair within
    # a few tens of ms; 300ms is comfortable headroom. The cost of
    # waiting is a small latency on bare @mentions (no twin arrives,
    # we process after the timeout) — barely noticeable next to the
    # multi-second LLM response time that follows.
    _APP_MENTION_DEFER_MS = 300

    def __init__(
        self,
        *,
        config: dict[str, Any] | None = None,
        slack_config: SlackConfig | None = None,
    ) -> None:
        self.config = config or {}
        # Per-workspace allowlist + behavioral toggles. If not provided,
        # load from ~/.freyja/gateway.yaml.
        self.slack_config: SlackConfig = (
            slack_config if slack_config is not None
            else GatewayConfig.load().slack
        )

        self._on_event: EventCallback | None = None
        self._app: AsyncApp | None = None
        self._handler: AsyncSocketModeHandler | None = None
        self._socket_task: asyncio.Task | None = None
        self._running = False

        # Per-workspace state.
        self._team_clients: dict[str, AsyncWebClient] = {}
        self._team_bot_user_ids: dict[str, str] = {}
        self._channel_team: dict[str, str] = {}      # channel_id → team_id
        self._bot_user_id: str | None = None          # first workspace's bot

        # Mention-gating state, persisted so a daemon restart does not
        # make the bot ignore replies in threads it already joined.
        # Also holds code channels Freyja opened and session titles.
        self.bindings = ThreadBindings()
        # None until the first agents.sessions.setStatus answers; False
        # when Slack warns that the Stop event is not subscribed.
        self.stop_button_available: bool | None = None
        self._session_warnings_seen: set[str] = set()
        # Threads checked against Slack and found not to be ours; bounded
        # so a busy channel cannot make us refetch the same parent.
        self._not_our_threads: dict[str, float] = {}
        self._dedup: dict[str, float] = {}            # event_ts → seen-at monotonic
        # Daemon hooks for the agent-session surface. Each is an async
        # callable taking one dict, set by the gateway after construction.
        self.on_session_stopped: Any = None
        self.on_session_stop_refused: Any = None
        self.on_session_title_changed: Any = None
        self.on_home_opened: Any = None
        self.on_feedback: Any = None
        self.on_code_channel_command: Any = None
        self._denied_notice_at: dict[str, float] = {}  # user_id → last denial notice
        # (team_id, user_id) → (full member?, checked at), for users "*"
        # admits. users.info is asked at most once an hour per user.
        self._member_cache: dict[tuple[str, str], tuple[bool, float]] = {}
        # Latest `app_context_changed` entities per (team_id, user_id) —
        # what the operator was last looking at. Bounded because it is a
        # convenience cache, not state anything depends on.
        self._app_context: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._APP_CONTEXT_MAX = 500
        # app_ids seen posting under a human identity (user-token posts).
        # Diagnostic only — logged once each so the payload shape gets
        # captured the first time it happens. Tiny and self-limiting:
        # a workspace has a handful of apps, not thousands.
        self._seen_app_authors: set[str] = set()
        # Channels that delivered a `message.session` event (logged once).
        self._seen_session_channels: set[str] = set()
        # Deferred app_mention tasks awaiting a possible message.channels
        # twin. When a user @mentions the bot in a channel WITH a file
        # attachment, Slack delivers two events: app_mention (no files)
        # and message.channels (with files). We defer app_mention by
        # DEDUP_DEFER_MS so message.channels can cancel it and provide
        # the rich payload. Keyed by event_ts so we can find the right
        # task to cancel when the twin arrives.
        self._pending_app_mention: dict[str, asyncio.Task[Any]] = {}

        # Slash command response_url stash. Multiple users can run a
        # slash concurrently in the same channel; we key by
        # (chat_id, user_id) so the response routes correctly.
        self._slash_contexts: dict[tuple[str, str], dict[str, Any]] = {}

    # ── lifecycle ──────────────────────────────────────────────

    async def connect(self, on_event: EventCallback, *, listen: bool = True) -> bool:
        """Authenticate with all configured workspaces + start Socket Mode.

        ``listen=False`` authenticates the web clients (so this process can
        still post) but opens no Socket Mode connection. Slack spreads a
        single app's events across every open socket, and dedup is
        per-process, so a second listener splits one mention's
        ``message`` / ``app_mention`` twins across two processes and both
        answer. Only the gateway PID-lock owner may listen.
        """
        if not _SLACK_AVAILABLE:
            logger.error(
                "slack-bolt not installed — run `uv pip install slack-bolt slack-sdk`"
            )
            return False

        self._on_event = on_event

        bot_token_raw = (
            self.config.get("bot_token")
            or os.environ.get("SLACK_BOT_TOKEN")
            or ""
        )
        app_token = (
            self.config.get("app_token")
            or os.environ.get("SLACK_APP_TOKEN")
            or ""
        )

        if not bot_token_raw:
            logger.error(
                "[slack] SLACK_BOT_TOKEN not set — run `freyja setup slack`"
            )
            return False
        if listen and not app_token:
            logger.error(
                "[slack] SLACK_APP_TOKEN not set — Socket Mode requires it"
            )
            return False
        if listen and not app_token.startswith("xapp-"):
            logger.error("[slack] SLACK_APP_TOKEN must start with xapp-")
            return False

        # Comma-split + dedup bot tokens (multi-workspace support).
        bot_tokens = [t.strip() for t in bot_token_raw.split(",") if t.strip()]

        # Merge tokens from ~/.freyja/slack_tokens.json if present (for
        # OAuth-discovered workspaces, future-proofing the path).
        tokens_file = freyja_home() / "slack_tokens.json"
        if tokens_file.exists():
            try:
                saved = json.loads(tokens_file.read_text(encoding="utf-8"))
                for team_id, entry in saved.items():
                    tok = entry.get("token") if isinstance(entry, dict) else None
                    if isinstance(tok, str) and tok and tok not in bot_tokens:
                        bot_tokens.append(tok)
                        team_label = (
                            entry.get("team_name") if isinstance(entry, dict) else None
                        ) or team_id
                        logger.info(
                            "[slack] loaded saved token for workspace %s",
                            team_label,
                        )
            except Exception as exc:  # noqa: BLE001
                logger.warning("[slack] could not parse %s: %s", tokens_file, exc)

        # Close any prior handler (defensive — connect() can re-run on
        # reconnect / config reload paths).
        if self._handler is not None:
            try:
                await self._handler.close_async()
            except Exception:  # noqa: BLE001
                pass
            self._handler = None
            self._app = None

        try:
            primary_token = bot_tokens[0]
            self._app = AsyncApp(token=primary_token)

            # Authenticate each token + capture team_id mapping.
            for token in bot_tokens:
                client = AsyncWebClient(token=token)
                try:
                    auth = await client.auth_test()
                except Exception as exc:  # noqa: BLE001
                    logger.error(
                        "[slack] auth_test failed for token %s: %s",
                        _safe_token_preview(token),
                        exc,
                    )
                    return False
                if not auth.get("ok"):
                    logger.error(
                        "[slack] auth_test rejected for token %s: %s",
                        _safe_token_preview(token),
                        auth.get("error"),
                    )
                    return False
                team_id = auth.get("team_id", "")
                bot_user_id = auth.get("user_id", "")
                team_name = auth.get("team", "?")
                bot_name = auth.get("user", "?")
                self._team_clients[team_id] = client
                self._team_bot_user_ids[team_id] = bot_user_id
                if self._bot_user_id is None:
                    self._bot_user_id = bot_user_id
                logger.info(
                    "[slack] authenticated as @%s in workspace %s (team %s)",
                    bot_name, team_name, team_id,
                )

            if not listen:
                self.bindings.persist = False
                self._running = True
                logger.info(
                    "[slack] send-only (%d workspace(s)) — no Socket Mode; "
                    "the gateway PID-lock owner receives events",
                    len(self._team_clients),
                )
                return True

            self._register_event_handlers()

            self._handler = AsyncSocketModeHandler(self._app, app_token)
            self._socket_task = asyncio.create_task(
                self._handler.start_async(),
                name="slack-socket-mode",
            )
            self._running = True
            logger.info(
                "[slack] Socket Mode handler started (%d workspace(s))",
                len(self._team_clients),
            )
            return True

        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] connect failed: %s", exc)
            return False

    async def disconnect(self) -> None:
        self._running = False
        if self._handler is not None:
            try:
                await self._handler.close_async()
            except Exception as exc:  # noqa: BLE001
                logger.warning("[slack] handler close error: %s", exc)
            self._handler = None
        if self._socket_task is not None and not self._socket_task.done():
            self._socket_task.cancel()
            try:
                await self._socket_task
            except (asyncio.CancelledError, Exception):
                pass
            self._socket_task = None
        self._app = None
        self._team_clients.clear()
        self._team_bot_user_ids.clear()
        self._channel_team.clear()
        self._bot_user_id = None

    # ── event handler registration ────────────────────────────

    def _register_event_handlers(self) -> None:
        assert self._app is not None

        @self._app.event("message")
        async def _handle_message_event(event, body, say):  # noqa: ARG001
            # If an app_mention task is pending for this same event_ts,
            # cancel it — the message.channels event we just got is
            # strictly richer (carries the files array, full subtype
            # info, etc.) and is the authoritative delivery to use.
            event_ts = str(event.get("ts") or "")
            pending = self._pending_app_mention.pop(event_ts, None)
            if pending is not None and not pending.done():
                pending.cancel()
            await self._handle_message(event, body)

        @self._app.event("app_mention")
        async def _handle_app_mention(event, body, say):  # noqa: ARG001
            # Defer processing by a short window so any twin
            # message.channels event (which carries files) can
            # cancel us and handle the inbound itself. The
            # message-event handler above does the cancellation.
            #
            # If no twin arrives (some workspace configurations
            # deliver mentions ONLY as app_mention, or a thread
            # broadcast might fire just one of the two), the
            # deferred task processes the app_mention normally
            # after the window expires.
            event_ts = str(event.get("ts") or "")
            if not event_ts:
                await self._handle_message(event, body)
                return
            # If a deferred task is already in flight for this ts
            # (duplicate Socket Mode delivery during a reconnect
            # window), drop the redundant defer.
            if event_ts in self._pending_app_mention:
                return
            self._pending_app_mention[event_ts] = asyncio.create_task(
                self._handle_app_mention_after_defer(event_ts, event, body)
            )

        # Ack file lifecycle events so Slack doesn't log unhandled-event
        # warnings. The actual files we care about arrive as part of a
        # parent message event.
        @self._app.event("file_shared")
        async def _ack_file_shared(event, say):  # noqa: ARG001
            pass

        @self._app.event("file_created")
        async def _ack_file_created(event, say):  # noqa: ARG001
            pass

        @self._app.event("file_change")
        async def _ack_file_change(event, say):  # noqa: ARG001
            pass

        # Agent-experience context tracking. Slack fires this whenever the
        # user switches what they're looking at (channel, DM, thread,
        # canvas, list) while our app is open. `entities` is ordered by
        # relevance; an empty `context` object means "nothing focused".
        #
        # The subscription earns its keep even though this handler only
        # records: being subscribed is what makes Slack attach `app_context`
        # to subsequent `message.im` events, so the DM handler can see what
        # the operator was looking at when they typed. Feeding that into the
        # prompt is a follow-up — we stash it here so the data exists first.
        #
        # Replaces the Assistant-era `assistant_thread_started` /
        # `assistant_thread_context_changed` pair, which Slack no longer
        # sends now that the app is on agent_view.
        @self._app.event("app_context_changed")
        async def _on_app_context_changed(event, body, say):  # noqa: ARG001
            try:
                self._handle_app_context_changed(event or {}, body)
            except Exception as exc:  # noqa: BLE001
                logger.debug("[slack] app_context_changed ignored: %s", exc)

        # Slash command dispatch: register one regex that matches every
        # known slash so the manifest's set is the source of truth.
        slash_names = [s.lstrip("/") for s in known_slash_command_names()]
        if slash_names:
            slash_pattern = re.compile(
                r"^/(?:" + "|".join(re.escape(n) for n in slash_names) + r")$"
            )
        else:
            slash_pattern = re.compile(r"^/freyja$")

        @self._app.command(slash_pattern)
        async def _handle_slash(ack, command):
            cmd = (command.get("command") or "").lstrip("/")
            await ack(
                response_type="ephemeral",
                text=f"Running `/{cmd}`…",
            )
            await self._handle_slash_command(command)

        # Approve / Deny on an approval card. Both settle the request
        # through ``approval.answer_from_slack``, which counts only the
        # owner's click on that card (first click wins).
        @self._app.action("freyja_approve")
        async def _on_approve(ack, body, respond):
            await ack()
            await self._handle_approval_click(body, respond, approved=True)

        @self._app.action("freyja_deny")
        async def _on_deny(ack, body, respond):
            await ack()
            await self._handle_approval_click(body, respond, approved=False)

        @self._app.action("freyja_skill_promote")
        async def _on_skill_promote(ack, body, respond):
            await ack()
            await self._handle_skill_candidate_click(body, respond, action="promote")

        @self._app.action("freyja_skill_discard")
        async def _on_skill_discard(ack, body, respond):
            await ack()
            await self._handle_skill_candidate_click(body, respond, action="discard")

        # ── Agent session surface ──────────────────────────────────
        # The native Stop button. Slack only renders it when the app is
        # subscribed to this event. On receipt the turn is cancelled;
        # Slack seals the streams it lists itself.
        @self._app.event("agent_session_stopped")
        async def _on_agent_session_stopped(event, body, say):  # noqa: ARG001
            await self._handle_session_stopped(event or {}, body)

        # The operator renamed a session thread in the sidebar.
        @self._app.event("agent_session_title_changed")
        async def _on_agent_session_title_changed(event, body, say):  # noqa: ARG001
            await self._handle_session_title_changed(event or {}, body)

        # Messages tab or Home tab opened: suggested prompts + home view.
        @self._app.event("app_home_opened")
        async def _on_app_home_opened(event, say):  # noqa: ARG001
            await self._handle_home_opened(event or {})

        # Emoji on one of Freyja's messages is feedback.
        @self._app.event("reaction_added")
        async def _on_reaction_added(event, body, say):  # noqa: ARG001
            await self._handle_reaction(event or {}, body)

        @self._app.event("reaction_removed")
        async def _on_reaction_removed(event, say):  # noqa: ARG001
            pass

        # Thumbs up / down under a reply.
        @self._app.action(_blocks.FEEDBACK_ACTION_ID)
        async def _on_feedback_buttons(ack, body, respond):
            await ack()
            await self._handle_feedback_click(body or {}, respond)

        # The "what went wrong" modal after a thumbs down.
        @self._app.view(_blocks.FEEDBACK_NOTE_CALLBACK_ID)
        async def _on_feedback_note(ack, body, view):
            await ack()
            await self._handle_feedback_note(body or {}, view or {})

        # Link buttons on cards open their URL client-side; Slack still
        # sends the interaction and expects an ack.
        @self._app.action(re.compile(r"^freyja_card_link_"))
        async def _on_card_link(ack):
            await ack()

    async def _click_allowed(
        self, body: dict[str, Any], respond: Any, *, owner_only: bool = False,
    ) -> bool:
        """A card's button is as privileged as a message or a slash
        command, so the clicker passes the same allowlist, or must be the
        owner with ``owner_only``. The cards post in the session's chat,
        where everyone in the channel sees them: anyone else is told so
        privately, and the card keeps its buttons."""
        user = body.get("user") or {}
        user_id = str(user.get("id") or "")
        team_id = str((body.get("team") or {}).get("id") or user.get("team_id") or "")
        # The clicker's own workspace, so "*" never admits a Slack Connect user.
        user_team = str(user.get("team_id") or "") or None
        if owner_only:
            if (user_team in (None, team_id)) and self.slack_config.is_owner(team_id, user_id):
                return True
        elif await self._allowed(team_id, user_id, user_team):
            return True
        logger.info(
            "[slack] ignoring a card click from team=%s user=%s — not in allowlist",
            team_id, user_id,
        )
        try:
            await respond(
                response_type="ephemeral",
                replace_original=False,
                text="Only Freyja's owner can answer this.",
            )
        except Exception:  # noqa: BLE001
            logger.debug("[slack] denied click notice failed", exc_info=True)
        return False

    async def _handle_skill_candidate_click(
        self,
        body: dict[str, Any],
        respond: Any,
        *,
        action: str,
    ) -> None:
        """Operator clicked Promote/Discard on a drafter candidate. We
        invoke the confirmation module directly here (we're inside the
        daemon process — confirmation.promote/discard write to disk and
        emit the resolution event). A promoted skill loads in every later
        session, so only the owner's click counts."""
        if not await self._click_allowed(body, respond, owner_only=True):
            return
        actions = body.get("actions") or []
        candidate_id = ""
        if actions:
            candidate_id = str(actions[0].get("value") or "")
        user_id = str((body.get("user") or {}).get("id") or "")
        if not candidate_id:
            return
        try:
            from bridge.knowledge.learning import confirmation
            # H11: confirmation.{promote,discard} do sync fs I/O. Hop to
            # a thread so we don't stall the Slack event loop while a
            # promote flushes SKILL.md.
            if action == "promote":
                result = await asyncio.to_thread(
                    confirmation.promote,
                    candidate_id,
                    actor=f"slack:{user_id}",
                    overwrite=_slack_may_overwrite(candidate_id),
                )
            else:
                result = await asyncio.to_thread(
                    confirmation.discard,
                    candidate_id,
                    actor=f"slack:{user_id}",
                    reason="operator-rejected",
                )
        except Exception:  # noqa: BLE001
            logger.exception("[slack] skill candidate click handler raised")
            return
        # Echo so the desktop tailer forwards the resolution to any
        # connected renderers. H1: include ok so renderers can show a
        # failure toast instead of a fake "Promoted" message.
        try:
            from bridge.freyja_bridge import emit as _emit
            _emit(
                {
                    "type": "skill_candidate_resolved",
                    "candidateId": candidate_id,
                    "action": action,
                    "actor": f"slack:{user_id}",
                    "ok": bool(result.ok),
                    "skillPath": str(result.skill_path) if result.skill_path else None,
                    "reason": result.reason or "",
                }
            )
        except Exception:  # noqa: BLE001
            pass
        if not result.ok:
            # Keep the card and its buttons; replacing it with "✅ promoted —
            # name_collision" claimed success and left nothing to retry.
            try:
                await respond(
                    replace_original=False,
                    text=(
                        f"⚠️ Couldn't {action} this skill draft: "
                        f"{_resolve_failure_text(result.reason)}"
                    ),
                )
            except Exception:  # noqa: BLE001
                logger.exception("skill candidate failure respond failed")
            return
        verb = "promoted" if action == "promote" else "discarded"
        icon = "✅" if action == "promote" else "❌"
        try:
            await respond(
                replace_original=True,
                text=f"{verb} by <@{user_id}>",
                blocks=[
                    {
                        "type": "context",
                        "elements": [
                            {
                                "type": "mrkdwn",
                                "text": f"{icon} *{verb}* by <@{user_id}>"
                                + (f" → `{result.skill_path}`" if result.ok and result.skill_path else "")
                                + (f" — {result.reason}" if not result.ok and result.reason else ""),
                            }
                        ],
                    }
                ],
            )
        except Exception:  # noqa: BLE001
            logger.exception("skill candidate respond failed")

    async def _handle_approval_click(
        self,
        body: dict[str, Any],
        respond: Any,
        *,
        approved: bool,
    ) -> None:
        """Approve or Deny on an approval card. Approving runs what the
        agent asked to (bash, a file write, an MCP tool), so only the owner
        named on the request counts, and only on the card it was posted
        as. Anyone else is told privately and the card keeps its buttons."""
        from bridge.gateway import approval

        user = body.get("user") or {}
        user_id = str(user.get("id") or "")
        team_id = str(user.get("team_id") or (body.get("team") or {}).get("id") or "")
        channel = str((body.get("channel") or {}).get("id") or "")
        message_ts = str((body.get("message") or {}).get("ts") or "")
        actions = body.get("actions") or []
        request_id = str(actions[0].get("value") or "") if actions else ""
        outcome = approval.answer_from_slack(
            request_id,
            user_id=user_id,
            team_id=team_id,
            channel=channel,
            message_ts=message_ts,
            approved=approved,
        )
        if outcome in (approval.NOT_OWNER, approval.WRONG_CARD) or (
            outcome == approval.UNKNOWN and not self.slack_config.is_owner(team_id, user_id)
        ):
            logger.info(
                "[slack] approval click from team=%s user=%s refused (%s)",
                team_id, user_id, outcome,
            )
            try:
                await respond(
                    response_type="ephemeral",
                    replace_original=False,
                    text="Only Freyja's owner can answer this.",
                )
            except Exception:  # noqa: BLE001
                logger.debug("[slack] refused click notice failed", exc_info=True)
            return
        if outcome == approval.ANSWERED:
            verb = "approved" if approved else "denied"
            icon = ":white_check_mark:" if approved else ":x:"
            text = f"{icon} *{verb}* by <@{user_id}>"
        elif outcome == approval.EXPIRED:
            text = ":hourglass: This request expired, so it was denied."
        else:
            text = "This request is no longer open."
        # Replace the buttons so nobody can click again, and leave a trail.
        try:
            await respond(
                replace_original=True,
                text=text,
                blocks=approval.closed_card_blocks(text),
            )
        except Exception:  # noqa: BLE001
            logger.exception("approval respond failed")

    # ── inbound message processing ─────────────────────────────

    async def _handle_app_mention_after_defer(
        self,
        event_ts: str,
        event: dict[str, Any],
        body: dict[str, Any] | None = None,
    ) -> None:
        """Process an app_mention after a brief delay.

        The delay window gives a possible message.channels twin
        (carrying file attachments Slack strips from app_mention
        events) a chance to arrive and cancel us. If we get past
        the sleep, no twin showed up — process normally.

        Cleanup of the ``_pending_app_mention`` slot happens here too
        so a follow-up cancellation can't race against a stale entry.
        """
        try:
            await asyncio.sleep(self._APP_MENTION_DEFER_MS / 1000.0)
        except asyncio.CancelledError:
            # message.channels arrived and cancelled us; the message
            # handler is processing the rich version, nothing to do.
            self._pending_app_mention.pop(event_ts, None)
            return
        # Clear our slot BEFORE handing off, so a later cancel during
        # the (possibly slow) handle_message call can't accidentally
        # cancel an unrelated future task that reused this ts.
        self._pending_app_mention.pop(event_ts, None)

        # The twin didn't arrive inside the defer window — but for
        # mentions WITH attachments Slack can delay the file-carrying
        # ``message.channels`` event by tens of seconds (file
        # processing), long past any reasonable defer. Processing the
        # fileless app_mention now and the rich twin later means TWO
        # agent turns for one message. So: ask the Web API for the
        # authoritative message, graft any files onto this event, and
        # stamp BOTH richness dedup keys so the late twin (and any
        # fileless redelivery) drops instead of re-triggering.
        fetched_ok = False
        if not event.get("files"):
            channel = str(event.get("channel") or "")
            if channel:
                try:
                    files = await self._fetch_message_files(
                        channel, event_ts, team_id=event.get("team")
                    )
                    fetched_ok = True
                    if files:
                        event = dict(event)
                        event["files"] = files
                        logger.info(
                            "[slack] app_mention ts=%s enriched with %d "
                            "file(s) fetched from the authoritative message",
                            event_ts,
                            len(files),
                        )
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "[slack] app_mention file fetch failed for ts=%s",
                        event_ts,
                        exc_info=True,
                    )
        try:
            await self._handle_message(event, body)
        except Exception:  # noqa: BLE001
            logger.exception("deferred app_mention handler raised")
        # _handle_message stamped the key matching THIS event's
        # richness; stamp the other variant too so the twin can't pass
        # dedup as a "new" invocation. Skip when the authoritative
        # fetch failed — in that degraded case a late files twin is
        # still the only way the agent ever sees the attachments, so
        # keep the old double-invocation behavior as the fallback.
        if event_ts and (fetched_ok or event.get("files")):
            other_key = (
                event_ts if event.get("files") else f"{event_ts}|f"
            )
            self._dedup.setdefault(other_key, time.monotonic())

    async def _fetch_message_files(
        self,
        channel: str,
        ts: str,
        *,
        team_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch the ``files`` array of one message by ts.

        ``conversations.replies`` accepts either a thread parent or any
        message inside a thread, and for an unthreaded message returns
        just that message — so it covers every placement a mention can
        have. Returns [] when the message carries no files.
        """
        client = self._get_client(channel, team_id=str(team_id or "") or None)
        if client is None:
            return []
        resp = await client.conversations_replies(
            channel=channel, ts=ts, limit=1, inclusive=True
        )
        for m in resp.get("messages") or []:
            if str(m.get("ts") or "") == ts:
                return list(m.get("files") or [])
        return []

    _DENIED_NOTICE_COOLDOWN_SEC = 3600.0

    async def _tell_denied(
        self,
        event: dict[str, Any],
        channel_id: str,
        team_id: str,
        user_id: str,
        text: str,
    ) -> None:
        """Answer a denied user once, but only if they spoke TO the bot.

        The bot sees every message in the channels it joins, and nearly all
        denials are chatter that was never meant for it, so replying to
        those would be spam. A DM or an @mention is a real attempt to reach
        Freyja; staying silent there looks like an outage. The reply is
        ephemeral (only the sender sees it) and rate-limited per user.
        """
        try:
            if not user_id or event.get("bot_id"):
                return
            is_dm = event.get("channel_type") == "im"
            bot_id = self._team_bot_user_ids.get(team_id) or self._bot_user_id
            mentioned = bool(bot_id) and f"<@{bot_id}>" in (text or "")
            if not (is_dm or mentioned):
                return
            now = time.monotonic()
            last = self._denied_notice_at.get(user_id)
            if last is not None and now - last < self._DENIED_NOTICE_COOLDOWN_SEC:
                return
            self._denied_notice_at[user_id] = now
            client = self._get_client(channel_id, team_id)
            if client is None:
                return
            kwargs: dict[str, Any] = {
                "channel": channel_id,
                "user": user_id,
                "text": (
                    "I'm not set up to answer you in this workspace yet. "
                    "Ask my owner to add you."
                ),
            }
            thread_ts = event.get("thread_ts")
            if thread_ts:
                kwargs["thread_ts"] = thread_ts
            await client.chat_postEphemeral(**kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("[slack] denied-user notice failed", exc_info=True)

    async def _handle_message(
        self, event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> None:
        # Dedup: Socket Mode can redeliver after reconnect, AND Slack
        # double-fires @mentions in channels as both ``app_mention`` and
        # ``message.channels`` with the same ts. We can't just drop the
        # second event in the latter case: ``app_mention`` payloads omit
        # the ``files`` array, while ``message.channels`` includes it.
        # Naive dedup → text-only ``app_mention`` wins, attached images
        # never make it to the agent ("No image came through" responses).
        #
        # Strategy: the dedup key bakes in a coarse "richness" tag
        # (whether the event carries files). Two events with the same
        # ts but different richness pass through as separate
        # invocations, and the agent gets the richer one's content.
        # The downside is we may call the agent twice for a mention
        # with files — but the second call sees the prior call as
        # in-flight via the session's queueing mechanism, so it
        # queues behind it rather than racing.
        event_ts = str(event.get("ts") or "")
        has_files = bool(event.get("files"))
        dedup_key = f"{event_ts}|f" if has_files else event_ts
        if dedup_key and dedup_key in self._dedup:
            return
        if dedup_key:
            now = time.monotonic()
            self._dedup[dedup_key] = now
            # TTL-evict periodically rather than on every message.
            # The common case is O(1) insert; the prune sweep runs
            # only when we cross the size cap, which on a busy
            # channel happens every few thousand messages.
            if len(self._dedup) > self._DEDUP_MAX:
                cutoff = now - self._DEDUP_TTL_SEC
                self._dedup = {
                    k: v for k, v in self._dedup.items() if v >= cutoff
                }
                if len(self._dedup) > self._DEDUP_MAX:
                    # Still oversize after TTL drop (extreme volume) —
                    # fall back to oldest-half eviction so we always
                    # bound memory.
                    items = sorted(self._dedup.items(), key=lambda kv: kv[1])
                    self._dedup = dict(items[len(items) // 2 :])

        # Filter bot messages — never respond to ourselves (echo loop).
        # MUST check against the bot's user_id in EVERY workspace, not
        # just the primary one. In a multi-workspace install the
        # secondary workspace's bot has a different user_id, and a
        # naive ``user_id == self._bot_user_id`` check lets the bot's
        # own messages from that workspace flow through inbound
        # processing, triggering a response → echo loop.
        subtype = event.get("subtype")
        bot_id = event.get("bot_id")
        user_id = event.get("user", "")
        if bot_id or subtype == "bot_message":
            known_bot_ids = set(self._team_bot_user_ids.values())
            if self._bot_user_id:
                known_bot_ids.add(self._bot_user_id)
            if user_id in known_bot_ids:
                return

        # App-authored messages that are NOT bot messages: something
        # posted this under a human's identity using a user token (a
        # user-scoped MCP server, an integration acting as the operator).
        # Those bypass the bot filter above — they carry the human's
        # user id and no bot_id — so they re-enter as fresh input and
        # cost a turn. We do NOT drop them: Slack's message-event
        # reference doesn't document this payload, and an `app_id` here
        # can equally belong to a legitimate integration the operator
        # deliberately routes into a thread. Dropping on a guess would
        # silently swallow real messages, which is worse than the echo.
        #
        # So: capture the shape once per app so the next occurrence is
        # self-explanatory, and leave the routing decision to whoever
        # reads it. See FREYJA_LOG_APP_AUTHORED to force it on.
        app_id = event.get("app_id")
        app_post = bool(app_id) and not bot_id
        if app_post and not self.slack_config.accept_app_posts:
            # An app posting under a person's name carries that person's
            # id, the owner's included (Freyja's own user-token posts are
            # among them). It would pass the allowlist as that person, so
            # it starts no turn unless slack.accept_app_posts is on, and
            # then only as untrusted content.
            if app_id not in self._seen_app_authors:
                self._seen_app_authors.add(app_id)
                logger.info(
                    "[slack] dropping messages app_id=%s posts as user=%s "
                    "(slack.accept_app_posts is off)", app_id, user_id or "?",
                )
            return
        if app_id and app_id not in self._seen_app_authors:
            self._seen_app_authors.add(app_id)
            logger.info(
                "[slack] first message from app_id=%s posted as user=%s "
                "(no bot_id) — an app is posting under a human identity. "
                "subtype=%r keys=%s",
                app_id,
                user_id or "?",
                subtype,
                sorted(event.keys()),
            )
        # Skip non-content messages (edits, deletes).
        if subtype in {"message_changed", "message_deleted"}:
            return

        # Prefer the structured ``blocks`` tree over the raw ``text``
        # field when both are present. Slack's modern WYSIWYG composer
        # writes rich content (quotes, lists, code) into blocks; the
        # ``text`` field is a lossy fallback that omits or flattens
        # quoted/forwarded content. If parsing yields something
        # non-trivial we use it; otherwise we fall back to ``text``.
        text = (event.get("text") or "").strip()
        blocks_text = extract_text_from_slack_blocks(event.get("blocks"))
        if blocks_text and len(blocks_text) > len(text):
            # blocks fully covers what's in text (and then some) —
            # prefer the richer rendering.
            text = blocks_text
        channel_id = event.get("channel") or ""
        ts = event_ts
        team_id = event.get("team") or event.get("team_id") or ""

        if not channel_id:
            return

        # The channel's own workspace comes from the envelope, never from
        # the message: a message's ``team`` is its author's. In a channel
        # shared with another organization one external message would move
        # the channel to that workspace, and the operator's own Stop and
        # reactions there (which name no team) would be refused.
        home_team = str((body or {}).get("team_id") or "")
        if home_team in self._team_clients:
            self._channel_team[channel_id] = home_team

        # Resolve missing team_id. Slack omits it on some Socket Mode
        # payloads (thread broadcasts, edits, file_share subtypes).
        # Three fallback tiers:
        #   1. channel→team cache populated from the envelopes of events
        #      on the same channel
        #   2. for single-workspace installs (the common case), default
        #      to the only authenticated team — there's no ambiguity
        #      about where the message came from
        #   3. give up, allowlist will deny
        # Without (2), the FIRST message in a channel after a daemon
        # restart silently fails because the channel cache is empty
        # AND the event payload doesn't carry team. The user-visible
        # symptom is "the bot won't respond in this thread, but if I
        # start a fresh @mention thread it works" — because the new
        # top-level mention's event happens to carry team_id, which
        # populates the cache for subsequent thread replies.
        if not team_id:
            cached = self._channel_team.get(channel_id, "")
            if cached:
                team_id = cached
            elif len(self._team_clients) == 1:
                team_id = next(iter(self._team_clients.keys()))

        # Workspace/user allowlist enforcement. When the operator
        # configures gateway.yaml's `slack.allowed_user_ids`, we deny
        # everyone outside the allowlist before routing further.
        # Unattended Slack with no allowlist is footgun-grade — we
        # refuse to process anything from a workspace not explicitly
        # opted in. The author's own team keeps "*" from admitting a
        # Slack Connect user when the team above came from the channel.
        if not await self._allowed(team_id, user_id, self._user_team(event, body)):
            logger.info(
                "[slack] denying message from team=%s user=%s — not in allowlist",
                team_id, user_id,
            )
            await self._tell_denied(event, channel_id, team_id, user_id, text)
            return

        # Diagnostic: if Slack delivered a message with no files but it
        # was a file-share-style event (subtype hints at it OR an upload
        # is in flight), log so we can tell whether the issue is "Slack
        # didn't send us files" vs "we mishandled files we received."
        # Helps debug the "user sends an image, bot says no image came
        # through" failure mode.
        files_in_event = event.get("files") or []
        if not files_in_event and subtype in {"file_share", "file_comment"}:
            logger.warning(
                "[slack] event ts=%s has subtype=%s but no files array — "
                "likely missing files:read scope OR file upload still in "
                "progress. Reinstall the app in the workspace if scope is "
                "absent.",
                event_ts, subtype,
            )
        elif files_in_event:
            logger.info(
                "[slack] event ts=%s carries %d file(s): %s",
                event_ts, len(files_in_event),
                [f.get("mimetype") or f.get("name") for f in files_in_event[:3]],
            )

        # DM vs channel detection.
        channel_type = event.get("channel_type") or ""
        if not channel_type and channel_id.startswith("D"):
            channel_type = "im"
        is_dm = channel_type in {"im", "mpim"}

        bot_uid = self._team_bot_user_ids.get(team_id, self._bot_user_id)
        event_thread_ts = event.get("thread_ts")
        is_thread_reply = bool(event_thread_ts and event_thread_ts != ts)
        is_mentioned = bool(bot_uid and f"<@{bot_uid}>" in text)
        # A code channel Freyja opened: every message is for it, no
        # mention needed, and the whole channel is one session.
        is_code = self.bindings.is_code_channel(channel_id)
        if channel_type == "session" and channel_id not in self._seen_session_channels:
            self._seen_session_channels.add(channel_id)
            logger.info(
                "[slack] first message.session delivery: channel=%s thread=%s keys=%s",
                channel_id, event_thread_ts, sorted(event.keys()),
            )

        # Mention gating in channels: respond if mentioned OR if inside
        # a thread the bot was already mentioned in OR if replying to a
        # message the bot sent. The persisted bindings cover restarts;
        # when they miss, the thread parent is checked once against
        # Slack (bot author or Freyja metadata) before giving up.
        if not is_dm and not is_code and bot_uid:
            if not is_mentioned:
                reply_to_bot_thread = (
                    is_thread_reply and self.bindings.has_message_ts(event_thread_ts)
                )
                in_mentioned_thread = self.bindings.has_thread(event_thread_ts)
                if not reply_to_bot_thread and not in_mentioned_thread:
                    if not (
                        is_thread_reply
                        and await self._thread_is_ours(channel_id, event_thread_ts, team_id)
                    ):
                        return

        # Strip the bot mention from the text + remember the thread so
        # future thread messages auto-respond without re-mention.
        if is_mentioned and bot_uid:
            text = text.replace(f"<@{bot_uid}>", "").strip()
            if event_thread_ts:
                self.bindings.add_thread(event_thread_ts)

        # Compute thread_id used as part of the session key. For DMs +
        # channel mentions outside of a thread, we use ts so each
        # top-level interaction gets its own session. For thread
        # replies, use the thread root. A code channel is one session
        # and answers at the top level.
        if is_code:
            thread_for_key = None
        elif event_thread_ts:
            thread_for_key = event_thread_ts
        elif not is_dm:
            thread_for_key = ts   # channel mention → its own thread/session
        else:
            thread_for_key = None  # DM top-level → workspace-DM session

        # Download any attached files.
        attachments: list[dict[str, Any]] = []
        files = event.get("files") or []
        if files and self._team_clients:
            client = self._get_client(channel_id, team_id)
            client_token = self._token_for_client(client) if client else None
            if client_token:
                for file_obj in files:
                    saved = await self._download_file(file_obj, client_token)
                    if saved:
                        attachments.append(saved)

        # Resolve user display name (best-effort).
        user_name = await self._resolve_user_name(user_id, team_id) if user_id else None

        chat_type = "dm" if is_dm else ("code" if is_code else "channel")
        author_team = self._user_team(event, body)
        if app_post:
            sender_trust = "app"
        elif bot_id:
            sender_trust = "bot"
        elif author_team is not None and author_team != team_id:
            sender_trust = "external"
        elif self.slack_config.is_owner(team_id, user_id):
            sender_trust = "operator"
        else:
            sender_trust = "member"
        source = MessageSource(
            platform=Platform.SLACK,
            workspace_id=team_id or "_unknown",
            chat_type=chat_type,
            chat_id=channel_id,
            user_id=user_id or None,
            user_name=user_name,
            thread_id=thread_for_key,
            message_id=ts,
            is_bot=bool(bot_id),
            sender_trust=sender_trust,
        )

        message = IncomingMessage(
            source=source,
            text=text,
            attachments=attachments,
            received_at=time.time(),
        )

        if self._on_event is not None:
            try:
                await self._on_event(message)
            except Exception:  # noqa: BLE001
                logger.exception("[slack] on_event callback raised")

    async def _handle_slash_command(self, command: dict[str, Any]) -> None:
        cmd = (command.get("command") or "").lstrip("/")
        args_text = (command.get("text") or "").strip()
        channel_id = command.get("channel_id") or ""
        user_id = command.get("user_id") or ""
        team_id = command.get("team_id") or ""
        response_url = command.get("response_url") or ""
        trigger_id = command.get("trigger_id") or ""

        # Audit: log every slash command at the moment Slack delivers
        # it. Without this, a slash that drops before reaching the
        # gateway router (allowlist denial, missing channel, regex
        # mismatch) is completely invisible — exactly the failure mode
        # that left "did /reset actually fire?" unanswerable.
        args_preview = (args_text[:80] + "…") if len(args_text) > 80 else args_text
        logger.info(
            "[slack] slash dispatched: cmd=/%s args=%r channel=%s team=%s user=%s",
            cmd, args_preview, channel_id, team_id, user_id,
        )

        if not channel_id or not cmd:
            logger.warning(
                "[slack] slash dispatch dropped: missing channel_id or cmd (cmd=%r channel=%r)",
                cmd, channel_id,
            )
            return

        # Same allowlist gate as inbound messages — slash commands are
        # equally privileged. Reject before routing.
        if not await self._allowed(team_id, user_id, command.get("user_team") or None):
            logger.info(
                "[slack] denying /%s from team=%s user=%s — not in allowlist",
                cmd, team_id, user_id,
            )
            return

        # Stash the response_url so the next send() routes ephemerally
        # to this user (matches Hermes pattern, prevents leaking slash
        # responses to the rest of a channel).
        if response_url and user_id:
            now = time.monotonic()
            # Sweep stale stashes (>30 min — response_url has expired
            # by then anyway). Cheap because the dict only holds
            # in-flight slashes, not the full message history.
            cutoff = now - self._SLASH_CTX_TTL_SEC
            stale_keys = [
                k for k, v in self._slash_contexts.items()
                if v.get("stashed_at", 0) < cutoff
            ]
            for k in stale_keys:
                self._slash_contexts.pop(k, None)
            self._slash_contexts[(channel_id, user_id)] = {
                "response_url": response_url,
                "trigger_id": trigger_id,
                "command": cmd,
                "stashed_at": now,
            }

        # Resolve user display name.
        user_name = await self._resolve_user_name(user_id, team_id) if user_id else None

        # Slash commands are always treated as DMs in terms of
        # routing — we always respond to the issuer specifically.
        # Session key keeps the workspace + user separation correct.
        chat_type = "dm" if channel_id.startswith("D") else "channel"

        source = MessageSource(
            platform=Platform.SLACK,
            workspace_id=team_id or "_unknown",
            chat_type=chat_type,
            chat_id=channel_id,
            user_id=user_id or None,
            user_name=user_name,
            thread_id=None,
            message_id=None,
            sender_trust=(
                "operator" if self.slack_config.is_owner(team_id, user_id) else "member"
            ),
        )

        message = IncomingMessage(
            source=source,
            text=f"/{cmd} {args_text}".strip(),
            received_at=time.time(),
            is_slash_command=True,
            slash_command_name=cmd,
            slash_command_args=args_text,
            raw={"response_url": response_url},
        )

        if self._on_event is not None:
            try:
                await self._on_event(message)
            except Exception:  # noqa: BLE001
                logger.exception("[slack] slash on_event raised")

    # ── outbound: send / edit / upload ────────────────────────

    async def send(
        self,
        chat_id: str,
        content: str,
        *,
        reply_to: str | None = None,
        thread_id: str | None = None,
        ephemeral_user_id: str | None = None,
        raw_hint: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        team_id: str | None = None,
    ) -> SendResult:
        """``team_id`` names the workspace whose token posts. Without it
        the channel's workspace comes from inbound events, and a
        send-only adapter, which never sees one, uses the first."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id, team_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")

        # If this came from a slash command, use the response_url stash
        # to deliver as an ephemeral message replacing the "Running…" ack.
        slash_ctx = self._pop_slash_context_for(chat_id, ephemeral_user_id, raw_hint)
        if slash_ctx:
            return await self._send_slash_ephemeral(slash_ctx, content)

        # Flag links to hosts that do not exist before they reach the
        # thread. See bridge/gateway/link_check.py.
        from bridge.gateway.link_check import annotate_unresolved

        content = await annotate_unresolved(content)

        # Format defensively — idempotent, so callers that already
        # formatted (the stream consumer's chunking path) pass through
        # unchanged. Callers that hand us raw markdown (slash replies,
        # short status posts in run.py) get correct conversion.
        formatted = self.format_content(content)
        # Strict single-message contract: a successful send maps to
        # EXACTLY ONE Slack message. If the formatted content is too
        # large, we return an error instead of silently splitting; the
        # old split-loop only recorded the last chunk's ts as the
        # SendResult.message_id, which made the stream consumer's
        # anchor list track only the trailing message — every leading
        # message it posted became an orphan that the consumer
        # couldn't edit on later flushes, producing the visible
        # duplication on long responses. Callers that need to send
        # more than one message worth of content must chunk first
        # (use ``format_content`` + ``truncate_for_platform`` with
        # ``max_message_chars``).
        if len(formatted) > self.max_message_chars:
            return SendResult(
                ok=False,
                error=(
                    f"content exceeds max_message_chars "
                    f"({len(formatted)} > {self.max_message_chars}); "
                    f"caller must chunk before calling send"
                ),
            )
        kwargs: dict[str, Any] = {
            # No link previews: Slack would fetch any URL the reply names.
            "unfurl_links": False,
            "unfurl_media": False,
            "channel": chat_id,
            "text": formatted,
            "mrkdwn": True,
        }
        if thread_id:
            kwargs["thread_ts"] = thread_id
        if metadata:
            kwargs["metadata"] = metadata
        try:
            result = await client.chat_postMessage(**kwargs)
            sent_ts = (result or {}).get("ts") if result else None
            if sent_ts:
                self.bindings.add_message_ts(str(sent_ts))
                if thread_id:
                    self.bindings.add_message_ts(str(thread_id))
            # A proactive DM (no thread_id) ROOTS a new thread under the
            # agent experience, where every DM is a thread shown in the
            # Messages-tab timeline. Untitled, they all read "Freyja" and
            # the operator cannot tell a build notification from a
            # scheduled briefing without opening each one. Title it from
            # the message itself.
            if sent_ts and not thread_id and chat_id.startswith("D"):
                await self._title_thread(client, chat_id, str(sent_ts), content)
            return SendResult(
                ok=True,
                message_id=str(sent_ts) if sent_ts else None,
                raw=result,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] send failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def edit(
        self,
        chat_id: str,
        message_id: str,
        content: str,
    ) -> SendResult:
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        # Idempotent format pass — see ``send`` for rationale.
        formatted = self.format_content(content)
        # Strict size contract. The old code silently truncated to
        # ``[: max - 50] + "\n…(continued)"`` and never delivered the
        # tail, which produced visibly truncated responses on long
        # turns. Failing the edit gives the caller (the stream
        # consumer) a clear signal to split into a new anchor instead.
        if len(formatted) > self.max_message_chars:
            return SendResult(
                ok=False,
                error=(
                    f"content exceeds max_message_chars "
                    f"({len(formatted)} > {self.max_message_chars}); "
                    f"caller must chunk before calling edit"
                ),
            )
        try:
            result = await client.chat_update(
                channel=chat_id,
                ts=message_id,
                text=formatted,
                mrkdwn=True,
            )
            return SendResult(ok=True, message_id=message_id, raw=result)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, error=str(exc))

    # ── Streaming surface — Slack Thinking Steps (chat.startStream et al)

    async def start_stream(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
        markdown_text: str | None = None,
        chunks: list[Any] | None = None,
        task_display_mode: str | None = "timeline",
        raw_hint: dict[str, Any] | None = None,
        recipient_team_id: str | None = None,
        recipient_user_id: str | None = None,
        username: str | None = None,
    ) -> SendResult:
        """Wrap ``chat.startStream``. thread_id is required by the API
        — Slack's streaming methods don't support top-level messages.
        For DM top-level inbound where reply_in_thread is off, the
        caller should pass the inbound message's ts as thread_id;
        that anchors the stream as a thread reply on the user's
        message rather than failing."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        if not thread_id:
            # Code channels take top-level streams: Slack documents
            # thread_ts="0" as "no thread" for chat.startStream.
            if not self.bindings.is_code_channel(chat_id):
                return SendResult(
                    ok=False,
                    error="thread_id required for chat.startStream",
                )
            thread_id = "0"
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "thread_ts": thread_id,
        }
        if markdown_text is not None:
            kwargs["markdown_text"] = markdown_text
        if chunks:
            kwargs["chunks"] = chunks
        if task_display_mode:
            kwargs["task_display_mode"] = task_display_mode
        if username:
            kwargs["username"] = username
        # Required to put the message into actual streaming state.
        # Without these, chat.startStream returns 200/ts but the
        # message stays non-streaming and every subsequent
        # appendStream rejects with "message_not_in_streaming_state".
        if recipient_team_id:
            kwargs["recipient_team_id"] = recipient_team_id
        if recipient_user_id:
            kwargs["recipient_user_id"] = recipient_user_id
        try:
            res = await client.chat_startStream(**kwargs)
            ts = res.get("ts") if hasattr(res, "get") else None
            if ts:
                self.bindings.add_message_ts(str(ts))
                if thread_id and thread_id != "0":
                    # The thread root is now one Freyja answers in.
                    self.bindings.add_message_ts(str(thread_id))
            return SendResult(ok=bool(res.get("ok")), message_id=ts, raw=getattr(res, "data", None) or {})
        except Exception as exc:  # noqa: BLE001
            code = _slack_error(exc)
            logger.warning("[slack] chat.startStream failed: %s", code, exc_info=code == str(exc))
            return SendResult(ok=False, error=code)

    async def append_stream(
        self,
        chat_id: str,
        stream_id: str,
        *,
        markdown_text: str | None = None,
        chunks: list[Any] | None = None,
    ) -> SendResult:
        """Wrap ``chat.appendStream``. Either markdown_text or chunks
        (or both) should be non-empty — calling with neither is a no-op
        and we'd burn a rate-limit slot for nothing, so we short-circuit."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        if not markdown_text and not chunks:
            return SendResult(ok=True, message_id=stream_id)
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "ts": stream_id,
        }
        if markdown_text is not None:
            kwargs["markdown_text"] = markdown_text
        if chunks:
            kwargs["chunks"] = chunks
        try:
            res = await client.chat_appendStream(**kwargs)
            return SendResult(ok=bool(res.get("ok")), message_id=stream_id, raw=getattr(res, "data", None) or {})
        except Exception as exc:  # noqa: BLE001
            code = _slack_error(exc)
            logger.warning("[slack] chat.appendStream failed: %s", code, exc_info=code == str(exc))
            return SendResult(ok=False, error=code)

    async def stop_stream(
        self,
        chat_id: str,
        stream_id: str,
        *,
        markdown_text: str | None = None,
        chunks: list[Any] | None = None,
        blocks: list[Any] | None = None,
        metadata: dict[str, Any] | None = None,
        session_status: str | None = None,
    ) -> SendResult:
        """Wrap ``chat.stopStream``.

        ``blocks`` land under the streamed content (image previews,
        the feedback buttons). ``metadata`` stamps the message with the
        session key. ``session_status`` is what the agent session shows
        once the stream is sealed (``active`` by default on Slack's side).
        """
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "ts": stream_id,
        }
        if markdown_text is not None:
            kwargs["markdown_text"] = markdown_text
        if chunks:
            kwargs["chunks"] = chunks
        if blocks:
            kwargs["blocks"] = blocks
        if metadata:
            kwargs["metadata"] = metadata
        if session_status:
            kwargs["session_status"] = session_status
        try:
            res = await client.chat_stopStream(**kwargs)
            return SendResult(ok=bool(res.get("ok")), message_id=stream_id, raw=getattr(res, "data", None) or {})
        except Exception as exc:  # noqa: BLE001
            code = _slack_error(exc)
            logger.warning("[slack] chat.stopStream failed: %s", code, exc_info=code == str(exc))
            return SendResult(ok=False, error=code)

    async def read_message(self, chat_id: str, message_id: str) -> SendResult:
        """Fetch one message as Slack stores it: blocks, text, metadata.

        A sealed streamed message comes back with its prose as
        ``rich_text`` blocks and its cards as ``task_card`` blocks, which
        is what the stream consumer folds after the seal. Works for a
        thread reply and for a top-level message.
        """
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        try:
            res = await client.conversations_replies(
                channel=chat_id, ts=message_id, limit=1, inclusive=True,
                include_all_metadata=True,
            )
            msgs = res.get("messages") or []
            msg = next((m for m in msgs if str(m.get("ts")) == str(message_id)), None)
            if msg is None:
                res = await client.conversations_history(
                    channel=chat_id, latest=message_id, inclusive=True, limit=1,
                    include_all_metadata=True,
                )
                msgs = res.get("messages") or []
                msg = next((m for m in msgs if str(m.get("ts")) == str(message_id)), None)
        except Exception as exc:  # noqa: BLE001
            code = _slack_error(exc)
            logger.warning("[slack] message readback failed: %s", code, exc_info=code == str(exc))
            return SendResult(ok=False, error=code)
        if msg is None:
            return SendResult(ok=False, error="message_not_found")
        return SendResult(ok=True, message_id=message_id, raw=dict(msg))

    async def update_message_blocks(
        self,
        chat_id: str,
        message_id: str,
        *,
        blocks: list[Any],
        text: str,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """``chat.update`` with Block Kit blocks. ``text`` is the
        notification fallback. ``metadata`` is sent again because an
        update without it drops the message's metadata."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "ts": message_id,
            "blocks": blocks,
            "text": text,
        }
        if metadata:
            kwargs["metadata"] = metadata
        try:
            res = await client.chat_update(**kwargs)
            return SendResult(
                ok=bool(res.get("ok")), message_id=message_id,
                raw=getattr(res, "data", None) or {},
            )
        except Exception as exc:  # noqa: BLE001
            code = _slack_error(exc)
            logger.warning(
                "[slack] chat.update (blocks) failed: %s", code, exc_info=code == str(exc),
            )
            return SendResult(ok=False, error=code)

    async def upload_file(
        self,
        chat_id: str,
        path: str,
        *,
        thread_id: str | None = None,
        filename: str | None = None,
        title: str | None = None,
    ) -> SendResult:
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        try:
            kwargs: dict[str, Any] = {
                "channel": chat_id,
                "file": path,
                "filename": filename or Path(path).name,
            }
            if title:
                kwargs["title"] = title
            if thread_id:
                kwargs["thread_ts"] = thread_id
            result = await client.files_upload_v2(**kwargs)
            return SendResult(
                ok=True,
                message_id=(result.get("file") or {}).get("id"),
                raw=result,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] file upload failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def upload_file_unshared(
        self,
        item: UploadItem,
    ) -> SendResult:
        """Upload a single file to Slack WITHOUT sharing it to any
        channel. The returned ``message_id`` is the Slack file id
        (``F...``), suitable for use in a Block Kit image block's
        ``slack_file`` field. Used by the Thinking-Steps stream
        consumer to attach generated images inside the streaming
        message envelope (chat.stopStream's ``blocks`` param) instead
        of as a separate thread message.

        Slack's files.completeUploadExternal accepts channel_id as
        optional; omitting it creates the file but leaves it
        unattached. When the file_id is referenced from a Block Kit
        block on a chat.* call, Slack grants visibility automatically
        to anyone who can see the parent message.
        """
        if not self._app:
            return SendResult(ok=False, error="not connected")
        # Pick any authenticated workspace's client — file uploads
        # aren't channel-scoped, so any token works. Prefer the first
        # one.
        client = next(iter(self._team_clients.values()), None)
        if client is None:
            return SendResult(ok=False, error="no authenticated client")
        try:
            kwargs: dict[str, Any] = {
                "filename": item.filename or (
                    Path(item.path).name if item.path else "file.bin"
                ),
            }
            if item.title:
                kwargs["title"] = item.title
            if item.data is not None:
                kwargs["content"] = item.data
            elif item.path:
                kwargs["file"] = item.path
            else:
                return SendResult(ok=False, error="UploadItem has neither data nor path")
            res = await client.files_upload_v2(**kwargs)
            # files_upload_v2 returns a `files` list (one entry per
            # uploaded file). For a single upload, take [0]. Falls back
            # to ``file`` shape used by some SDK versions.
            files = res.get("files") or []
            file_id: str | None = None
            if files:
                file_id = (files[0] or {}).get("id")
            if not file_id:
                file_id = (res.get("file") or {}).get("id")
            if not file_id:
                return SendResult(
                    ok=False,
                    error=f"upload succeeded but no file_id in response: {dict(res.data) if hasattr(res, 'data') else 'unknown'}",
                )
            return SendResult(
                ok=True,
                message_id=file_id,
                raw=getattr(res, "data", None) or {},
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] unshared file upload failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def upload_files(
        self,
        chat_id: str,
        items: list[UploadItem],
        *,
        thread_id: str | None = None,
        initial_comment: str | None = None,
    ) -> SendResult:
        """Batch-upload up to 10 files in one ``files_upload_v2`` call
        so they share a single ``initial_comment`` and group as one
        Slack attachment block. Supports either filesystem paths or
        raw bytes per item (``UploadItem.path`` xor ``UploadItem.data``).

        Splits into multiple calls of 10 if the batch is larger.
        Returns the message_id of the first batch (Slack returns one
        message anchor per upload group)."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        if not items:
            return SendResult(ok=False, error="no items to upload")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")

        first_message_id: str | None = None
        first_error: str | None = None
        # Slack's files_upload_v2 caps at 10 files per call.
        CHUNK = 10
        for offset in range(0, len(items), CHUNK):
            batch = items[offset:offset + CHUNK]
            file_uploads: list[dict[str, Any]] = []
            for it in batch:
                entry: dict[str, Any] = {
                    "filename": it.filename or (Path(it.path).name if it.path else "file.bin"),
                }
                if it.title:
                    entry["title"] = it.title
                if it.data is not None:
                    entry["content"] = it.data
                elif it.path:
                    entry["file"] = it.path
                else:
                    continue
                file_uploads.append(entry)
            if not file_uploads:
                continue
            kwargs: dict[str, Any] = {
                "channel": chat_id,
                "file_uploads": file_uploads,
            }
            # Only the first batch gets the initial_comment; later
            # batches post anonymously so the chat isn't cluttered
            # with a duplicate caption.
            if initial_comment and offset == 0:
                kwargs["initial_comment"] = initial_comment
            if thread_id:
                kwargs["thread_ts"] = thread_id
            try:
                result = await client.files_upload_v2(**kwargs)
                msg = (result.get("files") or [{}])[0]
                if first_message_id is None:
                    first_message_id = msg.get("id")
            except Exception as exc:  # noqa: BLE001
                logger.exception("[slack] batch upload failed: %s", exc)
                if first_error is None:
                    first_error = str(exc)
                # Fall back to per-file upload for this batch so we
                # don't lose everything because of one bad file.
                for it in batch:
                    if it.path:
                        await self.upload_file(
                            chat_id, it.path,
                            thread_id=thread_id,
                            filename=it.filename,
                            title=it.title,
                        )
        return SendResult(
            ok=first_message_id is not None,
            message_id=first_message_id,
            error=first_error if first_message_id is None else None,
        )

    # Longest thread title we set. Slack's rename rejects anything past
    # about seventy characters and anything with a colon (`invalid_name`).
    _THREAD_TITLE_MAX = 60
    _TITLE_BAD_CHARS = re.compile(r"[:`*_<>#\[\]{}|\\]+")

    def _clean_title(self, content: str) -> str:
        title = " ".join((content or "").split())
        title = self._TITLE_BAD_CHARS.sub(" ", title)
        title = " ".join(title.split()).strip(" -.,;!?")
        if len(title) > self._THREAD_TITLE_MAX:
            cut = title[: self._THREAD_TITLE_MAX].rsplit(" ", 1)[0].rstrip(" ,;-")
            title = (cut or title[: self._THREAD_TITLE_MAX - 1]) + "…"
        return title

    async def _title_thread(
        self, client: Any, chat_id: str, thread_ts: str, content: str
    ) -> None:
        """Give a freshly-rooted DM thread a title from its first line."""
        await self.rename_session(chat_id, thread_ts, content, client=client)

    async def rename_session(
        self,
        chat_id: str,
        thread_id: str | None,
        title: str,
        *,
        by_user: bool = False,
        client: Any = None,
    ) -> SendResult:
        """Title an agent session with ``agents.sessions.rename``.

        The title is trimmed to a line and stripped of the characters
        Slack rejects. A title the operator set in the sidebar is kept
        over anything automatic. On a thread that has no session yet
        (``not_authorized``) the session is created with the title via
        ``agents.sessions.setStatus`` instead, which Slack allows.
        Best-effort: a missing title is cosmetic.
        """
        clean = self._clean_title(title)
        if not clean:
            return SendResult(ok=False, error="empty title")
        if not by_user and self.bindings.title_is_users(chat_id, thread_id):
            return SendResult(ok=True, error="kept the operator's title")
        if self.bindings.title_for(chat_id, thread_id) == clean:
            return SendResult(ok=True)
        client = client or self._get_client(chat_id)
        if client is None or not self._app:
            return SendResult(ok=False, error="not connected")
        kwargs: dict[str, Any] = {"channel_id": chat_id, "title": clean}
        if thread_id:
            kwargs["thread_ts"] = thread_id
        try:
            await client.agents_sessions_rename(**kwargs)
        except Exception as exc:  # noqa: BLE001
            err = str(exc)
            if "not_authorized" in err or "session_not_found" in err:
                res = await self.set_session_status(
                    chat_id, thread_id=thread_id, status="active", title=clean,
                    client=client,
                )
                if not res.ok:
                    return res
            else:
                logger.debug("[slack] rename skipped: %s", exc)
                return SendResult(ok=False, error=err)
        self.bindings.set_title(chat_id, thread_id, clean, by_user=by_user)
        return SendResult(ok=True)

    async def set_session_status(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
        status: str,
        title: str | None = None,
        initiator_user_id: str | None = None,
        username: str | None = None,
        client: Any = None,
    ) -> SendResult:
        """``agents.sessions.setStatus``: processing, suspended, active, closed.

        ``processing`` is what the sidebar shows as working, ``suspended``
        as waiting for the operator, ``active`` as idle, ``closed`` as
        done. Nothing clears ``processing`` by itself (Slack times it out
        after an hour), so every path that sets it must end in ``active``
        or ``closed``: the stream consumer's finalize, abort and turn
        failure paths all do. Errors are swallowed at debug level; a
        wrong badge is cosmetic.
        """
        if not self._app:
            return SendResult(ok=True)
        client = client or self._get_client(chat_id)
        if client is None:
            return SendResult(ok=True)
        kwargs: dict[str, Any] = {"channel_id": chat_id, "status": status}
        if thread_id and thread_id != "0":
            kwargs["thread_ts"] = thread_id
        if title:
            kwargs["title"] = self._clean_title(title)
        if initiator_user_id:
            kwargs["initiator_user_id"] = initiator_user_id
        if username:
            kwargs["username"] = username[:80]
        try:
            res = await client.agents_sessions_setStatus(**kwargs)
            self._note_session_warnings(res)
            return SendResult(ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] setStatus(%s) skipped: %s", status, exc)
            return SendResult(ok=False, error=str(exc))

    def _note_session_warnings(self, res: Any) -> None:
        """Log each ``agents.sessions.setStatus`` warning once per process.

        The one that matters: ``missing_agent_session_stopped_event_subscription``
        means the app config does not carry the ``agent_session_stopped``
        event, so Slack shows no Stop button and tells the operator that
        stopping is not available. The fix is a manifest re-paste, not a
        code change, and the log is where that shows up.
        """
        try:
            meta = res.get("response_metadata") or {}
            warnings = list(meta.get("warnings") or [])
        except Exception:  # noqa: BLE001
            return
        seen = getattr(self, "_session_warnings_seen", None)
        if seen is None:
            seen = set()
            self._session_warnings_seen = seen
        for warning in warnings:
            if warning in seen:
                continue
            seen.add(warning)
            if warning == "missing_agent_session_stopped_event_subscription":
                self.stop_button_available = False
                logger.warning(
                    "[slack] the app is not subscribed to agent_session_stopped, so Slack "
                    "shows no Stop button and says stopping is not available for this "
                    "agent. Paste ~/.freyja/slack-manifest.json into the app's manifest "
                    "at api.slack.com/apps and save it."
                )
            else:
                logger.warning("[slack] agents.sessions.setStatus warns: %s", warning)
        if warnings == [] and getattr(self, "stop_button_available", None) is None:
            self.stop_button_available = True

    async def send_typing(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
        status: str = "is thinking...",
    ) -> SendResult:
        """The session is working. Maps to ``agents.sessions.setStatus``
        with ``processing``; the free text is no longer shown by Slack.
        ``stop_typing`` is the required counterpart."""
        return await self.set_session_status(chat_id, thread_id=thread_id, status="processing")

    async def stop_typing(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
    ) -> SendResult:
        """The session is idle again (``active``)."""
        return await self.set_session_status(chat_id, thread_id=thread_id, status="active")

    async def set_suggested_prompts(
        self,
        chat_id: str,
        prompts: list[dict[str, str]],
        *,
        title: str | None = None,
    ) -> SendResult:
        """Prompts at the top of the Messages tab. No ``thread_ts``: under
        ``agent_view`` the call is per DM, and passing a thread fails
        silently. Up to four."""
        if not self._app or not prompts:
            return SendResult(ok=True)
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=True)
        kwargs: dict[str, Any] = {"channel_id": chat_id, "prompts": prompts[:4]}
        if title:
            kwargs["title"] = title[:75]
        try:
            await client.assistant_threads_setSuggestedPrompts(**kwargs)
            return SendResult(ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] setSuggestedPrompts skipped: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def publish_home(
        self, user_id: str, view: dict[str, Any], *, team_id: str | None = None
    ) -> SendResult:
        """``views.publish`` the Home tab for one user."""
        if not self._app or not user_id:
            return SendResult(ok=True)
        client = self._get_client("", team_id)
        if client is None:
            return SendResult(ok=True)
        try:
            await client.views_publish(user_id=user_id, view=view)
            return SendResult(ok=True)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] views.publish skipped: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def send_blocks(
        self,
        chat_id: str,
        blocks: list[dict[str, Any]],
        *,
        thread_id: str | None = None,
        text: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Post Block Kit (tables, charts, cards) as its own message."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            # No link previews: Slack would fetch any URL the reply names.
            "unfurl_links": False,
            "unfurl_media": False,
            "channel": chat_id,
            "blocks": blocks,
            "text": text or "Freyja sent a widget",
        }
        if thread_id:
            kwargs["thread_ts"] = thread_id
        if metadata:
            kwargs["metadata"] = metadata
        try:
            result = await client.chat_postMessage(**kwargs)
            sent_ts = result.get("ts")
            if sent_ts:
                self.bindings.add_message_ts(str(sent_ts))
            return SendResult(ok=True, message_id=sent_ts, raw=result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[slack] send_blocks failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def send_markdown(
        self,
        chat_id: str,
        markdown: str,
        *,
        thread_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> SendResult:
        """Post standard markdown through ``markdown_text`` (tables, task
        lists and fences render natively; 12,000 characters)."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "markdown_text": markdown[:12_000],
            # No link previews: Slack would fetch any URL the reply names.
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if thread_id:
            kwargs["thread_ts"] = thread_id
        if metadata:
            kwargs["metadata"] = metadata
        try:
            result = await client.chat_postMessage(**kwargs)
            sent_ts = result.get("ts")
            if sent_ts:
                self.bindings.add_message_ts(str(sent_ts))
            return SendResult(ok=True, message_id=sent_ts, raw=result)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[slack] send_markdown failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def open_feedback_modal(
        self, trigger_id: str, private_metadata: str, *, team_id: str | None = None
    ) -> None:
        if not self._app or not trigger_id:
            return
        client = self._get_client("", team_id)
        if client is None:
            return
        try:
            await client.views_open(
                trigger_id=trigger_id, view=_blocks.feedback_note_view(private_metadata)
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] feedback modal skipped: %s", exc)

    _NOT_OURS_MAX = 2000

    async def _thread_is_ours(
        self, channel_id: str, thread_ts: str | None, team_id: str | None
    ) -> bool:
        """Does this thread belong to Freyja, by its parent message?

        Used when neither binding set knows the thread (the file was
        lost, or the thread predates it). One ``conversations.replies``
        call for the parent: a bot-authored parent or one carrying
        ``freyja_session`` metadata means yes, and the thread is bound
        so the next reply needs no lookup. Negatives are cached.
        """
        if not thread_ts:
            return False
        key = f"{channel_id}|{thread_ts}"
        if key in self._not_our_threads:
            return False
        client = self._get_client(channel_id, team_id)
        if client is None:
            return False
        ours = False
        try:
            resp = await client.conversations_replies(
                channel=channel_id, ts=thread_ts, limit=1, inclusive=True,
                include_all_metadata=True,
            )
            parent = next(
                (m for m in (resp.get("messages") or []) if str(m.get("ts") or "") == str(thread_ts)),
                None,
            )
            if parent:
                bot_ids = set(self._team_bot_user_ids.values())
                if self._bot_user_id:
                    bot_ids.add(self._bot_user_id)
                meta = parent.get("metadata") or {}
                ours = (
                    str(parent.get("user") or "") in bot_ids
                    or str(meta.get("event_type") or "") == "freyja_session"
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] thread ownership check failed: %s", exc)
        if ours:
            self.bindings.add_thread(str(thread_ts))
        else:
            if len(self._not_our_threads) >= self._NOT_OURS_MAX:
                self._not_our_threads.pop(next(iter(self._not_our_threads)), None)
            self._not_our_threads[key] = time.monotonic()
        return ours

    # ── agent session event handlers ──────────────────────────────

    def _team_for(
        self, event: dict[str, Any], channel_id: str, body: dict[str, Any] | None = None
    ) -> str:
        team_id = str(event.get("team_id") or event.get("team") or "")
        if not team_id:
            # The envelope names the workspace the event came from, as for
            # a message (_handle_message). Stop and a reaction name none,
            # and the cache is empty until a message there after a restart.
            home_team = str((body or {}).get("team_id") or "")
            if home_team in self._team_clients:
                team_id = home_team
        if not team_id:
            team_id = self._channel_team.get(channel_id, "")
        if not team_id and len(self._team_clients) == 1:
            team_id = next(iter(self._team_clients.keys()))
        return team_id

    @staticmethod
    def _user_team(
        event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> str | None:
        """The author's own workspace, for "*" in the allowlist.

        Slack gives it as ``user_team`` (and a message's ``team``). Stop,
        a rename and a reaction name no author team, so in a channel the
        envelope says is shared with another organization the author may
        be a Slack Connect user: "" (unknown), and only a listed id
        passes. None when nothing suggests another workspace. An
        enterprise id (``E…``) names no workspace, so it is skipped.
        """
        for key in ("user_team", "team"):
            team = str(event.get(key) or "")
            if team.startswith("T"):
                return team
        if (body or {}).get("is_ext_shared_channel"):
            return ""
        return None

    _MEMBER_CACHE_TTL_SEC = 3600.0
    _MEMBER_CACHE_FAIL_TTL_SEC = 60.0
    _MEMBER_CACHE_MAX = 2000

    async def _allowed(
        self, team_id: str, user_id: str, user_team: str | None = None,
    ) -> bool:
        """The allowlist, with "*" checked against the member's profile:
        it lets in full members of the workspace only, not guests, Slack
        Connect users, deleted users or bots (config.wildcard_member_ok).
        An explicitly listed id and the owner pass without a lookup."""
        if not self.slack_config.user_allowed(team_id, user_id, user_team):
            return False
        if not self.slack_config.admitted_by_wildcard(team_id, user_id):
            return True
        return await self._full_member(team_id, user_id)

    async def _full_member(self, team_id: str, user_id: str) -> bool:
        from bridge.gateway.config import wildcard_member_ok

        key = (team_id, user_id)
        now = time.monotonic()
        cached = self._member_cache.get(key)
        if cached is not None:
            ok, at = cached
            ttl = self._MEMBER_CACHE_TTL_SEC if ok else self._MEMBER_CACHE_FAIL_TTL_SEC
            if now - at < ttl:
                return ok
        ok = False
        client = self._get_client("", team_id)
        if client is not None:
            try:
                info = await client.users_info(user=user_id)
                ok = wildcard_member_ok((info or {}).get("user") or {}, team_id)
            except Exception as exc:  # noqa: BLE001
                logger.info("[slack] users.info for %s failed: %s", user_id, _slack_error(exc))
        if len(self._member_cache) >= self._MEMBER_CACHE_MAX:
            self._member_cache.clear()
        self._member_cache[key] = (ok, now)
        if not ok:
            logger.info(
                "[slack] %s is not a full member of %s (guest, external, deleted "
                "or bot), so \"*\" does not let them in", user_id, team_id,
            )
        return ok

    async def _session_action_allowed(
        self,
        team_id: str,
        user_id: str,
        channel_id: str,
        thread_ts: str | None,
        *,
        what: str,
        notice: str,
        user_team: str | None = None,
    ) -> bool:
        """Stop, a rename and a feedback note act on the operator's
        session, so whoever did it passes the same allowlist as a message.
        Anyone else is told privately, where they did it."""
        if await self._allowed(team_id, user_id, user_team):
            return True
        logger.info(
            "[slack] ignoring %s from team=%s user=%s — not in allowlist",
            what, team_id, user_id,
        )
        client = self._get_client(channel_id, team_id or None)
        if client is None or not channel_id or not user_id:
            return False
        kwargs: dict[str, Any] = {"channel": channel_id, "user": user_id, "text": notice}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        try:
            await client.chat_postEphemeral(**kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("[slack] denied %s notice failed", what, exc_info=True)
        return False

    async def _handle_session_stopped(
        self, event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> None:
        channel_id = str(event.get("channel") or "")
        info = {
            "chat_id": channel_id,
            "thread_ts": str(event.get("thread_ts") or "") or None,
            "user_id": str(event.get("user") or ""),
            "team_id": self._team_for(event, channel_id, body),
            "streaming_message_ts": list(event.get("streaming_message_ts") or []),
        }
        logger.info(
            "[slack] stop pressed: channel=%s thread=%s by=%s",
            channel_id, info["thread_ts"], info["user_id"],
        )
        # Slack can show Stop to everyone in the channel.
        if not await self._session_action_allowed(
            info["team_id"], info["user_id"], channel_id, info["thread_ts"],
            what="a stop", notice="Only Freyja's owner can stop it.",
            user_team=self._user_team(event, body),
        ):
            # Slack sealed the listed messages all the same, and the turn
            # goes on, so its reply continues in a fresh one.
            if self.on_session_stop_refused is not None:
                try:
                    await self.on_session_stop_refused(info)
                except Exception:  # noqa: BLE001
                    logger.exception("[slack] on_session_stop_refused raised")
            return
        if self.on_session_stopped is None:
            return
        try:
            await self.on_session_stopped(info)
        except Exception:  # noqa: BLE001
            logger.exception("[slack] on_session_stopped raised")

    async def _handle_session_title_changed(
        self, event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> None:
        channel_id = str(event.get("channel") or "")
        thread_ts = str(event.get("thread_ts") or "") or None
        title = str(event.get("title") or "").strip()
        if not channel_id or not title:
            return
        info = {
            "chat_id": channel_id,
            "thread_ts": thread_ts,
            "title": title,
            "previous_title": str(event.get("previous_title") or ""),
            "user_id": str(event.get("user") or ""),
            "team_id": self._team_for(event, channel_id, body),
        }
        # Freyja's own rename, if Slack reports it back, is stored already.
        own_bot_ids = set(self._team_bot_user_ids.values())
        if self._bot_user_id:
            own_bot_ids.add(self._bot_user_id)
        if info["user_id"] in own_bot_ids:
            return
        if not await self._session_action_allowed(
            info["team_id"], info["user_id"], channel_id, thread_ts,
            what="a rename", notice="Only Freyja's owner can rename this session.",
            user_team=self._user_team(event, body),
        ):
            await self._restore_title(
                channel_id, thread_ts, title, info["previous_title"], info["team_id"],
            )
            return
        self.bindings.set_title(channel_id, thread_ts, title, by_user=True)
        if self.on_session_title_changed is None:
            return
        try:
            await self.on_session_title_changed(info)
        except Exception:  # noqa: BLE001
            logger.exception("[slack] on_session_title_changed raised")

    async def _restore_title(
        self,
        channel_id: str,
        thread_ts: str | None,
        refused: str,
        previous: str,
        team_id: str,
    ) -> None:
        """Rename a session back after a refused rename: to the stored
        title, or else to the one Slack says it had before. Slack applies
        a sidebar rename before it sends the event, so refusing it in the
        gateway alone leaves the new title showing to everyone."""
        title = self.bindings.title_for(channel_id, thread_ts) or self._clean_title(previous)
        if not title or title == refused:
            return
        client = self._get_client(channel_id, team_id or None)
        if client is None:
            return
        kwargs: dict[str, Any] = {"channel_id": channel_id, "title": title}
        if thread_ts:
            kwargs["thread_ts"] = thread_ts
        try:
            await client.agents_sessions_rename(**kwargs)
        except Exception:  # noqa: BLE001
            logger.debug("[slack] putting the session title back failed", exc_info=True)
            return
        if self.bindings.title_for(channel_id, thread_ts) is None:
            self.bindings.set_title(channel_id, thread_ts, title, by_user=False)

    async def _handle_home_opened(self, event: dict[str, Any]) -> None:
        channel_id = str(event.get("channel") or "")
        info = {
            "chat_id": channel_id,
            "user_id": str(event.get("user") or ""),
            "tab": str(event.get("tab") or ""),
            "team_id": self._team_for(event, channel_id),
            "has_view": bool(event.get("view")),
        }
        if self.on_home_opened is None:
            return
        try:
            await self.on_home_opened(info)
        except Exception:  # noqa: BLE001
            logger.exception("[slack] on_home_opened raised")

    _FEEDBACK_REACTIONS_POSITIVE = {"+1", "thumbsup", "white_check_mark", "heavy_check_mark", "heart", "tada", "raised_hands", "100"}
    _FEEDBACK_REACTIONS_NEGATIVE = {"-1", "thumbsdown", "x", "no_entry", "no_entry_sign", "face_with_raised_eyebrow", "confused"}

    async def _handle_reaction(
        self, event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> None:
        item = event.get("item") or {}
        if str(item.get("type") or "") != "message":
            return
        channel_id = str(item.get("channel") or "")
        ts = str(item.get("ts") or "")
        reaction = str(event.get("reaction") or "").split("::", 1)[0]
        if reaction in self._FEEDBACK_REACTIONS_POSITIVE:
            verdict = "+"
        elif reaction in self._FEEDBACK_REACTIONS_NEGATIVE:
            verdict = "-"
        else:
            return
        user_id = str(event.get("user") or "")
        bot_ids = set(self._team_bot_user_ids.values())
        if user_id in bot_ids:
            return
        item_user = str(event.get("item_user") or "")
        if not (self.bindings.has_message_ts(ts) or item_user in bot_ids):
            return
        team_id = self._team_for(event, channel_id, body)
        # Only the operator's reactions are feedback. Anyone else gets no
        # note: a reaction is not addressed to Freyja (see _tell_denied).
        if not await self._allowed(team_id, user_id, self._user_team(event, body)):
            return
        if self.on_feedback is None:
            return
        try:
            await self.on_feedback({
                "kind": "reaction",
                "chat_id": channel_id,
                "message_ts": ts,
                "thread_ts": None,
                "user_id": user_id,
                "team_id": team_id,
                "verdict": verdict,
                "reaction": reaction,
                "session_key": "",
                "note": "",
            })
        except Exception:  # noqa: BLE001
            logger.exception("[slack] on_feedback (reaction) raised")

    async def _handle_feedback_click(self, body: dict[str, Any], respond: Any) -> None:
        if not await self._click_allowed(body, respond):
            return
        actions = body.get("actions") or []
        if not actions:
            return
        value = str(actions[0].get("value") or "")
        parsed = _blocks.parse_feedback_value(value)
        channel_id = str((body.get("channel") or {}).get("id") or "")
        msg = body.get("message") or {}
        user_id = str((body.get("user") or {}).get("id") or "")
        team_id = str((body.get("team") or {}).get("id") or "") or self._team_for({}, channel_id)
        info = {
            "kind": "button",
            "chat_id": channel_id,
            "message_ts": str(msg.get("ts") or ""),
            "thread_ts": str(msg.get("thread_ts") or "") or None,
            "user_id": user_id,
            "team_id": team_id,
            "verdict": parsed["verdict"],
            "reaction": "",
            "session_key": parsed["session_key"],
            "turn_ts": parsed["turn_ts"],
            "note": "",
        }
        if self.on_feedback is not None:
            try:
                await self.on_feedback(info)
            except Exception:  # noqa: BLE001
                logger.exception("[slack] on_feedback (button) raised")
        if parsed["verdict"] == "-":
            private = json.dumps({
                "k": parsed["session_key"], "c": channel_id,
                "m": info["message_ts"], "t": info["thread_ts"] or "",
            })
            await self.open_feedback_modal(
                str(body.get("trigger_id") or ""), private, team_id=team_id or None,
            )

    async def _handle_feedback_note(self, body: dict[str, Any], view: dict[str, Any]) -> None:
        try:
            private = json.loads(str(view.get("private_metadata") or "{}"))
        except ValueError:
            private = {}
        values = ((view.get("state") or {}).get("values") or {})
        note = ""
        block = values.get(_blocks.FEEDBACK_NOTE_BLOCK_ID) or {}
        element = block.get(_blocks.FEEDBACK_NOTE_ACTION_ID) or {}
        note = str(element.get("value") or "").strip()
        if not note or self.on_feedback is None:
            return
        channel_id = str(private.get("c") or "")
        thread_ts = str(private.get("t") or "") or None
        user_id = str((body.get("user") or {}).get("id") or "")
        team_id = str((body.get("team") or {}).get("id") or "") or self._team_for({}, channel_id)
        if not await self._session_action_allowed(
            team_id, user_id, channel_id, thread_ts,
            what="a feedback note", notice="Only Freyja's owner can leave feedback.",
            user_team=str((body.get("user") or {}).get("team_id") or "") or None,
        ):
            return
        try:
            await self.on_feedback({
                "kind": "note",
                "chat_id": channel_id,
                "message_ts": str(private.get("m") or ""),
                "thread_ts": thread_ts,
                "user_id": user_id,
                "team_id": team_id,
                "verdict": "-",
                "reaction": "",
                "session_key": str(private.get("k") or ""),
                "note": note[:1000],
            })
        except Exception:  # noqa: BLE001
            logger.exception("[slack] on_feedback (note) raised")

    # ── code channels (Slack Code) ─────────────────────────────────

    @staticmethod
    def _code_error(exc: Exception) -> str:
        err = str(exc)
        if "feature_disabled" in err:
            return (
                "feature_disabled: Slack Code is not turned on for this workspace or app. "
                "A workspace admin enables it under Slack Code settings, and the app "
                "manifest must declare features.code_channels.enabled."
            )
        if "missing_scope" in err:
            return "missing_scope: the bot token lacks code_channels:manage; reinstall the app after updating the manifest."
        return err

    async def code_channel_create(
        self,
        name: str,
        *,
        team_id: str | None,
        origin_chat_id: str | None,
        origin_ts: str | None,
        session_id: str,
        is_private: bool | None = None,
    ) -> SendResult:
        """``agents.conversations.create``: a per-task channel. The id is
        recorded in the bindings so messages there need no mention."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(origin_chat_id or "", team_id)
        if client is None:
            return SendResult(ok=False, error="no client")
        kwargs: dict[str, Any] = {"name": name[:80], "session_id": session_id[:120]}
        if team_id:
            kwargs["team_id"] = team_id
        if origin_chat_id:
            kwargs["origin_channel_id"] = origin_chat_id
        if origin_ts:
            kwargs["origin_message_ts"] = origin_ts
        if is_private is not None:
            kwargs["is_private"] = is_private
        try:
            res = await client.agents_conversations_create(**kwargs)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, error=self._code_error(exc))
        data = res.data if hasattr(res, "data") else dict(res)
        channel = data.get("channel")
        channel_id = (
            str(channel.get("id") or "") if isinstance(channel, dict)
            else str(channel or data.get("channel_id") or "")
        )
        if not channel_id:
            return SendResult(ok=False, error="create returned no channel id", raw=data)
        self.bindings.add_code_channel(channel_id, {
            "name": name, "session_id": session_id, "team_id": team_id or "",
            "origin_chat_id": origin_chat_id or "", "origin_ts": origin_ts or "",
            "created_at": time.time(),
        })
        if team_id:
            self._channel_team[channel_id] = team_id
        return SendResult(ok=True, message_id=channel_id, raw=data)

    async def code_channel_call(self, method: str, **kwargs: Any) -> SendResult:
        """One ``agents.conversations.<method>`` call with the error mapping."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        channel_id = str(kwargs.get("channel_id") or kwargs.get("channel") or "")
        client = self._get_client(channel_id)
        if client is None:
            return SendResult(ok=False, error="no client")
        fn = getattr(client, f"agents_conversations_{method}", None)
        if fn is None:
            return SendResult(ok=False, error=f"slack-sdk has no agents.conversations.{method}")
        try:
            res = await fn(**kwargs)
        except Exception as exc:  # noqa: BLE001
            return SendResult(ok=False, error=self._code_error(exc))
        data = res.data if hasattr(res, "data") else dict(res)
        if method == "archive":
            self.bindings.remove_code_channel(channel_id)
        return SendResult(ok=bool(data.get("ok", True)), message_id=channel_id, raw=data)

    def _handle_app_context_changed(
        self, event: dict[str, Any], body: dict[str, Any] | None = None
    ) -> None:
        """Remember what someone on the allowlist is looking at. Only the
        operator's turns read it, and the cache drops its oldest entry
        when full, so anyone else's view would only push theirs out."""
        entities = (event.get("context") or {}).get("entities") or []
        # Keyed like the readers look it up: by workspace, never by the
        # bot's user id when the event names no team.
        team_id = self._team_for(event, "", body) or "_"
        user_id = str(event.get("user") or "")
        # Only the owner's turns read it.
        if not self.slack_config.is_owner(team_id, user_id):
            return
        if entities:
            if (
                len(self._app_context) >= self._APP_CONTEXT_MAX
                and (team_id, user_id) not in self._app_context
            ):
                # Bounded cache: this runs for the life of the
                # daemon, so evict rather than grow forever.
                self._app_context.pop(next(iter(self._app_context)), None)
            self._app_context[(team_id, user_id)] = entities
        else:
            # Empty context == user focused nothing we can name.
            # Drop the stale entry rather than keep a lie around.
            self._app_context.pop((team_id, user_id), None)

    def describe_app_context(self, team_id: str, user_id: str) -> str:
        """Render what this operator last had open, for the prompt.

        Fed by the `app_context_changed` subscription. Entities arrive
        ordered by relevance, so the first few are the useful ones.
        Returns "" when we have nothing — the caller omits the line
        entirely rather than telling the model "unknown", which would
        just burn tokens asserting ignorance.
        """
        entities = self._app_context.get((team_id or "_", user_id or "_")) or []
        parts: list[str] = []
        for ent in entities[:3]:
            if not isinstance(ent, dict):
                continue
            value = str(ent.get("value") or "").strip()
            if not value:
                continue
            # "slack#/types/channel_id" → "channel"
            kind = str(ent.get("type") or "").rsplit("/", 1)[-1]
            kind = kind.removesuffix("_id") or "item"
            parts.append(f"{kind} {value}")
        return ", ".join(parts)

    async def send_typing(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
        status: str = "is thinking...",
    ) -> SendResult:
        """Slack-native typing indicator via ``assistant.threads.setStatus``.

        Renders next to the bot's name as ``Bot is thinking…``.
        Works in DM threads and agent-session threads; in regular
        channels Slack silently ignores it. Requires the
        ``assistant:write`` scope (which our manifest already requests).
        We swallow API errors here — a missing or expired status is a
        cosmetic loss, never a correctness issue.

        Still the legacy method after the agent_view migration, and that
        is deliberate. Slack keeps it working through a compatibility
        bridge, and the legacy contract is the one we want: a status
        clears when you send an empty string (see ``stop_typing``), and
        posting a message also clears it.

        Do NOT swap this for ``agents.sessions.setStatus`` as a rename.
        The replacement is a different contract: ``status="processing"``
        does not clear when the app posts, so every call site would also
        need an explicit ``status="active"`` on completion AND on every
        error path, or the session sits "thinking" until it times out an
        hour later. Migrate deliberately, with the teardown wired first.
        """
        if not self._app or not thread_id:
            # No thread_ts → no surface to render status on.
            return SendResult(ok=True)
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=True)
        try:
            await client.assistant_threads_setStatus(
                channel_id=chat_id,
                thread_ts=thread_id,
                status=status,
            )
            return SendResult(ok=True)
        except Exception as exc:  # noqa: BLE001
            # Common cause: not in an Assistant thread context. Log
            # once at debug — these aren't user-actionable.
            logger.debug("[slack] setStatus skipped: %s", exc)
            return SendResult(ok=True)

    async def stop_typing(
        self,
        chat_id: str,
        *,
        thread_id: str | None = None,
    ) -> SendResult:
        """Clear the typing/status indicator. Sending an empty status
        is Slack's documented way to dismiss it."""
        return await self.send_typing(chat_id, thread_id=thread_id, status="")

    # conversations.replies returns messages chronologically (oldest
    # first) and pages forward via response_metadata.next_cursor. To
    # surface the most-recent ``limit`` replies we walk pages forward
    # while keeping a rolling tail; the parent stays pinned from page
    # 1. Cap total work at MAX_PAGES * PAGE_SIZE to bound latency on
    # pathological threads.
    _THREAD_PAGE_SIZE = 1000          # Slack's max for conversations.replies
    _THREAD_MAX_PAGES = 5             # ⇒ scans up to ~5000 messages
    _THREAD_DEFAULT_LIMIT = 100       # how many recent replies the agent sees

    def _normalize_thread_message(
        self, m: dict[str, Any], team_id: str = ""
    ) -> dict[str, Any] | None:
        """Convert a raw Slack message into the canonical dict the
        gateway renderer consumes. Returns ``None`` for messages with
        no text and no files (Slack joins/leaves, ephemeral system
        notices, etc.) so callers can drop them upstream.

        Only this app's own bot user is the ``assistant``. Everyone else
        is a ``user`` with a ``trust`` class: ``operator`` (the workspace's
        owner, SlackConfig.owner_for), ``bot`` (another app's bot), ``app``
        (an app posting under a person's name with a user token: it
        carries that person's id, the owner's included), ``external`` (a
        Slack Connect user from another workspace) or ``member`` (anyone
        else in ``team_id``, the chat's workspace, allowlisted or not).
        The renderer pastes all but the owner as untrusted text."""
        text = str(m.get("text") or "")
        blocks_text = extract_text_from_slack_blocks(m.get("blocks"))
        if blocks_text and len(blocks_text) > len(text):
            text = blocks_text
        files = m.get("files") or []
        if not text and not files:
            return None
        user_id = str(m.get("user") or "")
        own_bot_ids = set(self._team_bot_user_ids.values())
        if self._bot_user_id:
            own_bot_ids.add(self._bot_user_id)
        # Same author-team lookup as the inbound allowlist gate.
        author_team = str(m.get("team") or m.get("user_team") or team_id)
        if user_id and user_id in own_bot_ids:
            trust = "self"
        elif m.get("bot_id") or m.get("subtype") == "bot_message":
            trust = "bot"
        elif m.get("app_id"):
            trust = "app"
        elif team_id and author_team != team_id:
            trust = "external"
        elif self.slack_config.is_owner(author_team, user_id):
            trust = "operator"
        else:
            trust = "member"
        out = {
            "role": "assistant" if trust == "self" else "user",
            "user_id": user_id,
            "text": text,
            "ts": str(m.get("ts") or ""),
            "files": files,
            "trust": trust,
        }
        if trust == "bot":
            out["name"] = str(
                (m.get("bot_profile") or {}).get("name") or m.get("username") or ""
            )
        return out

    async def fetch_thread_context(
        self,
        chat_id: str,
        thread_ts: str,
        *,
        limit: int | None = None,
        exclude_ts: str | None = None,
        oldest_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        """Pull recent messages from a Slack thread, anchored on the
        parent.

        Slack's ``conversations.replies`` returns messages oldest-first
        with cursor-based pagination. A single page on a long thread
        only shows the original framing, so we walk pages forward and
        keep a rolling buffer of the last ``limit`` messages. The
        parent (page 1, index 0) is always pinned so the agent sees the
        thread's opening as well as the recent state. When the gap is
        non-empty, a synthetic ``role: "system_note"`` marker is
        inserted between the parent and the tail so the renderer can
        show "… N earlier replies omitted …" — keeps the agent honest
        about what it can and can't see.

        Returns a chronological list of ``{role, user_id, text, ts,
        files, trust}`` dicts (see ``_normalize_thread_message`` for
        ``trust``). Image/file refs survive on the ``files`` key so
        the caller can decide which to download (capped via the
        ``MAX_PRIOR_IMAGES`` budget upstream).

        ``exclude_ts`` filters out a specific message (typically the
        @mention that triggered this turn — no point feeding it back
        twice). ``oldest_ts`` is a lower bound for incremental fetches.

        Bounds: ``MAX_PAGES * PAGE_SIZE = 5 * 1000 = 5000`` messages
        scanned worst-case. Threads longer than that get the last 100
        of the first 5000 — still a major correctness improvement over
        the old "first 50" behavior; pathologically long threads are
        rare and we'd rather cap latency than chase tail messages
        across dozens of API calls.

        Best-effort: any API failure mid-pagination returns whatever
        we've collected so far so a transient hiccup degrades to "less
        context" rather than "no context".
        """
        if not self._app or not chat_id or not thread_ts:
            return []
        client = self._get_client(chat_id)
        if client is None:
            return []

        limit = limit or self._THREAD_DEFAULT_LIMIT
        if limit < 1:
            return []

        parent: dict[str, Any] | None = None
        tail: list[dict[str, Any]] = []  # rolling buffer, size ≤ limit
        total_observed = 0                # all raw messages seen across pages
        cursor: str | None = None
        truncated = False                 # True if we hit MAX_PAGES before EOF

        for page_idx in range(self._THREAD_MAX_PAGES):
            kwargs: dict[str, Any] = {
                "channel": chat_id,
                "ts": thread_ts,
                "limit": self._THREAD_PAGE_SIZE,
            }
            if cursor:
                kwargs["cursor"] = cursor
            try:
                res = await client.conversations_replies(**kwargs)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "[slack] conversations.replies failed on page %d: %s",
                    page_idx, exc,
                )
                # Use whatever we already collected — better than empty.
                break
            page_msgs = res.get("messages") or []
            if page_idx == 0 and page_msgs:
                # Parent is always the first message of the first page
                # in Slack's chronological ordering.
                parent = page_msgs[0]
            total_observed += len(page_msgs)
            tail.extend(page_msgs)
            if len(tail) > limit:
                # Discard older entries — we only need the trailing
                # window. Cheap O(N) on a small N-per-page batch; the
                # alternative (deque(maxlen=limit)) hides the trim and
                # makes the count math less obvious.
                tail = tail[-limit:]
            cursor = (res.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        else:
            # ``for ... else`` runs when the loop exhausts without break.
            # Reaching here means we hit MAX_PAGES with a cursor still
            # outstanding — there are more messages we didn't fetch.
            if cursor:
                truncated = True

        if not tail:
            return []

        # Apply caller-side filters AFTER the pagination buffer so the
        # rolling window stays accurate. exclude_ts/oldest_ts are
        # usually single-message drops, so the count math below stays
        # close enough.
        def _passes(m: dict[str, Any]) -> bool:
            ts = str(m.get("ts") or "")
            if exclude_ts and ts == str(exclude_ts):
                return False
            if oldest_ts and ts <= str(oldest_ts):
                return False
            return True

        # Normalize + filter the tail. We deliberately do this AFTER
        # the rolling-buffer trim above so the buffer stays bounded
        # even if upstream calls us with a giant `limit`.
        team_id = self._team_for({}, chat_id)
        tail_normalized: list[dict[str, Any]] = []
        for m in tail:
            if not _passes(m):
                continue
            normalized = self._normalize_thread_message(m, team_id)
            if normalized is not None:
                tail_normalized.append(normalized)

        # Decide whether the parent needs a separate entry. It's already
        # in the tail when the thread is shorter than `limit` (we never
        # discarded it), in which case there's no gap — just return the
        # normalized tail as-is.
        parent_ts = str(parent.get("ts") or "") if parent else ""
        parent_in_tail = any(m["ts"] == parent_ts for m in tail_normalized)

        if parent_in_tail or parent is None:
            return tail_normalized

        # Long-thread path: parent + gap marker + tail.
        out: list[dict[str, Any]] = []
        parent_normalized = self._normalize_thread_message(parent, team_id)
        if parent_normalized is not None and _passes(parent):
            out.append(parent_normalized)

        # Approximate the gap count. We don't know exactly how many
        # messages were skipped because the rolling buffer threw older
        # ones away, but `total_observed - len(tail) - 1` is a
        # reasonable floor (the "-1" accounts for the parent itself).
        # When we hit MAX_PAGES, signal "and counting" rather than
        # claiming a precise number we don't actually have.
        skipped = max(0, total_observed - len(tail_normalized) - 1)
        if skipped > 0 or truncated:
            label = f"{skipped}+" if truncated else str(skipped)
            out.append({
                "role": "system_note",
                "user_id": "",
                "text": f"({label} earlier replies in this thread omitted)",
                "ts": "",
                "files": [],
            })

        out.extend(tail_normalized)
        return out

    async def fetch_dm_history(
        self,
        chat_id: str,
        *,
        limit: int = 20,
        exclude_ts: str | None = None,
        oldest_ts: str | None = None,
    ) -> list[dict[str, Any]]:
        """Pull recent messages from a DM channel (no threading).
        Used when a DM message arrives top-level (no thread_ts) so
        the agent still sees recent prior turns even when its own
        transcript was wiped or reset.

        ``oldest_ts`` is a strict lower bound — pass the ts of the
        most recent message already in our persisted transcript to
        avoid re-injecting turns the agent has already seen. Slack's
        ``conversations.history`` ``oldest`` param is inclusive, so
        we still filter ts == oldest_ts on the client side.
        """
        if not self._app or not chat_id:
            return []
        client = self._get_client(chat_id)
        if client is None:
            return []
        try:
            kwargs: dict[str, Any] = {
                "channel": chat_id,
                "limit": max(1, min(limit, 100)),
            }
            if oldest_ts:
                # Slack treats `oldest` as inclusive — pass through and
                # let the per-message filter below drop the boundary.
                kwargs["oldest"] = str(oldest_ts)
            res = await client.conversations_history(**kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[slack] conversations.history failed: %s", exc)
            return []
        team_id = self._team_for({}, chat_id)
        out: list[dict[str, Any]] = []
        # conversations.history returns NEWEST first; reverse for chronology.
        for m in reversed(res.get("messages") or []):
            ts = str(m.get("ts") or "")
            if exclude_ts and ts == str(exclude_ts):
                continue
            if oldest_ts and ts <= str(oldest_ts):
                continue
            normalized = self._normalize_thread_message(m, team_id)
            if normalized is not None:
                out.append(normalized)
        return out

    async def open_dm(self, user_id: str, team_id: str | None = None) -> str | None:
        """The id of the bot's DM with ``user_id`` (conversations.open), or
        None when Slack refuses. Approval cards for a shared thread go here."""
        client = self._get_client("", team_id)
        if client is None or not user_id:
            return None
        try:
            res = await client.conversations_open(users=user_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[slack] conversations.open failed: %s", _slack_error(exc))
            return None
        channel = (res.get("channel") or {}).get("id") if res else None
        return str(channel) if channel else None

    async def send_approval_request(
        self,
        chat_id: str,
        request_id: str,
        *,
        blocks: list[dict[str, Any]],
        text: str,
        thread_id: str | None = None,
        status_chat_id: str | None = None,
        status_thread_id: str | None = None,
    ) -> SendResult:
        """Post an approval card (built by ``approval.card_blocks``) and mark
        the session it is for as waiting. ``status_chat_id`` and
        ``status_thread_id`` name that session's thread when the card goes
        to the owner's DM instead."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        kwargs: dict[str, Any] = {
            "channel": chat_id,
            "text": text,
            "blocks": blocks,
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if thread_id:
            kwargs["thread_ts"] = thread_id
        try:
            result = await client.chat_postMessage(**kwargs)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[slack] send_approval_request failed: %s", _slack_error(exc))
            return SendResult(ok=False, error=_slack_error(exc))
        # The session is waiting on the owner; Slack renders `suspended` as
        # exactly that. The listener sets it back once the request settles.
        await self.set_session_status(
            status_chat_id or chat_id,
            thread_id=status_thread_id if status_chat_id else thread_id,
            status="suspended",
        )
        return SendResult(
            ok=True,
            message_id=result.get("ts"),
            raw=result,
        )

    async def send_skill_candidate(
        self,
        chat_id: str,
        candidate_id: str,
        *,
        name: str,
        description: str,
        body_preview: str,
        guard_verdict: str,
        guard_summary: str = "",
        thread_id: str | None = None,
    ) -> SendResult:
        """Post a Block Kit card with Promote / Discard buttons for a
        drafter-produced skill candidate. Operator clicks fire
        ``freyja_skill_promote`` / ``freyja_skill_discard`` actions
        which route to ``_handle_skill_candidate_click`` (parallel to
        the existing destructive-approval flow)."""
        if not self._app:
            return SendResult(ok=False, error="not connected")
        client = self._get_client(chat_id)
        if client is None:
            return SendResult(ok=False, error=f"no client for chat {chat_id}")
        preview = body_preview if len(body_preview) <= 2000 else body_preview[:2000] + "…"
        header_text = f"💡 *Freyja learned a skill*  ·  `{name}`"
        if guard_verdict == "caution":
            header_text += "  ⚠ caution"
        blocks: list[dict[str, Any]] = [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": header_text},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": description or "(no description)"},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"```\n{preview}\n```"},
            },
        ]
        if guard_verdict == "caution" and guard_summary:
            blocks.append({
                "type": "context",
                "elements": [
                    {"type": "mrkdwn", "text": f"_Guard:_ {guard_summary[:1000]}"},
                ],
            })
        blocks.append({
            "type": "actions",
            "block_id": f"freyja_skill_{candidate_id[:16]}",
            "elements": [
                {
                    "type": "button",
                    "action_id": "freyja_skill_promote",
                    "text": {"type": "plain_text", "text": "Promote"},
                    "style": "primary",
                    "value": candidate_id,
                },
                {
                    "type": "button",
                    "action_id": "freyja_skill_discard",
                    "text": {"type": "plain_text", "text": "Discard"},
                    "style": "danger",
                    "value": candidate_id,
                },
            ],
        })
        kwargs: dict[str, Any] = {
            # No link previews: Slack would fetch any URL the reply names.
            "unfurl_links": False,
            "unfurl_media": False,
            "channel": chat_id,
            "text": f"Freyja learned a skill: {name}",
            "blocks": blocks,
        }
        if thread_id:
            kwargs["thread_ts"] = thread_id
        try:
            result = await client.chat_postMessage(**kwargs)
            return SendResult(
                ok=True, message_id=result.get("ts"), raw=result,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] send_skill_candidate failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    # ── helpers ────────────────────────────────────────────────

    def _get_client(
        self, chat_id: str, team_id: str | None = None
    ) -> AsyncWebClient | None:
        """Return the AsyncWebClient for the workspace owning chat_id.
        Falls back to the primary client if no mapping known."""
        if team_id and team_id in self._team_clients:
            return self._team_clients[team_id]
        mapped_team = self._channel_team.get(chat_id)
        if mapped_team and mapped_team in self._team_clients:
            return self._team_clients[mapped_team]
        if self._team_clients:
            # Primary fallback.
            return next(iter(self._team_clients.values()))
        return None

    def _token_for_client(self, client: AsyncWebClient | None) -> str | None:
        if client is None:
            return None
        return getattr(client, "token", None)

    async def _resolve_user_name(
        self, user_id: str, team_id: str
    ) -> str | None:
        if not user_id:
            return None
        client = self._get_client("", team_id)
        if client is None:
            return None
        try:
            info = await client.users_info(user=user_id)
            user = info.get("user") or {}
            profile = user.get("profile") or {}
            return (
                profile.get("display_name_normalized")
                or profile.get("real_name_normalized")
                or user.get("name")
                or None
            )
        except Exception:  # noqa: BLE001
            return None

    def _pop_slash_context_for(
        self,
        chat_id: str,
        user_id: str | None,
        raw_hint: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        # Prefer the raw hint (set by the stream consumer carrying the
        # original IncomingMessage.raw payload) so we route to the right
        # response_url even if multiple slashes are in flight.
        if raw_hint and "response_url" in raw_hint:
            return {
                "response_url": raw_hint["response_url"],
                "command": raw_hint.get("command", ""),
            }
        if not user_id:
            return None
        return self._slash_contexts.pop((chat_id, user_id), None)

    async def _send_slash_ephemeral(
        self,
        slash_ctx: dict[str, Any],
        content: str,
    ) -> SendResult:
        """Deliver a slash response by POSTing to the stashed response_url.

        Replaces the "Running…" ack with the real reply, ephemeral by
        default (only the command issuer sees it)."""
        response_url = slash_ctx.get("response_url")
        if not response_url or aiohttp is None:
            return SendResult(ok=False, error="missing response_url")
        formatted = _markdown_to_slack(content)
        payload = {
            "response_type": "ephemeral",
            "text": formatted,
            "replace_original": True,
            "mrkdwn": True,
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(response_url, json=payload) as resp:
                    text = await resp.text()
                    if resp.status >= 300:
                        logger.warning(
                            "[slack] response_url post returned %d: %s",
                            resp.status, text[:200],
                        )
                        return SendResult(
                            ok=False,
                            error=f"http {resp.status}",
                        )
                    return SendResult(ok=True, raw={"response_url_text": text})
        except Exception as exc:  # noqa: BLE001
            logger.exception("[slack] response_url post failed: %s", exc)
            return SendResult(ok=False, error=str(exc))

    async def _download_file(
        self,
        file_obj: dict[str, Any],
        bot_token: str,
    ) -> dict[str, Any] | None:
        """Download a Slack file to disk and shape it into an
        attachment dict the bridge's user-content builder
        (``_build_user_content_blocks`` in ``freyja_bridge.py``)
        understands.

        Critical: the bridge only routes attachments whose ``type``
        is ``"image"`` or ``"video"``, and image attachments need a
        ``dataBase64`` field with the actual encoded bytes. Slack
        gives us a download URL; we fetch it, base64-encode the
        bytes for images, and emit the right shape. Everything else
        (PDFs, text docs, binaries) goes through with a stub shape
        + ``path`` so the agent can ``read_file`` it on demand and
        knows where it lives in the cache.
        """
        import base64 as _b64

        file_id = file_obj.get("id") or ""
        file_name = file_obj.get("name") or f"slack-{file_id}"
        mime_type = str(file_obj.get("mimetype") or "")
        url_private = (
            file_obj.get("url_private_download")
            or file_obj.get("url_private")
            or ""
        )
        if not url_private or aiohttp is None:
            return None
        # The bot token goes only to Slack's own file host, over https.
        # The URL comes from the event, and a file another app shared can
        # point anywhere.
        if not _is_slack_file_url(url_private):
            logger.warning(
                "[slack] file %s is not on files.slack.com, so it was not downloaded",
                file_id,
            )
            return None
        try:
            declared = int(file_obj.get("size") or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared > _MAX_DOWNLOAD_BYTES:
            logger.warning(
                "[slack] file %s is %d bytes, over the %d-byte download limit",
                file_id, declared, _MAX_DOWNLOAD_BYTES,
            )
            return None
        # Cache under ~/.freyja/projects/slack-cache/<file_id>-<name>
        cache_dir = freyja_home() / "projects" / "slack-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", file_name)
        safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(file_id))
        cache_path = cache_dir / f"{safe_id}-{safe_name}"
        try:
            if not cache_path.exists():
                headers = {"Authorization": f"Bearer {bot_token}"}
                async with aiohttp.ClientSession() as session:
                    # No redirects: aiohttp would carry the token to
                    # whatever host a redirect names.
                    async with session.get(
                        url_private, headers=headers, allow_redirects=False,
                    ) as resp:
                        if resp.status >= 300:
                            logger.warning(
                                "[slack] file download %s returned %d",
                                file_id, resp.status,
                            )
                            return None
                        content = await _read_capped(resp, _MAX_DOWNLOAD_BYTES)
                        if content is None:
                            logger.warning(
                                "[slack] file %s is over the %d-byte download limit",
                                file_id, _MAX_DOWNLOAD_BYTES,
                            )
                            return None
                cache_path.write_bytes(content)

            # Decide attachment shape based on mime type. The bridge
            # only natively understands image/* and video/* — anything
            # else still surfaces (so the agent can read_file it) but
            # doesn't get a ``dataBase64`` payload.
            is_image = mime_type.startswith("image/") or _looks_like_image(file_name)
            is_video = mime_type.startswith("video/")
            if is_image:
                try:
                    raw_bytes = cache_path.read_bytes()
                except OSError as exc:
                    logger.warning(
                        "[slack] re-read of cached image %s failed: %s",
                        cache_path, exc,
                    )
                    return None
                data_b64 = _b64.b64encode(raw_bytes).decode("ascii")
                inferred_mime = mime_type or _mime_from_filename(file_name) or "image/png"
                return {
                    "type": "image",
                    "dataBase64": data_b64,
                    "mimeType": inferred_mime,
                    "filename": file_name,
                    "name": file_name,
                    "path": str(cache_path),
                    "slack_file_id": file_id,
                }
            if is_video:
                try:
                    raw_bytes = cache_path.read_bytes()
                except OSError:
                    return None
                data_b64 = _b64.b64encode(raw_bytes).decode("ascii")
                return {
                    "type": "video",
                    "dataBase64": data_b64,
                    "mimeType": mime_type or "video/mp4",
                    "filename": file_name,
                    "name": file_name,
                    "path": str(cache_path),
                    "sizeBytes": len(raw_bytes),
                    "slack_file_id": file_id,
                }
            # Non-image, non-video (PDF, text, archive, etc.) — return
            # with type=file so the daemon's framed-text builder can
            # annotate the message ("user attached a PDF at ...") and
            # the agent can read_file it directly from the cache path.
            return {
                "type": "file",
                "path": str(cache_path),
                "name": file_name,
                "filename": file_name,
                "mime_type": mime_type,
                "mimeType": mime_type,
                "slack_file_id": file_id,
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("[slack] file download error %s: %s", file_id, exc)
            return None


_IMAGE_NAME_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif",
}

_MIME_BY_EXT = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".heic": "image/heic", ".heif": "image/heif",
}


def _looks_like_image(name: str) -> bool:
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return ext in _IMAGE_NAME_EXTS


def _mime_from_filename(name: str) -> str:
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    return _MIME_BY_EXT.get(ext, "")


def _slack_may_overwrite(candidate_id: str) -> bool:
    """A Slack click may replace an existing skill unless the draft deletes a
    large part of it; those need the desktop review, which shows the diff."""
    try:
        from bridge.knowledge.learning import candidates
        from bridge.knowledge.learning.drafter import _compute_existing_skill_diff_stats

        cand = candidates.get_pending(candidate_id)
        if cand is None:
            return False
        stats = _compute_existing_skill_diff_stats(cand)
        return not stats.get("isDestructive", False)
    except Exception:  # noqa: BLE001
        return False


def _resolve_failure_text(reason: str) -> str:
    if reason == "name_collision":
        return (
            "it would replace a large part of the existing skill. Review it in "
            "the Freyja desktop app, which shows the diff"
        )
    return reason or "unknown reason"
