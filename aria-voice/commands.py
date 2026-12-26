# -*- coding: utf-8 -*-
# ─── commands.py ──────────────────────────────────────────
# Handles all PC-level actions for Aria.
# Receives (action, params) from assistant.py and executes them.
#
# Key fixes vs previous version:
#  1. screenshot   — silent PIL ImageGrab. Zero cmd/console window popup.
#  2. open_app     — resolves real .exe paths; falls back to MS-Store URIs
#                    then web. No more subprocess(string) → cmd.exe flash.
#  3. open_game    — added to execute_command.
#  4. spotify_play — launches Spotify URI then fires VK_MEDIA_PLAY_PAUSE.
#  5. WhatsApp     — opens app natively; wa.me deeplink for direct messages.
#  6. volume       — uses pycaw (Windows Core Audio) with nircmd fallback.
#  7. zip_files    — compresses sources into a .zip archive.
#  8. convert_pdf  — converts .docx / .txt files to PDF.

import os
import re
import glob
import subprocess
import webbrowser
import datetime
import time
import ctypes
import zipfile
from pathlib import Path
from urllib.parse import quote
from rich.console import Console

from config import ALLOWED_ACTIONS

console = Console()


# ═══════════════════════════════════════════════════════════
#  HELPERS
# ═══════════════════════════════════════════════════════════

def open_website(link: str):
    """Opens a URL in the default browser (no visible console window)."""
    try:
        webbrowser.open(link)
    except Exception as e:
        console.print(f"[bold yellow][system]: couldn't open link — {e}[/bold yellow]")


DASHBOARD_DIR = Path(r"D:\Project Aria\aria-dashboard")
LATEST_SHOT_PATH = DASHBOARD_DIR / "latest_shot.png"
LATEST_SHOT_META = DASHBOARD_DIR / "latest_shot.json"

_SHOT_CALLBACK = None  # optional callable(meta: dict) registered by dashboard server


def set_shot_callback(cb) -> None:
    """Register an optional callback invoked with metadata whenever latest_shot updates."""
    global _SHOT_CALLBACK
    _SHOT_CALLBACK = cb


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)


def _save_latest_shot(
    png_bytes: bytes | None,
    caption: str,
    *,
    telegram_sent: bool = False,
    telegram_error: str = "",
    on_shot_callback=None,
) -> dict:
    """Atomically write latest_shot.png (when provided) and latest_shot.json metadata."""
    import json

    if png_bytes is not None:
        _atomic_write_bytes(LATEST_SHOT_PATH, png_bytes)
    meta = {
        "path": str(LATEST_SHOT_PATH),
        "caption": str(caption or "")[:500],
        "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "epoch": time.time(),
        "telegram_sent": bool(telegram_sent),
        "telegram_error": str(telegram_error or "")[:200],
    }
    _atomic_write_bytes(
        LATEST_SHOT_META,
        json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
    )
    cb = on_shot_callback or _SHOT_CALLBACK
    if callable(cb):
        try:
            cb(dict(meta))
        except Exception:
            pass
    return meta


def _safe_tg_err(exc: Exception, token: str) -> str:
    msg = f"{type(exc).__name__}"
    if token and token in str(exc):
        return msg
    return msg


def _upload_shot_to_telegram(
    png_bytes: bytes,
    caption: str,
    *,
    filename: str = "youtube.png",
    on_shot_callback=None,
) -> None:
    """Persist png_bytes locally for the dashboard, then attempt Telegram sendPhoto safely."""
    import io
    import requests

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("MY_TELEGRAM_USER_ID", "").strip()
    if not token or not chat_id:
        _save_latest_shot(
            png_bytes,
            caption,
            telegram_sent=False,
            telegram_error="missing token/chat_id",
            on_shot_callback=on_shot_callback,
        )
        console.print("[dim yellow]\\[shot]: saved locally (Telegram not configured).[/dim yellow]")
        return

    _save_latest_shot(
        png_bytes,
        caption,
        telegram_sent=False,
        telegram_error="sending",
        on_shot_callback=on_shot_callback,
    )

    tg_sent = False
    tg_error = ""
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendPhoto",
            data={"chat_id": chat_id, "caption": caption[:1000]},
            files={"photo": (filename, io.BytesIO(png_bytes), "image/png")},
            timeout=15,
        )
        if 200 <= resp.status_code < 300:
            tg_sent = True
            console.print("[dim green]\\[telegram]: screenshot sent.[/dim green]")
        elif resp.status_code == 401:
            tg_error = "http 401 unauthorized (update token)"
            console.print("[dim yellow]\\[telegram]: 401 unauthorized — saved locally only.[/dim yellow]")
        else:
            tg_error = f"http {resp.status_code}"
            console.print(f"[dim yellow]\\[telegram]: {tg_error} — saved locally only.[/dim yellow]")
    except Exception as exc:
        tg_error = _safe_tg_err(exc, token)
        console.print(f"[dim yellow]\\[telegram]: screenshot failed — {tg_error} (saved locally).[/dim yellow]")

    _save_latest_shot(
        None,
        caption,
        telegram_sent=tg_sent,
        telegram_error=tg_error,
        on_shot_callback=on_shot_callback,
    )


def _schedule_telegram_screenshot(
    caption: str,
    delay_s: float = 2.8,
    on_shot_callback=None,
    grab_fn=None,
):
    """Grab the screen after *delay_s*, ALWAYS save locally for the dashboard, then try Telegram.

    Writes atomically to D:\\Project Aria\\aria-dashboard\\latest_shot.png and latest_shot.json.
    Never crashes or leaks bot tokens if Telegram returns 401/expired or is unconfigured.
    Returns the background Thread handle.
    """
    import io
    import threading

    def _worker() -> None:
        if delay_s > 0:
            time.sleep(delay_s)
        try:
            if grab_fn is not None:
                img = grab_fn()
            else:
                from PIL import ImageGrab
                img = ImageGrab.grab()
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            png_bytes = buf.getvalue()
        except Exception as exc:
            console.print(f"[dim yellow]\\[shot]: screen capture failed — {type(exc).__name__}[/dim yellow]")
            return

        _upload_shot_to_telegram(
            png_bytes,
            caption,
            filename="youtube.png",
            on_shot_callback=on_shot_callback,
        )

    t = threading.Thread(target=_worker, daemon=True, name="aria-tg-shot")
    t.start()
    return t


def _publish_bridge_shot(res: dict, caption: str, filename: str = "tab.png") -> bool:
    """Save a browser_bridge screenshot locally for the dashboard and send to Telegram in background."""
    import threading

    shot_path = res.get("screenshot") if isinstance(res, dict) else ""
    if not shot_path:
        return False
    try:
        p = Path(str(shot_path))
        if not p.is_file():
            return False
        png_bytes = p.read_bytes()
    except Exception as exc:
        console.print(f"[dim yellow]\\[shot]: failed to read bridge screenshot — {type(exc).__name__}[/dim yellow]")
        return False

    # Write local dashboard snapshot synchronously so UI updates immediately
    _save_latest_shot(png_bytes, caption, telegram_sent=False, telegram_error="sending")
    threading.Thread(
        target=_upload_shot_to_telegram,
        args=(png_bytes, caption),
        kwargs={"filename": filename},
        daemon=True,
        name="aria-bridge-shot",
    ).start()
    return True


def _core_module(name: str):
    import importlib
    import sys

    core_dir = str(Path(__file__).resolve().parent.parent / "aria-core")
    if core_dir not in sys.path:
        sys.path.insert(0, core_dir)
    return importlib.import_module(name)


def _desktop_control():
    return _core_module("desktop_control")


def _browser_bridge():
    return _core_module("browser_bridge")


def _run_bridge(label: str, fn) -> dict:
    """Invoke a browser_bridge call safely and report honest failure notes without crashing."""
    try:
        res = fn(_browser_bridge())
    except Exception as exc:
        note = f"{label} unavailable — {type(exc).__name__}: {exc}"
        console.print(f"[bold yellow]\\[browser]: {note}[/bold yellow]")
        return {"ok": False, "note": note}
    if not isinstance(res, dict):
        return {"ok": bool(res), "note": ""}
    if not res.get("ok"):
        note = str(res.get("note") or f"{label} failed").strip()
        console.print(f"[bold yellow]\\[browser]: {note}[/bold yellow]")
    elif res.get("note"):
        console.print(f"[dim green]\\[browser]: {res['note']}[/dim green]")
    return res


def focus_tab_or_app(hint: str) -> int | None:
    """Switch to a browser tab matching *hint* (e.g. 'youtube') via desktop_control."""
    return _desktop_control().focus_tab_or_app(hint)


def scroll_active(direction: str = "down", amount: int = 6, app: str = "", tab_hint: str = "") -> str:
    """Scroll the active (or tab_hint/named) window via desktop_control.scroll_active()."""
    return _desktop_control().scroll_active(direction=direction, amount=amount, app=app, tab_hint=tab_hint)


def click_ordinal_result(n: int, app: str = "", tab_hint: str = ""):
    """Click the n-th (1-based) non-nav result hyperlink via desktop_control.click_ordinal_result()."""
    return _desktop_control().click_ordinal_result(n=n, app=app, tab_hint=tab_hint)


def minimize_all() -> str:
    """Minimize all windows (Win+D) via desktop_control.minimize_all()."""
    return _desktop_control().minimize_all()


def close_tab_matching(hint: str) -> str:
    """Switch to browser tab matching *hint* and close it (Ctrl+W) via desktop_control."""
    return _desktop_control().close_tab_matching(hint)


def close_other_tabs(keep_hint: str = "aria") -> str:
    """Safely report other open tabs without blindly closing unsaved work."""
    return _desktop_control().close_other_tabs(keep_hint=keep_hint)


# ─── App paths: common install locations ──────────────────
# Maps a short name → list of candidate exe paths (checked in order).
# If none exist, falls back to MS-Store URI, then web URL.
_APP_EXE_CANDIDATES = {
    "opera": [
        os.path.expanduser(r"~\AppData\Local\Programs\Opera\opera.exe"),
        os.path.expanduser(r"~\AppData\Local\Programs\Opera GX\opera.exe"),
        r"C:\Program Files\Opera\opera.exe",
        r"C:\Program Files (x86)\Opera\opera.exe",
        r"C:\Program Files\Opera GX\opera.exe",
    ],
    "chrome": [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.expanduser(r"~\AppData\Local\Google\Chrome\Application\chrome.exe"),
    ],
    "firefox": [
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        r"C:\Program Files (x86)\Mozilla Firefox\firefox.exe",
    ],
    "edge": [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ],
    "brave": [
        os.path.expanduser(r"~\AppData\Local\BraveSoftware\Brave-Browser\Application\brave.exe"),
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
    ],
    "vlc": [
        r"C:\Program Files\VideoLAN\VLC\vlc.exe",
        r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe",
    ],
    "discord": [
        os.path.expanduser(r"~\AppData\Local\Discord\app-*\Discord.exe"),  # glob
        os.path.expanduser(r"~\AppData\Local\Discord\Discord.exe"),
    ],
    "steam": [
        r"C:\Program Files (x86)\Steam\steam.exe",
        r"C:\Program Files\Steam\steam.exe",
    ],
    "notepad++": [
        r"C:\Program Files\Notepad++\notepad++.exe",
        r"C:\Program Files (x86)\Notepad++\notepad++.exe",
    ],
}

# MS-Store app shell URIs (for apps installed from the Store)
_STORE_URIS = {
    "whatsapp":   "shell:AppsFolder\\5319275A.WhatsAppDesktop_cv1g1gvanyjgm!WhatsApp",
    "spotify":    "shell:AppsFolder\\SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify",
    "calculator": "shell:AppsFolder\\Microsoft.WindowsCalculator_8wekyb3d8bbwe!App",
    "settings":   "ms-settings:",
    "notepad":    "notepad.exe",
    "taskmgr":    "taskmgr.exe",
    "wordpad":    "write.exe",
}

# Web fallbacks for apps that have no installed candidate
_WEB_FALLBACKS = {
    "whatsapp": "https://web.whatsapp.com",
    "spotify":  "https://open.spotify.com",
}


def _resolve_exe(candidates: list[str]) -> str | None:
    """
    Iterates through candidate paths (supports glob * in path).
    Returns the first path that exists, or None.
    """
    for path in candidates:
        if "*" in path:
            matches = sorted(glob.glob(path))
            if matches:
                return matches[-1]   # pick latest version
        elif os.path.exists(path):
            return path
    return None


def open_app(app_name: str):
    """
    Launches a Windows app smartly:
      1. Known exe paths  → subprocess.Popen([exe])  (no console window)
      2. MS-Store URI     → os.startfile(uri)
      3. Web fallback     → webbrowser.open(url)
      4. Give up + log
    """
    name = app_name.lower().strip()
    console.print(f"[dim green][system]: opening app '{name}'...[/dim green]")

    # 1. Try known exe candidates
    if name in _APP_EXE_CANDIDATES:
        exe = _resolve_exe(_APP_EXE_CANDIDATES[name])
        if exe:
            try:
                subprocess.Popen(
                    [exe],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
                )
                return
            except Exception as e:
                console.print(f"[dim yellow][system]: exe launch failed — {e}[/dim yellow]")

    # 2. Try MS-Store URIs
    if name in _STORE_URIS:
        try:
            os.startfile(_STORE_URIS[name])
            return
        except Exception as e:
            console.print(f"[dim yellow][system]: store URI failed — {e}[/dim yellow]")

    # 3. Try web fallback
    if name in _WEB_FALLBACKS:
        open_website(_WEB_FALLBACKS[name])
        return

    console.print(f"[bold yellow][system]: couldn't find '{name}'. Add its exe path to _APP_EXE_CANDIDATES.[/bold yellow]")


def open_folder(folder_name: str):
    """Opens a known folder by nickname."""
    folders = {
        "downloads": os.path.expanduser("~\\Downloads"),
        "documents": os.path.expanduser("~\\Documents"),
        "desktop":   os.path.expanduser("~\\Desktop"),
        "pictures":  os.path.expanduser("~\\Pictures"),
        "music":     os.path.expanduser("~\\Music"),
        "videos":    os.path.expanduser("~\\Videos"),
        "d drive":   "D:\\",
        "project":   "D:\\AI-AIS",
    }
    try:
        path = folders.get(folder_name.lower(), folder_name)
        os.startfile(path)
    except Exception as e:
        console.print(f"[bold yellow][system]: couldn't open folder '{folder_name}' — {e}[/bold yellow]")


def take_screenshot() -> str:
    """
    Captures the full screen silently (no window flash, no user clicks).
    Uses PIL ImageGrab — pure Python, zero subprocess, zero console popup.
    Saves to Desktop with a timestamp filename. Returns the save path.
    """
    try:
        from PIL import ImageGrab
        ts        = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        save_dir  = os.path.expanduser("~\\Desktop")
        save_path = os.path.join(save_dir, f"aria_screenshot_{ts}.png")
        img       = ImageGrab.grab(all_screens=False)  # captures primary monitor
        img.save(save_path)
        console.print(f"[dim green][system]: screenshot saved → {save_path}[/dim green]")
        return save_path
    except ImportError:
        console.print("[bold yellow][system]: Pillow not installed. Run: pip install pillow[/bold yellow]")
        return ""
    except Exception as e:
        console.print(f"[bold yellow][system]: screenshot failed — {e}[/bold yellow]")
        return ""


def set_volume(level: int):
    """
    Sets system master volume (0-100) using pycaw (Windows Core Audio API).
    Falls back to nircmd.exe if pycaw is not installed.
    """
    try:
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        from comtypes import CLSCTX_ALL
        devices   = AudioUtilities.GetSpeakers()
        interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
        volume    = interface.QueryInterface(IAudioEndpointVolume)
        scalar    = max(0.0, min(1.0, level / 100.0))
        volume.SetMasterVolumeLevelScalar(scalar, None)
        console.print(f"[dim green][system]: volume set to {level}% via pycaw[/dim green]")
    except ImportError:
        try:
            subprocess.call(
                ["nircmd.exe", "setsysvolume", str(int(level * 655.35))],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW
            )
        except Exception:
            console.print("[dim yellow][system]: nircmd.exe not found — drop it in D:\\AI-AIS\\ for volume control[/dim yellow]")
    except Exception as e:
        console.print(f"[dim yellow][system]: volume set failed — {e}[/dim yellow]")


def zip_files(source_paths: list[str], archive_name: str, dest_dir: str | None = None) -> str:
    """
    Compresses one or more files/folders into a ZIP archive.
    Returns the path to the created archive.
    """
    dest = Path(dest_dir).resolve() if dest_dir else Path.home() / "Desktop"
    dest.mkdir(parents=True, exist_ok=True)
    if not archive_name.lower().endswith(".zip"):
        archive_name += ".zip"
    zip_path = dest / archive_name
    added = []
    try:
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for sp in source_paths:
                p = Path(sp.strip())
                if p.is_dir():
                    for f in p.rglob("*"):
                        if f.is_file():
                            zf.write(f, f.relative_to(p.parent))
                            added.append(f.name)
                elif p.is_file():
                    zf.write(p, p.name)
                    added.append(p.name)
        console.print(f"[dim green][system]: ZIP created → {zip_path} ({len(added)} files)[/dim green]")
        return str(zip_path)
    except Exception as e:
        console.print(f"[bold yellow][system]: zip failed — {e}[/bold yellow]")
        return ""


def convert_to_pdf(source_path: str, dest_dir: str | None = None) -> str:
    """
    Converts a .docx or .txt file to PDF.
    Uses docx2pdf for Word files; reportlab for plain text.
    Returns the path to the output PDF.
    """
    src = Path(source_path.strip())
    if not src.exists():
        console.print(f"[bold yellow][system]: source not found — {src}[/bold yellow]")
        return ""
    dest    = Path(dest_dir).resolve() if dest_dir else src.parent
    dest.mkdir(parents=True, exist_ok=True)
    pdf_out = dest / (src.stem + ".pdf")
    ext     = src.suffix.lower()
    try:
        if ext == ".docx":
            from docx2pdf import convert
            convert(str(src), str(pdf_out))
        elif ext in [".txt", ".md"]:
            from reportlab.pdfgen import canvas as rl_canvas
            from reportlab.lib.pagesizes import A4
            c = rl_canvas.Canvas(str(pdf_out), pagesize=A4)
            width, height = A4
            lines = src.read_text(encoding="utf-8", errors="replace").splitlines()
            y = height - 40
            c.setFont("Helvetica", 11)
            for line in lines:
                if y < 40:
                    c.showPage()
                    c.setFont("Helvetica", 11)
                    y = height - 40
                c.drawString(40, y, line[:110])
                y -= 14
            c.save()
        else:
            console.print(f"[bold yellow][system]: unsupported format for PDF conversion: {ext}[/bold yellow]")
            return ""
        console.print(f"[dim green][system]: PDF created → {pdf_out}[/dim green]")
        return str(pdf_out)
    except ImportError as ie:
        console.print(f"[bold yellow][system]: missing library — {ie}[/bold yellow]")
        return ""
    except Exception as e:
        console.print(f"[bold yellow][system]: PDF conversion failed — {e}[/bold yellow]")
        return ""


# ═══════════════════════════════════════════════════════════
#  MAIN EXECUTOR
# ═══════════════════════════════════════════════════════════

_ORDINAL_WORDS = {
    "first": 1, "1st": 1, "one": 1,
    "second": 2, "2nd": 2, "two": 2,
    "third": 3, "3rd": 3, "three": 3,
    "fourth": 4, "4th": 4, "four": 4,
    "fifth": 5, "5th": 5, "five": 5,
}


def _parse_voice_click_target(raw) -> str | int:
    s = str(raw if raw is not None else "").strip()
    if s.isdigit():
        return int(s)
    low = re.sub(r"^(?:the\s+)", "", s.lower()).strip()
    m = re.match(r"^(?:#)?(\d+)(?:st|nd|rd|th)?(?:\s+(?:link|result|video|vid|item|one|paper))?$", low, re.I)
    if m:
        return int(m.group(1))
    first_tok = low.split()[0] if low else ""
    if first_tok in _ORDINAL_WORDS and (len(low.split()) == 1 or any(w in low for w in ("link", "result", "video", "vid", "item", "one", "hit", "paper"))):
        return _ORDINAL_WORDS[first_tok]
    return s


def _clean_for_speech(text: str, max_chars: int = 260) -> str:
    s = re.sub(r"[`*#_]+", "", str(text or ""))
    s = re.sub(r"[^\x20-\x7E\n]", "", s)
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    out = ". ".join(lines[:4])
    if len(out) > max_chars:
        out = out[:max_chars].rsplit(" ", 1)[0] + "."
    return out.strip()


def execute_command(action: str, params: dict) -> bool:
    """Backward-compatible wrapper returning True if an action ran."""
    ok, _, _ = execute_command_with_feedback(action, params)
    return ok


def execute_command_with_feedback(action: str, params: dict) -> tuple[bool, str, dict | None]:
    """
    Receives (action, params) from Aria's brain and executes the
    corresponding PC action. Returns (ran, spoken_feedback, pending_email).
    """
    if action not in ALLOWED_ACTIONS or action == "none":
        return False, "", None

    spoken_feedback = ""
    pending_email: dict | None = None

    if action in ["shutdown", "restart", "sleep"]:
        console.print(f"[bold red][system]: executing {action} in 5 seconds — Ctrl+C to cancel.[/bold red]")

    # ── YOUTUBE (via browser_bridge) ──────────────────────
    if action == "youtube_open":
        _run_bridge(
            "youtube_open",
            lambda bb: bb.open_url("https://youtube.com", new_tab=True, background=True, tab_hint="youtube"),
        )

    elif action == "youtube_search":
        q = str(params.get("query", "")).strip()
        res = _run_bridge("youtube_search", lambda bb: bb.search_youtube(q, background=True))
        _publish_bridge_shot(res, f"YouTube results: {q or 'search'}", filename="youtube.png")

    elif action == "youtube_play":
        q = f"{params.get('query', '')} {params.get('artist', '')}".strip()
        res = _run_bridge("youtube_play", lambda bb: bb.search_youtube(q, background=True))
        _publish_bridge_shot(
            res,
            f"YouTube results for '{q}'. Reply which video to play, or say scroll down.",
            filename="youtube.png",
        )

    # ── SPOTIFY ───────────────────────────────────────────
    elif action == "spotify_open":
        open_app("spotify")

    elif action == "spotify_play":
        query = params.get("query", "")
        # Launch Spotify via URI so it navigates directly to the search result
        encoded = quote(query)
        try:
            os.startfile(f"spotify:search:{encoded}")
        except Exception:
            open_website(f"https://open.spotify.com/search/{encoded}")
        # Wait for Spotify to focus, then fire VK_MEDIA_PLAY_PAUSE
        time.sleep(2.5)
        try:
            VK_MEDIA_PLAY_PAUSE = 0xB3
            KEYEVENTF_KEYUP     = 0x0002
            ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, 0, 0)
            time.sleep(0.05)
            ctypes.windll.user32.keybd_event(VK_MEDIA_PLAY_PAUSE, 0, KEYEVENTF_KEYUP, 0)
            console.print("[dim green][system]: Spotify play keystroke sent[/dim green]")
        except Exception as ke:
            console.print(f"[dim yellow][system]: play keystroke failed — {ke}[/dim yellow]")

    # ── WHATSAPP ──────────────────────────────────────────
    elif action == "whatsapp_open":
        open_app("whatsapp")

    elif action == "whatsapp_message":
        contact = params.get("contact", "")
        message = params.get("message", "")
        # If contact looks like a phone number, use wa.me deeplink
        digits = re.sub(r"\D", "", contact)
        if digits:
            open_website(f"https://wa.me/{digits}?text={quote(message)}")
        else:
            # Open WhatsApp app and paste message (user selects contact)
            open_app("whatsapp")
            if message:
                open_website(f"https://web.whatsapp.com/send?text={quote(message)}")

    elif action == "whatsapp_call":
        digits = re.sub(r"\D", "", params.get("contact", ""))
        if digits:
            open_website(f"https://wa.me/{digits}")
        else:
            open_app("whatsapp")

    # ── INSTAGRAM ─────────────────────────────────────────
    elif action == "instagram_open":
        open_website("https://instagram.com")

    elif action == "instagram_reels":
        open_website("https://www.instagram.com/reels/")

    elif action == "instagram_dm":
        open_website("https://www.instagram.com/direct/inbox/")

    elif action == "instagram_profile":
        open_website(f"https://www.instagram.com/{params.get('username', '')}/")

    # ── OTHER WEBSITES ────────────────────────────────────
    elif action == "google_search":
        q = str(params.get("query", "")).strip()
        res = _run_bridge("google_search", lambda bb: bb.search_google(q, background=True))
        _publish_bridge_shot(res, f"Google results: {q or 'search'}", filename="google.png")
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Google search didn't go through.")

    # ── BROWSER / WINDOW CONTROL (via browser_bridge) ─────
    elif action == "new_tab":
        url = str(params.get("url") or "about:blank").strip() or "about:blank"
        res = _run_bridge("new_tab", lambda bb: bb.new_tab(url=url, background=True))
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't open a new tab.")

    elif action == "close_tab":
        tab_hint = str(params.get("tab_hint") or params.get("target") or "").strip()
        if tab_hint.lower() in {"that", "this", "it", "current", "the tab", "tab", "active"}:
            tab_hint = ""
        res = _run_bridge("close_tab", lambda bb: bb.close_tab(tab_hint))
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't close that tab.")

    elif action == "click_element":
        raw_target = params.get("target")
        if raw_target is None or raw_target == "":
            raw_target = params.get("index") if params.get("index") is not None else params.get("text", "")
        parsed_target = _parse_voice_click_target(raw_target)
        tab_hint = str(params.get("tab_hint") or "").strip()
        res = _run_bridge("click_element", lambda bb: bb.click_target(parsed_target, tab_hint=tab_hint))
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "I couldn't find that link or button.")
        elif res.get("note"):
            spoken_feedback = _clean_for_speech(res["note"], max_chars=120)

    elif action == "scroll_page":
        direction = str(params.get("direction") or "down").strip().lower()
        tab_hint = str(params.get("tab_hint") or "").strip()
        try:
            pixels = int(params.get("pixels") or 750)
        except (TypeError, ValueError):
            pixels = 750
        res = _run_bridge(
            "scroll_page",
            lambda bb: bb.scroll_tab(direction=direction, tab_hint=tab_hint, pixels=pixels, screenshot=True),
        )
        _publish_bridge_shot(res, f"Scrolled {direction}" + (f" ({tab_hint})" if tab_hint else ""), filename="tab.png")
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't scroll that tab.")

    elif action == "minimize_window":
        target = str(params.get("target") or params.get("app") or "").strip()
        res = _run_bridge("minimize_window", lambda bb: bb.minimize_target(target))
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't minimize that window.")

    elif action == "scan_buttons":
        tab_hint = str(params.get("tab_hint") or "").strip()
        res = _run_bridge("scan_buttons", lambda bb: bb.scan_elements(tab_hint=tab_hint))
        elems = res.get("elements") if isinstance(res.get("elements"), list) else []
        if res.get("ok") and elems:
            preview = ", ".join(f"{e.get('id')}:{e.get('text', '')[:30]}" for e in elems[:10])
            console.print(f"[dim green]\\[browser]: found {len(elems)} elements — {preview}[/dim green]")
            top_names = ", ".join((e.get("text") or "").strip()[:24] for e in elems[:5] if e.get("text"))
            spoken_feedback = f"I found {len(elems)} items. Top ones are {top_names}." if top_names else f"I found {len(elems)} items."
        elif not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't scan that tab.")

    elif action == "screenshot_tab":
        tab_hint = str(params.get("tab_hint") or "").strip()
        annotate = bool(params.get("annotate", False))
        res = _run_bridge("screenshot_tab", lambda bb: bb.capture_tab(tab_hint=tab_hint, annotate=annotate))
        _publish_bridge_shot(res, f"Tab capture: {tab_hint or 'active'}", filename="tab.png")
        if not res.get("ok"):
            spoken_feedback = _clean_for_speech(res.get("note") or "Couldn't capture that tab.")

    elif action == "download_file":
        tab_hint = str(params.get("tab_hint") or "").strip()
        target_hint = str(params.get("target_hint") or params.get("target") or "").strip()
        res = _run_bridge("download_file", lambda bb: bb.download_current(tab_hint=tab_hint, target_hint=target_hint))
        spoken_feedback = _clean_for_speech(res.get("note") or ("Downloaded." if res.get("ok") else "Couldn't download anything from this tab."))

    elif action == "browser_type":
        text = str(params.get("text") or "").strip()
        field_hint = str(params.get("field") or params.get("field_hint") or "").strip()
        submit = bool(params.get("submit", False))
        tab_hint = str(params.get("tab_hint") or "").strip()
        res = _run_bridge("browser_type", lambda bb: bb.type_in_page(text=text, field_hint=field_hint, submit=submit, tab_hint=tab_hint, screenshot=True))
        if res.get("screenshot"):
            _publish_bridge_shot(res, f"Typed: {text[:60]}", filename="tab.png")
        spoken_feedback = _clean_for_speech(res.get("note") or ("Typed." if res.get("ok") else "Couldn't find that input box."))

    elif action == "netflix_open":
        open_website("https://netflix.com")

    elif action == "netflix_search":
        open_website(f"https://www.netflix.com/search?q={quote(params.get('query', ''))}")

    elif action == "github_open":
        open_website("https://github.com")

    elif action == "reddit_open":
        open_website("https://reddit.com")

    elif action == "gmail_open":
        open_website("https://mail.google.com")

    elif action == "maps_search":
        open_website(f"https://www.google.com/maps/search/{quote(params.get('query', ''))}")

    # ── DESKTOP APPS ──────────────────────────────────────
    elif action == "open_calculator":
        open_app("calculator")

    elif action == "open_notepad":
        open_app("notepad")

    elif action == "open_taskmanager":
        open_app("taskmgr")

    elif action == "open_vscode":
        try:
            subprocess.Popen(
                ["code", "."],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except Exception:
            # Try finding code.exe directly
            code_path = os.path.expanduser(r"~\AppData\Local\Programs\Microsoft VS Code\Code.exe")
            if os.path.exists(code_path):
                subprocess.Popen([code_path], creationflags=subprocess.DETACHED_PROCESS)
            else:
                console.print("[bold yellow][system]: VS Code not found in PATH or default install[/bold yellow]")

    elif action == "open_settings":
        open_app("settings")

    elif action == "open_folder":
        open_folder(params.get("folder", ""))

    elif action == "open_game":
        game = params.get("game", "").lower().strip()
        # First: check if it's a known app in our exe candidates list
        if game in _APP_EXE_CANDIDATES:
            open_app(game)
        else:
            # Try launching via Steam (for actual games)
            steam_exe = _resolve_exe(_APP_EXE_CANDIDATES.get("steam", []))
            if steam_exe:
                try:
                    subprocess.Popen(
                        [steam_exe],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW,
                    )
                except Exception:
                    pass
            # Fall back to Steam store search in browser
            open_website(f"https://store.steampowered.com/search/?term={quote(game)}")

    # ── VOLUME ────────────────────────────────────────────
    elif action == "volume_up":
        try:
            subprocess.call(
                ["nircmd.exe", "changesysvolume", "6554"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception:
            set_volume(70)

    elif action == "volume_down":
        try:
            subprocess.call(
                ["nircmd.exe", "changesysvolume", "-6554"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception:
            set_volume(40)

    elif action == "mute":
        try:
            subprocess.call(
                ["nircmd.exe", "mutesysvolume", "1"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception:
            console.print("[dim yellow][system]: nircmd.exe not found[/dim yellow]")

    elif action == "unmute":
        try:
            subprocess.call(
                ["nircmd.exe", "mutesysvolume", "0"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        except Exception:
            console.print("[dim yellow][system]: nircmd.exe not found[/dim yellow]")

    # ── GMAIL & CALENDAR (via google_workspace) ───────────
    elif action == "send_email":
        gw = _core_module("google_workspace")
        to = str(params.get("to") or "").strip()
        subject = str(params.get("subject") or "Message from Aria").strip()
        body = str(params.get("body") or "").strip()
        draft = gw.create_draft(to, subject, body)
        if not draft.get("ok"):
            spoken_feedback = _clean_for_speech(draft.get("note") or "Couldn't create that email draft.")
        else:
            typo_hint = draft.get("typo_hint", "")
            preview_path = gw.render_draft_preview_html(to, subject, body, typo_hint=typo_hint)
            shot_res = _run_bridge("open_draft_on_top", lambda bb: bb.open_draft_on_top(preview_path.as_uri()))
            _publish_bridge_shot(shot_res, f"Gmail draft to {to} — {subject}", filename="email_draft.png")
            pending_email = {
                "draft_id": draft.get("draft_id", ""),
                "to": to,
                "subject": subject,
                "body": body,
            }
            warn = f" Heads up, {_clean_for_speech(typo_hint)}" if typo_hint else ""
            spoken_feedback = f"I drafted an email to {to} with subject {subject} and put it on screen.{warn} Say send it, or cancel."

    elif action == "read_emails":
        gw = _core_module("google_workspace")
        out = gw.list_emails(params.get("query", ""))
        console.print(f"[dim green][google]: {out}[/dim green]")
        spoken_feedback = _clean_for_speech(out)

    elif action == "list_calendar_events":
        gw = _core_module("google_workspace")
        try:
            days = int(params.get("days") or 7)
        except (TypeError, ValueError):
            days = 7
        out = gw.list_events(days=days)
        console.print(f"[dim green][google]: {out}[/dim green]")
        spoken_feedback = _clean_for_speech(out)

    elif action == "create_calendar_event":
        gw = _core_module("google_workspace")
        out = gw.create_event(params.get("summary", ""), params.get("start", ""), params.get("end", ""), params.get("description", ""))
        console.print(f"[dim green][google]: {out}[/dim green]")
        spoken_feedback = _clean_for_speech(out)

    elif action == "delete_calendar_event":
        gw = _core_module("google_workspace")
        out = gw.delete_event(params.get("event_id", ""))
        console.print(f"[dim green][google]: {out}[/dim green]")
        spoken_feedback = _clean_for_speech(out)

    # ── SYSTEM ────────────────────────────────────────────
    elif action == "screenshot":
        take_screenshot()

    elif action == "shutdown":
        os.system("shutdown /s /t 5")

    elif action == "restart":
        os.system("shutdown /r /t 5")

    elif action == "sleep":
        os.system("rundll32.exe powrprof.dll,SetSuspendState 0,1,0")

    return True, spoken_feedback, pending_email
