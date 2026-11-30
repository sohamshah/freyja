"""The stock renderer the browser-qa agent uses for static pages: one private
headless Chrome, a full-page PNG per width and color scheme plus print, and
the problems a screenshot does not show."""

import subprocess
import sys

import pytest

from bridge.tools.agent_types import AGENT_TYPES, RENDER_PAGE_SCRIPT
from bridge.tools.render_page import CHROME_CANDIDATES, find_chrome

PAGE = """<!doctype html><meta name="viewport" content="width=device-width">
<style>@media (prefers-color-scheme: dark) { body { background: #000 } }</style>
<div style="width: 600px">wide</div><script>console.error("boom")</script>"""


def _chrome() -> str | None:
    try:
        return find_chrome(None)
    except SystemExit:
        return None


@pytest.mark.skipif(_chrome() is None, reason=f"no Chrome in {CHROME_CANDIDATES[:2]}")
def test_renders_each_view_and_reports_what_a_screenshot_hides(tmp_path):
    assert str(RENDER_PAGE_SCRIPT) in AGENT_TYPES["browser-qa"].system_prompt
    page = tmp_path / "page.html"
    page.write_text(PAGE)

    run = subprocess.run(
        [sys.executable, str(RENDER_PAGE_SCRIPT), str(page), "--out", str(tmp_path / "out"), "--widths", "390"],
        capture_output=True, text=True, timeout=60,
    )

    assert run.returncode == 0, run.stderr
    assert sorted(p.name for p in (tmp_path / "out").glob("*.png")) == [
        "390-dark.png", "390-light.png", "print.png",
    ]
    assert "console.error: boom" in run.stdout
    assert "horizontal overflow" in run.stdout
