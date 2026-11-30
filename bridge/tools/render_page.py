#!/usr/bin/env python3
"""Screenshot a local HTML page the way a visual review needs to see it.

    python3 render_page.py page.html [--out DIR] [--widths 390,768,1280]

Renders the page in a private headless Chrome (a fresh temporary profile; it
never touches a browser you have open) at each width in the light and dark
color schemes, plus once with print styles at A4 width. Each view is a
full-page PNG, cut into parts of at most PART_HEIGHT px so a long page stays
readable. For each view it also reports console errors, uncaught exceptions,
failed loads, and content wider than the viewport.

Stdlib only: it speaks the DevTools protocol over a pipe, so any python3 runs
it. Set CHROME (or pass --chrome) when Chrome is not in a standard place.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

PART_HEIGHT = 1600
MAX_HEIGHT = 16000
PRINT_WIDTH = 794  # A4 at 96 dpi
LOAD_TIMEOUT_S = 15.0
SETTLE_S = 0.3

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)

# Wait for web fonts and two frames, then report what a reviewer can't see
# in a screenshot: the page's size and anything wider than the viewport.
SETTLE_JS = """
(async () => {
  await document.fonts.ready;
  await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
  const vw = document.documentElement.clientWidth;
  const wide = [];
  for (const el of document.body ? document.body.querySelectorAll('*') : []) {
    const r = el.getBoundingClientRect();
    if (r.width > 0 && (r.right > vw + 1 || r.left < -1)) {
      const name = el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') +
        (typeof el.className === 'string' && el.className.trim()
          ? '.' + el.className.trim().split(/\\s+/).slice(0, 2).join('.') : '');
      wide.push(name + ' ' + Math.round(r.left) + '..' + Math.round(r.right) + 'px');
      if (wide.length >= 5) break;
    }
  }
  return JSON.stringify({
    width: document.documentElement.scrollWidth,
    height: document.documentElement.scrollHeight,
    viewport: vw,
    wide,
  });
})()
"""


class Chrome:
    """A headless Chrome driven over --remote-debugging-pipe."""

    def __init__(self, binary: str) -> None:
        self._profile = tempfile.mkdtemp(prefix="render-page-")
        to_chrome_r, self._to_chrome = os.pipe()
        self._from_chrome, from_chrome_w = os.pipe()
        # Chrome reads commands on fd 3 and writes replies on fd 4.
        self._proc = subprocess.Popen(
            [
                "/bin/sh", "-c", f'exec "$@" 3<&{to_chrome_r} 4>&{from_chrome_w}', "sh",
                binary,
                "--headless=new",
                "--remote-debugging-pipe",
                f"--user-data-dir={self._profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-breakpad",
                "--use-mock-keychain",
                "--password-store=basic",
                "--force-color-profile=srgb",
                "--hide-scrollbars",
                "--mute-audio",
                "--allow-file-access-from-files",
                "about:blank",
            ],
            pass_fds=(to_chrome_r, from_chrome_w),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._buffer = b""
        self._next_id = 0
        self.events: list[dict] = []

    def close(self) -> None:
        try:
            self.send("Browser.close", timeout=3)
        except Exception:  # noqa: BLE001
            pass
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self._proc.kill()
        for fd in (self._to_chrome, self._from_chrome):
            try:
                os.close(fd)
            except OSError:
                pass
        shutil.rmtree(self._profile, ignore_errors=True)

    def _read(self, deadline: float) -> dict | None:
        while b"\0" not in self._buffer:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            ready, _, _ = select.select([self._from_chrome], [], [], left)
            if not ready:
                return None
            chunk = os.read(self._from_chrome, 1 << 20)
            if not chunk:
                raise RuntimeError("Chrome closed the DevTools pipe")
            self._buffer += chunk
        raw, self._buffer = self._buffer.split(b"\0", 1)
        return json.loads(raw)

    def send(self, method: str, params: dict | None = None, *, session: str | None = None,
             timeout: float = 30.0) -> dict:
        self._next_id += 1
        message: dict = {"id": self._next_id, "method": method, "params": params or {}}
        if session:
            message["sessionId"] = session
        os.write(self._to_chrome, json.dumps(message).encode() + b"\0")
        deadline = time.monotonic() + timeout
        while True:
            reply = self._read(deadline)
            if reply is None:
                raise TimeoutError(f"{method} got no reply in {timeout:.0f}s")
            if reply.get("id") == self._next_id:
                if "error" in reply:
                    raise RuntimeError(f"{method}: {reply['error'].get('message')}")
                return reply.get("result") or {}
            if "method" in reply:
                self.events.append(reply)

    def wait_for(self, method: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            for i, event in enumerate(self.events):
                if event.get("method") == method:
                    del self.events[i]
                    return True
            reply = self._read(deadline)
            if reply is None:
                return False
            if "method" in reply:
                self.events.append(reply)


def find_chrome(explicit: str | None) -> str:
    for candidate in (explicit, os.environ.get("CHROME"), *CHROME_CANDIDATES):
        if not candidate:
            continue
        path = candidate if os.path.isabs(candidate) else shutil.which(candidate)
        if path and os.access(path, os.X_OK):
            return path
    sys.exit("No Chrome found. Pass --chrome PATH or set CHROME.")


def problems(events: list[dict]) -> list[str]:
    out: list[str] = []
    for event in events:
        method, params = event.get("method"), event.get("params") or {}
        if method == "Runtime.consoleAPICalled" and params.get("type") in ("error", "assert"):
            text = " ".join(
                str(a.get("value", a.get("description", ""))) for a in params.get("args") or []
            )
            out.append(f"console.{params.get('type')}: {text}")
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc = details.get("exception") or {}
            out.append(f"uncaught: {exc.get('description') or details.get('text')}")
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") == "error":
                url = f" ({entry['url']})" if entry.get("url") else ""
                out.append(f"{entry.get('source', 'log')}: {entry.get('text')}{url}")
    return [line[:300] for line in out]


def render(chrome: Chrome, session: str, url: str, out: Path, *, width: int,
           scheme: str, print_media: bool) -> dict:
    chrome.events.clear()
    chrome.send("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": 900, "deviceScaleFactor": 1, "mobile": width < 600,
    }, session=session)
    chrome.send("Emulation.setEmulatedMedia", {
        "media": "print" if print_media else "",
        "features": [{"name": "prefers-color-scheme", "value": scheme}],
    }, session=session)
    chrome.send("Page.navigate", {"url": url}, session=session)
    loaded = chrome.wait_for("Page.loadEventFired", LOAD_TIMEOUT_S)
    metrics = json.loads(chrome.send("Runtime.evaluate", {
        "expression": SETTLE_JS, "awaitPromise": True, "returnByValue": True,
    }, session=session, timeout=LOAD_TIMEOUT_S)["result"]["value"])
    time.sleep(SETTLE_S)
    chrome.wait_for("never", 0.05)  # collect events that arrived meanwhile

    height = min(int(metrics["height"]), MAX_HEIGHT)
    name = "print" if print_media else f"{width}-{scheme}"
    parts: list[str] = []
    for index, top in enumerate(range(0, height, PART_HEIGHT), start=1):
        shot = chrome.send("Page.captureScreenshot", {
            "format": "png",
            "captureBeyondViewport": True,
            "clip": {"x": 0, "y": top, "width": width,
                     "height": min(PART_HEIGHT, height - top), "scale": 1},
        }, session=session)
        suffix = f"-p{index}" if height > PART_HEIGHT else ""
        path = out / f"{name}{suffix}.png"
        path.write_bytes(base64.b64decode(shot["data"]))
        parts.append(str(path))

    notes = problems(chrome.events)
    if not loaded:
        notes.insert(0, f"load event did not fire within {LOAD_TIMEOUT_S:.0f}s")
    if metrics["height"] > MAX_HEIGHT:
        notes.append(f"page is {metrics['height']}px tall; captured the first {MAX_HEIGHT}px")
    if metrics["width"] > metrics["viewport"]:
        notes.append(
            f"horizontal overflow: content {metrics['width']}px wide in a "
            f"{metrics['viewport']}px viewport"
        )
    notes += [f"wider than the viewport: {w}" for w in metrics["wide"]]
    return {"view": name, "height": metrics["height"], "files": parts, "notes": notes}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("page", help="HTML file (or a file:// or http(s):// URL)")
    parser.add_argument("--out", help="output directory (default: a new temp dir)")
    parser.add_argument("--widths", default="390,768,1280", help="comma-separated CSS widths")
    parser.add_argument("--chrome", help="Chrome or Chromium binary")
    args = parser.parse_args()

    page = args.page
    if "://" not in page:
        path = Path(page).expanduser().resolve()
        if not path.is_file():
            sys.exit(f"No such file: {path}")
        page = path.as_uri()
    out = Path(args.out).expanduser() if args.out else Path(tempfile.mkdtemp(prefix="render-"))
    out.mkdir(parents=True, exist_ok=True)
    widths = [int(w) for w in args.widths.split(",") if w.strip()]
    views = [(w, s, False) for w in widths for s in ("light", "dark")] + [(PRINT_WIDTH, "light", True)]

    chrome = Chrome(find_chrome(args.chrome))
    try:
        target = chrome.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        session = chrome.send("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
        for domain in ("Page", "Runtime", "Log"):
            chrome.send(f"{domain}.enable", session=session)
        print(f"{page}\n")
        for width, scheme, print_media in views:
            result = render(chrome, session, page, out, width=width, scheme=scheme,
                            print_media=print_media)
            print(f"{result['view']}: {result['height']}px tall, {len(result['files'])} image(s)")
            for f in result["files"]:
                print(f"  {f}")
            for note in result["notes"]:
                print(f"  ! {note}")
            if not result["notes"]:
                print("  no errors, no overflow")
    finally:
        chrome.close()


if __name__ == "__main__":
    main()
