"""Proof that a control command came from the desktop app.

Any process that runs as the owner can append a line to
``~/.freyja/control/commands.jsonl``: a script the agent wrote, an MCP
server, a package's install hook. Three commands there act for the owner:
``permission_response`` approves a step, ``set_permission_policy`` sets a
session's tier and ``skill_candidate_resolve`` installs a skill. The
gateway took them from anyone.

Now the app makes a new random key each time it starts and writes it to
``~/.freyja/control/desktop-auth.key`` (mode 0600). For those three
commands it adds ``signed``, the command as a JSON string with a time
(``ts``, seconds) and a random ``nonce``, and ``auth``, the HMAC-SHA256 of
that string under the key, in hex. The gateway acts on the signed fields
only when the HMAC matches, the time is within ``MAX_AGE_SEC``, and the
nonce is new. A deny, a lower tier and a discard need no proof: they take
power away.

This stops a process that can write the command file but cannot read the
key. The key file is 0600 and named as a secret, so the agent's shell
asks before it reads it, and the file tools never write the control
folder. A process that already runs as the owner and reads the key can
still sign; no file on the same account can stop that.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import stat
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

KEY_FILE_NAME = "desktop-auth.key"
MAX_AGE_SEC = 120.0
_SEEN_MAX = 4096
_seen_nonces: OrderedDict[str, float] = OrderedDict()


def key_path() -> Path:
    from bridge.gateway.control_channel import control_dir

    return control_dir() / KEY_FILE_NAME


def _read_key() -> bytes | None:
    """The app's key for this launch, or None when there is none or the
    file is not the owner's alone."""
    path = key_path()
    try:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            logger.warning("control: %s is not a private file, so signed commands are refused", path)
            return None
        key = bytes.fromhex(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return key if len(key) >= 32 else None


def verified(cmd: dict[str, Any]) -> dict[str, Any] | None:
    """The signed fields of ``cmd`` when the desktop app signed it, else
    None. Each signed command is taken once."""
    signed, auth = cmd.get("signed"), cmd.get("auth")
    if not isinstance(signed, str) or not isinstance(auth, str):
        return None
    key = _read_key()
    if key is None:
        return None
    expected = hmac.new(key, signed.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, auth.strip().lower()):
        return None
    try:
        payload = json.loads(signed)
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("type") != cmd.get("type"):
        return None
    ts, nonce = payload.get("ts"), payload.get("nonce")
    now = time.time()
    if not isinstance(ts, (int, float)) or abs(now - float(ts)) > MAX_AGE_SEC:
        return None
    if not isinstance(nonce, str) or len(nonce) < 16 or nonce in _seen_nonces:
        return None
    _seen_nonces[nonce] = now
    while len(_seen_nonces) > _SEEN_MAX:
        _seen_nonces.popitem(last=False)
    return payload


def sign(cmd: dict[str, Any], key: bytes, *, ts: float | None = None, nonce: str | None = None) -> dict[str, Any]:
    """``cmd`` signed the way the app signs it (src/main/controlChannel.ts).
    For tests and tools that stand in for the app."""
    payload = {**cmd, "ts": time.time() if ts is None else ts, "nonce": nonce or os.urandom(16).hex()}
    signed = json.dumps(payload)
    return {**cmd, "signed": signed, "auth": hmac.new(key, signed.encode("utf-8"), hashlib.sha256).hexdigest()}
