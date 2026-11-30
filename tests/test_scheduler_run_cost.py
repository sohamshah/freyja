"""A run's cost is what its own model calls cost, and a run stops at the
call that takes it over its budget.

A run's cost was how much its session's total grew while it ran. A fire
into the operator's session waits until the session is quiet, so a
message the operator sent meanwhile ran in that wait, and its turn was
billed to the run, toward the run's budget and the job's daily one.

The per-run cost cap was checked only when the run ended, so a run over
it had already spent the money.

A run's sub-agents report their calls under their own session ids, so
neither the run's budget nor its job's daily one counted them. A
computer-use child (computer_use, jev_computer_use) reported its calls to
no one: neither budget, nor its pane's cost, which the app adds to its
parent's.

A run's tokens were read when it ended, from the transcript after its
last user entry: the turns before a sub-agent's report woke the session
were left out, and its token cap stopped nothing.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from bridge.inbox import KIND_MEMO, InboxMessage, new_message_id
from bridge.scheduler.models import (
    BudgetSpec,
    ExistingSession,
    IntervalSchedule,
    JobRecord,
    NoopSinkSpec,
)
from bridge.scheduler.persistence import save_job


class _Service:
    def __init__(self, sessions: dict) -> None:
        self.state = SimpleNamespace(permission_tier="low", sessions=sessions)

    def emit_event(self, **_kw) -> None:
        pass


def _text(message) -> str:
    if isinstance(message, str):
        return message
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    return "".join(getattr(b, "text", "") or "" for b in content or [])


@pytest.fixture
def operator_session(monkeypatch, tmp_path):
    """The operator's session. Each turn makes ``calls`` model calls, each
    costing what ``costs`` gives for its prompt, and ``made`` counts them;
    ``during_fire`` runs inside the fire's turn."""
    import bridge.freyja_bridge as fb
    import bridge.transcript_persistence as tp
    import engine.providers as providers
    from engine.session import Session

    monkeypatch.setattr(tp, "SESSIONS_DIR", tmp_path / "sessions")
    # A call's cost in cents is its output tokens.
    monkeypatch.setattr(providers, "compute_cost", lambda _m, **kw: kw["output_tokens"] / 100)
    state = fb._BridgeState(workspace=str(tmp_path), default_model="claude-sonnet-5-5")
    sess = fb._BridgeSession("s1", workspace=str(tmp_path), model_id="claude-sonnet-5-5",
                             reasoning_level="auto", coordination_strategy="bus", state=state)
    sess.session = Session.create(system_prompt="t")
    sess.costs = {}
    sess.calls = 1
    sess.made = 0
    sess.during_fire = None

    async def _initialize():
        return None

    class _Runner:
        usage = SimpleNamespace(input=0, output=0, cache_read=0, cache_write=0,
                                effective_context_tokens=lambda: 0)

        async def run(self, session, message, stream=True):
            sess.inbox.drain_injectable()
            session.add_user_message(message)
            prompt = _text(message)
            if "[Scheduled run" in prompt and sess.during_fire is not None:
                sess.during_fire()
            cents = next(c for key, c in sess.costs.items() if key in prompt)
            for _ in range(sess.calls):
                sess._on_llm_call({"provider": "anthropic", "model": "claude-sonnet-5-5",
                                   "input_tokens": 1000, "output_tokens": cents})
                sess.made += 1
                # Each call's reply is in the transcript with its usage.
                session.add_assistant_message("done", input_tokens=1000, output_tokens=cents)
                await asyncio.sleep(0.05)
            return SimpleNamespace(success=True, response="done", stop_reason="end_turn")

    sess.initialize = _initialize
    sess.runner = _Runner()
    return sess


async def _sub_agent_of(parent_id: str, tmp_path, monkeypatch):
    """A sub-agent of ``parent_id`` and the hook its runner reports each
    model call to."""
    import bridge.tools.sub_agent_tool as sat
    import engine.runner as runner_module
    from bridge.tools.base import ToolRegistry
    from bridge.tools.sub_agent_registry import SubAgentRegistry

    hooks: list = []

    class _ChildRunner(runner_module.AsyncAgentRunner):
        def __init__(self, *a, **kw):
            hooks.append(kw["on_llm_call"])
            super().__init__(*a, **kw)

        async def run(self, *_a, **_k):
            raise RuntimeError("stop here")

    class _Provider:
        name = "anthropic"
        model_id = "claude-sonnet-5-5"
        context_window = 200_000

    async def _emit(_event):
        return None

    registry = SubAgentRegistry()
    spec = sat.SubAgentSpec(
        parent_workspace=str(tmp_path), parent_model="claude-sonnet-5-5",
        build_provider=lambda *a, **k: _Provider(), parent_registry=ToolRegistry(),
        registry=registry, emit_event=_emit, parent_session_id=parent_id,
    )
    record = registry.register(id="sub_r_1", label="researcher", task="find sources",
                               mode="background")
    with monkeypatch.context() as m:
        m.setattr(runner_module, "AsyncAgentRunner", _ChildRunner)
        with pytest.raises(RuntimeError, match="stop here"):
            await sat.SubAgentTool(spec)._run_child(record)
    return record, hooks[0]


def _job(**fields) -> JobRecord:
    job = JobRecord(id="sched_digest", name="digest", schedule=IntervalSchedule(seconds=3600),
                    prompt="write the digest", execution=ExistingSession(session_id="s1"),
                    sinks=[NoopSinkSpec()], **fields)
    save_job(job)
    return job


async def test_a_turn_the_operator_starts_while_the_run_waits_is_not_its_cost(operator_session):
    import bridge.freyja_bridge as fb
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20, "how is the build": 100}
    sess.during_fire = lambda: fb._schedule_or_queue_turn(sess, "how is the build?")

    run = await fire_job(_Service({"s1": sess}), _job())

    # Both turns ran in the run's wait; only the fire's is the run's.
    assert sess.cumulative_cost == pytest.approx(1.20)
    assert run.cost_usd == pytest.approx(0.20)


async def test_the_turn_its_sub_agents_wake_is_its_cost(operator_session):
    import bridge.freyja_bridge as fb
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20, fb.MEMO_WAKE_PROMPT: 30}
    sess.during_fire = lambda: sess.inbox.push(InboxMessage(
        id=new_message_id(), from_session="sub-1", from_label="researcher",
        from_role="agent", content="found three sources", kind=KIND_MEMO,
    ))

    run = await fire_job(_Service({"s1": sess}), _job())

    assert run.cost_usd == pytest.approx(0.50)


async def test_a_turn_start_says_whether_a_message_started_it(operator_session, monkeypatch):
    import bridge.freyja_bridge as fb

    sess = operator_session
    sess.costs = {"hello": 1, fb.MEMO_WAKE_PROMPT: 1, "keep going": 1}
    starts: list[dict] = []
    monkeypatch.setattr(fb, "emit", lambda ev: ev["type"] == "turn_start" and starts.append(ev))

    await sess.run_turn("hello")
    await sess.run_turn(fb.MEMO_WAKE_PROMPT)
    await sess.run_turn("keep going", is_goal_continuation=True)

    assert [ev.get("automatic") for ev in starts] == [False, True, True]


async def test_a_job_stopped_for_failing_runs_again_once_a_run_of_it_works(operator_session):
    from bridge.scheduler.persistence import load_job
    from bridge.scheduler.runtime import fire_job
    from bridge.scheduler.service import SchedulerService

    sess = operator_session
    sess.costs = {"write the digest": 1}
    job = _job()
    job.enabled, job.status, job.next_fire_at = False, "disabled_error", None
    save_job(job)

    # Run by hand, as the Morning Room's "generate today's" does.
    service = SchedulerService(SimpleNamespace(permission_tier="low", sessions={"s1": sess}))
    run = await fire_job(service, job)

    saved = load_job(job.id)
    assert run.status == "succeeded", run.error
    assert (saved.enabled, saved.status) == (True, "active")
    assert saved.next_fire_at is not None


async def test_a_run_stops_at_the_call_that_takes_it_over_its_budget(operator_session):
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 10}
    sess.calls = 5

    run = await fire_job(_Service({"s1": sess}), _job(budget=BudgetSpec(max_cost_usd_per_run=0.25)))

    # $0.10 a call: the third takes it over $0.25, and the turn stops there.
    assert sess.made == 3
    assert run.status == "budget_exceeded"
    assert run.cost_usd == pytest.approx(0.30)
    assert "budget exceeded" in run.error


async def test_the_calls_of_a_sub_agent_its_turn_spawns_are_its_cost(
    operator_session, tmp_path, monkeypatch,
):
    import time

    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20}
    record, on_llm_call = await _sub_agent_of("s1", tmp_path, monkeypatch)

    def _spawn_and_work():
        record.start_time = time.time()
        for _ in range(2):
            on_llm_call({"model": "claude-sonnet-5-5", "input_tokens": 1000, "output_tokens": 30})

    sess.during_fire = _spawn_and_work

    run = await fire_job(_Service({"s1": sess}), _job())

    # Sub-agents report their calls under their own session ids.
    assert run.cost_usd == pytest.approx(0.80)


async def test_a_sub_agent_started_before_the_run_is_not_its_cost(
    operator_session, tmp_path, monkeypatch,
):
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20}
    record, on_llm_call = await _sub_agent_of("s1", tmp_path, monkeypatch)
    record.start_time -= 60
    sess.during_fire = lambda: on_llm_call(
        {"model": "claude-sonnet-5-5", "input_tokens": 1000, "output_tokens": 30},
    )

    run = await fire_job(_Service({"s1": sess}), _job())

    assert run.cost_usd == pytest.approx(0.20)


async def test_a_sub_agent_the_operators_turn_starts_while_the_run_waits_is_not_its_cost(
    operator_session, tmp_path, monkeypatch,
):
    # A run counted the calls of every sub-agent of its session that started
    # after it did: the operator's turn, which ran in the run's wait, handed
    # its work to one, and the run was billed for it.
    import time

    import bridge.freyja_bridge as fb
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20, "how is the build": 100}
    record, on_llm_call = await _sub_agent_of("s1", tmp_path, monkeypatch)
    runner = sess.runner

    class _Spawns:
        usage = runner.usage

        async def run(self, session, message, stream=True):
            if "how is the build" in _text(message):
                record.start_time = time.time()
                on_llm_call({"model": "claude-sonnet-5-5", "input_tokens": 1000, "output_tokens": 30})
            return await runner.run(session, message, stream=stream)

    sess.runner = _Spawns()
    sess.during_fire = lambda: fb._schedule_or_queue_turn(sess, "how is the build?")

    run = await fire_job(_Service({"s1": sess}), _job())

    assert sess.cumulative_cost == pytest.approx(1.20)
    assert run.cost_usd == pytest.approx(0.20)


async def test_a_sub_agents_call_that_takes_the_run_over_its_budget_stops_it(
    operator_session, tmp_path, monkeypatch,
):
    import time

    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 10}
    sess.calls = 5
    record, on_llm_call = await _sub_agent_of("s1", tmp_path, monkeypatch)

    def _spawn_and_work():
        record.start_time = time.time()
        on_llm_call({"model": "claude-sonnet-5-5", "input_tokens": 1000, "output_tokens": 30})

    sess.during_fire = _spawn_and_work

    run = await fire_job(_Service({"s1": sess}), _job(budget=BudgetSpec(max_cost_usd_per_run=0.25)))

    # $0.30 from the sub-agent, then $0.10 from the turn's first call.
    assert sess.made == 1
    assert run.status == "budget_exceeded"
    assert run.cost_usd == pytest.approx(0.40)


async def test_a_run_stops_at_the_call_that_takes_it_over_its_token_budget(operator_session):
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 10}
    sess.calls = 5

    run = await fire_job(_Service({"s1": sess}), _job(budget=BudgetSpec(max_tokens_per_run=2500)))

    # 1,010 tokens a call: the third takes it over 2,500.
    assert sess.made == 3
    assert run.status == "budget_exceeded"
    assert (run.input_tokens, run.output_tokens) == (3000, 30)


async def test_a_runs_tokens_are_those_of_all_its_turns_and_sub_agents(
    operator_session, tmp_path, monkeypatch,
):
    import time

    import bridge.freyja_bridge as fb
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20, fb.MEMO_WAKE_PROMPT: 30}
    record, on_llm_call = await _sub_agent_of("s1", tmp_path, monkeypatch)

    def _spawn_and_report():
        record.start_time = time.time()
        on_llm_call({"model": "claude-sonnet-5-5", "input_tokens": 500, "output_tokens": 5,
                     "cache_read_tokens": 700})
        sess.inbox.push(InboxMessage(
            id=new_message_id(), from_session="sub_r_1", from_label="researcher",
            from_role="agent", content="found three sources", kind=KIND_MEMO,
        ))

    sess.during_fire = _spawn_and_report

    run = await fire_job(_Service({"s1": sess}), _job())

    # The fire's turn, the turn the memo woke, and the sub-agent's call.
    assert (run.input_tokens, run.output_tokens, run.cache_read_tokens) == (2500, 55, 700)


# ─── computer-use sub-agents ──────────────────────────────────────────


class _ComputerProvider:
    name = "anthropic"
    model_id = "claude-sonnet-5-5"
    context_window = 200_000

    def complete(self, _messages, *, system_prompt="", max_tokens=0):
        # A door call of a Jev run, most of its prompt read from the cache.
        return SimpleNamespace(content='{"done": true}', stop_reason="end_turn", usage=SimpleNamespace(
            input_tokens=200, output_tokens=40, cache_read_tokens=800, cache_write_tokens=0,
        ))


def _computer_spec(parent_id: str, tmp_path, events: list):
    import bridge.tools.sub_agent_tool as sat
    from bridge.tools.base import ToolRegistry
    from bridge.tools.sub_agent_registry import SubAgentRegistry

    return sat.SubAgentSpec(
        parent_workspace=str(tmp_path), parent_model="claude-sonnet-5-5",
        build_provider=lambda *a, **k: _ComputerProvider(), parent_registry=ToolRegistry(),
        registry=SubAgentRegistry(), emit_event=events.append, parent_session_id=parent_id,
    )


def _spawns_in_the_fire(sess, spawn):
    """The fire's turn awaits ``spawn()`` before its own calls."""
    runner = sess.runner

    class _Spawns:
        usage = runner.usage

        async def run(self, session, message, stream=True):
            if "[Scheduled run" in _text(message):
                await spawn()
            return await runner.run(session, message, stream=stream)

    sess.runner = _Spawns()


async def test_the_calls_of_a_computer_use_child_its_turn_starts_are_its_cost_and_its_panes(
    operator_session, tmp_path, monkeypatch,
):
    # A computer_use child's runner had no on_llm_call hook: its calls went
    # to neither the parent's listeners nor its pane's cost, which was read
    # from the runner's uncached input and output alone.
    import bridge.tools.computer_use_tool as cut
    import engine.runner as runner_module
    from bridge.scheduler.runtime import fire_job

    sess = operator_session
    sess.costs = {"write the digest": 20}
    events: list[dict] = []
    spec = _computer_spec("s1", tmp_path, events)

    class _ChildRunner(runner_module.AsyncAgentRunner):
        async def run(self, session, prompt, **_k):
            for _ in range(2):
                if self.on_llm_call is not None:
                    self.on_llm_call({"model": "claude-sonnet-5-5", "input_tokens": 1000,
                                      "output_tokens": 30, "cache_read_tokens": 9000})
            return SimpleNamespace(iterations=2)

    monkeypatch.setattr(runner_module, "AsyncAgentRunner", _ChildRunner)
    monkeypatch.setattr(cut, "build_computer_tools", lambda _spec: [])

    async def _spawn():
        record = spec.registry.register(id="comp_c_1", label="computer: look", task="look",
                                        mode="background")
        await cut.ComputerUseTool(sub_spec=spec)._run_child(
            None, record, goal="look", target_app=None, target_display=None, max_steps=3,
        )

    _spawns_in_the_fire(sess, _spawn)

    run = await fire_job(_Service({"s1": sess}), _job())

    assert run.cost_usd == pytest.approx(0.80)
    [usage] = [e for e in events if e.get("type") == "usage" and e["sessionId"] == "comp_c_1"]
    assert usage["cost"] == pytest.approx(0.60)
    assert usage["cacheReadTokens"] == 18000


async def test_the_llm_calls_of_a_jev_run_its_turn_starts_are_its_cost_and_its_panes(
    operator_session, tmp_path, monkeypatch,
):
    # A Jev run's LLM calls were counted only in its footer, and its pane's
    # cost was always 0.
    import sys

    import bridge.tools.jev_computer_use_tool as jcut
    from bridge.scheduler.runtime import fire_job
    from bridge.tools.jev_operator.loop import RunResult

    sess = operator_session
    sess.costs = {"write the digest": 20}
    events: list[dict] = []
    spec = _computer_spec("s1", tmp_path, events)
    monkeypatch.setitem(sys.modules, "freyja_native", SimpleNamespace())
    monkeypatch.setattr(jcut, "TypeSafeProvider", lambda: SimpleNamespace(available=True))

    class _Op:
        def __init__(self, cfg, *, llm=None, **_kw):
            self.llm = llm

        async def run(self):
            for _ in range(2):
                await self.llm._call("judge", "judge the end state", "the screen", max_tokens=100)
            return RunResult(
                status="done", summary="opened it", steps=1, jev_calls=1, jev_ms=[5], llm_calls=2,
                llm_ms=0, llm_tokens=(self.llm.stats.input_tokens, self.llm.stats.output_tokens),
                elapsed_s=1.0, history=[], run_id="r", log_path="/x", pending_action=None,
            )

    monkeypatch.setattr(jcut, "Operator", _Op)
    tool = jcut.JevComputerUseTool(sub_spec=spec, llm_model="claude-sonnet-5-5")

    async def _spawn():
        result = await tool.execute("c", {"goal": "open the report", "wait": True})
        assert not result.is_error, result.content

    _spawns_in_the_fire(sess, _spawn)

    run = await fire_job(_Service({"s1": sess}), _job())

    assert run.cost_usd == pytest.approx(1.00)
    [record] = spec.registry.list_all()
    [usage] = [e for e in events if e.get("type") == "usage" and e["sessionId"] == record.id]
    assert usage["cost"] == pytest.approx(0.80)
    assert (usage["inputTokens"], usage["cacheReadTokens"]) == (400, 1600)
