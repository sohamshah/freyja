"""Secret redaction: every key shape we have leaked, plus env values."""

import time
from pathlib import Path

from engine.redact import redact_sensitive_text, register_secret


def test_redacts_leaked_shapes_and_env_values(monkeypatch):
    monkeypatch.setenv("SOME_SERVICE_TOKEN", "plainvalue-with-no-prefix-123")
    register_secret("mcp-oauth-opaque-access-token-0001", "mcp_oauth_linear")
    leaked = [
        "sk-ant-api03-" + "a" * 95,
        "sk-svcacct-" + "b" * 60,
        "gho_" + "c" * 36,
        "csk-" + "d" * 40,
        "gsk_" + "e" * 52,
        "xai-" + "f" * 80,
        "fw_" + "g" * 24,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",  # gitleaks:allow (a fake test JWT)
        "plainvalue-with-no-prefix-123",
        "mcp-oauth-opaque-access-token-0001",
    ]
    text = "out: " + " | ".join(leaked) + " | git clone https://x-access-token:abc123secret@github.com/o/r"
    # What `gh auth status -t`, `git credential fill` and a read .env print.
    text += "\n  - Token: gho_" + "h" * 36
    text += "\nprotocol=https\nhost=github.com\npassword=ghs_" + "i" * 36
    text += "\nexport DB_PASSWORD=hunter2hunter2\nDATABASE_URL=postgres://admin:pgpass99@db/app"
    out = redact_sensitive_text(text)
    for secret in leaked + ["abc123secret", "h" * 36, "i" * 36, "hunter2hunter2", "pgpass99"]:
        assert secret not in out
    assert "[REDACTED:SOME_SERVICE_TOKEN]" in out
    assert "github.com/o/r" in out and "DB_PASSWORD=" in out and "@db/app" in out


def test_leaves_ordinary_text_alone(monkeypatch):
    monkeypatch.setenv("HOME_PATH_KEY", "/Users/someone/projects/thing")
    text = "\n".join([
        "ls /Users/someone/projects/thing && echo token=short fw_x",
        "API_KEY = os.environ.get('ANTHROPIC_API_KEY')",
        "url = f'{scheme}://{user}:{password}@{host}'",
        "task-queue-worker-processing-pipeline-v2-extra-long",
        "GIT_AUTHOR_EMAIL=someone@example.com",
        "git clone git@github.com:o/r.git",
    ])
    assert redact_sensitive_text(text) == text


def test_a_100kb_tool_result_costs_a_few_milliseconds_at_most():
    text = (Path(__file__).resolve().parents[1] / "engine" / "runner.py").read_text()
    text = (text * (100_000 // len(text) + 1))[:100_000]
    best = min(_timed(redact_sensitive_text, text) for _ in range(5))
    # About 1.5 ms on an M-series Mac; the bound catches a pattern that
    # backtracks or loses its literal prefix, not normal machine noise.
    assert best < 0.015


def _timed(fn, arg) -> float:
    start = time.perf_counter()
    fn(arg)
    return time.perf_counter() - start
