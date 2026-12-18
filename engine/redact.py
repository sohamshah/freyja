"""Secret redaction for tool results, logs, events and compaction.

Sweep common credential / token shapes and replace with `[REDACTED]`.
Every tool result passes through here before it becomes a message
(engine/tools.py ToolRegistry.execute), so a key a command prints never
reaches the model provider, the transcript, the events log, an export or
a Slack card. Compaction also runs it on its input and on the summary
(LLMs sometimes echo back credentials verbatim even when prompted not to).

Pattern set intentionally narrow — we want low false-positive rate
because over-redaction makes results useless and a model that rewrites a
file from a redacted read writes the marker back. Add patterns as we
encounter leaks in practice.

Shapes alone miss keys with no fixed prefix, so two exact-value lists
are also replaced wherever they appear:

  * the values of secret env vars this process holds (names matching
    SECRET_ENV_NAME: KEY, TOKEN, SECRET, PASSWORD, ...);
  * values the token stores register at runtime (register_secret), such
    as MCP OAuth access tokens, which never sit in the environment.

Cost: under 2 ms for 100 KB of tool output (tests/test_redact.py).
"""

from __future__ import annotations

import dataclasses
import logging
import os
import re
import threading
from typing import Any

# Each pattern is (compiled regex, replacement). Every regex starts with
# a literal, so the engine scans for it at about 0.04 ms per 100 KB; a
# leading character class, `\b` or `(?i)` costs ten times that. A
# lookbehind placed after the literal refuses a match inside a longer
# word ("task-…" is not an "sk-" key). Order matters: more specific
# patterns first so e.g. an Anthropic key isn't caught by the generic
# bearer-token catch-all.
_PATTERNS: list[tuple[re.Pattern[str], Any]] = [
    # Anthropic API keys
    (re.compile(r"sk-ant-[a-zA-Z0-9_-]{90,}"), "[REDACTED:anthropic_key]"),
    # Groq, xAI, Cerebras, Fireworks, Google
    (re.compile(r"gsk_[A-Za-z0-9]{40,}"), "[REDACTED:groq_key]"),
    (re.compile(r"xai-[A-Za-z0-9]{40,}"), "[REDACTED:xai_key]"),
    (re.compile(r"csk-[A-Za-z0-9]{30,}"), "[REDACTED:cerebras_key]"),
    (re.compile(r"fw_(?<![A-Za-z0-9]fw_)[A-Za-z0-9]{20,}"), "[REDACTED:fireworks_key]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "[REDACTED:google_key]"),
    # OpenAI-style keys (sk-..., sk-proj-..., sk-svcacct-..., OpenRouter
    # sk-or-v1-..., DeepSeek's 32-hex sk-...)
    (re.compile(r"sk-(?<![A-Za-z0-9_-]sk-)[A-Za-z0-9_-]{32,}"), "[REDACTED:openai_key]"),
    # Stripe live/test secret and restricted keys
    (re.compile(r"sk_(?<![A-Za-z0-9]sk_)(?:live|test)_[A-Za-z0-9]{20,}"), "[REDACTED:stripe_key]"),
    (re.compile(r"rk_(?<![A-Za-z0-9]rk_)(?:live|test)_[A-Za-z0-9]{20,}"), "[REDACTED:stripe_key]"),
    # AWS access keys
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws_access_key]"),
    # GitHub tokens (gh auth token, git credential fill, hosts.yml)
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{36,251}"), "[REDACTED:github_token]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{50,}"), "[REDACTED:github_token]"),
    (re.compile(r"glpat-[A-Za-z0-9_-]{20,}"), "[REDACTED:gitlab_token]"),
    # npm, Hugging Face, Replicate, Perplexity, SendGrid
    (re.compile(r"npm_[A-Za-z0-9]{36}"), "[REDACTED:npm_token]"),
    (re.compile(r"hf_(?<![A-Za-z0-9]hf_)[A-Za-z0-9]{30,}"), "[REDACTED:huggingface_token]"),
    (re.compile(r"r8_[A-Za-z0-9]{37}"), "[REDACTED:replicate_token]"),
    (re.compile(r"pplx-[A-Za-z0-9]{40,}"), "[REDACTED:perplexity_key]"),
    (re.compile(r"SG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}"), "[REDACTED:sendgrid_key]"),
    # Slack tokens (bot, user, app, refresh) and incoming webhooks
    (re.compile(r"xox[abprse]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack_token]"),
    (re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]{20,}"),
     "hooks.slack.com/services/[REDACTED:slack_webhook]"),
    # JWTs
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
     "[REDACTED:jwt]"),
    # Credentials inside a URL of any scheme: https://user:token@host,
    # postgres://user:pass@host, redis://:pass@host. Template placeholders
    # ({password}, ${PASS}, <token>, %s) are not secrets and stay readable.
    (re.compile(r"(://)[^/\s:@'\"{}$<>%]*:[^/\s@'\"{}$<>%]+@"),
     r"\1[REDACTED:url_credentials]@"),
    # Private key blocks
    (re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    ), "[REDACTED:private_key]"),
]

# Case-insensitive patterns run only when the lowercased text holds their
# keyword: `(?i)` stops the regex engine from scanning for a literal.
_KEYWORD_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    # AWS secret keys (40 chars base64ish, hard to distinguish without
    # context) — only when prefixed by the clear keyword.
    ("aws_secret_access_key",
     re.compile(r'(?i)(aws_secret_access_key\s*[:=]\s*["\']?)([A-Za-z0-9/+=]{40})'),
     r"\1[REDACTED:aws_secret]"),
    # Generic bearer-shaped (40+ chars of high entropy after "Bearer ")
    ("bearer", re.compile(r'(?i)(bearer\s+)([A-Za-z0-9_.\-=]{40,})'), r"\1[REDACTED:bearer]"),
    # HTTP basic auth header, as `curl -v` prints it
    ("authorization", re.compile(r'(?i)(authorization:\s*basic\s+)([A-Za-z0-9+/=]{16,})'),
     r"\1[REDACTED:basic_auth]"),
]


# A dotenv / `env` line whose name says it holds a secret and whose value
# is one bare word: `export DB_PASSWORD=hunter2hunter2`. The value must
# end the line, so code such as `API_KEY = os.environ[...]` is left alone.
# One literal-first regex per keyword; the callback checks that the line
# up to the keyword is an upper-case name.
_DOTENV_NAME_HEAD = re.compile(r"[ \t]*(?:export[ \t]+)?[A-Z0-9_]*")


def _dotenv_sub(m: re.Match[str]) -> str:
    line_start = m.string.rfind("\n", 0, m.start()) + 1
    if not _DOTENV_NAME_HEAD.fullmatch(m.string, line_start, m.start()):
        return m.group(0)
    quote = m.group(2)
    return f"{m.group(1)}{quote}[REDACTED:env_value]{quote}"


_PATTERNS += [
    (re.compile(
        "(" + keyword + r"[A-Z0-9_]*[ \t]*=[ \t]*)(['\"]?)([^\s'\"\[]{8,})\2[ \t]*$", re.M
    ), _dotenv_sub)
    for keyword in ("KEY", "TOKEN", "SECRET", "PASS", "CREDENTIAL", "AUTH(?!OR)")
]


# Env var names that hold credentials. Shared with bridge/process_env.py,
# which strips these names from the environment of every tool subprocess.
# AUTH(?!OR) skips GIT_AUTHOR_NAME.
SECRET_ENV_NAME = re.compile(
    r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|BEARER|COOKIE|AUTH(?!OR)",
    re.I,
)
_MIN_SECRET_LEN = 16

# Exact values registered by token stores (MCP OAuth, Slack OAuth) that
# never sit in os.environ. value -> label.
_REGISTERED: dict[str, str] = {}
_REGISTERED_LOCK = threading.Lock()


def register_secret(value: Any, label: str) -> None:
    """Redact ``value`` wherever it appears from now on. For credentials a
    token store loads from disk; env vars are found without registering."""
    if not isinstance(value, str):
        return
    value = value.strip()
    if len(value) < _MIN_SECRET_LEN or value.startswith("/"):
        return
    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)[:60] or "secret"
    with _REGISTERED_LOCK:
        _REGISTERED.setdefault(value, safe_label)


_env_cache: tuple[int, int, list[tuple[str, str]]] | None = None


def _env_fingerprint() -> int:
    data = getattr(os.environ, "_data", None)  # bytes on POSIX; hashes are cached
    return hash(tuple((data if isinstance(data, dict) else os.environ).items()))


def _env_secret_values() -> list[tuple[str, str]]:
    """(value, name) for every secret-looking env var and registered
    secret, longest value first so a value that contains another is
    replaced whole. Cached until the environment or the registered set
    changes: the bridge redacts every event it emits."""
    global _env_cache  # noqa: PLW0603
    fingerprint = _env_fingerprint()
    cached = _env_cache
    if cached is not None and cached[0] == fingerprint and cached[1] == len(_REGISTERED):
        return cached[2]
    found: dict[str, str] = {}
    for name, value in os.environ.items():
        value = (value or "").strip()
        if len(value) >= _MIN_SECRET_LEN and SECRET_ENV_NAME.search(name) and not value.startswith("/"):
            found.setdefault(value, name)
    if _REGISTERED:
        with _REGISTERED_LOCK:
            for value, label in _REGISTERED.items():
                found.setdefault(value, label)
    values = sorted(found.items(), key=lambda kv: -len(kv[0]))
    _env_cache = (fingerprint, len(_REGISTERED), values)
    return values


def _redact_shapes(text: str) -> str:
    out = text
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    lowered = out.lower()
    for keyword, pattern, replacement in _KEYWORD_PATTERNS:
        if keyword in lowered:
            out = pattern.sub(replacement, out)
    return out


def has_secret_shape(text: str) -> bool:
    """True when ``text`` holds a known credential shape (a key prefix, a
    JWT, a URL with a password). Env values are not consulted."""
    return bool(text) and _redact_shapes(text) != text


def redact_sensitive_text(text: str) -> str:
    """Apply every redaction pattern, then replace the values of secret
    env vars and registered secrets. Returns the input unchanged if
    nothing matches, so it's safe to call indiscriminately."""
    if not text:
        return text
    out = _redact_shapes(text)
    for value, name in _env_secret_values():
        if value in out:
            out = out.replace(value, f"[REDACTED:{name}]")
    return out


def redact_tool_content(content: Any) -> Any:
    """Redact a tool result's content: a string, or a list of content
    blocks whose text blocks are redacted (images and other blocks pass
    through untouched). Returns the same object when nothing changed."""
    if isinstance(content, str):
        return redact_sensitive_text(content)
    if not isinstance(content, list):
        return content
    changed = False
    out: list[Any] = []
    for block in content:
        text = getattr(block, "text", None)
        if isinstance(text, str) and getattr(block, "type", "text") == "text":
            clean = redact_sensitive_text(text)
            if clean != text:
                changed = True
                try:
                    block = dataclasses.replace(block, text=clean)
                except TypeError:
                    try:
                        block.text = clean
                    except Exception:  # noqa: BLE001
                        pass
        elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            clean = redact_sensitive_text(block["text"])
            if clean != block["text"]:
                changed = True
                block = {**block, "text": clean}
        out.append(block)
    return out if changed else content


# Event fields that carry tool output or log text, by event type. Binary
# payloads (base64 images) are never touched: a key shape can occur in
# base64 by chance, and rewriting it would corrupt the image.
_BINARY_KEYS = frozenset({"pngBase64", "imageB64", "dataBase64", "data", "base64", "b64"})


def redact_value(value: Any) -> Any:
    """Deep copy of ``value`` with every string redacted, leaving base64
    image fields alone. Returns the same object when nothing changed."""
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        changed = False
        for key, item in value.items():
            new = item if key in _BINARY_KEYS else redact_value(item)
            changed = changed or new is not item
            out[key] = new
        return out if changed else value
    if isinstance(value, list):
        items = [redact_value(item) for item in value]
        if any(new is not old for new, old in zip(items, value)):
            return items
        return value
    return value


class RedactingLogFilter(logging.Filter):
    """Logging filter that redacts each record's formatted message. Attach
    it to a handler that writes a file or a launchd-captured stream."""

    def filter(self, record: logging.LogRecord) -> bool:  # noqa: A003
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            return True
        clean = redact_sensitive_text(message)
        if clean != message:
            record.msg, record.args = clean, None
        return True
