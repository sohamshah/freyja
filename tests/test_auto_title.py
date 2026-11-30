"""A session is titled once, from the operator's own words.

The "already tried" flag lived only in the bridge process, so every
restore titled the session again, from the first user message left in
the transcript: after a compaction that was often a sub-agent's memo. One
session was retitled at ten restores ("The File Question", "Ambiguous File
Reference", ...), and each title also renamed its Slack thread.
"""

from __future__ import annotations

import asyncio
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest

from engine.session import Session


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    import bridge.transcript_persistence as tp

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    telemetry = ModuleType("bridge.compaction_telemetry")
    telemetry.append_telemetry = lambda *_a, **_k: None
    monkeypatch.setitem(sys.modules, "bridge.compaction_telemetry", telemetry)


def _bridge_session(tmp_path, sid: str):
    from bridge.freyja_bridge import _BridgeSession, _BridgeState

    state = _BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = _BridgeSession(sid, workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                          reasoning_level="auto", coordination_strategy="bus", state=state)

    async def _initialize():
        sess.session = Session.create(system_prompt="t", session_id=sess.id)
        sess.provider = SimpleNamespace(name="anthropic", model_id="claude-sonnet-5-5",
                                        context_window=200_000)
        sess._bridge_loop = asyncio.get_running_loop()

    sess.initialize = _initialize
    sess._restore_goal_state = lambda: False
    sess._restore_inbox = lambda: None
    titled: list[tuple[str, str]] = []

    async def _run_auto_rename(user_text, assistant_text):
        titled.append((user_text, assistant_text))

    sess._run_auto_rename = _run_auto_rename
    return sess, titled


MEMO = (
    "[sub-agent memo · finder · id sub_1 · done · 2m]\n"
    "Your background `general` sub-agent finished. Which file did you mean?"
)


async def test_a_restored_session_is_not_titled_again(tmp_path):
    import bridge.transcript_persistence as tp

    # Saved before the decision was saved: it holds its first exchange.
    saved = Session.create(system_prompt="t")
    saved.add_user_message("plan the on-call week")
    saved.add_assistant_message("Here is the plan.")
    tp.save_transcript("test-title", {**saved.serialize_transcript(), "metadata": {}})
    sess, titled = _bridge_session(tmp_path, "test-title")
    with patch("bridge.freyja_bridge.emit"):
        assert await sess.try_restore_transcript()
        sess.session.add_user_message(MEMO)
        sess.session.add_assistant_message("Asking which file.")
        sess._maybe_auto_rename_session()
        await asyncio.sleep(0)
        sess._save_transcript()

    assert titled == []
    assert tp.load_transcript("test-title")["metadata"]["auto_titled"] is True


async def test_the_title_comes_from_the_operators_words_not_a_memo(tmp_path):
    from bridge.freyja_bridge import MEMO_WAKE_PROMPT

    sess, titled = _bridge_session(tmp_path, "test-words")
    await sess.initialize()
    sess.session.add_user_message(MEMO_WAKE_PROMPT)
    sess.session.add_user_message(MEMO)
    sess.session.add_assistant_message("Asking which file.")
    sess.session.add_user_message(
        "<system-reminder>The operator sent this follow-up while you were working."
        "</system-reminder>\nverify the warehouse reload"
    )
    sess.session.add_assistant_message("Verified: the reload finished.")

    sess._maybe_auto_rename_session()
    await asyncio.sleep(0)

    assert titled == [("verify the warehouse reload", "Verified: the reload finished.")]
