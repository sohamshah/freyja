"""Helpers for spawning child processes from the Freyja bridge.

The Electron app launches the bridge with these env vars set so the
bundled CPython can find its standard library:

    PYTHONHOME=/Applications/Freyja.app/Contents/Resources/python-bundle
    PYTHONPATH=/Applications/Freyja.app/Contents/Resources:...
    VIRTUAL_ENV=/Applications/Freyja.app/Contents/Resources/python-bundle

These are CORRECT for the bridge itself. They are POISON for any other
Python the bridge spawns — system `/usr/bin/python3`, a user's `uv`-
managed venv, a sub-agent's MCP server, the gateway daemon's children,
any `python` invoked from the agent's bash tool — because the inherited
PYTHONHOME points those interpreters at Freyja's bundle as their
stdlib root, where `encodings`, `os`, etc. are not in the layout the
foreign interpreter expects, and they abort at startup with:

    ModuleNotFoundError: No module named 'encodings'
    Fatal Python error: Failed to import encodings module

Documented incident (Jun 1 2026): the gateway daemon's `daemon.log`
accumulated 37,674 lines of this exact crash because every child it
spawned inherited the bundle's PYTHONHOME. The agent's bash tool also
exhibited it whenever the model tried to run `/usr/bin/python3` for
quick scripting.

Rule: when spawning ANY subprocess from the bridge, use `child_env()`.

Secrets (security review K3). The bridge holds every provider key, the
Slack tokens and the screen and input proxy tokens in its environment.
A child that inherited them could print them (`env`, `printenv`) and
one `env` call put every key into the transcript, the provider request
and the eval files. So `child_env()` also drops every variable whose
name looks like a credential (engine.redact.SECRET_ENV_NAME: KEY,
TOKEN, SECRET, PASSWORD, ...) or whose value holds a known key shape
(a URL with a password, an `sk-`/`ghp_`/`xox` token). Path values
(SSH_AUTH_SOCK, GOOGLE_APPLICATION_CREDENTIALS), on/off flags and small
numbers (MAX_OUTPUT_TOKENS=32000) stay.

Opt-in: FREYJA_TOOL_ENV_PASSTHROUGH names the variables a user wants
their tools to see anyway, comma- or space-separated, for example
`FREYJA_TOOL_ENV_PASSTHROUGH=GITHUB_TOKEN,OPENAI_API_KEY` in
~/.freyja/.env. Values the caller passes in `extra` (an MCP server's
declared env) are always kept.

Harness runtimes (Claude Code, Codex) authenticate with the user's own
provider key, and their MCP servers read the user's tokens from the
environment, so they pass `inherit_secrets=True`: they keep those and
lose only the credentials Freyja itself holds (SLACK_* and FREYJA_*).
"""

from __future__ import annotations

import os
import re

from engine.redact import SECRET_ENV_NAME, has_secret_shape

# Env vars that point at the Freyja Python bundle. Stripping them means
# any spawned interpreter falls back to its own embedded path config —
# correct for system pythons, venvs the user controls, harness CLIs
# that spawn their own MCP children, etc.
_LEAKED_PYTHON_ENV_VARS = frozenset({
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "PYTHONSTARTUP",
    "PYTHONEXECUTABLE",
})

PASSTHROUGH_ENV_VAR = "FREYJA_TOOL_ENV_PASSTHROUGH"

# Values that are switches, not secrets (TOKENIZERS_PARALLELISM=false).
_FLAG_VALUES = frozenset({"", "0", "1", "true", "false", "yes", "no", "on", "off"})

# Credentials Freyja itself holds: kept even from the harness runtimes.
_FREYJA_HELD_PREFIXES = ("SLACK_", "FREYJA_")


def _passthrough_names() -> set[str]:
    raw = os.environ.get(PASSTHROUGH_ENV_VAR, "")
    return {name for name in re.split(r"[\s,]+", raw) if name}


def is_secret_env(name: str, value: str) -> bool:
    """True when ``name=value`` looks like a credential a child process
    must not inherit."""
    stripped = (value or "").strip()
    if SECRET_ENV_NAME.search(name):
        # Paths, switches and small numbers (MAX_OUTPUT_TOKENS=32000)
        # are settings, not secrets.
        if (
            stripped.startswith(("/", "~"))
            or stripped.lower() in _FLAG_VALUES
            or (stripped.isdigit() and len(stripped) <= 10)
        ):
            return False
        return True
    return has_secret_shape(stripped)


def child_env(
    extra: dict[str, str] | None = None,
    *,
    inherit_secrets: bool = False,
) -> dict[str, str]:
    """Return a copy of `os.environ` without Freyja's Python vars and
    without credentials, with `extra` overrides applied on top.

    Use this for every `create_subprocess_*` / `subprocess.run` /
    `subprocess.Popen` call in the bridge. The contract:

      * PYTHONHOME / PYTHONPATH / VIRTUAL_ENV / PYTHONSTARTUP /
        PYTHONEXECUTABLE are stripped so non-bundle pythons don't
        crash on launch.
      * Credential-looking variables are stripped (see the module
        docstring), except the names listed in
        FREYJA_TOOL_ENV_PASSTHROUGH. With `inherit_secrets=True` only
        Freyja's own (SLACK_*, FREYJA_*) are stripped.
      * Everything else is inherited verbatim (PATH, HOME, LANG,
        SSH_AUTH_SOCK, the user's shell setup, etc.).
      * `extra` is applied last so call-site overrides win (e.g. a
        harness adapter setting `NO_COLOR=1`, `TERM=dumb`, or an MCP
        server's declared `${VAR}` env).

    If you genuinely want the bundle's PYTHONHOME (e.g. you're spawning
    the bridge's own python to run a Freyja helper script), pass it
    back in via `extra`.
    """
    passthrough = _passthrough_names()
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        if name in _LEAKED_PYTHON_ENV_VARS:
            continue
        if name not in passthrough and is_secret_env(name, value):
            if not inherit_secrets or name.startswith(_FREYJA_HELD_PREFIXES):
                continue
        env[name] = value
    if extra:
        env.update(extra)
    return env
