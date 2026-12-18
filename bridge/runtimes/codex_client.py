"""Codex app-server JSON-RPC transport.

Speaks the protocol exposed by `codex app-server` (Codex CLI 0.125+).
Per-Freyja-session lifetime: one subprocess + one thread for all turns.

Protocol (verified against Hermes §27.2 / Codex CLI 0.135):

  Handshake
    → initialize { clientInfo, capabilities }
    ← initialize.result { userAgent, codexHome, ... }
    → initialized (notification)

  Thread
    → thread/resume { threadId, cwd, excludeTurns, ...THREAD_SAFETY } (when a thread is known)
    → thread/start { cwd, ...THREAD_SAFETY }                           (otherwise, or on failure)
    ← result { thread: { id }, model, reasoningEffort }

  THREAD_SAFETY asks Codex to ask: approvalPolicy "untrusted" (every
  command outside Codex's known-safe set needs approval), approvals routed
  to us rather than Codex's own reviewer, and a workspace-write sandbox.
  It overrides whatever ~/.codex/config.toml says, so a config with
  approval_policy = "never" or danger-full-access cannot skip Freyja.

  Models
    → model/list { includeHidden } ← { data: [{ model, supportedReasoningEfforts }] }

  Per turn
    → turn/start { threadId, input: [{type:"text", text}], model?, effort? }
    ← turn/start.result { turn: { id } }
    ← (notifications) item/started, item/<type>/delta, item/completed, turn/completed
    ← (server-initiated requests) item/commandExecution/requestApproval,
                                  item/fileChange/requestApproval,
                                  item/permissions/requestApproval,
                                  mcpServer/elicitation/request

Item types we materialize on item/completed:
  agentMessage, reasoning, commandExecution, fileChange,
  mcpToolCall, dynamicToolCall, userMessage
Delta items (item/<type>/delta) are display-only — surfaced to on_event
for streaming UI but not added to the durable message list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# Sent on thread/start and thread/resume (see the module docstring).
THREAD_SAFETY: dict[str, str] = {
    "approvalPolicy": "untrusted",
    "approvalsReviewer": "user",
    "sandbox": "workspace-write",
}

_DEFAULT_INIT_TIMEOUT_S = 15.0
_DEFAULT_TURN_TIMEOUT_S = 600.0
# Maximum silence allowed mid-turn. The watchdog measures
# wall-clock since the last notification of ANY kind from Codex
# (deltas, item starts/completions, server requests). If the
# subprocess emits nothing for this long, we treat the turn as
# stuck and retire the client. The old constant
# `_POST_TOOL_QUIET_TIMEOUT_S` measured silence since the last
# *tool completion* — which silently killed turns where the
# agent was actively streaming text or reasoning after a tool.
#
# It was 90 s, and that killed working turns: Codex streams nothing
# while the model thinks unless reasoning summaries are on, and a model
# at xhigh effort over a 200k-token context thought for 103 s between
# two browser steps (2026-11-23). Stop now interrupts a Codex turn, so a
# hung one can be ended by hand; this only catches a subprocess that
# has really gone quiet.
_SILENT_TIMEOUT_S = 600.0


@dataclass
class CodexTurnResult:
    """Outcome of one Codex turn (turn/start → turn/completed)."""

    text: str = ""
    reasoning: str = ""
    tool_use_count: int = 0
    stop_reason: str = "completed"
    interrupted: bool = False
    is_error: bool = False
    error: Optional[str] = None
    thread_id: Optional[str] = None
    turn_id: Optional[str] = None
    items: list[dict] = field(default_factory=list)
    should_retire: bool = False


EventHandler = Callable[[dict], Awaitable[None]]
ServerRequestHandler = Callable[[str, dict], Awaitable[dict]]


class CodexClientError(RuntimeError):
    pass


def _explain_error(message: str) -> str:
    """Codex's error, with what to do about it when Codex does not say.

    A 429 reached the app as "exceeded retry limit, last status: 429 Too
    Many Requests" and nothing else; the same message sent again a few
    minutes later ran (2026-11-24)."""
    if "429" in message and "try again" not in message.lower():
        return (
            f"{message}. OpenAI turned the request away for now. "
            "Send the message again in a minute; the thread keeps everything so far."
        )
    return message


class CodexClient:
    """One `codex app-server` subprocess + thread per Freyja session."""

    def __init__(
        self,
        *,
        command: str,
        args: tuple[str, ...],
        cwd: str | Path,
        env_overrides: dict[str, str] | None = None,
        server_request_handler: ServerRequestHandler | None = None,
        client_info: dict[str, str] | None = None,
        stderr_tail_lines: int = 60,
    ) -> None:
        self._command = command
        self._args = list(args)
        self._cwd = str(Path(cwd).expanduser().resolve())
        self._env_overrides = dict(env_overrides or {})
        self._server_request_handler = server_request_handler
        self._client_info = client_info or {
            "name": "freyja",
            "title": "Freyja",
            "version": "0.0.0",
        }
        self._stderr_tail: deque[str] = deque(maxlen=stderr_tail_lines)

        self._proc: asyncio.subprocess.Process | None = None
        self._stdout_task: asyncio.Task | None = None
        self._stderr_task: asyncio.Task | None = None
        self._stdin_lock = asyncio.Lock()
        self._next_request_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._thread_id: Optional[str] = None
        self._initialized = False
        self._closed = False

        # Per-turn state, populated by stdout reader during a turn.
        self._turn_active = False
        self._turn_completed = asyncio.Event()
        self._turn_text_parts: list[str] = []
        self._turn_reasoning_parts: list[str] = []
        self._turn_items: list[dict] = []
        self._turn_tool_count = 0
        self._turn_on_event: EventHandler | None = None
        # Wall-clock of the most recent notification from Codex during
        # the current turn. None means the watchdog is disarmed —
        # either we haven't started yet or we've seen no events at all.
        # First event from Codex arms it; every subsequent event resets
        # the deadline. The wait loop uses this to detect a hung
        # subprocess (see `_SILENT_TIMEOUT_S`).
        self._turn_last_activity_at: Optional[float] = None
        self._turn_error: Optional[str] = None
        # The turn in flight, so a stop can interrupt it.
        self._current_turn_id: Optional[str] = None
        # Turns we interrupted. Codex confirms each with a turn/completed
        # that can land after the next turn has started, and would end it.
        self._interrupted_turns: set[str] = set()
        # What the thread runs on, from thread/start or thread/resume and
        # kept current by model/rerouted and our own turn overrides.
        self.model: Optional[str] = None
        self.reasoning_effort: Optional[str] = None
        # True when ensure_thread picked up an existing thread.
        self.resumed = False
        # model id → the reasoning efforts it takes (model/list).
        self._models: Optional[dict[str, list[str]]] = None
        # Server requests being answered. An approval can wait minutes on
        # the user, so each runs as its own task and the stdout reader
        # keeps reading (and Stop keeps working) meanwhile.
        self._server_tasks: set[asyncio.Task] = set()
        # The latest item/started payload per item id this turn, so an
        # approval request (which names only the item) can show what the
        # item is: the file changes behind a fileChange approval.
        self._items: dict[str, dict] = {}

    def item(self, item_id: str) -> Optional[dict]:
        """The item Codex announced with this id in the current turn."""
        return self._items.get(item_id)

    # ────────────────────────────────────────────────────────────────────
    # Lifecycle
    # ────────────────────────────────────────────────────────────────────

    @property
    def thread_id(self) -> Optional[str]:
        return self._thread_id

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        if self._initialized:
            return
        # PATH defense: macOS GUI-launched apps inherit a minimal PATH
        # (/usr/bin:/bin:/usr/sbin:/sbin) that doesn't include brew/nvm
        # install dirs. Try shutil.which first, then walk common install
        # locations before declaring the binary missing.
        resolved = shutil.which(self._command)
        if resolved is None and "/" not in self._command:
            for prefix in (
                "/opt/homebrew/bin",
                "/usr/local/bin",
                os.path.expanduser("~/.cargo/bin"),
                os.path.expanduser("~/bin"),
            ):
                candidate = os.path.join(prefix, self._command)
                if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                    resolved = candidate
                    logger.info(
                        "codex found at %s via fallback PATH walk", candidate
                    )
                    break
        if resolved is None:
            raise CodexClientError(
                f"`{self._command}` not found on PATH or in standard install "
                f"locations. Install Codex (brew install codex; needs 0.125+) "
                f"or set FREYJA_CODEX_COMMAND to override."
            )
        # Pin the resolved absolute path so subprocess spawn doesn't
        # depend on PATH at all.
        self._command = resolved
        logger.info("codex spawn: %s %s", self._command, " ".join(self._args))

        # `child_env()` strips Freyja's PYTHONHOME/PYTHONPATH/VIRTUAL_ENV
        # so any python codex spawns (MCP servers, exec sandbox, etc.)
        # doesn't crash with "No module named 'encodings'" because it
        # inherited the bundle's PYTHONHOME. See bridge/process_env.py.
        from bridge.process_env import child_env

        # The harness authenticates with the user's own provider key and
        # its MCP servers read the user's tokens, so it keeps those; it
        # loses the credentials Freyja holds (Slack, proxy tokens).
        env = child_env(inherit_secrets=True)
        env.update(self._env_overrides)
        env.setdefault("NO_COLOR", "1")
        env.setdefault("TERM", "dumb")
        # Default Codex tracing low so stderr stays readable.
        env.setdefault("RUST_LOG", "warn")

        try:
            self._proc = await asyncio.create_subprocess_exec(
                self._command,
                *self._args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._cwd,
                env=env,
                # Default StreamReader limit is 64KB. Codex tool results
                # (large diffs, base64 screenshots through the freyja
                # MCP bridge, big aggregatedOutput from a `find /` style
                # exec) blow past that and crash readline() with
                # LimitOverrunError. Bump to 32MB to comfortably hold
                # the biggest payloads we'd ever see in a single line.
                limit=32 * 1024 * 1024,
            )
        except FileNotFoundError as e:
            raise CodexClientError(
                f"failed to spawn `{self._command}`: {e}"
            ) from e

        self._stdout_task = asyncio.create_task(
            self._read_stdout(), name="codex-stdout"
        )
        self._stderr_task = asyncio.create_task(
            self._read_stderr(), name="codex-stderr"
        )

        logger.info("Codex subprocess spawned (pid=%s), sending initialize", self._proc.pid)
        try:
            await asyncio.wait_for(
                self._request(
                    "initialize",
                    {
                        "clientInfo": self._client_info,
                        "capabilities": {},
                    },
                ),
                timeout=_DEFAULT_INIT_TIMEOUT_S,
            )
            logger.info("Codex initialize handshake complete")
        except asyncio.TimeoutError as e:
            tail = "\n".join(self.stderr_tail(40))
            await self._terminate()
            raise CodexClientError(
                f"Codex initialize timed out. Is `codex` authenticated "
                f"(`codex login`)? stderr:\n{tail}"
            ) from e
        except CodexClientError:
            await self._terminate()
            raise

        await self._notification("initialized", {})
        self._initialized = True

    async def ensure_thread(self, resume_thread_id: Optional[str] = None) -> str:
        """Open the thread this client's turns go to.

        With `resume_thread_id`, pick that thread up again (thread/resume):
        Codex keeps every thread on disk, so a new app-server process can
        carry on a conversation an earlier one held. Without it, or when
        the resume fails (thread gone, unreadable), start a new thread;
        `resumed` says which happened."""
        if not self._initialized:
            await self.start()
        if self._thread_id:
            return self._thread_id
        result: dict | None = None
        if resume_thread_id:
            try:
                result = await asyncio.wait_for(
                    self._request(
                        "thread/resume",
                        {
                            "threadId": resume_thread_id,
                            "cwd": self._cwd,
                            # The reply would otherwise carry every turn of
                            # the thread, tool output and all.
                            "excludeTurns": True,
                            # A thread started before Freyja asked for
                            # approvals keeps none of its old policy.
                            **THREAD_SAFETY,
                        },
                    ),
                    timeout=60.0,
                )
                self.resumed = True
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Codex thread/resume %s failed; starting a new thread: %s",
                    resume_thread_id[:8],
                    exc,
                )
                result = None
        if result is None:
            result = await asyncio.wait_for(
                self._request("thread/start", {"cwd": self._cwd, **THREAD_SAFETY}),
                timeout=30.0,
            )
        thread_obj = result.get("thread") or {}
        tid = (
            thread_obj.get("id")
            or thread_obj.get("sessionId")
            or result.get("sessionId")
            or result.get("threadId")
        )
        if not tid:
            raise CodexClientError(
                f"thread/start returned no thread id (keys: "
                f"{sorted(result.keys())})"
            )
        self._thread_id = str(tid)
        self.model = str(result.get("model") or "") or None
        self.reasoning_effort = str(result.get("reasoningEffort") or "") or None
        logger.info(
            "Codex thread/%s: id=%s model=%s effort=%s cwd=%s",
            "resume" if self.resumed else "start",
            self._thread_id[:8],
            self.model,
            self.reasoning_effort,
            self._cwd,
        )
        return self._thread_id

    async def list_models(self) -> dict[str, list[str]]:
        """The models this Codex offers, each with the reasoning efforts it
        takes. Asked once per process; empty when Codex would not say."""
        if self._models is not None:
            return self._models
        models: dict[str, list[str]] = {}
        try:
            cursor: Optional[str] = None
            for _ in range(10):
                params: dict = {"includeHidden": True}
                if cursor:
                    params["cursor"] = cursor
                res = await asyncio.wait_for(self._request("model/list", params), timeout=15.0)
                for m in res.get("data") or []:
                    if not isinstance(m, dict):
                        continue
                    efforts = [
                        str(e.get("reasoningEffort"))
                        for e in (m.get("supportedReasoningEfforts") or [])
                        if isinstance(e, dict) and e.get("reasoningEffort")
                    ]
                    for key in ("model", "id"):
                        mid = str(m.get(key) or "")
                        if mid:
                            models[mid] = efforts
                cursor = res.get("nextCursor")
                if not cursor:
                    break
        except Exception as exc:  # noqa: BLE001
            logger.warning("Codex model/list failed: %s", exc)
        self._models = models
        return models

    async def prompt(
        self,
        text: str,
        *,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        on_event: EventHandler | None = None,
        timeout_s: float = _DEFAULT_TURN_TIMEOUT_S,
        silent_timeout_s: float = _SILENT_TIMEOUT_S,
    ) -> CodexTurnResult:
        if not self._initialized:
            await self.start()
        if not self._thread_id:
            await self.ensure_thread()
        assert self._thread_id is not None

        # Reset per-turn state.
        self._turn_active = True
        self._turn_completed = asyncio.Event()
        self._turn_text_parts = []
        self._turn_reasoning_parts = []
        self._turn_items = []
        self._turn_tool_count = 0
        self._turn_on_event = on_event
        # Disarm the silent-timeout watchdog at the start of the turn —
        # `_handle_notification` arms it on the first event from Codex
        # and resets it on every subsequent event. This means slow
        # first-token (legitimate for reasoning models) doesn't trip
        # the watchdog, but a hung subprocess mid-turn does.
        self._turn_last_activity_at = None
        self._turn_error = None
        self._items = {}

        result = CodexTurnResult(thread_id=self._thread_id)

        logger.info(
            "Codex turn/start thread=%s text=%r",
            (self._thread_id or "?")[:8],
            text[:60],
        )
        params: dict = {
            "threadId": self._thread_id,
            "input": [{"type": "text", "text": text}],
        }
        # Codex keeps an override for the turns after it too.
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        try:
            ts = await asyncio.wait_for(
                self._request("turn/start", params),
                timeout=10.0,
            )
        except Exception as exc:
            self._turn_active = False
            self._turn_on_event = None
            result.error = self._format_error("turn/start failed", exc)
            result.should_retire = True
            return result

        result.turn_id = (ts.get("turn") or {}).get("id")
        self._current_turn_id = result.turn_id
        if model:
            self.model = model
        if effort:
            self.reasoning_effort = effort
        logger.info(
            "Codex turn started: id=%s, waiting for completion (timeout=%.0fs)",
            (result.turn_id or "?")[:8],
            timeout_s,
        )

        # Wait for turn/completed or the silent-timeout watchdog. The
        # watchdog only fires once we've seen at least one event from
        # Codex (`_turn_last_activity_at is not None`); the `timeout_s`
        # deadline only catches a subprocess that never speaks. Once Codex
        # is producing events there is no total turn budget — a long turn
        # that keeps working runs to completion.
        deadline = asyncio.get_event_loop().time() + timeout_s
        try:
            while True:
                if self._turn_last_activity_at is None:
                    remaining = deadline - asyncio.get_event_loop().time()
                    if remaining <= 0:
                        raise asyncio.TimeoutError()
                else:
                    remaining = silent_timeout_s
                if self._server_tasks and self._turn_last_activity_at is not None:
                    # Codex waits on us (an approval with the user), not
                    # the other way round.
                    self._turn_last_activity_at = asyncio.get_event_loop().time()
                if self._turn_last_activity_at is not None:
                    silent = (
                        asyncio.get_event_loop().time()
                        - self._turn_last_activity_at
                    )
                    if silent > silent_timeout_s:
                        await self._issue_interrupt(result.turn_id)
                        result.interrupted = True
                        result.should_retire = True
                        result.error = (
                            f"Codex emitted no events for {silent_timeout_s:.0f}s "
                            f"mid-turn; retiring session"
                        )
                        break
                try:
                    await asyncio.wait_for(
                        self._turn_completed.wait(),
                        timeout=min(remaining, silent_timeout_s),
                    )
                    break
                except asyncio.TimeoutError:
                    # Either the overall deadline or the watchdog
                    # re-check window — loop to recheck both.
                    continue
        except asyncio.TimeoutError:
            await self._issue_interrupt(result.turn_id)
            result.interrupted = True
            result.should_retire = True
            result.error = f"Codex never started the turn within {timeout_s:.0f}s"
        except asyncio.CancelledError:
            # Stopped. Without this the Codex process worked on: only our
            # wait for it was cancelled, and the next message steered the
            # turn that was meant to be over.
            try:
                await asyncio.shield(self._issue_interrupt(result.turn_id))
            except BaseException:  # noqa: BLE001
                pass
            raise
        finally:
            self._turn_active = False
            self._turn_on_event = None
            self._current_turn_id = None

        result.text = "".join(self._turn_text_parts)
        result.reasoning = "".join(self._turn_reasoning_parts)
        result.items = list(self._turn_items)
        result.tool_use_count = self._turn_tool_count
        if self._turn_error and result.error is None:
            result.error = self._turn_error
            result.is_error = True
        return result

    async def cancel(self) -> None:
        """Interrupt the turn in flight. It was a no-op, so Stop left
        Codex working on the turn."""
        if not self.is_alive or not self._thread_id or not self._turn_active:
            return
        await self._issue_interrupt(self._current_turn_id)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._terminate()

    # ────────────────────────────────────────────────────────────────────
    # Internals — wire protocol
    # ────────────────────────────────────────────────────────────────────

    def _next_id(self) -> int:
        self._next_request_id += 1
        return self._next_request_id

    async def _request(self, method: str, params: dict) -> dict:
        if self._proc is None or self._proc.stdin is None:
            raise CodexClientError("subprocess not started")
        req_id = self._next_id()
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        self._pending[req_id] = fut
        await self._send_line(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        )
        try:
            return await fut
        finally:
            self._pending.pop(req_id, None)

    async def _notification(self, method: str, params: dict) -> None:
        await self._send_line(
            {"jsonrpc": "2.0", "method": method, "params": params}
        )

    async def _respond(self, req_id: Any, result: dict) -> None:
        await self._send_line({"jsonrpc": "2.0", "id": req_id, "result": result})

    async def _respond_error(self, req_id: Any, code: int, msg: str) -> None:
        await self._send_line(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": code, "message": msg},
            }
        )

    async def _send_line(self, payload: dict) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise CodexClientError("stdin not available")
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._stdin_lock:
            try:
                self._proc.stdin.write(data)
                await self._proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as e:
                raise CodexClientError(f"Codex stdin closed: {e}") from e

    async def _issue_interrupt(self, turn_id: Optional[str]) -> None:
        if not (self._thread_id and turn_id):
            return
        self._interrupted_turns.add(turn_id)
        try:
            await asyncio.wait_for(
                self._request(
                    "turn/interrupt",
                    {"threadId": self._thread_id, "turnId": turn_id},
                ),
                timeout=5.0,
            )
        except Exception:
            # "no active turn to interrupt" is fine; subprocess crash too.
            pass

    async def _read_stdout(self) -> None:
        # Snapshot the stream so close() flipping self._proc to None
        # mid-iteration doesn't crash this task on the next readline.
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        stdout = proc.stdout
        try:
            while True:
                line = await stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    logger.debug("Codex non-JSON stdout: %r", line[:200])
                    continue
                await self._dispatch(msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Codex stdout reader crashed")
        finally:
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(CodexClientError("Codex subprocess exited"))
            self._pending.clear()
            # Unblock any active turn waiter
            if self._turn_active and not self._turn_completed.is_set():
                self._turn_error = "Codex subprocess exited mid-turn"
                self._turn_completed.set()

    async def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        stderr = proc.stderr
        try:
            while True:
                line = await stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip("\n")
                if text:
                    self._stderr_tail.append(text)
                    logger.debug("Codex stderr: %s", text)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Codex stderr reader crashed")

    async def _dispatch(self, msg: dict) -> None:
        # Response to our request
        if "id" in msg and ("result" in msg or "error" in msg):
            req_id = msg.get("id")
            fut = self._pending.get(req_id)  # type: ignore[arg-type]
            if fut is None or fut.done():
                return
            if "error" in msg:
                err = msg["error"] or {}
                fut.set_exception(
                    CodexClientError(
                        f"{err.get('code')}: {err.get('message') or err}"
                    )
                )
            else:
                fut.set_result(msg.get("result") or {})
            return

        method = msg.get("method")
        if not method:
            return
        params = msg.get("params") or {}

        # Server-initiated request — must respond
        if "id" in msg:
            self._bump_activity()
            task = asyncio.create_task(
                self._handle_server_request(msg["id"], method, params),
                name=f"codex-request-{method}",
            )
            self._server_tasks.add(task)
            task.add_done_callback(self._server_tasks.discard)
            return

        # Notification — accumulate / project
        await self._handle_notification(method, params)

    async def _handle_server_request(
        self, req_id: Any, method: str, params: dict
    ) -> None:
        # Server-initiated requests (approvals, MCP elicitations) are
        # also evidence Codex is alive and making progress — bump the
        # watchdog so a turn that pauses on approvals doesn't get
        # retired while waiting on the operator.
        self._bump_activity()
        handler = self._server_request_handler
        try:
            if handler is None:
                # No handler installed — decline cleanly so codex doesn't hang.
                await self._respond_error(req_id, -32601, f"no handler for {method}")
                return
            try:
                result = await handler(method, params)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.exception("Codex server-request handler raised")
                await self._respond_error(req_id, -32603, str(e))
                return
            await self._respond(req_id, result or {})
        except CodexClientError as exc:
            logger.warning("could not answer Codex %s: %s", method, exc)
        finally:
            self._bump_activity()

    def _bump_activity(self) -> None:
        """Record that Codex just emitted SOMETHING (any RPC call,
        notification, or delta). Resets the silent-timeout watchdog.
        Only meaningful during an active turn; outside a turn the
        watchdog isn't running so this is a cheap no-op."""
        if self._turn_active:
            self._turn_last_activity_at = asyncio.get_event_loop().time()

    async def _handle_notification(self, method: str, params: dict) -> None:
        # Any notification arriving from Codex is proof of life; reset
        # the silent-timeout watchdog before doing anything else with
        # the payload. Critically, this means text/reasoning deltas and
        # item/started events keep the watchdog from firing during long
        # streamed responses or in-flight tool execution — both of
        # which used to leave the old `_turn_last_tool_at`-keyed
        # watchdog ticking down to a premature retire.
        self._bump_activity()

        if method == "item/started":
            item = params.get("item") or {}
            if isinstance(item, dict) and item.get("id"):
                self._items[str(item["id"])] = item

        # Forward raw to live handler for streaming UI
        if self._turn_on_event is not None and self._turn_active:
            try:
                await self._turn_on_event({"method": method, "params": params})
            except Exception:
                logger.exception("Codex on_event handler raised")

        if method == "turn/completed":
            # turn payload carries failure info when status != "completed".
            # Always prefer a turn.error.message over earlier generic
            # markers (systemError, etc.) — it's the most specific.
            turn = params.get("turn") or {}
            if turn.get("id") in self._interrupted_turns and turn.get("id") != self._current_turn_id:
                self._interrupted_turns.discard(turn.get("id"))
                return
            status = (turn.get("status") or "").strip()
            err = turn.get("error") or {}
            if err:
                self._turn_error = _explain_error(str(err.get("message") or err))
            elif status and status not in {"completed", "interrupted"}:
                self._turn_error = self._turn_error or f"turn ended status={status}"
            self._turn_completed.set()
            return

        # Codex emits top-level `error` notifications for auth refresh
        # failures, network errors, etc. Surface immediately AND prefer
        # this over an earlier generic systemError marker.
        if method == "error":
            err = params.get("error") or {}
            msg = (
                err.get("message")
                or err.get("codexErrorInfo")
                or "Codex error"
            )
            # Common case: stale OAuth — tell the user to re-login.
            info = str(err.get("codexErrorInfo") or "").lower()
            lowered = str(msg).lower()
            if "unauthorized" in info or "refresh" in lowered or "token" in lowered:
                self._turn_error = (
                    f"Codex auth needs refresh — run `codex logout && codex login`. "
                    f"Original: {msg}"
                )
            else:
                self._turn_error = _explain_error(str(msg))
            self._turn_completed.set()
            return

        if method == "model/rerouted":
            to_model = params.get("toModel")
            if isinstance(to_model, str) and to_model:
                logger.info(
                    "Codex rerouted %s → %s (%s)",
                    params.get("fromModel"),
                    to_model,
                    params.get("reason"),
                )
                self.model = to_model
            return

        # Thread-level system error: record as a fallback marker but
        # don't signal turn completion yet — the more specific `error`
        # notification + `turn/completed` payload follow within ms and
        # carry the actual cause (auth refresh, network, etc.). If
        # those never arrive, the outer prompt timeout still catches us.
        if method == "thread/status/changed":
            status_obj = params.get("status") or {}
            if str(status_obj.get("type") or "") == "systemError":
                if self._turn_error is None:
                    self._turn_error = "Codex thread entered systemError"
            return

        # MCP startup status: log so the operator sees the freyja MCP
        # bridge come online (or hear about it failing).
        if method == "mcpServer/startupStatus/updated":
            name = params.get("name") or "?"
            status = params.get("status") or "?"
            err = params.get("error")
            if err:
                logger.warning("Codex MCP %s: %s — %s", name, status, err)
            else:
                logger.info("Codex MCP %s: %s", name, status)
            return

        # `thread/started` and `turn/started` are informational acks of
        # our own RPCs; the result payload already gave us the ids.
        if method in {"thread/started", "turn/started", "remoteControl/status/changed"}:
            return

        if method == "item/completed":
            item = params.get("item") or {}
            item_type = str(item.get("type") or "")
            self._turn_items.append(params)
            if item_type == "agentMessage":
                text = str(item.get("text") or "")
                if text:
                    self._turn_text_parts.append(text)
            elif item_type == "reasoning":
                # reasoning items carry "summary" or "content" arrays
                for k in ("summary", "content"):
                    arr = item.get(k) or []
                    if isinstance(arr, list):
                        for entry in arr:
                            if isinstance(entry, str):
                                self._turn_reasoning_parts.append(entry)
                            elif isinstance(entry, dict):
                                t = entry.get("text") or entry.get("content")
                                if isinstance(t, str):
                                    self._turn_reasoning_parts.append(t)
            elif item_type in {
                "commandExecution",
                "fileChange",
                "mcpToolCall",
                "dynamicToolCall",
            }:
                self._turn_tool_count += 1
            return

        # Delta items — display only; forwarded above to on_event.
        # Unknown notifications: log + ignore.
        if not method.startswith("item/"):
            logger.debug("Codex unhandled notification: %s", method)

    # ────────────────────────────────────────────────────────────────────
    # Internals — termination + diagnostics
    # ────────────────────────────────────────────────────────────────────

    async def _terminate(self) -> None:
        for task in list(self._server_tasks):
            task.cancel()
        self._server_tasks.clear()
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.returncode is None:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3.0)
                    except asyncio.TimeoutError:
                        proc.kill()
                        await proc.wait()
            except ProcessLookupError:
                pass
        for task in (self._stdout_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._stdout_task = None
        self._stderr_task = None

    def stderr_tail(self, lines: int = 20) -> list[str]:
        return list(self._stderr_tail)[-lines:]

    def _format_error(self, prefix: str, exc: Any = "") -> str:
        body = f"{prefix}: {exc}" if str(exc) else prefix
        tail = "\n".join(self.stderr_tail(20))
        return f"{body}\nstderr:\n{tail}" if tail.strip() else body
