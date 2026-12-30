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
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from engine.constants import (
    KEEP_RECENT_COMPUTER_IMAGES,
    MAX_SESSION_EVENTS,
    MAX_REQUEST_IMAGES_SAFETY,
    MESSAGE_TOKEN_OVERHEAD,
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

# How Claude bills an image: one token per 28x28 patch, after it is scaled down
# to 2,576 px on the long edge and 4,784 patches. Within 7% of the API's count
# on a chat full of images, and close to OpenAI's.
_IMAGE_PATCH_PX = 28
_IMAGE_LONG_EDGE_PX = 2576
_IMAGE_MAX_TOKENS = 4_784
_IMAGE_UNKNOWN_TOKENS = 1_600


def _note_id(compaction: "TranscriptEntry") -> str:
    return f"note-{compaction.id}"


def estimate_image_tokens(image: ImageBlock, most: int | None = None) -> int:
    """About what ``image`` adds to a request; ``most`` is the provider's cap."""
    size = image.dimensions()
    if size is None:
        tokens = _IMAGE_UNKNOWN_TOKENS
    else:
        scale = min(1.0, _IMAGE_LONG_EDGE_PX / max(*size, 1))
        across, down = (max(1, -(-int(side * scale) // _IMAGE_PATCH_PX)) for side in size)
        tokens = min(across * down, _IMAGE_MAX_TOKENS)
    return min(tokens, most) if most else tokens


def estimate_message_tokens(message: Message, max_image_tokens: int | None = None) -> int:
    """The tokenizer's count of what ``message`` puts into a request: its text,
    its images, the name and arguments of each tool it calls, and its thinking.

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
            if isinstance(block, ImageBlock):
                tokens += estimate_image_tokens(block, max_image_tokens)
            elif hasattr(block, "text"):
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

    compaction_block: dict[str, Any] | None = None
    """On a compaction entry: the summary as Claude's API wrote and signed it,
    when it did. Claude reads this in place of ``compaction_summary``, and it
    keeps the thinking in the steps after it valid."""

    carried: dict[str, Any] | None = None
    """On a compaction entry: what code carried over (see engine.carry)."""

    note: str | None = None
    """On a compaction entry: what was carried over, as text for the model. It
    also gets an entry of its own (see TranscriptManager.place_note)."""

    is_note: bool = False
    """True on that entry: the runtime wrote it, so no view of the chat shows
    it as the user's."""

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
        for name in ("compaction_block", "carried", "note", "is_note"):
            if value := getattr(self, name):
                d[name] = value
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
            compaction_block=d.get("compaction_block"),
            carried=d.get("carried"),
            note=d.get("note"),
            is_note=bool(d.get("is_note", False)),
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
        self.max_image_tokens: int | None = None
        """The most one image costs on the session's provider (the runner sets
        it), for the size estimate."""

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
        *,
        block: dict[str, Any] | None = None,
        carried: dict[str, Any] | None = None,
        note: str | None = None,
    ) -> str:
        """
        Record a compaction event and remove summarized entries.

        This replaces old entries (before first_kept_id) with a compaction
        summary, keeping only recent entries. ``note`` goes after the entries
        kept (see ``place_note``).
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
            compaction_block=block,
            carried=carried,
            note=note,
        )

        self._entries = [compaction_entry] + kept_entries
        self._head_id = self._entries[-1].id if self._entries else entry_id

        logger.info(
            f"Compaction complete: {tokens_before} -> {tokens_after} tokens, "
            f"{entries_removed} entries summarized, {len(kept_entries)} entries kept"
        )
        self.place_note()

        return entry_id

    def _unplaced_note(self) -> int | None:
        """The index of the newest compaction entry, when its note has no
        entry yet (or lost it: the user went back to a message before it)."""
        for i in range(len(self._entries) - 1, -1, -1):
            entry = self._entries[i]
            if entry.is_compaction:
                placed = any(e.id == _note_id(entry) for e in self._entries[i + 1:])
                return None if placed or not entry.note else i
        return None

    def place_note(self) -> bool:
        """Put the newest compaction's note after the model's last step, before
        any user message that waits for a reply. True when it did.

        Not while a tool call of that step has no result yet (the agent asked
        for the compaction, and its result comes after it): the runner calls
        this again before each request.
        """
        at = self._unplaced_note()
        if at is None:
            return False
        spot = at + 1
        open_calls: set[str] = set()
        for i in range(at + 1, len(self._entries)):
            message = self._entries[i].message
            if message is None:
                continue
            if message.role == "assistant":
                open_calls = {call.id for call in message.tool_calls or ()}
                spot = i + 1
            elif message.role == "tool_result":
                open_calls.discard(message.tool_call_id or "")
                spot = i + 1
        if open_calls:
            return False
        before = self._entries[spot - 1]
        self._entries.insert(spot, TranscriptEntry(
            id=_note_id(self._entries[at]),
            message=Message(role="user", content=self._entries[at].note or ""),
            # Its neighbour's time: a message is found by its stamp, and the
            # note must not come between a stamp and its message.
            timestamp=before.timestamp,
            parent_id=before.id,
            is_note=True,
        ))
        self._head_id = self._entries[-1].id
        return True

    def get_messages(self) -> list[Message]:
        """Get current transcript as a message list."""
        messages: list[Message] = []
        last_compaction_summary: str | None = None
        block: dict[str, Any] | None = None

        for entry in self._entries:
            if entry.is_compaction:
                last_compaction_summary = entry.compaction_summary
                block = entry.compaction_block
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
                            compaction_block=block,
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
                total_tokens += estimate_message_tokens(entry.message, self.max_image_tokens)
            elif entry.compaction_summary:
                total_tokens += count_tokens(entry.compaction_summary)
        at = self._unplaced_note()
        if at is not None:
            total_tokens += count_tokens(self._entries[at].note or "")
        return total_tokens

    def prune_old_tool_result_images(
        self,
        keep_recent: int = KEEP_RECENT_COMPUTER_IMAGES,
        hard_limit: int = MAX_REQUEST_IMAGES_SAFETY,
    ) -> ImagePruneResult:
        """
        Remove all but the newest ``keep_recent`` computer-use screenshots from
        model history, once it holds more than ``hard_limit`` images.

        For a request the provider refused, or would refuse, for its images. It
        rewrites history, so it is not a way to save tokens: a compaction is.
        Each one is replaced by a text marker inside the same tool_result
        message, so tool-use/result adjacency stays valid.
        """
        keep_recent = max(0, int(keep_recent))
        hard_limit = max(1, int(hard_limit))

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

        if tool_images_before <= allowed_by_hard_limit and images_before <= hard_limit:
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
        counts: Callable[[ImageBlock], bool] | None = None,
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

        ``counts`` picks the images that take up the payload (all, by
        default); the others are neither measured nor taken out.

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
                    and (counts is None or counts(block))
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

    def cumulative_image_bytes(self, counts: Callable[[ImageBlock], bool] | None = None) -> int:
        """Base64 bytes of the images in the transcript, or of those ``counts``
        picks. The compaction gate measures with it what a request carries."""
        total = 0

        def _walk(container: list) -> None:
            nonlocal total
            for block in container:
                if (
                    isinstance(block, ImageBlock)
                    and block.source_type == "base64"
                    and block.data
                    and (counts is None or counts(block))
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
