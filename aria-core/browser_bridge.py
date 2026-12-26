"""Background browser bridge for Project Aria (CDP-first: Brave CDP → Opera CDP → Win32).

Modes:
  1. "cdp":   Connects to Brave on 127.0.0.1:9222 if HTTP CDP is live, else
              auto-starts/reuses ONE dedicated background Opera CDP window on
              127.0.0.1:9223 (isolated profile, zero conflict with Brave/Telegram
              Web). Opens/closes tabs, scans DOM, clicks, scrolls, plays video,
              and captures fully hidden tabs without stealing focus.
  2. "win32": Fallback only when no CDP browser is available. Uses Win32
              PrintWindow (PW_RENDERFULLCONTENT=2) and UIA without
              SetForegroundWindow. Never silently screenshots a wrong active tab.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import io
import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path
from typing import Any

import psutil
import requests
import uiautomation as auto
import websockets
import win32con
import win32gui
import win32process
import win32ui
from PIL import Image, ImageDraw, ImageFont

CDP_BRAVE_BASE = "http://127.0.0.1:9222"
CDP_OPERA_PORT = 9223
CDP_OPERA_BASE = f"http://127.0.0.1:{CDP_OPERA_PORT}"
CDP_BASE = CDP_OPERA_BASE
SANDBOX_DIR = Path(r"D:\Project Aria\aria-sandbox")
OPERA_PROFILE_DIR = SANDBOX_DIR / "opera_profile"
YT_SHOT = SANDBOX_DIR / "yt_results.png"
GOOGLE_SHOT = SANDBOX_DIR / "google_results.png"
TAB_SHOT = SANDBOX_DIR / "tab_shot.png"

PW_RENDERFULLCONTENT = 2
CDP_HINT = (
    "Launch Brave with --remote-debugging-port=9222 or install Opera so Aria can "
    "control and screenshot hidden background tabs without stealing focus."
)

# Matches desktop_control._RISKY style destructive/outbound actions.
# Note: explicit tab closing uses close_tab() directly rather than click_target().
_RISKY = re.compile(
    r"\b(delete|remove|erase|format|uninstall|install|send|post|publish|submit|"
    r"buy|pay|purchase|order|transfer|empty recycle|reset|sign out|log ?out|"
    r"shut ?down|restart|turn off|allow|grant|accept|agree)\b",
    re.I,
)

_TAB_SUFFIX_RE = re.compile(
    r"\s*-\s*(?:High memory usage|Memory usage|Inactive tab|Audio playing|"
    r"Tab muted|Picture-in-picture).*$",
    re.I,
)

_BRAVE_PATHS = [
    Path(r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"),
    Path(r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe"),
    Path(os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe")),
]

_OPERA_PATHS = [
    Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Opera\opera.exe")),
    Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Opera GX\opera.exe")),
    Path(r"C:\Program Files\Opera\opera.exe"),
    Path(r"C:\Program Files (x86)\Opera\opera.exe"),
    Path(r"C:\Program Files\Opera GX\opera.exe"),
]

_ACTIVE_CDP_BASE: str = ""
_ACTIVE_CDP_BROWSER: str = ""
_LAST_TARGET_ID: str = ""
_LAST_CAPTURED_ID: str = ""

# Last scanned video/element metadata for ordinal clicks (tab_key -> items)
_LAST_VIDEOS: dict[str, list[dict[str, Any]]] = {}
_LAST_ELEMENTS: dict[str, list[dict[str, Any]]] = {}

_user32 = ctypes.windll.user32


# ─── Small helpers ──────────────────────────────────────────────────────────

@contextlib.contextmanager
def _uia_ctx():
    """Initialize COM/UIA safely even when called from worker threads."""
    init = auto.UIAutomationInitializerInThread()
    try:
        yield
    finally:
        del init


def _find_brave_exe() -> str | None:
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            if (proc.info["name"] or "").lower() == "brave.exe" and proc.info["exe"]:
                return proc.info["exe"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for p in _BRAVE_PATHS:
        if p.exists():
            return str(p)
    return None


def _clean_tab_title(title: str) -> str:
    return _TAB_SUFFIX_RE.sub("", (title or "").strip()).strip()


def _is_youtube(text: str) -> bool:
    t = (text or "").lower()
    return "youtube" in t or t in {"yt", "youtube.com"}


def _is_google(text: str) -> bool:
    t = (text or "").lower()
    return "google" in t


def _is_telegram(text: str) -> bool:
    return "telegram" in (text or "").lower()


def _matches_hint(hint: str, *haystacks: str) -> bool:
    h = (hint or "").strip().lower()
    if not h:
        return True
    aliases = [h]
    if h in {"yt", "you tube"}:
        aliases.append("youtube")
    elif h in {"tg", "telegram web"}:
        aliases.append("telegram")
    elif h in {"g", "search"}:
        aliases.append("google")
    joined = " ".join((x or "").lower() for x in haystacks)
    return any(a in joined for a in aliases)


def _is_risky(text: str) -> bool:
    return bool(text and _RISKY.search(text.strip()))


def _save_image(img: Image.Image, path: Path) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG")
    return str(path)


def _is_blank_image(img: Image.Image) -> bool:
    extrema = img.convert("RGB").getextrema()
    return all(lo == hi for lo, hi in extrema)


def _load_font(size: int) -> ImageFont.ImageFont:
    for name in ("arialbd.ttf", "segoeuib.ttf", "arial.ttf", "DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _draw_badges(img: Image.Image, items: list[dict[str, Any]], vw: float = 0, vh: float = 0) -> Image.Image:
    """Draw numbered red badges on REAL bounding rects only (never blind guesses)."""
    if not items:
        return img
    out = img.copy()
    draw = ImageDraw.Draw(out)
    sx = (out.width / vw) if vw and vw > 0 else 1.0
    sy = (out.height / vh) if vh and vh > 0 else 1.0
    radius = max(13, min(20, int(min(out.width, out.height) * 0.018)))
    font = _load_font(int(radius * 1.15))

    for idx, item in enumerate(items, start=1):
        r = item.get("rect")
        if not r:
            continue
        x = float(r["x"]) * sx
        y = float(r["y"]) * sy
        w = float(r["w"]) * sx
        h = float(r["h"]) * sy
        if w < 20 or h < 20:
            continue
        if x + w < 4 or y + h < 4 or x > out.width - 4 or y > out.height - 4:
            continue
        x1, y1 = max(2, int(x)), max(2, int(y))
        x2, y2 = min(out.width - 2, int(x + w)), min(out.height - 2, int(y + h))
        draw.rectangle([x1, y1, x2, y2], outline=(230, 40, 40), width=3)
        bx, by = x1 + radius + 4, y1 + radius + 4
        if bx + radius > out.width - 2:
            bx = out.width - radius - 2
        if by + radius > out.height - 2:
            by = out.height - radius - 2
        draw.ellipse(
            [bx - radius, by - radius, bx + radius, by + radius],
            fill=(220, 32, 32),
            outline=(255, 255, 255),
            width=2,
        )
        label = str(item.get("id") or idx)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text((bx - tw / 2, by - th / 2 - bbox[1]), label, fill=(255, 255, 255), font=font)
    return out


# ─── CDP backend (zero focus steal even for hidden tabs) ───────────────────

def _find_opera_exe() -> str | None:
    for proc in psutil.process_iter(["name", "exe"]):
        try:
            if (proc.info["name"] or "").lower() == "opera.exe" and proc.info["exe"]:
                return proc.info["exe"]
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    for p in _OPERA_PATHS:
        if p.exists():
            return str(p)
    return None


def _cdp_list_at(base_url: str, timeout: float = 0.5) -> list[dict[str, Any]] | None:
    try:
        r = requests.get(f"{base_url}/json/list", timeout=timeout)
        if r.status_code != 200:
            return None
        data = r.json()
        if not isinstance(data, list):
            return None
        return [t for t in data if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
    except Exception:
        return None


def _cdp_version_ws(base_url: str, timeout: float = 0.5) -> str | None:
    try:
        r = requests.get(f"{base_url}/json/version", timeout=timeout)
        if r.status_code != 200:
            return None
        data = r.json()
        return data.get("webSocketDebuggerUrl") if isinstance(data, dict) else None
    except Exception:
        return None


def _restore_focus(hwnd: int) -> None:
    if not hwnd:
        return
    try:
        if win32gui.IsWindow(hwnd) and win32gui.GetForegroundWindow() != hwnd:
            win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _ensure_opera_cdp(initial_url: str = "about:blank", timeout: float = 10.0) -> list[dict[str, Any]] | None:
    """Ensure the single dedicated background Opera CDP instance is running."""
    global _ACTIVE_CDP_BASE, _ACTIVE_CDP_BROWSER
    existing = _cdp_list_at(CDP_OPERA_BASE)
    if existing is not None:
        _ACTIVE_CDP_BASE = CDP_OPERA_BASE
        _ACTIVE_CDP_BROWSER = "opera"
        return existing

    opera = _find_opera_exe()
    if not opera:
        return None

    OPERA_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    # Clear crashed/stale tab restore files in Aria's isolated profile only (keeps cookies/logins).
    sessions_dir = OPERA_PROFILE_DIR / "Default" / "Sessions"
    if sessions_dir.is_dir():
        for sf in sessions_dir.iterdir():
            try:
                if sf.is_file():
                    sf.unlink()
            except OSError:
                pass
    for old in (OPERA_PROFILE_DIR / "Default" / "Current Session", OPERA_PROFILE_DIR / "Default" / "Last Session"):
        try:
            if old.is_file():
                old.unlink()
        except OSError:
            pass

    fg_before = win32gui.GetForegroundWindow()
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = win32con.SW_SHOWNOACTIVATE
    try:
        subprocess.Popen(
            [
                opera,
                f"--remote-debugging-port={CDP_OPERA_PORT}",
                f"--user-data-dir={OPERA_PROFILE_DIR}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
                "--autoplay-policy=no-user-gesture-required",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--disable-features=CalculateNativeWinOcclusion",
                initial_url,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=si,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    except Exception:
        return None

    def _push_opera_behind():
        try:
            def _cb(hwnd, _):
                if win32gui.IsWindowVisible(hwnd) and _proc_name(hwnd) == "opera.exe":
                    win32gui.SetWindowPos(
                        hwnd,
                        win32con.HWND_BOTTOM,
                        0, 0, 0, 0,
                        win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE,
                    )
            win32gui.EnumWindows(_cb, None)
        except Exception:
            pass
        _restore_focus(fg_before)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        targets = _cdp_list_at(CDP_OPERA_BASE, timeout=0.6)
        if targets:
            _ACTIVE_CDP_BASE = CDP_OPERA_BASE
            _ACTIVE_CDP_BROWSER = "opera"
            _push_opera_behind()
            return targets
        time.sleep(0.25)
    _push_opera_behind()
    return None


def _cdp_list_targets(timeout: float = 0.5, *, auto_launch: bool = False) -> list[dict[str, Any]] | None:
    """Return page targets from live HTTP CDP (Brave 9222 → Opera 9223), optionally launching Opera."""
    global _ACTIVE_CDP_BASE, _ACTIVE_CDP_BROWSER
    for base, name in ((CDP_BRAVE_BASE, "brave"), (CDP_OPERA_BASE, "opera")):
        targets = _cdp_list_at(base, timeout=timeout)
        if targets is not None:
            _ACTIVE_CDP_BASE = base
            _ACTIVE_CDP_BROWSER = name
            return targets
    if auto_launch:
        return _ensure_opera_cdp()
    return None


def _cdp_browser_ws(timeout: float = 0.6) -> str | None:
    bases = [b for b in (_ACTIVE_CDP_BASE, CDP_OPERA_BASE, CDP_BRAVE_BASE) if b]
    seen: set[str] = set()
    for base in bases:
        if base in seen:
            continue
        seen.add(base)
        ws = _cdp_version_ws(base, timeout=timeout)
        if ws:
            return ws
    return None


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Already inside an event loop (e.g. caller forgot executor): run in a dedicated thread.
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _cdp_call_async(ws_url: str, commands: list[tuple[str, dict[str, Any]]], timeout: float = 10.0) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    async with websockets.connect(ws_url, max_size=32 * 1024 * 1024, open_timeout=timeout) as ws:
        for i, (method, params) in enumerate(commands, start=1):
            await ws.send(json.dumps({"id": i, "method": method, "params": params}))
            deadline = time.monotonic() + timeout
            while True:
                rem = max(0.1, deadline - time.monotonic())
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
                msg = json.loads(raw)
                if msg.get("id") == i:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                    results.append(msg.get("result") or {})
                    break
    return results


def _cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
    return _run_async(_cdp_call_async(ws_url, [(method, params or {})], timeout=timeout))[0]


def _cdp_eval(ws_url: str, expr: str, timeout: float = 8.0) -> Any:
    res = _cdp_call(
        ws_url,
        "Runtime.evaluate",
        {"expression": expr, "returnByValue": True, "awaitPromise": False},
        timeout=timeout,
    )
    if res.get("exceptionDetails"):
        return None
    return (res.get("result") or {}).get("value")


def _cdp_pick_target(targets: list[dict[str, Any]], tab_hint: str = "") -> dict[str, Any] | None:
    if not targets:
        return None
    h = (tab_hint or "").strip().lower()
    non_tg = [t for t in targets if not _is_telegram(t.get("title", "") + " " + t.get("url", ""))]
    pool = non_tg if non_tg else targets

    # Support conversational switching ("not that, the other tab") without brittle literal matching.
    if h in {"other", "other tab", "another", "next", "different", "previous", "prev", "not that", "not that tab"}:
        others = [t for t in pool if t.get("id") != _LAST_CAPTURED_ID]
        if others:
            return others[0]
        return pool[0]

    if h in {"", "that", "this", "it", "current", "last", "latest", "active", "that tab", "this tab"}:
        # Default to the most recently opened/navigated tab ("get me a screenshot of that").
        if _LAST_TARGET_ID:
            last = next((t for t in pool if t.get("id") == _LAST_TARGET_ID), None)
            if last:
                return last
        return pool[0]

    if h:
        for t in targets:
            if _matches_hint(tab_hint, t.get("title", ""), t.get("url", "")):
                return t
        return None


_JS_SCAN_ELEMENTS = r"""
((limit) => {
  const out = [];
  const sel = 'a[href], button, input, select, textarea, [contenteditable="true"], [role="button"], [role="link"], [role="textbox"], [role="searchbox"], [role="combobox"], [role="tab"], [role="menuitem"], summary';
  const queryDeep = (root) => {
    const res = [];
    for (const el of root.querySelectorAll(sel)) res.push(el);
    for (const host of root.querySelectorAll('*')) {
      if (host.shadowRoot) res.push(...queryDeep(host.shadowRoot));
    }
    return res;
  };
  for (const el of queryDeep(document)) {
    if (out.length >= limit) break;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) continue;
    const tag = el.tagName.toLowerCase();
    const isInput = tag === 'input' || tag === 'textarea' || el.getAttribute('contenteditable') === 'true'
      || ['textbox', 'searchbox', 'combobox'].includes(el.getAttribute('role') || '');
    const role = el.getAttribute('role') || (tag === 'a' ? 'link' : isInput ? 'input' : 'button');
    const lblFor = el.id ? (document.querySelector(`label[for="${CSS.escape(el.id)}"]`)?.innerText || '') : '';
    const text = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || lblFor || el.getAttribute('title') || el.innerText || el.value || el.name || '').trim().replace(/\s+/g, ' ');
    if (!text && !isInput) continue;
    const href = tag === 'a' ? (el.href || el.getAttribute('href') || '') : '';
    out.push({id: out.length + 1, role, text: (text || `${tag} box`).slice(0, 120), href, rect: {x: r.left, y: r.top, w: r.width, h: r.height}});
  }
  return {vw: window.innerWidth, vh: window.innerHeight, url: location.href, title: document.title, elements: out};
})
"""

_JS_YT_VIDEOS = r"""
(() => {
  const out = [];
  const seen = new Set();
  const cards = document.querySelectorAll('ytd-video-renderer, ytd-compact-video-renderer, ytd-rich-item-renderer, ytd-reel-item-renderer');
  for (const card of cards) {
    if (out.length >= 15) break;
    const a = card.querySelector('a#video-title, a#video-title-link')
      || card.querySelector('a[href*="/watch?v="]:not(#thumbnail), a[href*="/shorts/"]:not(#thumbnail)');
    if (!a) continue;
    const href = a.href || a.getAttribute('href') || '';
    if (!href || seen.has(href)) continue;
    const title = (a.getAttribute('title') || a.innerText || '').trim().replace(/\s+/g, ' ');
    if (!title || /^(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\s+now playing)?$/i.test(title)) continue;
    const imgEl = card.querySelector('ytd-thumbnail img, img#img');
    const thumb = card.querySelector('ytd-thumbnail a#thumbnail, ytd-thumbnail img, a#thumbnail');
    let r = thumb ? thumb.getBoundingClientRect() : null;
    if (!r || r.width < 80 || r.height < 45) r = a.getBoundingClientRect();
    if (r.width < 40 || r.height < 16) continue;
    const imgReady = !!(imgEl && imgEl.complete && imgEl.naturalWidth >= 120);
    seen.add(href);
    out.push({id: out.length + 1, title: title.slice(0, 140), href, imgReady, rect: {x: r.left, y: r.top, w: r.width, h: r.height}});
  }
  return {vw: window.innerWidth, vh: window.innerHeight, url: location.href, title: document.title, videos: out};
})()
"""

_JS_GOOGLE_READY = r"""
(() => {
  const links = document.querySelectorAll('#search a h3, #rso a h3');
  return links.length;
})()
"""


def _js_click_href_or_text(href: str, text: str) -> str:
    payload = json.dumps({"href": href, "text": text})
    return f"""
(() => {{
  const p = {payload};
  const h = (p.href || '').trim();
  const t = (p.text || '').trim().toLowerCase();
  const sel = 'a[href], button, input, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="option"], [role="checkbox"], [role="radio"], summary, label';
  const queryDeep = (root) => {{
    const res = [];
    for (const el of root.querySelectorAll(sel)) res.push(el);
    for (const host of root.querySelectorAll('*')) {{
      if (host.shadowRoot) res.push(...queryDeep(host.shadowRoot));
    }}
    return res;
  }};
  const cands = queryDeep(document);
  let best = null;
  if (h) {{
    for (const el of cands) {{
      const eh = el.href || el.getAttribute('href') || '';
      if (eh === h || (eh && h && eh.includes(h))) {{ best = el; break; }}
    }}
  }}
  if (!best && t) {{
    for (const el of cands) {{
      const r = el.getBoundingClientRect();
      if (r.width < 2 || r.height < 2) continue;
      const lbl = (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.value || el.placeholder || '').trim().replace(/\\s+/g, ' ').toLowerCase();
      if (lbl === t || lbl.includes(t)) {{ best = el; break; }}
    }}
  }}
  if (!best) return null;
  const label = (best.getAttribute('aria-label') || best.getAttribute('title') || best.innerText || best.value || best.placeholder || '').trim().replace(/\\s+/g, ' ');
  best.scrollIntoView({{block: 'center', behavior: 'instant'}});
  const r = best.getBoundingClientRect();
  best.click();
  return {{label, href: best.href || best.getAttribute('href') || '', x: r.left + r.width / 2, y: r.top + r.height / 2}};
}})()
"""


def _strip_public_elements(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"id": int(e.get("id") or i), "role": e.get("role", ""), "text": e.get("text", ""), "href": e.get("href", "")}
        for i, e in enumerate(raw, start=1)
    ]


def _cdp_screenshot(ws_url: str, out_path: Path, *, annotate: bool = False, yt: bool = False) -> tuple[str, list[dict], list[dict]]:
    cap = _cdp_call(ws_url, "Page.captureScreenshot", {"format": "png"}, timeout=10.0)
    img = Image.open(io.BytesIO(base64.b64decode(cap["data"]))).convert("RGB")
    raw_els: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    vw = vh = 0.0

    if yt or annotate:
        yt_data = _cdp_eval(ws_url, _JS_YT_VIDEOS) or {}
        if yt_data.get("videos"):
            videos = yt_data["videos"]
            vw, vh = float(yt_data.get("vw") or 0), float(yt_data.get("vh") or 0)
            _LAST_VIDEOS["youtube"] = videos
    if not yt:
        el_data = _cdp_eval(ws_url, f"({_JS_SCAN_ELEMENTS})(40)") or {}
        if el_data.get("elements"):
            raw_els = el_data["elements"]
            _LAST_ELEMENTS["active"] = raw_els
            if not vw:
                vw, vh = float(el_data.get("vw") or 0), float(el_data.get("vh") or 0)

    if annotate:
        badge_items = videos if yt else (videos if videos else raw_els[:20])
        img = _draw_badges(img, badge_items, vw=vw, vh=vh)
    return _save_image(img, out_path), _strip_public_elements(raw_els), videos


# ─── Win32 / UIA backend (no focus steal) ──────────────────────────────────

def _proc_name(hwnd: int) -> str:
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return (psutil.Process(pid).name() or "").lower()
    except Exception:
        return ""


def _browser_windows() -> list[dict[str, Any]]:
    wins: list[dict[str, Any]] = []

    def cb(hwnd: int, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return
        pname = _proc_name(hwnd)
        if "brave" in pname or title.lower().endswith("- brave"):
            wins.append({
                "hwnd": hwnd,
                "title": title,
                "rect": win32gui.GetWindowRect(hwnd),
                "iconic": bool(win32gui.IsIconic(hwnd)),
                "is_telegram": _is_telegram(title),
            })

    win32gui.EnumWindows(cb, None)
    return wins


def _win32_tabs_for_hwnd(hwnd: int, active_title: str) -> list[dict[str, Any]]:
    tabs: list[dict[str, Any]] = []
    active_clean = re.sub(r"\s*-\s*brave$", "", active_title, flags=re.I).strip().lower()
    try:
        with _uia_ctx():
            root = auto.ControlFromHandle(hwnd)

            def walk(ctrl, depth: int = 0):
                if depth > 12 or len(tabs) >= 40:
                    return
                if ctrl.ControlTypeName == "TabItemControl":
                    raw = (ctrl.Name or "").strip()
                    clean = _clean_tab_title(raw)
                    if clean:
                        is_act = bool(active_clean and (clean.lower() == active_clean or active_clean.startswith(clean.lower()[:25])))
                        tabs.append({"id": f"win32:{hwnd}:{len(tabs) + 1}", "title": clean, "url": "", "active": is_act, "hwnd": hwnd})
                    return
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)

            walk(root)
    except Exception:
        pass
    return tabs


def _win32_find_window(tab_hint: str = "") -> tuple[dict[str, Any] | None, bool, str]:
    """Return (window_info, is_hidden_tab, reason)."""
    wins = _browser_windows()
    if not wins:
        return None, False, f"No running Brave window found. {CDP_HINT}"

    if not tab_hint:
        non_tg = [w for w in wins if not w["is_telegram"]]
        return (non_tg[0] if non_tg else wins[0]), False, ""

    # 1. Exact active window title match (prefer non-Telegram-only unless asking for telegram)
    matching_active = [w for w in wins if _matches_hint(tab_hint, w["title"])]
    if matching_active:
        if not _is_telegram(tab_hint):
            non_tg = [w for w in matching_active if not w["is_telegram"]]
            if non_tg:
                return non_tg[0], False, ""
        return matching_active[0], False, ""

    # 2. Check tab strips — if found here, it is a HIDDEN tab!
    for w in wins:
        for t in _win32_tabs_for_hwnd(w["hwnd"], w["title"]):
            if _matches_hint(tab_hint, t["title"]):
                return (
                    w,
                    True,
                    f"Tab '{t['title']}' is hidden behind active tab '{w['title']}' in the same Brave window. "
                    f"Refusing to screenshot or control the wrong tab. {CDP_HINT}",
                )

    active_names = ", ".join(f"'{w['title']}'" for w in wins[:3])
    return (
        None,
        True,
        f"Target tab '{tab_hint}' is not the active tab (active: {active_names}). "
        f"Refusing to screenshot or control the wrong tab. {CDP_HINT}",
    )


def _print_window_image(hwnd: int) -> Image.Image:
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    w, h = max(1, right - left), max(1, bottom - top)
    hdc = win32gui.GetWindowDC(hwnd)
    mfc = win32ui.CreateDCFromHandle(hdc)
    save = mfc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    try:
        bmp.CreateCompatibleBitmap(mfc, w, h)
        save.SelectObject(bmp)
        ok = _user32.PrintWindow(hwnd, save.GetSafeHdc(), PW_RENDERFULLCONTENT)
        if not ok:
            raise RuntimeError("PrintWindow returned 0")
        info = bmp.GetInfo()
        bits = bmp.GetBitmapBits(True)
        return Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bits, "raw", "BGRX", 0, 1).copy()
    finally:
        win32gui.DeleteObject(bmp.GetHandle())
        save.DeleteDC()
        mfc.DeleteDC()
        win32gui.ReleaseDC(hwnd, hdc)


def _win32_find_doc(root):
    """Find the active web DocumentControl (skipping empty outer/hidden DocumentControls)."""
    best = None
    best_score = -1

    def walk(ctrl, depth: int = 0):
        nonlocal best, best_score
        if depth > 14:
            return
        if ctrl.ControlTypeName == "DocumentControl":
            rect = ctrl.BoundingRectangle
            area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            name = (ctrl.Name or "").strip()
            score = (10_000_000 if name else 0) + area
            if score > best_score and (name or area > 0):
                best = ctrl
                best_score = score
            # Still descend once in case the real named document is nested inside
            if not name:
                for ch in ctrl.GetChildren():
                    walk(ch, depth + 1)
            return
        for ch in ctrl.GetChildren():
            walk(ch, depth + 1)

    walk(root)
    return best


def _win32_scan_in_ctx(hwnd: int, *, limit: int = 40, yt: bool = False, include_chrome: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Scan UIA elements inside an already-initialized COM/UIA context."""
    elements: list[dict[str, Any]] = []
    videos: list[dict[str, Any]] = []
    role_map = {
        "ButtonControl": "button",
        "HyperlinkControl": "link",
        "EditControl": "input",
        "ComboBoxControl": "input",
        "MenuItemControl": "button",
    }
    wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
    win_w, win_h = max(1, wr - wl), max(1, wb - wt)
    seen_titles: set[str] = set()

    root = auto.ControlFromHandle(hwnd)
    doc = _win32_find_doc(root)
    scopes = [root] if include_chrome else ([doc, root] if doc is not None else [root])

    for scope in scopes:
        if len(elements) >= limit and (not yt or len(videos) >= 12):
            break
        if scope is root and doc is not None and elements and not include_chrome:
            break
        count = 0

        def walk(ctrl, depth: int = 0):
            nonlocal count
            count += 1
            max_d = 9 if (scope is root and doc is not None) else 24
            if count > 2200 or depth > max_d or (len(elements) >= limit and (not yt or len(videos) >= 12)):
                return
            ctype = ctrl.ControlTypeName
            if ctype in role_map:
                name = (ctrl.Name or "").strip().replace("\n", " ")
                rect = ctrl.BoundingRectangle
                rw, rh = rect.right - rect.left, rect.bottom - rect.top
                if name and rw >= 10 and rh >= 10 and rect.right > wl and rect.left < wr and rect.bottom > wt and rect.top < wb:
                    rx, ry = rect.left - wl, rect.top - wt
                    if len(elements) < limit:
                        elements.append({
                            "id": len(elements) + 1,
                            "role": role_map[ctype],
                            "text": name[:120],
                            "href": "",
                            "rect": {"x": rx, "y": ry, "w": rw, "h": rh},
                            "_ctrl": ctrl,
                        })
                    if yt and ctype == "HyperlinkControl" and rw >= 120 and rh >= 60 and len(videos) < 12:
                        if name.lower() not in seen_titles and rx < win_w and ry < win_h:
                            seen_titles.add(name.lower())
                            videos.append({
                                "id": len(videos) + 1,
                                "title": name[:140],
                                "href": "",
                                "rect": {"x": rx, "y": ry, "w": rw, "h": rh},
                                "_ctrl": ctrl,
                            })
            for ch in ctrl.GetChildren():
                walk(ch, depth + 1)

        walk(scope)
    return elements, videos


def _win32_scan(hwnd: int, *, limit: int = 40, yt: bool = False, include_chrome: bool = False) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Scan UIA elements inside Brave's document area without raising or focusing."""
    with _uia_ctx():
        return _win32_scan_in_ctx(hwnd, limit=limit, yt=yt, include_chrome=include_chrome)


def _uia_invoke_no_focus(ctrl) -> bool:
    for getter in (lambda: ctrl.GetInvokePattern().Invoke(), lambda: ctrl.GetLegacyIAccessiblePattern().DoDefaultAction()):
        try:
            getter()
            return True
        except Exception:
            continue
    return False


def _launch_brave_url(url: str) -> tuple[bool, str]:
    brave = _find_brave_exe()
    if not brave:
        return False, "Brave executable not found (refusing to open a different browser)."
    try:
        subprocess.Popen(
            [brave, url],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP,
        )
        return True, brave
    except Exception as e:
        return False, str(e)


def _normalize_url(url: str) -> str:
    u = (url or "").strip()
    if not u or u.lower() == "about:blank":
        return "about:blank"
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        if "." in u and " " not in u:
            return f"https://{u}"
    return u


def _open_new_tab_cdp(url: str, *, background: bool = True) -> dict[str, Any]:
    global _LAST_TARGET_ID
    url = _normalize_url(url)
    bws = _cdp_browser_ws()
    if not bws:
        targets = _cdp_list_targets()
        if not targets:
            return {"ok": False, "mode": "cdp", "url": url, "note": f"CDP unavailable. {CDP_HINT}"}
        bws = targets[0]["webSocketDebuggerUrl"]
    res = _cdp_call(bws, "Target.createTarget", {"url": url, "background": bool(background)})
    tid = res.get("targetId", "")
    if tid:
        _LAST_TARGET_ID = tid
    return {"ok": True, "mode": "cdp", "url": url, "target_id": tid, "note": f"Opened {url} in background ({_ACTIVE_CDP_BROWSER or 'cdp'} CDP)."}


# ─── Public API ─────────────────────────────────────────────────────────────

def status() -> dict[str, Any]:
    """Return {"cdp": bool, "browser": str, "tabs": list[dict]}."""
    targets = _cdp_list_targets(auto_launch=False)
    if targets is not None:
        tabs = [
            {
                "id": t.get("id", ""),
                "title": t.get("title", ""),
                "url": t.get("url", ""),
                "active": False,
            }
            for t in targets
        ]
        return {"cdp": True, "browser": _ACTIVE_CDP_BROWSER or "opera", "tabs": tabs}

    browser = "opera" if _find_opera_exe() else ("brave" if _find_brave_exe() else "")
    tabs = []
    for w in _browser_windows():
        tabs.extend(_win32_tabs_for_hwnd(w["hwnd"], w["title"]))
    return {"cdp": False, "browser": browser, "tabs": tabs}


def new_tab(url: str = "about:blank", *, background: bool = True) -> dict[str, Any]:
    """Open a tab inside the EXISTING CDP browser window (auto-starts Opera CDP if needed)."""
    targets = _cdp_list_targets(auto_launch=True)
    if targets is not None:
        return _open_new_tab_cdp(url, background=background)

    wins = _browser_windows()
    if not wins:
        return {"ok": False, "mode": "win32", "url": url, "note": f"No existing browser window running — not launching a new browser. {CDP_HINT}"}

    ok, msg = _launch_brave_url(url)
    if not ok:
        return {"ok": False, "mode": "win32", "url": url, "note": msg}
    note = "Opened new tab in existing Brave window."
    if background:
        note += f" Note: without CDP, Brave may switch to the new tab. {CDP_HINT}"
    return {"ok": True, "mode": "win32", "url": url, "note": note}


def close_tab(tab_hint: str = "") -> dict[str, Any]:
    """Close a browser tab via CDP Target.closeTarget (no focus steal, never kills whole browser)."""
    targets = _cdp_list_targets(auto_launch=False)
    if targets is None:
        return {"ok": False, "mode": "win32", "note": f"No CDP browser active to close tab safely without stealing focus. {CDP_HINT}"}
    if not targets:
        return {"ok": False, "mode": "cdp", "note": "No open browser tabs found."}

    target = _cdp_pick_target(targets, tab_hint)
    if not target:
        return {"ok": False, "mode": "cdp", "note": f"No tab matching '{tab_hint}' found."}

    if _is_telegram(target.get("title", "") + " " + target.get("url", "")) and not _is_telegram(tab_hint):
        return {"ok": False, "mode": "cdp", "note": "Refusing to close Telegram Web tab unless explicitly asked."}

    tid = target.get("id", "")
    title = target.get("title", "") or target.get("url", "") or "tab"
    bws = _cdp_browser_ws()
    if not bws or not tid:
        return {"ok": False, "mode": "cdp", "note": "Could not resolve CDP target ID to close tab."}

    # Avoid closing the very last tab if it would tear down the reusable Opera session.
    if len(targets) <= 1:
        _cdp_call(target["webSocketDebuggerUrl"], "Page.navigate", {"url": "about:blank"})
        return {"ok": True, "mode": "cdp", "closed": title, "note": f"Cleared last tab '{title}' to about:blank (kept browser alive)."}

    res = _cdp_call(bws, "Target.closeTarget", {"targetId": tid})
    if not res.get("success", True):
        return {"ok": False, "mode": "cdp", "note": f"Failed to close tab '{title}'."}
    return {"ok": True, "mode": "cdp", "closed": title, "note": f"Closed tab '{title}' ({_ACTIVE_CDP_BROWSER or 'cdp'})."}


def open_url(url: str, *, new_tab: bool = True, background: bool = True, tab_hint: str = "") -> dict[str, Any]:
    """Open URL in CDP browser (Brave CDP if active, else persistent background Opera CDP)."""
    targets = _cdp_list_targets(auto_launch=True)
    if targets is not None:
        if not new_tab:
            target = _cdp_pick_target(targets, tab_hint)
            if target:
                _cdp_call(target["webSocketDebuggerUrl"], "Page.navigate", {"url": url})
                return {"ok": True, "mode": "cdp", "browser": _ACTIVE_CDP_BROWSER, "url": url, "target_id": target.get("id", ""), "note": f"Navigated existing tab '{target.get('title', '')}' via {_ACTIVE_CDP_BROWSER} CDP."}
        # Reuse blank Opera tab on cold start instead of leaving an extra about:blank behind.
        blank = next((t for t in targets if (t.get("url") or "").startswith(("about:blank", "chrome://startpage", "opera://startpage"))), None)
        if blank:
            _cdp_call(blank["webSocketDebuggerUrl"], "Page.navigate", {"url": url})
            return {"ok": True, "mode": "cdp", "browser": _ACTIVE_CDP_BROWSER, "url": url, "target_id": blank.get("id", ""), "note": f"Opened {url} in background {_ACTIVE_CDP_BROWSER} (CDP)."}
        opened = _open_new_tab_cdp(url, background=background)
        opened["browser"] = _ACTIVE_CDP_BROWSER
        return opened

    # Win32 fallback: always Brave, never another browser.
    ok, msg = _launch_brave_url(url)
    if not ok:
        return {"ok": False, "mode": "win32", "url": url, "note": msg}
    note = "Opened URL in Brave."
    if background:
        note += f" Note: without CDP, Brave may switch the active tab. {CDP_HINT}"
    return {"ok": True, "mode": "win32", "url": url, "note": note}


def _wait_and_capture_search(
    url: str,
    query: str,
    out_path: Path,
    *,
    is_yt: bool,
    background: bool = True,
) -> dict[str, Any]:
    global _LAST_TARGET_ID
    hint = "youtube" if is_yt else "google"
    targets = _cdp_list_targets(auto_launch=True)
    if targets is not None:
        existing = _cdp_pick_target(targets, hint)
        if not existing:
            existing = next((t for t in targets if (t.get("url") or "").startswith(("about:blank", "chrome://startpage", "opera://startpage"))), None)
        if existing:
            ws_url = existing["webSocketDebuggerUrl"]
            _cdp_call(ws_url, "Page.navigate", {"url": url})
            target_id = existing.get("id", "")
        else:
            opened = _open_new_tab_cdp(url, background=background)
            if not opened.get("ok"):
                return {"ok": False, "mode": "cdp", "query": query, "screenshot": None, "elements": [], "videos": [], "note": opened.get("note", "")}
            target_id = opened.get("target_id", "")
            ws_url = ""
            for _ in range(25):
                tlist = _cdp_list_targets() or []
                match = next((t for t in tlist if t.get("id") == target_id), None)
                if match:
                    ws_url = match["webSocketDebuggerUrl"]
                    break
                time.sleep(0.1)
            if not ws_url:
                return {"ok": False, "mode": "cdp", "query": query, "screenshot": None, "elements": [], "videos": [], "note": "Timed out waiting for new CDP tab."}
        if target_id:
            _LAST_TARGET_ID = target_id

        # Wait for real DOM elements AND loaded thumbnails on YouTube (no black boxes).
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if is_yt:
                data = _cdp_eval(ws_url, _JS_YT_VIDEOS) or {}
                vids = data.get("videos") or []
                if vids:
                    loaded = sum(1 for v in vids[:4] if v.get("imgReady"))
                    if loaded >= min(2, len(vids)) or time.monotonic() > deadline - 2.0:
                        ready = True
                        break
            else:
                gstate = _cdp_eval(
                    ws_url,
                    "(() => { const txt = (document.body && document.body.innerText || '').toLowerCase(); return {cnt: document.querySelectorAll('#search a h3, #rso a h3').length, blocked: txt.includes('unusual traffic') || location.href.includes('/sorry/')}; })()",
                ) or {}
                if gstate.get("blocked"):
                    return {
                        "ok": False,
                        "mode": "cdp",
                        "browser": _ACTIVE_CDP_BROWSER or "opera",
                        "query": query,
                        "screenshot": None,
                        "elements": [],
                        "videos": [],
                        "note": "Google showed an anti-bot verification page ('unusual traffic') in Opera. Open Opera to complete verification manually or switch to DuckDuckGo/fallback results.",
                    }
                if (gstate.get("cnt") or 0) > 0:
                    ready = True
                    break
            time.sleep(0.2)
        if ready:
            time.sleep(0.6 if is_yt else 0.25)

        shot, elements, raw_videos = _cdp_screenshot(ws_url, out_path, annotate=is_yt, yt=is_yt)
        pub_videos = [
            {"id": v["id"], "title": v["title"], "href": v["href"], "rect": [round(v["rect"]["x"]), round(v["rect"]["y"]), round(v["rect"]["w"]), round(v["rect"]["h"])]}
            for v in raw_videos
        ]
        bname = _ACTIVE_CDP_BROWSER or "cdp"
        note = f"Captured {len(pub_videos)} video(s) via {bname} CDP (background={background})." if is_yt else f"Captured Google results ({len(elements)} elements) via {bname} CDP."
        if not ready:
            note = "Timed out waiting for search results; captured current state. " + note
        return {"ok": True, "mode": "cdp", "browser": bname, "query": query, "screenshot": shot, "elements": elements, "videos": pub_videos, "note": note}

    # Win32 mode (no CDP)
    ok, msg = _launch_brave_url(url)
    if not ok:
        return {"ok": False, "mode": "win32", "query": query, "screenshot": None, "elements": [], "videos": [], "note": msg}

    # Poll for matching visible Brave window title (max 6s, no blind sleep).
    win = None
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        cand, hidden, reason = _win32_find_window(hint)
        if cand and not hidden:
            win = cand
            break
        time.sleep(0.2)

    if not win:
        return {
            "ok": False,
            "mode": "win32",
            "query": query,
            "screenshot": None,
            "elements": [],
            "videos": [],
            "note": f"Opened {hint} search, but cannot screenshot or scan a hidden tab without CDP. {CDP_HINT}",
        }

    if win["iconic"]:
        return {
            "ok": False,
            "mode": "win32",
            "query": query,
            "screenshot": None,
            "elements": [],
            "videos": [],
            "note": f"Brave window '{win['title']}' is minimized — cannot capture without restoring or enabling CDP. {CDP_HINT}",
        }

    # Wait briefly for UIA video/link elements to populate.
    raw_els: list[dict[str, Any]] = []
    raw_videos: list[dict[str, Any]] = []
    el_deadline = time.monotonic() + 5.0
    while time.monotonic() < el_deadline:
        raw_els, raw_videos = _win32_scan(win["hwnd"], limit=40, yt=is_yt)
        if (is_yt and raw_videos) or (not is_yt and len(raw_els) >= 5):
            break
        time.sleep(0.25)

    img = _print_window_image(win["hwnd"])
    if _is_blank_image(img):
        return {
            "ok": False,
            "mode": "win32",
            "query": query,
            "screenshot": None,
            "elements": _strip_public_elements(raw_els),
            "videos": [],
            "note": f"PrintWindow returned a blank frame for '{win['title']}'. {CDP_HINT}",
        }

    wl, wt, wr, wb = win32gui.GetWindowRect(win["hwnd"])
    if is_yt and raw_videos:
        _LAST_VIDEOS["youtube"] = [{k: v for k, v in item.items() if k != "_ctrl"} for item in raw_videos]
        img = _draw_badges(img, raw_videos, vw=wr - wl, vh=wb - wt)
    shot = _save_image(img, out_path)
    pub_videos = [
        {"id": v["id"], "title": v["title"], "href": v["href"], "rect": [round(v["rect"]["x"]), round(v["rect"]["y"]), round(v["rect"]["w"]), round(v["rect"]["h"])]}
        for v in raw_videos
    ]
    note = f"Captured '{win['title']}' via PrintWindow ({len(pub_videos)} videos)." if is_yt else f"Captured '{win['title']}' via PrintWindow ({len(raw_els)} elements)."
    return {"ok": True, "mode": "win32", "query": query, "screenshot": shot, "elements": _strip_public_elements(raw_els), "videos": pub_videos, "note": note}


def search_youtube(query: str, *, background: bool = True) -> dict[str, Any]:
    """Open YouTube results, wait for real videos, and capture annotated screenshot."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "mode": "cdp" if _cdp_list_targets() is not None else "win32", "query": "", "screenshot": None, "elements": [], "videos": [], "note": "Empty YouTube query."}
    url = f"https://www.youtube.com/results?search_query={urllib.parse.quote_plus(q)}"
    return _wait_and_capture_search(url, q, YT_SHOT, is_yt=True, background=background)


def search_google(query: str, *, background: bool = True) -> dict[str, Any]:
    """Open Google search, wait for results, and capture screenshot if background-capturable."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "mode": "cdp" if _cdp_list_targets() is not None else "win32", "query": "", "screenshot": None, "elements": [], "videos": [], "note": "Empty Google query."}
    url = f"https://www.google.com/search?q={urllib.parse.quote_plus(q)}"
    return _wait_and_capture_search(url, q, GOOGLE_SHOT, is_yt=False, background=background)


def scan_elements(tab_hint: str = "", *, limit: int = 40) -> dict[str, Any]:
    """Return clickable buttons/links/inputs with {id, role, text, href}."""
    targets = _cdp_list_targets()
    if targets is not None:
        target = _cdp_pick_target(targets, tab_hint)
        if not target:
            return {"ok": False, "mode": "cdp", "elements": [], "note": f"No CDP tab matching '{tab_hint}'."}
        data = _cdp_eval(target["webSocketDebuggerUrl"], f"({_JS_SCAN_ELEMENTS})({int(limit)})") or {}
        raw = data.get("elements") or []
        _LAST_ELEMENTS[tab_hint or "active"] = raw
        return {"ok": True, "mode": "cdp", "elements": _strip_public_elements(raw), "note": f"Scanned {len(raw)} elements in '{target.get('title', '')}'."}

    win, hidden, reason = _win32_find_window(tab_hint)
    if not win or hidden:
        return {"ok": False, "mode": "win32", "elements": [], "note": reason}
    raw_els, _ = _win32_scan(win["hwnd"], limit=limit, yt=_is_youtube(tab_hint or win["title"]))
    return {"ok": True, "mode": "win32", "elements": _strip_public_elements(raw_els), "note": f"Scanned {len(raw_els)} elements in '{win['title']}'."}


def click_target(target: str | int, tab_hint: str = "") -> dict[str, Any]:
    """Click element/video by 1-based ordinal/id OR visible text match (with _RISKY guard)."""
    raw_str = str(target).strip()
    idx: int | None = None
    if isinstance(target, int):
        idx = target
    elif re.fullmatch(r"#?\d+", raw_str):
        idx = int(raw_str.lstrip("#"))

    targets = _cdp_list_targets()
    if targets is not None:
        page = _cdp_pick_target(targets, tab_hint)
        if not page:
            return {"ok": False, "mode": "cdp", "note": f"No CDP tab matching '{tab_hint}'."}
        ws_url = page["webSocketDebuggerUrl"]
        is_yt = _is_youtube(tab_hint) or _is_youtube(page.get("url", "")) or _is_youtube(page.get("title", ""))
        page_url = (page.get("url") or "").lower()
        is_google_serp = ("google." in page_url and "/search" in page_url)

        chosen_href = ""
        chosen_text = raw_str if idx is None else ""
        if idx is not None:
            pool: list[dict[str, Any]] = []
            if is_yt:
                pool = (_cdp_eval(ws_url, _JS_YT_VIDEOS) or {}).get("videos") or _LAST_VIDEOS.get("youtube") or []
                if 1 <= idx <= len(pool):
                    chosen_href = pool[idx - 1].get("href", "")
                    chosen_text = pool[idx - 1].get("title", "")
            elif is_google_serp:
                js_serp = (
                    "(() => Array.from(document.querySelectorAll('a h3')).map(h => {"
                    "  const a = h.closest('a');"
                    "  return a && a.href ? {href: a.href, text: (h.innerText || '').trim()} : null;"
                    "}).filter(Boolean).slice(0, 15))()"
                )
                pool = _cdp_eval(ws_url, js_serp) or []
                if 1 <= idx <= len(pool):
                    chosen_href = pool[idx - 1].get("href", "")
                    chosen_text = pool[idx - 1].get("text", "")
            if not chosen_href and not chosen_text:
                els = (_cdp_eval(ws_url, f"({_JS_SCAN_ELEMENTS})(60)") or {}).get("elements") or []
                if 1 <= idx <= len(els):
                    chosen_href = els[idx - 1].get("href", "")
                    chosen_text = els[idx - 1].get("text", "")
            if not chosen_href and not chosen_text:
                return {"ok": False, "mode": "cdp", "note": f"Item #{idx} not found on '{page.get('title', '')}'."}
        else:
            # Resolve actual element text before safety check
            els = (_cdp_eval(ws_url, f"({_JS_SCAN_ELEMENTS})(60)") or {}).get("elements") or []
            for e in els:
                if raw_str.lower() in (e.get("text") or "").lower():
                    chosen_text = e.get("text", "")
                    chosen_href = e.get("href", "")
                    break

        if _is_risky(chosen_text) or (idx is None and _is_risky(raw_str)):
            label = chosen_text or raw_str
            return {"ok": False, "mode": "cdp", "confirm": label, "note": f"Blocked risky click on '{label}' — user confirmation required."}

        clicked = _cdp_eval(ws_url, _js_click_href_or_text(chosen_href, chosen_text))
        if not clicked:
            return {"ok": False, "mode": "cdp", "note": f"Could not find clickable element matching '{chosen_text or raw_str}'."}
        label = clicked.get("label", chosen_text)
        if re.fullmatch(r"(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\s+now playing)?", (label or "").strip(), re.I) and chosen_text:
            label = chosen_text
        href = clicked.get("href", chosen_href)
        if is_yt and ("/watch?v=" in href or "/shorts/" in href):
            # Confirm video page started loading and trigger playback if autoplay paused it.
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                state = _cdp_eval(
                    ws_url,
                    "(() => { const v = document.querySelector('video'); if (v && v.paused) { v.play().catch(()=>{}); } return {href: location.href, hasVideo: !!v}; })()",
                ) or {}
                if "/watch?v=" in (state.get("href") or "") or "/shorts/" in (state.get("href") or ""):
                    if state.get("hasVideo"):
                        break
                time.sleep(0.25)
            return {"ok": True, "mode": "cdp", "clicked": label, "href": href, "note": f"▶️ Playing '{label}' ({_ACTIVE_CDP_BROWSER or 'cdp'})."}
        return {"ok": True, "mode": "cdp", "clicked": label, "href": href, "note": f"Clicked '{label}' via {_ACTIVE_CDP_BROWSER or 'cdp'} CDP."}

    # Win32 mode
    if idx is None and _is_risky(raw_str):
        return {"ok": False, "mode": "win32", "confirm": raw_str, "note": f"Blocked risky click on '{raw_str}' — user confirmation required."}

    win, hidden, reason = _win32_find_window(tab_hint)
    if not win or hidden:
        return {"ok": False, "mode": "win32", "note": reason}

    is_yt = _is_youtube(tab_hint) or _is_youtube(win["title"])
    with _uia_ctx():
        raw_els, raw_videos = _win32_scan_in_ctx(win["hwnd"], limit=60, yt=is_yt)
        chosen = None
        if idx is not None:
            pool = raw_videos if (is_yt and raw_videos) else raw_els
            if 1 <= idx <= len(pool):
                chosen = pool[idx - 1]
        else:
            low = raw_str.lower()
            for e in (raw_videos + raw_els if is_yt else raw_els):
                lbl = (e.get("title") or e.get("text") or "").lower()
                if low in lbl:
                    chosen = e
                    break
            if not chosen:
                chrome_els, _ = _win32_scan_in_ctx(win["hwnd"], limit=60, yt=False, include_chrome=True)
                for e in chrome_els:
                    lbl = (e.get("text") or "").lower()
                    if low in lbl:
                        chosen = e
                        break

        if not chosen:
            return {"ok": False, "mode": "win32", "note": f"Target '{target}' not found in '{win['title']}'."}

        label = chosen.get("title") or chosen.get("text") or raw_str
        if _is_risky(label):
            return {"ok": False, "mode": "win32", "confirm": label, "note": f"Blocked risky click on '{label}' — user confirmation required."}

        if _uia_invoke_no_focus(chosen["_ctrl"]):
            return {"ok": True, "mode": "win32", "clicked": label, "href": chosen.get("href", ""), "note": f"Invoked '{label}' without stealing focus."}
    return {"ok": False, "mode": "win32", "note": f"Element '{label}' does not support background UIA invoke. {CDP_HINT}"}


_DOWNLOAD_EXTS = (
    ".pdf", ".zip", ".rar", ".7z", ".tar", ".gz", ".csv", ".xlsx", ".xls",
    ".docx", ".doc", ".pptx", ".ppt", ".txt", ".json", ".xml", ".epub",
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp3", ".mp4", ".wav", ".avi",
)
_DOWNLOAD_MIME_PREFIXES = (
    "application/pdf", "application/zip", "application/octet-stream",
    "application/x-pdf", "application/vnd.", "text/csv", "image/", "audio/", "video/",
)


def _safe_filename_from_url(url: str, fallback: str = "download.bin") -> str:
    from urllib.parse import urlparse, unquote
    name = Path(unquote(urlparse(url).path)).name
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" ._")
    return name[:120] if name else fallback


def _http_download_to_dir(url: str, dest_dir: Path) -> tuple[bool, Path | None, str]:
    import urllib.request
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"},
    )
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            cd = resp.headers.get("Content-Disposition") or ""
            is_file = (
                url.lower().split("?", 1)[0].endswith(_DOWNLOAD_EXTS)
                or any(ctype.startswith(p) for p in _DOWNLOAD_MIME_PREFIXES)
                or "attachment" in cd.lower()
            )
            if not is_file:
                return False, None, f"URL content-type '{ctype}' is not a direct file download."
            fname = ""
            m_cd = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.I)
            if m_cd:
                fname = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", m_cd.group(1)).strip(" ._")
            if not fname:
                fname = _safe_filename_from_url(url)
            if "." not in fname and "pdf" in ctype:
                fname += ".pdf"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / fname
            stem, suf = dest.stem, dest.suffix
            idx = 1
            while dest.exists():
                dest = dest_dir / f"{stem} ({idx}){suf}"
                idx += 1
            data = resp.read(50 * 1024 * 1024 + 1)
            if len(data) > 50 * 1024 * 1024:
                return False, None, "File exceeds 50 MB direct-download safety cap."
            dest.write_bytes(data)
            return True, dest, f"Downloaded {dest.name} ({len(data)/1024:.1f} KB) to {dest}"
    except Exception as e:
        return False, None, f"Download failed: {e}"


def download_current(tab_hint: str = "", target_hint: str = "", out_dir: Path | None = None) -> dict[str, Any]:
    """Download the active tab's file (PDF/zip/media — works inside Opera's PDF viewer) or its download link/button."""
    dest_dir = out_dir or (Path.home() / "Downloads")
    targets = _cdp_list_targets()
    if targets is None:
        return {"ok": False, "mode": "win32", "note": f"CDP unavailable. {CDP_HINT}"}
    page = _cdp_pick_target(targets, tab_hint)
    if not page:
        return {"ok": False, "mode": "cdp", "note": f"No CDP tab matching '{tab_hint}'."}

    url = (page.get("url") or "").strip()
    ws_url = page["webSocketDebuggerUrl"]

    # 1. Direct file tab (e.g. Opera PDF viewer showing https://.../Paper.pdf)
    if url.startswith(("http://", "https://")) and (
        url.lower().split("?", 1)[0].endswith(_DOWNLOAD_EXTS)
        or (target_hint or "").strip().lower() in {"", "it", "this", "that", "file", "pdf", "paper", "document"}
    ):
        ok, dest, note = _http_download_to_dir(url, dest_dir)
        if ok and dest:
            return {"ok": True, "mode": "cdp", "path": str(dest), "size": dest.stat().st_size, "note": f"⬇️ {note}"}

    # 2. Scan HTML page for downloadable link or download button
    hint_js = json.dumps((target_hint or "").strip().lower())
    js_find = f"""
(() => {{
  const hint = {hint_js};
  const exts = {json.dumps(list(_DOWNLOAD_EXTS))};
  const links = Array.from(document.querySelectorAll('a[href], button, [role="button"]'));
  const scored = [];
  for (const el of links) {{
    const href = (el.href || el.getAttribute('href') || '').trim();
    const lowHref = href.toLowerCase().split('?')[0];
    const lbl = (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || '').trim().replace(/\\s+/g, ' ');
    const lowLbl = lbl.toLowerCase();
    let score = 0;
    if (el.hasAttribute('download')) score += 50;
    if (exts.some(e => lowHref.endsWith(e))) score += 40;
    if (lowLbl.includes('download')) score += 30;
    if (lowLbl.includes('pdf')) score += 20;
    if (hint && hint !== 'it' && hint !== 'this' && hint !== 'that' && (lowLbl.includes(hint) || lowHref.includes(hint))) score += 35;
    if (score > 0) scored.push({{score, href, label: lbl.slice(0, 100)}});
  }}
  scored.sort((a, b) => b.score - a.score);
  return scored.slice(0, 5);
}})()
"""
    cands = _cdp_eval(ws_url, js_find) or []
    for c in cands:
        href = (c.get("href") or "").strip()
        if href.startswith(("http://", "https://")):
            ok, dest, note = _http_download_to_dir(href, dest_dir)
            if ok and dest:
                return {"ok": True, "mode": "cdp", "path": str(dest), "size": dest.stat().st_size, "note": f"⬇️ {note}"}
    if cands:
        # JS-only download button: click it
        first = cands[0]
        clicked = _cdp_eval(ws_url, _js_click_href_or_text(first.get("href", ""), first.get("label", "")))
        if clicked:
            return {"ok": True, "mode": "cdp", "clicked": clicked.get("label", ""), "note": f"⬇️ Clicked download button '{clicked.get('label', '')}'."}

    return {"ok": False, "mode": "cdp", "note": f"No downloadable file or Download link found on '{page.get('title', url)}'."}


def type_in_page(text: str, field_hint: str = "", submit: bool = False, tab_hint: str = "", screenshot: bool = True) -> dict[str, Any]:
    """Focus a writable input/textarea/contenteditable on a CDP tab and type text via Input.insertText."""
    if text is None or str(text) == "":
        return {"ok": False, "mode": "cdp", "note": "Nothing to type."}
    targets = _cdp_list_targets()
    if targets is None:
        return {"ok": False, "mode": "win32", "note": f"CDP unavailable. {CDP_HINT}"}
    page = _cdp_pick_target(targets, tab_hint)
    if not page:
        return {"ok": False, "mode": "cdp", "note": f"No CDP tab matching '{tab_hint}'."}
    ws_url = page["webSocketDebuggerUrl"]

    hint_js = json.dumps((field_hint or "").strip().lower())
    js_focus = f"""
(() => {{
  const hint = {hint_js};
  const sel = 'input:not([type="hidden"]):not([type="submit"]):not([type="button"]):not([type="checkbox"]):not([type="radio"]):not([type="file"]):not([disabled]), textarea:not([disabled]), [contenteditable="true"], [role="textbox"], [role="searchbox"], [role="combobox"]';
  const queryDeep = (root) => {{
    const res = [];
    for (const el of root.querySelectorAll(sel)) res.push(el);
    for (const host of root.querySelectorAll('*')) {{
      if (host.shadowRoot) res.push(...queryDeep(host.shadowRoot));
    }}
    return res;
  }};
  const cands = queryDeep(document).filter(el => {{
    const r = el.getBoundingClientRect();
    return r.width >= 10 && r.height >= 10;
  }});
  if (!cands.length) return null;
  let target = null;
  if (hint) {{
    for (const el of cands) {{
      const lblFor = el.id ? (document.querySelector(`label[for="${{CSS.escape(el.id)}}"]`)?.innerText || '') : '';
      const meta = [el.getAttribute('aria-label'), el.getAttribute('placeholder'), el.getAttribute('name'), el.id, el.getAttribute('title'), lblFor].filter(Boolean).join(' ').toLowerCase();
      if (meta.includes(hint)) {{ target = el; break; }}
    }}
  }}
  if (!target && document.activeElement && cands.includes(document.activeElement)) {{
    target = document.activeElement;
  }}
  if (!target) target = cands[0];
  target.scrollIntoView({{block: 'center', behavior: 'instant'}});
  target.focus();
  if (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA') {{
    try {{ target.select(); }} catch (e) {{ target.value = ''; }}
  }} else {{
    try {{
      const r = document.createRange();
      r.selectNodeContents(target);
      const s = window.getSelection();
      s.removeAllRanges();
      s.addRange(r);
    }} catch (e) {{}}
  }}
  const label = (target.getAttribute('aria-label') || target.getAttribute('placeholder') || target.getAttribute('name') || target.id || target.tagName).slice(0, 60);
  return {{label}};
}})()
"""
    focused = _cdp_eval(ws_url, js_focus)
    if not focused:
        return {"ok": False, "mode": "cdp", "note": f"No writable box matching '{field_hint or 'any'}' found on '{page.get('title', '')}'."}

    calls: list[tuple[str, dict[str, Any]]] = [("Input.insertText", {"text": str(text)})]
    if submit:
        calls.extend([
            ("Input.dispatchKeyEvent", {"type": "rawKeyDown", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13, "text": "\r"}),
            ("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}),
        ])
    _run_async(_cdp_call_async(ws_url, calls, timeout=8.0))
    if submit:
        time.sleep(1.0)
    shot = None
    if screenshot:
        shot_path = SANDBOX_DIR / "tab_shot.png"
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            shot, _, _ = _cdp_screenshot(ws_url, shot_path, annotate=False, yt=False)
        except Exception:
            shot = None
    suffix = " and pressed Enter" if submit else ""
    return {
        "ok": True,
        "mode": "cdp",
        "field": focused.get("label", ""),
        "screenshot": shot,
        "note": f"⌨️ Typed '{str(text)[:60]}' into '{focused.get('label', 'input')}'{suffix}.",
    }


def open_draft_on_top(url: str, out_path: Path | None = None) -> dict[str, Any]:
    """Open a draft preview URL in Opera, bring Opera to the foreground on top, and screenshot it."""
    global _LAST_TARGET_ID, _LAST_CAPTURED_ID
    shot_path = out_path or (SANDBOX_DIR / "email_draft.png")
    targets = _cdp_list_targets(auto_launch=True)
    if targets is None:
        return {"ok": False, "mode": "win32", "screenshot": None, "note": f"CDP unavailable. {CDP_HINT}"}

    existing = next((t for t in targets if "email_draft_preview" in (t.get("url") or "")), None)
    if existing:
        tid = existing.get("id", "")
        ws_url = existing["webSocketDebuggerUrl"]
        _cdp_call(ws_url, "Page.navigate", {"url": url})
    else:
        opened = _open_new_tab_cdp(url, background=False)
        if not opened.get("ok"):
            return {"ok": False, "mode": "cdp", "screenshot": None, "note": opened.get("note", "")}
        tid = opened.get("target_id", "")
        ws_url = ""
        for _ in range(25):
            tlist = _cdp_list_targets() or []
            match = next((t for t in tlist if t.get("id") == tid), None)
            if match:
                ws_url = match["webSocketDebuggerUrl"]
                break
            time.sleep(0.1)
        if not ws_url:
            return {"ok": False, "mode": "cdp", "screenshot": None, "note": "Timed out opening draft preview tab."}

    _LAST_TARGET_ID = tid
    _LAST_CAPTURED_ID = tid
    try:
        _cdp_call(ws_url, "Page.bringToFront", {})
    except Exception:
        pass
    time.sleep(0.45)

    # Bring Opera window on top so the user sees the draft directly on screen.
    try:
        def _raise(hwnd, _):
            if win32gui.IsWindowVisible(hwnd) and _proc_name(hwnd) == "opera.exe":
                if win32gui.IsIconic(hwnd):
                    win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
                win32gui.SetWindowPos(
                    hwnd, win32con.HWND_TOP, 0, 0, 0, 0,
                    win32con.SWP_NOMOVE | win32con.SWP_NOSIZE,
                )
                try:
                    win32gui.SetForegroundWindow(hwnd)
                except Exception:
                    pass
        win32gui.EnumWindows(_raise, None)
    except Exception:
        pass

    shot, _, _ = _cdp_screenshot(ws_url, shot_path, annotate=False, yt=False)
    return {"ok": True, "mode": "cdp", "screenshot": shot, "target_id": tid, "note": "Opened Gmail draft preview on top."}


def capture_tab(tab_hint: str = "", *, annotate: bool = False) -> dict[str, Any]:
    """Capture a tab screenshot WITHOUT stealing focus."""
    global _LAST_CAPTURED_ID
    targets = _cdp_list_targets()
    if targets is not None:
        target = _cdp_pick_target(targets, tab_hint)
        if not target:
            return {"ok": False, "mode": "cdp", "screenshot": None, "elements": [], "videos": [], "note": f"No CDP tab matching '{tab_hint}'."}
        _LAST_CAPTURED_ID = target.get("id", "")
        is_yt = _is_youtube(tab_hint) or _is_youtube(target.get("url", "")) or _is_youtube(target.get("title", ""))
        shot, elements, raw_videos = _cdp_screenshot(target["webSocketDebuggerUrl"], TAB_SHOT, annotate=annotate, yt=is_yt)
        pub_videos = [
            {"id": v["id"], "title": v["title"], "href": v["href"], "rect": [round(v["rect"]["x"]), round(v["rect"]["y"]), round(v["rect"]["w"]), round(v["rect"]["h"])]}
            for v in raw_videos
        ]
        return {"ok": True, "mode": "cdp", "screenshot": shot, "elements": elements, "videos": pub_videos, "note": f"Captured '{target.get('title', '')}' via CDP (zero focus steal)."}

    win, hidden, reason = _win32_find_window(tab_hint)
    if not win or hidden:
        return {"ok": False, "mode": "win32", "screenshot": None, "elements": [], "videos": [], "note": reason}
    if win["iconic"]:
        return {"ok": False, "mode": "win32", "screenshot": None, "elements": [], "videos": [], "note": f"Window '{win['title']}' is minimized. {CDP_HINT}"}

    img = _print_window_image(win["hwnd"])
    if _is_blank_image(img):
        return {"ok": False, "mode": "win32", "screenshot": None, "elements": [], "videos": [], "note": f"PrintWindow returned blank image for '{win['title']}'. {CDP_HINT}"}

    is_yt = _is_youtube(tab_hint) or _is_youtube(win["title"])
    raw_els: list[dict[str, Any]] = []
    raw_videos: list[dict[str, Any]] = []
    if annotate or is_yt:
        raw_els, raw_videos = _win32_scan(win["hwnd"], limit=40, yt=is_yt)
        wl, wt, wr, wb = win32gui.GetWindowRect(win["hwnd"])
        if annotate:
            badge_items = raw_videos if raw_videos else raw_els[:20]
            img = _draw_badges(img, badge_items, vw=wr - wl, vh=wb - wt)

    shot = _save_image(img, TAB_SHOT)
    pub_videos = [
        {"id": v["id"], "title": v["title"], "href": v["href"], "rect": [round(v["rect"]["x"]), round(v["rect"]["y"]), round(v["rect"]["w"]), round(v["rect"]["h"])]}
        for v in raw_videos
    ]
    return {"ok": True, "mode": "win32", "screenshot": shot, "elements": _strip_public_elements(raw_els), "videos": pub_videos, "note": f"Captured '{win['title']}' via PrintWindow (no focus steal)."}


def scroll_tab(direction: str = "down", tab_hint: str = "", *, pixels: int = 750, screenshot: bool = True) -> dict[str, Any]:
    """Scroll a tab up/down/top/bottom without stealing focus."""
    d = (direction or "down").strip().lower()
    targets = _cdp_list_targets()
    if targets is not None:
        page = _cdp_pick_target(targets, tab_hint)
        if not page:
            return {"ok": False, "mode": "cdp", "direction": d, "screenshot": None, "elements": [], "videos": [], "note": f"No CDP tab matching '{tab_hint}'."}
        ws_url = page["webSocketDebuggerUrl"]
        if d == "top":
            js = "window.scrollTo({top: 0, behavior: 'instant'})"
        elif d == "bottom":
            js = "window.scrollTo({top: document.body.scrollHeight, behavior: 'instant'})"
        else:
            dy = -abs(int(pixels)) if d == "up" else abs(int(pixels))
            js = f"window.scrollBy({{top: {dy}, behavior: 'instant'}})"
        _cdp_eval(ws_url, js)
        shot = None
        elements: list[dict[str, Any]] = []
        pub_videos: list[dict[str, Any]] = []
        if screenshot:
            time.sleep(0.5)
            is_yt = _is_youtube(tab_hint) or _is_youtube(page.get("url", "")) or _is_youtube(page.get("title", ""))
            shot, elements, raw_videos = _cdp_screenshot(ws_url, YT_SHOT if is_yt else TAB_SHOT, annotate=is_yt, yt=is_yt)
            pub_videos = [
                {"id": v["id"], "title": v["title"], "href": v["href"], "rect": [round(v["rect"]["x"]), round(v["rect"]["y"]), round(v["rect"]["w"]), round(v["rect"]["h"])]}
                for v in raw_videos
            ]
        return {"ok": True, "mode": "cdp", "direction": d, "screenshot": shot, "elements": elements, "videos": pub_videos, "note": f"Scrolled {d} via CDP."}

    win, hidden, reason = _win32_find_window(tab_hint)
    if not win or hidden:
        return {"ok": False, "mode": "win32", "direction": d, "screenshot": None, "elements": [], "videos": [], "note": reason}

    hwnd = win["hwnd"]
    delta = 120 * max(1, round(abs(pixels) / 120))
    wheel = delta if d in {"up", "top"} else -delta
    wl, wt, wr, wb = win32gui.GetWindowRect(hwnd)
    cx, cy = (wl + wr) // 2, (wt + wb) // 2
    lparam = ((cy & 0xFFFF) << 16) | (cx & 0xFFFF)
    wparam = (wheel & 0xFFFF) << 16
    win32gui.PostMessage(hwnd, win32con.WM_MOUSEWHEEL, wparam, lparam)

    shot = None
    elements = []
    pub_videos = []
    if screenshot:
        time.sleep(0.15)
        cap = capture_tab(tab_hint, annotate=_is_youtube(tab_hint or win["title"]))
        shot = cap.get("screenshot")
        elements = cap.get("elements") or []
        pub_videos = cap.get("videos") or []
    return {"ok": True, "mode": "win32", "direction": d, "screenshot": shot, "elements": elements, "videos": pub_videos, "note": f"Posted wheel scroll {d} to '{win['title']}'."}


def minimize_target(target: str = "") -> dict[str, Any]:
    """Minimize matching window via SW_MINIMIZE, or Win+D ONLY for explicit empty/all/desktop/everything."""
    t = (target or "").strip().lower()
    if t in {"", "all", "desktop", "everything"}:
        _user32.keybd_event(0x5B, 0, 0, 0)  # LWIN down
        _user32.keybd_event(0x44, 0, 0, 0)  # D down
        _user32.keybd_event(0x44, 0, 2, 0)  # D up
        _user32.keybd_event(0x5B, 0, 2, 0)  # LWIN up
        return {"ok": True, "mode": "win32", "target": t or "all", "note": "Minimized all windows (Win+D)."}

    matches: list[tuple[int, int, str]] = []

    def cb(hwnd: int, _):
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return
        title = (win32gui.GetWindowText(hwnd) or "").strip()
        if not title:
            return
        pname = _proc_name(hwnd)
        if _matches_hint(t, title, pname):
            score = 0 if not _is_telegram(title) or _is_telegram(t) else 1
            matches.append((score, hwnd, title))

    win32gui.EnumWindows(cb, None)
    if not matches:
        return {"ok": False, "mode": "win32", "target": target, "note": f"No visible window matching '{target}' found."}

    matches.sort(key=lambda x: x[0])
    _, hwnd, title = matches[0]
    win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
    return {"ok": True, "mode": "win32", "target": title, "hwnd": hwnd, "note": f"Minimized '{title}'."}


# ─── Self-test (no focus steal) ────────────────────────────────────────────

if __name__ == "__main__":
    fg_before = win32gui.GetForegroundWindow()
    t0 = time.monotonic()

    st = status()
    assert set(st.keys()) == {"cdp", "browser", "tabs"}, f"Bad status shape: {st}"
    assert isinstance(st["cdp"], bool) and isinstance(st["browser"], str) and isinstance(st["tabs"], list)
    print(f"status: cdp={st['cdp']} browser={st['browser']!r} tabs={len(st['tabs'])} ({(time.monotonic()-t0)*1000:.0f} ms)")

    # Safety regex & click guard
    for risky in ("Delete", "Buy now", "Send message", "Sign out", "Remove item", "Checkout order"):
        assert _is_risky(risky), f"Missed risky label: {risky}"
    for safe in ("Play", "Next", "Minimize", "Search", "Despacito", "Subscribe"):
        assert not _is_risky(safe), f"False positive risky label: {safe}"
    blocked = click_target("Delete account")
    assert not blocked["ok"] and blocked.get("confirm"), f"Safety guard failed: {blocked}"
    print("safety_guard: PASS")

    # minimize_target must NOT fall back to Win+D on unknown name
    miss = minimize_target("nonexistent_window_xyz_999")
    assert not miss["ok"], f"minimize_target should fail on unknown window: {miss}"
    print("minimize_guard: PASS")

    # Hidden-tab protection (never screenshot wrong tab!)
    hidden_cap = capture_tab("definitely_hidden_nonexistent_tab_xyz")
    assert not hidden_cap["ok"], f"Expected ok=False for missing/hidden tab: {hidden_cap}"
    if hidden_cap.get("mode") == "win32":
        assert "--remote-debugging-port=9222" in hidden_cap.get("note", ""), f"Missing CDP hint: {hidden_cap}"
    print("hidden_tab_guard: PASS")

    # Non-focus-stealing live capture test (if a Brave window is visible and not iconic)
    if st["cdp"] or any(not w["iconic"] for w in _browser_windows()):
        t1 = time.monotonic()
        cap = capture_tab("", annotate=False)
        print(f"capture_tab: ok={cap['ok']} mode={cap['mode']} shot={cap.get('screenshot')} ({(time.monotonic()-t1)*1000:.0f} ms) note={cap.get('note','')[:80]}")
        assert cap["ok"] and cap.get("screenshot") and Path(cap["screenshot"]).exists(), f"Capture failed: {cap}"
        fg_after = win32gui.GetForegroundWindow()
        assert fg_before == fg_after, f"Focus stolen! {fg_before} -> {fg_after}"
        print("no_focus_steal: PASS")
    else:
        print("capture_tab: SKIP (no non-minimized Brave window and CDP off)")

    # Badge helper sanity check (real rect only)
    test_img = Image.new("RGB", (400, 300), (20, 20, 20))
    badged = _draw_badges(test_img, [{"id": 1, "rect": {"x": 20, "y": 30, "w": 160, "h": 90}}], vw=400, vh=300)
    assert badged.getpixel((20, 30)) != (20, 20, 20), "Badge/outline not drawn on real rect"
    print("badge_draw: PASS")
    print("browser_bridge self-test: ALL PASSED")
