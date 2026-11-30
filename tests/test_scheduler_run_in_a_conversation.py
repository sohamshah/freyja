"""A scheduled run in a session that holds a conversation gets the time its
first model call needs, and its notice says how it ended.

A job was given 200 s by the agent that made it and ran in an existing
341k-token session. Its first model call sends the whole conversation: it
hung 102 s, was retried, and the run timed out. The app was then told the
job had "completed": the desktop sink said so for every notice, including
the one that said the run had failed.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bridge.scheduler.models import (
    DesktopSinkSpec,
    ExistingSession,
    IntervalSchedule,
    JobRecord,
    NoopSinkSpec,
    RunRecord,
)
from bridge.scheduler.persistence import save_job


class _Service:
    def __init__(self, sessions: dict) -> None:
        self.state = SimpleNamespace(permission_tier="low", sessions=sessions)

    def emit_event(self, **_kw) -> None:
        pass


@pytest.fixture
def session_with_a_conversation(monkeypatch, tmp_path):
    """The operator's session, with a conversation in it. A turn's first
    model call takes ``call_s``."""
    import bridge.freyja_bridge as fb
    import bridge.transcript_persistence as tp
    from engine.session import Session

    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    state = fb._BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = fb._BridgeSession("s1", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                             reasoning_level="auto", coordination_strategy="bus", state=state)
    sess.session = Session.create(system_prompt="t")
    sess.session.add_user_message("earlier work")
    sess.session.add_assistant_message("earlier reply")
    sess.call_s = 0.4

    async def _initialize():
        return None

    class _Runner:
        usage = SimpleNamespace(input=0, output=0, cache_read=0, cache_write=0,
                                effective_context_tokens=lambda: 0)

        async def run(self, session, message, stream=True):
            session.add_user_message(message)
            await asyncio.sleep(sess.call_s)
            session.add_assistant_message("checked")
            return SimpleNamespace(success=True, response="checked", stop_reason="end_turn")

    sess.initialize = _initialize
    sess.runner = _Runner()
    return sess


async def test_a_run_in_a_conversation_gets_the_floor_over_a_shorter_timeout(
    session_with_a_conversation, monkeypatch,
):
    import bridge.scheduler.runtime as rt

    monkeypatch.setattr(rt, "CONVERSATION_RUN_MIN_TIMEOUT_S", 2)
    job = JobRecord(id="sched_check", name="check", schedule=IntervalSchedule(seconds=3600),
                    prompt="check the warehouse", execution=ExistingSession(session_id="s1"),
                    sinks=[NoopSinkSpec()], timeout_seconds=0.1)
    save_job(job)

    run = await rt.fire_job(_Service({"s1": session_with_a_conversation}), job)

    assert run.status == "succeeded", run.error
    assert run.output_text == "checked"


async def test_the_notice_of_a_run_that_timed_out_does_not_say_completed(monkeypatch):
    import bridge.freyja_bridge as fb
    from bridge.scheduler.sinks import RunOutput, SinkContext
    from bridge.scheduler.sinks.desktop import deliver_desktop

    emitted: list[dict] = []
    monkeypatch.setattr(fb, "emit", emitted.append)
    job = JobRecord(id="sched_check", name="check", schedule=IntervalSchedule(seconds=3600),
                    prompt="check the warehouse")
    run = RunRecord(run_id="run_1", job_id=job.id, job_name=job.name, started_at=1.0,
                    status="timed_out")

    await deliver_desktop(
        DesktopSinkSpec(session_id="s1"), job, run,
        RunOutput(text="It did not complete: wall-clock timeout.", attachments=[], run=run, job=job),
        SinkContext(state=SimpleNamespace(sessions={}), outputs_dir=None, log=lambda *_a: None),
    )

    banner = next(e for e in emitted if e.get("subtype") == "scheduler_run_delivered")
    assert banner["message"] == "Scheduled job 'check' timed out"
