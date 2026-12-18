"""Apps that computer control may never drive.

Every input path (the atomic computer tools, the computer_use sub-agent,
Jev runs, voice and the harness MCP bridge) reaches the screen through
`guarded(native)`. Before each click, key, text, scroll, focus or AX press,
the guard finds the app that would receive it and refuses when that app is
blocked. The refusal is an exception raised in the bridge, not a line in a
prompt, so no model output can talk its way past it.

What is blocked, always:

- password managers, Keychain Access and the system password and Touch ID
  prompts, so the agent never types into or reads out a credential store;
- System Settings, where privacy, login items and security live;
- terminals and script runners (Terminal, iTerm2, Warp, Ghostty, Script
  Editor, Shortcuts and others), because typing a command there skips
  every check the bash tool makes;
- Freyja itself, so the agent cannot click its own approval prompts.

Typing is also refused while a password field has keyboard focus (the field
reports itself as secure, or macOS Secure Input is on).

The app's Settings blocklist adds to this list. A non-empty Settings
allowlist limits control to the apps it names. Neither can remove a
built-in entry.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from typing import Any, Iterable

logger = logging.getLogger(__name__)


class ComputerActionBlocked(RuntimeError):
    """An input action aimed at an app computer control may not drive."""


# Bundle ids (compared case-insensitively).
_PASSWORD_STORES = {
    "com.agilebits.onepassword7",
    "com.agilebits.onepassword8",
    "com.1password.1password",
    "com.bitwarden.desktop",
    "com.lastpass.lastpass",
    "com.dashlane.mac",
    "com.dashlane.dashlanephonefinal",
    "org.keepassxc.keepassxc",
    "com.keepersecurity.passwordmanager",
    "in.sinew.enpass-desktop",
    "com.apple.passwords",
    "com.apple.keychainaccess",
}
_AUTH_PROMPTS = {
    "com.apple.securityagent",
    "com.apple.coreautha",
    "com.apple.localauthentication.uiagent",
}
_SYSTEM_SETTINGS = {
    "com.apple.systempreferences",
    "com.apple.settings",
}
_TERMINALS = {
    "com.apple.terminal",
    "com.googlecode.iterm2",
    "dev.warp.warp-stable",
    "dev.warp.warp",
    "net.kovidgoyal.kitty",
    "org.alacritty",
    "io.alacritty",
    "com.github.wez.wezterm",
    "co.zeit.hyper",
    "com.mitchellh.ghostty",
    "org.tabby",
    "com.cmuxterm.app",
    "com.apple.scripteditor2",
    "com.apple.automator",
    "com.apple.shortcuts",
}
_FREYJA = {"co.freyja.desktop"}

BUILTIN_BLOCKED_BUNDLES: frozenset[str] = frozenset(
    _PASSWORD_STORES | _AUTH_PROMPTS | _SYSTEM_SETTINGS | _TERMINALS | _FREYJA
)
# Families whose bundle ids change between versions.
_BLOCKED_PREFIXES: tuple[str, ...] = (
    "com.agilebits.",
    "com.1password.",
    "com.bitwarden.",
    "com.lastpass.",
    "com.dashlane.",
    "dev.warp.",
)
# App names, for windows whose bundle id is empty or unexpected.
_BLOCKED_OWNERS: frozenset[str] = frozenset(
    {
        "1password",
        "1password 7",
        "bitwarden",
        "lastpass",
        "dashlane",
        "keepassxc",
        "passwords",
        "keychain access",
        "securityagent",
        "coreautha",
        "system settings",
        "system preferences",
        "terminal",
        "iterm",
        "iterm2",
        "warp",
        "kitty",
        "alacritty",
        "wezterm",
        "hyper",
        "ghostty",
        "tabby",
        "cmux",
        "script editor",
        "automator",
        "shortcuts",
        "freyja",
    }
)
_AUTH_PROMPT_OWNERS = frozenset({"securityagent", "coreautha"})
# System surfaces that are not an app the user drives. The allowlist does
# not apply to them; the blocklist still does.
_SYSTEM_UI_OWNERS = frozenset(
    {"window server", "dock", "systemuiserver", "control center", "notification center", "spotlight"}
)

_user_blocklist: frozenset[str] = frozenset()
_allowlist: frozenset[str] = frozenset()


def set_policy(
    *, blocklist: Iterable[str] | None = None, allowlist: Iterable[str] | None = None
) -> None:
    """Apply the app's Settings lists. None leaves a list as it is."""
    global _user_blocklist, _allowlist
    if blocklist is not None:
        _user_blocklist = frozenset(str(b).strip().lower() for b in blocklist if str(b).strip())
    if allowlist is not None:
        _allowlist = frozenset(str(b).strip().lower() for b in allowlist if str(b).strip())


def blocked_reason(
    bundle: str | None, owner: str | None = "", *, use_allowlist: bool = True
) -> str | None:
    """Why computer control may not drive this app, or None when it may."""
    b = (bundle or "").strip().lower()
    o = (owner or "").strip().lower()
    name = owner or bundle or "this app"
    if b in BUILTIN_BLOCKED_BUNDLES or b.startswith(_BLOCKED_PREFIXES) or o in _BLOCKED_OWNERS:
        return f"{name} is on Freyja's built-in computer-control blocklist"
    if b and b in _user_blocklist:
        return f"{name} is on your computer-control blocklist in Settings"
    if use_allowlist and _allowlist and o not in _SYSTEM_UI_OWNERS and b not in _allowlist:
        return f"{name} is not on your computer-control allowlist in Settings"
    return None


# ─── What receives the input ────────────────────────────────────────────


def _field(w: Any, name: str, default: Any = None) -> Any:
    if isinstance(w, dict):
        return w.get(name, default)
    return getattr(w, name, default)


def _bounds(w: Any) -> tuple[float, float, float, float] | None:
    b = _field(w, "bounds")
    if b is None:
        return None
    if isinstance(b, (tuple, list)) and len(b) == 4:
        return float(b[0]), float(b[1]), float(b[2]), float(b[3])
    try:
        return float(b.x), float(b.y), float(b.w), float(b.h)
    except AttributeError:
        return None


def _contains(w: Any, x: float, y: float) -> bool:
    b = _bounds(w)
    if b is None:
        return False
    bx, by, bw, bh = b
    return bw > 1 and bh > 1 and bx <= x < bx + bw and by <= y < by + bh


def _windows(native: Any) -> list[Any]:
    try:
        return list(native.list_windows(include_helpers=True))
    except TypeError:
        # The raw extension takes no arguments and lists every window.
        return list(native.list_windows())


def _app(w: Any) -> tuple[str, str]:
    return str(_field(w, "bundle", "") or ""), str(_field(w, "owner", "") or "")


def _is_auth_prompt(w: Any) -> bool:
    bundle, owner = _app(w)
    b = _bounds(w)
    visible = b is None or (b[2] > 1 and b[3] > 1)
    return visible and (bundle.lower() in _AUTH_PROMPTS or owner.lower() in _AUTH_PROMPT_OWNERS)


def _frontmost(windows: list[Any]) -> Any | None:
    return next((w for w in windows if _field(w, "is_frontmost", False)), None)


def _secure_input_on() -> bool:
    """True when macOS Secure Input is on: a password field (or a prompt
    that asks for one) has keyboard focus somewhere."""
    if sys.platform != "darwin":
        return False
    try:
        carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
        fn = carbon.IsSecureEventInputEnabled
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False


_CF_UTF8 = 0x08000100


def _secure_field_focused() -> bool:
    """True when the focused UI element is a password field (AX subrole
    AXSecureTextField). False when it is not or cannot be read."""
    if sys.platform != "darwin":
        return False
    try:
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        vp = ctypes.c_void_p
        cf.CFStringCreateWithCString.restype = vp
        cf.CFStringCreateWithCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFStringGetCString.argtypes = [vp, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]
        cf.CFGetTypeID.restype = ctypes.c_ulong
        cf.CFGetTypeID.argtypes = [vp]
        cf.CFStringGetTypeID.restype = ctypes.c_ulong
        cf.CFRelease.argtypes = [vp]
        ax.AXUIElementCreateSystemWide.restype = vp
        ax.AXUIElementCopyAttributeValue.restype = ctypes.c_int32
        ax.AXUIElementCopyAttributeValue.argtypes = [vp, vp, ctypes.POINTER(vp)]
        ax.AXUIElementSetMessagingTimeout.restype = ctypes.c_int32
        ax.AXUIElementSetMessagingTimeout.argtypes = [vp, ctypes.c_float]

        owned: list[int] = []

        def cfstr(s: str) -> int:
            ref = cf.CFStringCreateWithCString(None, s.encode(), _CF_UTF8)
            owned.append(ref)
            return ref

        try:
            system = ax.AXUIElementCreateSystemWide()
            if not system:
                return False
            owned.append(system)
            ax.AXUIElementSetMessagingTimeout(system, ctypes.c_float(0.5))
            focused = vp()
            if ax.AXUIElementCopyAttributeValue(system, cfstr("AXFocusedUIElement"), ctypes.byref(focused)) != 0 or not focused.value:
                return False
            owned.append(focused.value)
            subrole = vp()
            if ax.AXUIElementCopyAttributeValue(focused, cfstr("AXSubrole"), ctypes.byref(subrole)) != 0 or not subrole.value:
                return False
            owned.append(subrole.value)
            if cf.CFGetTypeID(subrole) != cf.CFStringGetTypeID():
                return False
            buf = ctypes.create_string_buffer(128)
            if not cf.CFStringGetCString(subrole, buf, len(buf), _CF_UTF8):
                return False
            return buf.value == b"AXSecureTextField"
        finally:
            for ref in owned:
                if ref:
                    cf.CFRelease(ref)
    except Exception:  # noqa: BLE001
        return False


def _refuse(action: str, reason: str) -> ComputerActionBlocked:
    return ComputerActionBlocked(
        f"Blocked: {action} refused because {reason}. Freyja never drives this "
        "app or field. Do it another way, or ask the user to do this step."
    )


def check_keyboard(native: Any, action: str) -> None:
    """Refuse keyboard input the frontmost app or a password field would get."""
    windows = _windows(native)
    prompt = next((w for w in windows if _is_auth_prompt(w)), None)
    if prompt is not None:
        raise _refuse(action, "a system password prompt is on screen")
    front = _frontmost(windows)
    if front is not None:
        reason = blocked_reason(*_app(front))
        if reason:
            raise _refuse(action, reason)
    if _secure_field_focused() or _secure_input_on():
        raise _refuse(action, "a password field has keyboard focus (macOS Secure Input is on)")


def check_point(native: Any, action: str, x: float, y: float) -> None:
    """Refuse a click or scroll at a point owned by a blocked app.

    The target is the frontmost normal window under the point. A point over
    no app window (menu bar, desktop) acts on the frontmost app. A floating
    window of a blocked app under the point (a password prompt, a password
    manager's quick-access panel) blocks too. Freyja's island is left out of
    that: it is a large see-through panel that clicks pass through."""
    windows = _windows(native)
    for w in windows:
        if not _contains(w, x, y):
            continue
        if _is_auth_prompt(w):
            raise _refuse(action, "a system password prompt is under that point")
        bundle, owner = _app(w)
        if int(_field(w, "layer", 0) or 0) != 0:
            if bundle.lower() in _FREYJA or owner.lower() in _SYSTEM_UI_OWNERS:
                continue
            reason = blocked_reason(bundle, owner, use_allowlist=False)
            if reason:
                raise _refuse(action, reason)
            continue
        reason = blocked_reason(bundle, owner)
        if reason:
            raise _refuse(action, reason)
        return
    front = _frontmost(windows)
    if front is not None:
        reason = blocked_reason(*_app(front))
        if reason:
            raise _refuse(action, reason)


def check_bundle(action: str, bundle: str, owner: str = "") -> None:
    reason = blocked_reason(bundle, owner)
    if reason:
        raise _refuse(action, reason)


def check_pid(native: Any, action: str, pid: int) -> None:
    for w in _windows(native):
        if int(_field(w, "pid", -1) or -1) == int(pid):
            check_bundle(action, *_app(w))
            return


def check_window(native: Any, action: str, window_id: int) -> None:
    for w in _windows(native):
        if int(_field(w, "id", -1) or -1) == int(window_id):
            check_bundle(action, *_app(w))
            return


def describe_target(native: Any, point: tuple[float, float] | None = None) -> str:
    """The app (and window) an input would reach, for a permission prompt."""
    try:
        windows = _windows(native)
    except Exception:  # noqa: BLE001
        return "the frontmost app"
    target = None
    if point is not None:
        target = next(
            (w for w in windows if int(_field(w, "layer", 0) or 0) == 0 and _contains(w, *point)),
            None,
        )
    if target is None:
        target = _frontmost(windows)
    if target is None:
        return "the frontmost app"
    bundle, owner = _app(target)
    title = str(_field(target, "title", "") or "").strip()
    name = owner or bundle or "an app"
    return f"{name} (window \"{title[:80]}\")" if title else name


class GuardedNative:
    """`freyja_native` with every input call checked first.

    Reads (screenshots, window lists, AX reads) pass straight through.
    `key_up` and `move_mouse` pass too: releasing a key or moving the
    pointer delivers nothing to an app."""

    def __init__(self, native: Any) -> None:
        self._native = native

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._native, name)
        if name in ("ax_press", "ax_perform"):
            # AX actions press an element of app `pid`. Looked up here so a
            # native build without them still reads as not having them.
            native = self._native

            def checked(pid: int, *args: Any, **kwargs: Any) -> Any:
                check_pid(native, "click", pid)
                return attr(pid, *args, **kwargs)

            return checked
        return attr

    @property
    def unguarded(self) -> Any:
        return self._native

    def click(self, x: int, y: int, *args: Any, **kwargs: Any) -> Any:
        check_point(self._native, "click", x, y)
        return self._native.click(x, y, *args, **kwargs)

    def type_text(self, text: str, *args: Any, **kwargs: Any) -> Any:
        check_keyboard(self._native, "type_text")
        return self._native.type_text(text, *args, **kwargs)

    def press_key(self, key: str, *args: Any, **kwargs: Any) -> Any:
        check_keyboard(self._native, "press_key")
        return self._native.press_key(key, *args, **kwargs)

    def key_down(self, key: str, *args: Any, **kwargs: Any) -> Any:
        check_keyboard(self._native, "key_down")
        return self._native.key_down(key, *args, **kwargs)

    def scroll(self, dx: int, dy: int, *args: Any, **kwargs: Any) -> Any:
        x = kwargs.get("x", args[0] if args else None)
        y = kwargs.get("y", args[1] if len(args) > 1 else None)
        if x is None or y is None:
            x, y = self._native.cursor_position()
        check_point(self._native, "scroll", x, y)
        return self._native.scroll(dx, dy, *args, **kwargs)

    def focus_app(self, bundle_id: str, *args: Any, **kwargs: Any) -> Any:
        check_bundle("focus_window", bundle_id)
        return self._native.focus_app(bundle_id, *args, **kwargs)

    def focus_window(self, window_id: int, *args: Any, **kwargs: Any) -> Any:
        check_window(self._native, "focus_window", window_id)
        return self._native.focus_window(window_id, *args, **kwargs)



def guarded(native: Any) -> Any:
    """Wrap `native` once; an already guarded module is returned as is."""
    if isinstance(native, GuardedNative):
        return native
    return GuardedNative(native)
