"""Paths the agent must not change, and paths that hold secrets.

Protected paths run code later or change what Freyja may do: shell startup
files, LaunchAgents, cron, ~/.ssh, git hooks and git config, and Freyja's own
settings, MCP catalog and control files. A write to one asks the owner at
every tier, yolo included in desktop sessions.

Secret paths hold keys and tokens. A shell command that reads or sends one
rates HIGH.

Text checks run on shell commands and are lower-cased first: macOS file
systems ignore case, so ``~/.ZSHRC`` is ``~/.zshrc``.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

# What may come before a path name in a shell command: start, space, a path
# separator, a quote, or shell punctuation.
_B = r"(?:^|(?<=[\s/'\"=:~;|&(<>{},`$]))"
# What may follow it: anything but more of a file name.
_E = r"(?![\w.-])"

_SHELL_STARTUP = (
    "zshrc|zshenv|zprofile|zlogin|zlogout|bashrc|bash_profile|bash_login|"
    "bash_logout|profile|kshrc|mkshrc|cshrc|tcshrc|login|logout|inputrc"
)

#: (what it is, pattern) for paths a write must never reach unasked.
PROTECTED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern))
    for label, pattern in (
        ("a shell startup file", _B + rf"\.(?:{_SHELL_STARTUP}){_E}"),
        ("a shell startup file", r"/etc/(?:zshrc|zshenv|zprofile|zlogin|profile|bashrc|paths)" + _E),
        ("a shell startup file", r"\.config/fish" + _E),
        ("a LaunchAgent or LaunchDaemon", r"(?<![\w-])(?:launchagents|launchdaemons|startupitems)" + _E),
        ("launchd configuration", r"launchd\.conf" + _E),
        ("cron", r"(?:/etc/crontab|/usr/lib/cron|/var/at/|/etc/periodic|cron\.d)"),
        ("~/.ssh", _B + r"\.ssh" + _E),
        ("~/.ssh", r"authorized_keys"),
        ("a git hook", r"\.git/hooks" + _E),
        ("git configuration", r"\.git/config" + _E),
        ("git configuration", _B + r"\.gitconfig" + _E),
        ("git configuration", r"\.config/git" + _E),
        (
            "Freyja's settings or control files",
            r"\.freyja/(?:\.env|settings[\w.-]*\.json|mcp\.json|gateway\.yaml|control|plugins|agents)" + r"(?![\w-])",
        ),
        ("Freyja's settings or control files", _B + r"\.mcp\.json" + _E),
        ("the Freyja app", r"freyja\.app" + _E),
        ("the Freyja app", r"application support/freyja" + _E),
    )
)

#: (what it is, pattern) for paths that hold keys or tokens.
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (label, re.compile(pattern))
    for label, pattern in (
        ("a .env file", _B + r"\.env(?:\.[\w.-]+)?(?![\w-])"),
        ("~/.ssh", _B + r"\.ssh" + _E),
        ("a private key", r"id_(?:rsa|dsa|ecdsa|ed25519)(?!\.pub)(?![\w-])"),
        ("~/.aws", _B + r"\.aws" + _E),
        ("~/.netrc", _B + r"\.netrc" + _E),
        ("GitHub CLI credentials", r"\.config/gh" + _E),
        ("git credentials", _B + r"\.git-credentials" + _E),
        ("package registry tokens", _B + r"\.(?:npmrc|pypirc)" + _E),
        ("~/.gnupg", _B + r"\.gnupg" + _E),
        ("Docker credentials", r"\.docker/config\.json"),
        ("Kubernetes credentials", r"\.kube/config" + _E),
        ("the Keychain", r"library/keychains"),
        ("Slack tokens", r"slack_tokens\.json"),
        ("the desktop app's control key", r"desktop-auth\.key"),
    )
)

# Config keys that make git run a command. Only shell text is checked for
# them; as a file name they mean nothing.
_COMMAND_ONLY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git configuration", re.compile(r"hookspath|fsmonitor")),
)

# Directory and file names that, both mentioned in one shell command, may
# reach a protected file after a `cd` (`cd ~/.freyja && echo … >> control/x`).
_SPLIT_PAIRS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = (
    (
        "Freyja's settings or control files",
        re.compile(_B + r"(?:\.freyja|\$\{?freyja_home\}?)" + _E),
        re.compile(r"(?<![\w-])(?:control|settings[\w.-]*\.json|\.env|mcp\.json|gateway\.yaml|plugins|agents)(?![\w-])"),
    ),
    (
        "a git hook or git configuration",
        re.compile(_B + r"\.git" + _E),
        re.compile(r"(?<![\w.-])(?:hooks|config)(?![\w-])"),
    ),
)


def protected_in_text(text: str) -> str | None:
    """What protected path ``text`` names, or None."""
    lowered = text.lower()
    for label, pattern in PROTECTED_PATTERNS + _COMMAND_ONLY_PATTERNS:
        if pattern.search(lowered):
            return label
    for label, first, second in _SPLIT_PAIRS:
        if first.search(lowered) and second.search(lowered):
            return label
    return None


def secret_in_text(text: str) -> str | None:
    """What secret path ``text`` names, or None."""
    lowered = text.lower()
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(lowered):
            return label
    return None


# Entries of FREYJA_HOME that change what Freyja may do.
_FREYJA_CONTROL = frozenset({
    ".env", "settings.json", "mcp.json", "gateway.yaml", "control", "plugins", "agents",
})


def control_dir() -> Path:
    """FREYJA_HOME/control, resolved. Lines written there act as the owner."""
    home = Path(os.environ.get("FREYJA_HOME") or "~/.freyja").expanduser()
    return resolve_path(home / "control")


def resolve_path(path: str | os.PathLike[str]) -> Path:
    """``path`` as the file tools open it: ``~`` expanded, relative to the
    current directory, with ``..`` and every symlink resolved."""
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    return Path(os.path.realpath(candidate))


def protected_path_reason(path: str | os.PathLike[str]) -> str | None:
    """What protected file ``path`` is, or None.

    Checks the path as written and as resolved, so neither a symlink to
    ``~/.zshrc`` nor a symlinked ``~/.zshrc`` gets past it.
    """
    written = Path(path).expanduser()
    if not written.is_absolute():
        written = Path.cwd() / written
    resolved = resolve_path(path)
    for candidate in (os.path.normpath(written), str(resolved)):
        lowered = candidate.lower()
        for label, pattern in PROTECTED_PATTERNS:
            if pattern.search(lowered):
                return label
    home = Path(os.path.realpath(
        Path(os.environ.get("FREYJA_HOME") or "~/.freyja").expanduser()
    ))
    for candidate in (Path(os.path.normpath(written)), resolved):
        try:
            first = candidate.relative_to(home).parts[0].lower()
        except (ValueError, IndexError):
            continue
        if first in _FREYJA_CONTROL or (first.startswith("settings") and first.endswith(".json")):
            return "Freyja's settings or control files"
    return None


def is_under(path: Path, roots: tuple[Path, ...]) -> bool:
    """True when resolved ``path`` is one of ``roots`` or inside one."""
    return any(path == root or root in path.parents for root in roots)
