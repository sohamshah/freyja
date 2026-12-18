"""Freyja's approvals for the harness runtimes (Claude Code, Codex).

A harness CLI owns its own agent loop, but it asks its host before it runs
a tool: Claude Code sends a `can_use_tool` control request (the SDK's
canUseTool, enabled by `--permission-prompt-tool=stdio`), and Codex sends
`item/*/requestApproval` requests. Both land here. Each request becomes the
same `request_permission(action, level, details)` call a native tool makes,
so the session's tier decides what runs without asking and the user sees
the command or path word for word before anything else runs.

Levels follow the native tools: shell commands use the bash classifier,
file writes inside the session's workspace are LOW, writes elsewhere HIGH,
and writes to startup, credential and tool-config files DANGEROUS.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from engine.permissions import PermissionLevel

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
    async with _lock_for(handler):
        result = handler.request_permission(
            action=request.prompt, level=request.level, details=request.details
        )
        if asyncio.iscoroutine(result):
            result = await result
    return bool(getattr(result, "approved", False)), str(getattr(result, "response", "") or "")


# ─── Shell commands ─────────────────────────────────────────────────────

_SHELL_META = ("|", ";", "&", "$", "`", "<", ">", "\n", "(", ")")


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


def command_level(command: str) -> PermissionLevel:
    """The bash tool's risk level for `command`. A pipe, chain, redirect
    or substitution is never LOW: anything can follow it."""
    script = _unwrap_shell(command)
    try:
        from bridge.tools.bash_tool import classify_command_risk  # noqa: PLC0415

        level = classify_command_risk(script)
    except Exception:  # noqa: BLE001
        logger.exception("bash risk classifier failed; treating the command as HIGH")
        return PermissionLevel.HIGH
    if not isinstance(level, PermissionLevel):
        level = PermissionLevel.MEDIUM
    if level == PermissionLevel.LOW and any(m in script for m in _SHELL_META):
        return PermissionLevel.MEDIUM
    return level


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
_SECRET_READS = (".ssh", ".gnupg", ".aws", ".freyja", "Library/Keychains", ".config/gh", ".netrc")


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


def write_level(path: str, workspace: str) -> PermissionLevel:
    """Risk of writing `path`: LOW inside the workspace, HIGH outside it,
    DANGEROUS for startup, credential and tool-config files."""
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
    """Reading is LOW, except credential folders, which are HIGH."""
    if not path:
        return PermissionLevel.LOW
    target = _resolve(path, workspace)
    return PermissionLevel.HIGH if _home_under(target, _SECRET_READS) else PermissionLevel.LOW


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
        details = [f"Working directory: {workspace}"]
        if inp.get("description"):
            details.insert(0, f"The agent's description: {inp['description']}")
        if inp.get("run_in_background"):
            details.append("Runs in the background")
        return HarnessAsk(
            prompt=f"Claude Code wants to run: {command}",
            level=command_level(command),
            details="\n".join(details),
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
        return HarnessAsk(
            prompt=f"Claude Code wants to {verb} {path}",
            level=write_level(path, workspace) if path else PermissionLevel.HIGH,
            details=body,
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
    level = command_level(command) if command else PermissionLevel.HIGH
    details = []
    if params.get("reason"):
        details.append(f"Codex says: {params['reason']}")
    details.append(f"Working directory: {params.get('cwd') or workspace}")
    network = params.get("networkApprovalContext")
    if network:
        details.append(f"Network access: {_clip(network, 500)}")
        level = _max(level, PermissionLevel.MEDIUM)
    if params.get("kind") == "writeStdin":
        level = _max(level, PermissionLevel.MEDIUM)
        prompt = f"Codex wants to type into a running command: {command}"
    else:
        prompt = f"Codex wants to run: {command or '(command not given)'}"
    return HarnessAsk(prompt=prompt, level=level, details="\n".join(details))


def codex_file_change_ask(params: dict, changes: Optional[list], workspace: str) -> HarnessAsk:
    paths = [str(c.get("path") or "") for c in (changes or []) if isinstance(c, dict)]
    paths = [p for p in paths if p]
    if paths:
        level = _max(*(write_level(p, workspace) for p in paths))
    else:
        level = PermissionLevel.HIGH
    details = []
    if params.get("reason"):
        details.append(f"Codex says: {params['reason']}")
    grant_root = params.get("grantRoot")
    if grant_root:
        level = _max(level, write_level(str(grant_root), workspace), PermissionLevel.HIGH)
        details.append(f"Also asks to write anywhere under {grant_root}")
    for c in changes or []:
        if isinstance(c, dict):
            details.append(f"{(c.get('kind') or {}).get('type') or 'update'} {c.get('path')}:\n{_clip(c.get('diff') or '', 2000)}")
    shown = ", ".join(paths) if paths else "files it did not name"
    return HarnessAsk(prompt=f"Codex wants to change {shown}", level=level, details="\n".join(details))


def codex_permissions_ask(params: dict) -> HarnessAsk:
    details = [f"Requested: {_clip(params.get('permissions') or {}, 2000)}"]
    if params.get("reason"):
        details.insert(0, f"Codex says: {params['reason']}")
    return HarnessAsk(
        prompt="Codex asks for more access (network or files outside its sandbox)",
        level=PermissionLevel.HIGH,
        details="\n".join(details),
    )
