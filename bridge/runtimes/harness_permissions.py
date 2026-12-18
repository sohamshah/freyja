"""Freyja's approvals for the harness runtimes (Claude Code, Codex).

A harness CLI owns its own agent loop, but it asks its host before it runs
a tool: Claude Code sends a `can_use_tool` control request (the SDK's
canUseTool, enabled by `--permission-prompt-tool=stdio`), and Codex sends
`item/*/requestApproval` requests. Both land here. Each request becomes the
same `request_permission(action, level, details)` call a native tool makes,
so the session's tier decides what runs without asking and the user sees
the command or path word for word before anything else runs.

Levels follow the native tools: shell commands use the bash tool's
assess_command, file writes inside the session's workspace are LOW, writes
elsewhere HIGH, and writes to startup, credential and tool-config files
DANGEROUS. A write to a protected path (protected_paths, plus Claude Code's
and Codex's own settings) is marked protected, so the owner is asked at
every tier, yolo included, as for a native tool.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from bridge.tools.protected_paths import protected_path_reason, secret_in_text
from engine.permissions import PermissionLevel, approval_text

logger = logging.getLogger(__name__)

# Returns the session's permission handler, or None when it has none.
HandlerGetter = Callable[[], Any]

_ORDER = [
    PermissionLevel.LOW,
    PermissionLevel.MEDIUM,
    PermissionLevel.HIGH,
    PermissionLevel.DANGEROUS,
]


def _max(*levels: PermissionLevel) -> PermissionLevel:
    return max(levels, key=lambda lv: _ORDER.index(lv) if lv in _ORDER else 0)


@dataclass(frozen=True)
class HarnessAsk:
    """One approval to put to the user: what runs, how risky, and why."""

    prompt: str
    level: PermissionLevel
    details: str = ""
    # Writes a protected path: asked at every tier, yolo included.
    protected: bool = False


# ─── Asking ─────────────────────────────────────────────────────────────

# One prompt at a time per handler, as the engine's tool registry does.
_LOCKS: "weakref.WeakKeyDictionary[Any, asyncio.Lock]" = weakref.WeakKeyDictionary()


def _lock_for(handler: Any) -> asyncio.Lock:
    try:
        lock = _LOCKS.get(handler)
        if lock is None:
            lock = asyncio.Lock()
            _LOCKS[handler] = lock
        return lock
    except TypeError:  # not weak-referenceable
        return asyncio.Lock()


async def ask(handler: Any, request: HarnessAsk) -> tuple[bool, str]:
    """Put `request` to the session's handler. (approved, response text).

    No handler means no one can approve, so the answer is no."""
    if handler is None:
        return False, "this session has no approval handler"
    extra = {"protected": True} if request.protected else {}
    async with _lock_for(handler):
        result = handler.request_permission(
            action=request.prompt, level=request.level, details=request.details, **extra
        )
        if asyncio.iscoroutine(result):
            result = await result
    return bool(getattr(result, "approved", False)), str(getattr(result, "response", "") or "")


# ─── Shell commands ─────────────────────────────────────────────────────


def _unwrap_shell(command: str) -> str:
    """The script inside `bash -lc '<script>'`, which Codex shows for
    every command; the command itself otherwise."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    if (
        len(argv) == 3
        and os.path.basename(argv[0]) in ("bash", "zsh", "sh")
        and argv[1] in ("-c", "-lc", "-ic")
    ):
        return argv[2]
    return command


@dataclass(frozen=True)
class _CommandRating:
    level: PermissionLevel
    protected: bool
    reasons: tuple[str, ...]


def command_rating(command: str, working_dir: str | None = None) -> _CommandRating:
    """The bash tool's rating of `command` (assess_command)."""
    try:
        from bridge.tools.command_risk import assess_command  # noqa: PLC0415

        risk = assess_command(_unwrap_shell(command), working_dir)
    except Exception:  # noqa: BLE001
        logger.exception("command risk check failed; treating the command as HIGH")
        return _CommandRating(PermissionLevel.HIGH, False, ("its risk could not be read",))
    return _CommandRating(risk.level, bool(risk.protected), tuple(risk.reasons))


# ─── Paths ──────────────────────────────────────────────────────────────

# Files and folders that run code at login or shell start, hold
# credentials, or configure an agent's tools and permissions.
_DANGEROUS_HOME = (
    ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".zlogout",
    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".config/fish",
    ".ssh", ".gnupg", ".aws", ".config/gh", ".netrc", ".gitconfig",
    "Library/LaunchAgents", "Library/Keychains",
    ".freyja", ".claude", ".claude.json", ".codex",
)
_DANGEROUS_ANYWHERE = (
    "/Library/LaunchAgents", "/Library/LaunchDaemons", "/etc", "/Applications/Freyja.app",
)
# Inside any folder, including the workspace.
_DANGEROUS_PARTS = (".git/hooks", ".git/config", ".claude", ".codex", ".freyja", ".mcp.json", ".envrc")
# The harnesses' own settings: a write there can turn their approvals off
# or add a hook that runs a command. Protected, like Freyja's settings.
_HARNESS_SETTINGS = re.compile(
    r"(?:^|/)(?:\.claude/settings(?:\.local)?\.json|\.claude\.json|\.codex/config\.toml)$",
    re.IGNORECASE,
)


def _resolve(path: str, workspace: str) -> Path:
    p = Path(os.path.expanduser(str(path or "")))
    if not p.is_absolute():
        p = Path(workspace) / p
    try:
        return p.resolve()
    except (OSError, RuntimeError):
        return p


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _home_under(path: Path, names: tuple[str, ...]) -> bool:
    home = Path.home()
    home = home.resolve() if home.exists() else home
    return any(_under(path, home / n) for n in names)


def write_risk(path: str, workspace: str) -> tuple[PermissionLevel, str | None]:
    """Risk of writing `path`, and what protected file it is (or None).
    LOW inside the workspace, HIGH outside it, DANGEROUS for startup,
    credential and tool-config files."""
    target = _resolve(path, workspace)
    protected = protected_path_reason(target)
    if protected is None and _HARNESS_SETTINGS.search(target.as_posix()):
        protected = "a coding agent's settings"
    if protected:
        return PermissionLevel.DANGEROUS, protected
    return write_level(path, workspace), None


def write_level(path: str, workspace: str) -> PermissionLevel:
    target = _resolve(path, workspace)
    text = target.as_posix()
    if _home_under(target, _DANGEROUS_HOME) or any(
        text == d or text.startswith(d + "/") for d in _DANGEROUS_ANYWHERE
    ):
        return PermissionLevel.DANGEROUS
    if any(f"/{part}/" in text + "/" for part in _DANGEROUS_PARTS):
        return PermissionLevel.DANGEROUS
    root = _resolve(workspace, workspace)
    if _under(target, root):
        return PermissionLevel.LOW
    return PermissionLevel.HIGH


def read_level(path: str, workspace: str) -> PermissionLevel:
    """Reading is LOW, except a file that holds keys or tokens, which is HIGH."""
    if not path:
        return PermissionLevel.LOW
    target = _resolve(path, workspace)
    return PermissionLevel.HIGH if secret_in_text(target.as_posix()) else PermissionLevel.LOW


def _clip(text: Any, limit: int = 4000) -> str:
    s = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, indent=1, default=str)
    return s if len(s) <= limit else s[:limit] + f"\n… ({len(s) - limit} more characters)"


# ─── Claude Code ────────────────────────────────────────────────────────

_CLAUDE_LOW_TOOLS = frozenset(
    {
        "Task", "Agent", "TodoWrite", "TodoRead", "ExitPlanMode", "EnterPlanMode",
        "AskUserQuestion", "Skill", "ToolSearch", "SlashCommand", "WebSearch",
        "BashOutput", "KillShell", "KillBash", "TaskOutput", "TaskStop", "ListMcpResourcesTool",
    }
)
_CLAUDE_READ_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead"})
_CLAUDE_WRITE_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})


def claude_code_ask(tool_name: str, tool_input: dict, workspace: str) -> HarnessAsk:
    """The approval a Claude Code tool call needs."""
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == "Bash":
        command = str(inp.get("command") or "")
        rating = command_rating(command, workspace)
        details = []
        if rating.reasons:
            details.append("Why it asks: " + "; ".join(rating.reasons[:4]))
        if inp.get("description"):
            details.append(f"The agent describes it as: {approval_text(str(inp['description']), 300)}")
        details.append(f"Working directory: {workspace}")
        if inp.get("run_in_background"):
            details.append("Runs in the background")
        return HarnessAsk(
            prompt=f"Claude Code wants to run: {approval_text(command)}",
            level=rating.level,
            details="\n".join(details),
            protected=rating.protected,
        )
    if tool_name in _CLAUDE_WRITE_TOOLS:
        path = str(inp.get("file_path") or inp.get("notebook_path") or "")
        verb = "write" if tool_name == "Write" else "edit"
        if tool_name == "Write":
            body = _clip(inp.get("content") or "")
        elif tool_name == "MultiEdit":
            body = _clip(inp.get("edits") or [])
        elif tool_name == "NotebookEdit":
            body = _clip(inp.get("new_source") or "")
        else:
            body = f"Replace:\n{_clip(inp.get('old_string') or '', 2000)}\nWith:\n{_clip(inp.get('new_string') or '', 2000)}"
        level, protected = write_risk(path, workspace) if path else (PermissionLevel.HIGH, None)
        if protected:
            body = f"This file is {protected}. A change here can run code later or change what agents may do.\n{body}"
        return HarnessAsk(
            prompt=f"Claude Code wants to {verb} {path}",
            level=level,
            details=body,
            protected=bool(protected),
        )
    if tool_name in _CLAUDE_READ_TOOLS:
        path = str(inp.get("file_path") or inp.get("path") or inp.get("notebook_path") or "")
        what = path or str(inp.get("pattern") or "")
        return HarnessAsk(
            prompt=f"Claude Code wants to read {what}",
            level=read_level(path, workspace),
            details=_clip(inp, 1000),
        )
    if tool_name == "WebFetch":
        return HarnessAsk(
            prompt=f"Claude Code wants to fetch {inp.get('url') or ''}",
            level=PermissionLevel.MEDIUM,
            details=_clip(inp.get("prompt") or "", 1000),
        )
    if tool_name in _CLAUDE_LOW_TOOLS:
        return HarnessAsk(prompt=f"Claude Code wants to use {tool_name}", level=PermissionLevel.LOW, details=_clip(inp, 1000))
    if tool_name.startswith("mcp__freyja__"):
        # Freyja's own tools: the bridge asks for each one itself when the
        # call arrives (_dispatch_harness_tool_call), with the target app.
        return HarnessAsk(prompt=f"Claude Code wants to use {tool_name}", level=PermissionLevel.LOW, details=_clip(inp, 1000))
    return HarnessAsk(
        prompt=f"Claude Code wants to use {tool_name}",
        level=PermissionLevel.MEDIUM,
        details=_clip(inp),
    )


async def answer_claude_code(
    handler: Any, tool_name: str, tool_input: dict, workspace: str
) -> dict:
    """The `can_use_tool` reply for Claude Code: allow with the input as
    sent, or deny with a message the agent reads."""
    request = claude_code_ask(tool_name, tool_input, workspace)
    approved, response = await ask(handler, request)
    if approved:
        return {"behavior": "allow", "updatedInput": tool_input}
    why = f": {response}" if response and response not in ("deny", "denied") else ""
    return {"behavior": "deny", "message": f"The user did not allow this in Freyja{why}."}


# ─── Codex ──────────────────────────────────────────────────────────────


def codex_command_ask(params: dict, workspace: str) -> HarnessAsk:
    command = str(params.get("command") or "")
    cwd = str(params.get("cwd") or workspace)
    rating = (
        command_rating(command, cwd)
        if command
        else _CommandRating(PermissionLevel.HIGH, False, ("Codex did not say which command",))
    )
    level = rating.level
    details = []
    if rating.reasons:
        details.append("Why it asks: " + "; ".join(rating.reasons[:4]))
    if params.get("reason"):
        details.append(f"Codex says: {params['reason']}")
    details.append(f"Working directory: {params.get('cwd') or workspace}")
    network = params.get("networkApprovalContext")
    if network:
        details.append(f"Network access: {_clip(network, 500)}")
        level = _max(level, PermissionLevel.MEDIUM)
    if params.get("kind") == "writeStdin":
        level = _max(level, PermissionLevel.MEDIUM)
        prompt = f"Codex wants to type into a running command: {approval_text(command)}"
    else:
        prompt = f"Codex wants to run: {approval_text(command) if command else '(command not given)'}"
    return HarnessAsk(prompt=prompt, level=level, details="\n".join(details), protected=rating.protected)


def codex_file_change_ask(params: dict, changes: Optional[list], workspace: str) -> HarnessAsk:
    paths = [str(c.get("path") or "") for c in (changes or []) if isinstance(c, dict)]
    paths = [p for p in paths if p]
    risks = [write_risk(p, workspace) for p in paths]
    level = _max(*(r[0] for r in risks)) if risks else PermissionLevel.HIGH
    protected = [r[1] for r in risks if r[1]]
    details = []
    if params.get("reason"):
        details.append(f"Codex says: {params['reason']}")
    grant_root = params.get("grantRoot")
    if grant_root:
        root_level, root_protected = write_risk(str(grant_root), workspace)
        level = _max(level, root_level, PermissionLevel.HIGH)
        if root_protected:
            protected.append(root_protected)
        details.append(f"Also asks to write anywhere under {grant_root}")
    if protected:
        details.insert(0, f"Changes {protected[0]}. A change here can run code later or change what agents may do.")
    for c in changes or []:
        if isinstance(c, dict):
            details.append(f"{(c.get('kind') or {}).get('type') or 'update'} {c.get('path')}:\n{_clip(c.get('diff') or '', 2000)}")
    shown = ", ".join(paths) if paths else "files it did not name"
    return HarnessAsk(
        prompt=f"Codex wants to change {shown}",
        level=level,
        details="\n".join(details),
        protected=bool(protected),
    )


def codex_permissions_ask(params: dict) -> HarnessAsk:
    details = [f"Requested: {_clip(params.get('permissions') or {}, 2000)}"]
    if params.get("reason"):
        details.insert(0, f"Codex says: {params['reason']}")
    return HarnessAsk(
        prompt="Codex asks for more access (network or files outside its sandbox)",
        level=PermissionLevel.HIGH,
        details="\n".join(details),
    )
