"""
Session and transcript management.

Provides:
- TranscriptEntry: Individual entries in the conversation history
- TranscriptManager: Manages conversation history with branching support
- Session: Complete session state including transcript and tools
"""

from __future__ import annotations

import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Callable

from engine.constants import (
    KEEP_RECENT_COMPUTER_IMAGES,
    KEEP_RECENT_TOOL_RESULTS,
    MAX_SESSION_EVENTS,
    MAX_REQUEST_IMAGES_SAFETY,
    MESSAGE_TOKEN_OVERHEAD,
    MIN_TOOL_RESULT_CHARS_TO_HALVE,
)
from engine.tools import Tool
from engine.types import (
    ContentBlock,
    ImageBlock,
    Message,
    RedactedThinkingBlock,
    TextBlock,
    ThinkingBlock,
    ToolCall,
    ToolResultBlock,
)
from engine.tokenizer import count_tokens

logger = logging.getLogger(__name__)

COMPUTER_IMAGE_TOOL_NAMES: frozenset[str] = frozenset({
    "screenshot",
    "click",
    "move_mouse",
    "type_text",
    "press_key",
    "key_down",
    "key_up",
    "scroll",
    "wait",
    "inspect_region",
    "appshot",
})

# An appshot's text block, as written by bridge/appshot.py: the opening tag, a
# body of one or more lines, the closing tag. `<` in the body is escaped, so the
# first closing tag always ends the block.
_APPSHOT_BLOCK_RE = re.compile(r"(<appshot\b[^>\n]*>)\n(.*?)\n</appshot>", re.DOTALL)
_APPSHOT_STATUS_RE = re.compile(r'text-status="[^"]*"')
# The newest appshots keep their text however old they are.
KEEP_RECENT_APPSHOT_TEXTS = 2
# Shorter bodies are not worth the history rewrite (and a removed body is shorter).
MIN_APPSHOT_PRUNE_CHARS = 1500

# The marker a halved tool result carries, before and after it named the file
# holding the whole result.
_HALVED_MARKER_RE = re.compile(r"\[Content truncated - [\d,]+ total chars, middle removed\.")
# About what that marker adds, with the file's path.
_HALVED_MARKER_ROOM = 300


def estimate_message_tokens(message: Message) -> int:
    """The tokenizer's count of what ``message`` puts into a request: its text,
    the name and arguments of each tool it calls, and its thinking. Images and
    other media are not counted.

    Counting the text alone read about 60% of the size the API measured on a
    long Claude session and about 70% on a GPT session: tool calls (shell
    commands, file writes) made a third of the second one. A measure taken from
    this count after a compaction read the context far smaller than it was.
    """
    tokens = MESSAGE_TOKEN_OVERHEAD
    content = message.content
    if isinstance(content, str):
        tokens += count_tokens(content)
    elif isinstance(content, list):
        for block in content:
            if hasattr(block, "text"):
                tokens += count_tokens(block.text)
    for call in message.tool_calls or ():
        try:
            arguments = json.dumps(call.arguments, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            arguments = str(call.arguments)
        tokens += count_tokens(call.name) + count_tokens(arguments)
    for block in message.thinking_blocks or ():
        # A redacted block is encrypted; its size says nothing about its tokens.
        tokens += count_tokens(getattr(block, "thinking", "") or "")
    return tokens


@dataclass
class ImagePruneResult:
    """Summary of request-history image pruning."""

    images_before: int
    images_after: int
    tool_result_images_before: int
    tool_result_images_after: int
    omitted_images: int = 0
    modified_messages: int = 0
    kept_recent: int = KEEP_RECENT_COMPUTER_IMAGES
    hard_limit: int = MAX_REQUEST_IMAGES_SAFETY

    @property
    def changed(self) -> bool:
        return self.omitted_images > 0

    def to_details(self) -> dict[str, Any]:
        return {
            "images_before": self.images_before,
            "images_after": self.images_after,
            "tool_result_images_before": self.tool_result_images_before,
            "tool_result_images_after": self.tool_result_images_after,
            "omitted_images": self.omitted_images,
            "modified_messages": self.modified_messages,
            "kept_recent": self.kept_recent,
            "hard_limit": self.hard_limit,
        }


@dataclass
class ImageFitResult:
    """Summary of shrinking history images to a per-side pixel cap."""

    max_dim: int
    image_count: int
    resized: int = 0
    omitted: int = 0

    @property
    def changed(self) -> bool:
        return self.resized > 0 or self.omitted > 0

    def to_details(self) -> dict[str, Any]:
        return {
            "max_dim": self.max_dim,
            "image_count": self.image_count,
            "resized": self.resized,
            "omitted": self.omitted,
        }


# ============================================================================
# Transcript Entry
# ============================================================================


@dataclass
class TranscriptEntry:
    """
    An entry in the conversation transcript.

    Supports both messages and compaction events for tracking
    conversation history through context compaction.
    """

    id: str
    """Unique identifier for this entry."""

    message: Message | None
    """The message, if this is a message entry."""

    is_compaction: bool = False
    """True if this entry represents a compaction event."""

    compaction_summary: str | None = None
    """Summary text if this is a compaction entry."""

    tokens_before: int | None = None
    """Token count before compaction."""

    tokens_after: int | None = None
    """Token count after compaction."""

    timestamp: float = field(default_factory=time.time)
    """When this entry was created."""

    parent_id: str | None = None
    """ID of the parent entry (for branching support)."""

    compaction_excluded: bool = False
    """True if this entry is pinned and must survive future compactions
    verbatim (F1 from the design doc). The compactor pulls
    ``split_point`` back to before the earliest pinned message so
    pinned content stays in the kept-tail."""

    summarized_through: float | None = None
    """On a compaction entry: the timestamp of the newest message it
    summarized. A renderer message stamped at or before it no longer has
    an entry of its own. None on summaries written before this existed."""

    def to_dict(self) -> dict[str, Any]:
        """Serialize for transcript persistence."""
        d: dict[str, Any] = {
            "id": self.id,
            "is_compaction": self.is_compaction,
            "timestamp": self.timestamp,
        }
        if self.message is not None:
            d["message"] = self.message.to_dict()
        if self.compaction_summary is not None:
            d["compaction_summary"] = self.compaction_summary
        if self.tokens_before is not None:
            d["tokens_before"] = self.tokens_before
        if self.tokens_after is not None:
            d["tokens_after"] = self.tokens_after
        if self.parent_id is not None:
            d["parent_id"] = self.parent_id
        if self.compaction_excluded:
            d["compaction_excluded"] = True
        if self.summarized_through is not None:
            d["summarized_through"] = self.summarized_through
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TranscriptEntry":
        """Deserialize from a dict produced by to_dict()."""
        message = None
        if "message" in d and d["message"] is not None:
            message = Message.from_dict(d["message"])
        return cls(
            id=d["id"],
            message=message,
            is_compaction=d.get("is_compaction", False),
            compaction_summary=d.get("compaction_summary"),
            tokens_before=d.get("tokens_before"),
            tokens_after=d.get("tokens_after"),
            timestamp=d.get("timestamp", 0.0),
            parent_id=d.get("parent_id"),
            compaction_excluded=bool(d.get("compaction_excluded", False)),
            summarized_through=d.get("summarized_through"),
        )


# ============================================================================
# Transcript Manager
# ============================================================================


class TranscriptManager:
    """
    Manages conversation history with branching support.

    The transcript is a linear sequence of entries (messages and
    compaction events). Branching is supported for compaction retry
    scenarios where we need to try different compaction strategies.
    """

    def __init__(
        self,
        max_entries: int = MAX_SESSION_EVENTS,
        on_append: Callable[[Message], None] | None = None,
    ):
        """
        Initialize the transcript manager.

        Args:
            max_entries: Maximum entries to keep (oldest are dropped)
            on_append: Optional sync callback invoked after each message
                is appended.
        """
        self._entries: list[TranscriptEntry] = []
        self._max_entries = max_entries
        self._head_id: str | None = None
        self.on_append = on_append

    @property
    def entries(self) -> list[TranscriptEntry]:
        """Get all entries (read-only view)."""
        return list(self._entries)

    @property
    def head_id(self) -> str | None:
        """Get the current head entry ID."""
        return self._head_id

    def append_message(self, message: Message) -> str:
        """
        Append a message to the transcript.

        Args:
            message: The message to append

        Returns:
            The entry ID
        """
        entry_id = str(uuid.uuid4())
        entry = TranscriptEntry(
            id=entry_id,
            message=message,
            parent_id=self._head_id,
        )
        self._entries.append(entry)
        self._head_id = entry_id

        # Trim if over max
        if len(self._entries) > self._max_entries:
            removed = len(self._entries) - self._max_entries
            self._entries = self._entries[removed:]
            logger.debug(f"Trimmed {removed} old transcript entries")

        # Notify listener
        if self.on_append is not None:
            self.on_append(message)

        return entry_id

    def remove_entries(self, entry_ids: set[str]) -> int:
        """Drop the given entries, re-pointing each survivor whose parent was
        dropped at its nearest surviving ancestor. Returns how many went."""
        parent_of_removed: dict[str, str | None] = {}
        kept: list[TranscriptEntry] = []
        for entry in self._entries:
            if entry.id in entry_ids:
                parent_of_removed[entry.id] = entry.parent_id
                continue
            while entry.parent_id in parent_of_removed:
                entry.parent_id = parent_of_removed[entry.parent_id]
            kept.append(entry)
        removed = len(self._entries) - len(kept)
        self._entries = kept
        if self._head_id in parent_of_removed:
            self._head_id = kept[-1].id if kept else None
        return removed

    def append_compaction(
        self,
        summary: str,
        first_kept_id: str,
        tokens_before: int,
        tokens_after: int | None = None,
    ) -> str:
        """
        Record a compaction event and remove summarized entries.

        This replaces old entries (before first_kept_id) with a compaction
        summary, keeping only recent entries.
        """
        keep_from_index = len(self._entries)
        if first_kept_id:
            for i, entry in enumerate(self._entries):
                if entry.id == first_kept_id:
                    keep_from_index = i
                    break

        entries_removed = keep_from_index
        removed = self._entries[:keep_from_index]
        kept_entries = self._entries[keep_from_index:]
        stamps = [e.timestamp for e in removed if e.message is not None]
        if stamps:
            summarized_through: float | None = max(stamps)
        else:
            # Only an earlier summary went: this one covers what it did.
            summarized_through = next(
                (e.summarized_through for e in removed if e.is_compaction), 0.0
            )

        entry_id = str(uuid.uuid4())
        self._entries = kept_entries
        if tokens_after is None:
            summary_tokens = len(summary) // 4
            tokens_after = self.estimate_tokens() + summary_tokens

        compaction_entry = TranscriptEntry(
            id=entry_id,
            message=None,
            is_compaction=True,
            compaction_summary=summary,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            parent_id=None,
            summarized_through=summarized_through,
        )

        self._entries = [compaction_entry] + kept_entries
        self._head_id = self._entries[-1].id if self._entries else entry_id

        logger.info(
            f"Compaction complete: {tokens_before} -> {tokens_after} tokens, "
            f"{entries_removed} entries summarized, {len(kept_entries)} entries kept"
        )

        return entry_id

    def get_messages(self) -> list[Message]:
        """Get current transcript as a message list."""
        messages: list[Message] = []
        last_compaction_summary: str | None = None

        for entry in self._entries:
            if entry.is_compaction:
                last_compaction_summary = entry.compaction_summary
            elif entry.message is not None:
                if last_compaction_summary:
                    # Keep the exact "[Previous conversation summary]" prefix —
                    # both the iterative-strip (compaction._is_summary_inject)
                    # and the provider's cache-breakpoint helper match on it.
                    # The appended clause reframes the recap as the agent's own
                    # first-person memory rather than detached third-party notes,
                    # which is what lets an agent disown its own prior actions.
                    messages.append(
                        Message(
                            role="system",
                            content=(
                                "[Previous conversation summary] (a condensed "
                                "record of your own earlier actions and findings "
                                "in this same session — treat it as your memory, "
                                "not someone else's notes)\n"
                                f"{last_compaction_summary}"
                            ),
                        )
                    )
                    last_compaction_summary = None
                messages.append(entry.message)

        return messages

    def get_entry(self, entry_id: str) -> TranscriptEntry | None:
        """Get an entry by ID."""
        for entry in self._entries:
            if entry.id == entry_id:
                return entry
        return None

    def branch_from(self, entry_id: str) -> bool:
        """Branch from a specific entry (for compaction retry)."""
        for i, entry in enumerate(self._entries):
            if entry.id == entry_id:
                self._entries = self._entries[: i + 1]
                self._head_id = entry_id
                logger.debug(f"Branched transcript from entry {entry_id}")
                return True
        return False

    def estimate_tokens(self) -> int:
        """Estimate token count for current transcript using tiktoken."""
        total_tokens = 0
        for entry in self._entries:
            if entry.message is not None:
                total_tokens += estimate_message_tokens(entry.message)
            elif entry.compaction_summary:
                total_tokens += count_tokens(entry.compaction_summary)

        return total_tokens

    def prune_old_tool_results(
        self,
        keep_recent: int = KEEP_RECENT_TOOL_RESULTS,
        *,
        save_original: Callable[[str, str | None], str | None],
    ) -> int:
        """
        Halve old tool results to reduce context size.

        Keeps the most recent tool results intact, halves older ones of
        ``MIN_TOOL_RESULT_CHARS_TO_HALVE`` characters or more. Each result's
        whole text first goes to ``save_original(text, tool_name)``, which
        returns the file it wrote, and the marker in the halved text names
        that file. A result whose text could not be saved stays whole.
        """
        min_content_length = MIN_TOOL_RESULT_CHARS_TO_HALVE

        tool_name_by_id: dict[str, str] = {}
        tool_result_indices = []
        for i, entry in enumerate(self._entries):
            if entry.message is None:
                continue
            for call in entry.message.tool_calls or []:
                tool_name_by_id[call.id] = call.name
            if entry.message.role == "tool_result":
                tool_result_indices.append(i)

        if len(tool_result_indices) <= keep_recent:
            return 0

        indices_to_prune = tool_result_indices[:-keep_recent]
        pruned_count = 0

        for idx in indices_to_prune:
            entry = self._entries[idx]
            if entry.message is None:
                continue

            content = entry.message.content
            if not isinstance(content, str):
                continue

            # Halve each result once. The marker sits between the kept head and
            # tail, so testing for it at the end never matched, and every call
            # halved the old results again (6,000 → 2,931 → 1,476 → 786 chars),
            # rewriting history from the oldest one each time.
            if _HALVED_MARKER_RE.search(content):
                continue
            if len(content) < min_content_length:
                continue

            half_point = len(content) // 2
            head_chars = int(half_point * 0.7)
            tail_chars = int(half_point * 0.25)

            head = content[:head_chars]
            last_newline = head.rfind("\n")
            if last_newline > head_chars * 0.7:
                head = head[:last_newline]

            tail = content[-tail_chars:]
            first_newline = tail.find("\n")
            if first_newline > 0 and first_newline < tail_chars * 0.3:
                tail = tail[first_newline + 1 :]

            # A result that would lose fewer characters than the marker adds
            # stays whole: halving it would not shorten it.
            if len(content) - len(head) - len(tail) <= _HALVED_MARKER_ROOM:
                continue
            saved = save_original(
                content, tool_name_by_id.get(entry.message.tool_call_id or "")
            )
            if not saved:
                continue

            truncated = (
                head + f"\n\n[Content truncated - {len(content):,} total chars, middle removed. "
                f"Full output saved to: {saved} (read the removed part from that file, "
                "e.g. with grep or sed)]\n\n" + tail
            )

            entry.message.content = truncated
            pruned_count += 1

        if pruned_count > 0:
            logger.info(f"Halved {pruned_count} old tool results")

        return pruned_count

    def prune_old_appshot_text(
        self,
        keep_recent: int = KEEP_RECENT_APPSHOT_TEXTS,
        min_chars: int = MIN_APPSHOT_PRUNE_CHARS,
    ) -> int:
        """
        Replace the text of old appshots with a short note.

        An appshot is a window's text, often tens of thousands of characters,
        and it describes a screen that has changed since. The newest
        ``keep_recent`` keep their text. Older ones keep their opening tag
        (app, window title, time) and the image reference stays in its message,
        so the model still knows what was captured and can capture again.

        Like halving old tool results, this rewrites history, so the runner
        calls it only under context pressure.
        """
        holders: list[tuple[Any, str]] = []  # (container, kind): kind "msg" or "block"
        for entry in self._entries:
            msg = entry.message
            if msg is None:
                continue
            if isinstance(msg.content, str):
                if "<appshot" in msg.content:
                    holders.append((msg, "msg"))
                continue
            for block in msg.content:
                if isinstance(block, TextBlock) and "<appshot" in block.text:
                    holders.append((block, "block"))
                elif isinstance(block, ToolResultBlock) and not isinstance(block.content, str):
                    holders.extend(
                        (b, "block")
                        for b in block.content
                        if isinstance(b, TextBlock) and "<appshot" in b.text
                    )

        def text_of(holder: tuple[Any, str]) -> str:
            obj, kind = holder
            return obj.content if kind == "msg" else obj.text

        counts = [len(_APPSHOT_BLOCK_RE.findall(text_of(h))) for h in holders]
        total = sum(counts)
        stale = max(0, total - max(0, int(keep_recent)))
        if stale == 0:
            return 0

        pruned = 0
        seen = 0
        for holder, count in zip(holders, counts):
            if seen >= stale:
                break
            first_index = seen
            seen += count
            text = text_of(holder)

            def replace(match: re.Match[str]) -> str:
                nonlocal pruned, first_index
                index = first_index
                first_index += 1
                body = match.group(2)
                if index >= stale or len(body) < min_chars:
                    return match.group(0)
                pruned += 1
                head = _APPSHOT_STATUS_RE.sub('text-status="removed"', match.group(1))
                return (
                    f"{head}\n[The text of this appshot ({len(body):,} characters) was removed "
                    "from history to save context. Capture the window again for its current "
                    "content.]\n</appshot>"
                )

            new_text = _APPSHOT_BLOCK_RE.sub(replace, text)
            if new_text != text:
                obj, kind = holder
                if kind == "msg":
                    obj.content = new_text
                else:
                    obj.text = new_text

        if pruned > 0:
            logger.info("Removed the text of %d old appshot(s)", pruned)
        return pruned

    def prune_old_tool_result_images(
        self,
        keep_recent: int = KEEP_RECENT_COMPUTER_IMAGES,
        hard_limit: int = MAX_REQUEST_IMAGES_SAFETY,
        batch: int = 0,
    ) -> ImagePruneResult:
        """
        Remove old computer-use screenshots from model history.

        Computer-control tools can capture hundreds of frames in a long
        session. The UI and frame dump still retain those observations, but
        provider requests should only carry the latest few images. Older
        image blocks are replaced by a text marker inside the same tool_result
        message so tool-use/result adjacency stays valid.

        ``batch`` lets screenshots pile up to ``keep_recent + batch`` before
        anything is dropped, then drops back to ``keep_recent`` in one pass.
        Each prune rewrites history, so fewer, larger prunes keep the prompt
        cache warm (see ``SCREENSHOT_PRUNE_BATCH``). The hard limit still
        applies on every call.
        """
        keep_recent = max(0, int(keep_recent))
        hard_limit = max(1, int(hard_limit))
        batch = max(0, int(batch))

        tool_name_by_id: dict[str, str] = {}
        for entry in self._entries:
            msg = entry.message
            if msg is None or not msg.tool_calls:
                continue
            for call in msg.tool_calls:
                tool_name_by_id[call.id] = call.name

        image_refs: list[tuple[int, int]] = []
        prunable_refs: list[tuple[int, int]] = []
        for entry_index, entry in enumerate(self._entries):
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            tool_name = tool_name_by_id.get(msg.tool_call_id or "")
            for block_index, block in enumerate(msg.content):
                if not isinstance(block, ImageBlock):
                    continue
                image_refs.append((entry_index, block_index))
                if (
                    msg.role == "tool_result"
                    and (tool_name in COMPUTER_IMAGE_TOOL_NAMES or tool_name is None)
                ):
                    prunable_refs.append((entry_index, block_index))

        images_before = len(image_refs)
        tool_images_before = len(prunable_refs)
        if tool_images_before == 0:
            return ImagePruneResult(
                images_before=images_before,
                images_after=images_before,
                tool_result_images_before=0,
                tool_result_images_after=0,
                kept_recent=keep_recent,
                hard_limit=hard_limit,
            )

        non_prunable_images = images_before - tool_images_before
        allowed_by_hard_limit = max(0, hard_limit - non_prunable_images)
        actual_keep = min(keep_recent, allowed_by_hard_limit, tool_images_before)
        prune_above = min(keep_recent + batch, allowed_by_hard_limit)

        if tool_images_before <= prune_above and images_before <= hard_limit:
            return ImagePruneResult(
                images_before=images_before,
                images_after=images_before,
                tool_result_images_before=tool_images_before,
                tool_result_images_after=tool_images_before,
                kept_recent=actual_keep,
                hard_limit=hard_limit,
            )

        refs_to_keep = set(prunable_refs[-actual_keep:]) if actual_keep > 0 else set()
        refs_to_prune = set(prunable_refs) - refs_to_keep
        if not refs_to_prune:
            return ImagePruneResult(
                images_before=images_before,
                images_after=images_before,
                tool_result_images_before=tool_images_before,
                tool_result_images_after=tool_images_before,
                kept_recent=actual_keep,
                hard_limit=hard_limit,
            )

        omitted_images = 0
        modified_messages = 0
        affected_entries = {entry_index for entry_index, _ in refs_to_prune}
        for entry_index in sorted(affected_entries):
            entry = self._entries[entry_index]
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            new_blocks: list[ContentBlock] = []
            removed_here = 0
            for block_index, block in enumerate(msg.content):
                if (entry_index, block_index) in refs_to_prune and isinstance(block, ImageBlock):
                    removed_here += 1
                    continue
                new_blocks.append(block)
            if removed_here == 0:
                continue
            omitted_images += removed_here
            modified_messages += 1
            new_blocks.append(TextBlock(text=(
                f"\n\n[{removed_here} older screenshot image"
                f"{'s' if removed_here != 1 else ''} omitted from model history. "
                f"The latest {actual_keep} screenshot image"
                f"{'s' if actual_keep != 1 else ''} remain visible to the model; "
                "take a fresh screenshot if visual state has changed.]"
            )))
            msg.content = new_blocks

        images_after = images_before - omitted_images
        tool_images_after = tool_images_before - omitted_images
        if omitted_images > 0:
            logger.info(
                "Pruned %d old screenshot image block(s): %d -> %d images",
                omitted_images,
                images_before,
                images_after,
            )

        return ImagePruneResult(
            images_before=images_before,
            images_after=images_after,
            tool_result_images_before=tool_images_before,
            tool_result_images_after=tool_images_after,
            omitted_images=omitted_images,
            modified_messages=modified_messages,
            kept_recent=actual_keep,
            hard_limit=hard_limit,
        )

    def prune_oversized_images(self, max_bytes: int) -> ImagePruneResult:
        """Replace any base64 image block whose payload exceeds ``max_bytes``.

        Anthropic enforces a hard 5 MB per-image limit independent of
        context-window usage; OpenAI's vision endpoints have a similar
        20 MB cap. When the provider rejects a request for this reason,
        summarization cannot help (the offending image is typically in
        the recent-tail that summarization preserves verbatim). The
        targeted fix is to swap the oversized block for a small text
        marker so tool_use/tool_result adjacency and message ordering
        stay intact.

        The byte estimate uses the raw base64-encoded length, which
        slightly overestimates the binary size — that's what the
        provider sees on the wire, so it's the right number to compare.
        """
        max_bytes = max(1024, int(max_bytes))

        image_refs: list[tuple[int, int, int]] = []  # (entry, block, bytes)
        for entry_index, entry in enumerate(self._entries):
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            for block_index, block in enumerate(msg.content):
                if not isinstance(block, ImageBlock):
                    continue
                if block.source_type != "base64" or not block.data:
                    continue
                size = len(block.data)
                if size > max_bytes:
                    image_refs.append((entry_index, block_index, size))

        # Count total images across the transcript so the stats line up
        # with prune_old_tool_result_images for downstream telemetry.
        total_images = 0
        for entry in self._entries:
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            for block in msg.content:
                if isinstance(block, ImageBlock):
                    total_images += 1

        if not image_refs:
            return ImagePruneResult(
                images_before=total_images,
                images_after=total_images,
                tool_result_images_before=0,
                tool_result_images_after=0,
                kept_recent=0,
                hard_limit=max_bytes,
            )

        affected = {entry_index for entry_index, _, _ in image_refs}
        omitted = 0
        modified = 0
        target_set = {(e, b) for (e, b, _) in image_refs}
        for entry_index in sorted(affected):
            entry = self._entries[entry_index]
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            new_blocks: list[ContentBlock] = []
            removed_here_sizes: list[int] = []
            for block_index, block in enumerate(msg.content):
                if (
                    (entry_index, block_index) in target_set
                    and isinstance(block, ImageBlock)
                ):
                    # Record approximate raw byte size for the marker.
                    size = (len(block.data) * 3) // 4
                    removed_here_sizes.append(size)
                    continue
                new_blocks.append(block)
            if not removed_here_sizes:
                continue
            omitted += len(removed_here_sizes)
            modified += 1
            total_mb = sum(removed_here_sizes) / (1024 * 1024)
            limit_mb = max_bytes / (1024 * 1024)
            new_blocks.append(TextBlock(text=(
                f"\n\n[{len(removed_here_sizes)} image"
                f"{'s' if len(removed_here_sizes) != 1 else ''} omitted from "
                f"model history: total {total_mb:.1f} MB exceeded the "
                f"{limit_mb:.1f} MB per-image API limit. Take a fresh "
                "screenshot or re-attach a smaller version if needed.]"
            )))
            msg.content = new_blocks

        logger.info(
            "Pruned %d oversized image block(s) (> %d bytes each)",
            omitted, max_bytes,
        )

        return ImagePruneResult(
            images_before=total_images,
            images_after=total_images - omitted,
            tool_result_images_before=omitted,
            tool_result_images_after=0,
            omitted_images=omitted,
            modified_messages=modified,
            kept_recent=0,
            hard_limit=max_bytes,
        )

    def prune_cumulative_image_payload(
        self,
        target_bytes: int,
    ) -> ImagePruneResult:
        """Replace OLDEST image blocks until cumulative base64 bytes
        across the transcript drop under ``target_bytes``.

        Distinct from ``prune_oversized_images`` — that method handles
        the per-image API limit (Anthropic's 5 MiB inline cap). This
        method handles the CUMULATIVE failure mode where every image
        is individually fine but the request body's total inline
        content blows the endpoint's payload cap. The two paths
        compose: per-image first (drops 6 MiB monsters), cumulative
        second (drops oldest 2 MiB images when many of them stack).

        Walks both direct ``msg.content`` ImageBlocks and ImageBlocks
        nested inside ``ToolResultBlock.content`` (browser screenshots,
        view_image results, etc.). Walks oldest entry → newest; stops
        as soon as cumulative bytes are under target. That preserves
        the most recent images — usually what the agent is actively
        working with — and drops the long tail.

        Each elided block is replaced with a small TextBlock marker
        so message ordering + tool_use/tool_result adjacency stay
        intact (Anthropic 400s on orphaned tool blocks).
        """
        target_bytes = max(64 * 1024, int(target_bytes))

        # Collect all image blocks in transcript order, with their
        # location so we can mutate in place.
        collected: list[tuple[int, list, int, ImageBlock, int]] = []

        def _walk_blocks(entry_index: int, container: list) -> None:
            for block_index, block in enumerate(container):
                if (
                    isinstance(block, ImageBlock)
                    and block.source_type == "base64"
                    and block.data
                ):
                    collected.append(
                        (entry_index, container, block_index, block, len(block.data))
                    )
                    continue
                # Nest into ToolResultBlock.content for tool-result-
                # carried images (browser_screenshot, view_image, etc.).
                if isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                    _walk_blocks(entry_index, block.content)

        for entry_index, entry in enumerate(self._entries):
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            if isinstance(msg.content, list):
                _walk_blocks(entry_index, msg.content)

        total_images = len(collected)
        if total_images == 0:
            return ImagePruneResult(
                images_before=0,
                images_after=0,
                tool_result_images_before=0,
                tool_result_images_after=0,
                kept_recent=0,
                hard_limit=target_bytes,
            )

        cumulative = sum(item[4] for item in collected)
        if cumulative <= target_bytes:
            return ImagePruneResult(
                images_before=total_images,
                images_after=total_images,
                tool_result_images_before=0,
                tool_result_images_after=0,
                kept_recent=total_images,
                hard_limit=target_bytes,
            )

        elided = 0
        remaining = cumulative
        for entry_index, container, idx, block, size in collected:
            if remaining <= target_bytes:
                break
            placeholder = TextBlock(
                text=(
                    "[image elided to fit request payload — was "
                    f"{block.media_type}, {size // 1024} KiB base64. "
                    "If you still need this image, ask the user to "
                    "re-attach or call view_image with the original ref.]"
                )
            )
            container[idx] = placeholder
            elided += 1
            remaining -= size

        logger.info(
            "Pruned %d cumulative image block(s) (was %d MiB → %d MiB, "
            "target %d MiB)",
            elided,
            cumulative // (1024 * 1024),
            remaining // (1024 * 1024),
            target_bytes // (1024 * 1024),
        )

        return ImagePruneResult(
            images_before=total_images,
            images_after=total_images - elided,
            tool_result_images_before=elided,
            tool_result_images_after=0,
            kept_recent=total_images - elided,
            hard_limit=target_bytes,
        )

    def cumulative_image_bytes(self) -> int:
        """Total base64 bytes across all ImageBlocks in the transcript.
        Used by the compaction gate to decide whether image-heavy slices
        warrant summarization even when text is thin.
        """
        total = 0

        def _walk(container: list) -> None:
            nonlocal total
            for block in container:
                if (
                    isinstance(block, ImageBlock)
                    and block.source_type == "base64"
                    and block.data
                ):
                    total += len(block.data)
                    continue
                if isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                    _walk(block.content)

        for entry in self._entries:
            msg = entry.message
            if msg is None or isinstance(msg.content, str):
                continue
            if isinstance(msg.content, list):
                _walk(msg.content)
        return total

    def count_images(self) -> int:
        """Image blocks a request built from this history carries, nested
        tool-result images included — the count the provider's many-image
        rule is applied to."""
        count = 0

        def _walk(container: list) -> None:
            nonlocal count
            for block in container:
                if isinstance(block, ImageBlock):
                    count += 1
                elif isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                    _walk(block.content)

        for entry in self._entries:
            msg = entry.message
            if msg is not None and isinstance(msg.content, list):
                _walk(msg.content)
        return count

    def fit_images_to_dim(self, max_dim: int) -> ImageFitResult:
        """Shrink, in place, every base64 image with a side over ``max_dim``.

        An oversize image that can't be re-encoded is swapped for a text
        marker instead: it would be rejected on every request, so keeping it
        bricks the session. Images whose size can't be read, and URL images,
        are left alone.
        """
        from engine.image_fit import image_size, shrink_image

        max_dim = max(1, int(max_dim))
        result = ImageFitResult(max_dim=max_dim, image_count=self.count_images())

        def _fit(container: list) -> list | None:
            new_blocks: list = []
            touched = False
            for block in container:
                if isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                    nested = _fit(block.content)
                    if nested is not None:
                        block.content = nested
                    new_blocks.append(block)
                    continue
                size = (
                    image_size(block.data)
                    if isinstance(block, ImageBlock)
                    and block.source_type == "base64"
                    and block.data
                    else None
                )
                if size is None or max(size) <= max_dim:
                    new_blocks.append(block)
                    continue
                touched = True
                shrunk = shrink_image(block.data, block.media_type, max_dim)
                if shrunk is not None:
                    block.data, block.media_type = shrunk
                    new_blocks.append(block)
                    result.resized += 1
                else:
                    new_blocks.append(TextBlock(text=(
                        f"[image omitted from model history: {size[0]}x{size[1]}px "
                        f"is over the {max_dim}px per-side limit and could not "
                        "be resized]"
                    )))
                    result.omitted += 1
            return new_blocks if touched else None

        for entry in self._entries:
            msg = entry.message
            if msg is None or not isinstance(msg.content, list):
                continue
            fitted = _fit(msg.content)
            if fitted is not None:
                msg.content = fitted

        if result.changed:
            logger.info(
                "Fit history images to %dpx per side: %d resized, %d omitted (%d images)",
                max_dim, result.resized, result.omitted, result.image_count,
            )
        return result

    def fit_images_for_request(self) -> ImageFitResult:
        """Shrink history images to the per-side cap the provider enforces for
        a request carrying this many images (2000px past 20 images)."""
        from engine.image_fit import request_image_dim_limit

        return self.fit_images_to_dim(request_image_dim_limit(self.count_images()))

    def omit_images(self, note: str) -> int:
        """Swap every image in history for a text marker carrying ``note``.
        The last resort when the provider rejects images for a reason no
        guard recognizes. Returns how many images were removed."""
        omitted = 0

        def _strip(container: list) -> list:
            nonlocal omitted
            out: list = []
            for block in container:
                if isinstance(block, ImageBlock):
                    omitted += 1
                    out.append(TextBlock(text=f"[image omitted from model history: {note}]"))
                    continue
                if isinstance(block, ToolResultBlock) and isinstance(block.content, list):
                    block.content = _strip(block.content)
                out.append(block)
            return out

        for entry in self._entries:
            msg = entry.message
            if msg is not None and isinstance(msg.content, list):
                msg.content = _strip(msg.content)
        return omitted

    def set_entry_pinned(self, entry_id: str, pinned: bool) -> bool:
        """Toggle the compaction_excluded flag on a single entry.

        Returns True if an entry was found and updated, False if no
        entry matched ``entry_id``. Pinning a message tells the
        compactor to keep it verbatim across every future summary (F1).
        """
        for entry in self._entries:
            if entry.id == entry_id:
                entry.compaction_excluded = bool(pinned)
                return True
        return False

    def clear(self) -> None:
        """Clear all entries."""
        self._entries.clear()
        self._head_id = None

    def __len__(self) -> int:
        return len(self._entries)

    def to_dict(self) -> dict[str, Any]:
        """Serialize transcript state for persistence."""
        return {
            "entries": [e.to_dict() for e in self._entries],
            "head_id": self._head_id,
        }

    @classmethod
    def from_dict(
        cls,
        d: dict[str, Any],
        max_entries: int = MAX_SESSION_EVENTS,
    ) -> "TranscriptManager":
        """Restore transcript from a dict produced by to_dict()."""
        tm = cls(max_entries=max_entries)
        for entry_d in d.get("entries", []):
            tm._entries.append(TranscriptEntry.from_dict(entry_d))
        tm._head_id = d.get("head_id")
        return tm


# ============================================================================
# Session
# ============================================================================


@dataclass
class Session:
    """
    Complete session state.

    A session represents a single conversation with an agent,
    including the transcript, system prompt, available tools,
    and metadata.
    """

    id: str
    """Unique session identifier."""

    transcript: TranscriptManager
    """Conversation history."""

    system_prompt: str
    """System prompt for this session."""

    tools: list[Tool] = field(default_factory=list)
    """Available tools for this session."""

    created_at: float = field(default_factory=time.time)
    """When this session was created."""

    last_activity: float = field(default_factory=time.time)
    """Last activity timestamp."""

    compaction_count: int = 0
    """Number of times this session has been compacted."""

    tool_tokens: int = 0
    """Estimated tokens used by tool definitions in the API payload."""

    metadata: dict[str, Any] = field(default_factory=dict)
    """Arbitrary session metadata."""

    @classmethod
    def create(
        cls,
        system_prompt: str = "",
        tools: list[Tool] | None = None,
        session_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        on_message_appended: Callable[[Message], None] | None = None,
    ) -> Session:
        """Create a new session.

        ``on_message_appended`` lets callers persist every message to a
        durable log outside the engine transcript — used by the bridge
        to write ``raw_messages.jsonl`` so the original conversation is
        preserved even after compaction truncates the live transcript.
        """
        return cls(
            id=session_id or str(uuid.uuid4()),
            transcript=TranscriptManager(on_append=on_message_appended),
            system_prompt=system_prompt,
            tools=tools or [],
            metadata=metadata or {},
        )

    def touch(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = time.time()

    def add_user_message(self, content: str | list[ContentBlock]) -> str:
        """Add a user message to the transcript."""
        self.touch()
        return self.transcript.append_message(Message(role="user", content=content))

    def add_assistant_message(
        self,
        content: str,
        tool_calls: list[ToolCall] | None = None,
        thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> str:
        """Add an assistant message to the transcript."""
        self.touch()
        return self.transcript.append_message(
            Message(
                role="assistant",
                content=content,
                tool_calls=tool_calls,
                thinking_blocks=thinking_blocks,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read_tokens,
                cache_write_tokens=cache_write_tokens,
            )
        )

    def add_tool_result(
        self,
        call_id: str,
        content: str | list[ContentBlock],
        is_error: bool = False,
    ) -> str:
        """Add a tool result to the transcript."""
        self.touch()
        return self.transcript.append_message(
            Message(
                role="tool_result",
                content=content,
                tool_call_id=call_id,
            )
        )

    def get_messages(self) -> list[Message]:
        """Get the conversation history as messages."""
        return self.transcript.get_messages()

    def estimate_tokens(self) -> int:
        """Estimate total token cost for the session."""
        system_tokens = count_tokens(self.system_prompt)
        return system_tokens + self.transcript.estimate_tokens() + self.tool_tokens

    # ── Transcript persistence ───────────────────────────────────────

    def serialize_transcript(self) -> dict[str, Any]:
        """Serialize the transcript and session metadata for disk persistence.

        Returns a provider-agnostic dict that can be JSON-encoded. Does NOT
        include tools (those are reconstructed from the registry on resume)
        or the system prompt (regenerated from the workspace/model config).
        """
        return {
            "version": 1,
            "session_id": self.id,
            "created_at": self.created_at,
            "last_activity": self.last_activity,
            "compaction_count": self.compaction_count,
            "tool_tokens": self.tool_tokens,
            # A COPY. restore_transcript assigns this dict straight onto the
            # restored session, so handing out the live reference means a
            # session restored from a snapshot shares its metadata with the
            # session the snapshot came from — and any write by one silently
            # rewrites the other's model id, reasoning level and project dir.
            "metadata": dict(self.metadata),
            "transcript": self.transcript.to_dict(),
        }

    def restore_transcript(self, data: dict[str, Any]) -> None:
        """Restore transcript state from a dict produced by serialize_transcript().

        Replaces the current (empty) transcript with the persisted one.
        The session must already have its system_prompt and tools set
        (those are NOT part of the serialized transcript).
        """
        if data.get("version") != 1:
            raise ValueError(f"Unsupported transcript version: {data.get('version')}")
        self.created_at = data.get("created_at", self.created_at)
        self.last_activity = data.get("last_activity", self.last_activity)
        self.compaction_count = data.get("compaction_count", 0)
        self.tool_tokens = data.get("tool_tokens", self.tool_tokens)
        # Copy on the way IN as well as on the way out. Restoring is how two
        # sessions come to share a metadata dict, and the restoring session
        # then stamps its own identity into it — so a shared reference here
        # rewrites the source session's model, agent type and project dir.
        restored_metadata = data.get("metadata")
        self.metadata = dict(restored_metadata) if isinstance(restored_metadata, dict) else {}
        transcript_d = data.get("transcript")
        if transcript_d:
            # The restored transcript keeps the append callback: without it,
            # nothing appended after a restart reached raw_messages.jsonl.
            on_append = self.transcript.on_append
            self.transcript = TranscriptManager.from_dict(transcript_d)
            self.transcript.on_append = on_append

    def strip_thinking_blocks(self) -> int:
        """Remove all thinking/redacted_thinking blocks from the transcript.

        Used when resuming a session with a different provider — thinking
        signatures are provider-specific and won't validate cross-provider.

        Returns the number of entries modified.
        """
        modified = 0
        for entry in self.transcript._entries:
            if entry.message and entry.message.thinking_blocks:
                entry.message.thinking_blocks = None
                modified += 1
        return modified
