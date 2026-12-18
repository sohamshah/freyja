"""Tool subprocesses never inherit the keys and tokens the bridge holds
(security review K3, S4): one `env` call used to put every provider key
and Slack token into the transcript and the provider request."""

from __future__ import annotations

from bridge.process_env import child_env
from bridge.tools.bash_tool import BashTool

_SECRETS = {
    "ANTHROPIC_API_KEY": "sk-ant-api03-" + "a" * 95,
    "SLACK_BOT_TOKEN": "xoxb-1111-2222-" + "b" * 24,
    "SLACK_USER_TOKEN": "xoxp-1111-2222-" + "c" * 24,
    "FREYJA_INPUT_TOKEN": "d" * 32,
    "DATABASE_URL": "postgres://admin:" + "e" * 20 + "@db.internal/app",
}


def _set(monkeypatch, values):
    for name, value in values.items():
        monkeypatch.setenv(name, value)


async def test_printenv_in_the_bash_tool_shows_no_keys_or_slack_tokens(monkeypatch, tmp_path):
    _set(monkeypatch, _SECRETS)
    monkeypatch.setenv("SSH_AUTH_SOCK", "/private/tmp/agent.sock")
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "false")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_" + "f" * 36)
    monkeypatch.setenv("FREYJA_TOOL_ENV_PASSTHROUGH", "GITHUB_TOKEN")

    result = await BashTool(working_dir=str(tmp_path)).execute(
        "c1", {"command": "printenv", "summary": "list env"}
    )

    assert not result.is_error
    names = {line.split("=", 1)[0] for line in result.content.splitlines() if "=" in line}
    assert not names & set(_SECRETS)
    for value in _SECRETS.values():
        assert value not in result.content
    # What tools legitimately need stays, and the opt-in passes through.
    assert {"PATH", "HOME", "SSH_AUTH_SOCK", "TOKENIZERS_PARALLELISM", "GITHUB_TOKEN"} <= names


def test_harness_runtimes_keep_the_users_keys_but_not_freyjas(monkeypatch):
    _set(monkeypatch, _SECRETS)

    env = child_env(inherit_secrets=True)

    assert env["ANTHROPIC_API_KEY"] == _SECRETS["ANTHROPIC_API_KEY"]
    assert "SLACK_BOT_TOKEN" not in env and "FREYJA_INPUT_TOKEN" not in env
