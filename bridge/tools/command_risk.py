"""How risky a shell command is, for the bash approval prompt.

The old check matched a few words as substrings and trusted any command that
started with a read-only name, so ``cat ~/.freyja/.env | python3 -c '…'``
rated LOW and ran without asking. This one splits the command the way the
shell does and rates every part, and it errs high:

* A command substitution, process substitution, ``eval``, ``sh -c``, inline
  interpreter code or a pipe into an interpreter is at least HIGH.
* A redirect that writes a file is at least MEDIUM.
* A command that names a secret path (``.env``, ``~/.ssh``, ``~/.aws`` …) or
  uses the Keychain is HIGH.
* A command that may write and names a protected path (shell startup files,
  LaunchAgents, git hooks, Freyja's settings and control files) is DANGEROUS
  and marked protected.
* LOW only when every part is a known read-only command with none of these.

A shell is a programming language, so this is a conservative reading, not a
proof. Text built at run time (variables, ``$'\\x..'`` quoting, interpreter
code) is rated by what it could do, not by what it spells.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from bridge.tools.protected_paths import protected_in_text, secret_in_text
from engine.permissions import PermissionLevel

LOW = PermissionLevel.LOW
MEDIUM = PermissionLevel.MEDIUM
HIGH = PermissionLevel.HIGH
DANGEROUS = PermissionLevel.DANGEROUS
_RANK = {LOW: 0, MEDIUM: 1, HIGH: 2, DANGEROUS: 3}

_MAX_DEPTH = 6

# A command named by a path in one of these runs the system's own program.
_SYSTEM_BIN_DIRS = (
    "/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/", "/usr/local/bin/",
    "/opt/homebrew/bin/", "/usr/libexec/",
)


@dataclass
class CommandRisk:
    """The rating of one shell command, and why."""

    level: PermissionLevel = LOW
    #: The command may write a protected path.
    protected: bool = False
    reasons: list[str] = field(default_factory=list)

    def raise_to(self, level: PermissionLevel, reason: str) -> None:
        if _RANK[level] > _RANK[self.level]:
            self.level = level
        if reason and reason not in self.reasons:
            self.reasons.append(reason)


# ─── Splitting ──────────────────────────────────────────────────────────


@dataclass
class _Segment:
    """One simple command: its words, its redirects, where stdin comes from."""

    words: list[str] = field(default_factory=list)
    redirects: list[tuple[str, str]] = field(default_factory=list)
    piped_in: bool = False
    stdin_data: bool = False


_REDIRECT_OPS = ("&>>", "<<<", "<<-", "&>", ">>", ">|", ">&", "<&", "<>", "<<", ">", "<")
_FD_DUP = re.compile(r"\s*(?:\d+|-)(?=$|[\s;|&()<>])")


def _split(command: str) -> tuple[list[_Segment], set[str], list[str]]:
    """Split ``command`` into simple commands the way the shell does.

    Returns the segments, the features found (substitution, …) and the
    text of any here-documents. The inside of a substitution, a subshell or a
    backquote becomes a segment of its own, so it is rated too.
    """
    segments = [_Segment()]
    features: set[str] = set()
    heredocs: list[str] = []
    pending_heredocs: list[tuple[str, bool, bool]] = []
    pieces: list[str] | None = None
    quoted = False
    redirect_op: str | None = None
    i, n = 0, len(command)

    def add(text: str, *, quote: bool = False) -> None:
        nonlocal pieces, quoted
        if pieces is None:
            pieces = []
        pieces.append(text)
        quoted = quoted or quote

    def finish_word() -> None:
        nonlocal pieces, quoted, redirect_op
        if pieces is None:
            return
        text, was_quoted = "".join(pieces), quoted
        pieces, quoted = None, False
        segment = segments[-1]
        if redirect_op is None:
            segment.words.append(text)
            return
        op, redirect_op = redirect_op, None
        if op in ("<<", "<<-"):
            pending_heredocs.append((text, op == "<<-", was_quoted))
            segment.stdin_data = True
        elif op == "<<<":
            segment.stdin_data = True
            heredocs.append(text)
        else:
            segment.redirects.append((op, text))

    def new_segment(*, piped: bool = False) -> None:
        finish_word()
        current = segments[-1]
        if current.words or current.redirects or current.stdin_data:
            segments.append(_Segment(piped_in=piped))
        elif piped:
            current.piped_in = True

    while i < n:
        c = command[i]
        if c == "\\":
            if command[i + 1:i + 2] == "\n":
                i += 2
                continue
            add(command[i + 1:i + 2], quote=True)
            i += 2
            continue
        if c == "'":
            end = command.find("'", i + 1)
            if end < 0:
                features.add("unbalanced quote")
                end = n
            add(command[i + 1:end], quote=True)
            i = end + 1
            continue
        if c == '"':
            j, buf = i + 1, []
            while j < n and command[j] != '"':
                ch = command[j]
                if ch == "\\" and j + 1 < n:
                    buf.append(command[j + 1])
                    j += 2
                    continue
                if ch == "`" or command.startswith("$(", j):
                    features.add("substitution")
                buf.append(ch)
                j += 1
            if j >= n:
                features.add("unbalanced quote")
            add("".join(buf), quote=True)
            i = j + 1
            continue
        if c == "$":
            following = command[i + 1:i + 2]
            if following == "(":
                features.add("substitution")
            elif following == "'":
                features.add("ansi-c quoting")
            add(c)
            i += 1
            continue
        if c == "`":
            features.add("substitution")
            new_segment()
            i += 1
            continue
        if c in "<>" and command[i + 1:i + 2] == "(":
            features.add("process substitution")
            new_segment()
            i += 2
            continue
        if c == "#" and pieces is None:
            end = command.find("\n", i)
            i = n if end < 0 else end
            continue
        if c == "\n":
            new_segment()
            i += 1
            while pending_heredocs:
                delimiter, strip_tabs, was_quoted = pending_heredocs.pop(0)
                body: list[str] = []
                while i < n:
                    end = command.find("\n", i)
                    line = command[i:] if end < 0 else command[i:end]
                    i = n if end < 0 else end + 1
                    if (line.lstrip("\t") if strip_tabs else line) == delimiter:
                        break
                    body.append(line)
                text = "\n".join(body)
                heredocs.append(text)
                if not was_quoted and ("`" in text or "$(" in text):
                    features.add("substitution")
            continue
        if c in " \t\r":
            finish_word()
            i += 1
            continue
        if c == ";":
            new_segment()
            i += 1
            continue
        if c == "|":
            if command.startswith("||", i):
                new_segment()
                i += 2
                continue
            i += 2 if command.startswith("|&", i) else 1
            new_segment(piped=True)
            continue
        if c == "&":
            if command.startswith("&&", i):
                new_segment()
                i += 2
                continue
            if command.startswith("&>", i):
                finish_word()
                redirect_op = "&>>" if command.startswith("&>>", i) else "&>"
                i += len(redirect_op)
                continue
            new_segment()
            i += 1
            continue
        if c in "()":
            new_segment()
            i += 1
            continue
        if c in "<>":
            if pieces is not None and not quoted and "".join(pieces).isdigit():
                pieces = None  # a file descriptor number, as in 2>
            else:
                finish_word()
            op = next(o for o in _REDIRECT_OPS if command.startswith(o, i))
            i += len(op)
            if op in (">&", "<&"):
                dup = _FD_DUP.match(command, i)
                if dup:
                    i = dup.end()
                    continue
            redirect_op = op
            continue
        add(c)
        i += 1
    new_segment()
    if redirect_op is not None:
        features.add("unfinished redirect")
    return [s for s in segments if s.words or s.redirects or s.stdin_data], features, heredocs


# ─── Command tables ─────────────────────────────────────────────────────

_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "do", "done", "while", "until",
    "{", "}", "!", "esac", "in",
})
# A loop or case header runs nothing by itself.
_HEADERS = frozenset({"for", "select", "case", "function"})

_READ_ONLY = frozenset({
    "ls", "cat", "head", "tail", "grep", "egrep", "fgrep", "rg", "ag", "ack",
    "wc", "which", "whereis", "type", "pwd", "echo", "printf", "date", "cal",
    "whoami", "id", "groups", "hostname", "uname", "sw_vers", "arch", "file",
    "stat", "du", "df", "tree", "sort", "uniq", "cut", "tr", "nl", "diff",
    "cmp", "comm", "basename", "dirname", "realpath", "readlink", "ps",
    "pgrep", "uptime", "jq", "yq", "column", "fold", "fmt", "expand",
    "unexpand", "rev", "tac", "seq", "true", "false", "test", "[", "[[",
    "md5", "md5sum", "shasum", "sha1sum", "sha256sum", "sha512sum", "cksum",
    "b2sum", "base64", "xxd", "od", "hexdump", "strings", "less", "more",
    "sleep", "cd", "pushd", "popd", "mdls", "mdfind", "lsof", "vm_stat",
    "sysctl", "system_profiler", "otool", "nm", "man", "help", "tldr",
    "plutil", "defaults", "bat", "eza", "exa", "fd", "fdfind", "find",
    "awk", "gawk", "nawk", "mawk", "sed", "tee", "wait", "jobs",
})

_INTERPRETER = re.compile(
    r"^(?:python[0-9.]*|pypy[0-9.]*|ipython[0-9]*|node|nodejs|deno|bun|ruby|irb|"
    r"perl[0-9.]*|php[0-9.]*|lua[0-9.]*|luajit|tclsh[0-9.]*|wish|rscript|julia|"
    r"osascript|swift|pwsh|powershell|groovy|jshell|elixir|erl|ghci|runghc)$"
)
_SHELL = re.compile(r"^(?:sh|bash|zsh|dash|ksh|mksh|fish|csh|tcsh|ash|busybox)$")
_VERSION_FLAGS = frozenset({"--version", "-V", "-v", "--help", "-h", "version"})

_NETWORK = frozenset({
    "curl", "wget", "nc", "ncat", "netcat", "socat", "telnet", "ssh", "scp",
    "sftp", "ftp", "rsync", "http", "https", "xh", "aria2c", "httpie",
    "websocat", "tftp", "smbclient", "mosh",
})
_NETWORK_LOOKUP = frozenset({
    "ping", "ping6", "dig", "nslookup", "host", "traceroute", "whois", "mtr",
})
_RUN_PACKAGE = frozenset({"npx", "pnpx", "bunx", "uvx"})
_PACKAGE_MANAGERS = frozenset({
    "pip", "pip3", "pipx", "npm", "pnpm", "yarn", "bun", "brew", "apt",
    "apt-get", "yum", "dnf", "gem", "cargo", "port", "mas", "conda",
    "mamba", "poetry", "composer", "go",
})
_SYSTEM_PACKAGE_MANAGERS = frozenset({"pip", "pip3", "brew", "apt", "apt-get", "yum", "dnf", "port"})
_PKG_INSTALL = frozenset({"install", "i", "add", "ci", "upgrade", "reinstall", "get", "link"})
_PKG_REMOVE = frozenset({"uninstall", "remove", "rm", "un", "purge", "autoremove", "erase", "unlink"})
_PKG_READ = frozenset({
    "list", "ls", "show", "freeze", "why", "explain", "help", "--version",
    "-v", "-V", "version", "check",
})
_PKG_RUN = frozenset({"exec", "dlx", "x"})

_DB_CLIENTS = frozenset({
    "psql", "mysql", "mariadb", "sqlite3", "duckdb", "mongosh", "mongo",
    "redis-cli", "clickhouse", "clickhouse-client", "cqlsh", "sqlcmd",
})
_DESTRUCTIVE_SQL = re.compile(
    r"\b(?:drop\s+(?:table|database|schema|index|view)|truncate\b|delete\s+from|flushall|flushdb)",
    re.IGNORECASE,
)

# Variables that change what later commands run.
_RISKY_ENV = re.compile(
    r"^(?:PATH|LD_\w+|DYLD_\w+|PYTHON\w*|NODE_OPTIONS|NODE_PATH|PERL5\w*|RUBY\w*|"
    r"BASH_ENV|ENV|ZDOTDIR|PROMPT_COMMAND|IFS|GIT_\w+|PAGER|EDITOR|VISUAL|"
    r"LESSOPEN|LESSCLOSE|MANPAGER|HOME|SHELL|SSH_\w+)$"
)
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")

_GIT_READ = frozenset({
    "status", "log", "diff", "show", "blame", "annotate", "shortlog",
    "describe", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file",
    "merge-base", "name-rev", "grep", "whatchanged", "count-objects",
    "for-each-ref", "show-ref", "show-branch", "check-ignore", "check-attr",
    "var", "help", "version", "diff-tree", "diff-files", "diff-index",
    "cherry", "range-diff", "verify-commit", "verify-tag",
})
_GIT_HIGH = frozenset({
    "push", "merge", "rebase", "checkout", "pull", "restore", "cherry-pick",
    "revert", "am", "reset", "update-ref", "prune", "replace", "gc",
    "credential", "send-email", "submodule",
})
_GIT_NETWORK = frozenset({"fetch", "clone", "ls-remote", "archive", "request-pull"})
# Config keys whose value git runs as a command or uses to load more config.
_GIT_EXEC_KEY = re.compile(
    r"hookspath|fsmonitor|sshcommand|pager|editor|^alias\.|include|textconv|"
    r"\.command$|driver|^filter\.|credential|program|askpass|exec",
    re.IGNORECASE,
)

_SED_COMMAND = re.compile(r"s(.)(?:\\.|(?!\1).)*\1(?:\\.|(?!\1).)*\1([a-zA-Z0-9]*)")
_SED_ADDRESS = re.compile(r"/(?:\\.|[^/])*/|\\(.)(?:\\.|(?!\1).)*\1")
_SED_SAFE_REST = frozenset("pdqQlnN=hHgGxXDP;{}!,$0123456789 \t\n~+-")


# ─── Rating ─────────────────────────────────────────────────────────────


def assess_command(command: str, working_dir: str | None = None) -> CommandRisk:
    """Rate ``command``, run in ``working_dir``."""
    risk = CommandRisk()
    _assess_into(command, risk, depth=0)
    # Only a command that may write or run code can change a protected
    # path; reading one (`cat ~/.zshrc`) stays as it is.
    may_write = risk.level is not LOW
    secret = secret_in_text(command) or (secret_in_text(working_dir) if working_dir else None)
    if secret:
        risk.raise_to(HIGH, f"reads or sends {secret}")
    if may_write:
        protected = protected_in_text(command) or (
            protected_in_text(working_dir) if working_dir else None
        )
        if protected:
            risk.raise_to(DANGEROUS, f"may change {protected}")
            risk.protected = True
    return risk


def classify_command_risk(command: str) -> PermissionLevel:
    """The permission level ``command`` needs."""
    return assess_command(command).level


def _assess_into(command: str, risk: CommandRisk, *, depth: int) -> None:
    if depth > _MAX_DEPTH:
        risk.raise_to(HIGH, "nests commands too deeply to read")
        return
    segments, features, heredocs = _split(command)
    if "substitution" in features:
        risk.raise_to(HIGH, "runs a command substitution")
    if "process substitution" in features:
        risk.raise_to(HIGH, "runs a process substitution")
    if "ansi-c quoting" in features:
        risk.raise_to(HIGH, "spells text with $'…' escapes")
    if "unbalanced quote" in features or "unfinished redirect" in features:
        risk.raise_to(MEDIUM, "could not be read in full")
    names: set[str] = set()
    downloaded = False
    for segment in segments:
        name = _classify_segment(segment, risk, depth)
        if downloaded and segment.piped_in and (_SHELL.match(name) or _INTERPRETER.match(name)):
            risk.raise_to(DANGEROUS, f"pipes a download into {name}")
        downloaded = downloaded or name in _NETWORK
        names.add(name)
    if names & _DB_CLIENTS:
        if _DESTRUCTIVE_SQL.search(command) or any(_DESTRUCTIVE_SQL.search(h) for h in heredocs):
            risk.raise_to(DANGEROUS, "runs destructive SQL")


def _classify_segment(segment: _Segment, risk: CommandRisk, depth: int) -> str:
    for op, target in segment.redirects:
        _classify_redirect(op, target, risk)
    words = list(segment.words)
    while words and _ASSIGNMENT.match(words[0]):
        name = re.split(r"[\[+=]", words.pop(0), maxsplit=1)[0]
        if _RISKY_ENV.match(name):
            risk.raise_to(HIGH, f"sets {name}")
    return _classify_words(words, segment, risk, depth)


def _classify_redirect(op: str, target: str, risk: CommandRisk) -> None:
    if op in ("<", "<&"):
        return
    _write_targets([target], risk, f"writes {target.strip()}")


def _write_targets(paths: list[str], risk: CommandRisk, what: str) -> None:
    """``paths`` are files a command writes."""
    for raw in paths:
        path = raw.strip()
        if path in ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty") or re.fullmatch(
            r"/dev/fd/\d+", path
        ):
            continue
        protected = protected_in_text(path)
        if protected:
            risk.raise_to(DANGEROUS, f"writes {protected}")
            risk.protected = True
        elif path.startswith("/dev/"):
            risk.raise_to(DANGEROUS, f"writes to the device {path}")
        elif "$" in path or "`" in path:
            risk.raise_to(HIGH, "writes to a path made at run time")
        else:
            risk.raise_to(MEDIUM, what)


def _positional(args: list[str]) -> list[str]:
    return [a for a in args if not a.startswith("-") or a == "-"]


def _classify_words(words: list[str], segment: _Segment, risk: CommandRisk, depth: int) -> str:
    """Rate one command's words. Returns its name."""
    while words and words[0] in _KEYWORDS:
        words = words[1:]
    if not words:
        return ""
    if depth > _MAX_DEPTH:
        risk.raise_to(HIGH, "nests commands too deeply to read")
        return ""
    raw = words[0]
    if raw.lower() in _HEADERS:
        return raw.lower()
    if "$" in raw or "`" in raw:
        risk.raise_to(HIGH, "runs a command whose name is made at run time")
        return ""
    name = os.path.basename(raw).lower()
    args = words[1:]
    if "/" in raw and not raw.startswith(_SYSTEM_BIN_DIRS):
        risk.raise_to(MEDIUM, f"runs the program {raw}")
        if not (_SHELL.match(name) or _INTERPRETER.match(name)):
            return name

    # Wrappers: rate the command they run.
    if name in ("sudo", "doas", "su"):
        risk.raise_to(DANGEROUS, f"runs as another user with {name}")
        return name
    if name == "env":
        rest = _skip_env_options(args, risk)
        if rest:
            risk.raise_to(HIGH, "runs a command through env")
            return _classify_words(rest, segment, risk, depth + 1)
        risk.raise_to(MEDIUM, "prints the environment, which holds keys")
        return name
    if name in ("printenv", "set", "export", "declare", "typeset"):
        if name == "printenv" or not args:
            risk.raise_to(MEDIUM, "prints the environment, which holds keys")
        else:
            for arg in args:
                var = arg.split("=", 1)[0]
                if "=" in arg and _RISKY_ENV.match(var):
                    risk.raise_to(HIGH, f"sets {var}")
            risk.raise_to(MEDIUM, f"changes shell state with {name}")
        return name
    if name in ("eval", "source", ".", "exec"):
        risk.raise_to(HIGH, f"runs code with {name}")
        if name == "eval" and args:
            _assess_into(" ".join(args), risk, depth=depth + 1)
        if name == "exec" and args:
            _classify_words(args, segment, risk, depth + 1)
        return name
    if name in ("command", "builtin"):
        if args and args[0] in ("-v", "-V"):
            return name
        return _classify_words(args, segment, risk, depth + 1)
    if name in ("time", "nice", "ionice", "caffeinate", "timeout", "gtimeout", "stdbuf", "unbuffer", "watch", "nohup", "setsid"):
        if name in ("nohup", "setsid"):
            risk.raise_to(MEDIUM, f"keeps a command running with {name}")
        rest = _skip_wrapper_options(name, args)
        if name == "watch" and len(rest) == 1:
            _assess_into(rest[0], risk, depth=depth + 1)
            return name
        return _classify_words(rest, segment, risk, depth + 1)
    if name == "xargs":
        rest = _skip_xargs_options(args)
        risk.raise_to(MEDIUM, "runs a command for each input line with xargs")
        if rest and rest[0].startswith(("{", "%")):
            risk.raise_to(HIGH, "runs input lines as commands with xargs")
        elif rest:
            _classify_words(rest, segment, risk, depth + 1)
        return name

    # Interpreters and shells.
    if _SHELL.match(name) or _INTERPRETER.match(name):
        _classify_interpreter(name, args, segment, risk, depth)
        return name

    if name in _NETWORK:
        risk.raise_to(HIGH, f"uses the network with {name}")
        return name
    if name in _NETWORK_LOOKUP:
        risk.raise_to(MEDIUM, f"uses the network with {name}")
        return name
    if name == "security":
        risk.raise_to(HIGH, "reads or changes the Keychain")
        return name
    if name == "crontab":
        if "-l" in args and not any(a in ("-r", "-e", "-i") for a in args) and len(
            _positional(args)
        ) <= (1 if "-u" in args else 0):
            return name
        risk.raise_to(DANGEROUS, "changes cron jobs")
        risk.protected = True
        return name
    if name == "git":
        _classify_git(args, risk)
        return name
    if name in _RUN_PACKAGE:
        risk.raise_to(HIGH, f"downloads and runs a package with {name}")
        return name
    if name == "uv":
        _classify_uv(args, segment, risk, depth)
        return name
    if name in _PACKAGE_MANAGERS:
        _classify_package_manager(name, args, risk)
        return name
    if name in ("rm", "unlink", "rmdir", "srm", "shred", "trash"):
        _classify_remove(name, args, risk)
        return name
    if name in ("dd", "mkfs", "newfs", "fdisk", "gpt", "asr") or name.startswith(("mkfs.", "newfs_")):
        risk.raise_to(DANGEROUS, f"can overwrite disks with {name}")
        return name
    if name == "diskutil":
        if args and args[0].lower() in ("list", "info", "activity", "listfilesystems"):
            return name
        risk.raise_to(DANGEROUS, "changes disks with diskutil")
        return name
    if name in ("chmod", "chown", "chgrp", "chflags"):
        if any(a.startswith("-") and "R" in a for a in args):
            risk.raise_to(DANGEROUS, f"changes permissions recursively with {name}")
        _write_targets(_positional(args)[1:], risk, f"changes permissions with {name}")
        return name
    if name == "kill":
        if any(a in ("-9", "-KILL", "-SIGKILL") for a in args) or "KILL" in [a.upper() for a in args]:
            risk.raise_to(DANGEROUS, "force-kills processes")
        else:
            risk.raise_to(HIGH, "stops processes")
        return name
    if name in ("killall", "pkill"):
        risk.raise_to(DANGEROUS, f"stops processes by name with {name}")
        return name
    if name in ("shutdown", "reboot", "halt", "nvram", "csrutil", "spctl", "systemsetup", "pmset", "tccutil", "launchctl", "scutil", "networksetup", "dscl", "kextload"):
        risk.raise_to(HIGH, f"changes the system with {name}")
        return name
    if name in ("cp", "ln", "install", "ditto", "rsync", "mv"):
        level_reason = f"copies or moves files with {name}"
        _write_targets(_positional(args)[-1:] or ["?"], risk, level_reason)
        for path in _positional(args)[:-1]:
            if protected_in_text(path):
                risk.raise_to(DANGEROUS, f"moves or links {protected_in_text(path)}")
                risk.protected = True
        if name == "mv":
            risk.raise_to(HIGH, "moves files")
        return name
    if name in ("touch", "mkdir", "truncate", "mkfifo", "xattr", "patch"):
        _write_targets(_positional(args) or ["?"], risk, f"changes files with {name}")
        return name
    if name == "open":
        risk.raise_to(MEDIUM, "opens an app, file or URL")
        return name
    if name in _DB_CLIENTS:
        risk.raise_to(MEDIUM, f"runs {name}")
        return name
    if name in _READ_ONLY:
        _classify_read_only(name, args, segment, risk, depth)
        return name
    risk.raise_to(MEDIUM, f"runs {name}")
    return name


def _skip_env_options(args: list[str], risk: CommandRisk) -> list[str]:
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-u", "--unset", "-C", "--chdir", "-P"):
            i += 2
            continue
        if arg in ("-S", "--split-string") or arg.startswith("--split-string="):
            risk.raise_to(HIGH, "runs a command through env -S")
            i += 2
            continue
        if arg.startswith("-") and arg != "-":
            i += 1
            continue
        if _ASSIGNMENT.match(arg):
            var = re.split(r"[\[+=]", arg, maxsplit=1)[0]
            if _RISKY_ENV.match(var):
                risk.raise_to(HIGH, f"sets {var}")
            i += 1
            continue
        break
    return args[i:]


def _skip_wrapper_options(name: str, args: list[str]) -> list[str]:
    i = 0
    takes_value = {
        "nice": {"-n"}, "ionice": {"-c", "-n", "-p"}, "timeout": {"-s", "-k", "--signal", "--kill-after"},
        "gtimeout": {"-s", "-k"}, "stdbuf": {"-i", "-o", "-e"}, "watch": {"-n", "--interval", "-d"},
        "caffeinate": {"-t", "-w"},
    }.get(name, set())
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in takes_value else 1
    if name in ("timeout", "gtimeout") and i < len(args):
        i += 1  # the duration
    return args[i:]


def _skip_xargs_options(args: list[str]) -> list[str]:
    takes_value = {"-I", "-L", "-n", "-P", "-d", "-E", "-s", "-a", "-J", "-R", "-S"}
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in takes_value else 1
    return args[i:]


def _classify_interpreter(name: str, args: list[str], segment: _Segment, risk: CommandRisk, depth: int) -> None:
    if args and all(a in _VERSION_FLAGS for a in args) and not (segment.piped_in or segment.stdin_data) and name != "osascript":
        return
    if name == "osascript":
        risk.raise_to(HIGH, "runs AppleScript")
    if segment.piped_in or segment.stdin_data:
        risk.raise_to(HIGH, f"pipes code into {name}")
    is_shell = bool(_SHELL.match(name))
    positional = _positional(args)
    if name in ("deno", "bun") and positional and positional[0] == "eval":
        risk.raise_to(HIGH, f"runs inline code with {name}")
        return
    for index, arg in enumerate(args):
        if arg == "-":
            risk.raise_to(HIGH, f"runs code from stdin with {name}")
            return
        if not arg.startswith("-") or arg.startswith("--"):
            if arg in ("--eval", "--print", "--command") or arg.startswith(("--eval=", "--print=")):
                risk.raise_to(HIGH, f"runs inline code with {name}")
            if not arg.startswith("-"):
                break
            continue
        flags = arg[1:]
        inline = (
            ("c" in flags and (is_shell or name.startswith(("python", "pypy", "ipython"))))
            or ("s" in flags and is_shell)
            or (("e" in flags or "E" in flags) and not is_shell and not name.startswith(("python", "pypy", "ipython")))
            or ("p" in flags and name in ("node", "nodejs"))
            or ("r" in flags and name.startswith("php"))
        )
        if inline:
            risk.raise_to(HIGH, f"runs inline code with {name}")
            if is_shell and "c" in flags and index + 1 < len(args):
                _assess_into(args[index + 1], risk, depth=depth + 1)
            return
        if flags == "m" and index + 1 < len(args) and name.startswith("python"):
            module = args[index + 1]
            if module in ("pip", "pip3"):
                _classify_package_manager("pip", args[index + 2:], risk)
                return
            risk.raise_to(MEDIUM, f"runs the {module} module")
            return
    if is_shell and not _positional(args):
        risk.raise_to(HIGH, f"runs commands from stdin with {name}")
        return
    risk.raise_to(MEDIUM, f"runs a script with {name}")


def _classify_git(args: list[str], risk: CommandRisk) -> None:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        arg = args[i]
        if arg == "-c" and i + 1 < len(args):
            key = args[i + 1].split("=", 1)[0]
            if _GIT_EXEC_KEY.search(key):
                risk.raise_to(DANGEROUS, f"sets git {key}, which runs commands")
            else:
                risk.raise_to(HIGH, f"overrides git config {key}")
            i += 2
            continue
        if arg in ("--exec-path", "--config-env") or arg.startswith(("--exec-path=", "--config-env=")):
            risk.raise_to(HIGH, "changes what git runs")
        if arg in ("-C", "--git-dir", "--work-tree", "--namespace", "--config-env"):
            i += 2
            continue
        i += 1
    if i >= len(args):
        return
    sub, rest = args[i].lower(), args[i + 1:]
    for arg in rest:
        if arg.startswith("--output"):
            target = arg.split("=", 1)[1] if "=" in arg else "?"
            _write_targets([target], risk, "writes git output to a file")
    if sub in _GIT_READ:
        return
    if sub == "branch":
        if any(a in ("-d", "-D", "--delete", "-m", "-M", "--move", "-f", "--force", "-C") for a in rest):
            risk.raise_to(HIGH, "deletes, moves or forces a git branch")
        elif _positional(rest) and not any(
            a in ("-l", "--list", "--contains", "--merged", "--no-merged", "--points-at") for a in rest
        ):
            risk.raise_to(MEDIUM, "creates a git branch")
        return
    if sub == "tag":
        if any(a in ("-d", "--delete", "-f", "--force") for a in rest):
            risk.raise_to(HIGH, "deletes or moves a git tag")
        elif _positional(rest) and not any(a in ("-l", "--list", "--contains", "--points-at") for a in rest):
            risk.raise_to(MEDIUM, "creates a git tag")
        return
    if sub == "remote":
        if rest and not (rest[0] in ("-v", "--verbose", "get-url")):
            risk.raise_to(MEDIUM, "changes git remotes")
        return
    if sub == "config":
        _classify_git_config(rest, risk)
        return
    if sub in ("stash", "worktree", "reflog"):
        action = _positional(rest)[0].lower() if _positional(rest) else ""
        if sub == "stash" and action in ("list", "show"):
            return
        if sub == "worktree" and action == "list":
            return
        if sub == "reflog" and action in ("", "show"):
            return
        if action in ("drop", "clear", "remove", "prune", "expire", "delete"):
            risk.raise_to(DANGEROUS if sub == "reflog" else HIGH, f"deletes git {sub} entries")
            return
        risk.raise_to(MEDIUM, f"changes git {sub}")
        return
    if sub == "push":
        if any(
            a in ("-f", "--force", "--mirror", "-d", "--delete", "--prune")
            or a.startswith(("--force", "+", ":"))
            for a in rest
        ):
            risk.raise_to(DANGEROUS, "force-pushes or deletes on a git remote")
        else:
            risk.raise_to(HIGH, "pushes to a git remote")
        return
    if sub == "reset":
        if any(a in ("--hard", "--merge", "--keep") for a in rest):
            risk.raise_to(DANGEROUS, "discards work with git reset")
        else:
            risk.raise_to(HIGH, "moves git HEAD")
        return
    if sub == "clean":
        if any(a == "--force" or (a.startswith("-") and not a.startswith("--") and "f" in a) for a in rest):
            risk.raise_to(DANGEROUS, "deletes untracked files with git clean")
        else:
            risk.raise_to(MEDIUM, "runs git clean")
        return
    if sub in ("filter-branch", "filter-repo"):
        risk.raise_to(DANGEROUS, "rewrites git history")
        return
    if sub in _GIT_HIGH:
        risk.raise_to(HIGH, f"runs git {sub}")
        return
    if sub in _GIT_NETWORK:
        risk.raise_to(MEDIUM, f"uses the network with git {sub}")
        return
    risk.raise_to(MEDIUM, f"runs git {sub}")


def _classify_git_config(rest: list[str], risk: CommandRisk) -> None:
    readers = {
        "--get", "--get-all", "--get-regexp", "--list", "-l", "--get-urlmatch",
        "--get-color", "--get-colorbool", "get", "list",
    }
    writers = {
        "--add", "--unset", "--unset-all", "--replace-all", "--rename-section",
        "--remove-section", "-e", "--edit", "set", "unset", "rename-section",
        "remove-section", "edit",
    }
    if any(a in readers for a in rest) and not any(a in writers for a in rest):
        return
    keys = _positional(rest)
    key = next((k for k in keys if k not in writers), "")
    if _GIT_EXEC_KEY.search(key):
        risk.raise_to(DANGEROUS, f"sets git {key}, which runs commands")
        risk.protected = True
    else:
        risk.raise_to(MEDIUM, "changes git config")


def _classify_uv(args: list[str], segment: _Segment, risk: CommandRisk, depth: int) -> None:
    positional = _positional(args)
    sub = positional[0].lower() if positional else ""
    if not sub or all(a in _VERSION_FLAGS for a in args):
        return
    if sub == "pip":
        _classify_package_manager("uv pip", args[args.index("pip") + 1:], risk)
    elif sub in ("tool", "x"):
        risk.raise_to(HIGH, "downloads and runs a package with uv")
    elif sub == "add":
        risk.raise_to(HIGH, "installs packages with uv")
    elif sub == "run":
        risk.raise_to(MEDIUM, "runs project code with uv run")
    else:
        risk.raise_to(MEDIUM, f"runs uv {sub}")


def _classify_package_manager(name: str, args: list[str], risk: CommandRisk) -> None:
    positional = _positional(args)
    sub = positional[0].lower() if positional else ""
    if not sub and all(a in _VERSION_FLAGS for a in args):
        return
    if sub in _PKG_READ:
        return
    if sub in _PKG_INSTALL:
        risk.raise_to(HIGH, f"installs packages with {name}")
        return
    if sub in _PKG_REMOVE:
        system_wide = name in _SYSTEM_PACKAGE_MANAGERS or any(a in ("-g", "--global") for a in args)
        risk.raise_to(DANGEROUS if system_wide else HIGH, f"removes packages with {name}")
        return
    if sub in _PKG_RUN or (name == "bun" and sub == "x"):
        risk.raise_to(HIGH, f"downloads and runs a package with {name}")
        return
    risk.raise_to(MEDIUM, f"runs {name} {sub}".strip())


def _classify_remove(name: str, args: list[str], risk: CommandRisk) -> None:
    flags = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    long_flags = {a for a in args if a.startswith("--")}
    recursive = "r" in flags or "R" in flags or "--recursive" in long_flags
    force = "f" in flags or "--force" in long_flags
    targets = _positional(args)
    broad = any(t in ("/", "~", "~/", "*", ".", "..", "/*", "~/*") or t.startswith("$HOME") for t in targets)
    if name in ("srm", "shred") or (recursive and force) or (recursive and broad):
        risk.raise_to(DANGEROUS, "deletes files recursively")
    else:
        risk.raise_to(HIGH, "deletes files")
    for target in targets:
        protected = protected_in_text(target)
        if protected:
            risk.raise_to(DANGEROUS, f"deletes {protected}")
            risk.protected = True


def _classify_read_only(name: str, args: list[str], segment: _Segment, risk: CommandRisk, depth: int) -> None:
    """A read-only command, unless an option makes it write or run code."""
    if name in ("find",):
        for index, arg in enumerate(args):
            if arg in ("-exec", "-execdir", "-ok", "-okdir"):
                risk.raise_to(MEDIUM, "runs a command for each file with find -exec")
                inner = []
                for word in args[index + 1:]:
                    if word in (";", "+", "\\;"):
                        break
                    inner.append(word)
                _classify_words(inner, segment, risk, depth + 1)
            elif arg == "-delete":
                risk.raise_to(HIGH, "deletes files with find -delete")
            elif arg in ("-fprint", "-fprint0", "-fprintf", "-fls") and index + 1 < len(args):
                _write_targets([args[index + 1]], risk, "writes a file with find")
        return
    if name in ("fd", "fdfind"):
        for index, arg in enumerate(args):
            if arg in ("-x", "--exec", "-X", "--exec-batch"):
                risk.raise_to(HIGH, "runs a command for each file with fd")
                _classify_words(args[index + 1:], segment, risk, depth + 1)
                return
        return
    if name in ("rg", "ag"):
        if any(a.startswith("--pre") and not a.startswith("--pre-glob") for a in args):
            risk.raise_to(HIGH, "runs a preprocessor command with rg --pre")
        return
    if name in ("awk", "gawk", "nawk", "mawk"):
        program = next((a for a in args if not a.startswith("-")), "")
        if any(a == "-f" or a.startswith("-f") for a in args) or re.search(
            r"system|getline|\||>|\bprintf?\s*>|close\(|fflush|ENVIRON", program
        ):
            risk.raise_to(MEDIUM, "runs an awk program that may write files or run commands")
        return
    if name == "sed":
        _classify_sed(args, risk)
        return
    if name == "tee":
        targets = _positional(args)
        if targets:
            _write_targets(targets, risk, "writes files with tee")
        return
    if name == "sort" and any(a == "-o" or a.startswith(("-o", "--output")) for a in args):
        index = next((i for i, a in enumerate(args) if a == "-o"), None)
        target = args[index + 1] if index is not None and index + 1 < len(args) else "?"
        _write_targets([target], risk, "writes a file with sort -o")
        return
    if name in ("uniq", "xxd") and len(_positional(args)) > 1:
        _write_targets(_positional(args)[1:2], risk, f"writes a file with {name}")
        return
    if name in ("tree", "base64") and any(a in ("-o", "--output") or a.startswith("--output=") for a in args):
        risk.raise_to(MEDIUM, f"writes a file with {name}")
        return
    if name == "plutil" and not (args and args[0] in ("-p", "-lint", "-help", "-type")):
        risk.raise_to(MEDIUM, "may change a plist with plutil")
        return
    if name == "defaults" and not (args and args[0] in ("read", "read-type", "domains", "find", "help")):
        risk.raise_to(HIGH, "changes app settings with defaults")
        return
    if name == "sysctl" and any(a == "-w" or "=" in a for a in args):
        risk.raise_to(HIGH, "changes kernel settings with sysctl")
        return


def _classify_sed(args: list[str], risk: CommandRisk) -> None:
    scripts: list[str] = []
    files_start = 0
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-e", "--expression") and i + 1 < len(args):
            scripts.append(args[i + 1])
            i += 2
            continue
        if arg.startswith("--expression="):
            scripts.append(arg.split("=", 1)[1])
        elif arg.startswith("-i") or arg.startswith("--in-place") or arg == "-I":
            targets = _positional(args[i + 1:])
            _write_targets(targets[1:] if not scripts else targets, risk, "edits files in place with sed")
            if not targets:
                risk.raise_to(MEDIUM, "edits files in place with sed")
            return
        elif arg in ("-f", "--file") or arg.startswith("--file="):
            risk.raise_to(MEDIUM, "runs a sed script file")
            return
        elif not arg.startswith("-") or arg == "-":
            files_start = i
            break
        i += 1
    else:
        files_start = len(args)
    if not scripts and files_start < len(args):
        scripts.append(args[files_start])
    for script in scripts:
        flags = "".join(match.group(2) for match in _SED_COMMAND.finditer(script))
        rest = _SED_ADDRESS.sub("", _SED_COMMAND.sub("", script))
        if "e" in flags or "e" in rest:
            risk.raise_to(HIGH, "runs a sed script that can run commands")
            return
        if "w" in flags.lower() or not set(rest) <= _SED_SAFE_REST:
            risk.raise_to(MEDIUM, "runs a sed script that may write files")
            return
