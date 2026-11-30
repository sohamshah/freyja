"""Parse the forked drafter's decision out of its final message.

Why a fenced block instead of a tool call
─────────────────────────────────────────
The forked drafter runs on the parent session's exact request prefix — same
tools, same system prompt, same transcript — because that byte-identical prefix
is what makes the parent's prompt cache hit. Anthropic's cache is prefix-
ordered (tools → system → messages), so adding even one tool definition to the
array invalidates everything behind it and the fork would pay full input rate
on the entire conversation it was created to reuse.

``propose_skill`` is registered in the parent's pool at WARM tier, which means
its schema is NOT in the request until something promotes it. Promoting it
would change the tools array. So the primary output path is a fenced block in
the drafter's final text, which costs nothing.

``propose_skill`` still works as a fallback if the model promotes it through
``tool_search`` — that path publishes on its own and this parser simply finds
no block, which the caller treats as "already handled or skipped".
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

#: The fence label the drafter is told to use. Four+ backticks are requested so
#: a body containing ordinary ``` code fences doesn't terminate the block early.
FENCE_LABEL = "skill-candidate"

# ``\r?$`` rather than ``$``: with re.MULTILINE, ``$`` matches before the
# ``\n`` but AFTER the ``\r`` of a CRLF line ending, so a model that emits
# Windows line endings would produce no match at all and its decision block
# would be silently discarded as "no block emitted".
#
# The fence may open mid-line. A sub-agent's reply is the text of all its
# model calls, and a model that says "I'll check the skill." before a tool
# call and opens the block in the next call reads as
# "I'll check the skill.````skill-candidate". Requiring the fence at the
# start of a line dropped 16 saves that way (Oct 5 - Nov 24, 2026), 14 of
# them from one GPT-6.2 session. The label must still end the line, so prose
# that merely names the fence does not open a block.
_FENCE_OPEN = re.compile(
    r"(?<!`)(`{3,})[ \t]*" + FENCE_LABEL + r"[ \t]*\r?$", re.MULTILINE
)

VALID_SKILL_TYPES = ("build", "guard", "reference", "workflow")

#: Mirrors the provider-side cap the single-call drafter used, and the
#: 3-60 char rule ``confirmation._SAFE_NAME_RE`` actually enforces at the write
#: boundary. Kept here so a bad name is a parse failure with a reason rather
#: than a silent refusal three layers down.
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,59}$")

MAX_BODY_CHARS = 60_000


@dataclass
class ForkDecision:
    """What the drafter decided, once parsed and validated."""

    decision: str  # "save" | "skip"
    rationale: str = ""
    name: str = ""
    description: str = ""
    skill_type: str = "build"
    triggers: list[str] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    body: str = ""
    #: Changes to an existing skill's SKILL.md body, applied by the bridge
    #: (see ``apply_edits``). Set instead of ``body`` for an amendment.
    edits: list[dict[str, str]] = field(default_factory=list)
    #: Set when a block was found but could not be used. The caller reports
    #: this rather than silently treating a malformed save as a skip.
    error: str = ""

    @property
    def is_save(self) -> bool:
        return self.decision == "save" and not self.error


def extract_block(text: str) -> str | None:
    """Return the JSON payload of the LAST ``skill-candidate`` fence.

    Follows the CommonMark fence rule: an opening run of N backticks is closed
    by a line of at least N backticks. That is what lets the drafter wrap a
    SKILL.md body that itself contains ``` fences — it opens with four.

    The LAST block wins so a drafter that shows a draft, reconsiders, and emits
    a final version is read as intending the final one.
    """
    if not text:
        return None
    found: list[str] = []
    for match in _FENCE_OPEN.finditer(text):
        fence = match.group(1)
        rest = text[match.end():]
        close = re.search(
            r"^[ \t]*`{" + str(len(fence)) + r",}[ \t]*\r?$", rest, re.MULTILINE
        )
        payload = rest[: close.start()] if close else rest
        payload = payload.strip()
        if payload:
            found.append(payload)
    return found[-1] if found else None


def _clean_list(raw: Any, limit: int = 8) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        item = item.strip()
        if item:
            out.append(item)
        if len(out) >= limit:
            break
    return out


def parse_fork_decision(text: str) -> ForkDecision | None:
    """Parse the drafter's final message.

    ``None`` means no block was present at all — the drafter either published
    through ``propose_skill`` or wandered off. A ``ForkDecision`` with
    ``error`` set means a block WAS present but unusable, which is worth
    surfacing: a silently-dropped candidate looks identical to a rational skip.
    """
    payload = extract_block(text)
    if payload is None:
        return None

    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        return ForkDecision(decision="skip", error=f"candidate block is not valid JSON: {exc}")

    if not isinstance(data, dict):
        return ForkDecision(decision="skip", error="candidate block is not a JSON object")

    decision = str(data.get("decision") or "").strip().lower()
    rationale = str(data.get("rationale") or "").strip()

    if decision == "skip":
        return ForkDecision(decision="skip", rationale=rationale)
    if decision != "save":
        return ForkDecision(
            decision="skip",
            rationale=rationale,
            error=f"unknown decision {decision!r}",
        )

    name = str(data.get("name") or "").strip().lower()
    description = str(data.get("description") or "").strip()
    body = str(data.get("body") or "")
    skill_type = str(data.get("skill_type") or "").strip().lower()
    edits, edits_error = _clean_edits(data.get("edits"))

    if not name:
        return ForkDecision(decision="skip", rationale=rationale, error="save with no name")
    if not _NAME_RE.match(name):
        return ForkDecision(
            decision="skip",
            rationale=rationale,
            error=(
                f"name {name!r} is not a valid skill name "
                "(lowercase letters, digits, . _ -; 3-60 chars)"
            ),
        )
    if edits_error:
        return ForkDecision(decision="skip", rationale=rationale, error=edits_error)
    if edits and body.strip():
        return ForkDecision(
            decision="skip", rationale=rationale,
            error="save has both a body and edits; send one",
        )
    if edits:
        # An amendment: the bridge applies the edits to the skill on disk and
        # keeps its description, type, triggers and tags unless given here.
        return ForkDecision(
            decision="save",
            rationale=rationale,
            name=name,
            description=description,
            skill_type=skill_type if skill_type in VALID_SKILL_TYPES else "",
            triggers=_clean_list(data.get("triggers")),
            tags=_clean_list(data.get("tags")),
            edits=edits,
        )
    if not body.strip():
        return ForkDecision(decision="skip", rationale=rationale, error="save with no body")
    if len(body) > MAX_BODY_CHARS:
        return ForkDecision(
            decision="skip",
            rationale=rationale,
            error=f"body is {len(body)} chars, over the {MAX_BODY_CHARS} cap",
        )
    if not description:
        return ForkDecision(
            decision="skip",
            rationale=rationale,
            error="save with no description (the description IS the trigger)",
        )
    if skill_type not in VALID_SKILL_TYPES:
        skill_type = "build"

    return ForkDecision(
        decision="save",
        rationale=rationale,
        name=name,
        description=description,
        skill_type=skill_type,
        triggers=_clean_list(data.get("triggers")),
        tags=_clean_list(data.get("tags")),
        body=body,
    )


_EDIT_SHAPES = "{find, replace}, {after, insert} or {append}"


def _clean_edits(raw: Any) -> tuple[list[dict[str, str]], str]:
    """Validate the ``edits`` list. Returns (edits, error)."""
    if raw is None or raw == []:
        return [], ""
    if not isinstance(raw, list):
        return [], "edits must be a list"
    out: list[dict[str, str]] = []
    for i, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            return [], f"edit {i} is not an object; use {_EDIT_SHAPES}"
        def text(key: str) -> str:
            value = item.get(key)
            return value if isinstance(value, str) else ""

        if text("find").strip() and isinstance(item.get("replace"), str):
            out.append({"find": item["find"], "replace": item["replace"]})
        elif text("after").strip() and text("insert").strip():
            out.append({"after": item["after"], "insert": item["insert"]})
        elif text("append").strip():
            out.append({"append": item["append"]})
        else:
            return [], f"edit {i} has none of {_EDIT_SHAPES}"
    return out, ""


def _locate(text: str, needle: str) -> tuple[int, int] | str:
    """Span of the one place ``needle`` occurs in ``text``, or an error.

    Exact first; then a match that ignores differences in whitespace, because
    a model quoting a file it read a few steps ago often re-wraps a line or
    drops trailing spaces."""
    count = text.count(needle)
    if count == 1:
        start = text.index(needle)
        return start, start + len(needle)
    if count > 1:
        return f"{count} places match; quote more of the surrounding text"
    parts = needle.split()
    if not parts:
        return "nothing to find"
    pattern = re.compile(r"\s+".join(re.escape(p) for p in parts))
    matches = list(pattern.finditer(text))
    if len(matches) == 1:
        return matches[0].span()
    if matches:
        return f"{len(matches)} places match; quote more of the surrounding text"
    return "not found in the current SKILL.md"


def apply_edits(body: str, edits: list[dict[str, str]]) -> tuple[str, str]:
    """Apply ``edits`` in order to an existing SKILL.md body.

    Returns (new_body, error). On any error nothing is applied: a half-applied
    amendment is worse than none."""
    text = body
    for i, edit in enumerate(edits, 1):
        if "append" in edit:
            text = text.rstrip("\n") + "\n\n" + edit["append"].strip("\n") + "\n"
            continue
        needle = edit.get("find") or edit.get("after") or ""
        span = _locate(text, needle)
        if isinstance(span, str):
            preview = " ".join(needle.split())[:80]
            return body, f'edit {i} ("{preview}"): {span}'
        start, end = span
        if "find" in edit:
            text = text[:start] + edit["replace"] + text[end:]
        else:
            text = text[:end] + "\n" + edit["insert"].strip("\n") + text[end:]
    return text, ""


def resolve_amendment(decision: ForkDecision) -> str:
    """Turn an edits-form save into a full candidate, in place: apply the
    edits to the skill's SKILL.md body on disk and fill the fields the
    drafter left out from the skill's own. Returns an error, or ""."""
    if not decision.edits:
        return ""
    from bridge.knowledge.learning.paths import safe_skill_filename, skills_root
    from bridge.knowledge.skill_store import _parse_skill_md

    path = skills_root() / safe_skill_filename(decision.name) / "SKILL.md"
    if not path.is_file():
        return (
            f"edits for {decision.name!r}, which is not in the skill library; "
            "send a body instead"
        )
    record = _parse_skill_md(path, "user")
    if record is None:
        return f"could not read the SKILL.md of {decision.name!r}"
    body, error = apply_edits(record.instructions, decision.edits)
    if error:
        return error
    if len(body) > MAX_BODY_CHARS:
        return f"the amended body is {len(body)} chars, over the {MAX_BODY_CHARS} cap"
    decision.body = body
    decision.description = decision.description or record.description
    skill_type = decision.skill_type or record.skill_type
    decision.skill_type = skill_type if skill_type in VALID_SKILL_TYPES else "build"
    decision.triggers = decision.triggers or list(record.triggers)
    decision.tags = decision.tags or list(record.tags)
    return ""
