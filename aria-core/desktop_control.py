"""Aria desktop control: real mouse clicks and key presses in any Windows app.

Ported cleanly from OpenUltron's desktop_control.py for Project Aria.
Aria finds *where* to click with Windows UI Automation (the accessibility tree
screen readers use: every control's name and on-screen rectangle) in a single
cached COM call (~0.1 s), then moves the real mouse there and clicks.

Fallback by sight ("set of marks"): desktop_point / _locate() captures the
active window with PIL ImageGrab, draws numbered red tags on up to 150 clickable
controls, sends the JPEG to Aria's vision_gateway.locate_tag() (Gemini / OpenRouter
/ optional NVIDIA using Aria's .env keys), parses the tag number, and clicks it.

Safety (OWASP LLM06):
- Risky clicks (delete, send, buy, install, allow, close tab/window, etc.) and
  risky key combos (alt+f4, ctrl+w, shift+delete, etc., plus Enter in chat/post
  boxes) are NOT executed directly; they return {"confirm": ..., "action": ...,
  "args": ...} so the caller can ask the user first.
- Password fields (flagged by Windows UIA IsPassword or matching sensitive field
  names) are never typed into, and windows showing a password field are never
  screenshotted for vision fallback.
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as w
import functools
import io
import math
import re
import time
from typing import Any, NamedTuple

import psutil

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "desktop_elements",
            "description": (
                "List the buttons, links, menus, fields and section headings visible in a "
                "desktop app window (any app, incl. browser prompts), numbered in page order. "
                "Use before desktop_click. Numbers are only ids: 'the first result/video' is "
                "the first one under the matching heading, not #1."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "app": {
                        "type": "string",
                        "description": "App name, e.g. Edge, Chrome, File Explorer, Settings, Notepad; empty = active window",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_click",
            "description": (
                "Really click (with the mouse) an item in a desktop app window: its number "
                "from desktop_elements (id, preferred: exact) or its visible name."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "name": {"type": "string"},
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_point",
            "description": (
                "Last resort, by sight: when what you need isn't in desktop_elements (an icon "
                "without a name, a picture, something only visible) or clicks there do nothing, "
                "describe it and Aria looks at the window with numbered tags and clicks it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "What it looks like and where, e.g. 'the heart icon under the video'",
                    },
                    "app": {"type": "string"},
                    "double": {"type": "boolean"},
                    "right": {"type": "boolean"},
                },
                "required": ["target"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_type",
            "description": (
                "Type text with the real keyboard into a field (its number from desktop_elements "
                "as id, or its name) or the focused field of a desktop app."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "id": {"type": "integer"},
                    "field": {"type": "string"},
                    "app": {"type": "string"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "desktop_keys",
            "description": (
                "Press a real key or shortcut in a desktop app, e.g. 'f12', 'ctrl+s', "
                "'ctrl+shift+i', 'enter', 'alt+tab'."
            ),
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string"}, "app": {"type": "string"}},
                "required": ["keys"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

_RISKY = re.compile(
    r"\b(delete|remove|erase|format|uninstall|install|send|post|publish|submit|buy|pay|purchase|order|"
    r"transfer|empty recycle|reset|sign out|log ?out|shut ?down|restart|turn off|allow|grant|accept|agree)\b"
    r"|^close( tab| window)?$",
    re.I,
)
_TEXT_BOXES = {"Edit", "Document", "ComboBox"}
_RISKY_KEYS = {
    "alt+f4",
    "ctrl+w",
    "ctrl+shift+w",
    "shift+delete",
    "delete",
    "ctrl+shift+delete",
    "ctrl+alt+delete",
    "win+l",
}
_SUBMIT_KEYS = {"enter", "return", "ctrl+enter", "ctrl+return"}
_OUTBOUND = re.compile(
    r"\b(send|post|publish|submit|reply|tweet|comment|share|buy|pay|purchase|"
    r"place order|checkout|check out|transfer)\b",
    re.I,
)
_SEARCH_BOX = re.compile(r"search|address|find|filter|url|go to", re.I)
_SENSITIVE_FIELD = re.compile(r"pass(word|code)|\bpin\b|otp|cvv|card number", re.I)

_KEY_ALIASES = {"control": "ctrl", "del": "delete"}
_MODIFIERS = ("ctrl", "shift", "alt", "win")


def _risky_combo(combo: str) -> bool:
    """Return True if *combo* requires user confirmation.

    Normalizes case, whitespace, aliases ('control'->'ctrl', 'del'->'delete'),
    and modifier order so 'f4+Alt', 'control+w', and 'shift+del' are all caught.
    """
    keys = [
        _KEY_ALIASES.get(k.strip().lower(), k.strip().lower())
        for k in combo.split("+")
        if k.strip()
    ]
    mods = sorted((k for k in keys if k in _MODIFIERS), key=_MODIFIERS.index)
    rest = [k for k in keys if k not in _MODIFIERS]
    return "+".join(mods + rest) in _RISKY_KEYS


_VK = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "pageup": 0x21,
    "pagedown": 0x22,
    "home": 0x24,
    "end": 0x23,
    "insert": 0x2D,
    "printscreen": 0x2C,
}
_VK.update({f"f{i}": 0x6F + i for i in range(1, 13)})

_user32 = ctypes.windll.user32
_kernel32 = ctypes.windll.kernel32


# -- real input --------------------------------------------------------------------

GLIDE = False  # Pilot mode: move the pointer smoothly on an arc so the user sees it

# Optional state dictionary that Pilot mode can update for UI/overlay feedback.
CURSOR: dict[str, Any] = {
    "x": 0.0,
    "y": 0.0,
    "state": "idle",
    "verb": "",
    "label": "",
    "step": 0,
    "typed": "",
    "target": None,
    "target_t": 0.0,
    "click_t": 0.0,
    "hidden": False,
    "linger": 0.0,
}


def _ease(t: float) -> float:
    return 0.5 - 0.5 * math.cos(math.pi * max(0.0, min(1.0, t)))


def _flight(p0: tuple[float, float], p1: tuple[float, float], t: float) -> tuple[float, float]:
    """Point on a smooth arc from p0 to p1 (lift grows with distance)."""
    e = _ease(t)
    lift = min(140.0, math.dist(p0, p1) / 4.0)
    return (
        p0[0] + (p1[0] - p0[0]) * e,
        p0[1] + (p1[1] - p0[1]) * e - lift * math.sin(math.pi * e),
    )


def aim(el: Any) -> None:
    """Lock cursor target metadata onto a control before acting on it."""
    if GLIDE and getattr(el, "w", 0) and getattr(el, "h", 0):
        CURSOR.update(
            target=(el.x - el.w / 2, el.y - el.h / 2, el.x + el.w / 2, el.y + el.h / 2),
            target_t=time.time(),
        )


def _glide(x: int, y: int) -> None:
    """Move the pointer to (x, y) along a short arc (250-450 ms)."""
    pt = (ctypes.c_long * 2)()
    _user32.GetCursorPos(pt)
    p0 = (float(pt[0]), float(pt[1]))
    ms = 250 + min(200.0, math.dist(p0, (float(x), float(y))) / 5.0)
    CURSOR["state"] = "flying"
    steps = 30
    for i in range(1, steps + 1):
        px, py = _flight(p0, (float(x), float(y)), i / steps)
        CURSOR.update(x=px, y=py)
        _user32.SetCursorPos(int(px), int(py))
        time.sleep(ms / 1000.0 / steps)


def focus(hwnd: int) -> bool:
    """Bring a window to the foreground reliably via AttachThreadInput."""
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    fg = _user32.GetForegroundWindow()
    if fg == hwnd:
        return True
    me = _kernel32.GetCurrentThreadId()
    fg_thread = _user32.GetWindowThreadProcessId(fg, None)
    target_thread = _user32.GetWindowThreadProcessId(hwnd, None)
    for t in {fg_thread, target_thread} - {me}:
        _user32.AttachThreadInput(me, t, True)
    try:
        _user32.BringWindowToTop(hwnd)
        _user32.SetForegroundWindow(hwnd)
        _user32.SetFocus(hwnd)
    finally:
        for t in {fg_thread, target_thread} - {me}:
            _user32.AttachThreadInput(me, t, False)
    time.sleep(0.15)
    if _user32.GetForegroundWindow() != hwnd:  # last resort: Alt-tap unlock
        _user32.keybd_event(0x12, 0, 0, 0)
        _user32.keybd_event(0x12, 0, 2, 0)
        _user32.SetForegroundWindow(hwnd)
        time.sleep(0.15)
    return _user32.GetForegroundWindow() == hwnd


def press(combo: str) -> None:
    """Press a key or shortcut (e.g. 'f12', 'ctrl+shift+i') with real key events."""
    keys = [k.strip().lower() for k in combo.split("+") if k.strip()]
    vks = []
    for k in keys:
        if k in _VK:
            vks.append(_VK[k])
        elif len(k) == 1 and k.isalnum():
            vks.append(ord(k.upper()))
        else:
            raise ValueError(f"Unknown key: {k}")
    for vk in vks:
        _user32.keybd_event(vk, 0, 0, 0)
    for vk in reversed(vks):
        _user32.keybd_event(vk, 0, 2, 0)


def click_at(
    x: int,
    y: int,
    *,
    double: bool = False,
    right: bool = False,
    glide: bool | None = None,
) -> None:
    """Move the real mouse to screen point (x, y) and click.

    If *glide* is None, uses module-level GLIDE.
    """
    down, up = (0x0008, 0x0010) if right else (0x0002, 0x0004)
    do_glide = GLIDE if glide is None else glide
    if do_glide:
        _glide(int(x), int(y))
        CURSOR.update(x=x, y=y, state="click", click_t=time.time())
    _user32.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    for _ in range(2 if double else 1):
        _user32.mouse_event(down, 0, 0, 0, 0)
        _user32.mouse_event(up, 0, 0, 0, 0)
        time.sleep(0.05)


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.POINTER(w.ULONG)),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("pad", ctypes.c_byte * 32)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", w.DWORD), ("u", _INPUT_UNION)]


def type_text(text: str, newline: str = "enter") -> None:
    """Type Unicode text with real SendInput events (no clipboard involved).

    *newline* is the key combo used for '\\n' (e.g. 'shift+enter' where Enter sends).
    """
    for ch in text:
        if GLIDE:
            CURSOR.update(state="typing", typed=CURSOR["typed"] + ch)
        if ch == "\n":
            press(newline)
            continue
        for flags in (0x0004, 0x0004 | 0x0002):  # KEYEVENTF_UNICODE (+ KEYUP)
            inp = _INPUT(type=1, u=_INPUT_UNION(ki=_KEYBDINPUT(0, ord(ch), flags, 0, None)))
            _user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))
        time.sleep(0.005)


# -- window lookup -----------------------------------------------------------------

_OURS_TITLES = {"Aria", "Ultron"}
_OURS_TITLE_SUBSTRS = (
    "aria — command center",
    "aria - command center",
    "aria command center",
    "127.0.0.1:8787",
)
_BROWSERS = {"msedge", "chrome", "firefox", "brave", "opera", "vivaldi"}
_APPS = {
    "edge": "msedge",
    "microsoft edge": "msedge",
    "chrome": "chrome",
    "google chrome": "chrome",
    "file explorer": "explorer",
    "explorer": "explorer",
    "settings": "systemsettings",
    "vs code": "code",
    "vscode": "code",
    "calculator": "calculatorapp",
    "notepad": "notepad",
    "terminal": "windowsterminal",
}
_HWNDS: dict[str, int] = {}


def _is_our_title(title: str) -> bool:
    """True if *title* belongs to Aria's own HUD, overlay, or Command Center tab."""
    raw = (title or "").strip()
    if raw in _OURS_TITLES:
        return True
    low = raw.lower()
    return any(s in low for s in _OURS_TITLE_SUBSTRS)


def _ours(hwnd: int) -> bool:
    """True for Aria's own HUD/overlay/Command Center window or this Python process."""
    pid = w.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetWindowTextW(hwnd, buf, 256)
    return _is_our_title(buf.value) or pid.value == _kernel32.GetCurrentProcessId()


def _front() -> int:
    """Return the foreground window, skipping Aria's own window."""
    fg = _user32.GetForegroundWindow()
    if not _ours(fg):
        return fg
    found: list[int] = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def each(hwnd: int, _lp: int) -> bool:
        if (
            _user32.IsWindowVisible(hwnd)
            and not _user32.IsIconic(hwnd)
            and _user32.GetWindowTextLengthW(hwnd)
            and not (_user32.GetWindowLongW(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW
            and not _ours(hwnd)
        ):
            found.append(hwnd)
            return False
        return True

    _user32.EnumWindows(each, 0)
    return found[0] if found else fg


@functools.lru_cache(maxsize=64)
def _automated(pid: int) -> bool:
    """True for a Playwright-driven browser launched with --remote-debugging-pipe."""
    try:
        return "--remote-debugging-pipe" in " ".join(psutil.Process(pid).cmdline())
    except psutil.Error:
        return False


def _windows(exes: set[str]) -> list[int]:
    """Visible, non-minimized user windows matching executable names in *exes*."""
    out: list[int] = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def each(hwnd: int, _lp: int) -> bool:
        if (
            _user32.IsWindowVisible(hwnd)
            and not _user32.IsIconic(hwnd)
            and _user32.GetWindowTextLengthW(hwnd)
        ):
            pid = w.DWORD()
            _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            try:
                exe = psutil.Process(pid.value).name().lower().removesuffix(".exe")
            except psutil.Error:
                return True
            if exe in exes and not _automated(pid.value):
                out.append(hwnd)
        return True

    _user32.EnumWindows(each, 0)
    return out


def _find_hwnd(want: str, alias: str, min_rank: int = 1) -> int | None:
    cached = _HWNDS.get(want) if min_rank == 1 else None
    if cached and _user32.IsWindow(cached) and _user32.IsWindowVisible(cached):
        return cached
    fg = _user32.GetForegroundWindow()
    exes: dict[int, str] = {}
    best: list[tuple[int, int]] = []  # (rank, hwnd)

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def each(hwnd: int, _lp: int) -> bool:
        n = _user32.GetWindowTextLengthW(hwnd)
        if not n or not _user32.IsWindowVisible(hwnd):
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, buf, n + 1)
        pid = w.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value not in exes:
            try:
                exes[pid.value] = (
                    psutil.Process(pid.value).name().lower().removesuffix(".exe")
                )
            except psutil.Error:
                exes[pid.value] = ""
        exe = exes[pid.value]
        if _is_our_title(buf.value) or _automated(pid.value):
            return True
        title = buf.value.lower()
        exe_hit = exe == alias or bool(alias and alias in exe)
        rank = (
            4
            if exe_hit and want in title
            else 3
            if title == want
            else 2
            if exe_hit
            else 1
            if want in title
            else 0
        )
        if rank >= min_rank and (
            not best or rank > best[0][0] or (rank == best[0][0] and hwnd == fg)
        ):
            best[:] = [(rank, hwnd)]
        return True

    _user32.EnumWindows(each, 0)
    if best:
        if min_rank == 1:
            _HWNDS[want] = best[0][1]
        return best[0][1]
    return None


def _window(app: str) -> Any:
    """Return UIA Control for *app* (process/title match), or the active window."""
    import uiautomation as auto

    want = (app or "").lower().strip().removesuffix(".exe")
    if not want or want in {"active", "current", "this"}:
        hwnd = _front()
        return auto.ControlFromHandle(hwnd) if hwnd else None
    hwnd = _find_hwnd(want, _APPS.get(want, want))
    return auto.ControlFromHandle(hwnd) if hwnd else None


def app_window(app: str) -> int | None:
    """Return the app's own HWND if already open (ignoring browser tabs mentioning it)."""
    want = app.lower().strip().removesuffix(".exe")
    return _find_hwnd(want, _APPS.get(want, want), min_rank=2) if want else None


def switch_to_tab(site: str) -> bool:
    """Bring forward a browser tab whose title contains *site*'s stem; False if none."""
    name = site.lower().removeprefix("www.").split(".")[0]
    if len(name) < 3:
        return False
    import uiautomation as auto

    for hwnd in _windows(_BROWSERS):
        win = auto.ControlFromHandle(hwnd)
        for e in _snapshot(win, fresh=True):
            if e.type == "TabItem" and name in e.name.lower():
                focus(hwnd)
                click_at(e.x, e.y)
                return True
    return False


# -- UI Automation -----------------------------------------------------------------

_CLICKABLE = {
    "ButtonControl",
    "HyperlinkControl",
    "MenuItemControl",
    "TabItemControl",
    "ListItemControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "TreeItemControl",
    "SplitButtonControl",
    "EditControl",
    "ComboBoxControl",
    "DocumentControl",
}


class _El(NamedTuple):
    name: str
    type: str
    x: int  # screen point to click (centre of control)
    y: int
    password: bool
    w: int = 0
    h: int = 0


# Single cached UIA tree read (~0.1 s vs ~3.3 s per-node COM calls), reused for 15 s.
_CACHE: dict[int, tuple[float, list[_El]]] = {}
_TTL_S = 15
# Name, ControlType, BoundingRectangle, IsOffscreen, IsPassword, LocalizedControlType
_PROPS = (30005, 30003, 30001, 30022, 30019, 30004)


def _snapshot(win: Any, fresh: bool = False, unnamed: bool = False) -> list[_El]:
    """Return visible controls in *win*, page contents first.

    If *unnamed* is True, also includes unnamed clickable controls (e.g. icon buttons)
    for set-of-marks tagging; unnamed reads are not cached.
    """
    from uiautomation import uiautomation as U

    hwnd, now = win.NativeWindowHandle, time.monotonic()
    hit = _CACHE.get(hwnd)
    if hit and not fresh and not unnamed and now - hit[0] < _TTL_S:
        return hit[1]
    iu = U._AutomationClient.instance().IUIAutomation
    req = iu.CreateCacheRequest()
    for prop in _PROPS:
        req.AddProperty(prop)
    req.TreeScope = 7  # Element + descendants
    req.TreeFilter = iu.CreateAndCondition(
        iu.RawViewCondition, iu.CreatePropertyCondition(30022, False)
    )
    box = win.BoundingRectangle
    browser = win.ClassName == "Chrome_WidgetWin_1"
    els: list[_El] = []
    web: list[_El] = []
    try:
        stack = [(win.Element.BuildUpdatedCache(req), False)]
        while stack and len(els) + len(web) < 400:
            e, in_page = stack.pop()
            kind = U.ControlTypeNames.get(e.CachedControlType, "")
            r = e.CachedBoundingRectangle
            on_screen = (
                r.right > r.left
                and r.bottom > r.top
                and box.left <= (r.left + r.right) // 2 <= box.right
                and box.top <= (r.top + r.bottom) // 2 <= box.bottom
            )
            in_page = in_page or (kind == "DocumentControl" and on_screen)
            name, local = e.CachedName or "", e.CachedLocalizedControlType or ""
            if (
                not name
                and kind == "GroupControl"
                and re.search(r"video|audio", local, re.I)
            ):
                name = local[:1].upper() + local[1:]
            heading = kind == "TextControl" and local == "heading"
            into = web if in_page else els
            if (
                (name or (unnamed and kind in _CLICKABLE))
                and on_screen
                and (kind in _CLICKABLE or heading or name != e.CachedName)
                and not (browser and kind == "DocumentControl")
            ):
                el = _El(
                    name,
                    "Heading" if heading else kind.removesuffix("Control"),
                    (r.left + r.right) // 2,
                    (r.top + r.bottom) // 2,
                    kind == "EditControl" and bool(e.CachedIsPassword),
                    r.right - r.left,
                    r.bottom - r.top,
                )
                if not name or not (into and into[-1].name == name):
                    into.append(el)
                elif not heading:
                    into[-1] = el
            kids = e.GetCachedChildren()
            if kids:
                stack += [
                    (kids.GetElement(i), in_page)
                    for i in range(kids.Length - 1, -1, -1)
                ]
    except Exception:  # noqa: BLE001 - partial tree is better than crashing mid-close
        pass
    els = web + els
    if not unnamed:
        _CACHE[hwnd] = (now, els)
    return els


def _texts(win: Any, limit: int = 15) -> list[str]:
    """Short visible TextControl strings in *win* (skips Chrome_WidgetWin_1 pages)."""
    import uiautomation as auto

    if win.ClassName == "Chrome_WidgetWin_1":
        return []
    out: list[str] = []
    for n, (c, _depth) in enumerate(auto.WalkControl(win, maxDepth=15)):
        if n > 400 or len(out) >= limit:
            break
        name = (c.Name or "").strip()
        if (
            c.ControlTypeName == "TextControl"
            and len(name) <= 120
            and any(ch.isalnum() for ch in name)
            and name not in out
        ):
            out.append(name)
    return out


def _elements(win: Any, limit: int = 120) -> list[_El]:
    return _snapshot(win, fresh=True)[:limit]


_SHOWN: dict[int, list[_El]] = {}


def _numbered(win: Any, n: Any) -> tuple[_El | None, str]:
    """Item #n as last shown, re-read now; refused if stale or missing."""
    shown = _SHOWN.get(win.NativeWindowHandle) or []
    if not isinstance(n, int) or not 1 <= n <= len(shown):
        return (
            None,
            f"There is no item #{n}. Call desktop_elements to see the numbered list.",
        )
    was = shown[n - 1]
    now = next(
        (
            e
            for e in _snapshot(win, fresh=True)
            if (e.name, e.type) == (was.name, was.type)
            and abs(e.x - was.x) <= 12
            and abs(e.y - was.y) <= 12
        ),
        None,
    )
    if now is None:
        return None, (
            f'#{n} "{was.name}" is no longer there: the page changed. '
            "Call desktop_elements again and use the new numbers."
        )
    return now, ""


def shown_name(app: str, n: Any) -> str:
    """Return the name of item #n as last listed for *app*."""
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        win = _window(app)
        shown = _SHOWN.get(win.NativeWindowHandle, []) if win else []
    return shown[n - 1].name if isinstance(n, int) and 1 <= n <= len(shown) else ""


def _find(win: Any, name: str) -> _El | None:
    want = name.lower().strip()
    for fresh in (False, True):
        exact = partial = None
        for el in _snapshot(win, fresh=fresh):
            label = el.name.lower().strip()
            if label == want:
                exact = el
                break
            if want in label and (partial is None or len(label) < len(partial.name)):
                partial = el
        if exact or (partial and fresh):
            return exact or partial
    return None


def _dialogs(win: Any) -> set[str]:
    """Names of child WindowControls open over *win* (file pickers, prompts)."""
    try:
        return {c.Name for c in win.GetChildren() if c.ControlTypeName == "WindowControl"}
    except Exception:  # noqa: BLE001
        return set()


# -- set-of-marks vision fallback --------------------------------------------------

_POINT_PROMPT = (
    "Small numbered red tags mark the clickable things in this screenshot of a window. "
    'Which tag number is on: "{t}"? Reply with only the number, or NONE if it isn\'t there.'
)


def _locate(win: Any, target: str) -> tuple[int, int] | None:
    """Locate a described target by drawing numbered red tags on up to 150 clickable
    controls and asking vision_gateway.locate_tag() which tag matches.

    Refuses to screenshot if any password field is visible in *win*.
    """
    from PIL import ImageDraw, ImageFont, ImageGrab

    import vision_gateway

    # Password guard for direct callers of _locate() as well as _point().
    if any(e.password for e in _snapshot(win, fresh=True)):
        return None

    r = win.BoundingRectangle
    sw, sh = _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)
    box = (max(r.left, 0), max(r.top, 0), min(r.right, sw), min(r.bottom, sh))
    if box[2] <= box[0] or box[3] <= box[1]:
        return None

    marks = [
        e for e in _snapshot(win, fresh=True, unnamed=True) if e.type != "Heading"
    ][:150]
    if not marks:
        return None

    focus(win.NativeWindowHandle)
    CURSOR["hidden"] = True
    time.sleep(0.3)
    try:
        img = ImageGrab.grab(bbox=box).convert("RGB")
    finally:
        CURSOR["hidden"] = False

    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=15)
    for n, e in enumerate(marks, 1):
        x = max(0, min(img.width - 20, e.x - e.w // 2 - box[0]))
        y = max(0, min(img.height - 16, e.y - e.h // 2 - box[1]))
        tw = draw.textlength(str(n), font=font)
        draw.rectangle((x, y, x + tw + 4, y + 16), fill=(220, 0, 0))
        draw.text((x + 2, y), str(n), fill="white", font=font)

    k = min(1.0, 1600 / img.width)
    if k < 1:
        img = img.resize((round(img.width * k), round(img.height * k)))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=85)
    img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    said = vision_gateway.locate_tag(
        img_b64,
        _POINT_PROMPT.format(t=target),
        prefer="gemini-2.5-flash",
    )
    m = re.search(r"\d+", said or "")
    if not m or not 1 <= int(m[0]) <= len(marks):
        return None
    hit = marks[int(m[0]) - 1]
    return hit.x, hit.y


def _point(win: Any, app: str, args: dict[str, Any]) -> Any:
    """Find a described target by sight and click it (gated if target looks risky)."""
    target = str(args.get("target", "")).strip()[:200]
    if not target:
        return "Say what to click."
    if any(e.password for e in _snapshot(win, fresh=True)):
        return "A password field is on screen, so I won't send a picture of it. Click it yourself."
    at = _locate(win, target)
    if at is None:
        return f'I looked but couldn\'t see "{target}" in {win.Name}.'
    payload = {
        "name": target,
        "app": app,
        "at": list(at),
        "double": bool(args.get("double")),
        "right": bool(args.get("right")),
    }
    if _RISKY.search(target):
        return {
            "confirm": (
                f'I\'m about to click "{target}" in {win.Name}. That may delete, send, buy, '
                "install or change something. Say yes to click it, or cancel."
            ),
            "action": "click",
            "args": payload,
        }
    return execute("click", payload)


# -- safety helpers ----------------------------------------------------------------


def _enter_sends(win: Any) -> str:
    """Return reason if pressing Enter in the focused control could send/submit, else ''."""
    import uiautomation as auto

    f = auto.GetFocusedControl()
    if f is None or f.ControlTypeName not in ("EditControl", "DocumentControl"):
        return ""
    name = (f.Name or "").strip()
    if _SEARCH_BOX.search(name):
        return ""
    if win.ClassName == "Chrome_WidgetWin_1":
        if f.ControlTypeName == "DocumentControl" and name and name in (win.Name or ""):
            return ""
        return f'the text box "{name[:40]}"' if name else "this text box"
    send = next(
        (
            e.name
            for e in _snapshot(win)
            if e.type not in _TEXT_BOXES and _OUTBOUND.search(e.name)
        ),
        "",
    )
    return f'the "{send[:40]}" button' if send else ""


# -- tool entry points -------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str = "") -> Any:
    """Dispatch a desktop_* tool call with UIA safety guards and confirmation gates."""
    del said  # kept for signature parity with OpenUltron
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        app = str(args.get("app", "") or "")
        if name == "desktop_keys":
            combo = str(args.get("keys", "")).strip().lower().replace(" ", "")
            if _risky_combo(combo):
                return {
                    "confirm": (
                        f"I'm about to press {combo} in {app or 'the active window'}. "
                        "That can close or delete things. Say yes to press it, or cancel."
                    ),
                    "action": "keys",
                    "args": {"keys": combo, "app": app},
                }
            if combo in _SUBMIT_KEYS:
                win = _window(app)
                why = _enter_sends(win) if win is not None else ""
                if why:
                    return {
                        "confirm": (
                            f"I'm about to press {combo} in {win.Name}. With {why} "
                            "there, that may send, post or submit what's typed. Say yes to "
                            "press it, or cancel."
                        ),
                        "action": "keys",
                        "args": {"keys": combo, "app": app},
                    }
            return execute("keys", {"keys": combo, "app": app})

        win = _window(app)
        if win is None:
            return f"I can't see a window for {app}. Is it open?"

        if name == "desktop_elements":
            shown = _SHOWN[win.NativeWindowHandle] = _elements(win)
            items = [f"#{i} {e.type} {e.name[:60]}" for i, e in enumerate(shown, 1)]
            page: dict[str, Any] = {"window": win.Name, "elements": items}
            if texts := _texts(win):
                page["text"] = texts
            return {"page": page}

        if name == "desktop_click":
            if args.get("id") is not None:
                ctrl, why = _numbered(win, args["id"])
                if ctrl is None:
                    return why
                target = ctrl.name
            else:
                target = str(args.get("name", "")).strip()[:100]
                ctrl = _find(win, target) if target else None
            if ctrl is None:
                return (
                    f'I couldn\'t find "{target}" in {win.Name}. Try desktop_elements to see '
                    "what's there, or desktop_point to find it by sight."
                )
            payload = {
                "name": ctrl.name,
                "app": app,
                "double": bool(args.get("double")),
                "right": bool(args.get("right")),
            }
            if ctrl.type not in _TEXT_BOXES and _RISKY.search(ctrl.name or target):
                return {
                    "confirm": (
                        f'I\'m about to click "{ctrl.name}" in {win.Name}. That may delete, '
                        "send, buy, install or change something. Say yes to click it, or cancel."
                    ),
                    "action": "click",
                    "args": payload,
                }
            aim(ctrl)
            return execute("click", {**payload, "at": [ctrl.x, ctrl.y]})

        if name == "desktop_point":
            return _point(win, app, args)

        if name == "desktop_type":
            text = str(args.get("text", ""))[:2000]
            field = str(args.get("field", "") or "").strip()
            if _SENSITIVE_FIELD.search(field):
                return "I don't type passwords, PINs, codes or card numbers. Please type that yourself."
            ctrl: _El | None = None
            if args.get("id") is not None:
                ctrl, why = _numbered(win, args["id"])
                if ctrl is None:
                    return why
                field = ctrl.name or field
                if _SENSITIVE_FIELD.search(field):
                    return "I don't type passwords, PINs, codes or card numbers. Please type that yourself."
            elif field:
                ctrl = _find(win, field)
                if ctrl is None:
                    return f"I couldn't find a field called {field} in {win.Name}."
            if ctrl is not None:
                if ctrl.password:
                    return "That's a password field, so I won't type into it. Please type it yourself."
                focus(win.NativeWindowHandle)
                aim(ctrl)
                click_at(ctrl.x, ctrl.y)
            elif not focus(win.NativeWindowHandle):
                return f"Windows wouldn't let me focus {win.Name}."
            focused = auto.GetFocusedControl()
            if focused is not None and getattr(focused, "IsPassword", False):
                return "The focused field is a password field, so I won't type into it."
            if GLIDE and ctrl is None and focused is not None:
                r = focused.BoundingRectangle
                if r.right > r.left:
                    el = _El(
                        "",
                        "",
                        (r.left + r.right) // 2,
                        (r.top + r.bottom) // 2,
                        False,
                        r.right - r.left,
                        r.bottom - r.top,
                    )
                    aim(el)
                    _glide(el.x, el.y)
            newline = "shift+enter" if "\n" in text and _enter_sends(win) else "enter"
            type_text(text, newline=newline)
            return f"Typed into {field or win.Name}."

    return f"Unknown desktop tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Execute a previously approved/safe desktop action ('keys' or 'click')."""
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        win = _window(args.get("app", ""))
        if action == "keys":
            if win is not None and not focus(win.NativeWindowHandle):
                return f"Windows wouldn't let me focus {win.Name}."
            press(args["keys"])
            return f"Pressed {args['keys']}" + (f" in {win.Name}." if win is not None else ".")
        if action == "click":
            if win is None:
                return "That window is gone."
            if args.get("at"):
                ctrl = _El(args["name"], "", *args["at"], False)
            else:
                ctrl = _find(win, args["name"])
            if ctrl is None:
                return f'"{args["name"]}" is no longer there.'
            before = [] if GLIDE else [e.name for e in _snapshot(win)]
            dialogs = _dialogs(win)
            focus(win.NativeWindowHandle)
            click_at(
                ctrl.x,
                ctrl.y,
                double=args.get("double", False),
                right=args.get("right", False),
            )
            changed = False
            for _ in range(0 if GLIDE else 5):
                time.sleep(0.5)
                changed = [e.name for e in _snapshot(win, fresh=True)] != before
                if changed:
                    break
            new = _dialogs(win) - dialogs
            if new:
                return (
                    f'Clicked "{ctrl.name}"; a window "{sorted(new)[0]}" opened over the page. '
                    "If the user didn't ask for that, close it with desktop_keys esc."
                )
            if GLIDE:
                return f'Clicked "{ctrl.name}" in {win.Name}.'
            return f'Clicked "{ctrl.name}" in {win.Name}' + (
                "; the page changed. If that was all the user asked, stop and say so."
                if changed
                else ", but nothing on the page changed."
            )
    return f"Unknown desktop action {action}"


# -- scrolling & ordinal result picking --------------------------------------------

_NAV_EXACT = {
    "skip to content",
    "skip navigation",
    "home",
    "shorts",
    "subscriptions",
    "you",
    "history",
    "playlists",
    "your videos",
    "watch later",
    "liked videos",
    "downloads",
    "explore",
    "trending",
    "shopping",
    "music",
    "movies",
    "movies & tv",
    "live",
    "gaming",
    "news",
    "sports",
    "courses",
    "podcasts",
    "learning",
    "fashion & beauty",
    "settings",
    "report history",
    "help",
    "send feedback",
    "sign in",
    "log in",
    "create",
    "notifications",
    "search",
    "search with your voice",
    "clear search query",
    "back",
    "forward",
    "reload",
    "guide",
    "menu",
    "youtube home",
    "youtube",
    "youtube premium",
    "youtube music",
    "youtube kids",
    "youtube studio",
    "filters",
    "all",
    "videos",
    "unwatched",
    "watched",
    "recently uploaded",
    "new to you",
    "mixes",
    "show more",
    "show less",
    "bookmark this tab",
    "view site information",
    "minimize",
    "maximize",
    "restore",
    "close",
    "new tab",
    "open navigation menu",
    "more actions",
    "action menu",
    "share",
    "save",
    "subscribe",
    "subscribed",
    "library",
    "account menu",
    "avatar image",
    "try again",
    "dismiss",
    "got it",
    "accept all",
    "reject all",
    "about",
    "press",
    "copyright",
    "contact us",
    "creators",
    "advertise",
    "developers",
    "terms",
    "privacy",
    "policy & safety",
    "how youtube works",
    "test new features",
    "verified",
    "official artist channel",
    "add to queue",
    "now playing",
    "play",
    "pause",
    "next",
    "previous",
    "speed dial",
    "new tab page",
    "bookmarks",
    "bookmarks bar",
    "bookmark manager",
    "other bookmarks",
}

_NAV_SKIP_RE = re.compile(
    r"^(?:"
    r"skip\s+to|go\s+to|back\s+to|jump\s+to|"
    r"\d+:\d+(?::\d+)?$|"  # bare timestamps like 3:45
    r"[\d,.]+\s*[kmb]?\s*views?$|"  # bare view counts
    r"\d+\s*(?:sec|min|hour|day|week|month|year)s?\s+ago$|"
    r"@[a-z0-9_.-]+$|"  # @channel handles
    r"(?:4k|hd|cc|new|live|shorts|ad|sponsored)$|"
    r"bookmarks?(?:\s+(?:bar|manager|menu))?$|"
    r".*\bspeed\s*dial\b.*|"
    r".*\bfvd\b.*|"
    r".*\bnew\s+tab\s+page\b.*|"
    r".*aria\s*[—-]\s*command\s*center.*|"
    r".*127\.0\.0\.1:8787.*"
    r")",
    re.I,
)


def _normalize_hint(hint: str) -> str:
    raw = (hint or "").strip().lower()
    raw = re.sub(r"^https?://", "", raw).removeprefix("www.")
    raw = raw.split("/", 1)[0].split(".", 1)[0].strip()
    return raw


def focus_tab_or_app(hint: str) -> int | None:
    """Find a browser tab matching *hint* (e.g. 'youtube'), focus & click it, and return HWND.

    Returns None if no matching tab is found. Never switches onto Aria's own Command Center tab.
    """
    stem = _normalize_hint(hint)
    if len(stem) < 2:
        return None
    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        for hwnd in _windows(_BROWSERS):
            try:
                win = auto.ControlFromHandle(hwnd)
            except Exception:  # noqa: BLE001
                continue
            win_title = (win.Name or "").strip()
            # If this browser window is already displaying the target tab, just focus it.
            if stem in win_title.lower() and not _is_our_title(win_title):
                focus(hwnd)
                _CACHE.pop(hwnd, None)
                return hwnd
            for e in _snapshot(win, fresh=True):
                if e.type == "TabItem" and stem in e.name.lower() and not _is_our_title(e.name):
                    focus(hwnd)
                    click_at(e.x, e.y)
                    time.sleep(0.35)
                    _CACHE.pop(hwnd, None)
                    return hwnd
    return None


def minimize_all() -> str:
    """Minimize all windows (Win+D) using real Win32 key events."""
    VK_LWIN = 0x5B
    VK_D = 0x44
    KEYEVENTF_KEYUP = 0x0002
    _user32.keybd_event(VK_LWIN, 0, 0, 0)
    _user32.keybd_event(VK_D, 0, 0, 0)
    time.sleep(0.03)
    _user32.keybd_event(VK_D, 0, KEYEVENTF_KEYUP, 0)
    _user32.keybd_event(VK_LWIN, 0, KEYEVENTF_KEYUP, 0)
    return "Minimized all windows."


def close_tab_matching(hint: str) -> str:
    """Switch to the browser tab matching *hint* (e.g. 'youtube') and close it with Ctrl+W.

    Refuses to close Aria's own Command Center tab.
    """
    raw_low = (hint or "").strip().lower()
    stem = _normalize_hint(hint)
    if not raw_low:
        return "Tell me which tab to close."
    if any(s in raw_low or s in stem for s in ("aria", "command center", "127.0.0.1", "localhost:8787")):
        return "Won't close Aria's own Command Center tab."
    import uiautomation as auto

    hwnd = focus_tab_or_app(hint)
    if hwnd is None:
        return f'I couldn\'t find an open "{hint}" tab to close.'
    with auto.UIAutomationInitializerInThread():
        win = auto.ControlFromHandle(hwnd)
        title = (win.Name or "") if win is not None else ""
        if _is_our_title(title):
            return "Refused to close Aria's own Command Center tab."
        focus(hwnd)
        press("ctrl+w")
        _CACHE.pop(hwnd, None)
    return f'Closed the "{hint}" tab.'


def close_other_tabs(keep_hint: str = "aria") -> str:
    """List open non-matching browser tabs and refuse to mass-close them without confirmation."""
    import uiautomation as auto

    keep = _normalize_hint(keep_hint) or "aria"
    other_tabs: list[str] = []
    with auto.UIAutomationInitializerInThread():
        for hwnd in _windows(_BROWSERS):
            try:
                win = auto.ControlFromHandle(hwnd)
                for e in _snapshot(win, fresh=True):
                    if e.type == "TabItem":
                        tname = (e.name or "").strip()
                        if tname and keep not in tname.lower() and not _is_our_title(tname):
                            if tname not in other_tabs:
                                other_tabs.append(tname)
            except Exception:  # noqa: BLE001
                continue
    if not other_tabs:
        return "No other browser tabs found to close."
    sample = ", ".join(t[:40] for t in other_tabs[:5])
    return (
        f"Found {len(other_tabs)} other tab(s) ({sample}). "
        "Close a specific tab by name (e.g. 'close youtube') so I don't drop unsaved work."
    )


def scroll_active(
    direction: str = "down",
    amount: int = 6,
    app: str = "",
    tab_hint: str = "",
) -> str:
    """Scroll the target (or active non-Aria) window with real Win32 mouse wheel.

    If *tab_hint* is provided (e.g. 'youtube'), switches to that browser tab first.
    Never scrolls Aria's own Command Center tab. Falls back to PageUp/PageDown if needed.
    """
    import uiautomation as auto

    d = str(direction or "down").strip().lower()
    if d in {"up", "pageup", "page_up", "scroll_up", "prev", "back"}:
        dir_norm = "up"
        sign = 1
        fallback_key = "pageup"
    else:
        dir_norm = "down"
        sign = -1
        fallback_key = "pagedown"

    notches = max(1, min(20, int(amount) if isinstance(amount, (int, float)) else 6))

    with auto.UIAutomationInitializerInThread():
        if tab_hint:
            hwnd_tab = focus_tab_or_app(tab_hint)
            if hwnd_tab is None:
                return f'I couldn\'t find an open "{tab_hint}" tab to scroll.'
            win = auto.ControlFromHandle(hwnd_tab)
        else:
            win = _window(app)
        if win is None:
            return f"I can't see a window for {app or 'the active app'} to scroll."
        hwnd = win.NativeWindowHandle
        win_name = (win.Name or "").strip() or "active window"
        if _is_our_title(win_name):
            return (
                "Won't scroll Aria's Command Center tab. "
                "Open or switch to the target page (e.g. YouTube) and try again."
            )
        focus(hwnd)

        wheeled = False
        try:
            r = win.BoundingRectangle
            sw, sh = _user32.GetSystemMetrics(0), _user32.GetSystemMetrics(1)
            left, top = max(0, r.left), max(0, r.top)
            right, bottom = min(sw, r.right), min(sh, r.bottom)
            if right - left > 80 and bottom - top > 120:
                cx = (left + right) // 2
                cy = top + int((bottom - top) * 0.55)
                _user32.SetCursorPos(cx, cy)
                time.sleep(0.03)
                MOUSEEVENTF_WHEEL = 0x0800
                WHEEL_DELTA = 120
                for _ in range(notches):
                    _user32.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, sign * WHEEL_DELTA, 0)
                    time.sleep(0.025)
                wheeled = True
        except Exception:  # noqa: BLE001
            wheeled = False

        if not wheeled:
            press(fallback_key)

        _CACHE.pop(hwnd, None)
        return f"Scrolled {dir_norm} in {win_name}."


def filter_result_elements(
    els: list[_El],
    *,
    win_box: tuple[int, int, int, int] | None = None,
    browser: bool = False,
) -> list[_El]:
    """Filter UIA controls down to likely search/video result links in page order.

    Skips browser chrome, YouTube navigation/sidebar buttons, short labels,
    bare timestamps/view counts, @handles, and duplicate titles.
    """
    candidates: list[_El] = []
    seen_names: set[str] = set()

    left = top = right = bottom = 0
    if win_box is not None:
        left, top, right, bottom = win_box
    win_w = max(0, right - left)
    win_h = max(0, bottom - top)

    for el in els:
        if el.type != "Hyperlink":
            continue
        name = (el.name or "").strip()
        if len(name) < 4:
            continue
        low = re.sub(r"\s+", " ", name.lower()).strip()
        if low in _NAV_EXACT or _NAV_SKIP_RE.match(low):
            continue
        if not any(ch.isalnum() for ch in name):
            continue
        if win_box is not None and browser:
            # Skip top browser toolbar / tab bar and narrow desktop left nav sidebar
            if win_h >= 400 and el.y < top + 95:
                continue
            # Skip YouTube's expanded left sidebar (Subscriptions, etc. are ~240px wide).
            if win_w >= 1000 and el.x < left + 260:
                continue
            # Also skip the top search bar / filter chips strip.
            if win_h >= 400 and el.y < top + 140:
                continue
        if low in seen_names:
            continue
        seen_names.add(low)
        candidates.append(el)

    return candidates


def click_ordinal_result(n: int, app: str = "", tab_hint: str = "") -> str | dict[str, Any]:
    """Click the *n*-th (1-based) non-nav search/video result hyperlink in a window.

    If *tab_hint* is provided (e.g. 'youtube'), switches to that browser tab first.
    Never clicks inside Aria's own Command Center tab.
    """
    try:
        idx = int(n)
    except (TypeError, ValueError):
        return f"Invalid result number: {n!r}."
    if idx < 1:
        return "Result number must be at least 1."

    import uiautomation as auto

    with auto.UIAutomationInitializerInThread():
        if tab_hint:
            hwnd_tab = focus_tab_or_app(tab_hint)
            if hwnd_tab is None:
                return f'I couldn\'t find an open "{tab_hint}" tab to click result #{idx}.'
            win = auto.ControlFromHandle(hwnd_tab)
        else:
            win = _window(app)
        if win is None:
            return f"I can't see a window for {app or 'the active app'}."
        win_name = (win.Name or "").strip()
        if _is_our_title(win_name):
            return (
                "Won't click inside Aria's Command Center tab. "
                "Open or switch to YouTube / a search page first."
            )
        r = win.BoundingRectangle
        win_box = (r.left, r.top, r.right, r.bottom) if r.right > r.left else None
        browser = win.ClassName == "Chrome_WidgetWin_1"
        els = _snapshot(win, fresh=True)
        results = filter_result_elements(els, win_box=win_box, browser=browser)
        if not results:
            return f"No clickable video or search results found in {win_name}."
        if idx > len(results):
            return f"Only found {len(results)} result(s) in {win_name}."
        target = results[idx - 1]
        if _RISKY.search(target.name):
            return {
                "confirm": (
                    f'I\'m about to click "{target.name[:60]}" in {win_name}. '
                    "That may delete, send, buy, install or change something. Say yes to click it, or cancel."
                ),
                "action": "click",
                "args": {"name": target.name, "app": app, "double": False, "right": False},
            }
        focus(win.NativeWindowHandle)
        aim(target)
        click_at(target.x, target.y)
        _CACHE.pop(win.NativeWindowHandle, None)
        return f'Clicked result #{idx}: "{target.name[:80]}" in {win_name}.'


if __name__ == "__main__":  # read-only self-test
    import uiautomation as auto

    # Safety checks (no input sent)
    assert _risky_combo("alt+f4")
    assert _risky_combo("f4+Alt")
    assert _risky_combo("control+w")
    assert _risky_combo("shift+del")
    assert not _risky_combo("ctrl+s")
    assert not _risky_combo("ctrl+shift+i")
    assert _RISKY.search("Delete item")
    assert _RISKY.search("Send")
    assert _RISKY.search("Buy now")
    assert _RISKY.search("Install")
    assert _RISKY.search("Close tab")
    assert not _RISKY.search("Search")
    assert not _RISKY.search("Play")
    assert _SENSITIVE_FIELD.search("Password")
    assert _SENSITIVE_FIELD.search("OTP code")
    assert _flight((0, 0), (100, 50), 0.0) == (0.0, 0.0)
    assert _flight((0, 0), (100, 50), 1.0) == (100.0, 50.0)
    print(f"sizeof(_INPUT): {ctypes.sizeof(_INPUT)}")
    print("safety checks: OK")

    with auto.UIAutomationInitializerInThread():
        win = _window("")
        if win is not None:
            t0 = time.perf_counter()
            els = _snapshot(win, fresh=True)
            t1 = time.perf_counter()
            els_cached = _snapshot(win, fresh=False)
            t2 = time.perf_counter()
            texts = _texts(win, limit=5)
            print(f"active window: {win.Name!r} (class={win.ClassName!r})")
            print(f"snapshot fresh: {len(els)} els in {(t1 - t0)*1000:.1f} ms")
            print(f"snapshot cached: {len(els_cached)} els in {(t2 - t1)*1000:.3f} ms")
            print("sample elements:", [f"{e.type}:{e.name[:30]}" for e in els[:10]])
            print("sample texts:", texts)
        else:
            print("active window: None (non-interactive session)")
