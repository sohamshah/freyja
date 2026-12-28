<p align="center">
  <img src="assets/icon.png" width="108" alt="Freyja icon" />
</p>

<h1 align="center">Freyja</h1>

<p align="center">
  <strong>A Mac-native cockpit for long-running, visual, multi-agent work.</strong>
</p>

<p align="center">
  Freyja is an agentic desktop app that can write code, browse the web, operate your Mac,
  spawn specialist subagents, preserve the full session trajectory, and show what is
  happening while the work is still alive.
</p>

<p align="center">
  <img src="docs/assets/freyja-system-map.svg" alt="Freyja system map" />
</p>

> **Platform:** macOS on Apple Silicon  
> **Status:** internal alpha, `v0.1.0`  
> **Stack:** Electron · React · TypeScript · Python · Rust · pyo3

---

## What It Is

Most agent apps are either chat boxes with tools bolted on, or opaque runners that become impossible to inspect once the work gets large. Freyja is built for the messy middle: multi-hour sessions, many subagents, computer-use screenshots, tool traces, files changing under your feet, context compaction, and models with different strengths working in parallel.

The product goal is simple: give powerful agents a real desktop mission-control surface without hiding the machinery. You should be able to watch the swarm, inspect the evidence, jump to a file edit, see when context was compacted, and recover the trajectory later.

---

## Setup

### Prerequisites

- macOS on Apple Silicon
- Node 18+, Python 3.11+, [`uv`](https://docs.astral.sh/uv/), Rust toolchain

```bash
brew install node python uv rustup-init && rustup-init
```

### Install

```bash
git clone https://github.com/sohamshah/freyja.git && cd freyja
cp .env.example .env   # fill in your API keys — see the .env section below
npm install
uv sync --extra dev

# One-time native extension build (macOS screen capture / input / accessibility)
cd native/freyja_native && uv run maturin develop --release && cd ../..
```

### Run

**Development (hot reload):**

```bash
npm run dev
```

Vite hot-reloads the renderer. Bridge and engine edits require an app restart. Computer-use permissions are gated by the parent process, so for realistic screen/input testing use the packaged build instead.

**Packaged `.app` build (needed for computer-use, TCC permissions):**

```bash
npm run setup-signing-cert   # one-time — creates a self-signed Keychain cert so
                             # TCC grants persist across rebuilds
npm run rebuild              # builds, signs, installs to /Applications, relaunches
```

`npm run rebuild` replaces `/Applications/Freyja.app` and preserves macOS TCC grants (Screen Recording, Accessibility, Input Monitoring, Full Disk Access) across rebuilds by signing every build with the same self-signed cert. You grant permissions once.

The build runs while the old Freyja keeps running, so a failed build leaves it untouched. The Python bundle is rebuilt only when `uv.lock`, `pyproject.toml`, the native crate or the bundling script changes. When the build is done, the script quits Freyja, swaps the new app in, restarts the gateway and scheduler daemons, and waits until the new window shows. Build output goes to `out/rebuild.log`. Flags: `--build-only` (build and package, install nothing), `--no-open`, `--python` (force a Python bundle rebuild), `--verbose`. An agent inside Freyja can run it too: the script detaches and logs to `~/.freyja/logs/rebuild.log`.

<details>
<summary>Manual cert setup (if you prefer the Keychain GUI)</summary>

1. Open **Keychain Access → Certificate Assistant → Create a Certificate…**
2. Name it `Freyja Dev`, Identity Type `Self Signed Root`, Certificate Type `Code Signing`. Tick **Let me override defaults** to extend validity past one year.
3. Right-click the cert → **Get Info → Trust → Code Signing: Always Trust**.

Verify with:
```bash
security find-identity -v -p codesigning | grep "Freyja Dev"
```
</details>

Other build targets:

```bash
npm run package   # build .app into out/mac-arm64/ (no install)
npm run dist      # build .app + create a DMG
```

---

## Environment Variables

Copy `.env.example` to `.env` and fill in what you need.

### Model providers — set at least one

| Variable | Provider | Notes |
|---|---|---|
| `ANTHROPIC_API_KEY` | Anthropic | Claude Fable / Opus / Sonnet / Haiku |
| `OPENAI_API_KEY` | OpenAI | GPT-6 and GPT-5.x families; also `generate_image` on GPT Image (the default) and `generate_svg` on GPT Image |
| `CEREBRAS_API_KEY` | Cerebras | No catalog model at present: Cerebras archived `zai-glm-4.7` (Oct 2026). The provider stays for when one is added. |
| `FIREWORKS_API_KEY` | Fireworks | Kimi K3, DeepSeek V4.1 Flash, MiniMax M3, GLM 5.3 (`glm-5.3-fireworks`, `glm-5.3-flash-fireworks`) |
| `ZAI_API_KEY` | Z.ai (first-party) | `glm-5.3` — the default model for new sessions (override with `FREYJA_MODEL`) — and `glm-5.3-flash`. Optional `ZAI_BASE_URL` switches to the GLM Coding Plan endpoint. |

The GLM 5.3 family is reachable through **two providers**: the `-fireworks`
ids run the same weights on Fireworks with a separate key and quota pool, and
each route is the other's first fallback. Reasoning is mandatory on all four
(ladder `low`/`high`/`max`, no off). `glm-5.3-flash` is natively multimodal
(image input); plain `glm-5.3` is text-only.
| `GEMINI_API_KEY` | Google | Gemini 4 Argon and the 3.x line (2.5 access is limited to projects that used it before); also required for the `analyze_video` tool and for `generate_image` on Nano Banana |

### Tools

| Variable | Used by | Notes |
|---|---|---|
| `PARALLEL_API_KEY` | `web_search`, `web_fetch`, `web_research` | Required for all web/search tools |
| `QUIVER_API_KEY` | `generate_svg` | Quiver Arrow 2.5: creates, edits, animates and vectorizes SVG |
| `GROK_API_KEY` | `twitter_search`, `generate_image` | xAI key (starts with `xai-`). Adds Grok Imagine Image 2.0 |
| `META_API_KEY` | `generate_image` | Optional. Adds Muse Image 2, the cheapest image model at $0.01 an image. The team needs billing set up at dev.meta.ai |

### Slack gateway

| Variable | Notes |
|---|---|
| `SLACK_BOT_TOKEN` | `xoxb-…` Bot token from **Settings → Install App**. Comma-separate for multi-workspace. |
| `SLACK_APP_TOKEN` | `xapp-…` App-Level Token (scope: `connections:write`) from **Settings → Socket Mode**. |

See [Slack gateway setup](#slack-gateway) below for the guided wizard.

### Freyja runtime (optional)

| Variable | Default | Notes |
|---|---|---|
| `FREYJA_MODEL` | `glm-5.3-fireworks` | Default model for new sessions |
| `FREYJA_WORKSPACE` | `~` | Root workspace directory |
| `FREYJA_PERMISSION_AUTO` | `low` | Auto-approval tier for desktop sessions: `low` (read-only auto), `medium`, `high`, `yolo` (never asks). Sub-agents use their session's tier. At every tier, `yolo` included, a desktop session asks before it writes a protected path: shell startup files, LaunchAgents, cron, `~/.ssh`, git hooks and config, and Freyja's own `.env`, settings, `mcp.json` and control files. File writes outside the workspace ask at `high`. |
| `FREYJA_GATEWAY_PERMISSION_AUTO` | `low` | Auto-approval tier for chat-gateway (Slack) sessions. A step above it waits for the owner's Approve on a Slack card that shows the exact tool call, and no answer within `FREYJA_PERMISSION_TIMEOUT_SEC` is a deny. A higher tier is an opt-out, and the gateway logs a warning at start. A turn that holds anyone else's messages auto-approves `low` only, and a protected-path write always asks. See `docs/SLACK-GATEWAY.md` section 15. |
| `FREYJA_DEBUG_LOG` | `0` | Set to `1` to journal every bridge event to `~/.freyja/bridge-events.jsonl` for debugging. Rows are redacted and the file is owner-only; it rolls over at 100 MB and keeps one previous file |
| `FREYJA_COMPUTER_ENABLED` | `0` | Set to `1` to enable computer-use tools |
| `FREYJA_IMAGE_MODEL` | `gpt-image-2.6-sunburst` | Default for `generate_image`; a call's `model` overrides it. Also `gpt-image-2.6-flare` (faster), `gemini-nano-banana-3` (4K, 8K and upscaling), `muse-image-2.0` (cheapest) and `grok-imagine-image-2.0`. The older `gpt-image-2.5-*`, `gpt-image-2` and `gemini-nano-banana-2.1` ids still work. |
| `FREYJA_FRAME_DUMP` | `0` | Set to `1` to write every computer-use frame to disk for debugging. Off by default because the frames are screenshots of your screen |
| `FREYJA_FRAME_DUMP_DIR` | `~/.freyja/last-frames` | Directory for frame dumps. Each session keeps its newest 20 frames, and `latest.jpg` is the last frame of any session. Frames of earlier sessions are not removed |
| `FREYJA_HEADLESS` | `0` | Run bridge without Electron UI |
| `FREYJA_TOOL_ENV_PASSTHROUGH` | empty | Names of secret env vars that the agent's tools may see, comma-separated (for example `GITHUB_TOKEN,OPENAI_API_KEY`). By default the bash tool, monitors, MCP servers and other tool processes get no variable whose name holds KEY, TOKEN, SECRET, PASSWORD, CREDENTIAL, AUTH or COOKIE, and no value with a known key shape. Claude Code and Codex sessions keep your own keys but not Freyja's Slack and proxy tokens. MCP servers get only the variables their config names. |
| `FREYJA_PERMISSION_TIMEOUT_SEC` | `30` | Seconds to wait for permission approvals |

**Minimum viable `.env` to get started:**

```bash
ANTHROPIC_API_KEY=sk-ant-...
PARALLEL_API_KEY=...
```

---

## Slack Gateway

Freyja includes a background gateway daemon that lets you chat with the same agent engine from Slack, without the desktop app running. It uses Socket Mode — no public URL or inbound firewall rules required.

### Guided setup

```bash
freyja setup slack
```

The wizard walks you through:
1. Generating the Slack app manifest and copying it to your clipboard
2. Creating the app at api.slack.com
3. Enabling Socket Mode and collecting the App-Level Token (`xapp-…`)
4. Installing to your workspace and collecting the Bot Token (`xoxb-…`)
5. Verifying tokens via `auth_test`
6. Installing and starting the gateway as a launchd service

### Manual gateway management

```bash
freyja gateway run          # foreground daemon (dev / debug)
freyja gateway install      # install launchd plist + start
freyja gateway uninstall    # stop + remove plist
freyja gateway start        # launchctl start (already-installed plist)
freyja gateway stop         # graceful SIGTERM
freyja gateway status       # show running pid + connected platforms
freyja gateway logs         # tail the gateway log
freyja gateway logs --follow
```

### Gateway config (`~/.freyja/gateway.yaml`)

```yaml
defaults:
  model: claude-sonnet-4-6        # default model for gateway sessions
  coordination_strategy: bus      # bus | isolated | kanban

slack:
  # Map of workspace_id → list of allowed user IDs. Everyone let in gets the full toolset unless enable_tool_filter is on.
  # "*" = every member of that workspace. Empty list = nobody.
  # Workspace absent = deny-all (safe default for shared workspaces).
  allowed_user_ids:
    T012345: [U001, U002]
  enforce_workspace_allowlist: true   # kept for old files; false no longer opens anything
  mention_required_in_channels: true  # DMs always respond; channels need @mention
  reply_in_thread: true
  enable_tool_filter: false           # set true in shared workspaces to restrict tools
```

---

## What It Can Do

### Desktop chat

Streaming text, tool calls and results, inline computer-use frames, pasted images, file diffs, and a persistent session sidebar. Supports multiple panes for side-by-side session views.

### Computer use

Drive macOS directly: screenshot, click, type, scroll, move mouse, inspect windows, read accessibility trees, find elements, query displays, and execute multi-step UI automation loops. Requires Screen Recording, Accessibility, and Input Monitoring permissions — granted once when using the signed `.app` bundle.

### Appshots

One keypress sends the window you are looking at to Freyja: a picture of it plus its text, including text scrolled out of view. Press `⌃⌥⌘A` in any app and the capture lands as a card in the composer, where you can read the exact text before you send. The composer's `◰ appshot` button does the same for the window behind Freyja. Agents get the same view through the `appshot` tool, and Galdr through the `computer.read` verb. Password manager windows and Freyja's own windows are never captured. See `docs/APPSHOTS.md`.

### Subagent swarms

Spawn background subagents with dedicated profiles for different roles. The active coordination strategy controls how they collaborate:

| Strategy | Behavior |
|---|---|
| `bus` | Agents publish and read shared findings on a message bus. Siblings build on each other's discoveries. |
| `isolated` | Agents are fully independent leaf workers. The parent synthesizes. |
| `kanban` | A session board with cards, dependencies, status lanes, and structured handoffs. |

Swarms are visualized as a round-based mission graph: spawn waves, publish/read edges, kanban board state, and bus traffic stay visible after the swarm completes.

### Model mesh

29 model profiles across 5 provider families:

| Family | Models |
|---|---|
| Anthropic | Claude Fable 5.1, Fable 5, Opus 5.5 (+ Fast), Opus 4.8 (+ Fast), Opus 4.7, Opus 4.6, Sonnet 5.5, Sonnet 5, Sonnet 4.6, Haiku 4.5, Opus 4.5 |
| OpenAI | GPT-6 Astra (+ Ultrafast), GPT-6.1 Sol (+ Ultrafast), GPT-6 Luna, GPT-5.6 Sol / Terra / Luna, GPT-5.5, GPT-5.4, GPT-5.4 Pro, GPT-5.4 Mini |
| Cerebras | none at present (GLM 4.7 was archived by Cerebras) |
| Fireworks | Kimi K3, Kimi K3 Fast, DeepSeek V4.1 Flash, MiniMax M3, GLM 5.3, GLM 5.3 Flash |
| Z.ai | GLM 5.3, GLM 5.3 Flash |
| Google | Gemini 4 Argon, Gemini 4 Carbon (gated by Google until it opens to API keys), Gemini 3.1 Pro Preview, Gemini 3.8 Flash, Gemini 3.6 Flash, Gemini 3.5 Flash Lite, Gemini 3.1 Flash Lite |

Retired ids (for example `gemini-3.7-flash`, `kimi-k2.6`, `claude-sonnet-4-5`) are mapped to their replacements wherever a saved session, job, binding or profile still names them; see `RETIRED_MODEL_REPLACEMENTS` in `engine/providers.py`.

The model picker tracks context window, thinking-mode support, API key availability, and per-model reasoning history behavior. Provider adapters live in `engine/*_provider.py`; the catalog is in `engine/providers.py`.

### Generative UI widgets

Agents can render interactive HTML/SVG widgets directly in the conversation — metric dashboards, diagrams, charts, and structured input forms that submit back as the next user message.

- `widget_spec` returns the design-system reference (CSS classes, color ramps, Tabler icons, elicit form chrome, hard constraints)
- `show_widget` emits a `widget_render` event carrying the agent's HTML/SVG fragment, sandboxed in an iframe with a Freyja design-system runtime

### Context and compaction

Long sessions are first-class. Freyja tracks context pressure, compaction events, image history, and request media policy:

- Token pressure triggers a summary automatically, also in the middle of a long turn; the newest steps stay as they are
- Your messages, file changes and picture files are carried over a summary by code, word for word; `recall` reads everything else in full
- The summary reads the session's own cached prompt, so it sees the whole conversation at the cache-read rate, not a cut-down digest
- Compactions are visible in the transcript with before/after token estimates and a summary
- Screenshots stay in the agent's view until a summary; after it, the agent can reopen each one from its file
- The mission dashboard shows compaction cards and image-history policy

### Memory and skills

- Durable memory is file-backed under `~/.freyja/knowledge` and project-aware
- Skills are markdown files discovered from `~/.freyja/skills`, `~/.claude/skills`, `knowledge/`, and `.freyja/skills`
- Skill loading is explicit, visible in the UI, and tracked with usage metadata
- Custom agent profiles can be added as markdown files under `.freyja/agents` or `~/.freyja/agents`

### Goal mode

`/goal <objective>` sets a judge-evaluated goal loop. A skeptical judge agent periodically assesses whether the stated goal has been satisfied and can stop the loop or escalate blockers to the operator.

### Scheduled jobs

`schedule` tool lets agents create, inspect, and manage cron-style jobs that fire agent turns at specified times. Managed via `/schedule` in the chat or the `freyja gateway` CLI.

### MCP servers & plugins

External MCP servers (stdio, streamable HTTP, SSE) are configured in `~/.freyja/mcp.json` and exposed to the agent as `mcp__<server>__<tool>` tools. Manage them with `/mcp` (desktop chat, Settings → MCP servers, or the Slack gateway): `/mcp add <url|command>`, `/mcp catalog install <name>` from the curated `mcp-catalog/`, `/mcp login <server>` for OAuth 2.1 remotes, `/mcp status|test|tools`. Claude-Code-style plugins install with `/plugin install <path|git-url>` and register their skills (`<plugin>:` prefix) and servers. Full reference: `docs/mcp.md`.

---

## Tool Reference

The full tool surface, organized by category:

| Category | Tools |
|---|---|
| **File system** | `read_file`, `write_file`, `edit_file`, `edit_json`, `glob`, `grep`, `list_directory`, `artifacts` |
| **Shell** | `bash`, `monitor` |
| **Web / search** | `web_search`, `web_fetch`, `web_research` |
| **Browser** | `browser_execute_js`, `browser_screenshot` |
| **Computer use** | `screenshot`, `click`, `type_text`, `press_key`, `key_down`, `key_up`, `scroll`, `move_mouse`, `cursor_position`, `focus_window`, `list_windows`, `list_displays`, `inspect_region`, `find_element`, `read_ax_tree`, `appshot`, `wait`, `computer_use` |
| **Creative media** | `generate_image`, `generate_svg`, `analyze_video`, `view_image`, `send_attachment` |
| **Generative UI** | `widget_spec`, `show_widget` |
| **Memory / knowledge** | `memory`, `session_memory`, `working_memory`, `recall`, `record_user_preference` |
| **Skills** | `list_skills`, `search_skills`, `load_skill`, `propose_skill` |
| **Subagents** | `sub_agent`, `subagents`, `talk`, `list_agent_sessions` |
| **Coordination** | `tasks`, `kanban`, `publish_finding`, `read_findings` |
| **Context** | `summarize_context` |
| **Goals / scheduling** | `schedule` |
| **Utilities** | `tool_search`, `call_tool` |

### Streaming monitors

`monitor` runs a shell watch in the background and delivers stdout events into the owning conversation while the agent keeps working. Load its schema with `tool_search`, then start, inspect, or stop a watch:

```json
{"action":"start","command":"tail -n 0 -F /tmp/deploy.log | grep --line-buffered -E 'ready|failed|error|exited'","description":"Deployment state changes","timeout_ms":300000}
{"action":"list"}
{"action":"stop","id":"monitor_<returned id>"}
```

Monitors use the same command permissions, environment, working directory defaults, and process-group cancellation as `bash`. Stdout is batched for 200 ms, with bounded 500-character output fragments and 3,000-character batches. Stderr is logged but never triggers events unless redirected with `2>&1`; each log retains at most 1 MiB. Rate limiting permits a burst of ten notifications, then one every two seconds, suppressing excess output and stopping a persistently noisy source. Pending notifications from one watch are coalesced so they cannot crowd out other inbox messages.

The default lifetime is five minutes and the maximum is thirty; up to four watches can run in one session. Exit, expiry, and explicit stop produce terminal notices, including event counts. Output is untrusted data, not operator instructions. Flush pipeline stages per line and watch failure states as well as success: a silent watch does not prove health. A single completion is usually better handled by a command that exits. Use `schedule` for durable, periodic work: monitors do not survive process restart or session deletion, and WebSocket sources are not supported.

### Built-in subagent profiles

| Profile | Purpose |
|---|---|
| `general` | Default delegation; inherits parent model and safe tools |
| `explore` | Deep web/file/codebase research with bus publishing |
| `explore-fast` | Fast fanout lookup over a rotating low-latency model set |
| `code` | Isolated file/code edits with high thinking |
| `verify` | Independent read-only validation after implementation |
| `plan` | Read-only implementation planning |
| `review` | Read-only code review focused on bugs and regressions |
| `test` | Build/test execution and failure diagnosis |
| `browser-qa` | Frontend behavior, layout, and screenshot checks |
| `performance` | Profiling and low-risk optimization investigation |
| `docs` | Documentation and design-document writing |
| `memory-curator` | Skill and memory hygiene |
| `judge-deep` | Skeptical third-party adjudication for goal-mode loops |
| `skill-drafter` | Reviews conversations and proposes skill candidates for approval |
| `specifier` | Kanban card specifier — expands triage cards into structured specs |

Custom profiles can be added as markdown files under `.freyja/agents/` or `~/.freyja/agents/`.

---

## Architecture

Freyja ships as a single `.app` bundle with four layers:

| Layer | Tech | What it owns |
|---|---|---|
| UI | Electron, React, Vite, Tailwind, Zustand | Mission UI, chat, dashboard, diffs, artifacts, local persistence |
| Bridge | Python asyncio over JSONL stdin/stdout | Sessions, commands, subagent orchestration, skills, memory, events |
| Engine | Pure Python | Agent loop, provider adapters, compaction, context pressure, tool dispatch |
| Native | Rust + pyo3 | macOS screen capture, input, windows, accessibility primitives |

At runtime Electron spawns `bridge/freyja_bridge.py`, talks to it over JSONL, and proxies capture/input through the main process so macOS TCC permissions are owned by the app bundle instead of a random shell process.

```
Electron + React UI  →  Python JSONL bridge  →  Async agent engine
                                                         ↓
                                                 Provider adapters
                                               (Claude / GPT / Gemini / ...)
                                                         ↓
                                                   Tool registry
                                                         ↓
                                              Rust native macOS layer
```

The bridge also hosts the gateway daemon (`bridge/gateway/`) as a separate process tree — the Slack gateway runs independently of the Electron app.

### Project layout

```
freyja/
├── src/
│   ├── main/           Electron main process and native proxies
│   ├── preload/        contextBridge API
│   ├── renderer/       React UI, mission dashboard, activity rail
│   └── shared/         IPC and event types
├── bridge/
│   ├── freyja_bridge.py      JSONL bridge, sessions, commands, events
│   ├── gateway/              Slack gateway daemon + CLI + setup wizard
│   ├── knowledge/            File-backed memory and skill stores
│   └── tools/                Desktop tool registry and implementations
├── engine/
│   ├── runner.py             Async agent loop
│   ├── session.py            Transcript, compaction, image pruning
│   ├── compaction.py         LLM summary compaction strategy
│   ├── providers.py          Model registry and provider mesh
│   └── *_provider.py         Per-provider adapters
├── native/freyja_native/     Rust pyo3 macOS capture/input/window/AX layer
├── docs/                     Architecture, performance, skills, research
├── scripts/                  Dev, packaging, signing, trajectory export
├── tests/                    Python regression tests
└── .freyja/skills/           Starter project skills
```

---

## Useful Commands

```bash
# Development
npm run build
npm run dev

# Testing
uv run --extra dev pytest -q
python3 -m py_compile bridge/freyja_bridge.py engine/runner.py

# Packaging
npm run rebuild              # build + sign + install + relaunch
npm run rebuild -- --build-only   # build + sign, leave the installed app alone
npm run package              # build .app only
npm run dist                 # build .app + DMG

# Bridge standalone (debugging without Electron)
uv run python -m bridge.freyja_bridge
```

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| App starts in demo mode | Check `.env` — at minimum `ANTHROPIC_API_KEY` must be set. Check bridge startup logs (`FREYJA_DEBUG_LOG=1`). |
| Packaged bridge can't import modules | Run `npm run rebuild -- --python` to rebuild the Python bundle |
| Freyja runs but shows no window | Click its Dock icon: that shows a hidden window. `~/.freyja/logs/desktop.log` has each launch's timeline (app ready, window created, window shown) |
| `freyja_native` missing in dev | Run `uv run maturin develop --release` inside `native/freyja_native/` |
| Computer-use permissions fail | Grant Screen Recording, Accessibility, Input Monitoring (and Full Disk Access for paths outside `~/`) to `/Applications/Freyja.app`, then restart. If grants vanish after each rebuild, run `npm run setup-signing-cert` — `npm run rebuild` needs the `Freyja Dev` self-signed identity for TCC to persist. Reset with `tccutil reset All co.freyja.desktop`. |
| `web_search` / `web_fetch` fail | Set `PARALLEL_API_KEY` in `.env` |
| `generate_svg` returns auth error | Set `QUIVER_API_KEY` in `.env`. Check your credits at platform.quiver.ai/billing. Without Quiver, `model=gpt-image-2.6-sunburst` creates SVG on the OpenAI key. |
| Context grows large with screenshots | Use the dashboard image-policy view; provider requests auto-prune old tool-result images after the most recent few frames |
| Slack gateway not responding | Run `freyja gateway status` and `freyja gateway logs`. Verify `SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN` are set in `~/.freyja/.env`. |
| Adding a new model | See `docs/ADDING-A-MODEL.md` — there are 13+ codepoints that need matching updates |
| Every message in a session fails with the same API error | Run `/repair`. If the error names a tool, or `/repair` finds nothing, see `docs/SESSION-REPAIR.md` |

---

## Documentation

| Doc | Contents |
|---|---|
| `docs/ARCHITECTURE.md` | System architecture deep dive |
| `docs/ADDING-A-MODEL.md` | Checklist for adding a new model to the mesh |
| `docs/PERFORMANCE-DEEP-DIVE.md` | Renderer, media, session, and subagent performance analysis |
| `docs/SKILLS-MEMORY-DESIGN.md` | Skills and memory design |
| `docs/COMPACTION-DECISION-DRAFT.md` | Context compaction strategy and cooperative protocol |
| `docs/SLACK-GATEWAY.md` | Slack gateway protocol, manifest, and scopes reference |
| `docs/mcp.md` | MCP servers, OAuth, plugins, catalog, `/mcp` and `/plugin` command reference |
| `docs/SESSION-REPAIR.md` | What fixes a broken session by itself, what `/repair` does, and fixing a transcript by hand |
| `docs/jev-operator.md` | How `jev_computer_use` reads and drives apps and web pages |
| `docs/APPSHOTS.md` | Appshots: the hotkey, the `appshot` tool and voice verb, how reader mode reads a window, limits and safety |
| `docs/JEV-WEB-FINDINGS.md` | Why jev failed on a real booking site, what changed, and the measured effect |
| `evals/computer_use/README.md` | Mock web environments with ground-truth rewards for testing computer-use agents |
| `docs/TRAJECTORY-TRAINING.md` | Session trajectory export formats |
| `docs/WARP-FILE-EDIT-UX-RESEARCH.md` | File-edit UX research and design notes |

---

## License

MIT.
