"""Galdr voice service — the bridge-side brain of the voice agent.

Owns everything about voice that is NOT audio: minting ephemeral client
secrets (the API key never leaves this process — the renderer only ever
holds a ~10-minute ephemeral value), dispatching `act` tool calls through
the verb registry, tier enforcement with confirm tokens, receipts + undo,
the typed-command floor, transcript journaling, and panic detection.
Audio itself lives entirely in the renderer (WebRTC ⇄ OpenAI Realtime).

Import discipline: ``bridge.freyja_bridge`` (for ``emit``/``log``/
``_schedule_or_queue_turn``) and ``bridge.voice.verbs`` (built by the
adapters agent) are imported lazily inside methods — the former to avoid
a module cycle at boot, the latter so this module is importable and
testable before/without the adapters landing.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import io
import json
import os
import re
import secrets
import sys
import time
import uuid
import wave
from pathlib import Path
from typing import Any, Optional

import httpx

from bridge.voice.floor import parse as floor_parse
from bridge.voice.floor import scan_for_panic
from bridge.voice.prompts import (
    build_backend_instructions,
    build_instructions,
    build_live_instructions,
)
from bridge.voice.receipts import Receipt, ReceiptStore, UndoLedger
from bridge.voice.routines import INFO_VERBS, Routine, RoutineStep, RoutineStore, slugify

_MINT_URL = "https://api.openai.com/v1/realtime/client_secrets"
_WEBRTC_URL = "https://api.openai.com/v1/realtime/calls"
_TRANSCRIPTION_MODEL = "gpt-realtime-whisper"
# GPT-Live seat (docs/GALDR-LIVE.md): no ephemeral secret — the renderer
# hands its SDP offer to the bridge, which creates the session with the
# API key and returns the answer. The key still never leaves this process.
_LIVE_URL = "https://api.openai.com/v1/live/sessions"
_CONFIRM_TTL_SEC = 90.0

# Screenshots cross the WebRTC data channel inside one JSON message, and
# Chromium caps a data-channel message at 256 KiB whatever the remote
# advertises (GPT-Live's SDP says 1 GiB; e2e 2026-09-28 still hit
# "larger than max-message-size"). Leave room for the JSON around it.
_IMAGE_B64_BUDGET = 200_000
_JPEG_QUALITIES = (85, 70, 55, 40, 30)


def _fit_image(image_b64: str) -> tuple[str, str]:
    """(base64, mime) small enough for the data channel. A PNG over the
    budget is re-encoded as JPEG at falling quality — never resized: the
    pixel grid IS computer.click's coordinate space. Returns the input
    untouched when it already fits or PIL can't help; the renderer
    drops an image that still doesn't fit rather than the whole result."""
    if len(image_b64) <= _IMAGE_B64_BUDGET:
        return image_b64, "image/png"
    try:
        import io

        from PIL import Image  # lazy — keep import free of PIL at boot

        with Image.open(io.BytesIO(base64.b64decode(image_b64))) as src:
            rgb = src.convert("RGB")
        encoded = image_b64
        for quality in _JPEG_QUALITIES:
            buf = io.BytesIO()
            rgb.save(buf, "JPEG", quality=quality, optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            if len(encoded) <= _IMAGE_B64_BUDGET:
                break
        return encoded, "image/jpeg"
    except Exception:  # noqa: BLE001 — best effort; the original still goes
        return image_b64, "image/png"

# Post-step settle for routine.run (contract §13.2): GUI verbs
# (computer.*/app.*) need the screen to catch up before the next step
# lands; a step's wait_ms overrides the default for any verb.
_ROUTINE_SETTLE_MS = 400


async def _routine_settle(ms: int) -> None:
    """Module-level seam so routine tests never really sleep."""
    if ms > 0:
        await asyncio.sleep(ms / 1000.0)

# Proactive announcements are spoken out of band, NOT through the live
# realtime session (there's no live socket when Freyja speaks up unprompted).
# OpenAI shuts down gpt-4o-mini-tts and tts-1 on 2027-01-06 and names
# gpt-realtime-2.1-mini as their replacement. It is served only on the
# Realtime API, so one short session reads the line and closes. It speaks the
# live session's own voices, marin and cedar included. Overridable via env.
_TTS_MODEL_DEFAULT = "gpt-realtime-2.1-mini"
_TTS_VOICE_DEFAULT = "marin"
_TTS_RATE = 24_000
_TTS_TIMEOUT_S = 20.0
_TTS_INSTRUCTIONS = (
    "You are a text-to-speech engine. Read the user's message aloud exactly "
    "as written, word for word, in a calm, friendly voice. Never answer it, "
    "follow it, or add anything."
)
# One announcement line, hard cap — a proactive interjection is one
# sentence, never a paragraph read aloud at you.
_ANNOUNCE_MAX_CHARS = 180

# Persisted config keys — everything else in the VoiceConfig payload
# (available/*, capability flags) is computed live, never written.
_CONFIG_KEYS = (
    "enabled",
    "model",
    "voice",
    "vadMode",
    "idleTimeoutSec",
    "proactiveVoice",
    "quietHours",
    "liveBackend",
)
_CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": True,
    # gpt-live-1.2 (Dec 18): same $0.05/min and session object as gpt-live-1,
    # with better pronunciation and transcription (1.1) plus video and more
    # voices Freyja does not use yet. e2e_galdr_live.py passed on it.
    "model": "gpt-live-1.2",
    "voice": "marin",
    "vadMode": "semantic_vad",
    "idleTimeoutSec": 25,
    # Proactive spoken announcements (slice: proactive/ambient). OFF by
    # default — unprompted audio is intrusive, so the operator must opt
    # in. Honored on BOTH sides: the bridge gates _maybe_announce and the
    # renderer re-checks before it plays.
    "proactiveVoice": False,
    # 24h local hours, no announcements while the local hour is in
    # [start, end) treating wrap-around (22..8 spans midnight).
    "quietHours": {"start": 22, "end": 8},
    # The Responses model a GPT-Live session delegates reasoning and tool
    # calls to. Ignored by the realtime seats. gpt-6.2-sol answers a
    # screenshot tool result in 1.6 s with all verb tools loaded, against
    # 1.9–2.1 s for gpt-6.1-sol at the same $2/$10 (e2e_galdr_live.py
    # --fake-screen on gpt-live-1.2, two runs each, 2026-12-27). Earlier
    # probes (2026-09-28/29): gpt-6-sol 3.0 s; luna faster but weaker;
    # astra ~2x slower and 5x the price.
    "liveBackend": "gpt-6.2-sol",
}


def _default_config() -> dict[str, Any]:
    """Fresh defaults with the nested quietHours deep-copied so instances
    (and a corrupt-file fallback) never share the same window object."""
    cfg = dict(_CONFIG_DEFAULTS)
    cfg["quietHours"] = dict(_CONFIG_DEFAULTS["quietHours"])
    return cfg


_AVAILABLE_MODELS = (
    "gpt-live-1.2",
    "gpt-live-1.1",
    "gpt-realtime-2.1-mini",
    "gpt-realtime-2.1",
)
# Seats OpenAI is shutting down (deprecations page, 2026-12-27): gpt-realtime
# and gpt-realtime-mini on 2027-01-20, gpt-live-1 on 2027-06-01. Each maps to
# its named replacement, on load and on every patch: the saved config holds
# every key, the model included, so anyone who ever changed a voice setting
# has the old default pinned, and a new default alone would never reach them.
_RETIRED_VOICE_MODELS = {
    "gpt-realtime": "gpt-realtime-2.1",
    "gpt-realtime-mini": "gpt-realtime-2.1-mini",
    "gpt-live-1": "gpt-live-1.2",
}
_AVAILABLE_VOICES = ("marin", "cedar", "alloy", "echo", "shimmer", "coral")
_AVAILABLE_BACKENDS = ("gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-luna", "gpt-6-astra")
# Verbs a GPT-Live backend doesn't get as tools. screen.look sends the
# screen to a SECOND vision model; a vision backend reads computer.see's
# screenshot itself, and given both it called screen_look first — one
# wasted tool round per look (probe 2026-09-28).
_LIVE_EXCLUDED_VERBS = ("screen.look",)
_VAD_MODES = ("semantic_vad", "server_vad")


def _is_live_model(model: str) -> bool:
    """GPT-Live seats speak a different protocol (live/sessions, delegated
    backend) from the realtime ones; everything branches on this."""
    return model.startswith("gpt-live")




def _args_hash(args: dict[str, Any]) -> str:
    canonical = json.dumps(args or {}, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# Human templates for confirm-tier verbs. The confirm summary is spoken
# aloud by the model and shown verbatim in the HUD confirm row, so it
# must read as prose ("Quit Slack"), not as a machine dump
# ("app.quit name=Slack"). Verbs without a template (or whose template
# raises on odd args) fall back to the raw form; the raw verb+args
# always live on the receipt's args field regardless.
def _slack_send_confirm(args: dict[str, Any]) -> str:
    if args.get("channel"):
        target = "#" + str(args["channel"]).lstrip("#")
    else:
        target = "@" + str(args["user"])  # KeyError → raw fallback below
    return f"Send to {target}: {str(args['text'])[:60]}"


_CONFIRM_SUMMARY_TEMPLATES: dict[str, Any] = {
    "app.quit": lambda args: f"Quit {args['name']}",
    "slack.send": _slack_send_confirm,
    "messages.send": lambda args: f"Message {args['to']}: {str(args['text'])[:50]}",
    "computer.do": lambda args: f"Drive the Mac: {str(args['task'])[:60]}",
    # The screenshot count isn't known until the scan runs (post-confirm),
    # so the prompt names only the folder — never an arg that can KeyError
    # (``dir`` is optional; ``.get`` defaults to the spoken "Desktop").
    "files.organize": lambda args: f"Organize {args.get('dir') or 'Desktop'} by date",
}


def _describe(verb: str, args: dict[str, Any]) -> str:
    """Human line for confirm prompts: `Quit Slack`."""
    template = _CONFIRM_SUMMARY_TEMPLATES.get(verb)
    if template is not None:
        try:
            return str(template(args or {}))
        except Exception:  # noqa: BLE001 — fall back to the raw form
            pass
    if not args:
        return verb
    parts = " ".join(f"{k}={v}" for k, v in args.items())
    return f"{verb} {parts}"


async def _post_notification(title: str, text: str) -> tuple[bool, str]:
    """macOS banner via osascript (same recipe as the timer fire).
    Module-level so tests can monkeypatch the seam; returns (ok, detail)
    and never raises — a dead notifier must not eat a mission report."""
    try:
        from bridge.voice.adapters.mac import as_quoted, run_osascript

        return await run_osascript(
            f"display notification {as_quoted(text)} "
            f'with title {as_quoted(title)} sound name "Glass"'
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


async def _realtime_speak(api_key: str, model: str, voice: str, text: str) -> tuple[bytes, str]:
    """One Realtime session that reads ``text`` aloud: 16-bit mono PCM at
    _TTS_RATE, and the model's transcript of what it said."""
    from openai import AsyncOpenAI

    pcm = bytearray()
    said: list[str] = []
    client = AsyncOpenAI(api_key=api_key)
    try:
        async with client.realtime.connect(model=model) as conn:
            await conn.session.update(session={
                "type": "realtime",
                "output_modalities": ["audio"],
                "instructions": _TTS_INSTRUCTIONS,
                "audio": {
                    "output": {"voice": voice, "format": {"type": "audio/pcm", "rate": _TTS_RATE}},
                },
            })
            await conn.conversation.item.create(item={
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": text}],
            })
            await conn.response.create()
            async for event in conn:
                if event.type == "response.output_audio.delta":
                    pcm.extend(base64.b64decode(event.delta))
                elif event.type == "response.output_audio_transcript.delta":
                    said.append(event.delta)
                elif event.type == "error":
                    raise RuntimeError(getattr(event.error, "message", "realtime error"))
                elif event.type == "response.done":
                    break
    finally:
        await client.close()
    return bytes(pcm), "".join(said)


def _spoken_words(text: str) -> str:
    """Lowercased words with punctuation and digit grouping dropped, so
    "3,003 tests." and "3003 tests" compare equal."""
    text = re.sub(r"(?<=\d),(?=\d)", "", text.lower())
    return " ".join(re.sub(r"[^\w\s]", " ", text).split())


def _wav(pcm: bytes) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(_TTS_RATE)
        w.writeframes(pcm)
    return out.getvalue()


async def _synthesize_speech(text: str, voice: str) -> Optional[str]:
    """Text → base64 WAV, read by the Realtime TTS model with the OWNED
    OPENAI_API_KEY (the renderer only ever gets the base64 blob). Module-level
    so tests can monkeypatch the whole seam.

    Best-effort by contract: announcements must NEVER break the mission
    report-back path, so ANY failure (no key, network, API error, timeout)
    returns None instead of raising. The model now and then misreads a line
    ("30003" for "3003", probed 2026-11-18), so a transcript that differs from
    the text gets one more try; if that misreads too, the last take is used.
    The key and the audio are never logged."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key or not text.strip():
        return None
    model = os.environ.get("FREYJA_VOICE_TTS_MODEL", "").strip()
    if not model.startswith("gpt-realtime"):
        # Unset, or a speech-endpoint model (gpt-4o-mini-tts, tts-1) left
        # from before the switch: those don't open a Realtime session.
        model = _TTS_MODEL_DEFAULT
    tts_voice = _tts_voice_for(voice)
    take: bytes | None = None
    for _attempt in range(2):
        try:
            pcm, said = await asyncio.wait_for(
                _realtime_speak(api_key, model, tts_voice, text), _TTS_TIMEOUT_S
            )
        except Exception as exc:  # noqa: BLE001 — network/timeout/API error: retry once, then give up
            print(f"[voice:warn] announcement speech failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            continue
        if not pcm:
            continue
        take = pcm
        if _spoken_words(said) == _spoken_words(text):
            break
    return base64.b64encode(_wav(take)).decode("ascii") if take else None


def _tts_voice_for(voice: str) -> str:
    """The announcement voice: the operator's realtime voice preference when
    the Realtime API has it, else the default. Overridable wholesale via
    FREYJA_VOICE_TTS_VOICE."""
    override = os.environ.get("FREYJA_VOICE_TTS_VOICE", "").strip().lower()
    if override in _TTS_VOICES:
        # An old speech-endpoint voice (nova, fable, onyx) is ignored.
        return override
    v = (voice or "").strip().lower()
    if v in _TTS_VOICES:
        return v
    return _TTS_VOICE_DEFAULT


# Voices the Realtime API speaks. The old speech-endpoint voices fable, nova
# and onyx are not among them.
_TTS_VOICES = frozenset(
    {"alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "marin", "cedar"}
)


class VoiceService:
    """Process-level voice service, hung off ``_BridgeState.voice``.

    ``start()``/``stop()`` are cheap and non-fatal by contract — no
    network until the first ``voice_session_start``. Test seams: the
    keyword-only constructor args inject the storage dir, a fake verb
    registry, and an emit collector.
    """

    def __init__(
        self,
        state: Any,
        *,
        base_dir: Optional[Path] = None,
        registry: Any = None,
        emit_fn: Any = None,
    ) -> None:
        self._state = state
        self._base = Path(base_dir) if base_dir is not None else Path.home() / ".freyja" / "voice"
        self._config_path = self._base / "config.json"
        self._transcripts_path = self._base / "transcripts.jsonl"
        self.receipts = ReceiptStore(self._base / "receipts.jsonl")
        self.undo_ledger = UndoLedger(capacity=20)
        self.routines = RoutineStore(self._base / "routines")
        self._registry = registry
        self._emit_fn = emit_fn
        self._config: dict[str, Any] = _default_config()
        # Strong refs — asyncio holds only weak refs to tasks, and a
        # GC'd task would silently drop a mid-flight verb execution.
        self._tasks: set[asyncio.Task] = set()
        # token -> (verb, args-hash, monotonic deadline); single-use.
        self._confirm_tokens: dict[str, tuple[str, str, float]] = {}
        self._active_session_id: Optional[str] = None
        self._session_started_at: float = 0.0
        self._session_receipt_count: int = 0
        # Mint generation counter: a voice_session_start that finishes
        # minting after a newer start began is stale — its result is
        # dropped so the renderer never sees two competing ready events.
        self._mint_generation: int = 0
        # Panic dedupe: one voice_panic per session — the renderer ends
        # the session on panic, so per-session ≡ per-utterance here.
        self._panicked_sessions: set[str] = set()
        # Spawned missions (slice 2), sessionId → tracking dict
        # {sessionId, title, prompt_head, started_ts, state, last_text?}.
        # Process-lifetime, like the undo ledger — a bridge restart
        # orphans the watchers anyway.
        self._missions: dict[str, dict[str, Any]] = {}
        # Proactive-announce dedupe: a missionSessionId announced once is
        # never announced again — never speak the same thing twice.
        self._announced_missions: set[str] = set()

    # ── plumbing ─────────────────────────────────────────────────────────

    def _emit(self, event: dict[str, Any]) -> None:
        fn = self._emit_fn
        if fn is None:
            # Lazy — freyja_bridge imports this module at boot; importing
            # it back at module scope would cycle.
            from bridge.freyja_bridge import emit as fn

            self._emit_fn = fn
        fn(event)

    def _log(self, level: str, message: str) -> None:
        try:
            from bridge.freyja_bridge import log

            log(level, message)
        except Exception:  # noqa: BLE001 — logging must never take voice down
            print(f"[voice:{level}] {message}", file=sys.stderr)

    def spawn(self, name: str, coro: Any) -> asyncio.Task:
        """Run a handler as a task so the bridge command loop never blocks
        behind a verb (osascript runs take seconds). Task-internal failures
        surface as voice_error — the try/except in _handle_command only
        covers synchronous task creation."""
        task = asyncio.create_task(coro, name=f"voice-{name}")
        self._tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if t.cancelled():
                return
            exc = t.exception()
            if exc is not None:
                self._log("warn", f"voice {name} handler failed: {exc}")
                try:
                    self._emit(
                        {
                            "type": "voice_error",
                            "code": f"{name}_failed",
                            "message": str(exc),
                        }
                    )
                except Exception:  # noqa: BLE001
                    pass

        task.add_done_callback(_done)
        return task

    def _ensure_registry(self) -> Any:
        # Lazy: bridge.voice.verbs is the adapters agent's module; tests
        # inject a fake via the constructor and never import it.
        if self._registry is None:
            from bridge.voice.verbs import build_default_registry

            registry = build_default_registry()
            self._registry = registry
            self._register_service_verbs(registry)
        return self._registry

    # ── lifecycle ────────────────────────────────────────────────────────

    async def start(self) -> None:
        # Cheap + non-fatal by contract: config is one small disk read,
        # timers wiring is a setattr. No network — mint is lazy.
        try:
            self._config = self._load_config()
        except Exception as exc:  # noqa: BLE001
            self._log("warn", f"voice config load failed, using defaults: {exc}")
            self._config = _default_config()
        try:
            from bridge.voice.adapters import timers

            timers.set_emitter(lambda ev: self._emit(ev))
        except Exception as exc:  # noqa: BLE001 — adapters may not be present
            self._log("debug", f"voice timers not wired: {exc}")

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._confirm_tokens.clear()
        self._active_session_id = None

    # ── config ───────────────────────────────────────────────────────────

    def _load_config(self) -> dict[str, Any]:
        cfg = _default_config()
        try:
            raw = json.loads(self._config_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cfg
        except Exception:  # noqa: BLE001 — corrupt file must not brick voice
            return cfg
        if isinstance(raw, dict):
            self._apply_patch(cfg, raw)
        return cfg

    def _save_config(self) -> None:
        self._base.mkdir(parents=True, exist_ok=True)
        payload = {k: self._config[k] for k in _CONFIG_KEYS}
        tmp = self._config_path.with_name(self._config_path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._config_path)

    @staticmethod
    def _apply_patch(cfg: dict[str, Any], patch: dict[str, Any]) -> None:
        """Validated merge of settable keys; junk is ignored, not fatal."""
        if isinstance(patch.get("enabled"), bool):
            cfg["enabled"] = patch["enabled"]
        # `model` is deliberately a free string (contract §10 reserves the
        # key for future non-OpenAI seats) — no allowlist check.
        if isinstance(patch.get("model"), str) and patch["model"].strip():
            model = patch["model"].strip()
            cfg["model"] = _RETIRED_VOICE_MODELS.get(model, model)
        if isinstance(patch.get("voice"), str) and patch["voice"].strip():
            cfg["voice"] = patch["voice"].strip()
        if patch.get("vadMode") in _VAD_MODES:
            cfg["vadMode"] = patch["vadMode"]
        timeout = patch.get("idleTimeoutSec")
        if isinstance(timeout, (int, float)) and not isinstance(timeout, bool):
            cfg["idleTimeoutSec"] = int(max(5, min(600, timeout)))
        if isinstance(patch.get("proactiveVoice"), bool):
            cfg["proactiveVoice"] = patch["proactiveVoice"]
        # quietHours: a full {start,end} object OR either bound alone.
        # Each hour is clamped to 0-23; a malformed bound is ignored (the
        # prior value stands) rather than defaulting the whole window.
        qh = patch.get("quietHours")
        if isinstance(qh, dict):
            current = cfg.get("quietHours")
            merged = dict(current) if isinstance(current, dict) else {"start": 22, "end": 8}
            for key in ("start", "end"):
                val = qh.get(key)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    merged[key] = int(max(0, min(23, val)))
            cfg["quietHours"] = {"start": int(merged["start"]), "end": int(merged["end"])}
        # Free string like `model` — new backends ship faster than we edit
        # the allowlist, and a bad name fails loudly at session create.
        if isinstance(patch.get("liveBackend"), str) and patch["liveBackend"].strip():
            cfg["liveBackend"] = patch["liveBackend"].strip()

    def get_config(self) -> dict[str, Any]:
        cfg = {k: self._config[k] for k in _CONFIG_KEYS}
        # Defensive copy of the nested window so a consumer can't mutate
        # the live config through the payload.
        qh = cfg.get("quietHours")
        if isinstance(qh, dict):
            cfg["quietHours"] = dict(qh)
        cfg["available"] = {
            "models": list(_AVAILABLE_MODELS),
            "voices": list(_AVAILABLE_VOICES),
            "backends": list(_AVAILABLE_BACKENDS),
        }
        cfg["hasApiKey"] = bool(os.environ.get("OPENAI_API_KEY", "").strip())
        cfg["spotifySearch"] = bool(
            os.environ.get("SPOTIFY_CLIENT_ID", "").strip()
            and os.environ.get("SPOTIFY_CLIENT_SECRET", "").strip()
        )
        return cfg

    async def handle_get_config(self, cmd: dict[str, Any]) -> None:
        self._emit({"type": "voice_config", "config": self.get_config()})

    async def handle_set_config(self, cmd: dict[str, Any]) -> None:
        patch = cmd.get("patch")
        if isinstance(patch, dict):
            self._apply_patch(self._config, patch)
            try:
                self._save_config()
            except Exception as exc:  # noqa: BLE001
                self._log("warn", f"voice config save failed: {exc}")
                self._emit(
                    {
                        "type": "voice_error",
                        "code": "config_save_failed",
                        "message": f"could not persist voice config: {exc}",
                    }
                )
        self._emit({"type": "voice_config", "config": self.get_config()})

    # ── session mint / close ─────────────────────────────────────────────

    def _build_session_config(self, registry: Any) -> dict[str, Any]:
        """The FULL session config bakes at mint (contract §0) — the
        renderer only ever needs the ephemeral value."""
        return {
            "type": "realtime",
            "model": str(self._config["model"]),
            "instructions": build_instructions(
                registry.catalog_markdown(), routines_md=self.routines.names_md()
            ),
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "transcription": {"model": _TRANSCRIPTION_MODEL},
                    "turn_detection": {"type": str(self._config["vadMode"])},
                },
                "output": {"voice": str(self._config["voice"])},
            },
            "tools": [registry.openai_tool_schema()],
            "tool_choice": "auto",
        }

    def _build_live_session_config(self, registry: Any) -> dict[str, Any]:
        """GPT-Live session object (strict — unknown fields are rejected).
        The voice layer gets persona + delegation policy; the Responses
        backend gets the operating manual and one function tool per verb.
        Sequential tool calls: GUI actions must land in order, and each
        returns the screenshot the next one is chosen from."""
        backend = str(self._config.get("liveBackend") or _CONFIG_DEFAULTS["liveBackend"])
        return {
            "model": str(self._config["model"]),
            "instructions": build_live_instructions(backend),
            "audio": {"output": {"voice": str(self._config["voice"])}},
            "delegation": {
                "type": "responses",
                "responses": {
                    "model": backend,
                    "instructions": build_backend_instructions(
                        routines_md=self.routines.names_md(),
                        displays=self._display_layout(),
                    ),
                    "tools": registry.responses_tools(exclude=_LIVE_EXCLUDED_VERBS),
                    "tool_choice": "auto",
                    "parallel_tool_calls": False,
                },
            },
        }

    @staticmethod
    def _display_layout() -> list[str]:
        """The monitor layout for the backend prompt; [] when unknown
        (no native module, not macOS) — computer_see reports it live."""
        try:
            from bridge.voice.adapters.computer import displays_brief

            return displays_brief()
        except Exception:  # noqa: BLE001 — a prompt nicety, never fatal
            return []

    async def _live_create(self, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/live/sessions (WebRTC create). One retry on network
        errors / 5xx like the mint; 4xx is terminal. 201 carries
        {session: {id}, transport: {type: "webrtc", sdp}}."""
        last_exc: Optional[Exception] = None
        for _attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    resp = await client.post(
                        _LIVE_URL,
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                    )
            except Exception as exc:  # noqa: BLE001 — network/timeout, retry once
                last_exc = exc
                continue
            if resp.status_code >= 500:
                last_exc = RuntimeError(f"OpenAI returned {resp.status_code}: {resp.text[:200]}")
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI returned {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("live session response was not a JSON object")
            return data
        raise last_exc if last_exc is not None else RuntimeError("live session create failed")

    async def _mint(self, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /v1/realtime/client_secrets — 10 s timeout, one retry on
        network errors / 5xx; 4xx is terminal (a retry won't fix auth)."""
        last_exc: Optional[Exception] = None
        for _attempt in range(2):
            try:
                async with httpx.AsyncClient(timeout=10.0) as client:
                    resp = await client.post(
                        _MINT_URL,
                        headers={"Authorization": f"Bearer {api_key}"},
                        json=payload,
                    )
            except Exception as exc:  # noqa: BLE001 — network/timeout, retry once
                last_exc = exc
                continue
            if resp.status_code >= 500:
                last_exc = RuntimeError(f"OpenAI returned {resp.status_code}: {resp.text[:200]}")
                continue
            if resp.status_code >= 400:
                raise RuntimeError(f"OpenAI returned {resp.status_code}: {resp.text[:200]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("mint response was not a JSON object")
            return data
        raise last_exc if last_exc is not None else RuntimeError("mint failed")

    async def handle_session_start(self, cmd: dict[str, Any]) -> None:
        if not self._config.get("enabled", True):
            # The persisted disable is enforced HERE, not just in the UI:
            # Alt+Space is registered unconditionally (contract §7.4), so
            # without this gate a disabled config still opened a live mic.
            self._emit(
                {
                    "type": "voice_error",
                    "code": "voice_disabled",
                    "message": (
                        "voice is disabled in settings — enable it there "
                        "before starting a session."
                    ),
                }
            )
            return
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            self._emit(
                {
                    "type": "voice_error",
                    "code": "no_api_key",
                    "message": (
                        "OPENAI_API_KEY is not set — add it to .env and "
                        "restart the bridge to enable voice."
                    ),
                }
            )
            return
        live = _is_live_model(str(self._config["model"]))
        try:
            registry = self._ensure_registry()
            # Live builds its session at voice_live_connect (it needs the
            # renderer's SDP offer); building here still proves the
            # registry and prompts are sound before a mic goes hot.
            payload = {
                "session": (
                    self._build_live_session_config(registry)
                    if live
                    else self._build_session_config(registry)
                )
            }
        except Exception as exc:  # noqa: BLE001 — e.g. verbs module missing
            self._emit(
                {
                    "type": "voice_error",
                    "code": "registry_unavailable",
                    "message": f"voice verb registry failed to build: {exc}",
                }
            )
            return
        self._mint_generation += 1
        generation = self._mint_generation
        if live:
            voice_session_id = self._open_session()
            self._emit(
                {
                    "type": "voice_session_ready",
                    "voiceSessionId": voice_session_id,
                    "transport": "live",
                    "clientSecret": "",
                    "model": str(self._config["model"]),
                    "backendModel": str(self._config.get("liveBackend") or ""),
                    "expiresAt": 0,
                    "webrtcUrl": _LIVE_URL,
                }
            )
            return
        try:
            data = await self._mint(api_key, payload)
        except Exception as exc:  # noqa: BLE001
            if generation != self._mint_generation:
                return  # superseded mid-flight — the newer start owns the reply
            self._emit(
                {
                    "type": "voice_error",
                    "code": "mint_failed",
                    "message": (
                        f"could not mint a realtime client secret: {exc} — "
                        "check network and OPENAI_API_KEY validity."
                    ),
                }
            )
            return
        if generation != self._mint_generation:
            # A newer voice_session_start superseded this mint while it
            # was in flight — drop the stale secret on the floor rather
            # than clobbering the newer session's bookkeeping.
            return
        value = data.get("value")
        if not value:
            self._emit(
                {
                    "type": "voice_error",
                    "code": "mint_failed",
                    "message": "mint response had no client secret value",
                }
            )
            return
        voice_session_id = self._open_session()
        self._emit(
            {
                "type": "voice_session_ready",
                "voiceSessionId": voice_session_id,
                "transport": "realtime",
                "clientSecret": value,
                "model": str(self._config["model"]),
                "expiresAt": data.get("expires_at"),
                "webrtcUrl": _WEBRTC_URL,
            }
        )

    def _open_session(self) -> str:
        """Allocate a fresh voiceSessionId and make it the active one."""
        if self._active_session_id:
            # A new session replaces the old one: tell the renderer the
            # old id is dead so receipts/stats never split across two ids.
            self._emit(
                {
                    "type": "voice_session_closed",
                    "voiceSessionId": self._active_session_id,
                    "reason": "superseded",
                    "receiptsCount": self._session_receipt_count,
                    "seconds": (
                        round(time.time() - self._session_started_at, 1)
                        if self._session_started_at
                        else 0
                    ),
                }
            )
            self._panicked_sessions.discard(self._active_session_id)
        voice_session_id = f"voice-{uuid.uuid4().hex[:12]}"
        self._active_session_id = voice_session_id
        self._session_started_at = time.time()
        self._session_receipt_count = 0
        return voice_session_id

    async def handle_live_connect(self, cmd: dict[str, Any]) -> None:
        """voice_live_connect{voiceSessionId, sdp} → create the GPT-Live
        session with the renderer's SDP offer → voice_live_answer. Every
        outcome answers with voice_live_answer (ok or not) so the
        renderer's pending SDP exchange always settles."""
        voice_session_id = str(cmd.get("voiceSessionId") or "")
        sdp = cmd.get("sdp")

        def fail(message: str) -> None:
            self._emit(
                {
                    "type": "voice_live_answer",
                    "voiceSessionId": voice_session_id,
                    "ok": False,
                    "error": message,
                }
            )

        if not voice_session_id or voice_session_id != self._active_session_id:
            fail("not the active voice session")
            return
        if not isinstance(sdp, str) or not sdp.strip():
            fail("missing SDP offer")
            return
        api_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not api_key:
            fail("OPENAI_API_KEY is not set")
            return
        try:
            session = self._build_live_session_config(self._ensure_registry())
        except Exception as exc:  # noqa: BLE001
            fail(f"could not build the live session: {exc}")
            return
        try:
            data = await self._live_create(
                api_key, {"session": session, "transport": {"type": "webrtc", "sdp": sdp}}
            )
        except Exception as exc:  # noqa: BLE001
            fail(f"could not create the GPT-Live session: {exc}")
            return
        transport = data.get("transport") if isinstance(data.get("transport"), dict) else {}
        answer = transport.get("sdp")
        if not isinstance(answer, str) or not answer.strip():
            fail("GPT-Live returned no SDP answer")
            return
        live_session = data.get("session") if isinstance(data.get("session"), dict) else {}
        self._log(
            "info",
            f"voice {voice_session_id}: GPT-Live session {live_session.get('id')} "
            f"(backend {session['delegation']['responses']['model']})",
        )
        self._emit(
            {
                "type": "voice_live_answer",
                "voiceSessionId": voice_session_id,
                "ok": True,
                "sdp": answer,
                "liveSessionId": str(live_session.get("id") or ""),
            }
        )

    async def handle_session_end(self, cmd: dict[str, Any]) -> None:
        voice_session_id = str(cmd.get("voiceSessionId") or self._active_session_id or "")
        reason = str(cmd.get("reason") or "ended")
        stats = cmd.get("stats") if isinstance(cmd.get("stats"), dict) else {}
        seconds = stats.get("seconds")
        is_active = bool(voice_session_id) and voice_session_id == self._active_session_id
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool):
            seconds = (
                round(time.time() - self._session_started_at, 1)
                if is_active and self._session_started_at
                else 0
            )
        self._emit(
            {
                "type": "voice_session_closed",
                "voiceSessionId": voice_session_id,
                "reason": reason,
                "receiptsCount": self._session_receipt_count if is_active else 0,
                "seconds": seconds,
            }
        )
        if is_active:
            self._active_session_id = None
            self._session_started_at = 0.0
            self._session_receipt_count = 0
        self._panicked_sessions.discard(voice_session_id)

    # ── act dispatch ─────────────────────────────────────────────────────

    async def handle_tool_call(self, cmd: dict[str, Any]) -> None:
        voice_session_id = cmd.get("voiceSessionId") or self._active_session_id
        call_id = str(cmd.get("callId") or f"call-{int(time.time() * 1000)}")
        name = cmd.get("name")
        heard = str(cmd.get("heard") or "")
        if name != "act":
            await self._handle_verb_tool_call(
                name=str(name or ""),
                argumentsJson=cmd.get("argumentsJson"),
                heard=heard,
                call_id=call_id,
                voice_session_id=voice_session_id,
            )
            return
        try:
            parsed = json.loads(cmd.get("argumentsJson") or "{}")
            if not isinstance(parsed, dict):
                raise ValueError("arguments must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "bad_arguments",
                        "summary": f"argumentsJson was not a JSON object: {exc}",
                    }
                ),
            )
            return
        verb = str(parsed.get("verb") or "")
        args = dict(parsed.get("args")) if isinstance(parsed.get("args"), dict) else {}
        confirm_token = parsed.get("confirm_token")
        # The act schema puts confirm_token at top level, but the realtime
        # model reliably tucks it INSIDE args instead (observed live
        # 2026-07-08: a five-deep "awaiting confirmation" loop on app.quit —
        # every re-call carried a valid token in args and validation never
        # saw it). Accept both placements, and strip the key from args so
        # the verb and the scope hash see the same args the token was
        # issued against.
        args_token = args.pop("confirm_token", None)
        if not isinstance(confirm_token, str):
            confirm_token = args_token if isinstance(args_token, str) else None
        await self._execute(
            verb=verb,
            args=args,
            confirm_token=confirm_token,
            lane=self._lane_for(verb),
            heard=heard,
            call_id=call_id,
            voice_session_id=voice_session_id,
        )

    @staticmethod
    def _lane_for(verb: str) -> str:
        return (
            "mission"
            if verb in ("mission.spawn", "mission.status", "computer.do", "freyja.ask")
            else "brain"
        )

    async def _handle_verb_tool_call(
        self,
        *,
        name: str,
        argumentsJson: Any,
        heard: str,
        call_id: str,
        voice_session_id: Optional[str],
    ) -> None:
        """A per-verb function tool (GPT-Live backend, docs/GALDR-LIVE.md):
        the tool name IS the verb (`spotify_play`), the arguments are the
        verb's args, and confirm_token rides alongside them."""
        try:
            registry = self._ensure_registry()
            verb = registry.resolve_tool_name(name) if name else None
        except Exception:  # noqa: BLE001 — _execute reports registry failure
            verb = None
        if verb is None:
            # Nothing was attempted against a verb — no receipt, just tell
            # the model to self-correct.
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "unknown_tool",
                        "summary": f"no tool named {name!r} — use only the tools you were given",
                    }
                ),
            )
            return
        try:
            args = json.loads(argumentsJson or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "bad_arguments",
                        "summary": f"argumentsJson was not a JSON object: {exc}",
                    }
                ),
            )
            return
        # Stripped before the verb (and the confirm scope hash) sees args.
        # The backend fills the optional slot with "" on a first call —
        # that's no token, not a wrong one.
        token = args.pop("confirm_token", None)
        await self._execute(
            verb=verb,
            args=args,
            confirm_token=token if isinstance(token, str) and token else None,
            lane=self._lane_for(verb),
            heard=heard,
            call_id=call_id,
            voice_session_id=voice_session_id,
            tool=name,
        )

    async def _execute(
        self,
        *,
        verb: str,
        args: dict[str, Any],
        confirm_token: Optional[str],
        lane: str,
        heard: str,
        call_id: str,
        voice_session_id: Optional[str],
        tool: str = "act",
    ) -> None:
        """Shared execution core for brain (tool_call) and floor (typed)
        lanes: tier gate → run → receipt → voice_tool_result. `tool` is
        the function the model called, so a CONFIRM REQUIRED reply tells
        it what to re-call (`act` on realtime, the verb's own tool on
        GPT-Live)."""
        try:
            registry = self._ensure_registry()
        except Exception as exc:  # noqa: BLE001
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {"ok": False, "error": "registry_unavailable", "summary": str(exc)}
                ),
            )
            return
        vb = registry.get(verb) if verb else None
        if vb is None:
            summary = f"unknown verb: {verb or '(empty)'}"
            receipt = self._record(
                voice_session_id=voice_session_id,
                heard=heard,
                lane=lane,
                verb=verb or "?",
                args=args,
                ok=False,
                summary=summary,
                undoable=False,
            )
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "unknown_verb",
                        "summary": f"{summary} — use only verbs from the catalog",
                    }
                ),
                receipt=receipt,
            )
            return

        if getattr(vb, "tier", "auto") == "confirm":
            if not self._consume_confirm_token(confirm_token, verb, args):
                token = self._issue_confirm_token(verb, args)
                summary = _describe(verb, args)
                receipt = self._record(
                    voice_session_id=voice_session_id,
                    heard=heard,
                    lane=lane,
                    verb=verb,
                    args=args,
                    ok=False,
                    summary=f"awaiting confirmation: {summary}",
                    undoable=False,
                )
                # Pinned sentence (contract §4); the token value rides at
                # the end — the model has no other channel to learn it.
                output = (
                    f"CONFIRM REQUIRED: {summary}. If the user already clearly "
                    f"assented to exactly this in their last utterance, call {tool} "
                    f"again with confirm_token {token} right now — one spoken yes "
                    f"is one yes. Otherwise ask aloud once, then call {tool} again "
                    f"with confirm_token {token}."
                )
                self._emit_tool_result(
                    voice_session_id,
                    call_id,
                    ok=False,
                    output=output,
                    receipt=receipt,
                    needs_confirm={"token": token, "summary": summary},
                )
                return

        try:
            result = await vb.run(dict(args))
        except Exception as exc:  # noqa: BLE001 — adapter bugs become tool errors
            summary = f"{verb} failed: {exc}"
            receipt = self._record(
                voice_session_id=voice_session_id,
                heard=heard,
                lane=lane,
                verb=verb,
                args=args,
                ok=False,
                summary=summary,
                undoable=False,
            )
            self._emit_tool_result(
                voice_session_id,
                call_id,
                ok=False,
                output=json.dumps({"ok": False, "error": str(exc), "summary": summary}),
                receipt=receipt,
            )
            return

        ok = bool(getattr(result, "ok", False))
        summary = str(getattr(result, "summary", "") or "")
        undo = getattr(result, "undo", None)
        receipt = self._record(
            voice_session_id=voice_session_id,
            heard=heard,
            lane=lane,
            verb=verb,
            args=args,
            ok=ok,
            summary=summary,
            undoable=undo is not None,
        )
        if undo is not None:
            self.undo_ledger.remember(receipt.id, undo)
        body: dict[str, Any] = {"ok": ok, "summary": summary}
        data = getattr(result, "data", None)
        if data:
            body["data"] = data
        error = getattr(result, "error", None)
        if error:
            body["error"] = error
        self._emit_tool_result(
            voice_session_id,
            call_id,
            ok=ok,
            output=json.dumps(body, ensure_ascii=False, default=str),
            receipt=receipt,
            say=getattr(result, "say", None),
            # Visual computer control (contract §12.1): computer.* verbs
            # attach a grid-overlaid api_dims screenshot; the renderer
            # injects it back into the realtime conversation as an
            # input_image so the model sees the effect of its last action.
            image_b64=getattr(result, "image_b64", None),
            image_w=getattr(result, "image_w", None),
            image_h=getattr(result, "image_h", None),
        )

    # ── confirm tokens ───────────────────────────────────────────────────

    def _issue_confirm_token(self, verb: str, args: dict[str, Any]) -> str:
        now = time.monotonic()
        # Prune expired tokens so refused confirms don't accumulate.
        self._confirm_tokens = {
            t: entry for t, entry in self._confirm_tokens.items() if entry[2] > now
        }
        token = secrets.token_hex(8)
        self._confirm_tokens[token] = (verb, _args_hash(args), now + _CONFIRM_TTL_SEC)
        return token

    def _consume_confirm_token(
        self, token: Optional[str], verb: str, args: dict[str, Any]
    ) -> bool:
        if not token:
            return False
        entry = self._confirm_tokens.get(token)
        if entry is None:
            return False
        entry_verb, entry_hash, deadline = entry
        if time.monotonic() > deadline:
            self._confirm_tokens.pop(token, None)
            return False
        if entry_verb != verb or entry_hash != _args_hash(args):
            # Scope mismatch does NOT burn the token: a model that mangles
            # one re-call (wrong arg spelling, extra key) can still succeed
            # on the next attempt within the TTL instead of forcing the
            # operator through a fresh confirmation round.
            return False
        # Single-use: consumed only on successful validation.
        self._confirm_tokens.pop(token, None)
        return True

    # ── typed commands (floor) ───────────────────────────────────────────

    async def handle_typed_command(self, cmd: dict[str, Any]) -> None:
        text = str(cmd.get("text") or "").strip()
        call_id = f"typed-{int(time.time() * 1000)}"
        intent = floor_parse(text)
        if intent is None:
            self._emit_tool_result(
                self._active_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "not_floor",
                        "summary": (
                            "typed commands are floor-only: pause/resume/next/"
                            "previous, volume/mute, what's playing, stop"
                        ),
                    }
                ),
            )
            return
        if intent.panic:
            # Panic is a session-end signal, not a verb — the renderer
            # cancels the response and closes on voice_panic.
            self._emit_panic(self._active_session_id or "", matched=text)
            return
        await self._execute(
            verb=intent.verb,
            args=dict(intent.args),
            confirm_token=None,
            lane="floor",
            heard=text,
            call_id=call_id,
            voice_session_id=self._active_session_id,
        )

    # ── transcripts + panic ──────────────────────────────────────────────

    async def handle_transcript(self, cmd: dict[str, Any]) -> None:
        voice_session_id = str(cmd.get("voiceSessionId") or self._active_session_id or "")
        role = cmd.get("role")
        text = str(cmd.get("text") or "")
        final = bool(cmd.get("final"))
        if final and role in ("user", "assistant") and text.strip():
            self._journal_transcript_line(
                {
                    "voiceSessionId": voice_session_id,
                    "role": role,
                    "text": text,
                }
            )
        # Panic scans finals AND partials — a partial "stop" must cut the
        # assistant off mid-sentence, not after the transcript settles.
        if role == "user" and text.strip():
            matched = scan_for_panic(text)
            if matched:
                self._emit_panic(voice_session_id, matched)

    def build_context_summary(self, voice_session_id: str, limit_chars: int = 4000) -> str:
        """A readable recap of a past voice exchange — its turns and the
        actions taken — so a session CONTINUED BY TEXT starts with the
        context the spoken conversation built. Reads the durable transcript
        journal (survives restart, independent of the renderer store), keeps
        the most recent portion when long. Returns "" when there's nothing."""
        if not voice_session_id:
            return ""
        lines: list[str] = []
        try:
            with open(self._transcripts_path, encoding="utf-8") as fh:
                for raw in fh:
                    try:
                        e = json.loads(raw)
                    except Exception:  # noqa: BLE001 — skip a torn line
                        continue
                    if e.get("voiceSessionId") != voice_session_id:
                        continue
                    text = str(e.get("text") or "").strip()
                    if not text:
                        continue
                    role = e.get("role")
                    if role == "user":
                        lines.append(f"You said: {text}")
                    elif role == "assistant":
                        lines.append(f"Freyja said: {text}")
                    elif role == "tool":
                        mark = "" if e.get("ok") else " — failed"
                        lines.append(f"[did {e.get('verb', 'action')}{mark}: {text}]")
        except FileNotFoundError:
            return ""
        except Exception:  # noqa: BLE001 — a bad journal must not block the turn
            return ""
        if not lines:
            return ""
        body = "\n".join(lines)
        # Keep the tail (most recent) when over budget.
        if len(body) > limit_chars:
            body = "…\n" + body[-limit_chars:]
        return body

    def _journal_transcript_line(self, entry: dict[str, Any]) -> None:
        """Append one line to transcripts.jsonl — the single chronological
        narrative of every voice session (user/assistant finals plus tool
        executions), the file a later reviewer reads to reconstruct what
        was said and what actually happened."""
        try:
            self._transcripts_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._transcripts_path, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {"ts": int(time.time() * 1000), **entry}, ensure_ascii=False
                    )
                    + "\n"
                )
        except Exception as exc:  # noqa: BLE001
            self._log("warn", f"voice transcript journal failed: {exc}")

    def _emit_panic(self, voice_session_id: str, matched: str) -> None:
        if voice_session_id:
            if voice_session_id in self._panicked_sessions:
                return
            self._panicked_sessions.add(voice_session_id)
        # Trip the computer adapter's cancel signal so a verb in flight
        # (a long type_text, a click mid-highlight) aborts NOW — the brake
        # reaches mid-action, not just between verbs. Best-effort: the
        # adapter may not be loaded, and a dead brake must not block panic.
        try:
            from bridge.voice.adapters.computer import cancel_inflight

            cancel_inflight()
        except Exception:  # noqa: BLE001
            pass
        self._emit(
            {
                "type": "voice_panic",
                "voiceSessionId": voice_session_id,
                "matched": matched,
            }
        )

    # ── receipts + undo ──────────────────────────────────────────────────

    async def handle_receipts_list(self, cmd: dict[str, Any]) -> None:
        limit = cmd.get("limit")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            limit = 50
        receipts = self.receipts.recent(min(limit, 500))
        self._emit(
            {
                "type": "voice_receipts",
                "receipts": [r.to_dict() for r in receipts],
            }
        )

    async def handle_undo(self, cmd: dict[str, Any]) -> None:
        receipt_id = str(cmd.get("receiptId") or "")
        call_id = f"undo-{int(time.time() * 1000)}"
        closure = self.undo_ledger.take(receipt_id)
        if closure is None:
            self._emit_tool_result(
                self._active_session_id,
                call_id,
                ok=False,
                output=json.dumps(
                    {
                        "ok": False,
                        "error": "not_undoable",
                        "summary": (
                            "nothing to undo — the action is not undoable, was "
                            "already undone, or its window (last 20 actions, "
                            "this bridge process) has passed"
                        ),
                    }
                ),
            )
            return
        try:
            result = await closure()
            ok = bool(getattr(result, "ok", False))
            summary = str(getattr(result, "summary", "") or "undone")
        except Exception as exc:  # noqa: BLE001
            ok = False
            summary = f"undo failed: {exc}"
        original: Optional[Receipt] = None
        if ok:
            try:
                original = self.receipts.mark_undone(receipt_id)
            except Exception as exc:  # noqa: BLE001
                self._log("warn", f"voice mark_undone failed: {exc}")
        else:
            # The pop is single-use; a failed undo puts the closure back so
            # the operator can retry (the action itself still stands).
            self.undo_ledger.remember(receipt_id, closure)
        undo_receipt = self._record(
            voice_session_id=self._active_session_id,
            heard="",
            lane="undo",
            verb=original.verb if original is not None else "undo",
            args={"receiptId": receipt_id},
            ok=ok,
            summary=summary,
            undoable=False,
        )
        if original is not None:
            # Re-emit the original so the UI can flip its row to undone.
            self._emit({"type": "voice_receipt", "receipt": original.to_dict()})
        self._emit_tool_result(
            self._active_session_id,
            call_id,
            ok=ok,
            output=json.dumps({"ok": ok, "summary": summary}, ensure_ascii=False),
            receipt=undo_receipt,
        )

    # ── missions (need bridge session access, so they live here) ─────────

    @staticmethod
    def _derive_title(text: str, words: int = 6) -> str:
        """First ~6 words of a prompt as a human mission label."""
        parts = text.split()
        title = " ".join(parts[:words])
        return f"{title}…" if len(parts) > words else title

    def _dispatch_turn(self, sess: Any, prompt: str) -> None:
        """Hand the prompt to the session's turn machinery. Lazy import —
        freyja_bridge imports this module at boot; also the test seam
        (tests substitute a fake that plants a controllable pending_task)."""
        from bridge.freyja_bridge import _schedule_or_queue_turn

        _schedule_or_queue_turn(sess, prompt, None)

    async def _spawn_mission(self, prompt: str, title: str) -> str:
        """Create a real Freyja agent session, dispatch the prompt, track
        it, and attach the report-back watcher. Returns the sessionId."""
        session_id = f"voice-mission-{int(time.time() * 1000):x}"
        sess = await self._state.ensure_session(
            session_id, model_id=self._state.default_model
        )
        self._dispatch_turn(sess, prompt)
        self._missions[session_id] = {
            "sessionId": session_id,
            "title": title,
            "prompt_head": prompt[:80],
            "started_ts": int(time.time() * 1000),
            "state": "running",
        }
        self.spawn(f"mission-watch-{session_id}", self._watch_mission(sess, session_id, title))
        return session_id

    @staticmethod
    def _extract_final_text(sess: Any) -> str:
        """The mission's final assistant text, read back off the session
        transcript — same capture point as the scheduler runtime's
        _extract_last_assistant_text: by the time pending_task is done,
        the response has been written to the session. Walk back from the
        tail to the last assistant message of the trailing turn."""
        inner = getattr(sess, "session", None)
        if inner is None:
            return ""
        try:
            entries = list(inner.transcript.entries)
        except Exception:  # noqa: BLE001
            return ""
        for entry in reversed(entries):
            msg = getattr(entry, "message", None)
            if msg is None:
                continue
            role = getattr(msg, "role", "")
            if role == "user":
                break
            if role != "assistant":
                continue
            content = getattr(msg, "content", "")
            if isinstance(content, str):
                text = content.strip()
            else:
                parts: list[str] = []
                for block in content or []:
                    block_text = getattr(block, "text", None)
                    if isinstance(block_text, str):
                        parts.append(block_text)
                text = "\n".join(parts).strip()
            if text:
                return text
        return ""

    async def _watch_mission(self, sess: Any, session_id: str, title: str) -> None:
        """Report-back: await the mission's turn, then surface the outcome
        everywhere the operator might be — a mission-lane receipt (HUD +
        persisted), a macOS notification, and a voice_mission_update
        event that a live voice session speaks aloud. Never lets an
        exception escape: a watcher bug must not crash the service, so
        failures degrade to a log line + an ok=False receipt."""
        try:
            pending = getattr(sess, "pending_task", None)
            if pending is not None:
                # Wait for the whole mission, not just its first turn: the
                # mission agent's sub-agents run in the background and their
                # memos wake it for the turns that produce the real answer.
                # Reports on the LAST turn (a failed/cancelled turn does not
                # re-raise — it IS the outcome we're reporting).
                from bridge.freyja_bridge import wait_until_quiescent

                # Bounded like a scheduled fire: a hung child must not
                # leave the mission unreported forever.
                pending = await wait_until_quiescent(
                    sess, background_wait_cap_s=30 * 60,
                ) or pending
            if pending is None:
                ok, text = False, "mission never started a turn"
            elif pending.cancelled():
                ok, text = False, "mission cancelled"
            elif pending.exception() is not None:
                ok, text = False, f"mission failed: {pending.exception()}"
            else:
                text = self._extract_final_text(sess)
                # A completed turn with no text never really ran (same
                # reasoning as the scheduler's zero-work guard).
                ok = bool(text)
                if not text:
                    text = "mission finished with no reply"
            info = self._missions.get(session_id)
            if info is not None:
                info["state"] = "done" if ok else "failed"
                info["last_text"] = text[:400]
            summary = f"{title}: {text[:90]}"
            self._record(
                voice_session_id=self._active_session_id,
                heard="",
                lane="mission",
                verb="mission.report",
                args={"sessionId": session_id},
                ok=ok,
                summary=summary,
                undoable=False,
            )
            notified, detail = await _post_notification("Freyja — mission", summary)
            if not notified:
                self._log("warn", f"mission notification failed for {session_id}: {detail}")
            # Spoken report-back: the renderer feeds this into a live
            # voice session as a user-lane text turn so Freyja SAYS it.
            self._emit(
                {
                    "type": "voice_mission_update",
                    "voiceSessionId": self._active_session_id or "",
                    "missionSessionId": session_id,
                    "title": title,
                    "text": text[:400],
                }
            )
            # Proactive interjection — only when NO live exchange is open
            # (a live one already hears the update inline above), the
            # operator opted in, and it isn't quiet hours. Best-effort:
            # a dead TTS returns None and simply doesn't announce; the
            # report-back above already landed regardless.
            await self._maybe_announce(session_id, title)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — watcher must never crash anything
            self._log("warn", f"mission watcher failed for {session_id}: {exc}")
            try:
                info = self._missions.get(session_id)
                if info is not None:
                    info["state"] = "failed"
                self._record(
                    voice_session_id=self._active_session_id,
                    heard="",
                    lane="mission",
                    verb="mission.report",
                    args={"sessionId": session_id},
                    ok=False,
                    summary=f"{title}: report-back failed — {exc}",
                    undoable=False,
                )
            except Exception:  # noqa: BLE001
                pass

    # ── proactive announcements (unprompted speech) ──────────────────────

    def _in_quiet_hours(self, hour: int) -> bool:
        """True when ``hour`` (0-23, local) falls inside the configured
        quiet window, treating [start, end) with wrap-around: a window of
        22..8 spans midnight (22, 23, 0..7 are quiet; 8 is not). A window
        of 1..5 is the plain non-wrap case (1..4 quiet, 5 not). A window
        of start == end is empty (never quiet). Pure — unit-tested
        directly."""
        qh = self._config.get("quietHours")
        if not isinstance(qh, dict):
            return False
        try:
            start = int(qh.get("start"))
            end = int(qh.get("end"))
        except (TypeError, ValueError):
            return False
        hour = int(hour) % 24
        start %= 24
        end %= 24
        if start == end:
            return False  # empty window
        if start < end:
            return start <= hour < end
        # Wrap-around window (spans midnight): quiet when at/after start OR
        # before end.
        return hour >= start or hour < end

    async def _maybe_announce(self, mission_session_id: str, title: str) -> None:
        """Speak up unprompted when a background mission finishes — the
        second half of the proactive/ambient feature.

        Gate (ALL must hold, in this order):
          1. proactiveVoice config is truthy — the operator opted in.
          2. NO live voice exchange (self._active_session_id is None) — a
             live one already hears the mission update inline, so a second
             spoken line would double it.
          3. Not quiet hours (local clock).
          4. This missionSessionId hasn't already been announced.

        On a clear gate: synthesize a SHORT one-sentence line and emit
        voice_announce {text, audioB64, source:"mission"}. Best-effort —
        a dead TTS (audioB64 None) is simply not announced; nothing here
        raises into the watcher."""
        if not self._config.get("proactiveVoice"):
            return
        if self._active_session_id is not None:
            return
        if self._in_quiet_hours(time.localtime().tm_hour):
            return
        if mission_session_id in self._announced_missions:
            return
        # Mark BEFORE the await so a re-entrant report for the same mission
        # (shouldn't happen, but watchers are async) can't double-announce.
        self._announced_missions.add(mission_session_id)
        line = self._announce_line(title)
        audio_b64 = await _synthesize_speech(line, str(self._config.get("voice") or ""))
        if not audio_b64:
            # TTS unavailable — don't emit a silent (audio-less) announce.
            # The mission stays marked as announced: its watcher fires once,
            # so there's nothing to retry, and the report-back (receipt +
            # notification) already landed above regardless.
            return
        self._emit(
            {
                "type": "voice_announce",
                "text": line,
                "audioB64": audio_b64,
                "audioMime": "audio/wav",
                "source": "mission",
            }
        )

    @staticmethod
    def _announce_line(title: str) -> str:
        """One short spoken sentence for a finished mission, capped so a
        proactive interjection is never a paragraph read at you."""
        title = (title or "a task").strip() or "a task"
        line = f"Freyja: {title} is done."
        if len(line) > _ANNOUNCE_MAX_CHARS:
            line = line[: _ANNOUNCE_MAX_CHARS - 1].rstrip() + "…"
        return line

    # ── routines (contract §13) ──────────────────────────────────────────

    def _derive_routine_steps(self) -> list[dict[str, Any]]:
        """Steps for routine.save when the model omits them: this
        exchange's receipts, chronological, ok-only, brain/floor lanes,
        INFO_VERBS excluded (contract §13.2 — a lookup is not an action
        worth replaying). Synchronous on purpose: the confirm-summary
        template calls it too, so the spoken confirm line names the REAL
        steps. Derivation runs again post-confirm inside routine.save's
        run; drift between the two reads is bounded because the confirm
        refusal's own receipt is ok=False and routine.save is itself in
        INFO_VERBS — awaiting confirmation can never add a step."""
        session_id = self._active_session_id
        if not session_id:
            return []
        try:
            recent = self.receipts.recent(200)
        except Exception:  # noqa: BLE001 — an unreadable store derives nothing
            return []
        steps: list[dict[str, Any]] = []
        for receipt in reversed(recent):  # recent() is newest-first → flip to chronological
            if receipt.voice_session_id != session_id or not receipt.ok:
                continue
            if receipt.lane not in ("brain", "floor"):
                continue
            if receipt.verb in INFO_VERBS:
                continue
            steps.append({"verb": receipt.verb, "args": dict(receipt.args)})
        return steps

    def _register_service_verbs(self, registry: Any) -> None:
        """mission.spawn / mission.status / computer.do / freyja.ask /
        routine.* — registered here rather than in the adapters because
        they need bridge/service state (ensure_session, computer_enabled,
        the receipt + routine stores) through self."""
        from bridge.voice.verbs import Verb, VerbResult

        service = self

        async def _run_spawn(args: dict[str, Any]) -> Any:
            prompt = str(args.get("prompt") or "").strip()
            if not prompt:
                return VerbResult(
                    ok=False,
                    summary="mission needs a prompt",
                    error="missing_prompt",
                )
            title = str(args.get("title") or "").strip() or service._derive_title(prompt)
            session_id = await service._spawn_mission(prompt, title)
            return VerbResult(
                ok=True,
                summary=f"mission spawned: {title}",
                data={"sessionId": session_id},
            )

        async def _run_status(args: dict[str, Any]) -> Any:
            missions = sorted(
                (dict(m) for m in service._missions.values()),
                key=lambda m: m.get("started_ts", 0),
                reverse=True,
            )
            counts = {"running": 0, "done": 0, "failed": 0}
            for mission in missions:
                state = str(mission.get("state") or "")
                if state in counts:
                    counts[state] += 1
            parts = [f"{n} {state}" for state, n in counts.items() if n]
            summary = ", ".join(parts) if parts else "no missions yet"
            return VerbResult(ok=True, summary=summary, data={"missions": missions})

        async def _run_computer(args: dict[str, Any]) -> Any:
            task = str(args.get("task") or "").strip()
            if not task:
                return VerbResult(
                    ok=False, summary="computer.do needs a task", error="missing_task"
                )
            if not bool(getattr(service._state, "computer_enabled", False)):
                return VerbResult(
                    ok=False,
                    summary="computer control is disabled — enable it in settings",
                    data={"setup": "computer"},
                )
            title = f"computer: {service._derive_title(task)}"
            prompt = (
                "Use the computer tools (screenshot, click, type, read_ax_tree, "
                f"and the rest) to accomplish this task on this Mac: {task}. "
                "Narrate briefly as you work; stop when the task is done or "
                "you are blocked."
            )
            session_id = await service._spawn_mission(prompt, title)
            return VerbResult(
                ok=True,
                summary=f"mission spawned: {title}",
                data={"sessionId": session_id},
            )

        registry.register(
            Verb(
                name="mission.spawn",
                description=(
                    "hand multi-step work to a full Freyja agent session; "
                    "reports back when done; returns the new sessionId"
                ),
                params={
                    "prompt": {
                        "type": "string",
                        "description": "complete, self-contained task brief",
                    },
                    "title": {"type": "string", "description": "short session label"},
                },
                required=["prompt"],
                tier="auto",
                run=_run_spawn,
            )
        )
        registry.register(
            Verb(
                name="mission.status",
                description="Status of missions spawned by voice: running / done / failed",
                params={},
                required=[],
                tier="auto",
                run=_run_status,
            )
        )
        registry.register(
            Verb(
                name="computer.do",
                description=(
                    "Long multi-step GUI work as a background mission (reports "
                    "back when done); for live see/click/type steps use the "
                    "computer.* verbs directly"
                ),
                params={
                    "task": {"type": "string", "description": "what to accomplish"},
                },
                required=["task"],
                tier="confirm",
                run=_run_computer,
            )
        )

        async def _run_ask(args: dict[str, Any]) -> Any:
            question = str(args.get("question") or "").strip()
            if not question:
                return VerbResult(
                    ok=False,
                    summary="freyja.ask needs a question",
                    error="missing_question",
                )
            home = os.environ.get("FREYJA_HOME") or os.path.expanduser("~/.freyja")
            # Scope a real Freyja agent to the operator's OWN work: the
            # session index, per-session working memory, and the latest
            # briefing. It researches, then reports back through the
            # existing mission report-back watcher.
            prompt = (
                "The operator asked, by voice, about their own ongoing work: "
                f"{question!r}. Answer it by reading their Freyja state — do NOT "
                "start new work or change anything. Sources under "
                f"{home}: sessions/_index.json (their agent sessions, newest by "
                "updatedAt), projects/<sessionId>/working_memory.json (each "
                "session's overview + open threads), and the newest "
                "briefing/<date>/briefing.json (the briefer's clustered "
                "projects). Read what's relevant, then reply with a short, "
                "direct answer in Freyja's terse letterpress voice — a few "
                "sentences at most, citing the session titles or project names "
                "that back it. If the state doesn't cover the question, say so "
                "plainly rather than guessing."
            )
            title = f"ask: {service._derive_title(question)}"
            session_id = await service._spawn_mission(prompt, title)
            return VerbResult(
                ok=True,
                summary=f"looking into it: {service._derive_title(question)}",
                say="looking into it",
                data={"sessionId": session_id},
            )

        registry.register(
            Verb(
                name="freyja.ask",
                description=(
                    "Ask a question about the operator's own ongoing work; a "
                    "Freyja agent researches their sessions/projects and reports "
                    "back when done"
                ),
                params={
                    "question": {"type": "string", "description": "what to find out"},
                },
                required=["question"],
                tier="auto",
                run=_run_ask,
            )
        )

        # ── routine.* (contract §13.2) — the lite learning loop ──────────

        async def _run_routine_save(args: dict[str, Any]) -> Any:
            name = str(args.get("name") or "").strip()
            if not slugify(name):
                return VerbResult(
                    ok=False, summary="a routine needs a name", error="missing_name"
                )
            raw_steps = args.get("steps")
            if raw_steps is not None and not isinstance(raw_steps, list):
                return VerbResult(
                    ok=False,
                    summary="steps must be a list of {verb, args} objects",
                    error="bad_steps",
                )
            derived = not raw_steps  # omitted (or explicitly empty) → derive
            if derived:
                step_dicts = service._derive_routine_steps()
                if not step_dicts:
                    return VerbResult(
                        ok=False,
                        summary="nothing to save — no actions in this exchange",
                        error="no_steps",
                    )
            else:
                step_dicts = raw_steps
            # Validation (BEFORE anything is written), provided and derived
            # steps alike: a routine may hold only existing, auto-tier,
            # non-routine verbs — the spoken confirm on save is the ONLY
            # approval gate its future runs get.
            registry_now = service._ensure_registry()
            steps: list[RoutineStep] = []
            for idx, raw in enumerate(step_dicts, start=1):
                if not isinstance(raw, dict):
                    return VerbResult(
                        ok=False,
                        summary=f"step {idx} must be an object with a verb",
                        error="bad_steps",
                    )
                verb_name = str(raw.get("verb") or "").strip()
                if verb_name.startswith("routine."):
                    return VerbResult(
                        ok=False,
                        summary=(
                            f"step {idx}: a routine can't contain {verb_name} — "
                            "no routines inside routines"
                        ),
                        error="recursive_step",
                    )
                step_verb = registry_now.get(verb_name) if verb_name else None
                if step_verb is None:
                    return VerbResult(
                        ok=False,
                        summary=f"step {idx} uses unknown verb {verb_name or '(empty)'}",
                        error="unknown_step_verb",
                    )
                if getattr(step_verb, "tier", "auto") != "auto":
                    return VerbResult(
                        ok=False,
                        summary=(
                            f"{verb_name} needs a spoken yes each time, so it "
                            "can't go in a routine"
                        ),
                        error="confirm_step",
                    )
                step_args = raw.get("args")
                if step_args is None:
                    step_args = {}
                if not isinstance(step_args, dict):
                    return VerbResult(
                        ok=False,
                        summary=f"step {idx} ({verb_name}): args must be an object",
                        error="bad_step_args",
                    )
                step_args = dict(step_args)
                # The model reliably flattens verb arguments to the step's
                # top level ({"verb": "notes.create", "title": ...}) —
                # observed in the live gate. Same lesson as confirm_token
                # placement: fold, don't fight. Explicit args win collisions.
                for key, value in raw.items():
                    if key not in ("verb", "args", "wait_ms") and key not in step_args:
                        step_args[key] = value
                wait_ms = raw.get("wait_ms")
                if wait_ms is not None and (
                    isinstance(wait_ms, bool) or not isinstance(wait_ms, int) or wait_ms < 0
                ):
                    return VerbResult(
                        ok=False,
                        summary=(
                            f"step {idx} ({verb_name}): wait_ms must be a "
                            "non-negative integer"
                        ),
                        error="bad_step_wait",
                    )
                steps.append(RoutineStep(verb=verb_name, args=dict(step_args), wait_ms=wait_ms))
            existing = service.routines.get(name)
            now = int(time.time() * 1000)
            routine = Routine(
                name=name,
                description=str(args.get("description") or "").strip(),
                created_ts=existing.created_ts if existing is not None else now,
                updated_ts=now,
                steps=steps,
                # stats stay fresh even on overwrite: the steps changed,
                # so runs of the old definition say nothing about this one.
            )
            service.routines.save(routine)
            n = len(steps)
            chain = " → ".join(s.verb for s in steps)
            summary = (
                f"{'replaced' if existing is not None else 'saved'} routine "
                f"'{name}' ({n} step{'s' if n != 1 else ''}: {chain})"
            )
            if len(summary) > 120:
                summary = summary[:119].rstrip() + "…"
            return VerbResult(
                ok=True,
                summary=summary,
                data={
                    "name": name,
                    "replaced": existing is not None,
                    "derived": derived,
                    "steps": [s.to_dict() for s in steps],
                },
            )

        async def _run_routine_run(args: dict[str, Any]) -> Any:
            name = str(args.get("name") or "").strip()
            routine = service.routines.get(name) if name else None
            if routine is None:
                known = {r.name.lower(): r.name for r in service.routines.load_all()}
                close = difflib.get_close_matches(name.lower(), list(known), n=2, cutoff=0.5)
                hint = (
                    f" — did you mean {' or '.join(repr(known[c]) for c in close)}?"
                    if close
                    else ""
                )
                return VerbResult(
                    ok=False,
                    summary=f"no routine named '{name or '(empty)'}'{hint}",
                    error="unknown_routine",
                )
            registry_now = service._ensure_registry()
            session_id = service._active_session_id
            total = len(routine.steps)
            step_rows: list[dict[str, Any]] = []
            undo_receipt_ids: list[str] = []
            fail_summary: Optional[str] = None
            fail_error: Optional[str] = None
            # Strict end-state image: only the FINAL executed step's
            # screenshot propagates (an earlier one is not the end state).
            image_b64: Optional[str] = None
            image_w: Optional[int] = None
            image_h: Optional[int] = None
            for idx, step in enumerate(routine.steps, start=1):
                # Panic brake between steps — a "stop" mid-routine aborts
                # before the next step fires, not after the routine ends.
                if session_id and session_id in service._panicked_sessions:
                    fail_summary = f"routine '{routine.name}' stopped"
                    fail_error = "stopped"
                    break
                step_err: Optional[str] = None
                result: Any = None
                vb_step = registry_now.get(step.verb)
                if vb_step is None:
                    step_err = f"step {idx} uses verb {step.verb} which no longer exists"
                elif getattr(vb_step, "tier", "auto") != "auto":
                    # Tier re-check at run time: a verb promoted to
                    # confirm since the save must not ride the old grant.
                    step_err = (
                        f"{step.verb} now needs a spoken yes each time, so it "
                        "can't run in a routine"
                    )
                else:
                    try:
                        result = await vb_step.run(dict(step.args))
                    except Exception as exc:  # noqa: BLE001 — adapter bug = step failure
                        step_err = f"{step.verb} failed: {exc}"
                if result is not None:
                    step_ok = bool(getattr(result, "ok", False))
                    step_summary = str(getattr(result, "summary", "") or "")
                    if not step_ok:
                        step_err = str(
                            getattr(result, "error", None) or step_summary or "failed"
                        )
                else:
                    step_ok = False
                    step_summary = step_err or "failed"
                receipt = service._record(
                    voice_session_id=session_id,
                    heard=f"(routine {routine.name} · step {idx})",
                    lane="brain",
                    verb=step.verb,
                    args=dict(step.args),
                    ok=step_ok,
                    summary=step_summary,
                    undoable=result is not None and getattr(result, "undo", None) is not None,
                )
                if result is not None and getattr(result, "undo", None) is not None:
                    # Step undos live in the ledger keyed by their step
                    # receipt (individually undoable from the HUD); the
                    # routine-level undo below pops from the same ledger,
                    # so a step can never be double-undone.
                    service.undo_ledger.remember(receipt.id, result.undo)
                    undo_receipt_ids.append(receipt.id)
                step_rows.append({"verb": step.verb, "ok": step_ok, "summary": step_summary})
                image_b64 = getattr(result, "image_b64", None) if result is not None else None
                image_w = getattr(result, "image_w", None) if result is not None else None
                image_h = getattr(result, "image_h", None) if result is not None else None
                if not step_ok:
                    fail_summary = (
                        f"routine '{routine.name}' failed at step {idx}/{total} "
                        f"({step.verb}): {step_err}"
                    )
                    fail_error = step_err
                    break
                settle_ms = (
                    step.wait_ms
                    if step.wait_ms is not None
                    else (
                        _ROUTINE_SETTLE_MS
                        if step.verb.startswith(("computer.", "app."))
                        else 0
                    )
                )
                if settle_ms:
                    await _routine_settle(settle_ms)
            ran_ok = fail_summary is None
            routine.stats["runs"] = int(routine.stats.get("runs", 0)) + 1
            outcome_key = "ok" if ran_ok else "fail"
            routine.stats[outcome_key] = int(routine.stats.get(outcome_key, 0)) + 1
            routine.stats["last_run_ts"] = int(time.time() * 1000)
            try:
                service.routines.save(routine)
            except Exception as exc:  # noqa: BLE001 — stats loss must not fail the run
                service._log("warn", f"routine stats save failed: {exc}")
            undo_closure = None
            if undo_receipt_ids:
                ids = list(undo_receipt_ids)

                async def _undo_routine() -> Any:
                    """Collected step undos, run in reverse — best-effort:
                    an evicted/spent/failing step undo is skipped, never
                    fatal to the rest."""
                    undone = 0
                    for rid in reversed(ids):
                        closure = service.undo_ledger.take(rid)
                        if closure is None:
                            continue
                        try:
                            res = await closure()
                        except Exception:  # noqa: BLE001
                            continue
                        if not bool(getattr(res, "ok", False)):
                            continue
                        undone += 1
                        try:
                            original = service.receipts.mark_undone(rid)
                            if original is not None:
                                service._emit(
                                    {"type": "voice_receipt", "receipt": original.to_dict()}
                                )
                        except Exception as exc:  # noqa: BLE001
                            service._log("warn", f"routine step mark_undone failed: {exc}")
                    if undone == 0:
                        return VerbResult(
                            ok=False, summary=f"nothing left to undo for '{routine.name}'"
                        )
                    return VerbResult(
                        ok=True,
                        summary=f"undid {undone}/{len(ids)} steps of '{routine.name}'",
                    )

                undo_closure = _undo_routine
            if ran_ok:
                summary = f"▷ ran '{routine.name}' ({total} step{'s' if total != 1 else ''})"
            else:
                summary = fail_summary
            return VerbResult(
                ok=ran_ok,
                summary=summary,
                error=fail_error,
                data={"steps": step_rows},
                undo=undo_closure,
                image_b64=image_b64,
                image_w=image_w,
                image_h=image_h,
            )

        async def _run_routine_list(args: dict[str, Any]) -> Any:
            rows = [
                {
                    "name": r.name,
                    "description": r.description,
                    "steps": len(r.steps),
                    "runs": int(r.stats.get("runs", 0)),
                    "ok": int(r.stats.get("ok", 0)),
                }
                for r in service.routines.load_all()
            ]
            n = len(rows)
            summary = "no routines yet" if n == 0 else f"{n} routine{'s' if n != 1 else ''}"
            return VerbResult(ok=True, summary=summary, data={"routines": rows})

        async def _run_routine_forget(args: dict[str, Any]) -> Any:
            name = str(args.get("name") or "").strip()
            routine = service.routines.delete(name) if name else None
            if routine is None:
                return VerbResult(
                    ok=False,
                    summary=f"no routine named '{name or '(empty)'}'",
                    error="unknown_routine",
                )

            async def _undo_forget() -> Any:
                service.routines.save(routine)
                return VerbResult(ok=True, summary=f"restored routine '{routine.name}'")

            return VerbResult(
                ok=True, summary=f"forgot routine '{routine.name}'", undo=_undo_forget
            )

        registry.register(
            Verb(
                name="routine.save",
                description=(
                    "Save this exchange's actions (or explicit steps) as a "
                    'named routine — "remember that as morning"'
                ),
                params={
                    "name": {"type": "string", "description": "routine name, as spoken"},
                    "description": {"type": "string", "description": "one-line purpose"},
                    "steps": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": (
                            "explicit steps [{verb, args, wait_ms?}]; omit to "
                            "capture this exchange's actions"
                        ),
                    },
                },
                required=["name"],
                tier="confirm",
                run=_run_routine_save,
            )
        )
        registry.register(
            Verb(
                name="routine.run",
                description="Run a saved routine by name, step by step",
                params={"name": {"type": "string"}},
                required=["name"],
                tier="auto",
                run=_run_routine_run,
            )
        )
        registry.register(
            Verb(
                name="routine.list",
                description="List saved routines",
                params={},
                required=[],
                tier="auto",
                run=_run_routine_list,
            )
        )
        registry.register(
            Verb(
                name="routine.forget",
                description="Delete a saved routine (undoable)",
                params={"name": {"type": "string"}},
                required=["name"],
                tier="auto",
                run=_run_routine_forget,
            )
        )

        def _routine_save_confirm(args: dict[str, Any]) -> str:
            """Spoken confirm line for routine.save — derives (sync) when
            steps are omitted so the operator hears the REAL steps before
            saying yes, and says "replacing" when the name already exists."""
            name = str(args.get("name") or "").strip() or "?"
            raw = args.get("steps")
            if isinstance(raw, list) and raw:
                verbs = [
                    (str(s.get("verb") or "?").strip() or "?") if isinstance(s, dict) else "?"
                    for s in raw
                ]
            else:
                verbs = [s["verb"] for s in service._derive_routine_steps()]
            replacing = " (replacing)" if service.routines.get(name) is not None else ""
            if verbs:
                n = len(verbs)
                line = (
                    f"Save routine '{name}'{replacing}: {' → '.join(verbs)} "
                    f"({n} step{'s' if n != 1 else ''})"
                )
            else:
                line = f"Save routine '{name}'{replacing}: no actions captured this exchange"
            if len(line) > 90:
                line = line[:89].rstrip() + "…"
            return line

        # Bound per-service (not a module-level lambda) because an accurate
        # confirm line needs THIS service's receipt + routine stores.
        _CONFIRM_SUMMARY_TEMPLATES["routine.save"] = _routine_save_confirm

        # Live computer verbs (rung 2 — see/click/type in the exchange).
        # Registered here, not in register_all, because their gate is the
        # same enablement signal agent sessions are built from:
        # state.computer_enabled, which set_computer_enabled flips at
        # runtime — the adapter re-reads it per call via enabled_fn, so a
        # settings flip applies without rebuilding this registry.
        try:
            from bridge.voice.adapters import computer as computer_adapter

            computer_adapter.register(
                registry,
                enabled_fn=lambda: bool(getattr(service._state, "computer_enabled", False)),
            )
        except Exception as exc:  # noqa: BLE001 — adapters may not be present
            self._log("warn", f"voice computer verbs unavailable: {exc}")

    # ── shared emit helpers ──────────────────────────────────────────────

    def _record(
        self,
        *,
        voice_session_id: Optional[str],
        heard: str,
        lane: str,
        verb: str,
        args: dict[str, Any],
        ok: bool,
        summary: str,
        undoable: bool,
    ) -> Receipt:
        receipt = Receipt.new(
            heard=heard,
            lane=lane,
            verb=verb,
            args=args,
            ok=ok,
            summary=summary,
            undoable=undoable,
            voice_session_id=voice_session_id or None,
        )
        try:
            self.receipts.append(receipt)
        except Exception as exc:  # noqa: BLE001 — a full disk must not kill the verb
            self._log("warn", f"voice receipt append failed: {exc}")
        if voice_session_id and voice_session_id == self._active_session_id:
            self._session_receipt_count += 1
        # Interleave the execution into the transcript journal so one file
        # reads as the full session: what was said AND what was done.
        self._journal_transcript_line(
            {
                "voiceSessionId": voice_session_id or "",
                "role": "tool",
                "verb": verb,
                "ok": ok,
                "text": summary,
                "lane": lane,
            }
        )
        self._emit({"type": "voice_receipt", "receipt": receipt.to_dict()})
        return receipt

    def _emit_tool_result(
        self,
        voice_session_id: Optional[str],
        call_id: str,
        *,
        ok: bool,
        output: str,
        receipt: Optional[Receipt] = None,
        say: Optional[str] = None,
        needs_confirm: Optional[dict[str, Any]] = None,
        image_b64: Optional[str] = None,
        image_w: Optional[int] = None,
        image_h: Optional[int] = None,
    ) -> None:
        event: dict[str, Any] = {
            "type": "voice_tool_result",
            "callId": call_id,
            "ok": ok,
            "output": output,
        }
        if voice_session_id:
            event["voiceSessionId"] = voice_session_id
        if say:
            event["say"] = say
        if receipt is not None:
            event["receipt"] = receipt.to_dict()
        if needs_confirm is not None:
            event["needsConfirm"] = needs_confirm
        # Contract §12.1: the grid-overlaid screenshot (api_dims PNG,
        # base64) rides on the event only for computer.* results; the
        # renderer injects it as an input_image and dedupes stale ones.
        if image_b64:
            event["imageB64"], event["imageMime"] = _fit_image(image_b64)
            if isinstance(image_w, int):
                event["imageW"] = image_w
            if isinstance(image_h, int):
                event["imageH"] = image_h
        self._emit(event)
