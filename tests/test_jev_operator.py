"""Unit tests for the Jev operator: observation, decision gating, and the
loop against a fake accessibility tree and a scripted decision provider."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from bridge.decisions.types import Answers, Choice, ChoiceAnswer, NoulAnswer
from bridge.tools.computer_tools import ComputerToolSpec
from bridge.tools.jev_operator import act as act_module
from bridge.tools.jev_operator.decide import Thresholds, build_questions, interpret
from bridge.tools.jev_operator.handoff import LLMHelper, parse_json
from bridge.tools.jev_operator.loop import (
    Operator,
    OperatorConfig,
    is_irreversible,
    launch_candidates_from_goal,
)
from bridge.tools.jev_operator.observe import (
    build_observation,
    diff_observations,
    literals_from_goal,
    meaningful_change,
)

# ─── fixtures ────────────────────────────────────────────────────────

ROLE_DESCRIPTIONS = {
    "AXApplication": "application",
    "AXButton": "button",
    "AXGroup": "group",
    "AXMenu": "menu",
    "AXMenuBar": "menu bar",
    "AXMenuBarItem": "menu bar item",
    "AXMenuItem": "menu item",
    "AXRow": "row",
    "AXScrollArea": "scroll area",
    "AXStaticText": "text",
    "AXTextArea": "text entry area",
    "AXTextField": "text field",
    "AXWindow": "standard window",
}


_real_sleep = asyncio.sleep
_real_perf_counter = time.perf_counter
_real_monotonic = time.monotonic


class FastClock:
    """Stands in for the `time` module inside the operator's modules. `asyncio.sleep` advances it instead of waiting, so the loop's settle, toggle and planner waits end at once while every deadline still sees the time it expects to have passed. Everything else (`time.time` for log rows) is the real module's."""

    def __init__(self) -> None:
        self.offset = 0.0

    def perf_counter(self) -> float:
        return _real_perf_counter() + self.offset

    def monotonic(self) -> float:
        return _real_monotonic() + self.offset

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)

    async def sleep(self, delay: float, result: Any = None) -> Any:
        self.offset += max(0.0, float(delay))
        await _real_sleep(0)
        return result


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    """Nobody at the keyboard, and no real waiting. Every test here drives the operator through fakes, so its settle and retry waits would only cost time; the other jev test modules import this fixture."""
    monkeypatch.setattr(act_module, "seconds_since_input", lambda: 999.0)
    monkeypatch.setattr(act_module, "ACTIVATION_SETTLE_S", 0.0)
    clock = FastClock()
    monkeypatch.setattr(asyncio, "sleep", clock.sleep)
    monkeypatch.setattr("bridge.tools.jev_operator.loop.time", clock)
    monkeypatch.setattr("bridge.tools.jev_operator.dom_surface.time", clock)

    async def highlight(spec, ms=act_module.ACTION_HIGHLIGHT_MS):
        # The pre-action highlight pause waits on the cancel event with a real
        # timeout, which asyncio.sleep does not cover: same answer, virtual wait.
        if spec.cancel_event.is_set():
            return False
        await clock.sleep(ms / 1000.0)
        return True

    monkeypatch.setattr(act_module, "_await_highlight_or_cancel", highlight)
    return clock


CLOSED = (0, 1117, 0, 0)  # where AppKit reports the items of a menu that is not showing


def node(role: str, title: str | None = None, *, value: Any = None, bounds=(0, 0, 40, 30), children=None, **kw):
    """Shaped like freyja_native.read_ax_tree: `label` is AXDescription, and every
    element carries its AXRoleDescription in `description`."""
    d: dict[str, Any] = {
        "role": role,
        "bounds": list(bounds),
        "children": children or [],
        "description": ROLE_DESCRIPTIONS.get(role, role.removeprefix("AX").lower()),
    }
    if title is not None:
        d["title"] = title
    if value is not None:
        d["value"] = value
    d.update(kw)
    return d


def calculator_tree(display: str = "0") -> dict[str, Any]:
    buttons = []
    labels = ["All Clear", "Negate", "Percent", "Divide", "7", "8", "9", "Multiply", "4", "5", "6", "Subtract", "1", "2", "3", "Add", "0", "Decimal Point", "Equals"]
    for i, lab in enumerate(labels):
        buttons.append(node("AXButton", None, label=lab, bounds=(10 + (i % 4) * 50, 100 + (i // 4) * 40, 40, 30)))
    menubar = node("AXMenuBar", children=[
        node("AXMenuBarItem", "Apple", bounds=(0, 0, 30, 20)),
        node("AXMenuBarItem", "File", bounds=(40, 0, 30, 20), children=[node("AXMenu", children=[node("AXMenuItem", "Close", bounds=CLOSED)])]),
        node("AXMenuBarItem", "View", bounds=(80, 0, 30, 20), children=[node("AXMenu", children=[])]),
    ])
    win = node("AXWindow", "Calculator", subrole="AXStandardWindow", focused=True, bounds=(0, 40, 220, 300), children=[
        node("AXGroup", children=[node("AXStaticText", None, value=display, bounds=(10, 50, 200, 40))]),
        node("AXGroup", children=buttons),
        node("AXButton", None, description="close button", subrole="AXCloseButton", bounds=(5, 42, 12, 12)),
    ])
    return node("AXApplication", "Calculator", bounds=(0, 0, 0, 0), children=[menubar, win])


def test_direction_marks_are_stripped_from_screen_text_and_values():
    obs = build_observation(calculator_tree("\u200e123\u200e×\u200e45"), app_name="Calculator", bundle="b", pid=1)
    assert obs.screen_text == "123×45"


def test_toggles_read_as_on_and_off_in_rows_and_diffs():
    def tree(bold):
        win = node("AXWindow", "Untitled", focused=True, bounds=(0, 40, 500, 400), children=[
            node("AXCheckBox", None, label="bold", value=bold, bounds=(10, 50, 20, 20)),
        ])
        return node("AXApplication", "TextEdit", children=[win])

    before = build_observation(tree(0), app_name="TextEdit", bundle="b", pid=1)
    after = build_observation(tree(1), app_name="TextEdit", bundle="b", pid=1)
    assert "AXCheckBox 'bold' (off)" in before.table()
    changed, summary = diff_observations(before, after)
    assert changed and "'bold' now on" in summary


def test_llm_doors_see_whole_documents_but_jev_rows_stay_short():
    doc = "\n".join(f"line {i}: " + "x" * 40 for i in range(20))
    win = node("AXWindow", "Notes", focused=True, bounds=(0, 40, 500, 400), children=[
        node("AXTextArea", None, value=doc, bounds=(10, 60, 480, 300)),
    ])
    obs = build_observation(node("AXApplication", "TextEdit", children=[win]), app_name="TextEdit", bundle="b", pid=1)
    assert "line 19" not in obs.table()
    assert "line 19" in obs.door_table()
    assert "\\nline 1:" in obs.door_table(), "line breaks survive for the doors"


def test_scrolling_targets_the_scroll_view_that_hides_the_named_row():
    names = ["General", "Appearance", "Wallpaper", "Keyboard", "Trackpad", "Printers & Scanners"]
    rows = [node("AXRow", n, bounds=(0, 60 + 60 * i, 200, 28)) for i, n in enumerate(names)]
    sidebar = node("AXScrollArea", None, bounds=(0, 50, 200, 250), children=[node("AXOutline", None, bounds=(0, 50, 200, 400), children=rows)])
    content = node("AXScrollArea", None, bounds=(210, 50, 400, 250), children=[
        node("AXButton", "Add Printer", bounds=(300, 400, 80, 20)),
    ])
    win = node("AXWindow", "Settings", focused=True, bounds=(0, 40, 620, 300), children=[sidebar, content])
    obs = build_observation(node("AXApplication", "System Settings", children=[win]), app_name="System Settings", bundle="b", pid=1)
    assert [e.label for e in obs.elements if e.offscreen] == ["Trackpad", "Printers & Scanners", "Add Printer"]
    assert obs.scroll_point("open the Printers & Scanners section") == (100, 175)
    assert obs.scroll_point("click Add Printer") == (410, 175)
    assert obs.scroll_point("scroll down") == (100, 175), "otherwise the view hiding the most rows"


def test_scrolling_goes_sideways_to_a_column_scrolled_out_of_view():
    # A Finder column browser opened scrolled to its first columns: the folder's
    # own column lies to the right of the visible area, so its scroll view's
    # visible rect is empty and its center is off the window.
    def column(x, names):
        rows = [node("AXRow", n, bounds=(x + 10, 110 + 24 * i, 200, 22)) for i, n in enumerate(names)]
        return node("AXScrollArea", None, bounds=(x, 100, 240, 300), children=[node("AXList", None, bounds=(x, 100, 240, 300), children=rows)])

    browser = node("AXScrollArea", None, bounds=(100, 100, 500, 300), children=[
        column(100, ["Macintosh HD"]), column(340, ["private"]), column(1060, ["roadmap.md", "budget.csv"]),
    ])
    win = node("AXWindow", "jev-finder-1", focused=True, bounds=(0, 40, 620, 400), children=[browser])
    obs = build_observation(node("AXApplication", "Finder", children=[win]), app_name="Finder", bundle="b", pid=1)
    assert [e.label for e in obs.elements if e.offscreen] == ["roadmap.md", "budget.csv"]
    plan = obs.scroll_plan("rename roadmap.md to roadmap-final.md", down=True)
    assert plan.way == "right" and plan.area == (100, 100, 500, 300), "pages the browser, not the hidden column"
    assert 100 <= plan.point[0] <= 600 and 100 <= plan.point[1] <= 400, "the point is inside the visible browser"
    assert obs.scroll_plan("look around", down=True).way == "right", "nothing is hidden above or below"
    roadmap = next(e for e in obs.elements if e.label == "roadmap.md")
    assert obs.scroll_toward(roadmap) == plan, "a reveal goes by the target's own position"


def test_scrolling_keeps_the_asked_direction_when_rows_are_hidden_that_way():
    rows = [node("AXRow", f"Row {i}", bounds=(0, 60 + 40 * i, 200, 30)) for i in range(12)]
    area = node("AXScrollArea", None, bounds=(0, 50, 200, 200), children=[node("AXOutline", None, bounds=(0, 50, 200, 500), children=rows)])
    win = node("AXWindow", "List", focused=True, bounds=(0, 40, 300, 300), children=[area])
    obs = build_observation(node("AXApplication", "App", children=[win]), app_name="App", bundle="b", pid=1)
    plan = obs.scroll_plan("", down=True)
    assert (plan.point, plan.way, plan.area) == ((100, 150), "down", (0, 50, 200, 200))
    assert obs.scroll_plan("open Row 11", down=False).way == "down", "a named row decides"


def test_selected_choices_show_and_a_new_selection_counts_as_progress():
    def tree(chosen):
        win = node("AXWindow", "Appearance", focused=True, bounds=(0, 40, 500, 400), children=[
            node("AXButton", None, label=name, bounds=(10 + 70 * i, 50, 60, 60), **({"selected": True} if name == chosen else {}))
            for i, name in enumerate(["Auto", "Light", "Dark"])
        ])
        return node("AXApplication", "System Settings", children=[win])

    before = build_observation(tree("Auto"), app_name="System Settings", bundle="b", pid=1)
    after = build_observation(tree("Dark"), app_name="System Settings", bundle="b", pid=1)
    rows = before.table().split("\n")
    assert rows[:3] == ["[1] AXButton 'Auto' (selected)", "[2] AXButton 'Light'", "[3] AXButton 'Dark'"]
    changed, summary = diff_observations(before, after)
    assert changed and "'Dark' now selected" in summary and "'Auto' now not selected" in summary
    assert meaningful_change(before, after)


def test_sliders_and_progress_are_listed_for_reading_only():
    win = node("AXWindow", "Sound", focused=True, bounds=(0, 40, 500, 400), children=[
        node("AXSlider", None, label="Output volume", value=0.35, bounds=(10, 60, 200, 20)),
        node("AXProgressIndicator", None, value=72, bounds=(10, 100, 200, 10)),
        node("AXButton", "Mute", bounds=(220, 60, 40, 20)),
    ])
    obs = build_observation(node("AXApplication", "System Settings", children=[win]), app_name="System Settings", bundle="b", pid=1)
    rows = obs.table().split("\n")
    assert rows[:2] == ["[1] AXSlider 'Output volume' value='0.35'", "[2] AXProgressIndicator 'progressindicator' value='72'"]
    assert [e.label for e in obs.click_targets] == ["Mute"], "a click would move the slider"


def test_a_full_table_keeps_the_focused_windows_rows_out_of_view_before_other_windows():
    def win(title, focused, n, y0):
        rows = [node("AXRow", f"{title} {i}", bounds=(0, y0 + 30 * i, 200, 28)) for i in range(n)]
        area = node("AXScrollArea", None, bounds=(0, y0, 200, 90), children=[node("AXOutline", None, bounds=(0, y0, 200, 30 * n), children=rows)])
        return node("AXWindow", title, focused=focused, bounds=(0, y0 - 10, 300, 120), children=[area])

    menubar = node("AXMenuBar", children=[node("AXMenuBarItem", "File", bounds=(40, 0, 30, 20))])
    app = node("AXApplication", "Finder", children=[win("goal", True, 8, 100), win("other", False, 8, 400), menubar])
    obs = build_observation(app, app_name="Finder", bundle="b", pid=1, max_rows=10)
    assert [e.label for e in obs.elements] == [
        "goal 0", "goal 1", "goal 2", "File", "goal 3", "goal 4", "goal 5", "goal 6", "goal 7", "other 0",
    ]
    assert obs.truncated


def test_unnamed_state_controls_take_their_row_name_not_their_value():
    def group(app, expanded, children):
        cell = node("AXCell", None, bounds=(10, 60, 400, 30), children=[
            node("AXHeading", None, value=app, bounds=(40, 64, 100, 20)),
            node("AXDisclosureTriangle", None, value=1 if expanded else 0, bounds=(380, 66, 14, 14)),
        ])
        return [node("AXRow", None, bounds=(10, 60, 400, 30), children=[cell]), *children]

    def switch_row(app, on, y):
        return node("AXRow", None, bounds=(10, y, 400, 30), children=[node("AXCell", None, bounds=(10, y, 400, 30), children=[
            node("AXStaticText", None, value=app, bounds=(60, y + 4, 100, 20)),
            node("AXCheckBox", None, value=1 if on else 0, bounds=(360, y + 6, 30, 18)),
        ])])

    rows = group("Freyja.app", True, [switch_row("TextEdit", False, 100), switch_row("Preview", False, 140)])
    win = node("AXWindow", "Automation", focused=True, bounds=(0, 40, 500, 400), children=[
        node("AXOutline", None, bounds=(10, 60, 400, 300), children=rows),
    ])
    table = build_observation(node("AXApplication", "System Settings", children=[win]), app_name="S", bundle="b", pid=1).table()
    assert "AXDisclosureTriangle 'Freyja.app' (expanded)" in table, table
    assert "AXCheckBox 'TextEdit' (off)" in table and "AXCheckBox 'Preview' (off)" in table, table
    assert "'0'" not in table and "'1'" not in table


def form_tree() -> dict[str, Any]:
    win = node("AXWindow", "Sign in", focused=True, bounds=(0, 40, 400, 300), children=[
        node("AXTextField", "Username", value="", bounds=(20, 80, 200, 24)),
        node("AXTextField", None, subrole="AXSecureTextField", label="Password", description="secure text field", value="", bounds=(20, 120, 200, 24)),
        node("AXTextArea", "Notes", value="draft", bounds=(20, 160, 300, 80)),
        node("AXButton", "Delete account", bounds=(20, 260, 120, 30)),
        node("AXButton", "Continue", bounds=(160, 260, 120, 30)),
        node("AXButton", "Disabled thing", enabled=False, bounds=(300, 260, 60, 30)),
    ])
    return node("AXApplication", "FormApp", children=[win])


def test_observation_table_and_text():
    obs = build_observation(calculator_tree("42"), app_name="Calculator", bundle="com.apple.calculator", pid=1)
    rows = obs.table().split("\n")
    assert any("AXButton 'Equals'" in r for r in rows)
    assert any("AXMenuBarItem 'File'" in r for r in rows), "menu bar items are clickable rows"
    assert not any("'Close'" in r and "AXMenuItem" in r for r in rows), "closed menus are not expanded"
    assert obs.screen_text == "42"
    assert obs.focused_window == "Calculator"
    assert obs.windows == ["Calculator"]
    assert all(e.kind == "click" for e in obs.elements)
    assert obs.by_index(1) is not None and obs.by_index(1).index == 1
    assert not obs.menu_open and obs.dialog is None


def test_open_menu_items_become_rows():
    t = calculator_tree()
    # simulate the File menu being open: its AXMenu now has children (already does in fixture)
    # and mark it via a top-level AXMenu child as macOS does for open menus
    t["children"].append(node("AXMenu", children=[node("AXMenuItem", "Basic", bounds=(80, 20, 100, 20)), node("AXMenuItem", "Scientific", bounds=(80, 40, 100, 20))]))
    obs = build_observation(t, app_name="Calculator", bundle="b", pid=1)
    assert obs.menu_open
    assert any(e.role == "AXMenuItem" and e.label == "Scientific" for e in obs.elements)


def test_form_observation_marks_secure_and_disabled():
    obs = build_observation(form_tree(), app_name="FormApp", bundle="b", pid=2)
    labels = {e.label: e for e in obs.elements}
    assert labels["Username"].kind == "type"
    assert labels["Password"].kind == "type" and labels["Password"].subrole == "AXSecureTextField"
    assert "(secure)" in labels["Password"].row()
    assert labels["Notes"].value == "draft"
    assert not labels["Disabled thing"].enabled and "(disabled)" in labels["Disabled thing"].row()
    assert labels["Disabled thing"] not in obs.click_targets
    assert [e.label for e in obs.type_targets] == ["Username", "Notes"], "secure fields are context, never targets"
    assert obs.element_at(30, 90).label == "Username" and obs.element_at(999, 999) is None


def test_diff_reports_value_change_and_window_switch():
    a = build_observation(calculator_tree("0"), app_name="c", bundle="b", pid=1)
    b = build_observation(calculator_tree("12"), app_name="c", bundle="b", pid=1)
    changed, summary = diff_observations(a, b)
    assert changed and "new text: 12" in summary
    same, summary2 = diff_observations(a, build_observation(calculator_tree("0"), app_name="c", bundle="b", pid=1))
    assert not same and summary2 == "no visible change"
    f = build_observation(form_tree(), app_name="c", bundle="b", pid=1)
    changed, summary = diff_observations(a, f)
    assert changed and "window 'Calculator' -> 'Sign in'" in summary


def test_literals_and_launch_candidates():
    assert literals_from_goal('type "hello world" then enter 42 into the amount field') == ["hello world", "42"]
    assert literals_from_goal("open the downloads folder") == []
    apps = ["Calculator", "Finder", "System Settings", "TextEdit"]
    assert launch_candidates_from_goal("open calculator and compute 12 x 7", apps) == ["Calculator"]
    assert launch_candidates_from_goal("in System Settings, open Wallpaper", apps) == ["System Settings"]
    assert launch_candidates_from_goal("recalculators are not apps", apps) == []


def test_a_quoted_address_is_text_to_type_not_the_page_to_open():
    """'Business website "https://acme.example"' made a run open acme.example
    instead of filling the form it was on."""
    from bridge.tools.jev_operator.loop import urls_from_goal

    goal = ('Open https://console.example.com/form?p=1 and fill Business website "https://acme.example" '
            'and Contact email "ops@acme.example".')
    assert urls_from_goal(goal) == ["https://console.example.com/form?p=1"]
    assert urls_from_goal('Fill Business website "https://acme.example" on this form.') == []
    assert urls_from_goal('Open "https://docs.example.com/a" and report the limit.') == ["https://docs.example.com/a"]
    assert urls_from_goal("Go to \u201chttps://docs.example.com/b\u201d and read it.") == ["https://docs.example.com/b"]


# ─── decision interpretation ─────────────────────────────────────────


def answers(**kw: Any) -> Answers:
    out: dict[str, Any] = {}
    for k, v in kw.items():
        if isinstance(v, tuple):
            choice, conf = v
            out[k] = ChoiceAnswer(choice=choice, probabilities={choice: conf}, confidence=conf)
        else:
            out[k] = NoulAnswer(p=float(v))
    return Answers(answers=out, model="fake", provider="fake", latency_ms=5)


def test_interpret_gates_low_confidence_and_none():
    obs = build_observation(calculator_tree(), app_name="c", bundle="b", pid=1)
    eq = next(e for e in obs.elements if e.label == "Equals")
    th = Thresholds()
    d = interpret(answers(operation=("click", 0.9), click_target=(str(eq.index), 0.95), key_target=("none", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "click" and d.target is eq and not d.reasons
    d = interpret(answers(operation=("click", 0.9), click_target=(str(eq.index), 0.3), key_target=("none", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "need_help" and d.target is None
    d = interpret(answers(operation=("click", 0.9), click_target=("none", 0.9), key_target=("none", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "need_help"
    d = interpret(answers(operation=("click", 0.9), click_target=("999", 0.9), key_target=("none", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "need_help", "ids outside the table are refused"
    d = interpret(answers(operation=("done", 0.4), click_target=("none", 0.9), key_target=("none", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "need_help"


def test_interpret_type_paths():
    obs = build_observation(form_tree(), app_name="c", bundle="b", pid=1)
    user = next(e for e in obs.elements if e.label == "Username")
    pw = next(e for e in obs.elements if e.label == "Password")
    th = Thresholds()
    base = dict(operation=("type", 0.9), click_target=("none", 0.9), key_target=("none", 0.9), unexpected_dialog=0.02)
    d = interpret(answers(**base, type_target=(str(user.index), 0.9), text_source=("lit0", 0.9)), obs, literals=["soham"], launch_candidates=[], thresholds=th)
    assert d.operation == "type" and d.text_literal == "soham" and not d.text_needs_llm
    d = interpret(answers(**base, type_target=(str(user.index), 0.9), text_source=("needs_llm", 0.9)), obs, literals=["soham"], launch_candidates=[], thresholds=th)
    assert d.operation == "type" and d.text_literal is None and d.text_needs_llm
    d = interpret(answers(**base, type_target=(str(pw.index), 0.95), text_source=("needs_llm", 0.9)), obs, literals=[], launch_candidates=[], thresholds=th)
    assert d.operation == "blocked" and "secure" in d.reasons[0]


def test_no_click_targets_omits_click_question_and_routes_to_need_help():
    empty = build_observation(node("AXApplication", "X", children=[node("AXWindow", "W", focused=True, bounds=(0, 0, 100, 100))]), app_name="x", bundle="b", pid=1)
    qs = build_questions(empty, goal="g", subgoal=None, literals=[], launch_candidates=[])
    assert "click_target" not in qs and "click" not in qs["operation"].options
    d = interpret(answers(operation=("click", 0.9), key_target=("none", 0.9), unexpected_dialog=0.1), empty, literals=[], launch_candidates=[], thresholds=Thresholds())
    assert d.operation == "need_help"


def test_malformed_option_ids_do_not_raise():
    obs = build_observation(form_tree(), app_name="c", bundle="b", pid=1)
    user = next(e for e in obs.elements if e.label == "Username")
    base = dict(operation=("type", 0.9), click_target=("none", 0.9), key_target=("none", 0.9), unexpected_dialog=0.02)
    d = interpret(answers(**base, type_target=(str(user.index), 0.9), text_source=("litx", 0.9)), obs, literals=["a"], launch_candidates=[], thresholds=Thresholds())
    assert d.operation == "type" and d.text_needs_llm
    d = interpret(answers(operation=("launch_app", 0.9), click_target=("none", 0.9), key_target=("none", 0.9), launch_target=("appx", 0.9), unexpected_dialog=0.02), obs, literals=[], launch_candidates=["Safari"], thresholds=Thresholds())
    assert d.operation == "need_help"


def test_build_questions_shape():
    obs = build_observation(form_tree(), app_name="c", bundle="b", pid=1)
    qs = build_questions(obs, goal="sign in as bob", subgoal="click Continue", literals=["bob"], launch_candidates=["Safari"])
    assert set(qs) == {"operation", "click_target", "type_target", "text_source", "key_target", "launch_target", "unexpected_dialog", "subgoal_complete"}
    op = qs["operation"]
    assert isinstance(op, Choice) and "launch_app" in op.options and "type" in op.options
    assert "none" in qs["click_target"].options and "needs_llm" in qs["text_source"].options
    assert "Goal: sign in as bob" in op.instructions and "Current sub-goal" in op.instructions
    # every option set has a null option and fewer than 256 entries
    for q in qs.values():
        if isinstance(q, Choice):
            assert len(q.options) <= 255


def test_parse_json_variants():
    assert parse_json('```json\n{"text": "hi"}\n```') == {"text": "hi"}
    assert parse_json('Sure. {"a": 1, "b": {"c": [1,2]}} trailing') == {"a": 1, "b": {"c": [1, 2]}}
    assert parse_json("no json here") is None


# ─── loop with fakes ─────────────────────────────────────────────────


@dataclass
class FakeBounds:
    x: float
    y: float
    w: float
    h: float


@dataclass
class FakeWindow:
    id: int
    pid: int
    bundle: str
    title: str
    bounds: FakeBounds
    is_frontmost: bool = True
    layer: int = 0


@dataclass
class FakeDisplay:
    id: int = 1
    width: int = 1000
    height: int = 800
    scale: float = 1.0
    is_primary: bool = True


class FakePermissions:
    @staticmethod
    def screen_recording() -> bool:
        return False


class FakeCalculator:
    """A calculator whose AX tree changes when its buttons are clicked."""

    def __init__(self) -> None:
        self.display = "0"
        self.pending: tuple[str, float] | None = None
        self.clicks: list[str] = []
        self.keys: list[str] = []
        self.focused: list[str] = []
        self.Permissions = FakePermissions

    def list_windows(self, *, include_helpers: bool = False):
        return [FakeWindow(1, 100, "com.apple.calculator", "Calculator", FakeBounds(0, 40, 220, 300))]

    def list_displays(self):
        return [FakeDisplay()]

    def read_ax_tree(self, pid: int, max_depth: int = 8) -> str:
        return json.dumps(calculator_tree(self.display))

    def focus_app(self, bundle: str) -> None:
        self.focused.append(bundle)

    def click(self, x, y, *, button="left", double=False, modifiers=None) -> None:
        tree = json.loads(self.read_ax_tree(0))
        label = None

        def walk(n):
            nonlocal label
            b = n.get("bounds")
            if n.get("role") == "AXButton" and b and b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3]:
                label = n.get("label") or n.get("title")
            for c in n.get("children") or []:
                walk(c)

        walk(tree)
        self.clicks.append(label or f"({x},{y})")
        if label is None:
            return
        if label.isdigit():
            self.display = label if self.display == "0" or self.pending and self.pending[1] == float(self.display) else self.display + label
        elif label == "Multiply":
            self.pending = ("*", float(self.display))
        elif label == "Equals" and self.pending:
            self.display = str(int(self.pending[1] * float(self.display)))
            self.pending = None
        elif label == "All Clear":
            self.display = "0"
            self.pending = None

    def type_text(self, text: str) -> None:
        pass

    def press_key(self, key: str, modifiers=None) -> None:
        self.keys.append("+".join([*(modifiers or []), key]))

    def scroll(self, dx, dy, x=None, y=None) -> None:
        pass


class ScriptedProvider:
    """Answers each step from a script of (operation, target_label) pairs."""

    def __init__(self, script: list[tuple[str, str | None]], nouls: dict[str, float] | None = None) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []
        self.name = "scripted"
        self.nouls = dict(nouls or {})

    async def decide(self, state, questions, *, model=None) -> Answers:
        self.calls.append({"state": state, "questions": questions})
        op, label = self.script.pop(0) if self.script else ("done", None)
        out: dict[str, Any] = {}
        for name, q in questions.items():
            if isinstance(q, Choice):
                pick = "none"
                if name == "operation":
                    pick = op
                elif name == "click_target" and label and op in ("click", "double_click"):
                    pick = next((k for k, v in q.options.items() if v.split(" (out of view")[0].endswith(" " + label)), "none")
                elif name == "key_target" and op == "key" and label:
                    pick = label
                elif name == "type_target" and op == "type" and label:
                    pick = next((k for k, v in q.options.items() if v.endswith(" " + label)), "none")
                elif name == "text_source" and op == "type":
                    pick = "needs_llm"
                probs = {k: (0.92 if k == pick else 0.08 / max(1, len(q.options) - 1)) for k in q.options}
                out[name] = ChoiceAnswer(choice=pick, probabilities=probs, confidence=0.92)
            else:
                out[name] = NoulAnswer(p=self.nouls.get(name, 0.05))
        return Answers(answers=out, model="fake", provider="scripted", latency_ms=3)

    def decide_sync(self, *a, **k):  # pragma: no cover
        raise NotImplementedError


def make_operator(native, provider, goal="compute 12 × 7 and show the result", llm=None, frontmost=100, app="com.apple.calculator", **cfg):
    spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
    config = OperatorConfig(goal=goal, app=app, max_steps=cfg.pop("max_steps", 12), use_llm=llm is not None, settle_ms=0, launch_if_missing=False, **cfg)
    events: list[str] = []
    op = Operator(config, provider=provider, spec=spec, native=native, llm=llm, on_step=events.append, apps=["Calculator"])
    op.actuator.frontmost = frontmost if callable(frontmost) else (lambda: frontmost)
    op._screen_locked = lambda: False
    return op, events


def test_loop_calculator_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    provider = ScriptedProvider([("click", "1"), ("click", "2"), ("click", "Multiply"), ("click", "7"), ("click", "Equals"), ("done", None)])
    op, events = make_operator(native, provider)
    res = asyncio.run(op.run())
    assert res.status == "done", res.summary
    assert native.display == "84"
    assert native.clicks == ["1", "2", "Multiply", "7", "Equals"]
    assert res.steps == 5 and res.jev_calls == 6 and res.llm_calls == 0
    diffs = [h["diff"] for h in res.history]
    assert "new text: 1" in diffs[0] and "new text: 12" in diffs[1]
    assert res.history[2]["changed"] is False, "multiply does not change the display"
    assert "84" in res.summary
    # Jev saw the goal in instructions and the history in state
    first = provider.calls[0]
    assert "Goal: compute 12 × 7" in first["questions"]["operation"].instructions
    assert provider.calls[-1]["state"]["recent_actions"][-1]["action"].startswith("click")
    log_lines = [json.loads(l) for l in (tmp_path / f"{res.run_id}.jsonl").read_text().splitlines()]
    assert [r["event"] for r in log_lines][:2] == ["start", "decision"] and log_lines[-1]["event"] == "finish"
    assert {r["event"] for r in log_lines} >= {"decision", "outcome", "finish"}
    assert all(r["surface"] == "ax" for r in log_lines) and res.surface == "ax" and "surface=ax" in res.footer()


def test_loop_stops_for_irreversible_control(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FormNative()
    op, _ = make_operator(native, ScriptedProvider([("click", "Delete account")]), goal="delete the account")
    res = asyncio.run(op.run())
    assert res.status == "needs_confirmation" and "Delete account" in (res.pending_action or "")
    assert native.clicks == []
    op2, _ = make_operator(native, ScriptedProvider([("click", "Delete account"), ("done", None)]), goal="delete the account", allow_irreversible=True)
    res2 = asyncio.run(op2.run())
    assert res2.status == "done" and native.clicks == ["Delete account"]


def test_loop_stuck_goes_through_replan_door(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Inert(FakeCalculator):
        def click(self, x, y, **kw):
            self.clicks.append("noop")

    seen: list[str] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        seen.append(system_prompt[:40])
        return json.dumps({"status": "give_up", "subgoal": None, "direct_action": None, "note": "the buttons do nothing"})

    llm = LLMHelper(fake_complete, max_calls=3)
    op, events = make_operator(Inert(), ScriptedProvider([("click", "1")] * 8), llm=llm)
    res = asyncio.run(op.run())
    assert res.status == "blocked" and "buttons do nothing" in res.summary
    # The planner, then one end-state check before the run stops: what a
    # stopped run read comes back with its reason.
    assert len(seen) == 2 and seen[0].startswith("You are the planner") and seen[1].startswith("You judge")
    assert sum(1 for h in res.history if h.get("changed") is False) == 3, "stuck rule fires after three unchanged actions"


def test_loop_need_help_replan_sets_subgoal_and_continues(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content if isinstance(messages[0].content, str) else messages[0].content[-1].text)
        if "why_help_was_requested" in payload:
            return json.dumps({"status": "continue", "subgoal": "click the 7 button", "direct_action": None, "note": ""})
        return json.dumps({"satisfied": True, "summary": "Typed 7; display shows 7.", "subgoal": None})

    llm = LLMHelper(fake_complete, max_calls=4)
    op, events = make_operator(native, ScriptedProvider([("need_help", None), ("click", "7"), ("done", None)]), goal="show 7", llm=llm)
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary == "Typed 7; display shows 7."
    assert native.clicks == ["7"] and res.llm_calls == 2
    assert any("sub-goal: click the 7 button" in e for e in events)
    # the sub-goal reached Jev via instructions and the subgoal_complete Noul was asked
    call = op.provider.calls[1]
    assert "Current sub-goal (from the planner): click the 7 button" in call["questions"]["operation"].instructions
    assert "subgoal_complete" in call["questions"]


def test_a_subgoal_with_then_ask_goes_back_to_the_planner(tmp_path, monkeypatch):
    """Jev 1.16 went on alone after "go to page 9" and submitted a contract
    checklist from page 9, while the planner's notes said pages 9 to 12 still
    needed reading. A sub-goal marked then_ask ends in the planner, not in Jev.
    Jev is shown what ran since the sub-goal was set: the click before it made
    "Click Load more reviews" look done to Jev before any click."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    doors: list[str] = []
    since: list = []

    class Provider(ScriptedProvider):
        async def decide(self, state, questions, *, model=None):
            if "current_subgoal" in state:
                since.append(state["actions_since_subgoal"])
            self.nouls["subgoal_complete"] = 0.9 if "7" in native.clicks else 0.05
            return await super().decide(state, questions, model=model)

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content if isinstance(messages[0].content, str) else messages[0].content[-1].text)
        if "why_help_was_requested" in payload:
            doors.append(payload["why_help_was_requested"])
            if len(doors) == 1:
                return json.dumps({"status": "continue", "subgoal": "click the 7 button", "then_ask": True, "note": ""})
            return json.dumps({"status": "done", "note": "7 is shown"})
        doors.append("verify")
        return json.dumps({"satisfied": True, "summary": "The display shows 7.", "subgoal": None})

    provider = Provider([("need_help", None), ("click", "7"), ("click", "1")])
    op, _ = make_operator(native, provider, goal="show 7", llm=LLMHelper(fake_complete, max_calls=6))
    res = asyncio.run(op.run())
    assert res.status == "done" and native.clicks == ["7"]  # Jev's own "click 1" never ran
    assert doors[1] == "the sub-goal is done, and you asked to decide the next step" and doors[2] == "verify"
    assert since[0] == "none yet" and "'7'" in since[1][0]


def test_an_irreversible_click_jev_makes_alone_is_checked_first(tmp_path, monkeypatch):
    """Alone on a refund request, Jev picked the reason "Damaged on arrival" at
    0.65 and submitted a final decision the policy gives "Photo needed"; alone
    on a claim, it approved a duplicate receipt at 0.94 without opening the
    History. The planner now checks the screen before such a commit, on a
    budget of its own, and a commit its sub-goal names is not checked again."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class SubmitNative(FakeCalculator):
        def read_ax_tree(self, pid, max_depth=8):
            t = calculator_tree()
            submit = node("AXButton", None, label="Submit", bounds=(10, 300, 80, 30))
            t["children"][1]["children"].append(submit)
            return json.dumps(t)

    native = SubmitNative()
    doors: list[str] = []

    class Provider(ScriptedProvider):
        async def decide(self, state, questions, *, model=None):
            unsure = self.script and self.script[0] == ("click", "7")
            out = await super().decide(state, questions, model=model)
            if unsure:
                pick = out.answers["click_target"]
                out.answers["click_target"] = ChoiceAnswer(
                    choice=pick.choice, probabilities=pick.probabilities, confidence=0.6
                )
            return out

    async def door(messages, system_prompt, max_tokens):
        payload = json.loads(message_text(messages[-1]))
        if "why_help_was_requested" in payload:
            doors.append(payload["why_help_was_requested"])
            return json.dumps({"status": "continue", "subgoal": "click Submit", "note": "7 is ok"})
        doors.append("verify")
        return json.dumps({"satisfied": True, "summary": "Submitted 7.", "subgoal": None})

    llm = LLMHelper(door, max_calls=2)
    script = [("click", "7"), ("click", "Submit"), ("click", "Submit"), ("done", None)]
    op, _ = make_operator(
        native, Provider(script), goal="submit 7", llm=llm, allow_irreversible=True
    )
    res = asyncio.run(op.run())
    assert native.clicks == ["7", "Submit"] and res.status == "done"
    assert "cannot be undone" in doors[0] and "'7' (p=0.60)" in doors[0] and doors[1:] == ["verify"]
    assert llm.max_calls == 3  # the check did not take one of the run's two calls


class FakeList(FakeCalculator):
    """A list in a scroll view: scrolling moves rows into view, clicking a row selects it."""

    def __init__(self) -> None:
        super().__init__()
        self.offset = 0
        self.scrolls: list[tuple[int, int]] = []
        self.chosen: str | None = None

    def list_windows(self, *, include_helpers: bool = False):
        return [FakeWindow(1, 100, "com.apple.calculator", "List", FakeBounds(0, 40, 300, 300))]

    def rows(self):
        return [(f"Row {i}", (0, 60 + 40 * i - self.offset, 200, 30)) for i in range(12)]

    def read_ax_tree(self, pid: int, max_depth: int = 8) -> str:
        rows = [node("AXRow", n, bounds=b, **({"selected": True} if n == self.chosen else {})) for n, b in self.rows()]
        area = node("AXScrollArea", None, bounds=(0, 50, 200, 200), children=[
            node("AXOutline", None, bounds=(0, 50 - self.offset, 200, 500), children=rows),
        ])
        win = node("AXWindow", "List", focused=True, bounds=(0, 40, 300, 300), children=[area])
        return json.dumps(node("AXApplication", "App", children=[win]))

    def scroll(self, dx, dy, *, x=None, y=None) -> None:
        self.scrolls.append((dx, dy))
        self.offset = max(0, min(300, self.offset + 20 * dy))

    def click(self, x, y, *, button="left", double=False, modifiers=None) -> None:
        hit = next((n for n, b in self.rows() if b[0] <= x <= b[0] + b[2] and b[1] <= y <= b[1] + b[3] and 50 <= y <= 250), None)
        self.clicks.append(hit or f"({x},{y})")
        self.chosen = hit or self.chosen


def test_choosing_a_row_out_of_view_scrolls_to_it_then_clicks(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeList()
    op, _ = make_operator(native, ScriptedProvider([("click", "Row 9")] * 3 + [("done", None)]), goal="select Row 9")
    res = asyncio.run(op.run())
    assert native.scrolls == [(0, 6), (0, 6)], "two scrolls down toward the row"
    assert native.clicks == ["Row 9"] and native.chosen == "Row 9"
    assert res.history[0]["action"] == "scroll down toward [10] 'Row 9'"
    assert "now in view" in res.history[1]["diff"] and "'Row 9' now selected" in res.history[2]["diff"]
    assert res.status == "done"


def test_reveal_pages_the_scroll_area_through_accessibility_when_offered(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class PagedList(FakeList):
        def __init__(self) -> None:
            super().__init__()
            self.performed: list[tuple[str, tuple]] = []

        def ax_perform(self, pid, x, y, role, bounds, action) -> bool:
            self.performed.append((action, tuple(bounds)))
            self.offset = min(300, self.offset + 200)
            return True

    native = PagedList()
    op, _ = make_operator(native, ScriptedProvider([("click", "Row 9")] * 2 + [("done", None)]), goal="select Row 9")
    res = asyncio.run(op.run())
    assert native.performed == [("AXScrollDownByPage", (0.0, 50.0, 200.0, 200.0))]
    assert native.scrolls == [], "no wheel events"
    assert native.clicks == ["Row 9"] and res.status == "done"


def test_icon_and_name_groups_are_items_named_by_their_text():
    def item(name, y, editing=False):
        field = node("AXTextField", None, value=name, bounds=(334, y + 3, 120, 18), **({"focused": True} if editing else {}))
        return node("AXGroup", None, bounds=(310, y, 200, 24), children=[node("AXImage", None, bounds=(312, y + 3, 18, 18)), field])

    def tree(editing):
        col = node("AXScrollArea", None, bounds=(300, 100, 240, 300), children=[
            node("AXList", None, bounds=(300, 100, 240, 300), children=[item("roadmap.md", 110, editing), item("budget.csv", 134)]),
        ])
        win = node("AXWindow", "jev-finder-1", focused=True, bounds=(0, 40, 620, 400), children=[col])
        return node("AXApplication", "Finder", children=[win])

    obs = build_observation(tree(False), app_name="Finder", bundle="b", pid=1)
    assert obs.table().split("\n") == ["[1] AXGroup 'roadmap.md'", "[2] AXGroup 'budget.csv'"]
    renaming = build_observation(tree(True), app_name="Finder", bundle="b", pid=1)
    assert "[2] AXTextField 'text field' value='roadmap.md' (focused)" in renaming.table().split("\n")


def test_planner_that_gives_up_without_a_screenshot_gets_one_look(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    looked: list[bool] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        content = messages[0].content
        payload = json.loads(content if isinstance(content, str) else content[-1].text)
        if "why_help_was_requested" not in payload:
            return json.dumps({"satisfied": True, "summary": "display shows 7", "subgoal": None})
        looked.append(not isinstance(content, str))
        if isinstance(content, str):
            return json.dumps({"status": "give_up", "subgoal": None, "direct_action": None, "note": "the table does not say which is selected"})
        return json.dumps({"status": "continue", "subgoal": "click the 7 button", "direct_action": None, "note": ""})

    async def window_shot(target):
        return SimpleNamespace(data=b"png", width=220, height=300, mime_type="image/png"), (0.0, 40.0, 220.0, 300.0)

    llm = LLMHelper(fake_complete, max_calls=5)
    op, _ = make_operator(native, ScriptedProvider([("need_help", None), ("click", "7"), ("done", None)]), goal="show 7", llm=llm)
    op._window_shot = window_shot
    res = asyncio.run(op.run())
    assert looked == [False, True]
    assert res.status == "done" and native.clicks == ["7"]


def test_planner_done_is_held_to_the_end_state_check(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    verdicts = iter([
        {"satisfied": False, "summary": "the display is empty", "subgoal": "click the 7 button"},
        {"satisfied": True, "summary": "display shows 7", "subgoal": None},
    ])

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content if isinstance(messages[0].content, str) else messages[0].content[-1].text)
        if "why_help_was_requested" in payload:
            return json.dumps({"status": "done", "subgoal": None, "direct_action": None, "note": "looks done"})
        return json.dumps(next(verdicts))

    llm = LLMHelper(fake_complete, max_calls=6)
    op, events = make_operator(native, ScriptedProvider([("need_help", None), ("click", "7"), ("done", None)]), goal="show 7", llm=llm)
    res = asyncio.run(op.run())
    assert native.clicks == ["7"], "a planner 'done' the check rejects must not end the run"
    assert res.status == "done" and res.summary == "display shows 7"
    assert any("end-state check disagrees" in e for e in events)


def test_stalled_run_checks_the_end_state_before_reporting_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content if isinstance(messages[0].content, str) else messages[0].content[-1].text)
        if "why_help_was_requested" in payload:
            return json.dumps({"status": "continue", "subgoal": "click the 7 button", "direct_action": None, "note": ""})
        return json.dumps({"satisfied": True, "summary": "display shows 7", "subgoal": None})

    llm = LLMHelper(fake_complete, max_calls=8)
    op, _ = make_operator(native, ScriptedProvider([("click", "7")] + [("need_help", None)] * 4), goal="show 7", llm=llm)
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary == "display shows 7", (res.status, res.summary)


def test_closing_a_window_the_goal_does_not_name_goes_through_the_end_state_check(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class TwoDocs(FakeCalculator):
        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.TextEdit", "notes.txt", FakeBounds(0, 40, 500, 400)),
                    FakeWindow(2, 100, "com.apple.TextEdit", "Untitled", FakeBounds(30, 70, 500, 400))]

        def read_ax_tree(self, pid, max_depth=8):
            wins = [node("AXWindow", title, focused=(i == 0), bounds=b, children=[
                node("AXButton", None, label=label, subrole="AXCloseButton", bounds=(b[0] + 8, b[1] + 4, 14, 14)),
            ]) for i, (title, b, label) in enumerate([("notes.txt", (0, 40, 500, 400), "close button"),
                                                       ("Untitled", (30, 70, 500, 400), "close")])]
            return json.dumps(node("AXApplication", "TextEdit", children=wins))

    async def fake_complete(messages, system_prompt, max_tokens):
        return json.dumps({"satisfied": True, "summary": "the Untitled window is closed", "subgoal": None})

    native = TwoDocs()
    op, _ = make_operator(native, ScriptedProvider([("click", "close button")]), goal="Close the Untitled window",
                          app="com.apple.TextEdit", llm=LLMHelper(fake_complete, max_calls=4))
    res = asyncio.run(op.run())
    assert native.clicks == [], "must not close notes.txt"
    assert res.status == "done" and "Untitled" in res.summary

    async def wrong_verdict(messages, system_prompt, max_tokens):
        return json.dumps({"satisfied": False, "summary": "a window is open", "subgoal": "click the close button"})

    native = TwoDocs()
    op, _ = make_operator(native, ScriptedProvider([("click", "close button")] * 5), goal="Close the Untitled window",
                          app="com.apple.TextEdit", llm=LLMHelper(wrong_verdict, max_calls=4))
    res = asyncio.run(op.run())
    assert native.clicks == [], "a wrong end-state verdict must not unlock closing notes.txt"
    assert res.status == "blocked" and "names a different window" in res.summary


def test_a_switch_whose_value_updates_late_is_not_clicked_twice(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class LateSwitch(FakeCalculator):
        def __init__(self):
            super().__init__()
            self.reads_since_click: int | None = None

        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.systempreferences", "Automation", FakeBounds(0, 40, 500, 400))]

        def read_ax_tree(self, pid, max_depth=8):
            on = self.reads_since_click is not None and self.reads_since_click >= 3
            if self.reads_since_click is not None:
                self.reads_since_click += 1
            row = node("AXRow", None, bounds=(10, 60, 400, 30), children=[node("AXCell", None, bounds=(10, 60, 400, 30), children=[
                node("AXStaticText", None, value="TextEdit.app", bounds=(60, 64, 100, 20)),
                node("AXCheckBox", None, label="TextEdit switch", value=1 if on else 0, bounds=(360, 66, 30, 18)),
            ])])
            win = node("AXWindow", "Automation", focused=True, bounds=(0, 40, 500, 400), children=[row])
            return json.dumps(node("AXApplication", "System Settings", children=[win]))

        def click(self, x, y, *, button="left", double=False, modifiers=None):
            self.clicks.append((x, y))
            self.reads_since_click = 0

    native = LateSwitch()
    provider = ScriptedProvider([("click", "TextEdit switch"), ("done", None)])
    op, _ = make_operator(native, provider, goal="turn on the TextEdit switch", app="com.apple.systempreferences")
    res = asyncio.run(op.run())
    assert len(native.clicks) == 1
    assert "'TextEdit switch' now on" in res.history[0]["diff"], "the loop waits for the late value"


def test_budget_exhaustion_observes_last_action(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")]), goal="press 7", max_steps=1)
    res = asyncio.run(op.run())
    assert res.status == "budget_exhausted" and native.clicks == ["7"]
    assert len(res.history) == 1 and res.history[0]["changed"] is True and "new text: 7" in res.history[0]["diff"]
    assert "7" in res.final_screen_text


def test_a_run_out_of_calls_while_progressing_reports_the_budget(tmp_path, monkeypatch):
    """Out of LLM calls while each replan still led somewhere is the budget, not a
    dead end: the caller can continue from that page. A run that stops moving is
    still blocked. A whole booking ended "blocked" on page 2 with every call spent."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    async def planner(messages, system_prompt, max_tokens):
        if "planner" in system_prompt:
            return json.dumps(
                {"status": "continue", "subgoal": "press 8", "direct_action": None, "note": ""}
            )
        return json.dumps({"satisfied": False, "summary": "not yet", "subgoal": None})

    script = ScriptedProvider([("click", "7"), ("need_help", None)])
    llm = LLMHelper(planner, max_calls=1)
    op, _ = make_operator(FakeCalculator(), script, goal="press 7 then 8", llm=llm)
    res = asyncio.run(op.run())
    assert res.status == "budget_exhausted" and "used its 1 LLM calls" in res.summary
    assert res.llm_calls == 1, "the last call went to the end-state check"

    script = ScriptedProvider([("need_help", None)] * 4)
    llm = LLMHelper(planner, max_calls=8)
    op2, _ = make_operator(FakeCalculator(), script, goal="press 7 then 8", llm=llm)
    res2 = asyncio.run(op2.run())
    assert res2.status == "blocked", "three replans without progress is stuck, whatever the budget"


def test_the_text_door_names_the_goals_other_values_once(tmp_path, monkeypatch):
    """Goals give values without quotes ("first name Ada"), so each field took a
    door call. The first call names the others too; only single words of the goal
    are kept as typing options ("Orlando (MCO)" matched no airport suggestion)."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    values = ["Lovelace", "Alan", "Grace", "ada@example.com", "Orlando (MCO)", 7]

    async def door(messages, system_prompt, max_tokens):
        return json.dumps({"text": "Ada", "values": values})

    provider = ScriptedProvider([("done", None)])
    goal = (
        "to Orlando (MCO); first name Ada, last name Lovelace; "
        "passenger 2 first name Alan; email ada@example.com"
    )
    op, _ = make_operator(FormNative(), provider, goal=goal, llm=LLMHelper(door, max_calls=4))
    d = SimpleNamespace(target=SimpleNamespace(label="First Name", role="AXTextField", value=""))
    assert asyncio.run(op._field_text(d, SimpleNamespace(screen_text=""))) == "Ada"
    assert op._goal_values == ["Ada", "Lovelace", "Alan", "ada@example.com"]
    asyncio.run(op.run())
    opts = list(provider.calls[0]["questions"]["text_source"].options.values())
    assert "type exactly: Lovelace" in opts and "type exactly: ada@example.com" in opts
    assert not any("Grace" in o or "Orlando" in o for o in opts)


def test_the_doors_see_the_screens_the_run_read_before(tmp_path, monkeypatch):
    """Jev opened a sign-in code's email and left it in one step; the text door saw
    only the code field, and the planner, shown only the current screen too, asked
    six times to "stop on the email so the code can be read" (mail/otp_signin)."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    seen: list[dict] = []

    async def door(messages, system_prompt, max_tokens):
        seen.append(json.loads(messages[-1].content))
        return json.dumps({"text": "587734", "values": []})

    op, _ = make_operator(FormNative(), ScriptedProvider([("done", None)]), goal="sign in with the emailed code",
                          llm=LLMHelper(door, max_calls=4))
    op._remember_text("Your Ledgerly sign-in code\nUse 587734 within 2 minutes.", page="Wrenpost inbox")
    here = SimpleNamespace(screen_text="6-digit code", full_text="6-digit code", focused_window="Ledgerly")
    d = SimpleNamespace(target=SimpleNamespace(label="6-digit code", role="AXTextField", value=""))
    assert asyncio.run(op._field_text(d, here)) == "587734"
    assert "Use 587734 within 2 minutes." in seen[-1]["earlier_screens_text"]
    assert "read on Wrenpost inbox" in seen[-1]["earlier_screens_text"]


def test_the_check_is_told_which_rows_of_a_drawn_list_no_screen_held(tmp_path, monkeypatch):
    """A count of 1- and 2-star reviews read the screens each "Load more" left in
    view, said 12 and was taken as done; the 13th sat in rows the virtual list
    never drew while the run looked (ops/count_reviews). The check now hears of
    those rows, and a part the run once had in view stops counting as unread."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    seen: list[dict] = []

    async def door(messages, system_prompt, max_tokens):
        seen.append(json.loads(messages[-1].content))
        return json.dumps({"satisfied": False, "summary": "", "report": "", "subgoal": "scroll up"})

    op, _ = make_operator(
        FormNative(), ScriptedProvider([("done", None)]), goal="count the reviews",
        llm=LLMHelper(door, max_calls=4),
    )

    def screen(drawn, view):
        return SimpleNamespace(
            screen_text="", full_text="", focused_window="Reviews", windows=["Reviews"],
            elements=[], door_table=lambda: "",
            drawn_lists=[{"key": "p #list", "h": 2000, "row": 100, "drawn": drawn, "view": view}],
        )

    op._note_drawn_lists(screen([(0, 600)], (0, 500)))
    last = screen([(1000, 1500), (1900, 2000)], (1050, 1350))
    op._note_drawn_lists(last)
    (line,) = op._unread_lists(last)
    assert "2 part(s)" in line and "about 8 rows" in line and "600-1000, 1500-1900" in line
    assert "nearest is above the view" in line
    op._t_start = time.perf_counter()
    asyncio.run(op._verify(last))
    assert seen[-1]["unread_list_parts"] == [line]

    op._note_drawn_lists(screen([(500, 1100)], (600, 1000)))
    op._note_drawn_lists(screen([(1400, 2000)], (1500, 1900)))
    assert op._unread_lists(last) == []


def test_door_usage_counts_the_cached_input():
    """The door's prompt goes to the prompt cache, and providers count cached input
    apart from input_tokens: every door call logged 4 input tokens."""
    from bridge.tools.jev_operator.handoff import completer_from_provider

    usage = SimpleNamespace(
        input_tokens=4, output_tokens=64, cache_read_tokens=1000, cache_write_tokens=6000
    )
    reply = SimpleNamespace(content='{"text": "DEN"}', usage=usage, stop_reason="end_turn")
    llm = LLMHelper(completer_from_provider(SimpleNamespace(complete=lambda *a, **k: reply)))
    field = {"field_label": "From", "field_role": "AXTextField", "field_value": ""}
    asyncio.run(llm.field_text(goal="from Denver (DEN)", screen_text="", history=[], **field))
    assert (llm.stats.input_tokens, llm.stats.output_tokens) == (7004, 64)
    assert (llm.stats.cache_read_tokens, llm.stats.cache_write_tokens) == (1000, 6000)
    assert llm.stats.log[-1]["input_tokens"] == 7004


def test_a_door_call_does_not_write_its_one_off_message_to_the_prompt_cache():
    """A door call is one message no later call continues: the provider wrote
    each to the prompt cache at 1.25x input (2.4M tokens in one run of the 75
    eval tasks) and none was read. The system prompt stays cached, and a
    session's requests still cache their tail."""
    from bridge.tools.jev_operator.handoff import completer_from_provider
    from engine.anthropic_provider import AnthropicConfig, AnthropicProvider
    from engine.types import Message

    provider = AnthropicProvider(config=AnthropicConfig(model="claude-opus-5-5"))
    sent: list[dict] = []
    usage = SimpleNamespace(
        input_tokens=90, output_tokens=8, cache_read_tokens=2185, cache_write_tokens=0
    )
    create = SimpleNamespace(create=lambda **kw: sent.append(kw))
    provider._client = SimpleNamespace(messages=create)
    provider._parse_response = lambda r: SimpleNamespace(
        content='{"text": "DEN"}', usage=usage, stop_reason="end_turn"
    )
    llm = LLMHelper(completer_from_provider(provider))
    field = {"field_label": "From", "field_role": "AXTextField", "field_value": ""}
    asyncio.run(llm.field_text(goal="from Denver (DEN)", screen_text="", history=[], **field))

    def marks(request):
        lists = [m["content"] for m in request["messages"] if isinstance(m["content"], list)]
        return [b for c in lists for b in c if isinstance(b, dict) and b.get("cache_control")]

    (door,) = sent
    assert door["system"][0]["cache_control"] and marks(door) == []
    assert llm.stats.log[-1]["cache_read_tokens"] == 2185
    hi = [Message(role="user", content="hi")]
    session = provider._build_request(messages=hi, system_prompt="s")
    assert len(marks(session)) == 1


def test_commit_key_in_dialog_with_irreversible_button_is_gated(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class DialogNative(FakeCalculator):
        def read_ax_tree(self, pid, max_depth=8):
            t = calculator_tree()
            t["children"].append(node("AXWindow", "alert", subrole="AXDialog", bounds=(50, 100, 300, 120), children=[
                node("AXStaticText", None, value="Delete this file?", bounds=(60, 110, 200, 20)),
                node("AXButton", "Delete", bounds=(60, 180, 80, 24)), node("AXButton", "Cancel", bounds=(160, 180, 80, 24))]))
            return json.dumps(t)

        def press_key(self, key, modifiers=None):
            self.clicks.append(f"key {key}")

    native = DialogNative()
    op, _ = make_operator(native, ScriptedProvider([("key", "return")]), goal="confirm")
    res = asyncio.run(op.run())
    assert res.status == "needs_confirmation" and "Delete" in (res.pending_action or "") and native.clicks == []
    op2, _ = make_operator(native, ScriptedProvider([("key", "escape"), ("done", None)]), goal="dismiss")
    res2 = asyncio.run(op2.run())
    assert res2.status == "done" and native.clicks == ["key escape"], "non-committing keys are not gated"


class FormNative(FakeCalculator):
    def list_windows(self, *, include_helpers=False):
        return [FakeWindow(1, 100, "com.apple.calculator", "Sign in", FakeBounds(0, 40, 400, 300))]

    def read_ax_tree(self, pid, max_depth=8):
        return json.dumps(form_tree())


def message_text(m) -> str:
    if isinstance(m.content, str):
        return m.content
    return next(b.text for b in m.content if getattr(b, "text", None))


def window_frame(width: int, height: int):
    async def frame(reason):
        return SimpleNamespace(data=b"jpeg", width=width, height=height, mime_type="image/jpeg")

    return frame


def test_direct_action_requires_screenshot_and_respects_gates(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    # 'Delete account' is at native (20..140, 260..290); the window starts at y=40,
    # so in a 1:1 window capture its center is (80, 235).
    async def planner(messages, system_prompt, max_tokens):
        if "planner" in system_prompt:
            return json.dumps({"status": "continue", "subgoal": "x", "direct_action": {"kind": "click", "x": 80, "y": 235}, "note": ""})
        return json.dumps({"satisfied": True, "summary": "ok", "subgoal": None})

    native = FormNative()
    op, _ = make_operator(native, ScriptedProvider([("need_help", None), ("done", None)]), goal="g", llm=LLMHelper(planner, max_calls=4))
    res = asyncio.run(op.run())
    assert native.clicks == [], "direct_action without a screenshot is ignored"
    assert res.status == "done"

    native2 = FormNative()
    op2, _ = make_operator(native2, ScriptedProvider([("need_help", None), ("need_help", None), ("done", None)]), goal="g", llm=LLMHelper(planner, max_calls=6))
    op2.actuator.frame = window_frame(400, 300)
    res2 = asyncio.run(op2.run())
    assert native2.clicks == [], "hit-tested irreversible control is refused"
    assert any("refused" in h["action"] for h in res2.history)


def test_direct_action_maps_window_capture_pixels(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    sizes = []

    # A 2x (retina) capture of the 400x300 window at (0, 40): 'Continue' at native
    # (160..280, 260..290) has its center at image pixel (440, 470).
    async def planner(messages, system_prompt, max_tokens):
        if "planner" in system_prompt:
            payload = json.loads(message_text(messages[0]))
            sizes.append(payload.get("screenshot_size"))
            return json.dumps({"status": "continue", "subgoal": "x", "direct_action": {"kind": "click", "x": 440, "y": 470}, "note": ""})
        return json.dumps({"satisfied": True, "summary": "ok", "subgoal": None})

    native = FormNative()
    op, _ = make_operator(native, ScriptedProvider([("need_help", None), ("need_help", None), ("done", None)]), goal="g", llm=LLMHelper(planner, max_calls=6))
    op.actuator.frame = window_frame(800, 600)
    asyncio.run(op.run())
    assert native.clicks == ["Continue"]
    assert {"width": 800, "height": 600} in sizes, "the planner is told the capture's own size"


def test_verifier_must_return_boolean(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    calls = []

    async def verifier(messages, system_prompt, max_tokens):
        calls.append(1)
        return json.dumps({"satisfied": "false", "summary": "nope", "subgoal": None})

    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("done", None)]), goal="g", llm=LLMHelper(verifier, max_calls=2))
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary != "nope", "malformed verifier output falls back to the template summary"


def test_dry_run_acts_on_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "1")]), dry_run=True)
    res = asyncio.run(op.run())
    assert res.status == "dry_run" and native.clicks == [] and "Would click" in res.summary


# ─── regressions from live runs ──────────────────────────────────────


def test_names_come_from_label_and_values_from_static_text():
    obs = build_observation(calculator_tree("5,535"), app_name="Calculator", bundle="b", pid=1)
    labels = [e.label for e in obs.elements]
    assert "Equals" in labels and "7" in labels
    assert "button" not in labels, "the role description is never used as a name"
    assert "5,535" in obs.screen_text and "text" not in obs.screen_text.split("\n")
    assert "close button" in labels, "window buttons keep their specific role description"
    assert "AXButton 'close button' (of window 'Calculator')" in obs.table(), "window buttons name their window"


def scroll_tree() -> dict[str, Any]:
    rows = [
        node("AXRow", bounds=(0, 60 + i * 40, 200, 40), children=[node("AXStaticText", value=f"Item {i}", bounds=(10, 60 + i * 40, 150, 20))])
        for i in range(8)
    ]
    area = node("AXScrollArea", bounds=(0, 60, 200, 160), children=[node("AXOutline", children=rows)])
    win = node("AXWindow", "List", focused=True, bounds=(0, 40, 400, 400), children=[area, node("AXButton", "Delete", bounds=(0, 230, 60, 30))])
    return node("AXApplication", "ListApp", children=[win])


def test_rows_scrolled_out_of_view_are_scrolled_to_never_clicked_where_they_are_not(tmp_path, monkeypatch):
    obs = build_observation(scroll_tree(), app_name="ListApp", bundle="b", pid=1)
    rows = {e.label: e for e in obs.elements if e.role == "AXRow"}
    assert not rows["Item 0"].offscreen and not rows["Item 3"].offscreen
    # Item 5's center (y=280) lies below the scroll area (60..220) but inside the
    # window, on top of the 'Delete' button.
    assert rows["Item 5"].offscreen and "scrolled out of view" in rows["Item 5"].row()
    assert rows["Item 5"] in obs.click_targets, "a target: choosing it scrolls toward it"

    class StuckList(FakeCalculator):
        scrolls: list[tuple[int, int]] = []

        def read_ax_tree(self, pid: int, max_depth: int = 8) -> str:
            return json.dumps(scroll_tree())

        def list_windows(self, *, include_helpers: bool = False):
            return [FakeWindow(1, 100, "com.apple.calculator", "List", FakeBounds(0, 40, 400, 400))]

        def scroll(self, dx, dy, *, x=None, y=None) -> None:
            self.scrolls.append((dx, dy))

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = StuckList()
    op, _ = make_operator(native, ScriptedProvider([("click", "Item 5")] * 6), goal="open Item 5", max_steps=6)
    res = asyncio.run(op.run())
    assert native.clicks == [], "never a click at its center, which is on top of 'Delete'"
    assert native.scrolls and all(s == (0, 6) for s in native.scrolls)
    assert res.status != "done"


def test_literals_keep_apostrophes_and_a_subgoals_line_break():
    from bridge.tools.jev_operator.observe import quoted_literals

    assert literals_from_goal('type "Don\'t panic, it\'s fine"') == ["Don't panic, it's fine"]
    assert literals_from_goal("In Soham's notes, type 'buy milk'") == ["buy milk"]
    assert literals_from_goal("type ‘Don’t stop’") == ["Don’t stop"]
    # A planner sub-goal's quoted text becomes a typing option with its line break.
    assert quoted_literals('Type "\\nBread 1" into the text entry area [1].') == ["\nBread 1"]
    assert quoted_literals("click [3], then press return") == [], "element indexes are not text to type"


def test_gate_applies_to_commit_roles_only():
    menubar_format = build_observation(
        node("AXApplication", children=[node("AXMenuBar", children=[node("AXMenuBarItem", "Format", bounds=(0, 0, 50, 20))])]),
        app_name="a", bundle="b", pid=1,
    ).elements[0]
    assert not is_irreversible(menubar_format), "a menu-bar item only opens its menu"
    row = build_observation(
        node("AXApplication", children=[node("AXWindow", "w", bounds=(0, 0, 300, 300), children=[
            node("AXRow", bounds=(0, 20, 200, 20), children=[node("AXStaticText", value="Remove me.txt", bounds=(0, 20, 100, 20))]),
            node("AXButton", "Clear History…", bounds=(0, 60, 100, 20)),
            node("AXMenuItem", "Move to Bin", bounds=(0, 90, 100, 20)),
            node("AXButton", "Agree", bounds=(0, 120, 100, 20)),
            node("AXButton", "I agree", bounds=(0, 150, 100, 20)),
            node("AXButton", "Disagree", bounds=(0, 180, 100, 20)),
            node("AXButton", "Agreement details", bounds=(0, 210, 100, 20)),
        ])]),
        app_name="a", bundle="b", pid=1,
    )
    by = {e.label: e for e in row.elements}
    assert not is_irreversible(by["Remove me.txt"])
    assert is_irreversible(by["Clear History…"]) and is_irreversible(by["Move to Bin"])
    # A console's enablement form ends in "Agree", which accepts Marketplace terms.
    assert is_irreversible(by["Agree"]) and is_irreversible(by["I agree"])
    assert not is_irreversible(by["Disagree"]) and not is_irreversible(by["Agreement details"])


def test_input_refused_when_target_is_not_frontmost_or_the_screen_is_locked(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")]), frontmost=999)
    res = asyncio.run(op.run())
    assert native.clicks == []
    assert res.status == "blocked" and "not the frontmost app" in res.summary
    assert native.focused, "the operator tries to refocus the target before giving up"
    locked = FakeCalculator()
    op, _ = make_operator(locked, ScriptedProvider([("click", "7")]), frontmost=1085)
    op._screen_locked = lambda: True
    res = asyncio.run(op.run())
    assert locked.clicks == [] and "screen locked" in res.summary, "the refusal names the lock screen"


class CoveredCalculator(FakeCalculator):
    def list_windows(self, *, include_helpers=False):
        own = FakeWindow(1, 100, "com.apple.calculator", "Calculator", FakeBounds(0, 40, 220, 300))
        if not include_helpers:
            return [own]
        slack = FakeWindow(7, 555, "com.tinyspeck.slackmacgap", "Activity", FakeBounds(0, 150, 400, 400), is_frontmost=False)
        return [slack, own]


def test_click_refused_when_another_window_covers_the_point(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = CoveredCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "1")]))
    res = asyncio.run(op.run())
    assert native.clicks == []
    assert res.status == "blocked" and "com.tinyspeck.slackmacgap" in res.summary


def test_click_outside_every_window_is_refused_and_the_run_continues(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class ShrunkCalculator(FakeCalculator):
        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.calculator", "Calculator", FakeBounds(0, 40, 220, 120))]

    native = ShrunkCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "1"), ("click", "7"), ("done", None)]))
    res = asyncio.run(op.run())
    assert native.clicks == ["7"], "'1' (y=275) is outside the window; '7' (y=195) is inside"
    assert any(str(h.get("diff", "")).startswith("refused") for h in res.history)
    assert res.status == "done"


def test_verifier_refusals_end_blocked_not_done(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    async def verifier(messages, system_prompt, max_tokens):
        return json.dumps({"satisfied": False, "summary": "display shows 0", "subgoal": "press Equals"})

    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("done", None)] * 6), goal="g", llm=LLMHelper(verifier, max_calls=8))
    res = asyncio.run(op.run())
    assert res.status == "blocked" and "display shows 0" in res.summary


def test_door_replies_are_written_to_the_run_log(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    async def verifier(messages, system_prompt, max_tokens):
        return '{"satisfied": true, "summary": "shows 84"'  # truncated JSON

    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("done", None)]), goal="g", llm=LLMHelper(verifier, max_calls=2))
    res = asyncio.run(op.run())
    with open(res.log_path) as f:
        rows = [json.loads(line) for line in f]
    llm_rows = [r for r in rows if r["event"] == "llm"]
    assert llm_rows and llm_rows[0]["raw"].startswith('{"satisfied": true') and llm_rows[0]["parsed"] is None


def test_user_activity_means_input_newer_than_the_operators_own():
    spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
    actuator = act_module.Actuator(spec, object())
    actuator.idle_seconds = lambda: 1.0
    assert actuator._user_active(), "input 1 s ago and the operator has sent none"
    actuator._last_input = time.monotonic() - 1.2
    assert not actuator._user_active(), "that input was the operator's own last action"
    actuator._last_input = time.monotonic() - 2.5
    assert actuator._user_active(), "the input came after the operator's last action"
    actuator.idle_seconds = lambda: 10.0
    assert not actuator._user_active()


def test_focus_is_not_taken_back_from_someone_using_the_computer(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")]), frontmost=999)
    op.actuator.idle_seconds = lambda: 0.4
    res = asyncio.run(op.run())
    assert res.status == "blocked" and "someone is using the computer" in res.summary, res.summary
    assert native.focused == ["com.apple.calculator"], "only the run-start focus, no refocus by the guard"
    assert native.clicks == []


def test_no_app_and_no_frontmost_window_does_not_guess(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")]), app=None, frontmost=4242)
    res = asyncio.run(op.run())
    assert native.clicks == [] and res.status == "blocked" and "Pass `app`" in res.summary


def test_delete_key_is_gated_outside_a_text_field(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("key", "delete")]))
    res = asyncio.run(op.run())
    assert res.status == "needs_confirmation" and native.keys == []


def edit_menu_tree(open_path: tuple[str, ...] = ()) -> dict[str, Any]:
    def at(menu: str, bounds):
        return bounds if menu in open_path else CLOSED

    transformations = node("AXMenu", children=[
        node("AXMenuItem", "Make Upper Case", bounds=at("Transformations", (260, 90, 140, 20))),
        node("AXMenuItem", "Make Lower Case", bounds=at("Transformations", (260, 110, 140, 20))),
    ])
    edit_menu = node("AXMenu", children=[
        node("AXMenuItem", "Select All", bounds=at("Edit", (40, 30, 200, 20))),
        node("AXMenuItem", "Transformations", bounds=at("Edit", (40, 90, 200, 20)), children=[transformations]),
    ])
    menubar = node("AXMenuBar", children=[node("AXMenuBarItem", "Edit", bounds=(40, 0, 40, 20), children=[edit_menu])])
    win = node("AXWindow", "Untitled", focused=True, bounds=(0, 40, 500, 400), children=[
        node("AXTextArea", None, value="hello", bounds=(10, 60, 480, 300)),
    ])
    return node("AXApplication", "TextEdit", children=[menubar, win])


def test_menu_items_are_listed_only_while_their_menu_is_showing():
    closed = build_observation(edit_menu_tree(), app_name="TextEdit", bundle="b", pid=1)
    assert not closed.menu_open
    assert [e.label for e in closed.elements if e.role == "AXMenuItem"] == []
    top = build_observation(edit_menu_tree(("Edit",)), app_name="TextEdit", bundle="b", pid=1)
    items = {e.label: e for e in top.elements if e.role == "AXMenuItem"}
    assert top.menu_open
    assert set(items) == {"Select All", "Transformations"}, "a closed submenu's items are not listed"
    assert items["Transformations"].has_submenu and "opens submenu" in items["Transformations"].row()
    sub = build_observation(edit_menu_tree(("Edit", "Transformations")), app_name="TextEdit", bundle="b", pid=1)
    assert "Make Upper Case" in [e.label for e in sub.elements]


def test_menu_state_follows_the_screen_not_the_clicks(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class TextEditNative(FakeCalculator):
        def __init__(self):
            super().__init__()
            self.open_path: tuple[str, ...] = ()

        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.TextEdit", "Untitled", FakeBounds(0, 40, 500, 400))]

        def read_ax_tree(self, pid, max_depth=8):
            return json.dumps(edit_menu_tree(self.open_path))

        def click(self, x, y, *, button="left", double=False, modifiers=None):
            self.clicks.append((x, y))
            self.open_path = {(60, 10): ("Edit",), (140, 100): ("Edit", "Transformations")}.get((x, y), ())

    native = TextEditNative()
    op, _ = make_operator(
        native,
        ScriptedProvider([("click", "Edit"), ("click", "Transformations"), ("click", "Make Upper Case"), ("done", None)]),
        goal="upper-case the text",
        app="com.apple.TextEdit",
    )
    res = asyncio.run(op.run())
    assert native.clicks == [(60, 10), (140, 100), (330, 100)], res.history
    diffs = [h.get("diff", "") for h in res.history if h.get("kind") == "click"]
    assert "menu opened" in diffs[0] and "menu closed" in diffs[-1], diffs


def test_type_into_focuses_unfocused_fields_appends_at_the_end_and_breaks_lines_with_return():
    # A select-all left by an earlier step made the next item's text replace the
    # whole document (2026-10-08): appends always go to the end first.
    from bridge.tools.jev_operator.observe import Element

    class Recorder(FakeCalculator):
        def __init__(self):
            super().__init__()
            self.events: list[tuple] = []

        def click(self, x, y, *, button="left", double=False, modifiers=None):
            self.events.append(("click", x, y))

        def press_key(self, key, modifiers=None):
            self.events.append(("key", "+".join([*(modifiers or []), key])))

        def type_text(self, text):
            self.events.append(("type", text))

    def element(index, role, label, value, bounds, focused):
        return Element(index=index, role=role, subrole=None, label=label, value=value, bounds=bounds, enabled=True, focused=focused, window="w", kind="type")

    async def go(native):
        spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
        actuator = act_module.Actuator(spec, native, settle_ms=0)
        await actuator.type_into(element(1, "AXTextArea", "Notes", "draft", (20, 160, 300, 80), False), " more", replace=False)
        await actuator.type_into(element(2, "AXTextField", "Username", "old", (20, 80, 200, 24), False), "soham", replace=True)
        await actuator.type_into(element(1, "AXTextArea", "Notes", "Apples 3", (20, 160, 300, 80), True), "\nBread 1", replace=False)
        await actuator.type_into(element(2, "AXTextField", "Search", "", (20, 80, 200, 24), True), "two\nlines", replace=True)

    native = Recorder()
    asyncio.run(go(native))
    assert native.events == [
        ("click", 170, 200), ("key", "cmd+down"), ("type", " more"),
        ("click", 120, 92), ("key", "cmd+a"), ("key", "cmd+a"), ("type", "soham"),
        ("key", "cmd+down"), ("key", "return"), ("type", "Bread 1"),
        ("type", "two lines"),  # a single-line field never gets a Return from typed text
    ]


def test_the_same_text_is_not_appended_twice_in_a_row(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Notes(FakeCalculator):
        def __init__(self):
            super().__init__()
            self.text = "Apples 3"

        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.calculator", "Notes", FakeBounds(0, 40, 400, 300))]

        def read_ax_tree(self, pid, max_depth=8):
            area = node("AXTextArea", None, label="Notes", value=self.text, focused=True, bounds=(20, 60, 300, 200))
            return json.dumps(node("AXApplication", "Notes", children=[node("AXWindow", "Notes", focused=True, bounds=(0, 40, 400, 300), children=[area])]))

        def type_text(self, text):
            self.text += text

        def press_key(self, key, modifiers=None):
            if key == "return" and not modifiers:
                self.text += "\n"

    class Typist(ScriptedProvider):
        async def decide(self, state, questions, *, model=None) -> Answers:
            self.calls.append({"state": state, "questions": questions})
            op = self.script.pop(0)[0] if self.script else "done"
            out: dict[str, Any] = {}
            for name, q in questions.items():
                if isinstance(q, Choice):
                    pick = {"operation": op, "type_target": "1" if op == "type" else "none"}.get(name, "none")
                    if name == "text_source" and op == "type":
                        pick = next(k for k, v in q.options.items() if v.endswith(": Bread 1"))
                    probs = {k: (0.92 if k == pick else 0.08 / max(1, len(q.options) - 1)) for k in q.options}
                    out[name] = ChoiceAnswer(choice=pick, probabilities=probs, confidence=0.92)
                else:
                    out[name] = NoulAnswer(p=0.05)
            return Answers(answers=out, model="fake", provider="scripted", latency_ms=3)

    reasons: list[str] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content if isinstance(messages[0].content, str) else messages[0].content[-1].text)
        if "why_help_was_requested" in payload:
            reasons.append(payload["why_help_was_requested"])
            return json.dumps({"status": "done", "subgoal": None, "direct_action": None, "note": "added"})
        return json.dumps({"satisfied": True, "summary": "Bread 1 was added.", "subgoal": None})

    native = Notes()
    llm = LLMHelper(fake_complete, max_calls=4)
    op, _ = make_operator(native, Typist([("type", None)] * 3), goal='add "Bread 1" to the notes', llm=llm)
    res = asyncio.run(op.run())
    assert native.text == "Apples 3Bread 1", "typed once, not again"
    assert reasons and "would add it twice" in reasons[0]
    assert res.status == "done"


def test_select_all_key_is_sent_twice_and_other_keys_once():
    class Recorder(FakeCalculator):
        def press_key(self, key, modifiers=None):
            self.keys.append("+".join([*(modifiers or []), key]))

    async def go(native):
        spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
        actuator = act_module.Actuator(spec, native, settle_ms=0)
        await actuator.press("cmd+a")
        await actuator.press("cmd+z")

    native = Recorder()
    asyncio.run(go(native))
    assert native.keys == ["cmd+a", "cmd+a", "cmd+z"]


def test_input_is_refused_when_another_window_of_the_app_is_in_front_of_the_intended_one():
    mine, other, sheet = (0, 0, 500, 400), (30, 30, 500, 400), (40, 40, 300, 200)

    class Windows(FakeCalculator):
        def __init__(self, stack):
            super().__init__()
            self.stack = [FakeWindow(i, 100, "com.apple.TextEdit", t, FakeBounds(*f)) for i, (t, f) in enumerate(stack)]

        def list_windows(self, *, include_helpers=False):
            return self.stack

    async def guard(stack, x=50, y=50):
        spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
        actuator = act_module.Actuator(spec, Windows(stack))
        actuator.set_target(100, "com.apple.TextEdit", "TextEdit")
        actuator.frontmost = lambda: 100
        actuator.window_frames = [mine, other]
        await actuator._ensure_input_reaches_target(x, y, None if x is None else "AXButton", mine)

    # same title, different window: frames tell them apart
    with pytest.raises(act_module.Refused, match="covered by another TextEdit window") as exc:
        asyncio.run(guard([("Untitled", other), ("Untitled", mine)]))
    assert not exc.value.fatal
    with pytest.raises(act_module.Refused, match="in front of the one this input is meant for"):
        asyncio.run(guard([("notes.txt", other), ("Untitled", mine)], x=None, y=None))
    asyncio.run(guard([("Save", sheet), ("Untitled", mine)]))  # the window's own sheet is on top
    asyncio.run(guard([("Save", sheet), ("Untitled", mine)], x=None, y=None))
    asyncio.run(guard([("", mine), ("notes.txt", other)]))


def test_menu_item_that_cannot_be_pressed_gets_no_pointer_click():
    from bridge.tools.jev_operator.observe import Element

    async def go(native):
        spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
        actuator = act_module.Actuator(spec, native, settle_ms=0)
        actuator.set_target(100, "com.apple.calculator", "Calculator")
        actuator.frontmost = lambda: 100
        item = Element(index=1, role="AXMenuItem", subrole=None, label="Close", value=None,
                       bounds=(40, 20, 100, 20), enabled=True, focused=False, window="", kind="click")
        return await actuator.click(item)

    native = PressingCalculator(press_works=False)
    rec = asyncio.run(go(native))
    assert not rec.ok and "could not be pressed" in (rec.error or "")
    assert native.pointer_clicks == 0


def test_scroll_operation_scrolls_inside_the_view_hiding_the_goal_row(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Settings(FakeCalculator):
        def __init__(self):
            super().__init__()
            self.scrolls: list[tuple] = []

        def list_windows(self, *, include_helpers=False):
            return [FakeWindow(1, 100, "com.apple.systempreferences", "Settings", FakeBounds(0, 40, 620, 300))]

        def read_ax_tree(self, pid, max_depth=8):
            rows = [node("AXRow", n, bounds=(0, 60 + 100 * i, 200, 28)) for i, n in enumerate(["General", "Printers & Scanners"])]
            sidebar = node("AXScrollArea", None, bounds=(0, 50, 200, 100), children=rows)
            content = node("AXScrollArea", None, bounds=(210, 50, 400, 250), children=[node("AXButton", "Help", bounds=(300, 60, 60, 20))])
            win = node("AXWindow", "Settings", focused=True, bounds=(0, 40, 620, 300), children=[sidebar, content])
            return json.dumps(node("AXApplication", "System Settings", children=[win]))

        def scroll(self, dx, dy, *, x=None, y=None):
            self.scrolls.append((x, y, dy))

    native = Settings()
    op, _ = make_operator(native, ScriptedProvider([("scroll_down", None)]), goal="open Printers & Scanners",
                          app="com.apple.systempreferences")
    op.cfg.max_steps = 1
    asyncio.run(op.run())
    assert native.scrolls and native.scrolls[0][:2] == (100, 100), native.scrolls


class PressingCalculator(FakeCalculator):
    def __init__(self, press_works: bool = True):
        super().__init__()
        self.press_works = press_works
        self.presses: list[str] = []
        self.pointer_clicks = 0

    def ax_press(self, pid, x, y, role, bounds):
        if not self.press_works:
            return False
        self.presses.append(role)
        super().click(x, y)
        return True

    def click(self, x, y, *, button="left", double=False, modifiers=None):
        self.pointer_clicks += 1
        super().click(x, y, button=button, double=double, modifiers=modifiers)


def test_buttons_are_pressed_through_accessibility_with_a_pointer_click_as_the_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = PressingCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7"), ("click", "Multiply"), ("click", "2"), ("click", "Equals"), ("done", None)]))
    res = asyncio.run(op.run())
    assert native.display == "14" and native.pointer_clicks == 0
    assert native.presses == ["AXButton"] * 4
    assert all(h.get("via") == "AXPress" for h in res.history if h["kind"] == "click")
    unpressable = PressingCalculator(press_works=False)
    op, _ = make_operator(unpressable, ScriptedProvider([("click", "7"), ("done", None)]))
    asyncio.run(op.run())
    assert unpressable.pointer_clicks == 1 and unpressable.display == "7"


def test_launch_by_bundle_id_uses_open_b(monkeypatch):
    calls = []

    def fake_run(args, **kw):
        calls.append(args)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(act_module.subprocess, "run", fake_run)

    async def both():
        spec = ComputerToolSpec(session_id="t", emit_event=lambda _e: None, cancel_event=asyncio.Event())
        actuator = act_module.Actuator(spec, FakeCalculator(), settle_ms=0)

        async def no_settle(ms=None):
            return None

        actuator.settle = no_settle
        await actuator.launch("com.apple.calculator")
        await actuator.launch("Calculator")

    asyncio.run(both())
    assert calls[0] == ["open", "-b", "com.apple.calculator"] and calls[1] == ["open", "-a", "Calculator"]


# ─── a hung accessibility read must not hold the run ─────────────────

def test_a_hung_ax_read_times_out_and_the_run_ends_blocked(tmp_path, monkeypatch):
    """2026-10-06: reading Arc's tree took 100-140 s per step and once 2.4 h, with
    no timeout and no run budget, so the foreground tool held its session."""
    import threading
    import time as _time

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    entered, release = threading.Event(), threading.Event()

    class Hung(FakeCalculator):
        def read_ax_tree(self, pid, max_depth=8):
            entered.set()
            release.wait(30)
            return super().read_ax_tree(pid, max_depth)

    native = Hung()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")] * 20),
                          ax_read_timeout_s=0.2, ax_max_consecutive_failures=1)

    async def timed():
        t0 = _time.monotonic()
        try:
            # Without the read timeout the run would wait out every hung read;
            # this bound turns that into a failure here.
            res = await asyncio.wait_for(op.run(), 10.0)
        finally:
            # Free the abandoned read inside the loop. asyncio.run() joins the
            # executor's threads before it returns, so a release after it came
            # only when the read gave up after 30 s: a silent 30 s stall that
            # looked like a hang in the full suite.
            release.set()
        return res, _time.monotonic() - t0

    res, took = asyncio.run(timed())
    assert entered.is_set()
    assert res.status == "blocked" and res.code == "ax_unreadable"
    assert "accessibility" in res.summary
    assert took < 5.0


def test_a_hung_ax_press_times_out_and_is_not_sent_again(tmp_path, monkeypatch):
    """2026-10-09: every press and page scroll on Arc took ~31 s and nothing
    bounded the wait. A press that timed out may still land, so it is not
    repeated as a pointer click."""
    import threading

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    entered, release = threading.Event(), threading.Event()

    class HungPress(PressingCalculator):
        def ax_press(self, pid, x, y, role, bounds):
            entered.set()
            release.wait(30)
            return False

    native = HungPress()
    op, _ = make_operator(native, ScriptedProvider([("click", "7"), ("done", None)]))
    op.actuator.ax_action_timeout_s = 0.2

    async def bounded():
        try:
            return await asyncio.wait_for(op.run(), 10.0)
        finally:
            release.set()

    res = asyncio.run(bounded())
    assert entered.is_set()
    assert native.pointer_clicks == 0
    click = next(h for h in res.history if h["kind"] == "click")
    assert click["ok"] is False and "did not answer the accessibility press" in click["error"]


def test_the_run_stops_at_its_wall_clock_budget(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "7")] * 50), max_runtime_s=0.0)
    res = asyncio.run(op.run())
    assert res.status == "budget_exhausted"
    assert "limit" in res.summary


# ─── stuck detection, finish rows, surface, handoff ──────────────────

def read_log(tmp_path, run_id):
    return [json.loads(l) for l in (tmp_path / f"{run_id}.jsonl").read_text().splitlines()]


def _obs(tree=None, display="0"):
    return build_observation(tree or calculator_tree(display), app_name="Calculator", bundle="com.apple.calculator", pid=100, read_ms=5)


def test_meaningful_change_ignores_jitter_and_field_churn():
    from bridge.tools.jev_operator.observe import meaningful_change

    a = _obs()
    assert not meaningful_change(a, _obs())
    # one element disappearing is jitter, not progress
    tree = calculator_tree()
    kids = tree["children"][1]["children"][1]["children"]  # the keypad buttons
    j = json.loads(json.dumps(tree))
    j["children"][1]["children"][1]["children"] = kids[:-1]
    assert not meaningful_change(a, _obs(j))
    # a new line of screen text is progress
    assert meaningful_change(a, _obs(display="12"))
    # a dialog opening is progress
    b = _obs()
    b.dialog = {"title": "Save", "text": ""}
    assert meaningful_change(a, b)
    # many elements appearing is progress
    k = json.loads(json.dumps(tree))
    k["children"][1]["children"][1]["children"] = kids + [node("AXButton", f"Extra {i}") for i in range(5)]
    assert meaningful_change(a, _obs(k))


def test_a_value_that_churns_does_not_reset_the_stuck_streak(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Churn(FakeCalculator):
        n = 0

        def read_ax_tree(self, pid, max_depth=8):
            self.n += 1
            tree = calculator_tree(self.display)
            tree["children"][0]["children"][0]["value"] = f"auto{self.n}"  # fingerprint moves every read
            return json.dumps(tree)

        def click(self, x, y, **kw):
            self.clicks.append("noop")

    async def fake_complete(messages, system_prompt, max_tokens):
        return json.dumps({"status": "give_up", "subgoal": None, "direct_action": None, "note": "nothing works"})

    op, _ = make_operator(Churn(), ScriptedProvider([("click", "1"), ("click", "2"), ("click", "3")] * 3), llm=LLMHelper(fake_complete, max_calls=3))
    res = asyncio.run(op.run())
    assert res.status == "blocked"
    assert len(res.history) == 3


def test_same_action_three_times_forces_one_replan_then_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Inert(FakeCalculator):
        def click(self, x, y, **kw):
            self.clicks.append("noop")

    reasons: list[str] = []
    subgoals: list[Any] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content)
        reasons.append(payload["why_help_was_requested"])
        subgoals.append(payload["current_subgoal"])
        return json.dumps({"status": "continue", "subgoal": "press the same thing", "direct_action": None, "note": ""})

    llm = LLMHelper(fake_complete, max_calls=6)
    op, _ = make_operator(Inert(), ScriptedProvider([("click", "1")] * 20), llm=llm, max_steps=20)
    op._subgoal = "stale plan"
    res = asyncio.run(op.run())
    assert len(reasons) == 1 and "repeated with no effect" in reasons[0]
    assert subgoals == [None], "a repetition replan clears the stale sub-goal first"
    assert res.status == "blocked" and "repeated" in res.summary
    assert len(res.history) == 6


def test_scrolls_that_move_nothing_end_in_a_replan(tmp_path, monkeypatch):
    """Scrolls were exempt from the stuck rule, so a run scrolled 29 times in a
    row with no visible change and never asked for help. The same scroll on the
    same screen right after one that moved nothing is not tried at all."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    reasons: list[str] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content)
        if "why_help_was_requested" in payload:
            reasons.append(payload["why_help_was_requested"])
            return json.dumps({"status": "give_up", "subgoal": None, "direct_action": None, "note": "nothing scrolls"})
        return json.dumps({"satisfied": False, "summary": "nothing moved", "report": "", "subgoal": None})

    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("scroll_down", None)] * 12),
                          llm=LLMHelper(fake_complete, max_calls=4), max_steps=12)
    res = asyncio.run(op.run())
    assert res.status == "blocked" and len(res.history) == 2, (res.status, len(res.history))
    assert res.history[1]["diff"].startswith("not scrolled")
    assert reasons and "already at its bottom" in reasons[0]


def test_values_read_on_earlier_screens_reach_the_check_and_the_result(tmp_path, monkeypatch):
    """A list read page by page is gone from the final screen. The check only saw
    that screen and the last actions, so a run that had read every project ID
    reported that the IDs were "not visible here"."""
    from bridge.tools.jev_computer_use_tool import render_result

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    payloads: list[dict[str, Any]] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content)
        payloads.append(payload)
        if "why_help_was_requested" in payload:
            return json.dumps({"status": "continue", "subgoal": "clear the display", "direct_action": None,
                               "note": "the display read 12 before it was cleared"})
        return json.dumps({"satisfied": True, "summary": "12 was read, then the display was cleared.",
                           "report": "- first number: 12\n- after clearing: 0", "subgoal": None})

    native = FakeCalculator()
    op, _ = make_operator(native, ScriptedProvider([("click", "1"), ("click", "2"), ("need_help", None),
                                                    ("click", "All Clear"), ("done", None)]),
                          goal="read the number on the display, then clear it", llm=LLMHelper(fake_complete, max_calls=4))
    res = asyncio.run(op.run())
    check = payloads[-1]
    assert "12" in check["earlier_screens_text"].split("\n"), check.get("earlier_screens_text")
    assert check["planner_notes"] == ["the display read 12 before it was cleared"]
    assert res.status == "done" and res.report == "- first number: 12\n- after clearing: 0"
    text = render_result(res)
    assert "Read:\n- first number: 12\n- after clearing: 0\n\n[jev_computer_use]" in text


def test_a_stuck_run_keeps_the_checks_account_of_what_it_read(tmp_path, monkeypatch):
    """When the end-state check disagreed, the run reported only "Performed N
    actions" and dropped what the check had found on the screen."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    async def fake_complete(messages, system_prompt, max_tokens):
        payload = json.loads(messages[0].content)
        if "why_help_was_requested" in payload:
            return json.dumps({"status": "continue", "subgoal": "press 7", "direct_action": None, "note": ""})
        return json.dumps({"satisfied": False, "summary": "The display shows 7; the second page was never opened.",
                           "report": "page one: 7", "subgoal": "open page two"})

    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "7")] + [("need_help", None)] * 4),
                          goal="report the number on both pages", llm=LLMHelper(fake_complete, max_calls=8))
    res = asyncio.run(op.run())
    assert res.status == "blocked"
    assert "the second page was never opened" in res.summary and "Performed" not in res.summary
    assert res.report == "page one: 7"


def test_running_out_of_steps_on_a_met_read_goal_ends_done_with_what_was_read(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    verdict = {"satisfied": True, "summary": "The display shows 7.", "report": "display: 7", "subgoal": None}

    async def fake_complete(messages, system_prompt, max_tokens):
        return json.dumps(verdict)

    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "7")] * 5), goal="read the display",
                          llm=LLMHelper(fake_complete, max_calls=4), max_steps=2)
    res = asyncio.run(op.run())
    assert res.status == "done" and res.report == "display: 7" and res.summary == "The display shows 7."
    verdict.update(satisfied=False, summary="Only page one was read.")
    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "7")] * 5), goal="read the display",
                          llm=LLMHelper(fake_complete, max_calls=4), max_steps=2)
    res = asyncio.run(op.run())
    assert res.status == "budget_exhausted" and res.report == "display: 7"
    assert res.summary == "Stopped after 2 steps without reaching done. Only page one was read."


def test_a_finish_row_is_written_when_the_run_is_cancelled(tmp_path, monkeypatch):
    import threading

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    reading, release = threading.Event(), threading.Event()

    class Slow(FakeCalculator):
        def read_ax_tree(self, pid, max_depth=8):
            reading.set()
            release.wait(5)
            return super().read_ax_tree(pid, max_depth)

    op, _ = make_operator(Slow(), ScriptedProvider([("click", "7")] * 20))

    async def go():
        task = asyncio.create_task(op.run())
        while not reading.is_set():  # cancel in the middle of an accessibility read
            await _real_sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Let the worker thread finish before the loop closes and joins it.
        release.set()

    try:
        asyncio.run(go())
    finally:
        release.set()
    rows = read_log(tmp_path, op.run_id)
    assert rows[-1]["event"] == "finish" and rows[-1]["status"] == "cancelled" and rows[-1]["reason"]
    assert sum(1 for r in rows if r["event"] == "finish") == 1


def test_a_finish_row_is_written_when_the_run_crashes(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)

    class Boom(FakeCalculator):
        def list_windows(self, *, include_helpers=False):
            raise RuntimeError("x")

    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "7")]))

    async def boom(*a, **k):
        raise ValueError("kaboom")

    op._resolve_target = boom
    with pytest.raises(ValueError):
        asyncio.run(op.run())
    last = read_log(tmp_path, op.run_id)[-1]
    assert last["event"] == "finish" and last["status"] == "error" and "kaboom" in last["reason"]


def test_handoff_on_a_budget_exhausted_run_is_trimmed_and_hints(tmp_path, monkeypatch):
    from bridge.tools.jev_operator.loop import RunResult

    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "7")] * 50), max_steps=2)
    res = asyncio.run(op.run())
    assert res.status == "budget_exhausted"
    h = res.handoff()
    assert h.startswith("[handoff]") and "surface: ax" in h
    assert "AXButton" in h
    assert "read_ms: median=" in h and "next: narrow the goal" in h
    done, _ = make_operator(FakeCalculator(), ScriptedProvider([("done", None)]))
    assert asyncio.run(done.run()).handoff() == ""
    # A long table is trimmed, and an unreadable tree gets the UI-free hint.
    base = dict(summary="s", steps=0, jev_calls=0, jev_ms=[], llm_calls=0, llm_ms=0, llm_tokens=(0, 0), elapsed_s=1.0, history=[], run_id="r", log_path="/x.jsonl")
    big = RunResult(status="blocked", final_table="\n".join(f"row{i}" for i in range(200)), final_screen_text="x" * 500, last_frame_path="/f.jpg", code="ax_unreadable", **base)
    h = big.handoff()
    assert "row59" in h and "row60" not in h
    assert "last frame: /f.jpg" in h and "x" * 301 not in h
    assert "bash/osascript/open" in h
    conf = RunResult(status="needs_confirmation", pending_action="click Delete", **base)
    assert "click Delete" in conf.handoff()


# ─── per-app notes ───────────────────────────────────────────────────

def test_app_notes_reads_the_jev_app_skill(tmp_path, monkeypatch):
    from bridge.tools.jev_operator.notes import app_notes, app_slug

    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "home")
    skill = tmp_path / "ws" / ".freyja" / "skills" / "jev-app-calculator"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: jev-app-calculator\ndescription: Calculator quirks\n---\n\nUse the keypad. " + "x" * 3000
    )
    assert app_slug("com.apple.Calculator") == "calculator" and app_slug("Mail & News") == "mail-news"
    got = app_notes("com.apple.calculator", workspace=tmp_path / "ws")
    assert got.startswith("Use the keypad.") and len(got) == 2000
    assert app_notes("Calculator", workspace=tmp_path / "ws")
    assert app_notes("Pages", workspace=tmp_path / "ws") == ""
    assert app_notes("Calculator", store=object()) == "", "a broken store never raises"


def test_notes_reach_jev_and_the_llm_doors(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    monkeypatch.setattr("bridge.tools.jev_operator.loop.app_notes", lambda name, workspace=None: "Equals is the big orange key.")
    payloads: list[dict[str, Any]] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        payloads.append(json.loads(messages[0].content))
        return json.dumps({"satisfied": True, "summary": "ok", "subgoal": None})

    provider = ScriptedProvider([("done", None)])
    op, _ = make_operator(FakeCalculator(), provider, llm=LLMHelper(fake_complete), notes_workspace=str(tmp_path))
    res = asyncio.run(op.run())
    assert res.status == "done"
    instr = provider.calls[0]["questions"]["operation"].instructions
    assert "Notes from earlier runs on this app (may be stale):\nEquals is the big orange key." in instr
    assert payloads and payloads[0]["Notes from earlier runs on this app (may be stale)"].startswith("Equals")
    plain, _ = make_operator(FakeCalculator(), ScriptedProvider([("done", None)]))
    asyncio.run(plain.run())
    assert "Notes from earlier" not in plain.provider.calls[0]["questions"]["operation"].instructions


# ─── tool: background mode ───────────────────────────────────────────

def _tool(monkeypatch, tmp_path, result_status="blocked"):
    import sys

    from bridge.tools import jev_computer_use_tool as mod
    from bridge.tools.jev_operator.loop import RunResult
    from bridge.tools.sub_agent_registry import SubAgentRegistry

    monkeypatch.setitem(sys.modules, "freyja_native", SimpleNamespace())
    monkeypatch.setattr(mod, "TypeSafeProvider", lambda: SimpleNamespace(available=True))
    release = asyncio.Event()

    class FakeOp:
        def __init__(self, cfg, **kw):
            self.cfg = cfg

        async def run(self):
            await release.wait()
            return RunResult(status=result_status, summary="stuck", steps=1, jev_calls=1, jev_ms=[5], llm_calls=0, llm_ms=0,
                             llm_tokens=(0, 0), elapsed_s=1.0, history=[], run_id="r", log_path="/x", final_table="1 AXButton 'Go'", read_ms=[10, 30])

    monkeypatch.setattr(mod, "Operator", FakeOp)
    terminal: list[Any] = []
    spec = SimpleNamespace(registry=SubAgentRegistry(), emit_event=lambda e: None, parent_session_id="p", parent_workspace=str(tmp_path),
                           on_child_terminal=lambda r: terminal.append(r), build_provider=lambda *a: None)
    return mod.JevComputerUseTool(sub_spec=spec, llm_model="x"), spec, terminal, release


def test_the_tool_runs_in_the_background_and_wakes_the_parent(tmp_path, monkeypatch):
    async def go():
        tool, spec, terminal, release = _tool(monkeypatch, tmp_path)
        out = await asyncio.wait_for(tool.execute("c1", {"goal": "do it", "app": "Calculator", "use_llm": False}), 2)
        assert "background" in out.content and "inbox" in out.content and not out.is_error
        rec = spec.registry.list_all()[0]
        assert rec.is_running and rec.notify_parent and rec.mode == "background"
        release.set()
        await asyncio.wait_for(rec.bg_task, 2)
        assert terminal == [rec] and not rec.is_running
        assert "[handoff]" in rec.result and "next:" in rec.result

    asyncio.run(go())


def test_a_second_run_waits_its_turn_instead_of_failing(tmp_path, monkeypatch):
    """An agent started two runs in one message and the second failed with
    "another computer-use session is active"; it now waits for the first."""
    async def go():
        tool, spec, terminal, release = _tool(monkeypatch, tmp_path)
        from bridge.tools import jev_computer_use_tool as mod

        started: list[str] = []
        real = mod.Operator

        class Recording(real):  # type: ignore[misc, valid-type]
            async def run(self):
                started.append(self.cfg.goal)
                return await super().run()

        monkeypatch.setattr(mod, "Operator", Recording)
        await tool.execute("c1", {"goal": "first", "use_llm": False})
        second = await tool.execute("c2", {"goal": "second", "use_llm": False})
        assert not second.is_error and "waits for 1 jev run(s) ahead" in second.content
        while not started:
            await _real_sleep(0.005)
        for _ in range(20):  # turns enough for a second run that wrongly started to show up
            await _real_sleep(0)
        assert started == ["first"], "the second run must not start while the first holds the screen"
        release.set()
        a, b = spec.registry.list_all()
        await asyncio.wait_for(asyncio.gather(a.bg_task, b.bg_task), 3)
        assert started == ["first", "second"] and not a.is_running and not b.is_running

    asyncio.run(go())


def test_a_run_stopped_while_it_waits_never_starts(tmp_path, monkeypatch):
    async def go():
        tool, spec, terminal, release = _tool(monkeypatch, tmp_path)
        events: list[dict] = []
        spec.emit_event = events.append
        await tool.execute("c1", {"goal": "first", "use_llm": False})
        await tool.execute("c2", {"goal": "second", "use_llm": False})
        a, b = spec.registry.list_all()
        b.cancel_event.set()
        await asyncio.wait_for(b.bg_task, 2)
        assert not b.is_running and b.result == "Cancelled before it started"
        ends = [e for e in events if e.get("type") == "computer_session_end" and e["sessionId"] == b.id]
        assert ends and ends[0]["outcome"] == "cancelled"
        assert a.is_running
        release.set()
        await asyncio.wait_for(a.bg_task, 2)

    asyncio.run(go())


def test_the_run_pane_ends_with_the_result(tmp_path, monkeypatch):
    """The run's own pane showed the steps but never how the run ended: it now ends
    with the text the parent receives, after a `[result]` line."""
    async def go():
        tool, spec, terminal, release = _tool(monkeypatch, tmp_path)
        events: list[dict] = []
        spec.emit_event = events.append
        release.set()
        out = await tool.execute("c1", {"goal": "do it", "wait": True, "use_llm": False})
        text = "".join(e["text"] for e in events if e.get("type") == "text_delta")
        assert text == "[result]\n" + out.content + "\n" and "[handoff]" in text

    asyncio.run(go())


def test_step_log_lines_are_single_lines():
    """A sub-goal from the planner can hold line breaks; the pane reads one event per line."""
    op, events = make_operator(object(), None)
    asyncio.run(op._say("  sub-goal: close the dialog\nthen click Save"))
    assert events == ["  sub-goal: close the dialog then click Save"]


def test_the_tool_blocks_when_wait_is_true(tmp_path, monkeypatch):
    async def go():
        tool, spec, terminal, release = _tool(monkeypatch, tmp_path, result_status="done")
        release.set()
        out = await tool.execute("c1", {"goal": "do it", "wait": True, "use_llm": False})
        assert out.content.startswith("stuck") and "[handoff]" not in out.content
        assert terminal == []

    asyncio.run(go())


# ─── long text, unperformed actions, Jev's end-state check ───────────


def test_a_fenced_block_is_one_literal_and_its_inner_quotes_are_not():
    """A 161-line manifest given bare in a goal was no literal at all, and a
    quoted span over 200 chars was dropped: only an LLM could retype them."""
    block = '{\n  "display_information": {"name": "Freyja"},\n  "scopes": ["chat:write", "im:read"]\n}'
    goal = f"replace the editor's contents with the manifest below and save:\n```json\n{block}\n```\nthen click \"Save Changes\""
    lits = literals_from_goal(goal)
    assert lits[0] == block
    assert "Freyja" not in lits and "chat:write" not in lits, "quotes inside the block are part of it"
    assert "Save Changes" in lits
    long = "x" * 600
    assert literals_from_goal(f'type "{long}" into the filter') == [long]


def test_a_long_literal_is_offered_by_its_size_and_ends():
    from bridge.tools.jev_operator.decide import _literal_option

    short = _literal_option("hello world")
    assert short == "type exactly: hello world"
    text = "\n".join(f"line {i} of a long block" for i in range(60))
    opt = _literal_option(text)
    assert f"{len(text)}-character text of 60 lines" in opt
    assert "line 1 of" in opt and "line 59 of a long block" in opt
    assert len(opt) < 250, "the state carries a preview, not the text"


def test_a_type_with_no_text_is_not_a_performed_action(tmp_path, monkeypatch):
    """'Performed 1 actions: type (text from LLM)' summed up a run that typed
    nothing: the goal gave no text and no LLM was there to compose one."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    op, _ = make_operator(FormNative(), ScriptedProvider([("type", "Username"), ("done", None)]), goal="fill in the username field")
    res = asyncio.run(op.run())
    assert res.status == "blocked", res.summary
    assert "Performed" not in res.summary and "No actions were taken" in res.summary, res.summary
    entry = next(h for h in res.history if h["kind"] == "type")
    assert entry["ok"] is False and "no text to type" in entry["diff"]


def test_jev_checks_the_end_state_of_an_acting_goal_without_the_llm(tmp_path, monkeypatch):
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    doors: list[str] = []

    async def fake_complete(messages, system_prompt, max_tokens):
        doors.append(system_prompt[:12])
        return json.dumps({"satisfied": True, "summary": "The LLM looked.", "subgoal": None})

    script = [("click", "1"), ("done", None)]
    # Jev sure the goal is met, no values to report: the run ends on Jev's word.
    llm = LLMHelper(fake_complete, max_calls=4)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider(list(script), nouls={"met": 0.97, "report": 0.03}), goal="press 1", llm=llm, verify="auto")
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary.startswith("Jev's end-state check: P(goal met)=0.97")
    assert doors == [] and res.llm_calls == 0
    # The goal asks for a value back: the LLM writes the report.
    llm = LLMHelper(fake_complete, max_calls=4)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider(list(script), nouls={"met": 0.97, "report": 0.9}), goal="press 1 and tell me the display", llm=llm, verify="auto")
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary == "The LLM looked." and doors == ["You judge wh"]
    # Jev unsure: the LLM decides.
    doors.clear()
    llm = LLMHelper(fake_complete, max_calls=4)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider(list(script), nouls={"met": 0.5, "report": 0.03}), goal="press 1", llm=llm, verify="auto")
    res = asyncio.run(op.run())
    assert res.status == "done" and res.summary == "The LLM looked." and len(doors) == 1
    # verify="jev": no LLM check at all, and a run Jev will not vouch for does not end as done.
    doors.clear()
    llm = LLMHelper(fake_complete, max_calls=4)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("click", "1"), ("done", None), ("done", None), ("done", None), ("done", None)], nouls={"met": 0.1, "report": 0.03}), goal="press 1", llm=llm, verify="jev")
    res = asyncio.run(op.run())
    assert res.status != "done" and doors == []


def test_a_door_that_does_not_answer_in_time_is_given_up(tmp_path, monkeypatch):
    """One replan sat 165 s on a reply that then overflowed; the UI said
    "reading the screen" the whole time. A door call now has a deadline, and
    the run's reason says so."""
    monkeypatch.setattr("bridge.tools.jev_operator.loop.RUN_DIR", tmp_path)
    monkeypatch.setattr("bridge.tools.jev_operator.handoff.DOOR_TIMEOUT_S", 0.05)

    async def slow_complete(messages, system_prompt, max_tokens):
        await _real_sleep(1.0)  # a real wait: the door's deadline runs on the event loop's own clock
        return "{}"

    llm = LLMHelper(slow_complete, max_calls=3)
    op, _ = make_operator(FakeCalculator(), ScriptedProvider([("need_help", None)]), goal="show 7", llm=llm, verify="jev")
    t0 = time.perf_counter()
    res = asyncio.run(op.run())
    assert time.perf_counter() - t0 < 5
    assert res.status == "blocked" and "did not answer within 0 s" in res.summary, res.summary
