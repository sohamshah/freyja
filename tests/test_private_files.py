"""~/.freyja is owner-only (security review K8): the folder is 0700, files
that hold keys or session content are written 0600, and start-up fixes
the modes of what is already there without deleting or moving anything."""

from __future__ import annotations

import os
import stat

import bridge.freyja_bridge as fb
import bridge.transcript_persistence as tp
from bridge.private_files import secure_freyja_home


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_start_up_makes_an_existing_home_owner_only_and_keeps_every_file(tmp_path, monkeypatch):
    home = tmp_path / "freyja"
    (home / "sessions").mkdir(parents=True)
    files = {
        home / ".env": "FAKE_API_KEY=not-a-real-key\n",
        home / "sessions" / "s1.json": "{}",
        home / "hook.sh": "#!/bin/sh\n",
    }
    for path, text in files.items():
        path.write_text(text)
        path.chmod(0o644)
    (home / "hook.sh").chmod(0o755)
    home.chmod(0o755)
    outside = tmp_path / "shared.txt"
    outside.write_text("not ours")
    outside.chmod(0o644)
    (home / "link").symlink_to(outside)
    monkeypatch.setenv("FREYJA_HOME", str(home))

    secure_freyja_home(background=False)

    assert _mode(home) == 0o700 and _mode(home / "sessions") == 0o700
    assert _mode(home / ".env") == 0o600 and _mode(home / "sessions" / "s1.json") == 0o600
    assert _mode(home / "hook.sh") == 0o700  # the owner can still run it
    assert _mode(outside) == 0o644  # a symlink is never followed
    for path, text in files.items():
        assert path.read_text() == text


def test_session_files_are_created_owner_only_whatever_the_umask(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(tp, "SESSIONS_DIR", sessions)
    monkeypatch.setattr(fb, "_SESSION_EVENT_DIR", sessions)
    monkeypatch.setattr(fb, "_SESSION_EVENT_FILES", fb._OrderedDict())
    old = os.umask(0o022)
    try:
        tp.save_transcript("s1", {"version": 1, "transcript": {"messages": []}})
        fb._append_session_event_jsonl("s1", {"type": "turn_start", "sessionId": "s1"})
        fb._close_session_event_file("s1")
    finally:
        os.umask(old)

    written = [p for p in sessions.iterdir() if p.is_file()]
    assert len(written) >= 2
    assert all(_mode(p) == 0o600 for p in written)
