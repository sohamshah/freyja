"""Secret redaction for compaction inputs and outputs.

Sweep common credential / token shapes and replace with `[REDACTED]`.
Used twice per compaction: once on the conversation fed to the
summarizer, once on the summary the summarizer returns (LLMs sometimes
echo back credentials verbatim even when prompted not to).

Pattern set intentionally narrow — we want low false-positive rate
because over-redaction makes summaries useless. Add patterns as we
encounter leaks in practice.

Shapes alone miss keys with no fixed prefix, so the values of secret
env vars this process holds (any name with KEY, TOKEN, SECRET,
PASSWORD or CREDENTIAL in it) are also replaced wherever they appear.
"""

from __future__ import annotations

import os
import re

# Each pattern is (compiled regex, replacement). Order matters: more
# specific patterns first so e.g. an Anthropic key isn't caught by the
# generic bearer-token catch-all.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Anthropic API keys
    (re.compile(r"sk-ant-[a-zA-Z0-9_-]{90,}"), "[REDACTED:anthropic_key]"),
    # Groq, xAI, Cerebras, Fireworks, Google
    (re.compile(r"gsk_[A-Za-z0-9]{40,}"), "[REDACTED:groq_key]"),
    (re.compile(r"xai-[A-Za-z0-9]{40,}"), "[REDACTED:xai_key]"),
    (re.compile(r"csk-[A-Za-z0-9]{30,}"), "[REDACTED:cerebras_key]"),
    (re.compile(r"\bfw_[A-Za-z0-9]{20,}"), "[REDACTED:fireworks_key]"),
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), "[REDACTED:google_key]"),
    # OpenAI API keys (sk-..., sk-proj-..., sk-svcacct-...)
    (re.compile(r"sk-(?:proj-)?[A-Za-z0-9_-]{40,}"), "[REDACTED:openai_key]"),
    # AWS access keys
    (re.compile(r"AKIA[0-9A-Z]{16}"), "[REDACTED:aws_access_key]"),
    # AWS secret keys (40 chars base64ish, hard to distinguish without context)
    # We only catch them when prefixed by clear keyword.
    (re.compile(r'(?i)(aws_secret_access_key\s*[:=]\s*["\']?)([A-Za-z0-9/+=]{40})'),
     r"\1[REDACTED:aws_secret]"),
    # GitHub tokens
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{36,251}"), "[REDACTED:github_token]"),
    (re.compile(r"github_pat_[A-Za-z0-9_]{50,}"), "[REDACTED:github_token]"),
    # Slack tokens (bot, user, app, refresh)
    (re.compile(r"xox[abprse]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack_token]"),
    # JWTs
    (re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), "[REDACTED:jwt]"),
    # Credentials inside a URL: https://user:token@host
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED:url_credentials]@"),
    # Generic bearer-shaped (40+ chars of high entropy after "Bearer "/"token=")
    (re.compile(r'(?i)(bearer\s+)([A-Za-z0-9_.\-=]{40,})'), r"\1[REDACTED:bearer]"),
    # Private key blocks
    (re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
    ), "[REDACTED:private_key]"),
]


_SECRET_ENV_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|BEARER", re.I)
_MIN_SECRET_LEN = 16


def _env_secret_values() -> list[tuple[str, str]]:
    """(value, name) for every secret-looking env var, longest value first
    so a value that contains another is replaced whole."""
    found = {}
    for name, value in os.environ.items():
        value = (value or "").strip()
        if len(value) >= _MIN_SECRET_LEN and _SECRET_ENV_NAME.search(name) and not value.startswith("/"):
            found.setdefault(value, name)
    return sorted(found.items(), key=lambda kv: -len(kv[0]))


def redact_sensitive_text(text: str) -> str:
    """Apply every redaction pattern, then replace the values of secret
    env vars. Returns the input unchanged if nothing matches, so it's
    safe to call indiscriminately."""
    if not text:
        return text
    out = text
    for pattern, replacement in _PATTERNS:
        out = pattern.sub(replacement, out)
    for value, name in _env_secret_values():
        if value in out:
            out = out.replace(value, f"[REDACTED:{name}]")
    return out
