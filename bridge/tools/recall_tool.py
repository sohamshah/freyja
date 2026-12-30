"""`recall` — read this session's full history, also what compaction removed.

A compaction takes old turns out of the live transcript, but the runtime
preserves every message verbatim in ``<project_dir>/raw_messages.jsonl`` (see
``_append_raw_message_log``). ``recall`` searches that archive, and reads the
messages around a match in full, so a detail the summary dropped is one or two
calls away (the "evict + retrieve" half of Grounded Memory).

Cross-session: pass ``session_id`` to search another session's archive — the
substrate for "resume a prior workstream" / answering "what did I find last
time".

A sub-agent's archive is ``~/.freyja/sessions/<id>.raw_messages.jsonl``,
beside its sidecars (as is the archive of a session whose project dir is
another session's); a session's archive is read from both places.

The messages a log is missing (a restore stopped it before 2026-11-06, and a
sub-agent had none) are in ``raw_messages.recovered.jsonl`` beside it, which
``scripts/backfill_raw_messages.py`` writes. recall reads them among the live
rows, by time, and a live row wins, as exports do (src/main/sessionRecord.ts).

Each summary replaces the one before it and leaves finished work out. Some of
what it leaves out (a conclusion, a measured number) was never in a message.
The earlier summaries are in ``compactions.jsonl`` beside the log, and a search
also names the newest of them that matches.

A log can be tens of MB, so it is read a line at a time and only what is
returned is kept, in a worker thread so the event loop keeps serving. A search
of one log reads it from the end and stops at the newest matches.
"""

from __future__ import annotations

import asyncio
import heapq
import json
import logging
import os
import time
from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from bridge.project_paths import project_output_dir
from bridge.tools.base import ToolDefinition, ToolResult, ToolTier

logger = logging.getLogger(__name__)

_MAX_SNIPPET = 700
_DEFAULT_LIMIT = 12
_DEFAULT_AROUND = 2
_MAX_AROUND = 20
_MAX_READ_CHARS = 40_000
"""What one ``read`` returns, over all its messages. The message asked for
comes first; ``offset`` reads on in a longer one."""

RECALL_HINT = (
    "Everything from the earlier part is still on disk, word for word. When you "
    "need a detail that is not here, do not guess it and do not do the work "
    "again: call recall (search with a few words, then read with the id of a "
    "result)."
)
"""For the note after a compaction, when the agent has this tool."""
_SUMMARY_ID = "summary:"
"""How the id of an earlier summary starts."""
# A log read from the end is read this many bytes at a time.
_BLOCK = 1 << 20


def _message_text(message: dict[str, Any] | None) -> str:
    """Best-effort flatten of a serialized Message's content to text."""
    if not message:
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    parts: list[str] = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict):
                if isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif isinstance(block.get("content"), str):
                    parts.append(block["content"])
                elif isinstance(block.get("content"), list):
                    for sub in block["content"]:
                        if isinstance(sub, dict) and isinstance(sub.get("text"), str):
                            parts.append(sub["text"])
            elif isinstance(block, str):
                parts.append(block)
    return "\n".join(p for p in parts if p)


def _full_text(message: dict[str, Any] | None) -> str:
    """A message's text, its tool calls with their arguments, and the file of
    each picture."""
    message = message or {}
    parts = [_message_text(message)]
    for call in message.get("tool_calls") or []:
        if isinstance(call, dict):
            arguments = json.dumps(call.get("arguments"), ensure_ascii=False)
            parts.append(f"→ {call.get('name')}({arguments})")
    return "\n".join(p for p in parts if p)


def _pictures(message: dict[str, Any]) -> list[str]:
    from engine.media_store import image_path, put_image

    paths = []
    content = message.get("content")
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "image":
            continue
        media_type = str(block.get("media_type") or "image/png")
        sha = block.get("sha256") or (
            put_image(block["data"], media_type) if block.get("data") else None
        )
        if sha:
            paths.append(str(image_path(str(sha), media_type)))
    return paths


def _id(row: dict[str, Any]) -> str:
    """A row's name in the results: its stamp, which no edit of the log moves."""
    return str(row.get("ts"))


def _at(row: dict[str, Any]) -> str:
    return row.get("at") or time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(_ts(row)))


def _ts(row: dict[str, Any]) -> float:
    ts = row.get("ts")
    return float(ts) if isinstance(ts, (int, float)) else 0.0


def _message_keys(row: dict[str, Any]) -> set[str]:
    """The tool calls a row's message makes, and the call it answers."""
    message = row.get("message")
    if not isinstance(message, dict):
        return set()
    keys = {
        f"call:{call['id']}"
        for call in message.get("tool_calls") or []
        if isinstance(call, dict) and isinstance(call.get("id"), str)
    }
    if message.get("role") == "tool_result" and isinstance(message.get("tool_call_id"), str):
        keys.add(f"result:{message['tool_call_id']}")
    return keys


def _recovered_path(log: Path) -> Path:
    """Where scripts/backfill_raw_messages.py writes the rows ``log`` is missing."""
    return log.with_name(log.name.removesuffix(".jsonl") + ".recovered.jsonl")


def _summaries_path(log: Path) -> Path:
    """The session's compaction log, beside its message log."""
    return log.with_name(log.name.replace("raw_messages", "compactions"))


def _summary_rows(paths: list[Path]) -> Iterator[dict[str, Any]]:
    """The session's summaries as rows of its message log, newest first."""
    for path in paths:
        for line in _lines_newest_first(path):
            if '"summary_text"' in line and (row := _parse(line)) and row.get("summary_text"):
                yield {
                    **row,
                    "ts": f"{_SUMMARY_ID}{row.get('ts')}",
                    "at": _at(row),
                    "message": {"role": "earlier summary", "content": str(row["summary_text"])},
                }


def _find_summary(paths: list[Path], query: str, skip_newest: bool) -> dict[str, Any] | None:
    """The newest summary that holds ``query``, else all its words, as a
    search result. It blocks while it reads."""
    for needles in dict.fromkeys(((query.lower(),), tuple(query.lower().split()))):
        hit = _hit(query, list(needles))
        for i, row in enumerate(_summary_rows(paths)):
            if not (skip_newest and i == 0) and (found := hit(row)) is not None:
                return found
    return None


def _read_summary(paths: list[Path], wanted: str) -> list[dict[str, Any]]:
    return [row for row in _summary_rows(paths) if _id(row) == wanted][:1]


def _parse(line: str) -> dict[str, Any] | None:
    """A log line's row. None for a blank line, a line an interrupted write
    cut short, or one that is not an object."""
    line = line.strip()
    if not line:
        return None
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        return None
    return row if isinstance(row, dict) else None


def _lines(path: Path) -> Iterator[str]:
    """A log's lines, oldest first, one at a time."""
    with path.open("rb") as fh:
        for line in fh:
            yield line.decode("utf-8", "replace")


def _lines_newest_first(path: Path) -> Iterator[str]:
    """A log's lines, newest first, read from the end a block at a time."""
    with path.open("rb") as fh:
        end = fh.seek(0, os.SEEK_END)
        line_end: list[bytes] = []  # the end of the line being read, its last block first
        while end > 0:
            start = max(0, end - _BLOCK)
            fh.seek(start)
            pieces = fh.read(end - start).split(b"\n")
            end = start
            if len(pieces) > 1:
                yield (pieces[-1] + b"".join(reversed(line_end))).decode("utf-8", "replace")
                for piece in reversed(pieces[1:-1]):
                    yield piece.decode("utf-8", "replace")
                line_end = []
            line_end.append(pieces[0])
        yield b"".join(reversed(line_end)).decode("utf-8", "replace")


def _newest(
    logs: list[Path],
    recovered: list[dict[str, Any]],
    pick: Callable[[dict[str, Any]], Any],
    limit: int,
    *,
    count_all: bool = False,
) -> tuple[list[Any], int]:
    """What ``pick`` makes of the newest ``limit`` rows it takes (``[-limit:]``
    of them all when ``limit`` < 1), oldest first, and how many of the
    timeline's rows were read (all of them with ``count_all``).

    The timeline is each live log in its own order and the recovered rows
    sorted, merged by time; on a tie the live row goes first. A recovered row
    whose message a live row also has (the same call, or its result) is left
    out: the live one stands. One log with no recovered rows is the timeline
    as written, so it is read from the end and the read stops at the
    ``limit``-th row taken, unless ``count_all``. Otherwise every row is
    read, a line at a time.
    """
    bound = limit if limit > 0 else None
    items: list[Any] = []
    count = 0
    if len(logs) == 1 and not recovered:
        for line in _lines_newest_first(logs[0]):
            row = _parse(line)
            if row is None:
                continue
            count += 1
            if len(items) != bound and (item := pick(row)) is not None:
                items.append(item)
                if len(items) == bound and not count_all:
                    break
        items.reverse()
        return items[-limit:], count

    keys = set().union(*map(_message_keys, recovered))
    held: set[str] = set()  # the ones a live row has too
    newest: deque[tuple[int, Any]] = deque(maxlen=bound)
    # Recovered rows a live row may turn out to have, with their keys.
    held_back: list[tuple[int, Any, set[str]]] = []
    sources: list[Iterator[tuple[dict[str, Any], bool]]] = [
        ((row, False) for row in map(_parse, _lines(p)) if row is not None) for p in logs
    ]
    sources.append((row, True) for row in sorted(recovered, key=_ts))
    for position, (row, is_recovered) in enumerate(
        heapq.merge(*sources, key=lambda pair: _ts(pair[0]))
    ):
        own = _message_keys(row)
        if not is_recovered:
            held |= own & keys
        count += 1
        item = pick(row)
        if item is None:
            continue
        if is_recovered and own:
            held_back.append((position, item, own))
        else:
            newest.append((position, item))
    count -= sum(1 for row in recovered if _message_keys(row) & held)
    kept = [(position, item) for position, item, own in held_back if not own & held]
    items = [item for _position, item in heapq.merge(newest, kept)]
    return items[-limit:], count


def _snippet(text: str, query: str) -> str:
    """A window of ``text`` around the first match, case aside: the whole
    query, or the first of its words that is there."""
    lo = text.lower()
    found = [lo.find(q) for q in (query.lower(), *query.lower().split())]
    idx = next((i for i in found if i >= 0), -1)
    if idx < 0:
        return text[:_MAX_SNIPPET]
    start = max(0, idx - _MAX_SNIPPET // 3)
    end = min(len(text), idx + (2 * _MAX_SNIPPET) // 3)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"


class RecallTool:
    """Search the verbatim per-session archive (``raw_messages.jsonl``)."""

    def __init__(
        self,
        *,
        session_id: str,
        project_output_dir: Path | str | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        self._session_id = session_id
        # Allow an explicit override (tests); otherwise resolve per session id.
        self._override_dir = Path(project_output_dir) if project_output_dir else None
        # Set for a sub-agent's own instance: its parent's archive is one
        # session_id away, and the description says which.
        self._parent_session_id = parent_session_id

    def _archive_paths(self, session_id: str | None) -> list[Path]:
        """The logs that hold a session's messages: beside its sidecars (a
        sub-agent's), then in its project dir (a root session's)."""
        from bridge.transcript_persistence import raw_messages_path

        sid = (session_id or self._session_id) or ""
        if self._override_dir is not None and (not session_id or session_id == self._session_id):
            return [self._override_dir / "raw_messages.jsonl"]
        return [raw_messages_path(sid), project_output_dir(sid) / "raw_messages.jsonl"]

    @property
    def definition(self) -> ToolDefinition:
        parent_note = (
            "\n\nYou are a sub-agent: this searches your own history. Pass "
            f'session_id="{self._parent_session_id}" to search your parent\'s.'
            if self._parent_session_id
            else ""
        )
        return ToolDefinition(
            name="recall",
            summary="Read this session's full history, also what compaction removed",
            # In every request: a WARM tool is found by a search, and an agent
            # that lost a detail did the work again instead (7 recalls against
            # 82 compactions in 60 days).
            tier=ToolTier.HOT,
            description=(
                "Search and read the complete, verbatim transcript of this session "
                "(or another session), including the turns that compaction has "
                "removed from your context. Use it whenever you need a detail you no "
                "longer see: an earlier tool result, the arguments of a call, what a "
                "file looked like, what the user said, what a web search returned. It "
                "is cheaper and more exact than doing the work again.\n\n"
                "ACTIONS:\n"
                "  • search (default): the newest messages and tool calls that hold "
                "`query`, each with an `id` and a snippet. When none holds the whole "
                "query, those that hold all its words. `earlier_summary` is the "
                "newest summary before the one you see that matches.\n"
                "  • read: the message with this `id` in full, and `around` messages "
                "before and after it. Pictures come as file paths for view_image.\n"
                "  • timeline: an index of messages (id, time, role, first line). "
                "`since` and `until` (\"YYYY-MM-DD HH:MM\") pick a period.\n\n"
                "Pass `session_id` to search a DIFFERENT session's history "
                "(e.g. to continue related work). This complements the "
                "`artifacts` tool (files you produced) and the runtime "
                "write-ledger reminder (what you changed): `recall` is for the "
                "conversational/observational detail behind them."
                + parent_note
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["search", "read", "timeline"]},
                    "query": {
                        "type": "string",
                        "description": "What to search for, case aside. A few exact words do best.",
                    },
                    "id": {"type": "string", "description": "read: the id of a search or timeline result."},
                    "around": {
                        "type": "integer",
                        "description": "read: messages to include before and after it (default 2, at most 20).",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "read: the character to start at, in a message too long for one read.",
                    },
                    "since": {"type": "string", "description": "timeline: from this time on."},
                    "until": {"type": "string", "description": "timeline: up to this time."},
                    "limit": {"type": "integer", "description": "Max results (default 12)."},
                    "session_id": {
                        "type": "string",
                        "description": "Optional: search another session's archive.",
                    },
                },
                "required": ["action"],
            },
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        action = str(arguments.get("action") or "search").strip().lower()
        session_id = str(arguments.get("session_id") or "").strip() or None
        limit = int(arguments.get("limit") or _DEFAULT_LIMIT)
        archives = self._archive_paths(session_id)
        paths = [p for p in archives if p.exists()]
        recovered = [p for p in map(_recovered_path, archives) if p.exists()]
        summaries = [p for p in map(_summaries_path, archives) if p.exists()]
        path = ", ".join(str(p) for p in paths + recovered) or str(archives[-1])
        query = str(arguments.get("query") or "").strip()
        wanted = str(arguments.get("id") or "").strip()
        around = arguments.get("around")
        around = _DEFAULT_AROUND if around is None else max(0, min(_MAX_AROUND, int(around)))
        try:
            since, until = _moment(arguments.get("since")), _moment(arguments.get("until"))
        except ValueError as exc:
            return _err(call_id, f'{exc}. Write times as "YYYY-MM-DD HH:MM"')
        try:
            # A read of the 96 MB log takes 0.14 s: on the loop it would
            # hold the bridge for all of it.
            if action == "read" and wanted.startswith(_SUMMARY_ID):
                rows, count = await asyncio.to_thread(_read_summary, summaries, wanted), 0
                empty = False
            elif action == "read":
                rows, count = await asyncio.to_thread(
                    _read_around, paths, recovered, wanted, around
                )
                empty = False
            else:
                rows, count, empty = await asyncio.to_thread(
                    _read, paths, recovered, action, query, limit, since, until
                )
        except Exception as exc:  # noqa: BLE001
            logger.debug("recall load failed", exc_info=True)
            return _err(call_id, f"recall failed to read archive: {exc}")

        if empty:
            return _ok(call_id, {
                "action": action,
                "archive": path,
                "exists": bool(paths or recovered),
                "results": [],
                "note": "No archived history found for this session yet.",
            })

        if action == "timeline":
            return self._timeline(call_id, path, rows, count)
        if action == "read":
            offset = max(0, int(arguments.get("offset") or 0))
            return self._messages(call_id, rows, count, wanted, offset)
        if not query:
            return _err(call_id, "search requires a non-empty `query`")
        # The agent has its own newest summary in view.
        own = session_id in (None, self._session_id)
        summary = await asyncio.to_thread(_find_summary, summaries, query, own)
        return _ok(call_id, {
            "action": "search",
            "query": query,
            "archive": path,
            "match_count": len(rows),
            "results": rows,
            **({"earlier_summary": summary} if summary else {}),
        })

    def _messages(self, call_id, rows, position, wanted, offset) -> ToolResult:
        """The rows as plain text (JSON would escape every line break of the
        code in them). The one asked for is served first."""
        if not rows:
            return _err(call_id, f"no message with id {wanted!r}: use an id from search or timeline")
        room = _MAX_READ_CHARS
        texts: dict[int, str] = {}
        for i in sorted(range(len(rows)), key=lambda i: abs(i - position)):
            message = rows[i].get("message") or {}
            start = offset if i == position else 0
            whole = _full_text(message)
            text = whole[start : start + room]
            room -= len(text)
            left = len(whole) - start - len(text)
            if left > 0:
                text += (
                    f"\n[… {left:,} more characters: read id={_id(rows[i])} "
                    f"offset={start + len(text)}]"
                )
            for picture in _pictures(message):
                text += f"\n[picture: {picture}]"
            texts[i] = (
                f"=== {'▶ ' if i == position else ''}{message.get('role')} · "
                f"{_at(rows[i])} · id={_id(rows[i])} ===\n{text}"
            )
        return ToolResult(call_id=call_id, content="\n\n".join(texts[i] for i in sorted(texts)))

    def _timeline(self, call_id, path, rows, count) -> ToolResult:
        out = []
        for row in rows:
            msg = row.get("message") or {}
            text = _full_text(msg).strip().splitlines()
            out.append({
                "id": _id(row),
                "at": _at(row),
                "turn_id": row.get("turn_id"),
                "role": msg.get("role"),
                "first_line": (text[0][:160] if text else ""),
            })
        return _ok(call_id, {
            "action": "timeline",
            "archive": path,
            "turn_count": count,
            "results": out,
        })


def _moment(value: Any) -> float | None:
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for form in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(text, form))
        except ValueError:
            continue
    raise ValueError(f"{text!r} is not a time")


def _read(
    paths: list[Path],
    recovered: list[Path],
    action: str,
    query: str,
    limit: int,
    since: float | None = None,
    until: float | None = None,
) -> tuple[list[Any], int, bool]:
    """What ``action`` returns from the live logs ``paths`` and the recovered
    ones: its rows, how many rows the timeline has (for a timeline), and
    whether the logs hold no row at all. It blocks while it reads."""
    recovered_rows = _recovered_rows(recovered)
    if action == "timeline":
        def in_period(row: dict[str, Any]) -> dict[str, Any] | None:
            ts = _ts(row)
            return row if (since or 0) <= ts and (until is None or ts <= until) else None

        rows, count = _newest(paths, recovered_rows, in_period, limit, count_all=True)
        return rows, count, not count
    rows = []
    if query:
        rows, _ = _newest(paths, recovered_rows, _hit(query, [query.lower()]), limit)
        words = query.lower().split()
        if not rows and len(words) > 1:
            rows, _ = _newest(paths, recovered_rows, _hit(query, words), limit)
    empty = not rows and not recovered_rows and not any(
        _parse(line) is not None for p in paths for line in _lines(p)
    )
    return rows, 0, empty


def _recovered_rows(recovered: list[Path]) -> list[dict[str, Any]]:
    # A transcript's worth at most.
    return [row for p in recovered for row in map(_parse, _lines(p)) if row is not None]


def _read_around(
    paths: list[Path], recovered: list[Path], wanted: str, around: int
) -> tuple[list[dict[str, Any]], int]:
    """The row with the id ``wanted`` between its neighbours, and where it is
    among them. No rows when there is none."""
    before: deque[dict[str, Any]] = deque(maxlen=max(around, 1))
    found: list[dict[str, Any]] = []
    position = 0

    def pick(row: dict[str, Any]) -> None:
        # One log is read from its end, several from their start: either way
        # the rows come in one order, and the two sides are taken as they pass.
        nonlocal position
        if found:
            if len(found) < position + around + 1:
                found.append(row)
        elif _id(row) == wanted:
            found.extend([*before, row] if around else [row])
            position = len(found) - 1
        else:
            before.append(row)

    recovered_rows = _recovered_rows(recovered)
    _newest(paths, recovered_rows, pick, 1, count_all=True)
    if found and len(paths) == 1 and not recovered_rows:
        found.reverse()
        position = len(found) - 1 - position
    return found, position


def _hit(query: str, needles: list[str]) -> Callable[[dict[str, Any]], dict[str, Any] | None]:
    """A row as a search result, when its text and tool calls hold every one
    of ``needles``, case aside."""

    def hit(row: dict[str, Any]) -> dict[str, Any] | None:
        msg = row.get("message") or {}
        text = _full_text(msg)
        lowered = text.lower()
        if not all(needle in lowered for needle in needles):
            return None
        return {
            "id": _id(row),
            "at": _at(row),
            "turn_id": row.get("turn_id"),
            "role": msg.get("role"),
            "snippet": _snippet(text, query),
        }

    return hit


def _err(call_id: str, message: str) -> ToolResult:
    return ToolResult(call_id=call_id, content=f"Error: {message}", is_error=True)


def _ok(call_id: str, payload: dict[str, Any]) -> ToolResult:
    return ToolResult(call_id=call_id, content=json.dumps(payload, indent=2, ensure_ascii=False))
