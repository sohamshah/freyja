"""Debug captures are off unless asked for (security review K9): the
bridge journaled every event and kept every computer-use screenshot on
disk by default."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_the_event_journal_and_frame_dumps_are_off_unless_turned_on(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("FREYJA_DEBUG_LOG", "FREYJA_FRAME_DUMP")}
    env.update(HOME=str(tmp_path), FREYJA_HOME=str(tmp_path / ".freyja"), PYTHONPATH=str(ROOT))
    probe = (
        "import bridge.freyja_bridge as fb, bridge.tools.computer_tools as ct;"
        "print(fb._DEBUG_LOG_ENABLED, ct._FRAME_DUMP_ENABLED)"
    )

    def flags(**extra: str) -> str:
        out = subprocess.run(
            [sys.executable, "-c", probe], cwd=ROOT, env={**env, **extra},
            capture_output=True, text=True, timeout=120,
        )
        assert out.returncode == 0, out.stderr[-2000:]
        return out.stdout.split()[-2:]

    assert flags() == ["False", "False"]
    assert flags(FREYJA_DEBUG_LOG="1", FREYJA_FRAME_DUMP="1") == ["True", "True"]
