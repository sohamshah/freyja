#!/usr/bin/env bash
#
# scripts/rebuild.sh — build Freyja, install it to /Applications, and
# relaunch it, keeping macOS permissions (TCC) across builds.
#
# Usage
# ─────
#   npm run rebuild                 build, install, relaunch, wait for the window
#   npm run rebuild -- --no-open    build + install, don't launch
#   npm run rebuild -- --build-only build and package, leave the installed app and daemons alone
#   npm run rebuild -- --python     rebuild the Python bundle even if its inputs did not change
#   npm run rebuild -- --verbose    show build output as it runs (otherwise it goes to out/rebuild.log)
#   FREYJA_SIGN_IDENTITY="Other Name" npm run rebuild   sign with another keychain identity
#
# What it does
# ────────────
#   1. Builds while the old Freyja keeps running: the renderer and main
#      process (vite + esbuild), the Python bundle (only when uv.lock,
#      pyproject.toml, the native crate or the bundling script changed),
#      and the .app (electron-builder --dir). No DMG: `npm run dist` makes
#      one when you need to share a build. If a build step fails, the
#      script stops and the running Freyja is untouched.
#   2. Quits Freyja and waits until it has exited.
#   3. Swaps the new .app into /Applications (an APFS clone, then a rename).
#      Without admin rights it swaps only the app's Contents folder.
#   4. Clears macOS window-restoration state and opens Freyja.
#   5. Restarts the gateway and scheduler daemons, which otherwise keep
#      running the old Python code.
#   6. Waits for the app to log "window shown" in ~/.freyja/logs/desktop.log.
#
# Run from inside Freyja (an agent's bash tool, or the Slack gateway), the
# script hands itself to a detached process first: quitting Freyja would
# otherwise end it half way, with the old app gone and the new one not
# installed. The output then goes to ~/.freyja/logs/rebuild.log.
#
# Signing and permissions
# ───────────────────────
# macOS keys TCC grants (Screen Recording, Accessibility, Input Monitoring,
# Full Disk Access) by the app's code-signing "Designated Requirement".
# An ad-hoc signature changes on every build, so macOS would forget every
# grant. This script signs every build with the same self-signed
# certificate ("Freyja Dev"), so a rebuild is the same app to TCC.
#
# One-time setup: `npm run setup-signing-cert` creates the certificate,
# imports it into the login keychain and trusts it for code signing. Check:
#   security find-identity -v -p codesigning | grep "Freyja Dev"
# After the first rebuild with that identity, grant the permissions once in
# System Settings → Privacy & Security (the script lists them that once).
#
# To start TCC from a clean slate: tccutil reset All co.freyja.desktop

set -euo pipefail

# Resolve repo root regardless of where the script is invoked from.
cd "$(dirname "$0")/.."

IDENTITY="${FREYJA_SIGN_IDENTITY:-Freyja Dev}"
APP_ID="co.freyja.desktop"
SRC="out/mac-arm64/Freyja.app"
DST="/Applications/Freyja.app"
APP_BIN="$DST/Contents/MacOS/Freyja"
DESKTOP_LOG="$HOME/.freyja/logs/desktop.log"
BUILD_LOG="out/rebuild.log"
PY_STAMP="python-bundle/.inputs.sha256"

OPEN_APP=1
BUILD_ONLY=0
FORCE_PYTHON=0
VERBOSE=0
for arg in "$@"; do
  case "$arg" in
    --no-open) OPEN_APP=0 ;;
    --build-only) BUILD_ONLY=1 ;;
    --python) FORCE_PYTHON=1 ;;
    --verbose|-v) VERBOSE=1 ;;
    --help|-h)
      sed -n '2,/^set -euo pipefail/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (see --help)" >&2
      exit 2
      ;;
  esac
done

# ───── started from inside Freyja → continue detached ────────────────
started_inside_freyja() {
  local pid=$PPID cmd
  while [ -n "$pid" ] && [ "$pid" -gt 1 ]; do
    cmd=$(ps -o command= -p "$pid" 2>/dev/null) || return 1
    case "$cmd" in *"/Freyja.app/Contents/"*) return 0 ;; esac
    pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ')
  done
  return 1
}
if [ -z "${FREYJA_REBUILD_DETACHED:-}" ] && started_inside_freyja; then
  DETACHED_LOG="$HOME/.freyja/logs/rebuild.log"
  mkdir -p "$(dirname "$DETACHED_LOG")"
  # `set -m` gives the background job its own process group, so stopping
  # the command that started it does not stop the rebuild. nohup keeps it
  # alive when that session ends. Output goes to a file because the pipe
  # back to Freyja closes when Freyja quits.
  set -m
  FREYJA_REBUILD_DETACHED=1 nohup bash "$0" "$@" >"$DETACHED_LOG" 2>&1 </dev/null &
  echo "Started from inside Freyja, so the rebuild continues in the background (pid $!)."
  echo "Freyja will quit and relaunch when the build is done. Progress: $DETACHED_LOG"
  exit 0
fi

START=$SECONDS
step() { printf '→ %s  [%ss]\n' "$*" "$((SECONDS - START))"; }

mkdir -p out
: >"$BUILD_LOG"

# Runs one build step. Its output goes to out/rebuild.log (or the terminal
# with --verbose); on failure the script shows the end of it and stops
# before anything touches the installed app.
run_step() {
  local rc=0
  if [ "$VERBOSE" -eq 1 ]; then
    set +e
    "$@" 2>&1 | tee -a "$BUILD_LOG"
    rc=${PIPESTATUS[0]}
    set -e
  else
    "$@" >>"$BUILD_LOG" 2>&1 || rc=$?
  fi
  if [ "$rc" -ne 0 ]; then
    echo >&2
    echo "ERROR: build step failed (exit $rc): $*" >&2
    tail -40 "$BUILD_LOG" | sed 's/^/    /' >&2
    echo >&2
    echo "Full log: $BUILD_LOG. The running Freyja was not touched." >&2
    exit 1
  fi
}

# ───── one rebuild at a time ─────────────────────────────────────────
# Several sessions share this checkout. Two rebuilds at once would write
# the same out/ folder and swap /Applications/Freyja.app under each other.
LOCK_DIR="out/.rebuild.lock"
if ! mkdir "$LOCK_DIR" 2>/dev/null; then
  OTHER=$(cat "$LOCK_DIR/pid" 2>/dev/null || echo "")
  if [ -n "$OTHER" ] && kill -0 "$OTHER" 2>/dev/null; then
    echo "ERROR: another rebuild is running (pid $OTHER). Wait for it, or stop it first." >&2
    exit 1
  fi
  # The last rebuild died without cleaning up; its lock is stale.
  rm -rf "$LOCK_DIR"
  mkdir "$LOCK_DIR"
fi
echo $$ >"$LOCK_DIR/pid"
trap 'rm -rf "$LOCK_DIR"' EXIT

# ───── pre-flight ────────────────────────────────────────────────────
if ! security find-identity -v -p codesigning | grep -F "\"$IDENTITY\"" >/dev/null; then
  cat >&2 <<EOF
ERROR: code-signing identity "$IDENTITY" not found in keychain.

Either:
  · Run: npm run setup-signing-cert
  · Or export FREYJA_SIGN_IDENTITY to point at an existing identity:
        security find-identity -v -p codesigning
    lists the candidates.
EOF
  exit 1
fi

if ! command -v uv >/dev/null 2>&1; then
  cat >&2 <<EOF
ERROR: \`uv\` not on PATH. Install with:
  curl -LsSf https://astral.sh/uv/install.sh | sh
Then re-run \`npm run rebuild\`.
EOF
  exit 1
fi

# Reinstall when package-lock.json is newer than the last install, so a
# pulled Electron or package security bump is what gets packaged. npm ci
# installs exactly what the lock pins.
if [ ! -d node_modules ] || [ package-lock.json -nt node_modules/.package-lock.json ]; then
  step "Installing npm deps (package-lock.json changed)"
  run_step npm ci --no-audit --no-fund
fi

# ───── 1. build (the running Freyja is untouched) ────────────────────
step "Syncing Python deps (uv)"
# --locked: install exactly what uv.lock pins (the versions with security
# fixes) and fail if pyproject.toml has changed without a lock refresh,
# instead of silently resolving new versions into the shipped bundle.
run_step uv sync --locked --quiet

# The Python bundle copies the interpreter, the stdlib, site-packages and
# the native crate, then signs 49 binaries: ~12 s. Its content depends
# only on the inputs hashed here (uv sync makes .venv match uv.lock
# exactly), so it is rebuilt only when one of them changes. Native crate
# files come from git so build outputs (target/, the built .so) do not
# count as changes.
python_inputs_hash() {
  {
    shasum -a 256 uv.lock pyproject.toml scripts/bundle-python.sh build/entitlements.mac.inherit.plist
    echo "identity=$IDENTITY"
    .venv/bin/python -c 'import sys; print(sys.version)'
    git ls-files -co --exclude-standard -z native/freyja_native | xargs -0 shasum -a 256
  } | shasum -a 256 | cut -d' ' -f1
}
PY_HASH=$(python_inputs_hash)
if [ "$FORCE_PYTHON" -eq 1 ] || [ ! -x python-bundle/bin/python3 ] \
  || [ "$(cat "$PY_STAMP" 2>/dev/null || true)" != "$PY_HASH" ]; then
  step "Rebuilding the Python bundle"
  run_step env FREYJA_SIGN_IDENTITY="$IDENTITY" bash scripts/bundle-python.sh
  echo "$PY_HASH" >"$PY_STAMP"
else
  step "Python bundle is current (its inputs have not changed; --python rebuilds it anyway)"
fi

step "Building the renderer, main process and preloads"
run_step npm run --silent build

step "Packaging Freyja.app (signed as \"$IDENTITY\")"
run_step env FREYJA_SIGN_IDENTITY="$IDENTITY" npx electron-builder --mac --dir
if [ ! -d "$SRC" ]; then
  echo "ERROR: $SRC not found after packaging. Log: $BUILD_LOG" >&2
  exit 1
fi
if ! codesign --verify --deep --strict "$SRC" 2>>"$BUILD_LOG"; then
  echo "ERROR: the new app's signature does not verify. Log: $BUILD_LOG" >&2
  echo "The running Freyja was not touched." >&2
  exit 1
fi
if [ "$BUILD_ONLY" -eq 1 ]; then
  echo
  echo "✓ Built $SRC in $((SECONDS - START))s (--build-only: not installed)."
  exit 0
fi

# ───── 2. quit Freyja ────────────────────────────────────────────────
freyja_running() { pgrep -f "^$APP_BIN" >/dev/null 2>&1; }

if freyja_running; then
  step "Quitting Freyja"
  # A normal quit: Freyja finishes its session saves (up to 3 s), stops
  # its bridge, then exits. Only a quit that hangs gets a signal.
  osascript -e 'with timeout of 10 seconds' \
    -e "tell application id \"$APP_ID\" to quit" \
    -e 'end timeout' >/dev/null 2>&1 || true
  for _ in $(seq 1 60); do freyja_running || break; sleep 0.25; done
  if freyja_running; then
    echo "  · still running after 15 s; sending SIGTERM"
    pkill -TERM -f "^$APP_BIN" 2>/dev/null || true
    for _ in $(seq 1 20); do freyja_running || break; sleep 0.25; done
  fi
  if freyja_running; then
    echo "  · still running; sending SIGKILL"
    pkill -KILL -f "^$APP_BIN" 2>/dev/null || true
    sleep 0.5
  fi
fi

# ───── 3. install ────────────────────────────────────────────────────
# Clone the build next to the repo (APFS clonefile: ~1 s, no extra disk),
# then swap it in with two renames, so /Applications/Freyja.app is
# missing only between them. No sudo: the app folder belongs to the user.
#
# A user without admin rights cannot rename or delete anything directly
# in /Applications (root:admin, mode 775). The Freyja.app folder still
# belongs to the user, so the swap then happens one level down, on its
# Contents folder. The app's path stays the same, so the daemons' paths
# and the TCC grants do not change.
step "Installing to $DST"
STAGE="out/.install-new"
OLD="out/.install-old"
rm -rf "$STAGE" "$OLD"
mkdir -p "$STAGE" "$OLD"
if ! cp -Rc "$SRC" "$STAGE/" 2>/dev/null; then
  rm -rf "$STAGE/Freyja.app"
  cp -R "$SRC" "$STAGE/"
fi
if [ -w "$(dirname "$DST")" ]; then
  SWAP_NEW="$STAGE/Freyja.app"
  SWAP_DST="$DST"
  SWAP_OLD="$OLD/Freyja.app"
elif [ -d "$DST" ] && [ -w "$DST" ]; then
  echo "  · cannot write $(dirname "$DST") (no admin rights); replacing $DST/Contents in place"
  SWAP_NEW="$STAGE/Freyja.app/Contents"
  SWAP_DST="$DST/Contents"
  SWAP_OLD="$OLD/Contents"
else
  cat >&2 <<EOF
ERROR: cannot install to $DST. This account cannot write $(dirname "$DST"),
and $DST is missing or does not belong to you. An admin can give you the
folder once. After that, every rebuild works without admin rights:
  sudo mkdir -p "$DST" && sudo chown "$USER":staff "$DST"
EOF
  exit 1
fi
if [ -e "$SWAP_DST" ]; then
  mv "$SWAP_DST" "$SWAP_OLD"
fi
if ! mv "$SWAP_NEW" "$SWAP_DST"; then
  echo "ERROR: could not move the new app into $DST." >&2
  if [ -e "$SWAP_OLD" ]; then
    mv "$SWAP_OLD" "$SWAP_DST" && echo "The previous app is back in place." >&2
  fi
  exit 1
fi
echo "  · designated requirement (must stay the same across rebuilds for TCC):"
codesign --display --requirements - "$DST" 2>&1 | sed -n 's/^designated => /      /p'

# ───── 4. launch ─────────────────────────────────────────────────────
# Electron never tells AppKit that it quit cleanly, so after a ⌘Q macOS
# restored the old windows into the next launch; one such launch never
# showed its window. The app turns restoration off itself too, but that
# only takes effect from its next launch.
defaults write "$APP_ID" ApplePersistenceIgnoreState -bool YES
rm -rf "$HOME/Library/Saved Application State/$APP_ID.savedState"

log_size() { stat -f %z "$DESKTOP_LOG" 2>/dev/null || echo 0; }
LOG_OFFSET=$(log_size)
if [ "$OPEN_APP" -eq 1 ]; then
  step "Launching Freyja"
  open "$DST"
fi

# ───── 5. restart the daemons ────────────────────────────────────────
# launchd keeps the old daemons running the old Python code, which only
# loads at process start, so each one is restarted here.
DAEMON_FAILED=0

# The gateway: wait for the old PID to exit before `start` (start is a
# no-op while the old one is still draining, and with
# KeepAlive.SuccessfulExit=false nothing restarts it after it exits 0),
# then wait for a new PID, and say so loudly if none appears.
restart_gateway() {
  [ -f "$HOME/Library/LaunchAgents/co.freyja.gateway.plist" ] || return 0
  step "Restarting the gateway daemon"
  local pid_file="$HOME/.freyja/.gateway.pid" old_pid="" new_pid="" candidate
  [ -f "$pid_file" ] && old_pid=$(cat "$pid_file" 2>/dev/null || echo "")
  launchctl stop co.freyja.gateway 2>/dev/null || true
  if [ -n "$old_pid" ]; then
    for _ in $(seq 1 30); do kill -0 "$old_pid" 2>/dev/null || break; sleep 0.5; done
    if kill -0 "$old_pid" 2>/dev/null; then
      echo "  · old daemon (pid $old_pid) did not exit in 15 s; sending SIGKILL"
      kill -KILL "$old_pid" 2>/dev/null || true
      sleep 1
    fi
  fi
  launchctl start co.freyja.gateway 2>/dev/null || true
  for _ in $(seq 1 30); do
    candidate=$(cat "$pid_file" 2>/dev/null || echo "")
    if [ -n "$candidate" ] && [ "$candidate" != "$old_pid" ] && kill -0 "$candidate" 2>/dev/null; then
      new_pid=$candidate
      break
    fi
    sleep 0.5
  done
  if [ -n "$new_pid" ]; then
    echo "  · gateway up: pid $new_pid (was ${old_pid:-none})"
    return 0
  fi
  echo "  · ERROR: the gateway daemon did not come up within 15 s."
  echo "  · Last 20 lines of ~/.freyja/logs/gateway.err:"
  tail -20 "$HOME/.freyja/logs/gateway.err" 2>/dev/null | sed 's/^/      /'
  echo "  · Fix the error, then run: launchctl start co.freyja.gateway"
  return 1
}

# The scheduler: re-register the job from the plist on disk instead of
# kickstarting whatever launchd has loaded. The loaded job can differ from
# the file (a test once registered one pointing into a deleted temp
# folder), and `kickstart -k` on a job launchd can't start waits forever.
# Every launchctl call has a time limit (macOS ships no `timeout`).
run_with_timeout() {
  local secs=$1
  shift
  "$@" &
  local pid=$!
  (sleep "$secs"; kill "$pid" 2>/dev/null) &
  local watcher=$!
  local rc=0
  wait "$pid" || rc=$?
  kill "$watcher" 2>/dev/null || true
  wait "$watcher" 2>/dev/null || true
  return "$rc"
}
restart_scheduler() {
  local plist="$HOME/Library/LaunchAgents/com.freyja.scheduler.plist"
  [ -f "$plist" ] || return 0
  step "Restarting the scheduler daemon"
  local job="gui/$(id -u)/com.freyja.scheduler"
  run_with_timeout 15 launchctl bootout "$job" 2>/dev/null || true
  # bootout returns before launchd has removed the job, and bootstrap
  # fails while the old one is still there.
  for _ in $(seq 1 20); do launchctl print "$job" >/dev/null 2>&1 || break; sleep 0.5; done
  if run_with_timeout 15 launchctl bootstrap "gui/$(id -u)" "$plist"; then
    echo "  · registered from $plist"
    return 0
  fi
  echo "  · WARN: scheduler restart failed. If briefings look stale, run:"
  echo "      launchctl bootout $job"
  echo "      launchctl bootstrap gui/$(id -u) $plist"
  return 1
}

restart_gateway || DAEMON_FAILED=1
restart_scheduler || DAEMON_FAILED=1
rm -rf "$OLD" "$STAGE"

# ───── 6. confirm the window ─────────────────────────────────────────
WINDOW_FAILED=0
if [ "$OPEN_APP" -eq 1 ]; then
  step "Waiting for the Freyja window"
  deadline=$((SECONDS + 45))
  nudged=0
  found=""
  while [ "$SECONDS" -lt "$deadline" ]; do
    [ "$(log_size)" -lt "$LOG_OFFSET" ] && LOG_OFFSET=0 # the log rotated
    found=$(tail -c +"$((LOG_OFFSET + 1))" "$DESKTOP_LOG" 2>/dev/null | grep -m1 'window shown' || true)
    [ -n "$found" ] && break
    # `open` on a running app sends it "activate", which shows a hidden
    # window. One nudge if nothing showed in the first 20 s.
    if [ "$nudged" -eq 0 ] && [ "$SECONDS" -ge $((deadline - 25)) ] && freyja_running; then
      echo "  · no window yet; asking Freyja to show it"
      open "$DST"
      nudged=1
    fi
    sleep 0.5
  done
  if [ -n "$found" ]; then
    echo "  · ${found#* }"
  else
    WINDOW_FAILED=1
    echo "  · WARN: Freyja did not report a window within 45 s."
    freyja_running || echo "    Freyja is not running: it exited or failed to start."
    echo "    Last lines of $DESKTOP_LOG:"
    tail -8 "$DESKTOP_LOG" 2>/dev/null | sed 's/^/      /'
    echo "    Crash records, if any: ~/.freyja/main-events.jsonl"
  fi
fi

# ───── first rebuild with this identity: list the grants ─────────────
TCC_NOTE_STAMP="out/.tcc-note-identity"
if [ "$(cat "$TCC_NOTE_STAMP" 2>/dev/null || true)" != "$IDENTITY" ]; then
  cat <<'PERMS_BLOCK'

  First rebuild with this signing identity: grant these once
  ──────────────────────────────────────────────────────────
  System Settings → Privacy & Security. Later rebuilds keep them.

  · Screen Recording (required): lets agents see the screen outside
    Freyja's own window. Without it, computer use cannot see anything.
  · Accessibility (required): lets Freyja read and control other apps'
    UI: find a button by its label, click it, scroll a pane.
  · Input Monitoring (required): lets Freyja move the mouse, click and
    type into other apps.
  · Full Disk Access (optional): lets Freyja and its bash commands reach
    protected folders such as ~/Library, ~/Documents and ~/Downloads.

  If you see duplicate Freyja rows from older unsigned builds, remove
  them with `-` and keep the row for /Applications/Freyja.app. Quit and
  relaunch Freyja after the last grant.
PERMS_BLOCK
  echo "$IDENTITY" >"$TCC_NOTE_STAMP"
fi

echo
if [ "$DAEMON_FAILED" -eq 1 ] || [ "$WINDOW_FAILED" -eq 1 ]; then
  echo "✗ Installed in $((SECONDS - START))s, with the problems above."
  exit 1
fi
echo "✓ Done in $((SECONDS - START))s."
