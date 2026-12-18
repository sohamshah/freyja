"""
Permission types for human-in-the-loop interactions.

Pure data types extracted from the CLI human interaction system.
No UI dependencies (Rich, prompt_toolkit, etc.).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Protocol, runtime_checkable


class PermissionLevel(Enum):
    """Permission levels for actions."""

    INFO = "info"
    """Just requesting information, no permission needed."""

    LOW = "low"
    """Low-risk action, auto-approve by default."""

    MEDIUM = "medium"
    """Medium-risk, prompt user but allow quick approval."""

    HIGH = "high"
    """High-risk, require explicit confirmation."""

    DANGEROUS = "dangerous"
    """Dangerous action, require explicit y/n confirmation."""


@dataclass
class HumanResponse:
    """Response from a human interaction."""

    approved: bool
    """Whether the action was approved (for permission requests)."""

    response: str
    """The human's text response."""

    timestamp: datetime = field(default_factory=datetime.now)
    """When the response was given."""


@dataclass
class PermissionRequest:
    """Describes a permission check to present to the user.

    Attributes
    ----------
    prompt : str
        Human-readable description of the action, e.g.
        ``"Delete resource 'foo' (id: abc)"``.
    level : PermissionLevel
        Risk level -- determines how the handler presents the prompt.
    details : str or None
        Optional extra context shown below the main prompt.
    """

    prompt: str
    level: PermissionLevel
    details: str | None = None
    protected: bool = False
    """The action writes a protected path (shell startup files, LaunchAgents,
    git hooks, Freyja's own settings and control files). The desktop handler
    asks for it at every tier, yolo included."""


# Longest action text an approval prompt shows. A longer command is cut in
# the middle, and the prompt says how much is not shown.
APPROVAL_TEXT_LIMIT = 1600

_INVISIBLE = {
    # Bidi overrides and zero-width characters can make text read
    # differently from what runs.
    0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2028, 0x2029,
    0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069, 0xFEFF,
}


def approval_text(text: str, limit: int = APPROVAL_TEXT_LIMIT) -> str:
    """Show ``text`` word for word in an approval prompt.

    Control and invisible characters are shown as escapes, so the prompt
    reads the same as what runs. Text over ``limit`` keeps its start and its
    end, and the cut says how many characters are not shown.
    """
    shown = []
    for char in str(text):
        code = ord(char)
        if char in "\n\t":
            shown.append(char)
        elif code < 0x20 or code == 0x7F or 0x80 <= code < 0xA0 or code in _INVISIBLE:
            shown.append(f"\\x{code:02x}" if code < 0x100 else f"\\u{code:04x}")
        else:
            shown.append(char)
    out = "".join(shown)
    if len(out) <= limit:
        return out
    head = out[: limit * 2 // 3]
    tail = out[-(limit // 3):]
    hidden = len(out) - len(head) - len(tail)
    return f"{head}\n… [{hidden} characters not shown] …\n{tail}"


def approval_arguments(arguments: object, limit: int = APPROVAL_TEXT_LIMIT) -> str:
    """A tool's arguments as compact JSON for an approval prompt."""
    import json

    try:
        text = json.dumps(arguments, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        text = repr(arguments)
    return approval_text(text, limit)


@runtime_checkable
class HumanInteractionHandler(Protocol):
    """Protocol for handling human-in-the-loop interactions.

    Implementations provide the actual UI (CLI, HTTP, etc.).
    This protocol defines only the interface contract.
    """

    def request_permission(
        self,
        action: str,
        level: PermissionLevel = PermissionLevel.MEDIUM,
        details: str | None = None,
    ) -> HumanResponse:
        """Request permission from a human for an action.

        Args:
            action: Description of the action to perform
            level: Permission level required
            details: Additional technical details

        Returns:
            HumanResponse with approval status
        """
        ...
