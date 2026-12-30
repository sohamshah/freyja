"""What a compaction carries over by code, word for word.

A summary is a model's rewrite, and it loses exact things. Measured over 77
summaries: 9% of the user's messages stayed in their own words, and 477 of
1,900 file paths in one summary were gone from the next. So code keeps what
must stay exact (every message from the user, the confirmed actions, where each
picture is) in a note placed after the steps that stay in the context.

The note follows those steps, not the summary: on Claude, a message added
before them makes the API drop their thinking.
"""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from engine.constants import RUNTIME_MESSAGE_OPENINGS
from engine.media_store import image_path, put_image
from engine.tokenizer import count_tokens
from engine.types import Message, TextBlock

if TYPE_CHECKING:
    from engine.session import TranscriptEntry

MAX_USER_TOKENS = 24_000
"""Room for the user's messages. The most any chat needed was 12,900."""

MAX_MESSAGE_TOKENS = 8_000
"""One message past this (a pasted log) keeps its start and end."""

MAX_IMAGES = 60
"""Pictures listed one by one: the newest that a tool or the user named, then
the newest others (screenshots)."""
_MAX_UNNAMED_IMAGES = 12

_EXCERPT_CHARS = 300
_KEPT_WHOLE_NEWEST = 5

SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
_CONTROL_TAG_RE = re.compile(r"<(/?system-reminder)>")
_REF_RE = re.compile(r"\bimg_\d{3,}\b")
_IMAGE_PATH_RE = re.compile(
    r"`(/[^`\n]+\.(?:png|jpe?g|webp|gif))`"
    r"|path:\s*(/[^|\n]+?\.(?:png|jpe?g|webp|gif))\s*(?:\||$)"
    r"|(/[^\s`\"'|<>()]+\.(?:png|jpe?g|webp|gif))",
    re.I | re.M,
)


def user_words(message: Message) -> str:
    """What the user wrote in ``message``, or "" when the runtime wrote it (a
    sub-agent's memo, a wake prompt, a reminder)."""
    if message.role != "user":
        return ""
    if isinstance(message.content, str):
        text = message.content
    else:
        text = "\n".join(b.text for b in message.content if isinstance(b, TextBlock))
    text = SYSTEM_REMINDER_RE.sub("", text).strip()
    if text.startswith("[message from operator"):
        text = text.partition("\n")[2].strip()
    if text.startswith(RUNTIME_MESSAGE_OPENINGS):
        return ""
    if not text and message.has_images():
        n = len(message.get_images())
        return f"({n} picture{'s' if n != 1 else ''}, no text)"
    return text


def collect(
    previous: dict[str, Any] | None,
    removed: list["TranscriptEntry"],
    *,
    actions: str | None = None,
    facts: list[str] | None = None,
) -> dict[str, Any]:
    """What to carry once ``removed`` is summarized: what the last compaction
    carried, and the same from ``removed``."""
    previous = previous or {}
    user = list(previous.get("user") or [])
    images = list(previous.get("images") or [])
    skills = list(previous.get("skills") or [])
    calls: dict[str, Any] = {}
    count = 0
    stamps: list[float] = []
    for entry in removed:
        message = entry.message
        if message is None or entry.is_note:
            continue
        count += 1
        stamps.append(entry.timestamp)
        for call in message.tool_calls or []:
            calls[call.id] = call
            name, arguments = _called(call)
            if name == "load_skill" and arguments.get("name"):
                skills.append(str(arguments["name"]))
        words = user_words(message)
        if words:
            user.append({"at": entry.timestamp, "text": words})
        if message.role in ("user", "tool_result") and message.has_images():
            images.extend(_images_in(message, calls.get(message.tool_call_id or "")))
    latest: dict[str, dict[str, Any]] = {}
    for image in images:
        latest.pop(image["path"], None)
        latest[image["path"]] = image
    return {
        "user": user,
        "images": list(latest.values()),
        "skills": list(dict.fromkeys(skills)),
        "messages": int(previous.get("messages") or 0) + count,
        "from": previous.get("from") or (min(stamps) if stamps else None),
        "to": max(stamps) if stamps else previous.get("to"),
        "actions": actions or previous.get("actions"),
        "facts": list(dict.fromkeys([*(previous.get("facts") or []), *(facts or [])])),
    }


def _images_in(message: Message, call: Any) -> list[dict[str, Any]]:
    """The pictures in ``message``: the file the result named, or else the
    media store's copy (every message log keeps its images there)."""
    text = message.get_text()
    pictures = message.get_images()
    refs = list(dict.fromkeys(_REF_RE.findall(text)))[: len(pictures)]
    paths = list(dict.fromkeys(a or b or c for a, b, c in _IMAGE_PATH_RE.findall(text)))
    paths = paths[: len(pictures)]
    label = "sent by the user" if message.role == "user" else _call_label(call)
    found = []
    for i, picture in enumerate(pictures):
        path = paths[i] if i < len(paths) else None
        if path is None and picture.source_type == "base64" and picture.data:
            sha = put_image(picture.data, picture.media_type)
            path = str(image_path(sha, picture.media_type)) if sha else None
        if path is None:
            continue
        image = {"path": path, "label": label}
        if i < len(refs):
            image["ref"] = refs[i]
        if i < len(refs) or i < len(paths) or message.role == "user":
            image["named"] = True
        found.append(image)
    return found


def _called(call: Any) -> tuple[str, dict[str, Any]]:
    """The tool a call runs and its arguments, also through ``call_tool``."""
    arguments = call.arguments if isinstance(call.arguments, dict) else {}
    name = call.name
    if name == "call_tool":
        name = str(arguments.get("name") or arguments.get("tool_name") or arguments.get("tool") or name)
        inner = arguments.get("arguments")
        arguments = inner if isinstance(inner, dict) else arguments
    return name, arguments


def _call_label(call: Any) -> str:
    if call is None:
        return ""
    name, arguments = _called(call)
    prompt = " ".join(str(arguments.get("prompt") or arguments.get("description") or "").split())
    if len(prompt) > 90:
        prompt = prompt[:90].rstrip() + "…"
    return f'{name}: "{prompt}"' if prompt else name


def render(
    carried: dict[str, Any],
    *,
    additions: str | None = None,
    archive_hint: str | None = None,
    user_budget: int = MAX_USER_TOKENS,
) -> str:
    """The note's text."""
    when = ""
    if carried.get("from") and carried.get("to"):
        when = f", {_time(carried['from'])} to {_time(carried['to'])}"
    parts = [
        "The earlier part of this conversation "
        f"({carried.get('messages', 0):,} messages{when}) is now the summary at its "
        "start. The steps between that summary and this note are unchanged, and newer "
        "than what this note records; the summary may also mention them, but they "
        "happened once. The runtime "
        "kept the following from the earlier part exactly. It is a record, not a new "
        "request: go on with the work from where it stands, and do not reply to this "
        "note."
    ]
    if additions:
        parts.append(f"# Facts from that part that the summary left out\n{additions.strip()}")
    user = _fit(carried.get("user") or [], user_budget)
    if user:
        lines = ["# The user's messages from that part, word for word, oldest first"]
        lines += [f"[{_time(m['at'])}]\n{m['text']}" for m in user]
        parts.append("\n\n".join(lines))
    if carried.get("facts"):
        parts.append(
            "# What you asked to keep word for word\n"
            + "\n".join(f"- {fact}" for fact in carried["facts"])
        )
    if carried.get("actions"):
        parts.append(
            "# Your confirmed actions in this session, from the runtime's record\n"
            + str(carried["actions"]).strip()
        )
    if carried.get("skills"):
        parts.append(
            "# Skills you loaded in that part\n"
            f"{', '.join(carried['skills'])}. Their instructions are gone from the context: "
            "load one again before you do work it covers."
        )
    images = carried.get("images") or []
    if images:
        named = [i for i in images if i.get("named")][-MAX_IMAGES:]
        others = [i for i in images if not i.get("named")][-_MAX_UNNAMED_IMAGES:]
        shown = [i for i in images if i in named or i in others]
        lines = [
            "# Pictures from that part\n"
            "You can no longer see them. Open one with view_image (its path or ref) "
            "when you need to look at it again. A path can hold a newer picture by now."
        ]
        if len(images) > len(shown):
            lines.append(f"({len(images) - len(shown)} more, mostly screenshots, are not listed)")
        lines += [
            "- " + " · ".join(x for x in (i["path"], i.get("ref"), i.get("label")) if x)
            for i in shown
        ]
        parts.append("\n".join(lines))
    if archive_hint:
        parts.append(archive_hint.strip())
    body = _CONTROL_TAG_RE.sub(r"‹\1›", "\n\n".join(parts))
    return f"<system-reminder>\n{body}\n</system-reminder>"


def plain(note: str) -> str:
    """The note's text without its tags."""
    return note.removeprefix("<system-reminder>").removesuffix("</system-reminder>").strip()


def _fit(user: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """``user`` within ``budget`` tokens. A very long message keeps its start
    and end. If they are still too many, the older ones become excerpts; the
    first (what the user came for) and the newest stay."""
    items = []
    for m in user:
        text = m["text"]
        tokens = count_tokens(text)
        if tokens > MAX_MESSAGE_TOKENS:
            keep = int(len(text) * MAX_MESSAGE_TOKENS / tokens)
            text = _cut(text, keep * 2 // 3, keep // 3)
            tokens = count_tokens(text)
        items.append([m["at"], text, tokens])
    total = sum(i[2] for i in items)
    for item in items[1:-_KEPT_WHOLE_NEWEST]:
        if total <= budget:
            break
        if len(item[1]) > _EXCERPT_CHARS * 2:
            total -= item[2]
            item[1] = _cut(item[1], _EXCERPT_CHARS, 0)
            item[2] = count_tokens(item[1])
            total += item[2]
    if total > budget:  # a small window, or only long messages
        room = budget // len(items)
        for item in items:
            if item[2] > room:
                keep = len(item[1]) * room // item[2]
                item[1] = _cut(item[1], keep * 2 // 3, keep // 3)
    return [{"at": at, "text": text} for at, text, _ in items]


def _cut(text: str, head: int, tail: int) -> str:
    left_out = len(text) - head - tail
    end = text[-tail:] if tail else ""
    return f"{text[:head]}\n[… {left_out:,} characters left out here]\n{end}".rstrip()


def _time(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at))


