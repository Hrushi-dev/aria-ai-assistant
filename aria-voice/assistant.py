# -*- coding: utf-8 -*-
# ─── assistant.py ─────────────────────────────────────────
# Aria's brain for the Voice Assistant path.
#
# Supports TWO modes:
#   LOCAL  → sends conversation to Ollama (qwen2.5:7b) — fully offline
#   CLOUD  → sends conversation to Gemini API — faster, smarter
#
# Switch modes at runtime by saying:
#   "switch to cloud" / "use cloud" → CLOUD mode
#   "switch to local" / "use local" → LOCAL mode
#
# Both modes use ALYA's personality prompt and return the same
# (action, params, reply) tuple so the rest of the pipeline is unchanged.

import requests
import json
import re

from config import (
    OLLAMA_URL, MODEL, OLLAMA_KEEP_ALIVE, OLLAMA_NUM_CTX,
    SYSTEM_PROMPT, ALLOWED_ACTIONS, MEMORY_LIMIT,
    GROQ_API_KEY, GROQ_MODEL,
    GEMINI_API_KEY, GEMINI_MODEL
)

try:
    from config import MAX_MEMORY_TURNS
except ImportError:
    MAX_MEMORY_TURNS = 4

_HTTP = requests.Session()
_MAX_INPUT_CHARS = 1500
_SAFE_FALLBACK_REPLY = "Didn't land. Say it again."
_SAFE_ACTION_REPLY = "Done."
_STALE_YT_RE = re.compile(
    r"(which one to play|sent a screenshot to your telegram|youtube_play|youtube_search)",
    re.IGNORECASE,
)
_YT_FOLLOWUP_RE = re.compile(
    r"\b(youtube|video|song|music|play|track|scroll|scrool|sroll|first|1st|fst|second|2nd|third|3rd|fourth|4th|fifth|5th|one|that|this|next|prev|previous|back|more|again|pause|resume|skip|volume|mute|unmute|yes|no|yep|nope|yeah|nah|ok|okay|[1-9])\b",
    re.IGNORECASE,
)
_HISTORY_BUFFER = ""

# ─── MODE STATE ───────────────────────────────────────────
# Default to LOCAL (qwen3:4b with think=False pinned 100% GPU / Forever).
# Say "switch to cloud" to use Gemini/Groq.
_current_mode = "LOCAL"
_GROQ_DEAD = False


def get_mode() -> str:
    """Returns the current inference mode: 'LOCAL' or 'CLOUD'."""
    return _current_mode


def set_mode(mode: str):
    """
    Sets the inference mode for ask_aria().
    mode must be 'LOCAL' or 'CLOUD'.
    """
    global _current_mode
    mode = mode.upper().strip()
    if mode in ("LOCAL", "CLOUD"):
        _current_mode = mode


def _clean_text(value: object, max_chars: int = _MAX_INPUT_CHARS) -> str:
    """Safely coerce any value to a trimmed single/multi-line string without NULs."""
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
    if max_chars and len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned


def _split_turns(history: str) -> list[str]:
    """Split serialized conversation history into complete 'User: ...' turns."""
    if not isinstance(history, str) or not history.strip():
        return []
    parts = re.split(r"(?=\n?User:\s*)", history.strip())
    return [p.strip() for p in parts if p.strip()]


def _trim_history(history: str, max_turns: int = MAX_MEMORY_TURNS, max_chars: int = MEMORY_LIMIT) -> str:
    """Keep only the most recent whole turns within max_turns and max_chars."""
    turns = _split_turns(history)
    if not turns:
        return ""
    if max_turns > 0:
        turns = turns[-max_turns:]
    while len(turns) > 1 and sum(len(t) + 1 for t in turns) > max_chars:
        turns.pop(0)
    joined = "\n".join(turns)
    if len(joined) > max_chars:
        joined = joined[-max_chars:]
        first_nl = joined.find("\n")
        if first_nl != -1:
            joined = joined[first_nl + 1:]
    return joined.strip()


def _extract_json_dict(text: str) -> dict | None:
    """Extract the first valid JSON object from noisy LLM output."""
    if not text:
        return None
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except (json.JSONDecodeError, TypeError, ValueError):
        pass

    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", stripped):
        try:
            obj, _ = decoder.raw_decode(stripped[m.start():])
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
    return None


_ALLOWED_SET = frozenset(ALLOWED_ACTIONS)
_ALLOWED_BY_TOKENS = {frozenset(a.split("_")): a for a in ALLOWED_ACTIONS if a != "none"}
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_VOICE_ALIASES = {
    "web_search": "google_search",
    "search_web": "google_search",
    "google": "google_search",
    "play_youtube": "youtube_play",
    "search_youtube": "youtube_search",
    "play_spotify": "spotify_play",
    "browser_new_tab": "new_tab",
    "open_url": "new_tab",
    "open_website": "new_tab",
    "browser_close_tab": "close_tab",
    "browser_close": "close_tab",
    "browser_click": "click_element",
    "browser_open_link": "click_element",
    "browser_scroll": "scroll_page",
    "browser_scan": "scan_buttons",
    "capture_tab": "screenshot_tab",
    "minimize_app": "minimize_window",
    "minimize_all": "minimize_window",
    "take_screenshot": "screenshot",
    "list_emails": "read_emails",
    "check_emails": "read_emails",
    "check_email": "read_emails",
    "email_send": "send_email",
    "calendar_list": "list_calendar_events",
    "calendar_create": "create_calendar_event",
    "calendar_delete": "delete_calendar_event",
}


def _normalize_voice_action(raw_action: str) -> str:
    a = re.sub(r"[\s\-]+", "_", (raw_action or "").strip().lower())
    if not a or a == "none":
        return "none"
    if a in _ALLOWED_SET:
        return a
    if a in _VOICE_ALIASES:
        return _VOICE_ALIASES[a]
    toks = frozenset(t for t in a.split("_") if t)
    if toks in _ALLOWED_BY_TOKENS:
        return _ALLOWED_BY_TOKENS[toks]
    if ("mail" in a or "inbox" in a) and "whatsapp" not in a:
        if any(v in a for v in ("send", "compose", "write", "draft")):
            return "send_email"
        if any(v in a for v in ("check", "read", "list", "get", "fetch", "show", "new", "unread")):
            return "read_emails"
    if "calendar" in a or "event" in a or "schedule" in a:
        if any(v in a for v in ("delete", "remove", "cancel")):
            return "delete_calendar_event"
        if any(v in a for v in ("create", "add", "book", "new", "set")):
            return "create_calendar_event"
        if any(v in a for v in ("list", "check", "get", "show", "read", "upcoming", "view")):
            return "list_calendar_events"
    if "search" in a or "lookup" in a or "find" in a:
        if any(v in a for v in ("youtube", "yt", "video", "song", "music")):
            return "youtube_search"
        if "spotify" in a:
            return "spotify_play"
        if any(v in a for v in ("web", "google", "internet", "online", "paper", "browser")):
            return "google_search"
    if not a.startswith("gui_") and (
        any(v in a for v in ("open_link", "open_result", "select_link", "follow_link", "click_link", "click_result"))
        or (any(v in a for v in ("open_", "select_", "follow_")) and any(n in a for n in ("link", "result", "hit", "paper", "video")))
        or ("click" in a or "press_" in a or a.startswith("tap_"))
    ):
        return "click_element"
    if "tab" in a:
        if any(v in a for v in ("close", "kill", "shut")):
            return "close_tab"
        if any(v in a for v in ("new", "open", "fresh", "create")):
            return "new_tab"
        if any(v in a for v in ("snap", "shot", "screen", "capture", "see")):
            return "screenshot_tab"
        if any(v in a for v in ("scan", "button", "element", "list")):
            return "scan_buttons"
    if "scroll" in a:
        return "scroll_page"
    if any(v in a for v in ("download", "dowload", "save_pdf", "save_page", "save_current")):
        return "download_file"
    if not a.startswith("gui_") and any(v in a for v in ("browser_type", "type_in", "type_into", "type_text", "fill_", "enter_text", "input_text", "write_in")):
        return "browser_type"
    if any(v in a for v in ("screenshot", "screen_shot", "capture_screen", "take_snap")):
        return "screenshot"
    return "none"


def _extract_latest_user_text(conversation: str) -> str:
    turns = _split_turns(conversation)
    if not turns:
        return ""
    last = turns[-1]
    m = re.match(r"User:\s*(.*?)(?:\nAria:.*)?$", last, flags=re.DOTALL)
    return (m.group(1) if m else last).strip()


def _normalize_spoken_emails(text: str) -> str:
    """Convert common Whisper email phrases ('foo at gmail dot com') into foo@gmail.com."""
    return re.sub(
        r"\b([\w.+-]+)\s+at\s+(gmail|yahoo|outlook|hotmail|icloud|protonmail)\s+dot\s+(com|org|net|in|co\.in|edu)\b",
        r"\1@\2.\3",
        text,
        flags=re.IGNORECASE,
    )


def _apply_safety_grounding(conversation: str, action: str, params: dict, reply: str) -> tuple[str, dict, str]:
    user_text = _normalize_spoken_emails(_extract_latest_user_text(conversation))
    lower = user_text.lower()
    mentions_email = bool(re.search(r"\b(?:g?mail|e-?mail)\b", lower)) and "whatsapp" not in lower
    if action == "whatsapp_message" and mentions_email:
        return "none", {}, "Tell me the recipient email and what you'd like to say, and I'll draft it for Gmail."
    if action == "send_email":
        user_emails = _EMAIL_RE.findall(user_text)
        llm_to = str(params.get("to") or "").strip()
        if len(user_emails) == 1 and llm_to.lower() != user_emails[0].lower():
            params["to"] = user_emails[0]
        body = str(params.get("body") or "").strip()
        if body:
            stripped = re.sub(
                r"^(?:please\s+|can\s+u\s+|can\s+you\s+)?(?:send\s+(?:a\s+|an\s+|end\s+a\s+)?(?:e-?mail|g?mail|mail)\s+(?:to\s+)?[\w.+-]+@[\w-]+\.[\w.-]+\s+(?:that|saying|about|:)?\s*)",
                "",
                body,
                flags=re.IGNORECASE,
            ).strip()
            if stripped and stripped != body:
                params["body"] = stripped[0].upper() + stripped[1:] if len(stripped) > 1 else stripped
    if action == "click_element" and not params.get("target") and user_text:
        m = re.search(r"\b(first|1st|second|2nd|third|3rd|fourth|4th|fifth|5th)\s+(?:link|result|video|vid|one|item|paper)\b", lower)
        if m:
            params["target"] = m.group(0)
    return action, params, reply


def _coerce_response_dict(data: dict) -> tuple[str, dict, str]:
    """Validate and coerce parsed JSON dict fields into safe (action, params, reply)."""
    raw_action = data.get("action", "none")
    action = _normalize_voice_action(raw_action) if isinstance(raw_action, str) else "none"

    raw_params = data.get("params", {})
    params = dict(raw_params) if isinstance(raw_params, dict) else {}

    raw_reply = data.get("reply")
    if isinstance(raw_reply, str):
        reply = _clean_text(raw_reply, max_chars=800)
    else:
        reply = ""
    if not reply:
        reply = _SAFE_ACTION_REPLY if action != "none" else _SAFE_FALLBACK_REPLY

    return action, params, reply


# ─── JSON PARSER ──────────────────────────────────────────
def _parse_response(raw: object) -> tuple[str, dict, str]:
    """
    Parses the JSON returned by either Ollama, Groq, or Gemini.
    Safely handles None, non-strings, empty text, markdown fences,
    non-dict JSON, and malformed field types (params/action/reply).
    Always returns a safe (action: str, params: dict, reply: str).
    """
    if isinstance(raw, dict):
        return _coerce_response_dict(raw)

    if not isinstance(raw, str):
        return "none", {}, _SAFE_FALLBACK_REPLY

    cleaned_raw = _clean_text(raw, max_chars=4000)
    if not cleaned_raw:
        return "none", {}, _SAFE_FALLBACK_REPLY

    # Strip markdown code fences (```json ... ``` or ``` ... ```)
    clean = re.sub(r"```(?:json)?", "", cleaned_raw, flags=re.IGNORECASE).replace("```", "").strip()

    data = _extract_json_dict(clean)
    if data is not None:
        return _coerce_response_dict(data)

    # Non-JSON prose fallback: salvage readable text outside braces/brackets
    text = re.sub(r"\{.*?\}", "", clean, flags=re.DOTALL).strip()
    text = re.sub(r"\s+", " ", text).strip()
    # Don't echo raw broken JSON fragments like '{"action":'
    if not text or (text.startswith("{") or text.startswith("[")):
        return "none", {}, _SAFE_FALLBACK_REPLY
    return "none", {}, text[:500]


# ─── LOCAL: OLLAMA ────────────────────────────────────────
def _ask_local(conversation: str) -> tuple[str, dict, str]:
    """Sends conversation to pinned local Ollama model (thinking disabled for qwen3/gemma4)."""
    conv = _trim_history(_clean_text(conversation, max_chars=MEMORY_LIMIT + _MAX_INPUT_CHARS))
    payload = {
        "model":  MODEL,
        "prompt": SYSTEM_PROMPT + (f"\n{conv}" if conv else ""),
        "format": "json",
        "stream": False,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {
            "num_ctx": OLLAMA_NUM_CTX,
            "num_predict": 160,
            "temperature": 0.2,
        },
    }
    if any(tag in MODEL.lower() for tag in ("qwen3", "gemma4")):
        payload["think"] = False
    try:
        response = _HTTP.post(OLLAMA_URL, json=payload, timeout=30)
        response.raise_for_status()
        payload_out = response.json()
        raw = payload_out.get("response", "") if isinstance(payload_out, dict) else ""
        return _parse_response(raw)

    except Exception as e:
        return "none", {}, f"Local model error — {type(e).__name__}."


# ─── CLOUD: GROQ (ULTRA-FAST) -> GEMINI -> LOCAL ──────────
def _ask_cloud(conversation: str) -> tuple[str, dict, str]:
    """Tries Groq first (skips if 401/403), then Gemini, then pinned local Ollama."""
    global _GROQ_DEAD
    conv = _trim_history(_clean_text(conversation, max_chars=MEMORY_LIMIT + _MAX_INPUT_CHARS))
    if GROQ_API_KEY and not _GROQ_DEAD:
        try:
            r = _HTTP.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={
                    "model": GROQ_MODEL,
                    "messages": [
                        {"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": f"Conversation so far:\n{conv}"},
                    ],
                    "temperature": 0.25,
                    "max_tokens": 300,
                    "response_format": {"type": "json_object"},
                },
                timeout=10,
            )
            if r.status_code in (401, 403):
                _GROQ_DEAD = True
            else:
                r.raise_for_status()
                data = r.json()
                raw = data["choices"][0]["message"]["content"]
                return _parse_response(raw)
        except Exception:
            pass  # fall through to Gemini

    if GEMINI_API_KEY:
        try:
            from google import genai
            from google.genai import types

            client   = genai.Client(api_key=GEMINI_API_KEY)
            response = client.models.generate_content(
                model   = GEMINI_MODEL,
                contents= f"Conversation so far:\n{conv}",
                config  = types.GenerateContentConfig(
                    system_instruction   = SYSTEM_PROMPT,
                    response_mime_type   = "application/json",
                    temperature          = 0.3,
                    max_output_tokens    = 600
                )
            )
            return _parse_response(response.text)
        except Exception:
            pass  # fall through to pinned local model

    return _ask_local(conv)


# ─── PUBLIC API ───────────────────────────────────────────
def ask_aria(conversation: str) -> tuple[str, dict, str]:
    """
    Main entry point called by main.py.
    Routes to LOCAL (Ollama) or CLOUD (Gemini/Groq) based on current mode.
    Always returns (action, params, reply) — never crashes.
    """
    conv = conversation if isinstance(conversation, str) else ""
    if _current_mode == "CLOUD":
        action, params, reply = _ask_cloud(conv)
    else:
        action, params, reply = _ask_local(conv)
    return _apply_safety_grounding(conv, action, params, reply)


def clear_memory() -> str:
    """Clear any buffered conversation state and return an empty history string."""
    global _HISTORY_BUFFER
    _HISTORY_BUFFER = ""
    return ""


def build_conversation(history: str, user_input: str) -> str:
    """
    Append the new user message to a tight, sanitized conversation history.
    Automatically drops stale YouTube prompt turns when the user pivots away.
    """
    global _HISTORY_BUFFER
    safe_hist = history if isinstance(history, str) else ""
    safe_user = _clean_text(user_input, max_chars=_MAX_INPUT_CHARS)

    turns = _split_turns(safe_hist)
    # Prevent stale YouTube prompt turns from poisoning unrelated follow-ups
    if turns and safe_user and not _YT_FOLLOWUP_RE.search(safe_user):
        turns = [t for t in turns if not _STALE_YT_RE.search(t)]

    prior = _trim_history("\n".join(turns), max_turns=max(0, MAX_MEMORY_TURNS - 1), max_chars=MEMORY_LIMIT)
    new_turn = f"User: {safe_user}\nAria:"
    result = f"{prior}\n{new_turn}" if prior else new_turn
    _HISTORY_BUFFER = result
    return result


def update_memory(history: str, reply: str) -> str:
    """
    Append Aria's reply to conversation history and trim on whole-turn boundaries.
    """
    global _HISTORY_BUFFER
    safe_hist = history if isinstance(history, str) else ""
    safe_reply = _clean_text(reply, max_chars=800)
    combined = f"{safe_hist} {safe_reply}".strip() if safe_hist.endswith("Aria:") else f"{safe_hist}{safe_reply}"
    trimmed = _trim_history(combined, max_turns=MAX_MEMORY_TURNS, max_chars=MEMORY_LIMIT)
    _HISTORY_BUFFER = trimmed
    return trimmed
