"""`/freyja schedule` acts only on the caller's own jobs, and only the
owner makes, runs or resumes jobs.

The slash command took any job id from anyone on the allowlist. A member
could run, resume or remove the owner's jobs, read their output, or make a
job whose prompt ran in a session of its own at the owner's tier.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from bridge.gateway.platforms.base import IncomingMessage, MessageSource, Platform
from bridge.gateway.run import GatewayDaemon

OWNER, MEMBER = "U0OWNER", "U0MEMBER"


def _job(job_id: str, user_id: str) -> Any:
    from bridge.scheduler.models import CreatorRef, JobRecord

    return JobRecord(
        id=job_id, name=job_id,
        creator=CreatorRef(surface="slack", session_id="", user_id=user_id, workspace_id="T1"),
    )


class _Service:
    def __init__(self) -> None:
        self.jobs = [_job("sched_owners", OWNER), _job("sched_members", MEMBER)]
        self.done: list[tuple[str, str]] = []

    async def list_jobs(self, _filter: Any = None) -> list[Any]:
        return list(self.jobs)

    async def pause_job(self, job_id: str) -> None:
        self.done.append(("pause", job_id))

    async def remove_job(self, job_id: str) -> None:
        self.done.append(("remove", job_id))

    async def run_job_now(self, job_id: str) -> Any:
        self.done.append(("run", job_id))
        return SimpleNamespace(status="succeeded", run_id="r1", output_text="secret output")

    async def get_runs(self, job_id: str, limit: int = 10) -> list[Any]:
        return []


async def _say(service: _Service, user: str, args: str) -> str:
    daemon = GatewayDaemon.__new__(GatewayDaemon)
    daemon.state = SimpleNamespace(scheduler=service)
    trust = "operator" if user == OWNER else "member"
    return await daemon._handle_scheduler_subcommand(IncomingMessage(
        source=MessageSource(
            platform=Platform.SLACK, workspace_id="T1", chat_type="dm", chat_id="D1",
            user_id=user, sender_trust=trust,
        ),
        text="", slash_command_args=args,
    ))


async def test_a_member_cannot_touch_the_owners_jobs():
    service = _Service()
    for args in ("schedule pause sched_owners", "schedule remove sched_owners", "schedule get sched_owners"):
        assert "No job matched" in await _say(service, MEMBER, args)
    assert service.done == []
    listing = await _say(service, MEMBER, "schedule list")
    assert "sched_members" in listing and "sched_owners" not in listing


async def test_a_member_stops_their_own_job_but_cannot_run_make_or_resume_one():
    service = _Service()
    await _say(service, MEMBER, "schedule pause sched_members")
    assert service.done == [("pause", "sched_members")]
    for args in ("schedule run sched_members", "schedule resume sched_members",
                 "schedule add every day say hi", "remind in 5 minutes say hi",
                 "loop 5m say hi", "daemon uninstall"):
        assert "Only Freyja's owner" in await _say(service, MEMBER, args), args
    assert service.done == [("pause", "sched_members")]


async def test_the_owner_runs_any_job():
    service = _Service()
    await _say(service, OWNER, "schedule run sched_members")
    assert service.done == [("run", "sched_members")]
