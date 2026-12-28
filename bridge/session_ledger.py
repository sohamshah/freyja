"""Session action ledger — runtime-authored ground truth of what an agent did.

This is the "Effect Ledger" from ``docs/GROUNDED-MEMORY-DESIGN.md``. It exists
because the agent's *live self-model of its own actions* must not depend on the
lossy, write-action-blind, opt-in context channels (tool-result pruning, the
cheap ``summarize_context`` scopes, an LLM summary). Those channels caused the
``session-mpxlhh4o`` incident where the agent built ``widget_tools.py`` (680
lines) and then told the user "everything in our conversation so far has been
read-only exploration."

The ledger is the *trust anchor*: every consequential action is captured
deterministically at the tool-result hook, written append-only to disk
(survives compaction by construction), and surfaced back into context as a
first-person ``<system-reminder>`` every turn. The agent literally cannot claim
"read-only" while ``created widget_tools.py (680 lines)`` is standing in its
current request.

Two row classes, mirroring the design's "effect vs observation" split:

  • **effect** — a consequential / irreversible action (file write/edit,
    generated image, a mutating shell command, a spawned sub-agent). Always
    kept, always injected. Small and high-signal.
  • **observation** — a look-around (read/grep/glob/web_search/web_fetch).
    Recorded compactly (target + size + the originating ``toolCallId`` so the
    full result is recall-able from ``raw_messages.jsonl``) but NOT injected,
    so 150 reads can't drown 48 writes the way they did in the incident.

This module is *pure-ish*: the class does disk I/O, but every classification /
rendering / detection helper is a free function so it can be unit-tested without
a session. The ledger lives in ``bridge/`` (never imported by ``engine/`` — the
engine stays ignorant of bridge stores and only receives injected strings).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


# Tools whose successful result is a consequential action worth remembering as
# something the agent *did*. File mutations mirror artifact_store's
# MUTATING_FILE_TOOL_NAMES; the rest extend coverage to image generation and
# (via classify_bash_command) mutating shell commands.
EFFECT_FILE_TOOLS = frozenset({"write_file", "edit_file", "edit_json"})
EFFECT_OTHER_TOOLS = frozenset({"generate_image", "generate_svg", "generate_sound_effect"})

# Tools that look around but don't change the world.
OBSERVATION_TOOLS = frozenset({
    "read_file", "grep", "glob", "list_directory",
    "web_search", "web_fetch", "fetch_url", "view_image",
    "twitter_search",
})
# Of the observations, only *research* (external lookups) is worth a durable
# ledger row — the user explicitly wanted "research / web search done" kept.
# Local reads/greps are high-volume noise already recoverable via `recall`
# over raw_messages.jsonl, so we don't persist a row for them (keeps the
# ledger high-signal and small).
RESEARCH_TOOLS = frozenset({"web_search", "web_fetch", "fetch_url", "twitter_search"})

# Mutating shell verbs. A bash command matching one of these is an effect; any
# other bash command (ls, cat, git status, grep, …) is treated as an
# observation and left out of the injected reminder. High-recall heuristic — we
# would rather over-capture a shell effect than silently miss one (the incident
# proved silence is the dangerous failure). A future upgrade can replace this
# with a `git status --porcelain` before/after delta for exact file attribution.
_BASH_EFFECT_PATTERNS = (
    r"\bgit\s+(commit|push|merge|rebase|reset|checkout\s+-b|cherry-pick|tag|apply|am|revert|stash\s+(push|pop|apply)|clean)\b",
    # Output redirection into a file (not >&2). `->`, `=>` and `>=` are
    # arrows and comparisons (jq, gcloud filters, code in -c strings), not
    # redirects.
    r"(^|[^>=\-])>>?(?![=&]|\s*&)\s*[^\s|&]+",
    r"\btee\b",
    # `dd=$(dirname $p)` and `echo $dd` set and read a variable; no `dd` runs.
    r"(?<![${])\b(mkdir|mv|cp|rm|rmdir|ln|touch|chmod|chown|truncate|dd|sed\s+-i|patch)\b(?!=)",
    r"\b(npm|pnpm|yarn|bun)\s+(i|install|add|remove|ci|run\s+build)\b",
    r"\b(uv|pip|pip3|poetry)\s+(install|add|sync|remove)\b",
    r"\b(make|cargo|go)\s+(build|install|run|test|generate)\b",
    r"\bdocker\s+(build|run|compose)\b",
    r"\balembic\s+(upgrade|downgrade|revision)\b",
)
_BASH_EFFECT_RE = re.compile("|".join(_BASH_EFFECT_PATTERNS), re.IGNORECASE)
# Redirects that discard or merge output (2>/dev/null, &>/dev/null, >&2,
# 2>&1) write no file. They are stripped before matching so they don't turn a
# read-only command into an effect — they were most of one session's shell
# "actions".
_BASH_HARMLESS_REDIRECT_RE = re.compile(
    r"(?:\d+|&)?>>?\s*(?:/dev/(?:null|stdout|stderr)\b|&(?:\d+|-))"
)
# A heredoc body and a quoted string are data: python fed to `python3 -`,
# SQL, a sed or jq program, a message. A `>` or a verb in them is not a
# shell write — `if n > 50:` in heredoc python, `s/x/<REDACTED>/` in a sed
# script and `'MM-DD'` in SQL all made read-only commands into "actions".
# The data is set aside, and only a script in it that writes files counts.
# A command that runs a nested shell (`bash -c '…'`, `ssh host '…'`) keeps
# its quotes, because there the quoted text is shell code.
_HEREDOC_START_RE = re.compile(r"(?<!<)<<-?\s*(['\"]?)([A-Za-z_][\w.-]*)\1")
# A command word, not a path or file name (config.fish, ~/.ssh, deploy.sh).
_NESTED_CODE_RE = re.compile(r"(?<![\w.\-])(?:(?:ba|z|k|da|fi)?sh|ssh|eval|su)(?=\s|$|<)")
_SCRIPT_WRITE_RE = re.compile(
    # awk's `print $0 > "out"` (python's print always takes a parenthesis)
    r"\bprintf?(?:\s+[^(\s;{}\n][^;{}\n]*)?\s*>"
    r"|\bopen\((?:[^()\n]|\([^()\n]*\))*?,\s*(?:mode\s*=\s*)?['\"][bt]?[wax][bt+]?['\"]"
    r"|\.(?:write_text|write_bytes|touch|mkdir|unlink|rmdir)\("
    r"|\bos\.(?:remove|unlink|rename|replace|makedirs|mkdir|rmdir)\("
    r"|\bshutil\.(?:copy\w*|move|rmtree)\("
    r"|\b(?:writeFile|appendFile|mkdir|rm|unlink|rename|copyFile)(?:Sync)?\("
)
# Quoted text is swapped for this placeholder (holding the text's index), so a
# quoted redirect target (`> "deps_$2.json"`) can still be read back.
_DATA_MARK_RE = re.compile("\x01(\\d+)\x01")


def _quote_end(code: str, i: int) -> int:
    """Index of the quote closing the one at ``code[i]``, or -1. Inside
    double quotes, `$(…)` and backticks nest their own quoting."""
    if code[i] == "'":
        return code.find("'", i + 1)
    j, n = i + 1, len(code)
    while j < n:
        c = code[j]
        if c == "\\":
            j += 2
        elif c == '"':
            return j
        elif code.startswith("$(", j):
            depth, j = 1, j + 2
            while j < n and depth:
                c = code[j]
                if c == "\\":
                    j += 1
                elif c in "'\"":
                    j = _quote_end(code, j)
                    if j < 0:
                        return -1
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                j += 1
        elif c == "`":
            j = code.find("`", j + 1)
            if j < 0:
                return -1
            j += 1
        else:
            j += 1
    return -1


def _split_shell_data(command: str) -> tuple[str, list[str], bool]:
    """Split ``command`` into its shell code and the data it carries.

    Heredoc bodies are dropped from the code and quoted strings are replaced
    with a placeholder; both go to the data list. The flag is False, and the
    command comes back unchanged, when it runs nested shell code or its
    quotes don't balance, so the caller over-counts rather than misses a
    write.
    """
    code_lines: list[str] = []
    data: list[str] = []
    pending: list[str] = []  # heredoc delimiters still waiting for their body
    body: list[str] = []
    for line in command.split("\n"):
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
                data.append("\n".join(body))
                body = []
            else:
                body.append(line)
            continue
        code_lines.append(line)
        pending.extend(m.group(2) for m in _HEREDOC_START_RE.finditer(line))
    if pending:
        return command, [], False
    code = "\n".join(code_lines)
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if c == "\\":
            out.append(code[i:i + 2])
            i += 2
            continue
        if c in "'\"":
            j = _quote_end(code, i)
            if j < 0:
                return command, [], False
            out.append(f"\x01{len(data)}\x01")
            data.append(code[i + 1:j])
            i = j + 1
            continue
        out.append(c)
        i += 1
    code = "".join(out)
    if _NESTED_CODE_RE.search(code):
        return command, [], False
    return code, data, True


# Commands that change something off this machine: an HTTP write, a GitHub
# write, a cluster or cloud change. Matched per command, on words rather
# than text, so a GET, a POST that only sends a filter, `--help` and
# `--dry-run` stay reads.
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|&\n()`]")
_HTTP_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LOOPBACK_URL_RE = re.compile(
    r"^(?:https?://)?(?:localhost|127\.\d+\.\d+\.\d+|0\.0\.0\.0|\[::1\])(?:[:/?#]|$)", re.IGNORECASE
)
_URL_RE = re.compile(r"^(?:https?://|(?:localhost|127\.\d+\.\d+\.\d+)[:/])", re.IGNORECASE)
# POST endpoints that only answer a question: search and query APIs, and
# model inference (a vulnerability lookup and a model probe were the only
# false writes in ~15k real commands).
_QUERY_POST_RE = re.compile(
    r"(?:/(?:_search|search|query|query_range|_count|graphql|v1/messages|v1/messages/count_tokens"
    r"|chat/completions|v1/completions|v1/embeddings|v1/responses)"
    r"|:(?:predict|rawPredict|streamRawPredict|generateContent|streamGenerateContent|countTokens))"
    r"/?(?:[?#]|$)"
)
_GH_WRITES = {
    "pr": {"create", "merge", "review", "comment", "close", "edit", "reopen", "ready",
           "lock", "unlock"},
    "issue": {"create", "comment", "close", "edit", "reopen", "delete", "transfer", "lock",
              "unlock", "pin", "unpin"},
    "release": {"create", "delete", "edit", "upload"},
    "repo": {"create", "delete", "edit", "fork", "rename", "archive"},
    "workflow": {"run", "enable", "disable"},
    "run": {"rerun", "cancel", "delete"},
    "secret": {"set", "delete"},
    "variable": {"set", "delete"},
    "label": {"create", "edit", "delete"},
}
_KUBECTL_WRITES = frozenset({
    "apply", "create", "delete", "patch", "scale", "edit", "set", "replace", "label",
    "annotate", "cordon", "uncordon", "drain", "taint", "autoscale", "expose", "run",
})
_KUBECTL_READS = frozenset({
    "get", "describe", "logs", "top", "exec", "port-forward", "explain", "api-resources",
    "api-versions", "config", "version", "auth", "diff", "wait", "cp", "attach",
    "cluster-info", "events", "help", "proxy",
})
_AZ_WRITES = frozenset({"create", "delete", "update", "set", "start", "stop", "restart",
                        "purge", "upload"})
_GCLOUD_WRITES = frozenset({"create", "delete", "update", "deploy", "patch", "set-iam-policy",
                            "add-iam-policy-binding", "remove-iam-policy-binding"})
_AWS_WRITE_OP_RE = re.compile(r"^(?:put|create|delete|update|terminate|modify)-[a-z]")


def _curl_writes(args: list[str]) -> bool:
    method = ""
    sends = upload = get = head = False
    i = 0
    while i < len(args):
        t = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else ""
        if t in ("-X", "--request"):
            method, i = nxt, i + 1
        elif t.startswith("--request="):
            method = t.split("=", 1)[1]
        elif t.split("=", 1)[0] in ("--data", "--data-raw", "--data-binary", "--data-ascii",
                                    "--data-urlencode", "--json", "--form", "--form-string"):
            sends = True
        elif t == "--upload-file":
            upload = True
        elif t == "--get":
            get = True
        elif t == "--head":
            head = True
        elif len(t) > 1 and t[0] == "-" and t[1] != "-":
            for j, ch in enumerate(t[1:], start=2):
                if ch in "dF":
                    sends = True
                elif ch == "X":
                    method = t[j:] or nxt
                elif ch == "T":
                    upload = True
                elif ch == "G":
                    get = True
                    continue
                elif ch == "I":
                    head = True
                    continue
                elif ch in "sSLfkvinqN#":
                    continue
                break  # the rest of the word (or the next one) is this flag's value
        i += 1
    if method:
        verb = method.upper()
    elif head or get:
        verb = "GET"
    elif upload:
        verb = "PUT"
    else:
        verb = "POST" if sends else "GET"
    if verb == "POST":
        urls = [a for a in args if _URL_RE.match(a)]
        if urls and all(_QUERY_POST_RE.search(u) for u in urls) and not any(
            re.search(r"\bmutation\b", a) for a in args
        ):
            return False
    return verb in _HTTP_WRITE_METHODS


def _wget_writes(args: list[str]) -> bool:
    for i, t in enumerate(args):
        if t.startswith(("--post-data", "--post-file")):
            return True
        if t == "--method" and i + 1 < len(args):
            return args[i + 1].upper() in _HTTP_WRITE_METHODS
        if t.startswith("--method="):
            return t.split("=", 1)[1].upper() in _HTTP_WRITE_METHODS
    return False


def _httpie_writes(args: list[str]) -> bool:
    positional = [t for t in args if not t.startswith("-")]
    if positional and positional[0].upper() in _HTTP_WRITE_METHODS | {"GET", "HEAD", "OPTIONS"}:
        return positional[0].upper() in _HTTP_WRITE_METHODS
    # `field=value`, `field:=json` and `field@file` send a body, so POST;
    # `name==value` is a query parameter and `Header:value` a header.
    return any(re.match(r"^[^=:@\s]+(?::=|=(?!=)|@)", t) for t in positional[1:])


def _gh_writes(args: list[str]) -> bool:
    if not args:
        return False
    if args[0] != "api":
        return len(args) > 1 and args[1] in _GH_WRITES.get(args[0], ())
    method, fields = "", False
    for i, t in enumerate(args[1:], start=1):
        if t in ("-X", "--method") and i + 1 < len(args):
            method = args[i + 1]
        elif t.startswith(("--method=", "-X")) and len(t) > 2:
            method = t.split("=", 1)[1] if "=" in t else t[2:]
        elif t in ("-f", "-F", "--field", "--raw-field", "--input") or t.startswith(
            ("-f", "-F", "--field=", "--raw-field=", "--input=")
        ):
            fields = True
    if method:
        return method.upper() in _HTTP_WRITE_METHODS
    if "graphql" in args:
        # A GraphQL query goes out as a POST too; only a mutation writes.
        return any(re.search(r"\bmutation\b", t) for t in args)
    return fields


def _kubectl_writes(args: list[str]) -> bool:
    skip = False
    for i, t in enumerate(args):
        if t.startswith("-"):
            skip = "=" not in t  # a global flag's value follows it
            continue
        if skip and t not in _KUBECTL_WRITES | _KUBECTL_READS | {"rollout"}:
            skip = False
            continue
        if t == "rollout":
            rest = [a for a in args[i + 1:] if not a.startswith("-")]
            return bool(rest) and rest[0] in ("restart", "undo", "pause", "resume")
        return t in _KUBECTL_WRITES
    return False


def _leading_words(args: list[str]) -> list[str]:
    """The subcommand path: the words before the first flag."""
    words = []
    for t in args:
        if t.startswith("-"):
            break
        words.append(t)
    return words


def _az_writes(args: list[str]) -> bool:
    if args[:1] == ["rest"]:
        for i, t in enumerate(args):
            if t in ("--method", "-m") and i + 1 < len(args):
                return args[i + 1].upper() in _HTTP_WRITE_METHODS
            if t.startswith("--method="):
                return t.split("=", 1)[1].upper() in _HTTP_WRITE_METHODS
        return False
    return any(w in _AZ_WRITES for w in _leading_words(args))


def _gcloud_writes(args: list[str]) -> bool:
    return any(w in _GCLOUD_WRITES for w in _leading_words(args))


def _aws_writes(args: list[str]) -> bool:
    words, skip = [], False
    for t in args:
        if t.startswith("-"):
            skip = "=" not in t
            continue
        if skip:
            skip = False
            continue
        words.append(t)
    if len(words) < 2:
        return False
    return bool(_AWS_WRITE_OP_RE.match(words[1])) or (
        words[0] == "s3" and words[1] in ("rm", "mv", "sync", "mb", "rb")
    )


_REMOTE_TOOLS = {
    "curl": _curl_writes, "wget": _wget_writes, "http": _httpie_writes,
    "https": _httpie_writes, "xh": _httpie_writes, "gh": _gh_writes,
    "kubectl": _kubectl_writes, "az": _az_writes, "gcloud": _gcloud_writes,
    "aws": _aws_writes,
}


def _tool_aliases(code: str) -> dict[str, str]:
    """Variables a command sets to one of the tools (`GH=/opt/homebrew/bin/gh`,
    `K=kubectl`), so `$GH pr create` reads as `gh pr create`."""
    aliases = {}
    for m in re.finditer(r"(?<![\w$])([A-Za-z_]\w*)=([^\s;&|)]+)", code):
        tool = m.group(2).strip("'\"").rsplit("/", 1)[-1]
        if tool in _REMOTE_TOOLS:
            aliases[m.group(1)] = tool
    return aliases


def _segment_writes_remotely(
    segment: str, data: list[str], aliases: dict[str, str] | None = None
) -> bool:
    """True when one shell command changes something off this machine."""
    words = [
        _DATA_MARK_RE.sub(lambda m: data[int(m.group(1))], w).strip("'\"")
        for w in segment.split()
    ]
    if any(w in ("--help", "-h") or w.startswith(("--dry-run", "--dryrun")) for w in words):
        return False
    for i, w in enumerate(words):
        var = re.fullmatch(r"\$\{?(\w+)\}?", w)
        tool = (aliases or {}).get(var.group(1), "") if var else w.rsplit("/", 1)[-1]
        check = _REMOTE_TOOLS.get(tool)
        if check is None or (i and words[i - 1] in ("which", "command", "type", "man")):
            continue
        args = words[i + 1:]
        if tool in ("curl", "wget", "http", "https", "xh"):
            urls = [a for a in args if _URL_RE.match(a)]
            if urls and all(_LOOPBACK_URL_RE.match(u) for u in urls):
                return False  # a local service, not the outside world
        return check(args)
    return False


def _writes_remotely(code: str, data: list[str]) -> bool:
    aliases = _tool_aliases(code)
    return any(
        _segment_writes_remotely(s, data, aliases) for s in _SEGMENT_SPLIT_RE.split(code)
    )


# Where a write is scratch: the temp dirs, plus the session's own project
# folder (SessionLedger.scratch_dirs). Saving `curl` output to /tmp or `az`
# listings to the project folder changes nothing the operator owns, so it
# doesn't make "everything was read-only" false.
_TEMP_DIRS = tuple(sorted({
    "/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
    "/var/folders", "/private/var/folders",
    os.path.realpath(tempfile.gettempdir()),
}))
_REDIRECT_TARGET_RE = re.compile(r"(?<![>=\-])>>?(?![=&]|\s*&)\s*([^\s|&;()<>]+)")
_FILE_VERB_RE = re.compile(r"(?<![${])\b(mkdir|touch|rm|rmdir|tee|cp|mv|ln)\b(?!=)")


def _under(path: str | None, dirs: tuple[str, ...]) -> bool:
    return bool(path) and any(path == d or path.startswith(d.rstrip("/") + "/") for d in dirs)


def _shell_path(token: str, cwd: str | None, data: list[str]) -> str | None:
    """The absolute path a shell word names, cut at its first variable or
    glob (`/tmp/itest/$id.xml` → /tmp/itest). None when nothing static is
    left or a relative path has no known directory."""
    token = _DATA_MARK_RE.sub(lambda m: data[int(m.group(1))], token)
    home = os.path.expanduser("~")
    if token == "~" or token.startswith("~/"):
        token = home + token[1:]
    for var, value in (("$HOME", home), ("${HOME}", home),
                       ("$TMPDIR", tempfile.gettempdir()), ("${TMPDIR}", tempfile.gettempdir())):
        token = token.replace(var, value)
    cut = re.search(r"[$`*?\[{~]", token)
    static = token[:cut.start()] if cut else token
    if not static:
        return None
    if not static.startswith("/"):
        if not cwd:
            return None
        static = os.path.join(cwd, static)
    return os.path.normpath(static)


def bash_writes_only_scratch(
    command: str, scratch_dirs: tuple[str, ...], cwd: str | None = None
) -> bool:
    """True when every write ``command`` makes lands under ``scratch_dirs``.

    Conservative: a write it can't place (a variable target, a relative
    path with no known directory, a verb other than a plain file verb, a
    script that writes, nested shell code) makes it False. Tracks `cd` to
    an absolute path so `cd /tmp/x && curl … > out.json` is placed.
    """
    code, data, split = _split_shell_data(_BASH_HARMLESS_REDIRECT_RE.sub(" ", command))
    if not split or any(_SCRIPT_WRITE_RE.search(d) for d in data):
        return False
    aliases = _tool_aliases(code)
    for seg in _SEGMENT_SPLIT_RE.split(code):
        words = seg.split()
        if words[:1] == ["cd"]:
            cwd = _shell_path(words[1], cwd, data) if len(words) == 2 else None
            continue
        if words[:1] in (["pushd"], ["popd"]):
            cwd = None
            continue
        for m in reversed(list(_REDIRECT_TARGET_RE.finditer(seg))):
            if not _under(_shell_path(m.group(1), cwd, data), scratch_dirs):
                return False
            seg = seg[:m.start()] + " " + seg[m.end():]
        for m in reversed(list(_FILE_VERB_RE.finditer(seg))):
            args = [w for w in seg[m.end():].split() if not w.startswith("-")]
            # cp and ln write only their last argument; mv also empties its sources.
            targets = args[-1:] if m.group(1) in ("cp", "ln") else args
            if not targets or not all(
                _under(_shell_path(t, cwd, data), scratch_dirs) for t in targets
            ):
                return False
            seg = seg[:m.start()]
        if _BASH_EFFECT_RE.search(seg) or _segment_writes_remotely(seg, data, aliases):
            return False
    return True

# Strong negative self-claims that, when the ledger holds real effects, almost
# certainly mean the agent forgot work it did. Only claims about the agent's
# work across the session count: "Nothing was written." after one guarded
# script, or "Nothing changed." after one click, is accurate reporting on a
# single run, and flagging it put false corrections in the chat. So:
#   • first-person denials ("I haven't made any edits", "I have not written any
#     files", "no recollection of making changes") and "everything so far has
#     been read-only" characterizations fire on their own — unless narrowed to
#     one place ("I haven't changed anything in prod", "…any changes to the
#     file") without a session scope;
#   • impersonal denials ("no changes were made", "nothing has been written")
#     fire only when the same sentence scopes them to the session;
#   • a "read-only" characterization without a session scope is a report on
#     the turn it ends ("Everything I did was read-only: I downloaded the
#     test reports…"), so only that turn's writes can make it false, and
#     scratch writes (temp dirs, the session's project folder) never do.
#     Narrowed to a target ("everything I ran against the staging database
#     was read-only SELECTs") it says nothing about the rest of the work.
# Text in quotes is someone's words, not a claim: the agent's correction
# 'when I said "everything I did was read-only", I meant…' fired again.
_NEG = r"(?:\s+haven['’]?t|\s+have\s+not|['’]ve\s+not)"  # perfect tense
_NEG_OR_PAST = r"(?:\s+haven['’]?t|\s+have\s+not|['’]ve\s+not|\s+didn['’]?t|\s+did\s+not)"
_SELF_CLAIM_RE = re.compile(
    r"no\s+recollection\s+of\s+(?:making|any)\s+(?:changes|edits)"
    rf"|\b(?:i|we){_NEG_OR_PAST}(?:\s+yet)?\s+(?:made|make)\s+any\s+(?:\w+\s+)?(?:changes|edits|modifications)"
    # The object must be the work itself ("anything", "any files", "any
    # code"): "I haven't changed any production permissions" denies one
    # specific thing, and fired as forgetting.
    rf"|\b(?:i|we){_NEG}(?:\s+yet)?\s+(?:written|created|edited|modified|changed|touched)\s+any(?:thing\b|\s+(?:new\s+|other\s+)?(?:files?|code|changes|edits|modifications)\b)",
    re.IGNORECASE,
)
_READ_ONLY_CLAIM_RE = re.compile(
    r"\b(?:only|just)\s+(?:did\s+|done\s+)?read[\-\s]only\s+(?:exploration|work)"
    r"|\beverything\b(?P<subject>[^.\n]{0,60})\b(?:has\s+been|had\s+been|was|been)\s+(?:\w+\s+)?read[\-\s]only",
    re.IGNORECASE,
)
_SUBJECT_NARROWED_RE = re.compile(r"\b(?:in|on|at|inside|within|under|against)\b", re.IGNORECASE)
_QUOTED_RE = re.compile(r"\"[^\"\n]*\"|“[^”\n]*”|`[^`\n]*`")
_SESSION_CLAIM_RE = re.compile(
    r"\bno\s+(?:\w+\s+)?(?:changes|edits|modifications|files)\s+(?:(?:have|has|had)\s+been\s+|were\s+|was\s+)?(?:made|done|written|created|modified|edited)"
    # Passive only: "nothing was changed" is about work, "nothing changed" is
    # about the world (a page after a click).
    r"|\bnothing(?:\s+was|(?:['’]s|\s+has|\s+had)\s+been)\s+(?:written|created|changed|modified|edited)(?!\s+about)",
    re.IGNORECASE,
)
_SESSION_SCOPE_RE = re.compile(
    r"\b(?:this|the\s+current|our)\s+(?:session|conversation|chat)\b|\b(?:so|thus)\s+far\b|\b(?:until|up\s+to)\s+now\b",
    re.IGNORECASE,
)
_NARROWED_RE = re.compile(r"\s*(?:in|to|on|inside|within|under)\b", re.IGNORECASE)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


class SelfClaim(str):
    """A sentence that disowns the agent's work, and what it claims.

    ``read_only`` marks a "read-only" characterization rather than a denial
    of changes; ``session_scoped`` marks a claim about the whole session
    ("so far", "this conversation") rather than about the turn it ends.
    """

    read_only: bool
    session_scoped: bool

    def __new__(cls, sentence: str, *, read_only: bool, session_scoped: bool) -> SelfClaim:
        claim = super().__new__(cls, sentence)
        claim.read_only = read_only
        claim.session_scoped = session_scoped
        return claim


def classify_tool(tool_name: str) -> str:
    """Return ``"effect"``, ``"observation"``, or ``"neither"`` for a tool.

    ``bash`` is special-cased to ``"neither"`` here because it needs the command
    string to decide — callers route bash through ``classify_bash_command``.
    """
    if tool_name in EFFECT_FILE_TOOLS or tool_name in EFFECT_OTHER_TOOLS:
        return "effect"
    if tool_name in OBSERVATION_TOOLS:
        return "observation"
    return "neither"


def classify_bash_command(command: str) -> str:
    """Classify a bash command as ``"effect"`` or ``"observation"``.

    Effect = a known mutating verb/redirect in the shell code, a command that
    changes something off this machine (an HTTP write, a GitHub, cluster or
    cloud change), or a script in a heredoc or quoted string that writes
    files. Everything else is an observation (the agent looked at something
    via the shell).
    """
    if not command or not command.strip():
        return "observation"
    code, data, _ = _split_shell_data(_BASH_HARMLESS_REDIRECT_RE.sub(" ", command))
    if (
        _BASH_EFFECT_RE.search(code)
        or _writes_remotely(code, data)
        or any(_SCRIPT_WRITE_RE.search(d) for d in data)
    ):
        return "effect"
    return "observation"


_PORCELAIN_VERB = {
    "M": "modified", " M": "modified", "MM": "modified", "AM": "modified",
    "A": "added", "A ": "added", "??": "created",
    "D": "deleted", " D": "deleted", "R": "renamed", "C": "copied",
}


def _parse_porcelain(text: str) -> dict[str, str]:
    """Map path -> 2-char status code from `git status --porcelain` output."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        if len(line) < 3:
            continue
        code = line[:2]
        rest = line[3:]
        # Renames render as "old -> new"; attribute to the new path.
        if " -> " in rest:
            rest = rest.split(" -> ", 1)[1]
        path = rest.strip().strip('"')
        if path:
            out[path] = code
    return out


def git_status_delta(before: str, after: str) -> list[dict[str, str]]:
    """Diff two `git status --porcelain` snapshots into per-file effects.

    Pure + testable. A file that newly appears or changes status is reported
    with a verb from its code (modified/added/created/deleted/renamed). A file
    that LEAVES the dirty set (present before, gone after) is reported as
    "committed" — that's how a `git commit` shows up (staged files become clean).
    Branch creation / no-op commands produce an empty delta (the caller then
    falls back to recording the command itself).
    """
    b = _parse_porcelain(before)
    a = _parse_porcelain(after)
    out: list[dict[str, str]] = []
    for path, code in a.items():
        if path not in b or b[path] != code:
            verb = _PORCELAIN_VERB.get(code) or _PORCELAIN_VERB.get(code.strip()) or "changed"
            out.append({"op": verb, "path": path})
    for path in b:
        if path not in a:
            out.append({"op": "committed", "path": path})
    out.sort(key=lambda r: r["path"])
    return out


def find_negative_self_claim(text: str) -> SelfClaim | None:
    """Return the sentence in ``text`` that claims the agent did nothing / only
    explored, or None.

    Used by the self-model monitor: if this fires while the ledger holds
    effects that contradict it (``contradicting_effects``), the agent has very
    likely forgotten its own work and we inject a correction + emit a
    ``forgetting_detected`` telemetry row quoting the sentence.
    """
    text = text or ""
    # Quoted text is blanked to spaces, so offsets still map to ``text`` and
    # a full stop inside a quote doesn't split a sentence.
    bare = _QUOTED_RE.sub(lambda q: q[0][0] + " " * (len(q[0]) - 2) + q[0][-1], text)
    start = 0
    for end, nxt in [(m.start(), m.end()) for m in _SENTENCE_SPLIT_RE.finditer(bare)] + [
        (len(bare), len(bare))
    ]:
        sentence, original = bare[start:end], text[start:end].strip()
        start = nxt
        scoped = _SESSION_SCOPE_RE.search(sentence) is not None
        m = _SELF_CLAIM_RE.search(sentence)
        if m and (scoped or not _NARROWED_RE.match(sentence, m.end())):
            return SelfClaim(original, read_only=False, session_scoped=scoped)
        m = _READ_ONLY_CLAIM_RE.search(sentence)
        if m and (scoped or not (
            _SUBJECT_NARROWED_RE.search(m.group("subject") or "")
            or _NARROWED_RE.match(sentence, m.end())
        )):
            return SelfClaim(original, read_only=True, session_scoped=scoped)
        if scoped and _SESSION_CLAIM_RE.search(sentence):
            return SelfClaim(original, read_only=False, session_scoped=True)
    return None


def contradicting_effects(
    claim: SelfClaim,
    effects: list[dict[str, Any]],
    *,
    turn_started_ms: int | None = None,
    scratch_dirs: tuple[str, ...] = _TEMP_DIRS,
) -> list[dict[str, Any]]:
    """The effect rows that make ``claim`` false.

    A denial of changes is weighed against every effect. A read-only claim
    is weighed only against writes outside ``scratch_dirs`` and, unless it
    speaks for the whole session, only against those made since
    ``turn_started_ms`` (when the operator's message opened the turn it
    reports on; None when unknown, which weighs the whole session).
    """
    if not claim.read_only:
        return list(effects)
    rows = [
        r for r in effects
        if not r.get("scratch")
        and not (r.get("path") and _under(os.path.normpath(str(r["path"])), scratch_dirs))
    ]
    if not claim.session_scoped and turn_started_ms is not None:
        rows = [r for r in rows if int(r.get("createdAt") or 0) >= turn_started_ms]
    return rows


def detect_negative_self_claim(text: str) -> bool:
    """True if ``text`` makes a whole-session "I did nothing" claim."""
    return find_negative_self_claim(text) is not None


def _short_path(path: str, *, segments: int = 2) -> str:
    """Last ``segments`` path components — enough to identify a file without a
    full absolute path bloating the reminder."""
    if not path:
        return ""
    parts = Path(path).parts
    if len(parts) <= segments:
        return path
    return "/".join(parts[-segments:])


def _parent_dir(path: str, *, segments: int = 2) -> str:
    parts = Path(path).parts[:-1]
    if not parts:
        return ""
    return "/".join(parts[-segments:])


def render_ledger_reminder(
    effects: list[dict[str, Any]],
    pinned_facts: list[str],
    *,
    just_compacted: bool = False,
    shell_note: bool = False,
    memory_present: bool = False,
    cap: int = 12,
    coincident: list[dict[str, Any]] | None = None,
    forked_from: str | None = None,
) -> str | None:
    """Render the standing write-ledger ``<system-reminder>`` block.

    Pure function so it can be unit-tested. Returns ``None`` when there's
    nothing worth surfacing (no effects, facts, or memory). Phrasing is
    deliberately plain — no shouting capitals — and frames the content as the
    agent's own first-person actions so the model treats it as memory, not a
    third-party briefing.
    """
    if not effects and not pinned_facts and not memory_present:
        return None

    lines: list[str] = ["<system-reminder>"]
    if just_compacted:
        lines.append(
            "Context was just compacted, so older tool-result detail may be "
            "condensed — but nothing you did was lost. Here is the durable "
            "record of your own work this session (it survives every "
            "compaction; trust it over your in-context memory if they disagree):"
        )
    else:
        lines.append(
            "Durable record of what you've done this session (runtime ledger, "
            "survives compaction; trust it over your in-context memory if they "
            "disagree):"
        )

    if forked_from:
        lines.append("")
        lines.append(
            f"This session is a fork of `{forked_from}`. The record below "
            "includes what was done there before the fork — it is your "
            "history, but it happened in that session, not in this one."
        )

    if effects:
        lines.append("")
        lines.append("Files and actions you've created or changed:")
        for row in effects[:cap]:
            summary = str(row.get("summary") or "").strip()
            loc = row.get("repo") or row.get("dir") or ""
            suffix = f" — {loc}" if loc else ""
            lines.append(f"  • {summary}{suffix}")
        if len(effects) > cap:
            lines.append(
                f"  • …and {len(effects) - cap} more "
                "(call `recall` or `artifacts` to list all)."
            )

    if pinned_facts:
        lines.append("")
        lines.append("Notes you pinned as load-bearing:")
        for fact in pinned_facts[:6]:
            lines.append(f"  • {fact.strip()}")

    if coincident:
        lines.append("")
        lines.append(
            "Changed on disk while your commands ran, but NOT by them "
            "(something else is editing this repo — treat these as not yours):"
        )
        for row in coincident[:4]:
            delta = row.get("gitDelta") or []
            files = ", ".join(_short_path(str(d.get("path") or "")) for d in delta[:4])
            more = f" +{len(delta) - 4} more" if len(delta) > 4 else ""
            cmd = str(row.get("command") or "").strip()
            short = cmd if len(cmd) <= 48 else cmd[:45] + "…"
            lines.append(f"  • {files}{more} — during `{short}`")

    if shell_note:
        lines.append("")
        lines.append(
            "(Some shell commands this session may have changed files not "
            "listed above — run `git status` in the relevant repo if you need "
            "the exact set.)"
        )

    if memory_present:
        lines.append("")
        lines.append(
            "You also have working notes in `session_memory` — call "
            "session_memory(action='read') to recover anything the summary "
            "condensed."
        )

    lines.append("")
    lines.append(
        "This is runtime context, not the user — don't reply to it. Before you "
        "tell the user you made no changes or only explored, check this list "
        "and reconcile against `git status` / `artifacts`."
    )
    lines.append("</system-reminder>")
    return "\n".join(lines)


class SessionLedger:
    """Append-only, per-session action ledger backed by a JSONL file.

    Lives at ``<project_dir>/action_ledger.jsonl`` (sibling to ``manifest.jsonl``
    and ``memory.md``). Thread-safe appends. Distinct from the artifact manifest
    (which records *verified files* for handoff/read): this records *what the
    agent did*, for self-grounding, including non-file effects and observations.
    """

    def __init__(self, *, session_id: str, project_dir: Path) -> None:
        self.session_id = session_id
        self.project_dir = Path(project_dir).expanduser().resolve()
        self.path = self.project_dir / "action_ledger.jsonl"
        self._lock = threading.Lock()
        # In-memory mirror so reads (digest, reminder build) don't hit disk on
        # the hot per-turn path. Disk is the durable backstop / cross-process
        # source; this process is the only writer for its session.
        self._rows: list[dict[str, Any]] = []
        # Count of bash effects captured heuristically — drives the "run git
        # status" caveat in the reminder so we're honest about partial coverage.
        self.shell_effect_count = 0
        # mkdir once, not on every append (hot path).
        self._dir_ready = False
        # Repo roots with a git before/after capture currently in flight. Under
        # parallel tool execution, two mutating commands in the SAME repo would
        # each see the other's changes in their after-snapshot and mis-attribute
        # them; we let only one command attribute files per repo at a time and
        # fall the others back to command-only recording.
        self._git_inflight: set[str] = set()
        # When the conversation under this id was last reset, in ms (ensure).
        self._reset_at = 0

    def scratch_dirs(self) -> tuple[str, ...]:
        """Where a write is scratch: the temp dirs and this session's own
        project folder (where the agent parks downloads and listings)."""
        return (*_TEMP_DIRS, str(self.project_dir))

    def begin_git_capture(self, repo_root: str) -> bool:
        """Claim exclusive git-delta attribution for ``repo_root``. Returns
        False if another capture is already in flight for that repo (caller
        should then skip the delta and record the command only)."""
        with self._lock:
            if repo_root in self._git_inflight:
                return False
            self._git_inflight.add(repo_root)
            return True

    def end_git_capture(self, repo_root: str) -> None:
        with self._lock:
            self._git_inflight.discard(repo_root)

    def ensure(self) -> None:
        try:
            self.project_dir.mkdir(parents=True, exist_ok=True)
            self._dir_ready = True
        except Exception:  # noqa: BLE001
            logger.debug("session ledger ensure() failed", exc_info=True)
        # A conversation reset under this id (Slack's /reset, new_session)
        # keeps the project directory: the rows from before the reset are
        # the conversation set aside, not this one's. They stay on disk.
        from bridge.transcript_persistence import reset_at

        self._reset_at = reset_at(self.session_id)
        # Hydrate from disk so the ledger survives resume / app restart. The
        # forgetting incident itself happened on a RESUMED turn — without this
        # the on-disk ledger is write-only and the standing reminder goes
        # silent after a restart, defeating the whole point.
        self._load_from_disk()
        # Backfill from the artifact manifest so sessions that predate the
        # ledger (or whose ledger file is missing) aren't blank on resume.
        self._backfill_from_manifest()

    def _load_from_disk(self) -> None:
        self._rows = []
        self.shell_effect_count = 0
        try:
            if not self.path.exists():
                return
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if self._reset_at and int(row.get("createdAt") or 0) <= self._reset_at:
                    continue
                self._rows.append(row)
                if row.get("kind") == "shell_effect":
                    self.shell_effect_count += 1
        except Exception:  # noqa: BLE001
            logger.debug("session ledger hydrate failed", exc_info=True)

    def _backfill_from_manifest(self) -> None:
        """Seed effects from the existing artifact manifest for sessions that
        predate the ledger, so a resumed old session isn't blank.

        In-memory only (not persisted): the manifest stays the source for these
        pre-ledger writes, and ``effects()`` dedups by path so a later real
        ledger row for the same file supersedes the backfilled one. Only paths
        not already present in ``_rows`` are added, so this is a no-op once the
        ledger has its own rows.
        """
        try:
            manifest = self.project_dir / "manifest.jsonl"
            if not manifest.exists():
                return
            have_paths = {r.get("path") for r in self._rows if r.get("path")}
            for line in manifest.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    m = json.loads(line)
                except json.JSONDecodeError:
                    continue
                path = m.get("path")
                op = str(m.get("operation") or "")
                if not path or path in have_paths:
                    continue
                if self._reset_at and int(m.get("createdAt") or 0) <= self._reset_at:
                    continue
                if op not in ("write", "edit", "create", "update"):
                    continue  # skip legacy / subagent_artifact handoff imports
                verb = "created" if op in ("write", "create") else "edited"
                kind = "file_create" if verb == "created" else "file_edit"
                name = _short_path(str(path))
                lines = m.get("lines")
                summary = f"{verb} {name}" + (f" ({lines} lines)" if lines else "")
                self._rows.append({
                    "kind": kind,
                    "class": "effect",
                    "operation": "create" if verb == "created" else "edit",
                    "summary": summary,
                    "path": path,
                    "dir": _parent_dir(str(path)),
                    "creatorId": m.get("creatorId") or self.session_id,
                    "createdAt": int(m.get("createdAt") or 0),
                    "source": "manifest_backfill",
                })
                have_paths.add(path)
        except Exception:  # noqa: BLE001
            logger.debug("session ledger manifest backfill failed", exc_info=True)

    # ── recording ────────────────────────────────────────────────────────

    def record_effect(
        self,
        *,
        kind: str,
        operation: str,
        summary: str,
        path: str | None = None,
        repo: str | None = None,
        tool_call_id: str | None = None,
        creator_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = {
            "kind": kind,
            "class": "effect",
            "operation": operation,
            "summary": summary,
            "path": path,
            "repo": repo,
            "dir": _parent_dir(path) if path else None,
            "toolCallId": tool_call_id,
            "creatorId": creator_id or self.session_id,
            "createdAt": int(time.time() * 1000),
        }
        if extra:
            row.update(extra)
        self._append(row)
        if kind == "shell_effect":
            self.shell_effect_count += 1
        return row

    def record_observation(
        self,
        *,
        kind: str,
        target: str,
        result_chars: int = 0,
        tool_call_id: str | None = None,
        creator_id: str | None = None,
    ) -> dict[str, Any]:
        row = {
            "kind": kind,
            "class": "observation",
            "target": target,
            "resultChars": int(result_chars or 0),
            "toolCallId": tool_call_id,  # archiveRef into raw_messages.jsonl
            "creatorId": creator_id or self.session_id,
            "createdAt": int(time.time() * 1000),
        }
        self._append(row)
        return row

    def record_shell_git_effect(
        self,
        *,
        command: str,
        delta: list[dict[str, str]],
        repo: str | None = None,
        creator_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Record a mutating bash command with the EXACT files it changed,
        derived from a `git status --porcelain` before/after delta. Higher
        fidelity than the command-pattern heuristic (which is the fallback when
        no git repo / no delta)."""
        if not delta:
            return None
        if classify_bash_command(command) == "observation":
            # The command has no mutating verb (sleep, tail, ls, git status…)
            # so it cannot have produced this delta. Something else changed
            # the tree while it ran — the operator's editor, another agent,
            # a rebuild. Recording it as the agent's own effect is exactly
            # how a forked session came to believe a `sleep 100` had edited
            # transcript_persistence.py.
            return self.record_coincident_change(
                command=command,
                delta=delta,
                repo=repo,
                creator_id=creator_id,
                tool_call_id=tool_call_id,
            )
        files = ", ".join(_short_path(d["path"]) for d in delta[:6])
        more = f" +{len(delta) - 6} more" if len(delta) > 6 else ""
        short = command if len(command) <= 80 else command[:77] + "…"
        return self.record_effect(
            kind="shell_effect",
            operation="shell",
            summary=f"ran `{short}` → changed {files}{more}",
            repo=repo,
            tool_call_id=tool_call_id,
            creator_id=creator_id,
            extra={"command": command, "gitDelta": delta},
        )

    def record_coincident_change(
        self,
        *,
        command: str,
        delta: list[dict[str, str]],
        repo: str | None = None,
        creator_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, Any] | None:
        """A working-tree delta observed across a command that could not have
        caused it. Stored as an OBSERVATION (never surfaces under "files you
        changed"); the reminder lists it separately as "changed on disk while
        you ran …", so the agent knows the repo is being edited by someone
        else instead of doubting its own memory."""
        if not delta:
            return None
        files = ", ".join(_short_path(d["path"]) for d in delta[:6])
        more = f" +{len(delta) - 6} more" if len(delta) > 6 else ""
        short = command if len(command) <= 80 else command[:77] + "…"
        row = {
            "kind": "shell_coincident",
            "class": "observation",
            "operation": "shell",
            "summary": f"while `{short}` ran, {files}{more} changed on disk (not by this command)",
            "path": None,
            "repo": repo,
            "dir": None,
            "toolCallId": tool_call_id,
            "creatorId": creator_id or self.session_id,
            "createdAt": int(time.time() * 1000),
            "command": command,
            "gitDelta": delta,
        }
        self._append(row)
        return row

    def coincident(self, creator_id: str | None = None) -> list[dict[str, Any]]:
        """Coincident working-tree changes (see record_coincident_change),
        newest-first, optionally filtered to one creator."""
        rows = [
            r
            for r in self._snapshot()
            if r.get("kind") == "shell_coincident"
            and (creator_id is None or r.get("creatorId") == creator_id)
        ]
        rows.sort(key=lambda r: int(r.get("createdAt") or 0), reverse=True)
        return rows

    def record_fork_marker(
        self, source_session_id: str, forked_at_ms: int | None = None
    ) -> dict[str, Any]:
        """Stamp a cloned ledger with where it came from. Every row above this
        one was inherited from the source session (with ids rewritten to
        this session), so the agent reading the reminder in a fork knows
        that history happened before the fork rather than in this
        conversation. A note, not an effect — never listed as work done."""
        at = int(forked_at_ms or time.time() * 1000)
        row = {
            "kind": "fork",
            "class": "note",
            "summary": f"forked from {source_session_id}; entries above were inherited from that session",
            "sourceSessionId": source_session_id,
            "forkedAt": at,
            "creatorId": self.session_id,
            "createdAt": at,
        }
        self._append(row)
        return row

    def record_pinned_fact(
        self, text: str, *, source: str = "preserve_facts", creator_id: str | None = None
    ) -> dict[str, Any] | None:
        text = (text or "").strip()
        if not text:
            return None
        row = {
            "kind": "pinned_fact",
            "class": "effect",
            "operation": "pin",
            "summary": text,
            "source": source,
            "creatorId": creator_id or self.session_id,
            "createdAt": int(time.time() * 1000),
        }
        self._append(row)
        return row

    def record_from_tool(
        self,
        *,
        tool_name: str,
        tool_args: dict[str, Any],
        result_text: str,
        result_chars: int,
        is_error: bool,
        tool_call_id: str | None = None,
        creator_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Classify a finished tool call and record the appropriate row.

        Returns the row written, or ``None`` if the tool isn't ledger-worthy or
        the call errored. Best-effort: never raises (callers are on the agent
        loop's hot path).

        ``extra`` carries auxiliary effect-row fields the caller has already
        computed — notably the file-change diff stats
        (``additions``/``deletions``/``diff``/``diffTruncated``) for a mutating
        file tool — which are merged onto the effect row so the panel/JSON can
        render a ``+N −M`` MarginMark and a diff peek. Ignored for observations.
        """
        try:
            if is_error:
                return None
            if tool_name == "bash":
                return self._record_bash(
                    tool_args, result_text, result_chars, tool_call_id, creator_id
                )
            klass = classify_tool(tool_name)
            if klass == "effect":
                return self._record_file_or_image_effect(
                    tool_name, tool_args, result_text, tool_call_id, creator_id,
                    extra=extra,
                )
            if klass == "observation":
                # Only persist research lookups; local reads/greps are noise.
                if tool_name not in RESEARCH_TOOLS:
                    return None
                return self.record_observation(
                    kind=tool_name,
                    target=self._observation_target(tool_name, tool_args),
                    result_chars=result_chars,
                    tool_call_id=tool_call_id,
                    creator_id=creator_id,
                )
            return None
        except Exception:  # noqa: BLE001
            logger.debug("session ledger record_from_tool failed", exc_info=True)
            return None

    def _record_file_or_image_effect(
        self,
        tool_name: str,
        tool_args: dict[str, Any],
        result_text: str,
        tool_call_id: str | None,
        creator_id: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if tool_name in ("generate_image", "generate_svg", "generate_sound_effect"):
            m = re.search(r"File(?: saved to)?:\s*`([^`]+)`|File saved to `([^`]+)`", result_text or "")
            path = (m.group(1) or m.group(2)) if m else (tool_args.get("path") or tool_args.get("save_path") or "")
            label = tool_name.replace("generate_", "")
            name = _short_path(path) or label
            return self.record_effect(
                kind=tool_name,
                operation="create",
                summary=f"generated {label} {name}",
                path=path or None,
                tool_call_id=tool_call_id,
                creator_id=creator_id,
            )
        path = str(tool_args.get("path") or "")
        if not path:
            return None
        name = _short_path(path)
        op = "create" if tool_name == "write_file" else "edit"
        verb = "created" if op == "create" else "edited"
        # Only annotate a CREATE with its total line count (a meaningful file
        # size). For an EDIT, the tool's "(N lines)" is just the replacement
        # block size — usually 1 — which misleads ("edited X (1 lines)" while
        # the file was edited 20×). edits carry magnitude via the diff stats
        # instead, and effects() aggregates the edit count across the session.
        if op == "create":
            lines_m = re.search(r"\((\d[\d,]*)\s+lines?\)", result_text or "")
            summary = f"{verb} {name} ({lines_m.group(1)} lines)" if lines_m else f"{verb} {name}"
        else:
            summary = f"{verb} {name}"
        return self.record_effect(
            kind=f"file_{op}",
            operation=op,
            summary=summary,
            path=path,
            tool_call_id=tool_call_id,
            creator_id=creator_id,
            # Diff stats (additions/deletions/diff/diffTruncated) land on the
            # row for the panel's +N/−M MarginMark + diff peek. Never folded
            # into `summary`, so the standing reminder stays diff-free.
            extra=extra or None,
        )

    def _record_bash(
        self,
        tool_args: dict[str, Any],
        result_text: str,
        result_chars: int,
        tool_call_id: str | None,
        creator_id: str | None = None,
    ) -> dict[str, Any] | None:
        command = str(tool_args.get("command") or tool_args.get("cmd") or "").strip()
        if classify_bash_command(command) == "effect":
            short = command if len(command) <= 120 else command[:117] + "…"
            scratch = bash_writes_only_scratch(
                command, self.scratch_dirs(), cwd=str(tool_args.get("cwd") or "") or None
            )
            return self.record_effect(
                kind="shell_effect",
                operation="shell",
                summary=f"ran `{short}`",
                tool_call_id=tool_call_id,
                creator_id=creator_id,
                # Only temp files or the project folder were written: still
                # work on record, but no break of a read-only claim.
                extra={"scratch": True} if scratch else None,
            )
        # Non-mutating shell (ls, cat, git status, …) — noise, don't persist.
        return None

    @staticmethod
    def _observation_target(tool_name: str, tool_args: dict[str, Any]) -> str:
        if tool_name in ("web_search", "twitter_search"):
            return str(tool_args.get("query") or "")
        if tool_name in ("web_fetch", "fetch_url"):
            return str(tool_args.get("url") or tool_args.get("query") or "")
        if tool_name == "grep":
            return str(tool_args.get("pattern") or "")
        return str(
            tool_args.get("path") or tool_args.get("pattern")
            or tool_args.get("query") or ""
        )

    # ── reading ──────────────────────────────────────────────────────────

    def _snapshot(self) -> list[dict[str, Any]]:
        """A shallow copy of the rows taken under the lock, so reads never
        iterate a list that a concurrent ``record_*`` is appending to (the
        compaction projection / git capture can append from a worker thread
        while the event loop builds the reminder)."""
        with self._lock:
            return list(self._rows)

    def effects_to_carry(self, creator_id: str) -> list[dict[str, Any]]:
        """The effects a compaction keeps in the agent's view, newest first:
        every file it changed (the newest 150), and its newest 40 others."""
        rows = self.effects(creator_id=creator_id)
        files = [row for row in rows if row.get("path")][:150]
        others = [row for row in rows if not row.get("path")][:40]
        return files + others

    def effects(self, creator_id: str | None = None) -> list[dict[str, Any]]:
        """Effect rows, newest-first, with file effects AGGREGATED per path.

        A file touched N times collapses to ONE row that carries the edit
        ``editCount`` and the summed additions/deletions, with a summary like
        ``edited foo.py ×23 (+120 −45)`` — so the agent's reminder + the UI
        reflect the real volume of work instead of the last edit's misleading
        "(1 lines)". Non-file effects (shell commands, images) stay individual.
        Pinned facts are excluded (surfaced separately).

        When ``creator_id`` is given, only that creator's effects are returned —
        the bridge passes its own session id so a sub-agent's writes (recorded
        into the same shared ledger) don't flood the parent's reminder."""
        agg_by_path: dict[str, dict[str, Any]] = {}
        non_file: list[dict[str, Any]] = []
        for row in self._snapshot():
            if row.get("class") != "effect" or row.get("kind") == "pinned_fact":
                continue
            if creator_id is not None and row.get("creatorId") != creator_id:
                continue
            path = row.get("path")
            if not path:
                non_file.append(row)
                continue
            add = int(row.get("additions") or 0)
            dele = int(row.get("deletions") or 0)
            has_diff = row.get("additions") is not None or row.get("deletions") is not None
            cur = agg_by_path.get(path)
            if cur is None:
                agg_by_path[path] = {
                    **row,
                    "editCount": 1,
                    "additions": add if has_diff else None,
                    "deletions": dele if has_diff else None,
                    "_hasDiff": has_diff,
                }
            else:
                cur["editCount"] += 1
                if int(row.get("createdAt") or 0) >= int(cur.get("createdAt") or 0):
                    cur["createdAt"] = row.get("createdAt")
                # A file ever *created* this session keeps the "created" verb.
                if row.get("operation") == "create":
                    cur["operation"] = "create"
                if has_diff:
                    cur["additions"] = int(cur.get("additions") or 0) + add
                    cur["deletions"] = int(cur.get("deletions") or 0) + dele
                    cur["_hasDiff"] = True

        # Build an honest aggregated summary for each file, but keep the
        # original single-row summary (e.g. "created foo.py (680 lines)") when
        # there's nothing to aggregate — only rewrite when a file was touched
        # more than once or carries diff magnitude.
        for path, r in agg_by_path.items():
            cnt = int(r.get("editCount") or 1)
            has_diff = bool(r.get("_hasDiff")) and (
                int(r.get("additions") or 0) or int(r.get("deletions") or 0)
            )
            r.pop("_hasDiff", None)
            if cnt <= 1 and not has_diff:
                continue
            name = _short_path(str(path))
            verb = "created" if r.get("operation") == "create" else "edited"
            parts = [f"{verb} {name}"]
            if cnt > 1:
                parts.append(f"×{cnt}")
            if has_diff:
                parts.append(
                    f"(+{int(r.get('additions') or 0)} −{int(r.get('deletions') or 0)})"
                )
            r["summary"] = " ".join(parts)

        merged = list(agg_by_path.values()) + non_file
        merged.sort(key=lambda r: int(r.get("createdAt") or 0), reverse=True)
        return merged

    def pinned_facts(self, creator_id: str | None = None) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for row in self._snapshot():
            if row.get("kind") != "pinned_fact":
                continue
            if creator_id is not None and row.get("creatorId") != creator_id:
                continue
            txt = str(row.get("summary") or "").strip()
            if txt and txt not in seen:
                seen.add(txt)
                out.append(txt)
        return out

    def has_effects(self, creator_id: str | None = None) -> bool:
        return any(
            r.get("class") == "effect"
            and r.get("kind") != "pinned_fact"
            and (creator_id is None or r.get("creatorId") == creator_id)
            for r in self._snapshot()
        )

    def digest(self, creator_id: str | None = None) -> str:
        """Stable hash of the current effect set + pinned facts. The reminder
        producer re-emits only when this changes (plus a turn floor)."""
        effs = self.effects(creator_id=creator_id)
        key = "|".join(
            f"{r.get('kind')}:{r.get('path') or r.get('summary')}" for r in effs
        )
        key += "##" + "|".join(self.pinned_facts(creator_id=creator_id))
        key += "##" + "|".join(
            f"{r.get('createdAt')}:{r.get('summary')}"
            for r in self.coincident(creator_id=creator_id)
        )
        return hashlib.sha1(key.encode("utf-8", "replace")).hexdigest()[:16]

    # ── persistence ──────────────────────────────────────────────────────

    def _append(self, row: dict[str, Any]) -> None:
        row.setdefault("sessionId", self.session_id)
        try:
            line = json.dumps(row, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001
            line = None
        # Mutate the in-memory list AND write the file under the same lock so a
        # concurrent reader (snapshot) never sees a half-updated list, and two
        # writers never interleave file lines.
        with self._lock:
            self._rows.append(row)
            try:
                if not self._dir_ready:
                    self.project_dir.mkdir(parents=True, exist_ok=True)
                    self._dir_ready = True
                if line is not None:
                    with self.path.open("a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
            except Exception:  # noqa: BLE001
                logger.debug("session ledger append failed", exc_info=True)
