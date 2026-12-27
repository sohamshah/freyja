"""
`jev_computer_use` tool: drive a macOS app with the Jev decision model.

Unlike `computer_use`, which spawns an LLM sub-agent that reads
screenshots and calls the atomic tools one by one, this tool runs the
observe → decide → act loop in code (bridge/tools/jev_operator) and asks
Jev one batched question set per step. An LLM is called only through three
doors: composing text for a field, replanning when the loop is stuck or the
accessibility tree does not describe the screen, and judging the end state.
Typical steps take ~0.5 s instead of several seconds. See docs/jev-operator.md.

The run is registered as a child session so its frames and actions show
up in the swarm UI exactly like a `computer_use` run.
"""

from __future__ import annotations

import asyncio
import os
import logging
import re
import time
import weakref
from typing import Any

from bridge.decisions.provider import DEFAULT_MODEL, TypeSafeProvider
from bridge.tools.base import (
    PermissionLevel,
    PermissionRequest,
    ToolDefinition,
    ToolResult,
    ToolTier,
)
from bridge.tools.computer_tools import ComputerToolSpec
from bridge.tools.computer_use_tool import _SCREEN_DRIVERS
from bridge.tools.jev_operator.handoff import (
    LLMHelper,
    completer_from_provider,
    default_llm_model,
)
from bridge.tools.jev_operator.items import (
    ItemsOutcome,
    render_items_result,
    run_items,
    validate_items,
)
from bridge.tools.jev_operator.loop import Operator, OperatorConfig, RunResult
from bridge.tools.sub_agent_registry import SubAgentState
from bridge.tools.sub_agent_tool import (
    SubAgentSpec,
    _fire,
    _record_to_dict,
    count_computer_calls,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_STEPS = 40
# The line in the run's pane after which the result text follows (the renderer
# draws the step log above it as a timeline and the result below it as a card).
RESULT_MARK = "[result]"
# Jev runs take turns on the screen: one started while another is going waits
# for it (an agent often starts two in one message) instead of failing. One
# lock per event loop, so tests on separate loops do not share it.
_SCREEN_TURNS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _screen_turn() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SCREEN_TURNS.get(loop)
    if lock is None:
        lock = _SCREEN_TURNS[loop] = asyncio.Lock()
    return lock


def render_result(result: Any) -> str:
    """Summary, the values the run read, footer, pending action, and (for runs
    that did not finish cleanly) the handoff."""
    text = result.summary
    # The check may already bullet its lines; strip only a marker and its space
    # (a value like "-5 °C" keeps its sign).
    report = [
        re.sub(r"^[-•*]\s+", "", line.strip())
        for line in (getattr(result, "report", "") or "").split("\n")
        if line.strip()
    ]
    if report:
        text += "\n\nRead:\n" + "\n".join(f"- {line}" for line in report)
    text += "\n\n" + result.footer()
    if getattr(result, "page", ""):
        text += f"\npage: {result.page}"
    if result.pending_action:
        text += f"\npending_action: {result.pending_action}"
    handoff = result.handoff()
    if handoff:
        text += "\n\n" + handoff
    return text


class JevComputerUseTool:
    def __init__(
        self, *, sub_spec: SubAgentSpec, enabled: bool = True, llm_model: str | None = None
    ) -> None:
        self._sub_spec = sub_spec
        self._enabled = enabled
        self._llm_model = llm_model
        self._counter = 0

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name="jev_computer_use",
            summary="Drive a macOS app or a web page (Arc, Chrome) quickly with the Jev decision model",
            tier=ToolTier.HOT,
            description="""Complete a goal in one macOS app, including web pages in Arc or Chrome, with a fast decision-model loop.

Choose the lightest route that works, in this order:
  1. No UI needed: bash, osascript, `open`, an API.
  2. `jev_computer_use` (this tool): native apps with labelled controls (Finder,
     Calculator, Notes, Mail, TextEdit), and web pages in Arc
     or Chrome, which it reads and drives through the page itself. Clicking and
     typing on a web page is UI work: do not run your own JavaScript in the page
     through osascript instead; a run does that with checks.
  3. `computer_use` (screenshot-based): canvas or custom-drawn UIs, games,
     remote desktops, and anything this tool returns `blocked` on because it
     could not read the app.

Each step reads the app (its accessibility tree, or the page's DOM in a
browser), asks Jev (a ~200 ms decision model) which listed control to click,
type into, or which key to press, acts, and checks the effect. An LLM is
consulted only to compose text for a field, to replan when stuck, or to check
the end state and write the summary.

Web pages (Arc, Chrome): put the address in the goal ("Open https://… and …").
The run opens it in a NEW tab and works only in that tab; your other tabs are
not touched, and a link that opens another tab is followed. Without an address
it continues in the front tab only if an earlier run opened or worked in it; it
never starts in a tab no run has used (the person's own tabs: mail, a call), and
says which tab was in front so you can give its address. Page runs use no
pointer or keyboard, so the browser can stay behind other windows, except on a
page that draws its own controls (a canvas app, an embedded frame): there the
run brings the browser forward and clicks and types from screenshots, with Jev
placing the described controls. To read something, say what to
report ("… and report the price of X", "list every project's name and ID"):
the values come back under `Read:`, including ones read on earlier pages of a
list, and `page:` names where the run ended. Controls below the visible area
are reachable directly; dropdown options are listed as rows, and a custom
dropdown's options appear once a click opens it. An embedded frame (another
site's widget inside the page) cannot be read through the page; the run names
it and works inside it from screenshots.

It runs in the BACKGROUND by default: the call returns at once with a run id,
and the result (summary plus a handoff block when it did not finish cleanly)
arrives in your inbox. While a native-app run is going it owns the pointer and
keyboard, so do not use your own click/type/scroll tools. Runs take turns: one
started while another is going waits for it, so start a run that depends on
another's result only after reading that result. Pass `wait=true` only when
you must block for the result. A returned `done` is a hint, not proof: check
it against the returned text before telling the person it worked. `partial`
means the run read everything the goal let it reach and names the values the
pages do not show (a quote behind a step the goal forbids): running it again
will not find them.

Write the goal well. Put the person's exact wording and every literal value
(names, numbers, URLs, text to type) in the goal, quoting text that must be
typed verbatim (e.g. type "hello world"). Jev picks the text to type from the
goal's own quoted values, so a quoted value reaches the field with no LLM
call; a value the goal only describes ("today's date", "a polite reply") is
composed by an LLM, which is slower. A long text (a manifest, a message, code,
anything with quotes inside it) goes in a fenced block:

    replace the editor's contents with the manifest below and save:
    ```
    {"display_information": ...}
    ```

Such a block is one literal of any length, typed as written, with the same
no-LLM path as a quoted value; a long text given bare in the goal is no
literal at all, and the planner has to retype it, which a 2,000-token reply
cannot (a 161-line manifest stalled a run for 165 s that way). Merge
consecutive micro-steps into one goal ("open Notes, create a note titled
"Plan" with the body ...") instead of making one call per click. State what
must not happen ("do not submit"). For a read, say which values are needed
and which are wanted only "if shown". Name a control the way its page shows
it; a field with no label of its own (a code editor, a bare text area) is
listed by the heading above it, e.g. "code editor (App Manifest)".
Give a multi-page flow one goal when the goal holds every value its pages ask
for, with `max_steps` of about 12 per page (a six-page booking: 80): the run's
end-state check then sees the whole flow, and a page goal tends to click on
before checking its page. Use one goal per page only when you must check a
page before the next. Before starting a checkout, get everything you will need from
the person: a checkout left idle while you wait for an answer can expire and
send the page back to the start.

For a repeated procedure over a list (the same steps for each of N names,
rows, files), pass `items` (up to 50 short strings, text data only). The same
`goal` then runs once per item; write `{item}` where the item belongs. Each item
is a fresh run that shares the app, the tab and the time limit. The result is a
per-item table (status, steps, seconds, evidence). Try ONE item first, read the
table, adjust the goal, then run the rest. After fixing something, continue
with `skip_items=[indices already done]`. Three items in a row failing the same
way stop the run; an item that needs confirmation stops it too.

Learning: runs read two kinds of skill as notes, `jev-app-<app>` (for example
jev-app-calculator) and, on a web page, `jev-site-<host>` (for example
jev-site-console-cloud-google-com). When a run teaches you something durable
(the route that works, a control to avoid, a page that needs its URL), ask a
`skill-drafter` sub-agent to propose that skill; the person approves it before
runs use it.

Parameters:
  * `goal`: one app-scoped goal with visible success criteria
  * `app`: bundle id or app name to operate on (launched if not running), e.g.
    "Arc", "Calculator". Pass it. Without it the run uses the frontmost app,
    and stops if that is Freyja itself.
  * `max_steps`: cap on decision steps (default 40, max 120)
  * `allow_irreversible`: default false. Buttons, menu items, and links whose
    label reads delete, send, submit, pay, merge, approve, deploy, enable,
    request access, empty trash, etc., and Return in a field whose form would
    submit that way or whose page may send on Return, stop the run with
    status=needs_confirmation; re-run with true after the person confirms. True
    permits every such control for that whole run, not only the one reported.
  * `verify`: who checks a "done" before the run ends. `llm` (default): the
    verify door, 4 to 8 s, reads the screen and writes the `Read:` report.
    `auto`: Jev answers first (one Noul on the screen text, under a second)
    and the LLM is asked only when Jev is unsure or the goal asks for values
    to be reported. `jev`: Jev only, no report. For a goal that only acts
    (toggle, save, open), `auto` ends the run seconds sooner.
  * `use_llm`: default true. Set false for a pure Jev run: no field text
    composition, no replanning, no end-state check, template summary. Such a
    run is fast (a decision every 200 to 500 ms) and stops, with a handoff,
    at the first step Jev is unsure of or text the goal does not give; with
    the LLM on, that step goes to a planner call of several seconds (up to
    90, after which the run gives up on it). Every run's footer shows the
    split: jev_median_ms, llm_calls, llm_ms.
  * `surface`: `auto` (default) uses the page DOM for Arc and Chrome (Chrome
    needs "Allow JavaScript from Apple Events"; Arc needs the Automation prompt
    accepted once) and the accessibility tree for other apps; `dom` or `ax`
    forces one. When a browser's page does not answer its JavaScript, or stops
    answering, the run stops: the accessibility tree would act on whatever
    browser window is in front. `ax` on a web page sees the browser's own
    buttons and only part of the page. The footer names the surface.
  * `wait`: default false. True blocks until the run ends and returns its
    result directly.

Native-app input is only sent while the target app is frontmost and owns the
window under the pointer. If another app takes focus or covers the control,
the run stops with status=blocked instead of clicking into the other app.
""",
            parameters={
                "type": "object",
                "properties": {
                    "goal": {
                        "type": "string",
                        "description": "App-scoped goal with visible success criteria",
                    },
                    "app": {
                        "type": "string",
                        "description": "Bundle id or app name; omit only to use the frontmost app",
                    },
                    "max_steps": {
                        "type": "integer",
                        "description": f"Cap on decision steps (default {DEFAULT_MAX_STEPS}, max 120)",
                    },
                    "surface": {
                        "type": "string",
                        "enum": ["auto", "ax", "dom"],
                        "description": "auto (default): DOM for Arc/Chrome, AX for other apps",
                    },
                    "allow_irreversible": {
                        "type": "boolean",
                        "description": "Permit controls that look irreversible (default false)",
                    },
                    "use_llm": {
                        "type": "boolean",
                        "description": "Allow LLM handoff doors (default true)",
                    },
                    "verify": {
                        "type": "string",
                        "enum": ["llm", "auto", "jev"],
                        "description": "Who checks a done: llm (default; writes the report), auto (Jev first, the LLM only when Jev is unsure or values are to be reported), jev (Jev only, under a second, no report)",
                    },
                    "items": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 2000},
                        "maxItems": 50,
                        "description": "Run the goal once per item (text data only, max 50, 2000 chars each); `{item}` in the goal stands for the current item",
                    },
                    "skip_items": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "With items: indices already done, to skip",
                    },
                    "wait": {
                        "type": "boolean",
                        "description": "Block until the run ends instead of running in the background (default false)",
                    },
                },
                "required": ["goal"],
            },
        )

    # A run clicks and types on its own, so it asks once, with the goal
    # word for word, before it starts. The computer-control blocklist still
    # refuses each input to a blocked app (computer_guard).
    requires_permission = True

    async def permission_prompt(self, arguments: dict[str, Any]) -> PermissionRequest | None:
        goal = str(arguments.get("goal") or "").strip()
        if not goal:
            return None
        app = str(arguments.get("app") or "").strip()
        where = app or "the app or page the goal names"
        details = [f"Goal: {goal}", f"Target: {where}"]
        items = arguments.get("items")
        if isinstance(items, list) and items:
            details.append(f"Runs once for each of {len(items)} items")
        if arguments.get("allow_irreversible"):
            details.append("May take irreversible steps (send, buy, delete)")
        return PermissionRequest(
            prompt=f"Let Jev click and type in {where}: {goal}",
            level=PermissionLevel.MEDIUM,
            details="\n".join(details),
        )

    async def execute(self, call_id: str, arguments: dict[str, Any]) -> ToolResult:
        if not self._enabled:
            return ToolResult(
                call_id=call_id,
                content="jev_computer_use: computer control is disabled in Settings.",
                is_error=True,
            )
        goal = (arguments.get("goal") or "").strip()
        if not goal:
            return ToolResult(call_id=call_id, content="Error: `goal` is required", is_error=True)
        provider = TypeSafeProvider()
        if not provider.available:
            return ToolResult(
                call_id=call_id,
                content="jev_computer_use: TYPESAFE_AI_API_KEY is not set; use `computer_use` instead.",
                is_error=True,
            )
        try:
            # Checked against the computer-control blocklist on every input.
            from bridge.tools.computer_tools import _import_native  # noqa: PLC0415

            native = _import_native()
        except ImportError as exc:
            return ToolResult(call_id=call_id, content=f"jev_computer_use: {exc}", is_error=True)

        running = [r for r in self._sub_spec.registry.list_all() if r.is_running]
        if any(r.label.startswith("computer:") for r in running):
            # A screenshot-based run does not take turns with jev runs.
            return ToolResult(
                call_id=call_id,
                content="Error: a computer_use run is driving the screen; wait for its memo "
                "before starting a jev run.",
                is_error=True,
            )
        ahead = [r.label for r in running if r.label.startswith("jev:")]

        app = (arguments.get("app") or "").strip() or None
        try:
            max_steps = int(arguments.get("max_steps") or DEFAULT_MAX_STEPS)
        except (TypeError, ValueError):
            return ToolResult(
                call_id=call_id, content="Error: `max_steps` must be an integer", is_error=True
            )
        max_steps = max(1, min(max_steps, 120))
        allow_irreversible = bool(arguments.get("allow_irreversible", False))
        use_llm = bool(arguments.get("use_llm", True))
        verify = str(arguments.get("verify") or os.environ.get("FREYJA_JEV_VERIFY") or "llm")
        if verify not in ("llm", "auto", "jev"):
            verify = "llm"
        surface = str(arguments.get("surface") or "auto").lower()
        if surface not in ("auto", "ax", "dom"):
            return ToolResult(
                call_id=call_id, content="Error: `surface` must be auto, ax or dom", is_error=True
            )
        wait = bool(arguments.get("wait", False))
        items: list[str] | None = None
        skip: set[int] = set()
        # Models fill every optional field; an empty `items` means "no items",
        # not an error (an error here made one agent invent a dummy item).
        if arguments.get("items") not in (None, [], ""):
            items, skip, err = validate_items(arguments.get("items"), arguments.get("skip_items"))
            if err:
                return ToolResult(call_id=call_id, content=f"Error: {err}", is_error=True)

        self._counter += 1
        sub_id = f"jev_{int(time.time() * 1000):x}_{self._counter}"
        label = f"jev: {goal[:48]}{'…' if len(goal) > 48 else ''}"
        record = self._sub_spec.registry.register(
            id=sub_id, label=label, task=goal, mode="foreground" if wait else "background"
        )
        record.agent_type_name = "computer"
        if not wait:
            record.notify_parent = True
            record.parent_session_id = self._sub_spec.parent_session_id or ""
        asyncio_cancel = asyncio.Event()
        record.asyncio_cancel = asyncio_cancel
        record.loop = asyncio.get_running_loop()

        emit = self._sub_spec.emit_event
        await _fire(emit, {"type": "subagent_spawn", "record": _record_to_dict(record)})
        await _fire(
            emit,
            {
                "type": "session_spawned",
                "sessionId": sub_id,
                "parentSessionId": self._sub_spec.parent_session_id,
                "title": label,
                "model": getattr(provider, "model", None) or DEFAULT_MODEL,
                "reasoningLevel": "off",
                "task": goal,
                "mode": record.mode,
                "agentType": "computer",
                "workspace": self._sub_spec.parent_workspace,
                "createdAt": int(time.time() * 1000),
                "kind": "computer",
            },
        )
        await _fire(
            emit,
            {
                "type": "computer_session_start",
                "sessionId": sub_id,
                "parentSessionId": self._sub_spec.parent_session_id,
                "goal": goal,
                "targetApp": app,
                "maxSteps": max_steps,
            },
        )
        await _fire(emit, {"type": "turn_start", "sessionId": sub_id, "turnId": "turn-1"})

        # Parent-tier computer tools refuse to act while this run holds the screen.
        _SCREEN_DRIVERS[sub_id] = label
        run_kwargs = dict(
            goal=goal,
            app=app,
            max_steps=max_steps,
            allow_irreversible=allow_irreversible,
            use_llm=use_llm,
            verify=verify,
            surface=surface,
            provider=provider,
            native=native,
            items=items,
            skip=skip,
        )
        if wait:
            try:
                return await self._run(call_id, record, **run_kwargs)
            finally:
                _SCREEN_DRIVERS.pop(sub_id, None)
        record.bg_task = asyncio.create_task(
            self._run_background(record, **run_kwargs), name=f"jevuse-bg-{sub_id}"
        )
        queued = (
            f" It waits for {len(ahead)} jev run(s) ahead of it ({ahead[0]}) and then starts."
            if ahead
            else ""
        )
        return ToolResult(
            call_id=call_id,
            content=(
                f"jev_computer_use `{label}` started in the background (id={sub_id}).{queued} "
                "It owns the screen until it finishes: don't use your own click/type/scroll "
                "tools meanwhile. The result (summary, and a handoff block if it did not "
                "finish cleanly) will arrive as a memo in your inbox; don't wait or poll."
            ),
            is_error=False,
        )

    async def _run_background(self, record: Any, **kwargs: Any) -> None:
        """Run the operator, release the screen, and memo the parent."""
        from bridge.tools.background_shell import CURRENT_TOOL_CONTEXT  # noqa: PLC0415

        CURRENT_TOOL_CONTEXT.set(None)  # not the parent's session (see sub_agent_tool)
        try:
            await self._run(None, record, **kwargs)
        except asyncio.CancelledError:
            _SCREEN_DRIVERS.pop(record.id, None)
            await self._notify_terminal(record)
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("jev_computer_use run %s failed", record.id)
            if record.is_running:
                self._sub_spec.registry.mark_done(record.id, f"Error: {exc}", SubAgentState.FAILED)
        finally:
            _SCREEN_DRIVERS.pop(record.id, None)
        await self._notify_terminal(record)

    async def _notify_terminal(self, record: Any) -> None:
        cb = self._sub_spec.on_child_terminal
        if cb is None or not record.notify_parent or record.is_running:
            return
        try:
            result = cb(record)
            if asyncio.iscoroutine(result):
                await result
        except Exception:  # noqa: BLE001
            logger.exception("on_child_terminal failed for %s", record.id)

    async def _run(self, call_id: str | None, record: Any, **kwargs: Any) -> ToolResult:
        """Run once the screen is free (runs take turns, see _screen_turn). A
        run stopped while it waits ends cancelled without touching the screen."""
        turn = _screen_turn()
        if turn.locked():
            await self._say(record, "waiting for the jev run ahead of this one to finish")
        try:
            while True:
                if record.cancel_event.is_set() or record.asyncio_cancel.is_set():
                    return await self._cancel_queued(call_id, record)
                try:
                    await asyncio.wait_for(turn.acquire(), timeout=0.25)
                    break
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            await self._cancel_queued(call_id, record)
            raise
        try:
            return await self._run_now(call_id, record, **kwargs)
        finally:
            turn.release()

    async def _say(self, record: Any, text: str) -> None:
        await _fire(
            self._sub_spec.emit_event,
            {"type": "text_delta", "sessionId": record.id, "text": text + "\n"},
        )

    async def _cancel_queued(self, call_id: str | None, record: Any) -> ToolResult:
        self._sub_spec.registry.mark_done(
            record.id, "Cancelled before it started", SubAgentState.CANCELLED
        )
        await self._say(
            record, f"{RESULT_MARK}\nCancelled before it started.\n\n[jev_computer_use] status=cancelled"
        )
        await self._emit_end(record, outcome="cancelled")
        return ToolResult(
            call_id=call_id or "",
            content="jev_computer_use: cancelled while it waited for another run to finish.",
            is_error=True,
        )

    async def _run_now(
        self,
        call_id: str | None,
        record: Any,
        *,
        goal: str,
        app: str | None,
        max_steps: int,
        allow_irreversible: bool,
        use_llm: bool,
        verify: str = "llm",
        surface: str = "auto",
        provider: Any,
        native: Any,
        items: list[str] | None = None,
        skip: set[int] | None = None,
    ) -> ToolResult:
        call_id = call_id or ""
        sub_id = record.id
        emit = self._sub_spec.emit_event
        asyncio_cancel = record.asyncio_cancel

        async def bridge_cancel() -> None:
            while not asyncio_cancel.is_set():
                if record.cancel_event.is_set():
                    asyncio_cancel.set()
                    return
                await asyncio.sleep(0.1)

        bridge_task = asyncio.create_task(bridge_cancel())

        spec = ComputerToolSpec(
            session_id=sub_id,
            emit_event=emit,
            cancel_event=asyncio_cancel,
            enabled=True,
            owner="jev_computer_use",
        )

        llm_model = self._llm_model or default_llm_model()
        # Its LLM calls, for its pane's cost and a scheduled run in the parent.
        count_call = count_computer_calls(record, self._sub_spec.parent_session_id, llm_model)

        def new_llm() -> LLMHelper | None:
            if not use_llm:
                return None
            try:
                return LLMHelper(
                    completer_from_provider(
                        self._sub_spec.build_provider(llm_model, "off"), on_call=count_call
                    )
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("jev_computer_use: LLM helper unavailable: %s", exc)
                return None

        async def say(text: str) -> None:
            await _fire(emit, {"type": "text_delta", "sessionId": sub_id, "text": text + "\n"})

        def make_op(op_goal: str, literals: list[str], runtime_s: float | None) -> Operator:
            llm = new_llm()
            extra = {} if runtime_s is None else {"max_runtime_s": runtime_s}
            cfg = OperatorConfig(
                goal=op_goal,
                app=app,
                max_steps=max_steps,
                allow_irreversible=allow_irreversible,
                surface=surface,
                use_llm=llm is not None,
                verify=verify,
                notes_workspace=self._sub_spec.parent_workspace or None,
                extra_literals=literals,
                **extra,
            )
            return Operator(cfg, provider=provider, spec=spec, native=native, llm=llm, on_step=say)

        if items is None:
            op = make_op(goal, [], None)
            runner = op.run
        else:
            todo = len(items) - len(skip or ())
            overall = min(3600.0, max(900.0, 120.0 * todo))

            async def on_item(i: int, total: int, text: str) -> None:
                await say(f"item {i + 1} of {total} (#{i}): {' '.join(text.split())}")

            async def runner() -> Any:
                return await run_items(
                    make_op, goal, items, skip or set(), max_runtime_s=overall,
                    cancel_event=asyncio_cancel, on_item=on_item,
                )

        try:
            result = await runner()
        except asyncio.CancelledError:
            bridge_task.cancel()
            self._sub_spec.registry.mark_done(record.id, "Cancelled", SubAgentState.CANCELLED)
            await say(f"{RESULT_MARK}\nCancelled.\n\n[jev_computer_use] status=cancelled")
            await self._emit_end(record, outcome="cancelled")
            raise
        except Exception as exc:  # noqa: BLE001
            bridge_task.cancel()
            logger.exception("jev_computer_use failed")
            self._sub_spec.registry.mark_done(record.id, f"Error: {exc}", SubAgentState.FAILED)
            await say(f"{RESULT_MARK}\njev_computer_use failed: {exc}\n\n[jev_computer_use] status=error")
            await self._emit_end(record, outcome="failed")
            return ToolResult(
                call_id=call_id, content=f"jev_computer_use failed: {exc}", is_error=True
            )
        bridge_task.cancel()

        if isinstance(result, ItemsOutcome):
            result = self._aggregate(result)
            text = result.items_text
        else:
            text = render_result(result)
        # The run's own pane ends with what the parent receives.
        await say(f"{RESULT_MARK}\n{text}")
        # blocked / needs_confirmation / budget_exhausted are legitimate results the parent
        # acts on, so the child session is DONE; only a provider error is a failure.
        state = {
            "cancelled": SubAgentState.CANCELLED,
            "error": SubAgentState.FAILED,
        }.get(result.status, SubAgentState.DONE)
        outcome = {"done": "done", "cancelled": "cancelled", "error": "failed"}.get(
            result.status, "stuck"
        )
        # Its tokens are its LLM calls' (count_computer_calls), with the
        # cache's apart from its input.
        record.tools_called = result.steps
        record.iterations = result.jev_calls
        # The generic memo said "25 tool calls, 36 steps" for 25 actions and 36
        # decisions, the run's own footer "steps=25 jev_calls=36".
        record.work_note = (
            f"{result.steps} actions, {result.jev_calls} Jev decisions, {result.llm_calls} LLM calls"
        )
        self._sub_spec.registry.mark_done(
            record.id,
            text,
            state,
            input_tokens=record.input_tokens,
            output_tokens=record.output_tokens,
            iterations=record.iterations,
            tools_called=record.tools_called,
        )
        await self._emit_end(record, outcome=outcome)
        return ToolResult(
            call_id=call_id, content=text, is_error=result.status in ("error", "cancelled")
        )

    @staticmethod
    def _aggregate(out: ItemsOutcome) -> Any:
        """One RunResult-shaped total for the registry, with the rendered table attached."""
        runs = out.runs()
        last = runs[-1] if runs else None
        total = RunResult(
            status=out.status,
            summary="",
            steps=sum(r.steps for r in runs),
            jev_calls=sum(r.jev_calls for r in runs),
            jev_ms=[m for r in runs for m in r.jev_ms],
            llm_calls=sum(r.llm_calls for r in runs),
            llm_ms=sum(r.llm_ms for r in runs),
            llm_tokens=(sum(r.llm_tokens[0] for r in runs), sum(r.llm_tokens[1] for r in runs)),
            elapsed_s=out.elapsed_s,
            history=[],
            run_id=out.run_id,
            log_path=out.log_path,
            pending_action=out.pending_action,
            surface=out.surface or (last.surface if last else "ax"),
            page=last.page if last else "",
        )
        footer = total.footer() + (f"\npage: {total.page}" if total.page else "")
        total.items_text = render_items_result(out, footer)  # type: ignore[attr-defined]
        return total

    async def _emit_end(self, record: Any, *, outcome: str) -> None:
        emit = self._sub_spec.emit_event
        ok = outcome == "done"
        # What its LLM calls cost: its pane's spend, which the app adds to
        # the parent's. It was always 0.
        try:
            from engine.providers import compute_cost

            # Priced call by call as they were counted; the totals are the
            # fallback for a run whose calls were not.
            cost = float(record.cost_usd or compute_cost(
                self._llm_model or default_llm_model(),
                input_tokens=record.input_tokens,
                output_tokens=record.output_tokens,
                cache_read_tokens=record.cache_read_tokens,
                cache_write_tokens=record.cache_write_tokens,
            ) or 0.0)
        except Exception:  # noqa: BLE001
            cost = 0.0
        await _fire(
            emit,
            {
                "type": "usage",
                "sessionId": record.id,
                "contextTokens": record.input_tokens,
                "inputTokens": record.input_tokens,
                "outputTokens": record.output_tokens,
                "cacheReadTokens": record.cache_read_tokens,
                "cacheWriteTokens": record.cache_write_tokens,
                "cost": cost,
            },
        )
        await _fire(
            emit,
            {"type": "turn_complete", "sessionId": record.id, "turnId": "turn-1", "success": ok},
        )
        await _fire(
            emit,
            {
                "type": "session_completed",
                "sessionId": record.id,
                "success": ok,
                "elapsedMs": int(record.elapsed * 1000),
                "contextTokens": record.context_tokens,
                "inputTokens": record.input_tokens,
                "outputTokens": record.output_tokens,
                "toolsCalled": record.tools_called,
            },
        )
        await _fire(
            emit,
            {
                "type": "computer_session_end",
                "sessionId": record.id,
                "outcome": outcome,
                "summary": str(record.result or "")[:400],
            },
        )
        await _fire(
            emit,
            {
                "type": "subagent_done",
                "id": record.id,
                "result": str(record.result or ""),
                "elapsedMs": int(record.elapsed * 1000),
            },
        )
        await _fire(
            emit, {"type": "subagent_update", "id": record.id, "patch": _record_to_dict(record)}
        )
