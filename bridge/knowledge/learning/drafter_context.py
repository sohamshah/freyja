"""Reference data the forked skill drafter gets about its own history.

The fork sees the whole session, so without this it re-reviewed the same
turns on every cadence trip and re-proposed the same amendment: one session
produced 11 drafts of one skill. And it judged loaded skills by name alone,
although the outcome classifier records how every load went.

Both readers walk ``.events.jsonl`` once and fail soft: the drafter runs
without the block rather than not at all.
"""

from __future__ import annotations

import time
from collections import Counter
from typing import Any

from bridge.knowledge.learning import events

_PROBLEM_OUTCOMES = (
    "correction", "outdated", "false_trigger", "error_loop", "superseded", "ignored",
)


def _clip(text: Any, n: int) -> str:
    text = " ".join(str(text or "").split())
    # A decision logged before the fence fix carries the raw block after the
    # model's preamble; only the preamble is worth showing.
    text = text.split("````", 1)[0].strip()
    return text if len(text) <= n else text[: n - 1] + "…"


def _when(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts) / 1000))
    except (TypeError, ValueError, OverflowError):
        return "undated"


def earlier_reviews(session_id: str, *, limit: int = 3) -> list[str]:
    """The last ``limit`` drafter decisions on ``session_id``, newest first,
    with what became of any draft they saved."""
    if not session_id:
        return []
    decisions: list[dict[str, Any]] = []
    fate: dict[str, str] = {}
    try:
        for ev in events.iter_events():
            kind = ev.get("event")
            if kind == events.EVENT_DRAFTER_DECISION and ev.get("session_id") == session_id:
                decisions.append(ev)
            elif kind == events.EVENT_PROMOTED and ev.get("candidate_id"):
                fate[ev["candidate_id"]] = "promoted"
            elif kind == events.EVENT_DISCARDED and ev.get("candidate_id"):
                reason = ev.get("reason") or ""
                expired = reason == "expired"
                fate[ev["candidate_id"]] = "expired unreviewed" if expired else "rejected"
    except Exception:  # noqa: BLE001
        return []
    lines: list[str] = []
    for ev in reversed(decisions[-limit:]):
        head = f"{ev.get('turn_id') or 'turn ?'}, {_when(ev.get('ts'))}"
        result = ev.get("result") or ""
        cid = ev.get("candidate_id") or ""
        if result == "candidate":
            saved = _clip(ev.get("rationale"), 120).removeprefix("saved ").strip()
            status = fate.get(cid, "awaiting the operator")
            lines.append(f"{head}: saved {saved or 'a draft'} ({status})")
        elif '"decision": "save"' in str(ev.get("rationale") or ""):
            # Logged as a skip before the decision-fence fix; it was a save
            # the operator never saw.
            lines.append(f"{head}: drafted a save that was lost before the operator saw it")
        else:
            lines.append(f"{head}: {result or 'skip'}. {_clip(ev.get('rationale'), 200)}")
    return lines


def loaded_skill_outcomes(names: list[str], *, days: int = 30) -> list[str]:
    """One line per loaded skill: outcome counts over ``days`` and the most
    recent problem outcome's evidence."""
    wanted = {n for n in names if n}
    if not wanted:
        return []
    cutoff = int(time.time() * 1000) - days * 86_400_000
    counts: dict[str, Counter[str]] = {n: Counter() for n in wanted}
    problems: dict[str, list[tuple[str, str]]] = {n: [] for n in wanted}
    try:
        for ev in events.iter_events():
            if ev.get("event") != events.EVENT_OUTCOME:
                continue
            name = ev.get("skill")
            if name not in wanted or int(ev.get("ts") or 0) < cutoff:
                continue
            category = str(ev.get("category") or "unknown")
            counts[name][category] += 1
            if category in _PROBLEM_OUTCOMES and ev.get("evidence"):
                problems[name].append((category, str(ev["evidence"])))
    except Exception:  # noqa: BLE001
        return []
    lines: list[str] = []
    for name in sorted(wanted):
        c = counts[name]
        if not c:
            lines.append(f"{name}: no outcomes recorded yet")
            continue
        tally = ", ".join(f"{n} {cat}" for cat, n in c.most_common())
        line = f"{name}: {sum(c.values())} loads: {tally}"
        if problems[name]:
            cat, evidence = problems[name][-1]
            line += f'. Latest {cat}: "{_clip(evidence, 160)}"'
        lines.append(line)
    return lines
