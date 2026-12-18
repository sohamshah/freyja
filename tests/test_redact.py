"""Secret redaction: every key shape we have leaked, plus env values."""

from engine.redact import redact_sensitive_text


def test_redacts_leaked_shapes_and_env_values(monkeypatch):
    monkeypatch.setenv("SOME_SERVICE_TOKEN", "plainvalue-with-no-prefix-123")
    leaked = [
        "sk-ant-api03-" + "a" * 95,
        "sk-svcacct-" + "b" * 60,
        "gho_" + "c" * 36,
        "csk-" + "d" * 40,
        "gsk_" + "e" * 52,
        "xai-" + "f" * 80,
        "fw_" + "g" * 24,
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "plainvalue-with-no-prefix-123",
    ]
    text = "out: " + " | ".join(leaked) + " | git clone https://x-access-token:abc123secret@github.com/o/r"
    out = redact_sensitive_text(text)
    for secret in leaked + ["abc123secret"]:
        assert secret not in out
    assert "[REDACTED:SOME_SERVICE_TOKEN]" in out
    assert "github.com/o/r" in out


def test_leaves_ordinary_text_alone(monkeypatch):
    monkeypatch.setenv("HOME_PATH_KEY", "/Users/someone/projects/thing")
    text = "ls /Users/someone/projects/thing && echo token=short fw_x"
    assert redact_sensitive_text(text) == text
