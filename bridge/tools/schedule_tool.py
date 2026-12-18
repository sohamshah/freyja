"""Model-callable ``schedule`` tool.

Single action-oriented surface — create | list | get | pause | resume |
remove | run_now | runs | metrics. Same JobRecord shape regardless of
whether the agent is in a desktop session or a Slack session: the
gateway_source field on the bridge session tells us the creator
context.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable

from bridge.scheduler.models import (
    CLEARABLE_FIELDS,
    BudgetSpec,
    CronSchedule,
    IntervalSchedule,
    JobFilter,
    JobPatch,
    JobRecord,
    MemorySpec,
    OnceSchedule,
    SelfPacedSchedule,
)
from bridge.scheduler.scheduling import cadence_label
from bridge.scheduler.service import (
    SchedulerService,
    build_creator_ref,
    build_execution,
    build_schedule,
    build_sinks,
)
from engine.permissions import (
    PermissionLevel,
    PermissionRequest,
    approval_arguments,
)
from engine.tools import ToolDefinition, ToolTier
from engine.types import ToolResult

logger = logging.getLogger("freyja.tools.schedule")


class ScheduleTool:
    """Single typed tool covering the entire scheduler API.

    The tool reads the creating session's ``gateway_source`` and a
    ``current_session_id`` (passed by the registry on construction) to
    figure out the creator context. That keeps the model's call simple
    — no need to spell out workspace_id, channel_id, etc.
    """

    # A job runs later with no one watching, and a durable one installs a
    # LaunchAgent, so creating, changing, resuming and running one asks.
    requires_permission = True

    def __init__(
        self,
        *,
        service: SchedulerService,
        current_session_id: str,
        gateway_source_getter: Any | None = None,
        current_user_id: str | None = None,
        tool_filter_getter: Any | None = None,
        tier_getter: Callable[[], str] | None = None,
    ) -> None:
        self._service = service
        self._session_id = current_session_id
        self._gw_source_getter = gateway_source_getter
        self._user_id = current_user_id
        # The creating session's tool filter, recorded on each job it makes.
        self._tool_filter_getter = tool_filter_getter
        # The creating session's permission tier. A job it makes or changes
        # never runs above it.
        self._tier_getter = tier_getter

    def _session_tier(self) -> str:
        tier = ""
        if self._tier_getter is not None:
            try:
                tier = str(self._tier_getter() or "")
            except Exception:  # noqa: BLE001
                tier = ""
        tier = tier.strip().lower()
        return tier if tier in _TIER_RANK else "low"

    async def permission_prompt(self, arguments: dict[str, Any]) -> PermissionRequest | None:
        action = str(arguments.get("action") or "").strip().lower()
        if action not in _ASKING_ACTIONS:
            return None
        shown = {k: v for k, v in arguments.items() if k != "action"}
        level = PermissionLevel.HIGH
        why = "A scheduled job runs later, unattended, at this session's tier."
        if action == "append_notes":
            level = PermissionLevel.MEDIUM
            why = "Job notes are read back to the job on every later run."
        if _sends_output_out(arguments.get("sinks")) or arguments.get("allow_creates_schedules"):
            level = PermissionLevel.DANGEROUS
            why += " It also sends output to a URL or file, or may create more jobs."
        return PermissionRequest(
            prompt=f"schedule {action} {approval_arguments(shown)}",
            level=level,
            details=f"{why} Its tier: {self._session_tier()}.",
        )

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="schedule",
            summary=(
                "Create, inspect, and manage scheduled jobs that fire "
                "agent turns at specified times. One tool, many actions."
            ),
            description=_DESCRIPTION,
            parameters=_PARAMETERS,
            tier=ToolTier.WARM,
        )

    async def execute(
        self,
        call_id: str,
        arguments: dict[str, Any],
    ) -> ToolResult:
        action = (arguments.get("action") or "").strip().lower()
        try:
            if action == "create":
                payload = await self._action_create(arguments)
            elif action == "list":
                payload = await self._action_list(arguments)
            elif action == "get":
                payload = await self._action_get(arguments)
            elif action == "update":
                payload = await self._action_update(arguments)
            elif action == "pause":
                payload = await self._action_simple("pause", arguments)
            elif action == "resume":
                payload = await self._action_simple("resume", arguments)
            elif action == "remove":
                payload = await self._action_simple("remove", arguments)
            elif action in ("run_now", "run"):
                payload = await self._action_run_now(arguments)
            elif action == "runs":
                payload = await self._action_runs(arguments)
            elif action in ("get_run", "run_detail"):
                payload = await self._action_get_run(arguments)
            elif action == "metrics":
                payload = await self._action_metrics()
            elif action == "view_notes":
                payload = await self._action_view_notes(arguments)
            elif action == "view_deltas":
                payload = await self._action_view_deltas(arguments)
            elif action == "append_notes":
                payload = await self._action_append_notes(arguments)
            else:
                return _err(call_id, f"unknown action: {action!r}")
        except KeyError as exc:
            return _err(call_id, f"job not found: {exc}")
        except ValueError as exc:
            return _err(call_id, str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.exception("schedule tool action failed")
            return _err(call_id, f"action failed: {exc}")

        return ToolResult(
            call_id=call_id,
            content=_format_payload(payload),
            is_error=False,
        )

    # ─── Actions ─────────────────────────────────────────────────────

    async def _action_create(self, args: dict[str, Any]) -> dict[str, Any]:
        creator = self._creator_ref()
        prompt = (args.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("'prompt' is required")
        name = (args.get("name") or "").strip() or _autoname(prompt)
        timezone = args.get("timezone") or "UTC"

        schedule = build_schedule(
            args.get("when"),
            args.get("schedule"),
            timezone=timezone,
        )
        execution = build_execution(args.get("execution"), creator=creator)
        sinks = build_sinks(args.get("sinks"), creator=creator, state=self._service.state)

        budget = None
        if isinstance(args.get("budget"), dict):
            budget = BudgetSpec.from_dict(args["budget"])

        memory = MemorySpec()
        if isinstance(args.get("memory"), dict):
            memory = MemorySpec.from_dict(args["memory"])

        artifact = args.get("artifact")
        if artifact is not None:
            artifact = str(artifact).strip() or None

        spec = JobRecord(
            id="",
            name=name,
            description=args.get("description", ""),
            creator=creator,
            schedule=schedule,
            enabled=bool(args.get("enabled", True)),
            max_fires=args.get("max_fires"),
            prompt=prompt,
            execution=execution,
            # The creating session's tier, never the process-wide one and
            # never one the model names.
            permission_snapshot=self._session_tier(),
            tool_filter=(
                self._tool_filter_getter() if self._tool_filter_getter is not None else None
            ),
            model_id=args.get("model_id"),
            coordination_strategy=args.get("coordination_strategy"),
            skills_to_load=list(args.get("skills_to_load") or []),
            budget=budget,
            artifact=artifact,
            memory=memory,
            sinks=sinks,
            misfire_policy=args.get("misfire_policy") or None,
            overlap_policy=args.get("overlap_policy", "queue"),
            timeout_seconds=args.get("timeout_seconds"),
            allow_creates_schedules=bool(args.get("allow_creates_schedules", False)),
            tags=list(args.get("tags") or []),
        )
        job = await self._service.create_job(spec)
        result: dict[str, Any] = {
            "action": "created",
            "job": _job_summary(job),
        }
        note = _short_timeout_note(job)
        if note:
            result["note"] = note
        return result

    async def _action_list(self, args: dict[str, Any]) -> dict[str, Any]:
        filt = JobFilter(
            user_id=args.get("user_id"),
            surface=args.get("surface"),
            status=args.get("status"),
            tag=args.get("tag"),
            enabled=args.get("enabled"),
        )
        jobs = await self._service.list_jobs(filt)
        return {
            "action": "list",
            "count": len(jobs),
            "jobs": [_job_summary(j) for j in jobs],
        }

    async def _action_get(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _require_job_id(args)
        job = await self._service.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        return {"action": "get", "job": _job_summary(job)}

    async def _action_update(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _require_job_id(args)
        job = await self._check_tool_filter(job_id)
        if args.get("permission_snapshot") is not None:
            if job is None:
                job = await self._service.get_job(job_id)
                if job is None:
                    raise KeyError(job_id)
            tier = str(args["permission_snapshot"]).strip().lower()
            current = str(job.permission_snapshot or "").strip().lower()
            ceiling = min(
                _TIER_RANK.get(current, _TIER_RANK["low"]),
                _TIER_RANK[self._session_tier()],
            )
            if _TIER_RANK.get(tier, len(_TIER_RANK)) > ceiling:
                raise ValueError(
                    "a job's permission tier can be lowered but not raised: not above "
                    f"its own {job.permission_snapshot!r} or this session's "
                    f"{self._session_tier()!r}"
                )
        patch = JobPatch()
        for k in (
            "name", "description", "enabled", "max_fires", "prompt",
            "permission_snapshot", "model_id", "coordination_strategy",
            "skills_to_load", "misfire_policy", "overlap_policy",
            "timeout_seconds", "tags",
        ):
            if k in args:
                setattr(patch, k, args[k])
        for k in CLEARABLE_FIELDS:
            if k in args and args[k] is None:
                setattr(patch, f"clear_{k}", True)
        if "when" in args or "schedule" in args:
            patch.schedule = build_schedule(
                args.get("when"), args.get("schedule"),
                timezone=args.get("timezone", "UTC"),
            )
        if "execution" in args:
            patch.execution = build_execution(args["execution"], creator=self._creator_ref())
        if "sinks" in args:
            patch.sinks = build_sinks(
                args["sinks"], creator=self._creator_ref(),
                state=self._service.state,
            )
        if isinstance(args.get("budget"), dict):
            patch.budget = BudgetSpec.from_dict(args["budget"])
        if "artifact" in args:
            val = args.get("artifact")
            patch.artifact = str(val).strip() if val is not None else None
        if isinstance(args.get("memory"), dict):
            patch.memory = MemorySpec.from_dict(args["memory"])
        job = await self._service.update_job(job_id, patch)
        return {"action": "updated", "job": _job_summary(job)}

    async def _action_simple(self, what: str, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _require_job_id(args)
        await self._check_tool_filter(job_id)
        if what == "pause":
            await self._service.pause_job(job_id)
        elif what == "resume":
            await self._service.resume_job(job_id)
        elif what == "remove":
            await self._service.remove_job(job_id)
        return {"action": what, "job_id": job_id}

    async def _action_run_now(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _require_job_id(args)
        await self._check_tool_filter(job_id)
        run = await self._service.run_job_now(job_id)
        payload = {
            "action": "run_now",
            "job_id": job_id,
            "run_id": run.run_id,
            "status": run.status,
            "preview": (run.output_text or "")[:300],
        }
        if run.status == "claimed":
            # Handed to the gateway or the app, which runs the job's session.
            payload["note"] = (
                "The job's session runs in another Freyja process (the Slack "
                "gateway or the app), so the run was handed to it and runs "
                "there. Use action='get_run' with this run_id for its outcome."
            )
        elif run.status == "queued":
            # The run's error said so before the run went on to its end.
            payload["note"] = (
                "The job runs in this session, so its prompt runs once this "
                "turn ends. Use action='get_run' with this run_id for its "
                "outcome."
            )
        return payload

    async def _action_runs(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = _require_job_id(args)
        limit = int(args.get("limit", 20))
        runs = await self._service.get_runs(job_id, limit=limit)
        return {
            "action": "runs",
            "job_id": job_id,
            "count": len(runs),
            "runs": [_run_summary(r) for r in runs],
            "hint": (
                "Use action='get_run' with job_id + run_id for full "
                "output_text and delivery details."
            ),
        }

    async def _action_get_run(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the FULL run record for one run — full output_text,
        all delivery reports, tokens, cost. Use this when the user
        wants to see what a scheduled job actually produced."""
        from bridge.scheduler.persistence import load_run, outputs_dir

        job_id = _require_job_id(args)
        run_id = (args.get("run_id") or "").strip()
        if not run_id:
            raise ValueError("'run_id' is required")
        run = load_run(job_id, run_id)
        if run is None:
            raise KeyError(f"run {run_id} not found for job {job_id}")
        output_dir = outputs_dir(job_id, run_id)
        return {
            "action": "get_run",
            "run": _run_full(run),
            "output_dir": str(output_dir),
        }

    async def _action_view_notes(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return the full contents of the job's working notes file. Use
        this when the user asks "what has the agent learned over time?"
        or when you want to inspect/edit the memory yourself."""
        from bridge.scheduler.memory import notes_path_for, read_notes

        job_id = _require_job_id(args)
        job = await self._service.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        notes = read_notes(job)
        return {
            "action": "view_notes",
            "job_id": job_id,
            "notes_path": str(notes_path_for(job)),
            "notes": notes,
            "size_chars": len(notes),
            "memory_enabled": bool(getattr(job.memory, "enabled", True)),
        }

    async def _action_view_deltas(self, args: dict[str, Any]) -> dict[str, Any]:
        """Return recent per-run notes deltas (most-recent first). The
        delta for a run is what the agent appended to notes.md DURING
        that run — i.e. its learnings from that specific fire."""
        from bridge.scheduler.memory import read_recent_deltas

        job_id = _require_job_id(args)
        job = await self._service.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        limit = max(1, int(args.get("limit", 10)))
        deltas = read_recent_deltas(job, limit=limit)
        return {
            "action": "view_deltas",
            "job_id": job_id,
            "count": len(deltas),
            "deltas": deltas,
        }

    async def _action_append_notes(self, args: dict[str, Any]) -> dict[str, Any]:
        """Programmatically append text to the job's notes file. Useful
        for seeding initial context ("here are the style rules", "use
        endpoint X not Y") that the very first fire should already see.
        """
        from bridge.scheduler.memory import append_notes, notes_path_for

        job_id = _require_job_id(args)
        text = (args.get("text") or "").strip()
        if not text:
            raise ValueError("'text' is required and must be non-empty")
        await self._check_tool_filter(job_id)
        job = await self._service.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        path = append_notes(job, text)
        return {
            "action": "append_notes",
            "job_id": job_id,
            "notes_path": str(path),
            "appended_chars": len(text),
        }

    async def _action_metrics(self) -> dict[str, Any]:
        m = await self._service.metrics()
        return {
            "action": "metrics",
            "metrics": {
                "total_jobs": m.total_jobs,
                "enabled_jobs": m.enabled_jobs,
                "paused_jobs": m.paused_jobs,
                "disabled_jobs": m.disabled_jobs,
                "runs_24h": m.runs_24h,
                "succeeded_24h": m.succeeded_24h,
                "failed_24h": m.failed_24h,
                "avg_run_duration_seconds": m.avg_run_duration_seconds,
                "total_cost_usd_24h": m.total_cost_usd_24h,
                "next_fire_at": m.next_fire_at,
                "next_fire_job_id": m.next_fire_job_id,
                "next_fire_job_name": m.next_fire_job_name,
            },
        }

    # ─── Helpers ─────────────────────────────────────────────────────

    async def _check_tool_filter(self, job_id: str) -> JobRecord | None:
        """Under a gateway tool filter, refuse to change or run a job made
        without it, and return the job; None when no filter limits this
        session. A job made without the filter, such as a desktop one, runs
        with every tool, so a new prompt or notes, or a run, would reach
        past the filter."""
        tool_filter = (
            self._tool_filter_getter() if self._tool_filter_getter is not None else None
        )
        if tool_filter is None:
            return None
        job = await self._service.get_job(job_id)
        if job is None:
            raise KeyError(job_id)
        from bridge.scheduler.runtime import tool_filter_of

        if tool_filter_of(job) != tool_filter:
            raise ValueError(
                f"with the {tool_filter.title()} tool filter on, schedule changes "
                f"and runs only jobs made under it, and job {job_id} was not"
            )
        return job

    def _creator_ref(self):
        src = None
        if self._gw_source_getter is not None:
            try:
                src = self._gw_source_getter()
            except Exception:  # noqa: BLE001
                src = None
        if src is not None:
            # Gateway source has .platform.value, .workspace_id, .chat_id, etc.
            plat = getattr(src, "platform", None)
            plat_name = getattr(plat, "value", None) or str(plat or "desktop")
            return build_creator_ref(
                surface=plat_name,
                session_id=self._session_id,
                user_id=getattr(src, "user_id", None) or self._user_id,
                workspace_id=getattr(src, "workspace_id", None),
                chat_id=getattr(src, "chat_id", None),
                thread_id=getattr(src, "thread_id", None),
                user_name=getattr(src, "user_name", None),
            )
        return build_creator_ref(
            surface="desktop",
            session_id=self._session_id,
            user_id=self._user_id,
        )


# ─── Output formatting ─────────────────────────────────────────────────


def _job_summary(j: JobRecord) -> dict[str, Any]:
    summary = {
        "id": j.id,
        "name": j.name,
        "description": j.description,
        "enabled": j.enabled,
        "status": j.status,
        "schedule": j.schedule.to_dict(),
        "cadence": cadence_label(j.schedule),
        "next_fire_at": j.next_fire_at,
        "last_fire_at": j.last_fire_at,
        "fire_count": j.fire_count,
        "max_fires": j.max_fires,
        "prompt_preview": j.prompt[:200],
        "execution": j.execution.to_dict(),
        "artifact": j.artifact,
        "memory": j.memory.to_dict(),
        "sinks": [s.to_dict() for s in j.sinks],
        "tags": list(j.tags),
        "creator_surface": j.creator.surface,
    }
    stopped = _stopped_note(j)
    if stopped:
        summary["stopped"] = stopped
    return summary


def _stopped_note(j: JobRecord) -> str | None:
    """Why a job that is not paused stopped, and what runs it again. Its
    raw status said neither: resume alone does not run a one-shot whose
    time has passed, nor a job whose max_fires are used up."""
    if j.status == "disabled_budget_exhausted":
        return (
            "over budget: a run, or the day's runs, went over the job's "
            "budget, whose on_exceeded is abort_job. To run it again, raise "
            "or remove the budget with action='update', then action='resume'."
        )
    if j.status == "disabled_error":
        return (
            "failing: its runs kept failing, so the scheduler stopped it. "
            "action='runs' shows their errors. Fix the cause, then "
            "action='resume'."
        )
    if j.status != "disabled_max_fires":
        return None
    if j.max_fires is not None and j.fire_count >= j.max_fires:
        return (
            f"done: it ran all {j.max_fires} of its max_fires. To run it "
            "again, raise max_fires, or clear it with null, with "
            "action='update', then action='resume'."
        )
    if isinstance(j.schedule, SelfPacedSchedule):
        return (
            "done: its loop ended itself (scheduler_complete_loop). "
            "action='resume' starts the loop again."
        )
    return (
        "done: its schedule has no more times. To run it again, give it a "
        "new time with action='update', then action='resume'."
    )


def _run_summary(r) -> dict[str, Any]:
    return {
        "run_id": r.run_id,
        "job_id": r.job_id,
        "job_name": r.job_name,
        "status": r.status,
        "started_at": r.started_at,
        "finished_at": r.finished_at,
        "duration_seconds": r.duration_seconds,
        "fire_number": r.fire_number,
        "iteration": r.iteration,
        "preview": (r.output_text or "")[:500],
        "output_size_chars": len(r.output_text or ""),
        "delivery_reports": [dr.to_dict() for dr in r.delivery_reports],
        "error": r.error,
    }


def _run_full(r) -> dict[str, Any]:
    """Full run payload — used by get_run. Includes the entire
    output_text so the agent can echo / quote / summarize it."""
    return {
        "run_id": r.run_id,
        "job_id": r.job_id,
        "job_name": r.job_name,
        "status": r.status,
        "started_at": r.started_at,
        "finished_at": r.finished_at,
        "duration_seconds": r.duration_seconds,
        "fire_number": r.fire_number,
        "iteration": r.iteration,
        "iterations": r.iterations,
        "execution_session_id": r.execution_session_id,
        "output_text": r.output_text,
        "output_attachments": r.output_attachments,
        "input_tokens": r.input_tokens,
        "output_tokens": r.output_tokens,
        "cache_read_tokens": r.cache_read_tokens,
        "cost_usd": r.cost_usd,
        "delivery_reports": [dr.to_dict() for dr in r.delivery_reports],
        "error": r.error,
        "prompt": r.prompt,
    }


def _format_payload(p: dict[str, Any]) -> str:
    import json
    return json.dumps(p, indent=2, default=str)


# Permission tiers from least to most allowed (_parse_auto_approve in
# freyja_bridge.py).
_TIER_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "yolo": 4}

# Actions that make a job, change what it does, or run it.
_ASKING_ACTIONS = frozenset({"create", "update", "resume", "run_now", "run", "append_notes"})


def _sends_output_out(sinks: Any) -> bool:
    """True when ``sinks`` sends a job's output to a URL or a file."""
    items = sinks if isinstance(sinks, list) else [sinks] if sinks else []
    for item in items:
        if isinstance(item, str):
            text = item.strip().lower()
            if text.startswith(("http:", "https:", "laptop:", "file:", "/", "~")):
                return True
        elif isinstance(item, dict):
            if str(item.get("kind") or "").lower() in ("webhook", "filesystem", "file"):
                return True
    return False


def _err(call_id: str, msg: str) -> ToolResult:
    return ToolResult(call_id=call_id, content=f"Error: {msg}", is_error=True)


def _require_job_id(args: dict[str, Any]) -> str:
    job_id = (args.get("job_id") or "").strip()
    if not job_id:
        raise ValueError("'job_id' is required")
    return job_id


def _autoname(prompt: str) -> str:
    # First 8 words of the prompt, capped at 60 chars.
    words = prompt.split()[:8]
    name = " ".join(words)
    return (name[:60] + "…") if len(name) > 60 else name or "scheduled job"


# ─── Tool description + JSON schema ────────────────────────────────────


_DESCRIPTION = """Schedule agent work to run at a future time or on a recurring cadence.

Actions:
  · create   — register a new scheduled job. Returns the created
               JobRecord with a normalized schedule + next_fire_at.
  · list     — show all scheduled jobs (newest-first by next fire).
               Optional filters: tag, status, enabled.
  · get      — fetch a single job by id.
  · update   — modify fields on an existing job (schedule, prompt,
               sinks, etc.). Returns the updated record.
  · pause    — disable firing without deleting.
  · resume   — re-enable a paused job.
  · remove   — delete a job. Run history under the job id is
               retained for the dashboard.
  · run_now  — fire a job once immediately, regardless of schedule.
               Does NOT reset the recurring cadence.
  · runs     — list recent runs of a single job (preview only).
  · get_run  — full run record for one run_id: complete output_text,
               delivery reports, tokens, cost. Use this to retrieve
               or echo what a scheduled job actually produced.
  · view_notes   — full working-notes file for a job. The agent
                   maintains this across fires; it's where
                   process/style/API learnings accumulate.
  · view_deltas  — per-run notes deltas (what the agent appended
                   during each fire), newest-first.
  · append_notes — seed/append text to the notes file directly. Useful
                   for setting initial context before the first fire
                   ("here's the voice", "avoid endpoint X").
  · metrics  — system-wide scheduler health.

Artifact + memory:

  `artifact` is a free-form reference (path, URL, github link, etc.)
  to whatever this job's runs revolve around. Injected at fire start;
  agent reads and updates it with its existing tools.

  `memory` is a working-notes file the agent maintains across fires.
  Defaults: enabled, unbounded, last 3 run-deltas auto-injected. The
  agent appends to it with edit_file/write_file/bash like any other
  file. Override notes_path to route to a project folder under version
  control if the user wants memory committed alongside their work.

Specifying when:
  Pass either:
    · `when` — natural language: "every weekday at 9am", "in 30 minutes",
               "tomorrow at 5pm", "every 5 minutes", "every monday at noon",
               "self-paced between 60s and 30m".
    · `schedule` — typed dict:
        {"kind":"interval","seconds":300}
        {"kind":"cron","expression":"0 9 * * 1-5","timezone":"America/Los_Angeles"}
        {"kind":"once","at_iso":"2026-06-15T14:00:00-07:00"}
        {"kind":"self_paced","min_delay_seconds":60,"max_delay_seconds":1800,
         "until_condition":"the deploy is green"}

Execution context (where the agent runs):
  · "new_session"             — fresh ephemeral session per fire (default)
  · "persistent_job_session"  — agent has memory across fires (e.g. a
                                 morning briefing that remembers
                                 yesterday's takeaways)
  · "existing_session" / "here" — fire into the current session
  · or a typed dict: {"kind":"persistent_job_session"}

Sinks (where the output goes):
  Omit to deliver wherever the job was created — the right default
  for most jobs. To override, pass an array of items. Each item is
  one of these strings:

    "here", "slack", "desktop", "session", "noop",
    "laptop:<path>"  (tokens: {date} {time} {run_id} {job_name}),
    "https://<url>"

  Or a typed dict — use only when a shortcut won't do (e.g. a
  specific Slack channel that isn't the creator's):
    {"kind":"slack",      "workspace_id":"T...", "chat_id":"C...",
                          "thread_ts": null}
    {"kind":"filesystem", "path_template":"/tmp/{date}.md",
                          "format":"markdown"|"json"|"text",
                          "append":false}
    {"kind":"webhook",    "url":"https://...", "method":"POST"}

  Must be a real JSON array — not a JSON-encoded string.

Missed runs (`misfire_policy`):
  A run is missed when its time passes while no Freyja scheduler runs:
  the Mac was off or asleep, or Freyja was restarting. Omit the field
  for the default: "fire_once" for a one-time job, "skip" for a
  recurring one.
    · "skip"      — do not catch up; the job waits for its next time
                    (if the Mac only slept, one late run may still
                    happen). For frequent checks whose late result is
                    worthless.
    · "fire_once" — run once, as soon as possible, however many times
                    were missed. For reminders, and for digests where
                    only the latest result matters.
    · "fire_all"  — run once per missed time: the latest 10 from the
                    last 7 days. Only when each run matters on its own,
                    such as one report per day.
  A run that starts 5 minutes or more late is told its due time, and
  opens its reply by saying it is late.

Self-paced loops:
  When the schedule is `self_paced`, two extra tools are auto-registered
  during each fire: `scheduler_continue_loop(delay_seconds, reason)` and
  `scheduler_complete_loop(reason)`. The agent must call exactly one
  before finishing the turn. If neither is called, the runtime defaults
  to the max delay.
"""


_PARAMETERS = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "create", "list", "get", "update",
                "pause", "resume", "remove",
                "run_now", "run", "runs", "get_run", "run_detail",
                "view_notes", "view_deltas", "append_notes",
                "metrics",
            ],
            "description": "Which scheduler operation to perform.",
        },
        "job_id": {
            "type": "string",
            "description": "Job id. Required for get/update/pause/resume/remove/run_now/runs/get_run.",
        },
        "run_id": {
            "type": "string",
            "description": "Specific run id. Required for get_run.",
        },
        "artifact": {
            "type": "string",
            "description": (
                "Optional canonical reference this job's runs revolve "
                "around — a local path, github URL, github file/issue "
                "URL, gdoc URL, anything stable. Injected into the "
                "fire-time prompt so the agent always knows where the "
                "canonical output lives. Agent uses its existing tools "
                "(file I/O, gh CLI, web_fetch, bash) to read/update it. "
                "Empty/omit for jobs that don't bind to one thing; with "
                "action='update', null removes it."
            ),
        },
        "memory": {
            "type": "object",
            "description": (
                "Optional memory config. Defaults: enabled=true, no "
                "size caps, last 3 run-deltas injected. Override fields:"
                " enabled (bool), notes_path (str — route notes to a "
                "specific file), max_notes_chars (int — cap how much "
                "gets injected; tail kept), include_last_n_deltas (int)."
            ),
        },
        "text": {
            "type": "string",
            "description": "Text to append (append_notes action).",
        },
        "name": {
            "type": "string",
            "description": "Human-readable label. Auto-derived from the prompt if omitted.",
        },
        "description": {"type": "string"},
        "prompt": {
            "type": "string",
            "description": (
                "The prompt the agent runs at fire time. Should be "
                "self-contained: scheduled runs have no human in the "
                "loop, so the agent must be able to act without "
                "clarifying questions."
            ),
        },
        "when": {
            "type": "string",
            "description": "Natural-language schedule (see description).",
        },
        "schedule": {
            "type": "object",
            "description": "Typed schedule spec. Either `when` or `schedule` is required for create.",
        },
        "timezone": {
            "type": "string",
            "description": "IANA timezone for schedule resolution. Defaults to UTC.",
        },
        "execution": {
            "description": (
                "Where the agent runs. String keyword "
                "(new/persistent/here) or typed object."
            ),
        },
        "sinks": {
            "type": "array",
            "items": {},
            "description": (
                "Delivery destinations. Omit to deliver wherever the "
                "job was created. Each item is a shortcut string "
                "(\"here\", \"slack\", \"desktop\", \"session\", \"noop\", "
                "\"laptop:<path>\", \"https://<url>\") or a typed sink "
                "dict. Must be a real array — not a JSON-encoded string."
            ),
        },
        "model_id": {
            "type": "string",
            "description": (
                "Model for the job's runs; omit for the default. With "
                "action='update', null removes it."
            ),
        },
        "coordination_strategy": {"type": "string"},
        "skills_to_load": {
            "type": "array",
            "items": {"type": "string"},
        },
        "budget": {
            "type": "object",
            "description": (
                "Optional caps: max_tokens_per_run, max_cost_usd_per_run, "
                "max_cost_usd_per_day (no scheduled run starts once the "
                "job's runs today, local time, cost this much), "
                "wall_clock_timeout_seconds, on_exceeded: 'abort_run' "
                "(default; the run is aborted, or skipped for the daily "
                "cap, and the job goes on) | 'abort_job' (the job stops "
                "until resumed). With action='update', null removes the "
                "budget."
            ),
        },
        "max_fires": {
            "type": "integer",
            "description": (
                "Stop the job after this many fires. Omit for no cap; "
                "with action='update', null removes the cap."
            ),
        },
        "misfire_policy": {
            "type": "string",
            "enum": ["skip", "fire_once", "fire_all"],
            "description": (
                "What happens to runs missed while no Freyja scheduler "
                "ran (Mac off or asleep, Freyja restarting). Omit for the "
                "default: fire_once for a one-time job, skip for a "
                "recurring one. skip: no catch-up; wait for the next "
                "time. Use for frequent checks. fire_once: one run as "
                "soon as possible. Use for reminders and digests. "
                "fire_all: one run per missed time, the latest 10 from "
                "the last 7 days. Use only when each run matters on its "
                "own, such as one report per day. With action='update', "
                "null goes back to the default."
            ),
        },
        "overlap_policy": {
            "type": "string",
            "enum": ["queue", "skip_if_running", "cancel_running"],
            "description": (
                "What happens when the job comes due while its last run "
                "is still going. queue (default): run once that run ends. "
                "skip_if_running: drop this time; the job waits for its "
                "next one. Use for frequent checks. cancel_running: stop "
                "the last run and start a new one. Use when only the "
                "newest run's result matters."
            ),
        },
        "timeout_seconds": {
            "type": "integer",
            "description": (
                "Stop a run after this many seconds. With "
                "action='update', null removes it. A run in a session "
                "that already holds a conversation (existing_session, or "
                "a job's own session after its first run) gets at least "
                "600 s, plus 2 s per 1k tokens of that conversation: its "
                "first model call re-sends all of it, and can take "
                "minutes. Give such a job the time its work needs on top."
            ),
        },
        "tags": {"type": "array", "items": {"type": "string"}},
        "limit": {"type": "integer"},
        "user_id": {"type": "string"},
        "surface": {"type": "string"},
        "status": {"type": "string"},
        "tag": {"type": "string"},
        "enabled": {"type": "boolean"},
        "allow_creates_schedules": {"type": "boolean"},
    },
    "required": ["action"],
}


def _short_timeout_note(job: Any) -> str | None:
    """What to tell the agent that gave a job running in an existing session
    a timeout below the floor its runs get (runtime.run_timeout)."""
    from bridge.scheduler.models import ExistingSession
    from bridge.scheduler.runtime import CONVERSATION_RUN_MIN_TIMEOUT_S

    timeout = getattr(job, "timeout_seconds", None)
    if (
        not timeout
        or timeout >= CONVERSATION_RUN_MIN_TIMEOUT_S
        or not isinstance(getattr(job, "execution", None), ExistingSession)
    ):
        return None
    return (
        f"timeout_seconds={timeout} is below the {CONVERSATION_RUN_MIN_TIMEOUT_S} s "
        "a run in an existing session gets: each run will have at least that, "
        "more for a long conversation (2 s per 1k tokens)."
    )


# ─── Continue/complete loop tools (auto-registered for self-paced fires) ──

# Tool names must match ^[a-zA-Z0-9_-]+$ on every provider: a dot in the
# name makes Anthropic reject the whole request and OpenAI fail before it.
CONTINUE_LOOP_TOOL = "scheduler_continue_loop"
COMPLETE_LOOP_TOOL = "scheduler_complete_loop"


@dataclass
class LoopDecision:
    """What the agent decided during one self-paced fire.

    The fire holds the job's lock for its whole turn and saves the job
    when the turn ends. So the tools only record the decision here and
    the fire applies it: taking the lock again from the same process
    fails, and the fire's save would overwrite a write made mid-turn."""

    kind: str | None = None  # "continue" | "complete"
    delay_seconds: int | None = None
    reason: str = ""


class _LoopControlTool:
    """Base for the continue/complete loop tools of one fire."""

    requires_permission = False

    def __init__(
        self,
        *,
        schedule: SelfPacedSchedule,
        decision: LoopDecision,
        mode: str,
        in_its_turn: Callable[[], bool] | None = None,
    ) -> None:
        self._schedule = schedule
        self._decision = decision
        self._mode = mode  # "continue" | "complete"
        # Whether the session's running turn is the fire's: no other turn
        # may decide for it.
        self._in_its_turn = in_its_turn

    @property
    def definition(self) -> ToolDefinition:
        if self._mode == "continue":
            name = CONTINUE_LOOP_TOOL
            summary = (
                "Schedule the next iteration of the current self-paced "
                "loop. Required before ending this turn."
            )
            description = (
                "Set the next wakeup of the current self-paced loop "
                "to `delay_seconds` from now (clamped to the job's "
                "configured min/max). MUST be called before ending "
                f"the turn unless you call {COMPLETE_LOOP_TOOL}."
            )
            params = {
                "type": "object",
                "properties": {
                    "delay_seconds": {"type": "integer"},
                    "reason": {"type": "string"},
                },
                "required": ["delay_seconds"],
            }
        else:
            name = COMPLETE_LOOP_TOOL
            summary = "Terminate the current self-paced loop."
            description = (
                "Mark the current self-paced loop as completed. The "
                "job becomes disabled — no further fires. Provide a "
                "short reason for the dashboard."
            )
            params = {
                "type": "object",
                "properties": {"reason": {"type": "string"}},
                "required": [],
            }
        return ToolDefinition(
            name=name,
            summary=summary,
            description=description,
            parameters=params,
            tier=ToolTier.HOT,
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        import json

        if self._in_its_turn is not None and not self._in_its_turn():
            return _err(
                call_id,
                "this tool belongs to a scheduled run of a self-paced loop, and "
                "this turn is not that run's. Only the run's own turn can "
                "continue or complete the loop; do not call it here.",
            )
        self._decision.reason = str(arguments.get("reason") or "")
        if self._mode == "complete":
            self._decision.kind = "complete"
            self._decision.delay_seconds = None
            return ToolResult(call_id=call_id, content=json.dumps({"completed": True}))
        try:
            requested = int(arguments.get("delay_seconds") or 0)
        except (TypeError, ValueError):
            return _err(call_id, "delay_seconds must be an integer")
        delay = max(
            self._schedule.min_delay_seconds,
            min(self._schedule.max_delay_seconds, requested),
        )
        self._decision.kind = "continue"
        self._decision.delay_seconds = delay
        return ToolResult(call_id=call_id, content=json.dumps({"delay_seconds": delay}))


def build_continue_loop_tool(
    *, schedule: SelfPacedSchedule, decision: LoopDecision, in_its_turn: Callable[[], bool] | None = None,
):
    return _LoopControlTool(schedule=schedule, decision=decision, mode="continue", in_its_turn=in_its_turn)


def build_complete_loop_tool(
    *, schedule: SelfPacedSchedule, decision: LoopDecision, in_its_turn: Callable[[], bool] | None = None,
):
    return _LoopControlTool(schedule=schedule, decision=decision, mode="complete", in_its_turn=in_its_turn)
