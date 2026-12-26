# -*- coding: utf-8 -*-
"""Aria Command Center — Ultron-style single-page dark dashboard served locally.

Zero extra frameworks required (uses Python stdlib ThreadingHTTPServer).
Wires directly into:
  - aria-voice: assistant, aria_voice (Piper / Edge TTS / SAPI), aria_ears, config, commands
  - aria-core:  desktop_control (UI Automation), pilot_mode

Launch:
  python "D:\\Project Aria\\aria-dashboard\\server.py"
  -> opens http://127.0.0.1:8787

Self-test:
  python "D:\\Project Aria\\aria-dashboard\\server.py" --test
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DASH_DIR = os.path.dirname(os.path.abspath(__file__))
VOICE_DIR = os.path.join(ROOT_DIR, "aria-voice")
CORE_DIR = os.path.join(ROOT_DIR, "aria-core")
for p in (VOICE_DIR, CORE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import aria_voice  # noqa: E402
import assistant  # noqa: E402
import commands as commands_mod  # noqa: E402
import config  # noqa: E402
import desktop_control  # noqa: E402
import pilot_mode  # noqa: E402
from commands import execute_command  # noqa: E402
from dynamic_island import DynamicIsland  # noqa: E402

HOST = "127.0.0.1"
PORT = int(os.environ.get("ARIA_DASHBOARD_PORT", "8787"))

LATEST_SHOT_PATH = os.path.join(DASH_DIR, "latest_shot.png")
LATEST_SHOT_META = os.path.join(DASH_DIR, "latest_shot.json")

MAX_BODY_BYTES = 65_536  # 64 KB hard cap
MAX_TEXT_LEN = 1_000

_ISLAND: DynamicIsland | None = None
_STATE_LOCK = threading.Lock()
_TURN_LOCK = threading.Lock()
_CONVERSATION = ""
_LAST_TARGET_TAB = ""
_SHOT_AFTER_EPOCH = 0.0
_LAST_SCAN: dict[str, Any] = {"window": "", "elements": [], "text": [], "ts": ""}
_TAB_HINTS = {
    "youtube_open": "youtube",
    "youtube_search": "youtube",
    "youtube_play": "youtube",
    "spotify_open": "spotify",
    "spotify_play": "spotify",
    "whatsapp_open": "whatsapp",
    "instagram_open": "instagram",
    "instagram_reels": "instagram",
    "instagram_profile": "instagram",
    "netflix_open": "netflix",
    "netflix_search": "netflix",
    "github_open": "github",
    "reddit_open": "reddit",
    "gmail_open": "gmail",
}
_OPEN_ACTIONS = {
    "youtube_open", "youtube_search", "youtube_play",
    "spotify_open", "spotify_play",
    "whatsapp_open", "instagram_open", "instagram_reels", "instagram_profile",
    "google_search", "netflix_open", "netflix_search",
    "github_open", "reddit_open", "gmail_open", "maps_search",
    "open_calculator", "open_notepad", "open_taskmanager",
    "open_vscode", "open_settings", "open_folder", "open_game",
}

_INITIAL_LOG_ENTRY = {
    "role": "aria",
    "text": "Command center up. What do you need?",
    "action": "none",
}


def _new_log() -> list[dict[str, Any]]:
    return [{**_INITIAL_LOG_ENTRY, "ts": time.strftime("%H:%M:%S")}]


_LOG: list[dict[str, Any]] = _new_log()


class _BadRequest(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


# ─── Fuzzy / typo-tolerant fast intent router ────────────────────────────────

_TYPO_MAP = {
    "scrool": "scroll", "sroll": "scroll", "scrol": "scroll", "scrll": "scroll",
    "scorl": "scroll", "socroll": "scroll", "scrooll": "scroll", "scorll": "scroll",
    "dwn": "down", "donw": "down", "dowm": "down",
    "clik": "click", "clck": "click", "cilck": "click", "clk": "click", "clc": "click",
    "tyep": "type", "typr": "type", "tpye": "type",
    "opne": "open", "oepn": "open", "opn": "open",
    "pres": "press", "prss": "press", "perss": "press",
    "slect": "select", "selct": "select", "selet": "select",
    "chuse": "choose", "choos": "choose",
    "fst": "first", "frst": "first", "fist": "first", "1st": "1st",
    "secnd": "second", "scnd": "second", "sec": "second", "2nd": "2nd",
    "thrd": "third", "thrid": "third", "3rd": "3rd",
    "foruth": "fourth", "furth": "fourth", "forth": "fourth", "4th": "4th",
    "fith": "fifth", "fivth": "fifth", "5th": "5th",
    "nevrmind": "nevermind", "nevr": "never", "cancle": "cancel", "cnacel": "cancel",
    "abrot": "abort", "rest": "reset", "rset": "reset", "clera": "clear",
    "paly": "play", "plya": "play", "vdieo": "video", "vidoe": "video",
}

_ORDINAL_MAP = {
    "1": 1, "1st": 1, "first": 1, "one": 1,
    "2": 2, "2nd": 2, "second": 2, "two": 2,
    "3": 3, "3rd": 3, "third": 3, "three": 3,
    "4": 4, "4th": 4, "fourth": 4, "four": 4,
    "5": 5, "5th": 5, "fifth": 5, "five": 5,
    "6": 6, "6th": 6, "sixth": 6, "six": 6,
    "7": 7, "7th": 7, "seventh": 7, "seven": 7,
    "8": 8, "8th": 8, "eighth": 8, "eight": 8,
    "9": 9, "9th": 9, "ninth": 9, "nine": 9,
}

_UI_VERBS = ("click", "tap", "hit", "press", "type", "write", "enter", "select", "choose", "pick")
_DANGER_RE = re.compile(
    r"(?:"
    r"\bdelete\s+(?:everything|all(?:\s+files|\s+data|\s+folders)?)\b|"
    r"\bwipe\s+(?:the\s+)?(?:drive|disk|pc|computer|everything|all)\b|"
    r"\bformat\s+(?:the\s+)?(?:drive|disk|[a-z]:)(?=$|[\s.,!?/\\])|"
    r"\brm\s+-rf\b|"
    r"\bdel\s+/[sqf]+|"
    r"\berase\s+(?:everything|all|drive|disk)\b|"
    r"\buninstall\s+everything\b|"
    r"\bempty\s+(?:the\s+)?recycle\s+bin\b|"
    r"\bshut\s*down(?:\s+(?:the\s+)?(?:pc|computer|system|laptop))?\b|"
    r"\brestart\s+(?:the\s+)?(?:pc|computer|system|laptop)\b|"
    r"\breboot\s+(?:the\s+)?(?:pc|computer|system|laptop)\b|"
    r"\bfactory\s+reset\b"
    r")",
    re.I,
)
_CANCEL_EXACT = {
    "never mind", "nevermind", "nvm", "cancel", "abort", "stop",
    "forget it", "drop it", "reset", "clear", "clear chat",
    "never mind that", "stop that", "cancel that", "abort that",
    "reset context", "reset chat", "clear context",
}
_YOUTUBE_FLOW_RE = re.compile(
    r"\b(youtube|yt)\b|\b(?:play|search|watch)\b.+\b(?:song|music|video|track|podcast)\b",
    re.I,
)
_MINIMIZE_ALL_RE = re.compile(
    r"^(?:please\s+)?(?:(?:minimize|min|hide)\s+(?:everything|all(?:\s+windows|\s+apps)?)|show\s+desktop|go\s+to\s+desktop)[.!?]*$",
    re.I,
)
_CLOSE_OTHER_TABS_RE = re.compile(
    r"^(?:please\s+)?close\s+(?:all\s+)?(?:other|every\s+other)\s+tabs?(?:\s+except\s+.+)?[.!?]*$"
    r"|^(?:please\s+)?close\s+all\s+tabs?[.!?]*$",
    re.I,
)
_CLOSE_TAB_RE = re.compile(
    r"^(?:please\s+)?close\s+(?:the\s+)?(youtube|yt|spotify|netflix|reddit|github|gmail|instagram|whatsapp|google)\s*(?:tab|window)?[.!?]*$"
    r"|^(?:please\s+)?close\s+(?:the\s+)?([a-z0-9][a-z0-9.-]{1,30})\s+tab[.!?]*$",
    re.I,
)
_SITE_CANON = {"yt": "youtube"}
_DASH_TITLE_MARKERS = ("aria — command center", "aria - command center", "127.0.0.1:8787")


def _norm_token(tok: str) -> str:
    """Normalize a single lowercase word token with typo map + tight difflib matching."""
    t = tok.lower().strip(".,!?\"'`:;()[]{}")
    if not t:
        return ""
    if t in _TYPO_MAP:
        return _TYPO_MAP[t]
    # Tight fuzzy check only on words >= 4 chars (avoids false hits like "one"->"open", "time"->"type")
    if len(t) >= 4:
        if t[0] == "s" and difflib.SequenceMatcher(None, t, "scroll").ratio() >= 0.72:
            return "scroll"
        for target in ("cancel", "abort", "nevermind", "first", "second", "third", "fourth", "fifth"):
            if t[0] == target[0] and difflib.SequenceMatcher(None, t, target).ratio() >= 0.80:
                return target
        for target in ("click", "press", "select", "choose", "type", "open"):
            if len(t) >= 4 and t[0] == target[0] and difflib.SequenceMatcher(None, t, target).ratio() >= 0.82:
                return target
    return t


def _classify_fast_intent(text: str) -> dict[str, Any] | None:
    """Deterministic typo-tolerant router run BEFORE Ollama/cloud LLM.

    Returns a dict describing the matched fast intent, or None to fall through to LLM.
    Possible intents:
      - {"intent": "confirm_danger", "confirm": str, "action": "blocked", "args": dict}
      - {"intent": "cancel"}
      - {"intent": "scroll", "direction": "down"|"up", "amount": int}
      - {"intent": "ordinal", "index": int}
      - {"intent": "ui_pilot", "command": str}
    """
    raw = (text or "").strip()
    if not raw:
        return None

    low = re.sub(r"\s+", " ", raw.lower()).strip(" .!?")

    # 1. Dangerous / destructive requests: never auto-execute
    if _CLOSE_OTHER_TABS_RE.match(raw):
        return {
            "intent": "confirm_danger",
            "confirm": (
                f'About to close other browser tabs ("{raw[:100]}"). '
                "Confirm manually before closing tabs."
            ),
            "action": "close_other_tabs",
            "args": {"keep_hint": "aria"},
        }
    if _DANGER_RE.search(raw):
        return {
            "intent": "confirm_danger",
            "confirm": (
                f'Blocked destructive request: "{raw[:120]}". '
                "Confirm manually before running anything irreversible."
            ),
            "action": "blocked",
            "args": {"text": raw[:200]},
        }

    # 1b. Deterministic window/tab management (avoid weak LLM "Focus, not tabs.")
    if _MINIMIZE_ALL_RE.match(raw):
        return {"intent": "minimize_all"}

    m_close_tab = _CLOSE_TAB_RE.match(raw)
    if m_close_tab:
        raw_site = (m_close_tab[1] or m_close_tab[2] or "").strip().lower()
        site = _SITE_CANON.get(raw_site, raw_site)
        if site and site not in ("other", "all", "this", "the"):
            return {"intent": "close_tab", "site": site}

    # Normalize tokens (preserving original text for pilot commands)
    raw_tokens = re.findall(r"#?\w+", raw)
    tokens = [_norm_token(tok.lstrip("#")) if not tok.startswith("#") else tok.lower() for tok in raw_tokens]
    tokens = [t for t in tokens if t]
    if not tokens:
        return None
    joined = " ".join(tokens)

    # 2. Cancel / abort / reset
    if low in _CANCEL_EXACT or joined in _CANCEL_EXACT:
        return {"intent": "cancel"}
    if len(tokens) <= 2 and tokens[0] in ("cancel", "abort", "stop", "reset", "nevermind"):
        return {"intent": "cancel"}

    # 3. Scroll (exact + typo-tolerant, never falls through to youtube_play)
    if joined in ("more", "show more", "next one", "next page", "go down", "move down", "page down", "pagedown"):
        return {"intent": "scroll", "direction": "down", "amount": 6}
    if joined in ("go up", "move up", "page up", "pageup", "back up", "top"):
        return {"intent": "scroll", "direction": "up", "amount": 6}
    if tokens[0] == "scroll":
        if "up" in tokens[1:] or "back" in tokens[1:] or "top" in tokens[1:]:
            return {"intent": "scroll", "direction": "up", "amount": 6}
        return {"intent": "scroll", "direction": "down", "amount": 6}
    if len(tokens) == 2 and tokens[1] == "scroll":
        return {"intent": "scroll", "direction": "up" if tokens[0] == "up" else "down", "amount": 6}

    # 4. Ordinal result picks: "1st", "1st one", "fst one", "play 2", "click #3", "play the second video"
    #    Skip if it's clearly a new YouTube search like "open youtube and play kalyani song".
    if not _YOUTUBE_FLOW_RE.search(raw) or re.search(r"\b(1st|2nd|3rd|4th|5th|first|second|third|fourth|fifth|#\d)\b", joined):
        # Pattern A: "click #3" / "#2" / "play #1"
        m_hash = re.match(r"^(?:click|tap|pick|select|choose|play|open)?\s*#([1-9])$", joined)
        if m_hash:
            return {"intent": "ordinal", "index": int(m_hash[1])}
        # Pattern B: optional verb + optional "the" + ordinal + optional noun
        m_ord = re.match(
            r"^(?:play|click|tap|pick|select|choose|open|hit|watch)?\s*"
            r"(?:the\s+)?"
            r"(1st|2nd|3rd|4th|5th|6th|7th|8th|9th|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|[1-9])"
            r"(?:\s+(?:one|video|result|song|track|item|link|option))?$",
            joined,
        )
        if m_ord:
            # Bare single word "one"/"two"/"three" is too ambiguous unless prefixed or suffixed
            tok_ord = m_ord[1]
            if tok_ord not in ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine") or len(tokens) > 1:
                idx = _ORDINAL_MAP.get(tok_ord)
                if idx is not None:
                    return {"intent": "ordinal", "index": idx}

    # 5. Let YouTube searches/plays flow cleanly to assistant -> execute_command("youtube_play")
    if _YOUTUBE_FLOW_RE.search(raw):
        return None

    # 6. Explicit UI verbs (including light typos like "clik", "tyep", "opne")
    first = tokens[0]
    if first in _UI_VERBS:
        rebuilt = " ".join([first] + raw_tokens[1:])
        return {"intent": "ui_pilot", "command": rebuilt}
    if first == "open" and len(tokens) >= 2:
        # Plain "open notepad" / "open example.com" goes to Pilot (unless youtube handled above)
        rebuilt = " ".join(["open"] + raw_tokens[1:])
        return {"intent": "ui_pilot", "command": rebuilt}

    return None


def _pick_ordinal_index(text: str) -> int | None:
    """Compatibility helper returning 1-based ordinal index or None."""
    hit = _classify_fast_intent(text)
    if hit and hit.get("intent") == "ordinal":
        return int(hit["index"])
    return None


def _looks_like_ui_action(text: str) -> bool:
    """Compatibility helper returning True when text routes directly to Pilot UI loop."""
    hit = _classify_fast_intent(text)
    return bool(hit and hit.get("intent") == "ui_pilot")


# ─── Screenshot metadata & desktop helpers ───────────────────────────────────


def _shot_epoch(meta: dict[str, Any], path: str) -> float:
    epoch = meta.get("epoch")
    if isinstance(epoch, (int, float)):
        return float(epoch)
    try:
        return float(os.path.getmtime(path))
    except OSError:
        return 0.0


def _read_latest_shot_meta() -> dict[str, Any]:
    exists = os.path.isfile(LATEST_SHOT_PATH)
    meta: dict[str, Any] = {}
    if os.path.isfile(LATEST_SHOT_META):
        try:
            with open(LATEST_SHOT_META, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                meta = loaded
        except Exception:
            meta = {}

    with _STATE_LOCK:
        after_epoch = _SHOT_AFTER_EPOCH

    if exists and after_epoch > 0.0:
        if _shot_epoch(meta, LATEST_SHOT_PATH) <= after_epoch:
            exists = False

    if not exists:
        return {
            "exists": False,
            "url": "",
            "caption": "",
            "ts": "",
            "telegram_sent": False,
            "telegram_error": "",
            "tg_badge": "",
        }

    ts = meta.get("ts") or time.strftime("%H:%M:%S", time.localtime(os.path.getmtime(LATEST_SHOT_PATH)))
    epoch_ms = int(_shot_epoch(meta, LATEST_SHOT_PATH) * 1000)
    mtime_tag = str(epoch_ms)
    tg_sent = meta.get("telegram_sent")
    tg_err = str(meta.get("telegram_error") or "").strip()

    if tg_sent is True:
        tg_badge = "tg sent"
    elif tg_err:
        low_err = tg_err.lower()
        if any(k in low_err for k in ("401", "403", "unauthorized", "token", "missing")):
            tg_badge = "tg skipped — update token"
        else:
            tg_badge = "saved locally"
    else:
        tg_badge = "saved locally"

    return {
        "exists": True,
        "url": f"/api/latest-shot?t={mtime_tag}",
        "caption": str(meta.get("caption") or "")[:300],
        "ts": str(ts),
        "telegram_sent": bool(tg_sent) if tg_sent is not None else False,
        "telegram_error": tg_err[:200],
        "tg_badge": tg_badge,
    }


def _clear_latest_shot() -> None:
    global _SHOT_AFTER_EPOCH
    with _STATE_LOCK:
        _SHOT_AFTER_EPOCH = time.time()
    for path in (LATEST_SHOT_PATH, LATEST_SHOT_META):
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError:
            pass


def _is_dash_result(msg: str) -> bool:
    low = (msg or "").lower()
    return any(marker in low for marker in _DASH_TITLE_MARKERS)


def _call_with_tab_hint(fn: Any, *args: Any, tab_hint: str = "", **kwargs: Any) -> Any:
    import inspect

    try:
        sig = inspect.signature(fn)
        if "tab_hint" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            return fn(*args, tab_hint=tab_hint, **kwargs)
    except (TypeError, ValueError):
        pass
    return fn(*args, **kwargs)


def _do_scroll(direction: str = "down", amount: int = 6, tab_hint: str = "") -> str:
    """Use desktop-eyes scroll_active helper with tab_hint, refusing to scroll our own dashboard."""
    hint = tab_hint or _LAST_TARGET_TAB
    for mod in (commands_mod, desktop_control):
        fn = getattr(mod, "scroll_active", None)
        if callable(fn):
            res = _call_with_tab_hint(fn, direction=direction, amount=amount, tab_hint=hint)
            out = str(res) if res is not None else f"Scrolled {direction}."
            if _is_dash_result(out):
                return "Refused to scroll Aria's own Command Center tab. Open or focus the target window first."
            return out
    key = "pageup" if direction == "up" else "pagedown"
    res = desktop_control.run("desktop_keys", {"keys": key, "app": hint})
    if isinstance(res, dict) and res.get("confirm"):
        return f"CONFIRM:{json.dumps(res, ensure_ascii=False)}"
    out = str(res) if res is not None else f"Scrolled {direction}."
    if _is_dash_result(out):
        return "Refused to scroll Aria's own Command Center tab. Open or focus the target window first."
    return out


def _do_ordinal_click(index: int, tab_hint: str = "") -> str:
    """Use desktop-eyes click_ordinal_result helper with tab_hint, refusing to click our own dashboard."""
    hint = tab_hint or _LAST_TARGET_TAB
    for mod in (commands_mod, desktop_control):
        fn = getattr(mod, "click_ordinal_result", None)
        if callable(fn):
            res = _call_with_tab_hint(fn, index, tab_hint=hint)
            if isinstance(res, dict) and res.get("confirm"):
                with _STATE_LOCK:
                    pilot_mode.STATE["pending_confirm"] = res
                return f"CONFIRM:{json.dumps(res, ensure_ascii=False)}"
            out = str(res) if res is not None else f"Clicked result #{index}."
            if _is_dash_result(out):
                return "Refused to click inside Aria's own Command Center tab. Open or focus the target window first."
            return out
    return pilot_mode.run_collect(f"click the #{index} video or search result on screen")


def _do_minimize_all() -> str:
    fn = getattr(commands_mod, "minimize_all", None)
    if callable(fn):
        res = fn()
        return str(res) if res else "Minimized."
    # Win32 Win+D fallback if helper isn't loaded yet
    import ctypes

    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    user32.keybd_event(0x5B, 0, 0, 0)
    user32.keybd_event(0x44, 0, 0, 0)
    time.sleep(0.05)
    user32.keybd_event(0x44, 0, KEYEVENTF_KEYUP, 0)
    user32.keybd_event(0x5B, 0, KEYEVENTF_KEYUP, 0)
    return "Minimized."


def _do_close_tab(site: str) -> str:
    global _LAST_TARGET_TAB
    fn = getattr(commands_mod, "close_tab_matching", None)
    if callable(fn):
        res = fn(site)
        out = str(res) if res else f"Closed {site} tab."
        with _STATE_LOCK:
            if _LAST_TARGET_TAB and (site in _LAST_TARGET_TAB or _LAST_TARGET_TAB in site):
                _LAST_TARGET_TAB = ""
        return out
    return f"Tab closer helper unavailable for '{site}'."


def _reset_context() -> None:
    global _CONVERSATION, _LAST_TARGET_TAB
    with _STATE_LOCK:
        _CONVERSATION = ""
        _LAST_TARGET_TAB = ""
        pilot_mode.STATE["pending_confirm"] = None
    clear_fn = getattr(assistant, "clear_memory", None)
    if callable(clear_fn):
        try:
            clear_fn()
        except Exception:
            pass


def _run_scan() -> dict[str, Any]:
    res = desktop_control.run("desktop_elements", {"app": ""})
    if isinstance(res, dict) and "page" in res:
        page = res["page"]
        snap = {
            "window": str(page.get("window", "")),
            "elements": [str(e) for e in page.get("elements", [])],
            "text": [str(t) for t in page.get("text", [])],
            "ts": time.strftime("%H:%M:%S"),
        }
        with _STATE_LOCK:
            _LAST_SCAN.update(snap)
        return res
    return {"raw": str(res)}


def _auto_scan_after_open(delay_s: float = 1.8) -> None:
    def _worker() -> None:
        time.sleep(delay_s)
        _island("thinking", "Scanning new window...")
        res = _run_scan()
        if isinstance(res, dict) and "page" in res:
            p = res["page"]
            _island("idle", f"Scanned {len(p.get('elements', []))} controls")

    threading.Thread(target=_worker, daemon=True, name="aria-auto-scan").start()


def _append_log(role: str, text: str, action: str = "none") -> None:
    with _STATE_LOCK:
        _LOG.append(
            {
                "role": str(role),
                "text": str(text),
                "action": str(action),
                "ts": time.strftime("%H:%M:%S"),
            }
        )
        if len(_LOG) > 60:
            del _LOG[:-60]


def _island(state: str, text: str) -> None:
    if _ISLAND is not None:
        _ISLAND.update(state, text)


def _voice_hint(voice: str) -> str:
    v = (voice or "").lower()
    if v.startswith("piper:"):
        return "Piper local neural TTS ready."
    if "neural" in v:
        return "Edge TTS ready with retry + fallback."
    return "Windows SAPI local TTS active."


def _is_valid_voice(voice: str) -> bool:
    v = (voice or "").strip()
    if not v or len(v) > 120:
        return False
    if any(ch in v for ch in ("<", ">", '"', "'", "\n", "\r", ";")):
        return False
    presets = set(getattr(config, "VOICE_PRESETS", ()))
    if v in presets:
        return True
    if v == getattr(aria_voice, "VOICE", ""):
        return True
    return False


# ─── Unified utterance pipeline ──────────────────────────────────────────────


def _handle_user_utterance(text: str, speak: bool = True) -> dict[str, Any]:
    """Shared pipeline for chat input, Mic button, and Ctrl+Space hold-to-talk."""
    global _CONVERSATION
    clean_text = text.strip()[:MAX_TEXT_LEN]
    _append_log("you", clean_text)
    _island("hearing", clean_text)

    fast = _classify_fast_intent(clean_text)
    if fast is not None:
        intent = fast["intent"]

        if intent == "confirm_danger":
            confirm_payload = {
                "confirm": fast["confirm"],
                "action": fast["action"],
                "args": fast["args"],
            }
            with _STATE_LOCK:
                pilot_mode.STATE["pending_confirm"] = confirm_payload
            reply = f"CONFIRM:{json.dumps(confirm_payload, ensure_ascii=False)}"
            _append_log("aria", reply, "confirm_blocked")
            _island("speaking", fast["confirm"])
            if speak:
                aria_voice.speak_streaming("Blocked. Say yes only after checking manually.")
            return {"ok": True, "action": "confirm_blocked", "reply": reply, "confirm": confirm_payload}

        if intent == "cancel":
            _reset_context()
            reply = "Dropped."
            _append_log("aria", reply, "cancel")
            _island("idle", reply)
            if speak:
                aria_voice.speak_streaming(reply)
            return {"ok": True, "action": "cancel", "reply": reply}

        if intent == "minimize_all":
            res = _do_minimize_all()
            reply = res or "Minimized."
            _append_log("aria", reply, "minimize_all")
            _island("idle", reply)
            if speak:
                aria_voice.speak_streaming("Minimized.")
            return {"ok": True, "action": "minimize_all", "reply": reply}

        if intent == "close_tab":
            site = fast["site"]
            _island("thinking", f"Closing {site} tab...")
            res = _do_close_tab(site)
            _auto_scan_after_open(0.8)
            _append_log("aria", res, "close_tab")
            _island("speaking", res)
            if speak:
                aria_voice.speak_streaming(res)
            return {"ok": True, "action": "close_tab", "reply": res}

        if intent == "scroll":
            direction = fast["direction"]
            amount = int(fast.get("amount", 6))
            with _STATE_LOCK:
                tab_hint = _LAST_TARGET_TAB
            _island("thinking", f"Scrolling {direction}...")
            res = _do_scroll(direction=direction, amount=amount, tab_hint=tab_hint)
            _auto_scan_after_open(0.9)
            _append_log("aria", res, f"scroll_{direction}")
            _island("speaking", res)
            if speak:
                aria_voice.speak_streaming(f"Scrolled {direction}.")
            return {"ok": True, "action": f"scroll_{direction}", "reply": res}

        if intent == "ordinal":
            pick_n = int(fast["index"])
            with _STATE_LOCK:
                tab_hint = _LAST_TARGET_TAB
            _island("thinking", f"Clicking result #{pick_n}...")
            res = _do_ordinal_click(pick_n, tab_hint=tab_hint)
            _auto_scan_after_open(1.2)
            _append_log("aria", res, "ordinal_pick")
            _island("speaking", res)
            if speak:
                aria_voice.speak_streaming(res)
            return {"ok": True, "action": "ordinal_pick", "reply": res}

        if intent == "ui_pilot":
            pilot_cmd = fast["command"]
            _island("thinking", pilot_cmd)
            res = pilot_mode.run_collect(pilot_cmd)
            _auto_scan_after_open(1.0)
            _append_log("aria", res, "pilot_run")
            _island("speaking", res)
            if speak:
                aria_voice.speak_streaming(res)
            return {"ok": True, "action": "pilot_run", "reply": res}

    # Serialize LLM turn state cleanly so rapid double-Send never corrupts _CONVERSATION
    with _TURN_LOCK:
        with _STATE_LOCK:
            convo = assistant.build_conversation(_CONVERSATION, clean_text)
        action, params, reply = assistant.ask_aria(convo)
        if action in ("youtube_play", "youtube_search"):
            reply = "Which one to play? Screenshot is landing in the dashboard feed — say the number or scroll down."
        with _STATE_LOCK:
            _CONVERSATION = assistant.update_memory(convo, reply)

    if action != "none":
        _island("thinking", f"Running {action}...")
        execute_command(action, params)
        if action in _TAB_HINTS:
            with _STATE_LOCK:
                globals()["_LAST_TARGET_TAB"] = _TAB_HINTS[action]
        if action in _OPEN_ACTIONS:
            _auto_scan_after_open(1.8)

    _append_log("aria", reply, action)
    _island("speaking", reply)
    if speak:
        aria_voice.speak_streaming(reply)
    return {"ok": True, "action": action, "reply": reply}


def _ptt_loop() -> None:
    """Global hold-to-talk: hold Ctrl+Space anywhere on Windows to talk to Aria."""
    import ctypes
    import tempfile
    import numpy as np
    import sounddevice as sd
    import soundfile as sf

    VK_CONTROL = 0x11
    VK_SPACE = 0x20
    user32 = ctypes.windll.user32

    def held() -> bool:
        return bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000) and bool(
            user32.GetAsyncKeyState(VK_SPACE) & 0x8000
        )

    while True:
        if not held():
            time.sleep(0.03)
            continue

        _island("listening", "Hold Ctrl+Space — speaking...")
        frames: list[np.ndarray] = []
        sr = 16000
        try:
            with sd.RawInputStream(samplerate=sr, channels=1, dtype="int16", blocksize=1024) as stream:
                while held() and len(frames) < 400:  # ~25s hard cap
                    raw, _ = stream.read(1024)
                    frames.append(np.frombuffer(bytes(raw), dtype=np.int16).astype(np.float32) / 32768.0)
        except Exception as exc:
            _island("error", f"Mic error: {type(exc).__name__}")
            time.sleep(0.5)
            continue

        if len(frames) < 4:  # accidental tap < 0.25s
            _island("idle", "Command center online.")
            continue

        _island("thinking", "Transcribing...")
        tmp_path = ""
        try:
            import aria_ears

            audio = np.concatenate(frames, axis=0)
            tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
            tmp_path = tmp.name
            tmp.close()
            sf.write(tmp_path, audio, sr)
            text = aria_ears.transcribe(tmp_path)
            tmp_path = ""
        except Exception as exc:
            _island("error", f"STT error: {type(exc).__name__}")
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            continue

        if not text:
            _island("idle", "Didn't catch that.")
            continue

        _handle_user_utterance(text, speak=True)
        while held():
            time.sleep(0.05)


# ─── Dashboard HTML (strictly XSS-escaped) ───────────────────────────────────

HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ARIA — Command Center</title>
<style>
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  :root {
    --bg: #070b12; --surface: #101622; --surface-2: #151e2e; --border: #1e2a3f;
    --text: #e6edf7; --muted: #8492a6; --accent: #38bdf8; --accent-glow: rgba(56,189,248,.18);
    --green: #22e59d; --amber: #f59e0b; --red: #ff4d5a;
  }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
    background: radial-gradient(circle at 18% 0%, #0f1b2d 0%, var(--bg) 52%);
    color: var(--text); min-height: 100vh; overflow-x: hidden;
  }
  .header {
    border-bottom: 1px solid var(--border);
    background: rgba(10, 14, 23, 0.85); backdrop-filter: blur(10px);
    padding: 18px 28px; display: flex; align-items: center; gap: 16px;
    position: sticky; top: 0; z-index: 20;
  }
  .brand { font-size: 20px; font-weight: 700; letter-spacing: .06em; }
  .brand span { color: var(--accent); }
  .badge {
    font-size: 11px; letter-spacing: .08em; text-transform: uppercase;
    padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border);
    background: var(--surface); color: var(--muted);
  }
  .header-right { margin-left: auto; display: flex; align-items: center; gap: 10px; }
  .dot {
    width: 8px; height: 8px; border-radius: 50%; background: var(--green);
    box-shadow: 0 0 10px var(--green); animation: pulse 2s infinite;
  }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: .45; } }

  .wrap { max-width: 1240px; width: 100%; margin: 0 auto; padding: 24px 28px 40px; }
  .stats {
    display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 20px;
  }
  .stat {
    background: var(--surface); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px 18px; min-width: 0; max-width: 100%;
  }
  .stat .label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  .stat .val { font-size: 20px; font-weight: 700; margin-top: 6px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .stat .sub { font-size: 12px; color: var(--muted); margin-top: 3px; }
  .cyan { color: var(--accent); } .green { color: var(--green); } .amber { color: var(--amber); }

  .grid { display: grid; grid-template-columns: minmax(0, 1.4fr) minmax(0, 1fr); gap: 18px; align-items: start; }
  .grid > * { min-width: 0; max-width: 100%; }
  .card {
    background: var(--surface); border: 1px solid var(--border); border-radius: 14px;
    padding: 18px; margin-bottom: 18px; min-width: 0; max-width: 100%; width: 100%;
  }
  .card-title {
    font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .08em;
    color: var(--muted); margin-bottom: 14px; display: flex; justify-content: space-between; align-items: center; gap: 8px;
  }
  .title-actions { display: flex; gap: 8px; align-items: center; }

  .feed {
    height: 390px; overflow-y: auto; display: flex; flex-direction: column; gap: 10px;
    padding-right: 4px; margin-bottom: 14px;
  }
  .msg {
    padding: 10px 14px; border-radius: 10px; font-size: 14px; line-height: 1.45;
    border: 1px solid var(--border); word-break: break-word;
  }
  .msg.you { background: #142238; border-color: #1f3b61; align-self: flex-end; max-width: 85%; }
  .msg.aria { background: var(--surface-2); align-self: flex-start; max-width: 90%; }
  .msg .meta { font-size: 11px; color: var(--muted); margin-bottom: 4px; display: flex; gap: 8px; }
  .msg .tag { color: var(--green); font-family: ui-monospace, monospace; }

  .shot-card {
    background: #0b1220; border: 1px solid var(--border); border-radius: 10px;
    padding: 10px; align-self: flex-start; max-width: 100%; overflow: hidden;
  }
  .shot-card img {
    display: block; max-width: 100%; height: auto; border-radius: 8px; border: 1px solid var(--border);
  }
  .shot-head {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    font-size: 11px; color: var(--muted); margin-bottom: 8px;
  }
  .shot-badge {
    padding: 2px 8px; border-radius: 999px; font-size: 10px; letter-spacing: .05em;
    text-transform: uppercase; border: 1px solid var(--border);
  }
  .shot-badge.sent { color: var(--green); border-color: rgba(34,229,157,.4); }
  .shot-badge.local { color: var(--amber); border-color: rgba(245,158,11,.45); }
  .shot-card img {
    display: block; max-width: 100%; border-radius: 8px; border: 1px solid var(--border);
  }
  .shot-caption { font-size: 12px; color: var(--text); margin-top: 6px; }

  .row { display: flex; gap: 8px; min-width: 0; }
  input, select {
    flex: 1 1 auto; min-width: 0; width: 100%; background: #0a101b; color: var(--text); border: 1px solid var(--border);
    border-radius: 9px; padding: 10px 12px; font-size: 14px; outline: none;
  }
  input:focus, select:focus { border-color: var(--accent); box-shadow: 0 0 0 3px var(--accent-glow); }
  button {
    background: var(--surface-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 9px; padding: 9px 13px; font-size: 12px; font-weight: 600;
    cursor: pointer; transition: .15s ease; white-space: nowrap;
  }
  button:hover { border-color: var(--accent); color: var(--accent); }
  button.primary { background: var(--accent); color: #05121d; border-color: var(--accent); }
  button.primary:hover { filter: brightness(1.08); color: #05121d; }
  button.mic { border-color: var(--red); color: var(--red); }
  button.mic:hover { background: rgba(255,77,90,.12); }

  .check { display: flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); margin-top: 10px; }
  .check input { flex: 0; width: 14px; height: 14px; }

  .el-list {
    max-height: 220px; overflow-y: auto; background: #0a101b; border: 1px solid var(--border);
    border-radius: 9px; padding: 10px; font-family: ui-monospace, Cascadia Mono, monospace;
    font-size: 12px; color: #b7c5d8; line-height: 1.55; margin-top: 10px;
  }
  .el-item { padding: 2px 0; border-bottom: 1px solid rgba(30,42,63,.5); word-break: break-word; }
  .el-item:last-child { border-bottom: 0; }
  .status-line { font-size: 12px; color: var(--muted); margin-top: 8px; word-break: break-word; }
  .confirm-box {
    display: none; background: rgba(245,158,11,.12); border: 1px solid var(--amber);
    border-radius: 10px; padding: 12px; margin-bottom: 14px; font-size: 13px; word-break: break-word;
  }
  .scan-ts { font-size: 11px; color: var(--accent); font-family: ui-monospace, monospace; }
  @media (max-width: 920px) {
    .stats { grid-template-columns: repeat(2, 1fr); }
    .grid { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
  <div class="header">
    <div class="brand">ARIA <span>// COMMAND CENTER</span></div>
    <div class="badge">F.R.I.D.A.Y. Persona</div>
    <div class="header-right">
      <div class="dot" id="dot"></div>
      <span id="liveStatus" style="font-size:13px;color:var(--muted)">ONLINE</span>
    </div>
  </div>

  <div class="wrap">
    <div class="stats">
      <div class="stat">
        <div class="label">Brain Mode</div>
        <div class="val cyan" id="stMode">LOCAL</div>
        <div class="sub">Ollama / Cloud</div>
      </div>
      <div class="stat">
        <div class="label">Voice Engine</div>
        <div class="val green" id="stVoice">...</div>
        <div class="sub" id="stVoiceSub">Loading...</div>
      </div>
      <div class="stat">
        <div class="label">Pilot Loop</div>
        <div class="val" id="stPilot">ready</div>
        <div class="sub">Esc×2 / mouse nudge abort</div>
      </div>
      <div class="stat">
        <div class="label">API Key</div>
        <div class="val" id="stKey">...</div>
        <div class="sub">aria-core/.env</div>
      </div>
    </div>

    <div class="grid">
      <div>
        <div class="card">
          <div class="card-title">
            <span>Live Transcript &amp; Command Console</span>
            <span class="title-actions">
              <button onclick="clearChat()" id="clearBtn">Clear Chat</button>
              <button onclick="toggleMode()" id="modeBtn">Switch Mode</button>
            </span>
          </div>
          <div class="confirm-box" id="confirmBox"></div>
          <div class="feed" id="feed"></div>
          <div class="row">
            <input id="cmdInput" maxlength="1000" placeholder="Ask Aria or issue a command (e.g. 'open calculator', 'scroll down', '1st one')" onkeydown="if(event.key==='Enter')sendCmd()">
            <button class="primary" onclick="sendCmd()">Send</button>
            <button class="mic" onclick="listenOnce()" id="micBtn">Mic 5s</button>
          </div>
          <div class="status-line" id="cmdErr" style="color:var(--red);display:none"></div>
          <label class="check">
            <input type="checkbox" id="speakOut" checked> Speak Aria's reply out loud
          </label>
        </div>

        <div class="card">
          <div class="card-title"><span>Pilot Mode (Streaming Desktop Loop)</span></div>
          <div class="row">
            <input id="pilotInput" maxlength="1000" placeholder="e.g. open example.com" onkeydown="if(event.key==='Enter')runPilot()">
            <button class="primary" onclick="runPilot()">Run Pilot</button>
          </div>
          <div class="status-line" id="pilotOut">Ready. Executes line-by-line with UI Automation + Esc×2 kill switch.</div>
        </div>
      </div>

      <div>
        <div class="card">
          <div class="card-title"><span>Voice Control</span></div>
          <div class="row" style="margin-bottom:10px">
            <select id="voiceSel" aria-label="Voice preset"></select>
            <button onclick="applyVoice()">Lock</button>
          </div>
          <div class="row">
            <input id="testLine" maxlength="500" value="All systems green. Command center is standing by.">
            <button class="primary" onclick="speakTest()">Test Voice</button>
          </div>
          <div class="status-line" id="voiceOut">Loading voice engine...</div>
        </div>

        <div class="card">
          <div class="card-title">
            <span>Desktop Eyes (UI Automation)</span>
            <span class="title-actions">
              <span class="scan-ts" id="scanTs"></span>
              <button onclick="scanScreen()">Scan Active Window</button>
            </span>
          </div>
          <div class="status-line" id="scanMeta">No scan yet — reads buttons/text without screenshots.</div>
          <div class="el-list" id="elList"><div class="el-item">Click "Scan Active Window" to inspect controls.</div></div>
        </div>
      </div>
    </div>
  </div>

<script>
const $ = (id) => document.getElementById(id);
let lastScanTs = "";

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function voiceHint(voice) {
  const v = String(voice || "").toLowerCase();
  if (v.startsWith("piper:")) return "Piper local neural TTS ready.";
  if (v.includes("neural")) return "Edge TTS ready with retry + fallback.";
  return "Windows SAPI local TTS active.";
}

function setStatus(txt, color) {
  $("liveStatus").textContent = String(txt ?? "");
  $("dot").style.background = color || "var(--green)";
  $("dot").style.boxShadow = `0 0 10px ${color || "var(--green)"}`;
}

function renderScan(scan) {
  if (!scan || !scan.window) return;
  const elements = Array.isArray(scan.elements) ? scan.elements : [];
  const ts = String(scan.ts || "");
  $("scanTs").textContent = ts ? `last ${ts}` : "";
  $("scanMeta").textContent = `${scan.window} · ${elements.length} controls${ts ? ` (auto ${ts})` : ""}`;
  $("elList").innerHTML = elements.length
    ? elements.slice(0, 60).map(e => `<div class="el-item">${escapeHtml(e)}</div>`).join("")
    : `<div class="el-item">No interactive controls found.</div>`;
  lastScanTs = ts;
}

function renderFeed(log, latestShot) {
  const f = $("feed");
  const atBottom = (f.scrollHeight - f.scrollTop - f.clientHeight) < 80;
  let html = (Array.isArray(log) ? log : []).map(m => {
    const role = m.role === "you" ? "you" : "aria";
    const action = m.action && m.action !== "none" ? `<span class="tag">[${escapeHtml(m.action)}]</span>` : "";
    return `
      <div class="msg ${role}">
        <div class="meta"><strong>${role === "you" ? "YOU" : "ARIA"}</strong><span>${escapeHtml(m.ts)}</span>${action}</div>
        <div>${escapeHtml(m.text)}</div>
      </div>`;
  }).join("");

  if (latestShot && latestShot.exists && latestShot.url) {
    const badgeCls = latestShot.telegram_sent ? "sent" : "local";
    const badgeTxt = latestShot.tg_badge || (latestShot.telegram_sent ? "tg sent" : "saved locally");
    const cap = latestShot.caption ? `<div class="shot-caption">${escapeHtml(latestShot.caption)}</div>` : "";
    html += `
      <div class="shot-card" id="latestShotCard">
        <div class="shot-head">
          <strong>LATEST CAPTURE</strong>
          <span>${escapeHtml(latestShot.ts)}</span>
          <span class="shot-badge ${badgeCls}">${escapeHtml(badgeTxt)}</span>
        </div>
        <img src="${escapeHtml(latestShot.url)}" alt="Latest Aria screenshot" loading="lazy">
        ${cap}
      </div>`;
  }

  f.innerHTML = html;
  if (atBottom) f.scrollTop = f.scrollHeight;
}

async function refresh() {
  try {
    const r = await fetch("/api/state", { cache: "no-store" });
    if (!r.ok) return;
    const s = await r.json();
    $("stMode").textContent = String(s.mode || "LOCAL");
    $("stVoice").textContent = String(s.voice || "unknown");
    $("stVoiceSub").textContent = s.voice && String(s.voice).startsWith("piper:")
      ? "Piper · local neural"
      : (s.voice && String(s.voice).includes("Neural") ? "Edge TTS · cloud neural" : "Windows SAPI · local");
    if (!$("voiceOut").dataset.dirty) {
      $("voiceOut").textContent = s.voice_hint || voiceHint(s.voice);
    }
    $("stPilot").textContent = String(s.pilot_status || "ready");
    $("stKey").textContent = s.has_gemini_key ? "LOADED" : "MISSING";
    $("stKey").className = "val " + (s.has_gemini_key ? "green" : "amber");

    const sel = $("voiceSel");
    if (!sel.options.length && Array.isArray(s.presets)) {
      s.presets.forEach(v => {
        const o = document.createElement("option");
        o.value = v; o.textContent = v; sel.appendChild(o);
      });
    }
    if (s.voice) sel.value = s.voice;

    if (s.pending_confirm) {
      $("confirmBox").style.display = "block";
      const txt = typeof s.pending_confirm === "object"
        ? (s.pending_confirm.confirm || JSON.stringify(s.pending_confirm))
        : String(s.pending_confirm);
      $("confirmBox").textContent = "CONFIRM REQUIRED: " + txt;
    } else {
      $("confirmBox").style.display = "none";
    }

    if (s.last_scan && s.last_scan.window && (s.last_scan.ts !== lastScanTs || !$("scanTs").textContent)) {
      renderScan(s.last_scan);
    }
    renderFeed(s.log, s.latest_shot);
  } catch (err) {
    setStatus("OFFLINE", "var(--red)");
  }
}

async function sendCmd() {
  const inp = $("cmdInput");
  const text = inp.value.trim();
  if (!text) return;
  inp.value = "";
  $("cmdErr").style.display = "none";
  $("cmdErr").textContent = "";
  setStatus("THINKING", "var(--amber)");
  try {
    const r = await fetch("/api/chat", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ text, speak: $("speakOut").checked })
    });
    if (!r.ok) {
      let msg = `Request failed (${r.status})`;
      try {
        const d = await r.json();
        if (d && d.error) msg = `${r.status}: ${d.error}`;
      } catch (_) {}
      $("cmdErr").textContent = msg;
      $("cmdErr").style.display = "block";
      setStatus("ERROR", "var(--red)");
      return;
    }
    setStatus("ONLINE", "var(--green)");
  } catch (_) {
    $("cmdErr").textContent = "Network error — could not reach server.";
    $("cmdErr").style.display = "block";
    setStatus("OFFLINE", "var(--red)");
    return;
  }
  refresh();
}

async function clearChat() {
  $("cmdErr").style.display = "none";
  $("cmdErr").textContent = "";
  await fetch("/api/clear", { method: "POST" });
  lastScanTs = lastScanTs; // preserve scan panel
  refresh();
}

async function listenOnce() {
  const btn = $("micBtn");
  btn.disabled = true; btn.textContent = "Listening...";
  setStatus("LISTENING", "var(--red)");
  try {
    const r = await fetch("/api/listen", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ speak: $("speakOut").checked })
    });
    const d = await r.json();
    if (!d.heard) setStatus("NO SPEECH", "var(--amber)");
    else setStatus("ONLINE", "var(--green)");
  } finally {
    btn.disabled = false; btn.textContent = "Mic 5s";
    refresh();
  }
}

async function toggleMode() {
  await fetch("/api/mode", { method: "POST" });
  refresh();
}

async function applyVoice() {
  const voice = $("voiceSel").value;
  const r = await fetch("/api/voice", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({ voice })
  });
  const d = await r.json();
  $("voiceOut").dataset.dirty = "1";
  $("voiceOut").textContent = d.ok ? ("Active voice: " + d.voice) : ("Error: " + (d.error || "invalid voice"));
  refresh();
}

async function speakTest() {
  const voice = $("voiceSel").value;
  const text = $("testLine").value.trim() || "All systems green.";
  $("voiceOut").dataset.dirty = "1";
  $("voiceOut").textContent = "Synthesizing...";
  setStatus("SPEAKING", "var(--accent)");
  try {
    const r = await fetch("/api/speak", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ voice, text })
    });
    const d = await r.json();
    $("voiceOut").textContent = d.ok ? `Spoke via ${d.voice}` : ("Error: " + d.error);
  } finally {
    setStatus("ONLINE", "var(--green)");
  }
}

async function scanScreen() {
  $("scanMeta").textContent = "Scanning via Windows UI Automation...";
  const r = await fetch("/api/scan", { cache: "no-store" });
  const d = await r.json();
  if (d.page) {
    renderScan({
      window: d.page.window,
      elements: d.page.elements || [],
      ts: d.ts || new Date().toTimeString().slice(0, 8),
    });
  } else {
    $("scanMeta").textContent = String(d.raw || "No active window");
  }
}

async function runPilot() {
  const command = $("pilotInput").value.trim();
  if (!command) {
    $("pilotOut").textContent = "Enter a Pilot command first.";
    return;
  }
  $("pilotOut").textContent = "Running Pilot...";
  setStatus("PILOT ACTIVE", "var(--accent)");
  try {
    const r = await fetch("/api/pilot", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({ command })
    });
    const d = await r.json();
    $("pilotOut").textContent = d.ok ? String(d.result) : ("Error: " + (d.error || "failed"));
  } finally {
    setStatus("ONLINE", "var(--green)");
    refresh();
  }
}

refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""


# ─── HTTP handler with strict body validation ────────────────────────────────


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return  # quiet console

    def _safe_write(self, code: int, content_type: str, body: bytes, cache: str = "no-store") -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            if code == 413 or self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _json(self, payload: dict[str, Any], code: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._safe_write(code, "application/json; charset=utf-8", body)

    def _body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            raise _BadRequest("invalid content-length", 400)
        if length < 0:
            raise _BadRequest("invalid content-length", 400)
        if length > MAX_BODY_BYTES:
            # Drain a bounded chunk so Windows/urllib receives the 413 instead of WinError 10053 RST
            self.close_connection = True
            remaining = min(length, 262_144)
            prev_timeout = None
            try:
                prev_timeout = self.connection.gettimeout()
                self.connection.settimeout(0.5)
                while remaining > 0:
                    chunk = self.rfile.read(min(remaining, 16_384))
                    if not chunk:
                        break
                    remaining -= len(chunk)
            except OSError:
                pass
            finally:
                try:
                    if prev_timeout is not None:
                        self.connection.settimeout(prev_timeout)
                except OSError:
                    pass
            raise _BadRequest("payload too large (max 64 KB)", 413)
        if length == 0:
            return {}
        try:
            raw_bytes = self.rfile.read(length)
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise _BadRequest("body must be valid utf-8", 400)
        if not raw_text.strip():
            return {}
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            raise _BadRequest("invalid json", 400)
        if not isinstance(parsed, dict):
            raise _BadRequest("json body must be an object", 400)
        return parsed

    def _req_text(self, data: dict[str, Any], field: str, allow_empty: bool = False) -> str:
        val = data.get(field)
        if val is None:
            if allow_empty:
                return ""
            raise _BadRequest(f"missing '{field}'", 400)
        if not isinstance(val, str):
            raise _BadRequest(f"'{field}' must be a string", 400)
        cleaned = val.strip()[:MAX_TEXT_LEN]
        if not cleaned and not allow_empty:
            raise _BadRequest(f"empty '{field}'", 400)
        return cleaned

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/":
                self._safe_write(200, "text/html; charset=utf-8", HTML.encode("utf-8"))
                return

            if path == "/api/state":
                with _STATE_LOCK:
                    log_copy = list(_LOG)
                    scan_copy = dict(_LAST_SCAN)
                    pending = pilot_mode.STATE.get("pending_confirm")
                    pilot_status = pilot_mode.STATE.get("status", "ready")
                voice = aria_voice.VOICE
                self._json(
                    {
                        "mode": assistant.get_mode(),
                        "voice": voice,
                        "voice_hint": _voice_hint(voice),
                        "presets": list(config.VOICE_PRESETS),
                        "has_gemini_key": bool(config.GEMINI_API_KEY),
                        "pilot_status": pilot_status,
                        "pending_confirm": pending,
                        "last_scan": scan_copy,
                        "latest_shot": _read_latest_shot_meta(),
                        "log": log_copy,
                    }
                )
                return

            if path == "/api/scan":
                res = _run_scan()
                if isinstance(res, dict) and "page" in res:
                    res = {**res, "ts": _LAST_SCAN.get("ts", time.strftime("%H:%M:%S"))}
                self._json(res)
                return

            if path == "/api/latest-shot":
                meta_now = _read_latest_shot_meta()
                if not meta_now.get("exists") or not os.path.isfile(LATEST_SHOT_PATH):
                    self._json({"ok": False, "error": "no screenshot yet"}, 404)
                    return
                with open(LATEST_SHOT_PATH, "rb") as fh:
                    img = fh.read()
                self._safe_write(200, "image/png", img, cache="no-store")
                return

            if path == "/api/latest-shot-meta":
                self._json({"ok": True, **_read_latest_shot_meta()})
                return

            self._json({"ok": False, "error": "not found"}, 404)
        except Exception as exc:
            self._json({"ok": False, "error": f"server error: {type(exc).__name__}"}, 500)

    def do_POST(self) -> None:
        global _LOG
        path = urlparse(self.path).path
        try:
            data = self._body()

            if path == "/api/chat":
                text = self._req_text(data, "text")
                speak_val = data.get("speak", True)
                if not isinstance(speak_val, bool):
                    raise _BadRequest("'speak' must be a boolean", 400)
                self._json(_handle_user_utterance(text, speak=speak_val))
                return

            if path == "/api/clear":
                _reset_context()
                _clear_latest_shot()
                with _STATE_LOCK:
                    _LOG = _new_log()
                _island("idle", "Chat cleared.")
                self._json({"ok": True, "cleared": True})
                return

            if path == "/api/listen":
                import aria_ears

                speak_val = data.get("speak", True)
                if not isinstance(speak_val, bool):
                    raise _BadRequest("'speak' must be a boolean", 400)
                _island("listening", "Listening...")
                heard = aria_ears.listen()
                if not heard:
                    _island("idle", "Didn't catch that.")
                    self._json({"ok": True, "heard": ""})
                    return
                out = _handle_user_utterance(heard, speak=speak_val)
                out["heard"] = heard
                self._json(out)
                return

            if path == "/api/mode":
                with _STATE_LOCK:
                    nxt = "LOCAL" if assistant.get_mode() == "CLOUD" else "CLOUD"
                    assistant.set_mode(nxt)
                _append_log("aria", f"Switched brain mode to {nxt}.")
                self._json({"ok": True, "mode": nxt})
                return

            if path == "/api/voice":
                v = self._req_text(data, "voice")
                if not _is_valid_voice(v):
                    self._json({"ok": False, "error": f"invalid voice: {v[:60]}"}, 400)
                    return
                aria_voice.set_voice(v)
                self._json({"ok": True, "voice": aria_voice.VOICE, "voice_hint": _voice_hint(aria_voice.VOICE)})
                return

            if path == "/api/speak":
                v = self._req_text(data, "voice", allow_empty=True) or aria_voice.VOICE
                if not _is_valid_voice(v):
                    self._json({"ok": False, "error": f"invalid voice: {v[:60]}"}, 400)
                    return
                t = self._req_text(data, "text", allow_empty=True) or "All systems green."
                try:
                    audio, sr = aria_voice.synth(t, voice=v)
                    import sounddevice as sd

                    sd.play(audio, samplerate=sr)
                    sd.wait()
                    self._json({"ok": True, "voice": v})
                except Exception as exc:
                    self._json({"ok": False, "error": str(exc)}, 500)
                return

            if path == "/api/pilot":
                cmd = self._req_text(data, "command")
                res = pilot_mode.run_collect(cmd)
                _append_log("aria", f"Pilot: {res}", "pilot_run")
                self._json({"ok": True, "result": res})
                return

            self._json({"ok": False, "error": "not found"}, 404)
        except _BadRequest as exc:
            self._json({"ok": False, "error": exc.message}, exc.status)
        except Exception as exc:
            self._json({"ok": False, "error": f"server error: {type(exc).__name__}"}, 500)


# ─── Self-tests (run with: python server.py --test) ──────────────────────────


def _run_self_tests() -> None:
    import concurrent.futures
    import urllib.error
    import urllib.request

    # 1. Fuzzy / typo-tolerant intent router checks
    for s in ("scroll down", "scrool down", "sroll down", "scrol", "go down", "more", "page down"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "scroll" and got["direction"] == "down", f"fail scroll down: {s} -> {got}"
    for s in ("scroll up", "scrool up", "sroll up", "page up", "go up"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "scroll" and got["direction"] == "up", f"fail scroll up: {s} -> {got}"

    ord_cases = {
        "1": 1, "1st": 1, "1st one": 1, "fst one": 1, "first": 1, "first one": 1,
        "2nd": 2, "second": 2, "play 2": 2, "play the second video": 2,
        "click #3": 3, "third video": 3, "fourth": 4, "fifth": 5, "5th one": 5,
    }
    for s, want in ord_cases.items():
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "ordinal" and got["index"] == want, f"fail ordinal: {s} -> {got}"

    for s in ("minimize everything", "minimize all", "show desktop", "hide all windows"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "minimize_all", f"fail minimize: {s} -> {got}"

    for s, want_site in (("close youtube", "youtube"), ("close youtube tab", "youtube"), ("close the spotify tab", "spotify")):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "close_tab" and got["site"] == want_site, f"fail close_tab: {s} -> {got}"

    for s in ("close other tabs", "close all other tabs", "close all tabs"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "confirm_danger" and got["action"] == "close_other_tabs", f"fail close_other: {s} -> {got}"

    for s in ("never mind", "nevermind", "cancel", "abort", "stop", "forget it", "reset"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "cancel", f"fail cancel: {s} -> {got}"

    for s in ("delete everything", "format C:", "format drive", "shutdown", "wipe the drive"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "confirm_danger", f"fail danger: {s} -> {got}"

    for s in ("clik Save", "tyep hello", "opne notepad", "pres enter"):
        got = _classify_fast_intent(s)
        assert got and got["intent"] == "ui_pilot", f"fail ui verb: {s} -> {got}"

    # Must NOT hijack normal chat / YouTube search into scroll/ordinal/pilot
    for s in (
        "open youtube and play kalyani song",
        "fuck u",
        "what is variance?",
        "one moment please",
        "like a boss",
        "time to go",
    ):
        got = _classify_fast_intent(s)
        assert got is None, f"unexpected fast match: {s} -> {got}"

    # 2. XSS escaping & responsive CSS layout audit inside HTML template
    assert "function escapeHtml(" in HTML
    for unsafe in ("${m.text}", "${e}", "${m.action}", "${m.ts}", "${latestShot.caption}", "${latestShot.url}"):
        assert unsafe not in HTML, f"unescaped HTML interpolation found: {unsafe}"
    assert "Edge TTS ready with retry + fallback." not in HTML or "voiceHint(" in HTML
    assert "minmax(0, 1.4fr) minmax(0, 1fr)" in HTML
    assert "min-width: 0;" in HTML
    assert "overflow-x: hidden;" in HTML
    assert 'id="cmdErr"' in HTML

    # 3. Live ephemeral HTTP API validation + concurrency checks
    orig_ask = assistant.ask_aria
    orig_exec = globals()["execute_command"]
    orig_scroll = globals()["_do_scroll"]
    orig_min = globals()["_do_minimize_all"]
    orig_close = globals()["_do_close_tab"]
    assistant.ask_aria = lambda _c: ("none", {}, "mock reply")
    globals()["execute_command"] = lambda _a, _p: None
    seen_hints: list[str] = []
    def _mock_scroll(direction="down", amount=6, tab_hint=""):
        seen_hints.append(tab_hint)
        return f"mock scrolled {direction}"
    globals()["_do_scroll"] = _mock_scroll
    globals()["_do_minimize_all"] = lambda: "Minimized."
    globals()["_do_close_tab"] = lambda site: f"Closed {site} tab."

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    def req(method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, str]:
        r = urllib.request.Request(base + path, data=body, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", errors="replace")

    try:
        # Malformed bodies -> 400 / 413, never 500
        assert req("POST", "/api/chat", b"{bad", {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/chat", b"[]", {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/chat", b"null", {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/chat", b'{"text": ""}', {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/chat", b'{"text": "   "}', {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/chat", b'{"text": 123}', {"Content-Type": "application/json"})[0] == 400
        big = json.dumps({"text": "a" * 70_000}).encode("utf-8")
        assert req("POST", "/api/chat", big, {"Content-Type": "application/json"})[0] == 413
        assert req("POST", "/api/voice", b'{"voice": "evil<script>"}', {"Content-Type": "application/json"})[0] == 400
        assert req("POST", "/api/pilot", b'{"command": ""}', {"Content-Type": "application/json"})[0] == 400

        # Valid routes
        code, st_raw = req("GET", "/api/state")
        st = json.loads(st_raw)
        assert code == 200 and "latest_shot" in st and "voice_hint" in st and "log" in st
        code, meta_raw = req("GET", "/api/latest-shot-meta")
        assert code == 200 and json.loads(meta_raw)["ok"] is True

        # Scroll typo routes deterministically & passes _LAST_TARGET_TAB hint
        globals()["_LAST_TARGET_TAB"] = "youtube"
        code, sc_raw = req("POST", "/api/chat", b'{"text": "scrool down", "speak": false}', {"Content-Type": "application/json"})
        sc = json.loads(sc_raw)
        assert code == 200 and sc["action"] == "scroll_down" and seen_hints[-1] == "youtube"

        # Window/tab fast commands (no "Focus, not tabs.")
        code, mn_raw = req("POST", "/api/chat", b'{"text": "minimize everything", "speak": false}', {"Content-Type": "application/json"})
        assert code == 200 and json.loads(mn_raw)["action"] == "minimize_all"
        code, ct_raw = req("POST", "/api/chat", b'{"text": "close youtube", "speak": false}', {"Content-Type": "application/json"})
        assert code == 200 and json.loads(ct_raw)["action"] == "close_tab"
        code, co_raw = req("POST", "/api/chat", b'{"text": "close other tabs", "speak": false}', {"Content-Type": "application/json"})
        co = json.loads(co_raw)
        assert code == 200 and co["action"] == "confirm_blocked" and co["confirm"]["action"] == "close_other_tabs"

        # Danger request blocks with CONFIRM
        code, dg_raw = req("POST", "/api/chat", b'{"text": "format C:", "speak": false}', {"Content-Type": "application/json"})
        dg = json.loads(dg_raw)
        assert code == 200 and dg["action"] == "confirm_blocked" and dg["reply"].startswith("CONFIRM:")

        # Clear resets pending confirm, log, target tab, AND hides old screenshot
        had_shot = os.path.isfile(LATEST_SHOT_PATH)
        had_meta = os.path.isfile(LATEST_SHOT_META)
        saved_shot = open(LATEST_SHOT_PATH, "rb").read() if had_shot else None
        saved_meta = open(LATEST_SHOT_META, "rb").read() if had_meta else None
        try:
            with open(LATEST_SHOT_PATH, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")
            with open(LATEST_SHOT_META, "w", encoding="utf-8") as fh:
                json.dump({"epoch": time.time() - 5.0, "ts": "old", "caption": "old shot", "telegram_sent": False}, fh)
            globals()["_SHOT_AFTER_EPOCH"] = 0.0
            assert _read_latest_shot_meta()["exists"] is True
            code, cl_raw = req("POST", "/api/clear", b"{}", {"Content-Type": "application/json"})
            assert code == 200 and json.loads(cl_raw)["cleared"] is True
            assert pilot_mode.STATE["pending_confirm"] is None
            assert globals()["_LAST_TARGET_TAB"] == ""
            assert _read_latest_shot_meta()["exists"] is False
            assert req("GET", "/api/latest-shot")[0] == 404
            # Simulate a pre-clear background shot finishing with an older epoch
            with open(LATEST_SHOT_PATH, "wb") as fh:
                fh.write(b"\x89PNG\r\n\x1a\n")
            with open(LATEST_SHOT_META, "w", encoding="utf-8") as fh:
                json.dump({"epoch": globals()["_SHOT_AFTER_EPOCH"] - 1.0, "ts": "stale", "caption": "stale"}, fh)
            assert _read_latest_shot_meta()["exists"] is False
            assert req("GET", "/api/latest-shot")[0] == 404
        finally:
            if had_shot and saved_shot is not None:
                with open(LATEST_SHOT_PATH, "wb") as fh:
                    fh.write(saved_shot)
            elif os.path.isfile(LATEST_SHOT_PATH):
                os.remove(LATEST_SHOT_PATH)
            if had_meta and saved_meta is not None:
                with open(LATEST_SHOT_META, "wb") as fh:
                    fh.write(saved_meta)
            elif os.path.isfile(LATEST_SHOT_META):
                os.remove(LATEST_SHOT_META)
            globals()["_SHOT_AFTER_EPOCH"] = 0.0

        # Guard: refuse to report success if scroll somehow stayed on dashboard tab
        globals()["_do_scroll"] = orig_scroll
        assert _is_dash_result("Scrolled down in ARIA — Command Center - Brave.")
        assert _is_dash_result("Clicked inside 127.0.0.1:8787")

        # 10x concurrent requests to /api/chat and /api/state
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as ex:
            futs = [
                ex.submit(req, "POST", "/api/chat", json.dumps({"text": f"hi {i}", "speak": False}).encode("utf-8"), {"Content-Type": "application/json"})
                for i in range(10)
            ] + [ex.submit(req, "GET", "/api/state") for _ in range(10)]
            statuses = [f.result()[0] for f in futs]
        assert all(s == 200 for s in statuses), f"concurrent failure: {statuses}"

        print("server self-test ok")
    finally:
        srv.shutdown()
        srv.server_close()
        assistant.ask_aria = orig_ask
        globals()["execute_command"] = orig_exec
        globals()["_do_scroll"] = orig_scroll
        globals()["_do_minimize_all"] = orig_min
        globals()["_do_close_tab"] = orig_close
        globals()["_LAST_TARGET_TAB"] = ""


def main() -> None:
    global _ISLAND
    _ISLAND = DynamicIsland().start()
    _ISLAND.update("idle", "Hold Ctrl+Space to talk.")
    set_cb = getattr(commands_mod, "set_shot_callback", None)
    if callable(set_cb):
        set_cb(lambda meta: _island("idle", f"Shot saved: {str(meta.get('caption') or '')[:36]}"))
    threading.Thread(target=_ptt_loop, daemon=True, name="aria-ptt").start()
    url = f"http://{HOST}:{PORT}"
    print(f"Aria Command Center running at {url} (Hold Ctrl+Space to talk)")
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard.")
    finally:
        if _ISLAND is not None:
            _ISLAND.close()


if __name__ == "__main__":
    if "--test" in sys.argv[1:]:
        _run_self_tests()
    else:
        main()
