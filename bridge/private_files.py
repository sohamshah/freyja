"""Owner-only files under ~/.freyja (security review K8).

~/.freyja holds the provider keys (.env), Slack and MCP tokens, every
session transcript, events file and export. Files used to be written
with the process umask (0644, folders 0755), so any other account on the
Mac could read them wherever the home folder let it through.

Two rules:

  * The folder is 0700. `secure_freyja_home()` creates it that way and,
    at the start of the bridge, the gateway and the scheduler, removes
    group and other bits from it and from everything inside it. It only
    changes modes: it never deletes, moves or rewrites a file, and it
    never follows a symlink.
  * Writers of keys, tokens and session content create their files 0600
    through `private_open()` and `write_private_text()`, so a file is
    never readable by others, not even for the moment between create and
    chmod.

The process umask is left alone on purpose: the agent's file tools and
shell run in the same processes, and files they create in a user's
project must keep the user's normal modes.

Keychain storage for the keys is a later step; .env stays a 0600 file.
"""

from __future__ import annotations

import logging
import os
import stat
import threading
from pathlib import Path
from typing import IO, Any

logger = logging.getLogger(__name__)

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
_OTHERS = stat.S_IRWXG | stat.S_IRWXO


def freyja_home() -> Path:
    return Path(os.environ.get("FREYJA_HOME") or Path.home() / ".freyja")


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and make sure it is owner-only."""
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    _tighten(path)
    return path


def private_open(path: str | os.PathLike[str], mode: str = "a", encoding: str | None = "utf-8") -> IO[Any]:
    """``open()`` for a file that holds keys, tokens or session content:
    a new file is created 0600, and an existing one is tightened to 0600.
    ``mode`` is one of "a", "w", "ab", "wb"."""
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if "a" in mode else os.O_TRUNC)
    fd = os.open(os.fspath(path), flags, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
    except OSError:
        pass
    if "b" in mode:
        return os.fdopen(fd, mode)
    return os.fdopen(fd, mode, encoding=encoding)


def write_private_text(path: str | os.PathLike[str], text: str, encoding: str = "utf-8") -> None:
    """``Path.write_text`` with mode 0600 from the start."""
    with private_open(path, "w", encoding=encoding) as fh:
        fh.write(text)


def _tighten(path: Path) -> bool:
    """Drop group and other bits from ``path`` (never through a symlink).
    Returns True when the mode changed."""
    try:
        st = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not st.st_mode & _OTHERS:
        return False
    if st.st_uid != os.getuid():
        return False
    try:
        os.chmod(path, stat.S_IMODE(st.st_mode) & ~_OTHERS)
        return True
    except OSError:
        return False


def tighten_tree(root: Path) -> int:
    """Make ``root`` and everything under it owner-only. Changes modes
    only; returns how many entries changed."""
    changed = int(_tighten(root))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames + filenames:
            changed += _tighten(base / name)
    return changed


def secure_freyja_home(*, background: bool = True) -> None:
    """Create ~/.freyja 0700 and tighten what is already in it. The folder
    itself is fixed at once (that alone keeps other accounts out); the
    walk over its contents runs on a background thread so a large
    sessions folder never delays start-up."""
    home = freyja_home()
    try:
        ensure_private_dir(home)
    except OSError as exc:
        logger.warning("could not make %s owner-only: %s", home, exc)
        return

    def _walk() -> None:
        try:
            changed = tighten_tree(home)
            if changed:
                logger.info("made %d entries under %s owner-only", changed, home)
        except Exception:  # noqa: BLE001
            logger.debug("tightening %s failed", home, exc_info=True)

    if background:
        threading.Thread(target=_walk, name="freyja-home-modes", daemon=True).start()
    else:
        _walk()
