# -*- coding: utf-8 -*-
# ─── aria_voice.py ───────────────────────────────────────
# Aria's voice — Text to Speech using fast, clean Edge TTS by default.
#
# Design decisions:
#  1. Edge TTS is the default engine (clean natural female voice, NO robotic FX).
#  2. Hindi / Hinglish text is automatically routed to EDGE_HINDI_VOICE.
#  3. Kokoro ONNX (CPU-only) is preserved as an explicit opt-in fallback ONLY
#     when TTS_ENGINE=kokoro is set in the environment or config.py.
#  4. speak_streaming() fires TTS sentence-by-sentence in a background thread
#     so the terminal transcript appears immediately while speech starts.

from __future__ import annotations

import asyncio
import io
import os
import queue
import re
import threading

import numpy as np
import sounddevice as sd
from rich.console import Console

console = Console()

# ─── SETTINGS ─────────────────────────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Load defaults from config.py when available; fall back to env vars otherwise.
try:
    from config import (
        EDGE_HINDI_VOICE as _CFG_EDGE_HINDI_VOICE,
        EDGE_PITCH as _CFG_EDGE_PITCH,
        EDGE_RATE as _CFG_EDGE_RATE,
        EDGE_VOICE as _CFG_EDGE_VOICE,
        PIPER_MODEL as _CFG_PIPER_MODEL,
        SAPI_RATE as _CFG_SAPI_RATE,
        SAPI_VOICE as _CFG_SAPI_VOICE,
        TTS_ENGINE as _CFG_TTS_ENGINE,
        VOICE_PRESETS as _CFG_VOICE_PRESETS,
    )
except ImportError:
    _CFG_TTS_ENGINE = os.getenv("TTS_ENGINE", "piper").strip().lower()
    _CFG_PIPER_MODEL = os.path.join(BASE_DIR, "piper_models", "en_US-lessac-medium.onnx")
    _CFG_SAPI_VOICE = os.getenv("SAPI_VOICE", "Microsoft Zira Desktop").strip()
    _CFG_SAPI_RATE = int(os.getenv("SAPI_RATE", "1"))
    _CFG_EDGE_VOICE = os.getenv("EDGE_VOICE", "ru-RU-SvetlanaNeural").strip()
    _CFG_EDGE_HINDI_VOICE = os.getenv("EDGE_HINDI_VOICE", "hi-IN-SwaraNeural").strip()
    _CFG_EDGE_RATE = os.getenv("EDGE_RATE", "+0%").strip()
    _CFG_EDGE_PITCH = os.getenv("EDGE_PITCH", "+0Hz").strip()
    _CFG_VOICE_PRESETS = [
        "piper:en_US-lessac-medium",
        "ru-RU-SvetlanaNeural",
        "en-US-AvaMultilingualNeural",
        "en-US-AriaNeural",
        "en-US-EmmaMultilingualNeural",
        "en-IN-NeerjaExpressiveNeural",
        "hi-IN-SwaraNeural",
        "Microsoft Zira Desktop",
    ]

TTS_ENGINE = (os.getenv("TTS_ENGINE") or _CFG_TTS_ENGINE or "piper").strip().lower()
PIPER_MODEL = (os.getenv("PIPER_MODEL") or _CFG_PIPER_MODEL).strip()
SAPI_VOICE = (os.getenv("SAPI_VOICE") or _CFG_SAPI_VOICE).strip()
SAPI_RATE = int(os.getenv("SAPI_RATE") or _CFG_SAPI_RATE)
EDGE_VOICE = (os.getenv("EDGE_VOICE") or _CFG_EDGE_VOICE).strip()
EDGE_HINDI_VOICE = (os.getenv("EDGE_HINDI_VOICE") or _CFG_EDGE_HINDI_VOICE).strip()
EDGE_RATE = (os.getenv("EDGE_RATE") or _CFG_EDGE_RATE).strip()
EDGE_PITCH = (os.getenv("EDGE_PITCH") or _CFG_EDGE_PITCH).strip()
VOICE_PRESETS = list(_CFG_VOICE_PRESETS)

# Preserved paths & defaults for explicit Kokoro opt-in fallback (TTS_ENGINE=kokoro)
MODEL_PATH = os.path.join(BASE_DIR, "kokoro-v0_19.fp16.onnx")
VOICES_PATH = os.path.join(BASE_DIR, "voices.bin")
KOKORO_VOICE = "af_bella"
SPEED = 1.05
SAMPLE_RATE = 24000
MAX_TTS_CHARS = 800  # hard cap so adversarial/giant text never chokes TTS engines

# Active voice name (kept as VOICE for backwards compatibility)
VOICE = (
    "piper:en_US-lessac-medium"
    if TTS_ENGINE == "piper"
    else (KOKORO_VOICE if TTS_ENGINE == "kokoro" else (SAPI_VOICE if TTS_ENGINE == "sapi" else EDGE_VOICE))
)

# ─── HINDI / HINGLISH DETECTION ───────────────────────────
# Hindi in Devanagari or Latin letters ("haan, koi aur baat") sounds much more
# natural when read by a Hindi neural voice instead of an English voice.
_HINGLISH = set(
    "hai hain tha thi nahi nahin kya kyun kyon haan aur toh bhi abhi kuch koi baat kar karo "
    "karna karenge karunga raha rahi rahe gaya gayi bolo batao theek thik accha acha aap tum "
    "mujhe aapka aapki aapko kaise kaisa kab kahan yeh woh mein ka ki ke ko se ne lekin "
    "kyunki bahut zyada thoda thodi chahiye sakta sakte hoga hogi baad pehle aaj kal hoon "
    "bilkul yaar mera meri mere samajh suno dekho".split()
)


def is_hindi(text: str) -> bool:
    """Return True for Devanagari text or mostly Hinglish (Hindi in Latin letters)."""
    if re.search(r"[\u0900-\u097f]", text):
        return True
    words = re.findall(r"[a-z]+", text.lower())
    if not words:
        return False
    hits = sum(w in _HINGLISH for w in words)
    return hits >= 2 and hits >= 0.25 * len(words)


def resolve_voice(text: str, voice: str | None = None) -> str:
    """Pick the Edge TTS voice for a piece of text (respecting explicit override)."""
    if voice:
        return voice
    return EDGE_HINDI_VOICE if is_hindi(text) else VOICE


def _clean_text(text: object, max_chars: int = MAX_TTS_CHARS) -> str:
    """Sanitize and safely cap text before sending to any TTS backend."""
    if not isinstance(text, str):
        return ""
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    if max_chars and len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        # Prefer ending on a sentence boundary, then a word boundary
        last_sent = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
        if last_sent >= max_chars // 2:
            cleaned = cut[: last_sent + 1].strip()
        else:
            last_space = cut.rfind(" ")
            cleaned = (cut[:last_space] if last_space > 0 else cut).strip()
    return cleaned


def set_voice(voice: str) -> str:
    """Switch the active voice safely at runtime (rejects empty/invalid names)."""
    global VOICE, EDGE_VOICE, KOKORO_VOICE
    if not isinstance(voice, str):
        return VOICE
    v = voice.strip()
    if not v:
        return VOICE
    allowed = (
        v in VOICE_PRESETS
        or v.lower().startswith(("piper:", "microsoft "))
        or "neural" in v.lower()
    )
    if not allowed:
        return VOICE
    if TTS_ENGINE == "kokoro":
        KOKORO_VOICE = v
    else:
        EDGE_VOICE = v
    VOICE = v
    return VOICE


# ─── OPTIONAL KOKORO FALLBACK (NEVER LOADED BY DEFAULT) ───
tts = None
_play_lock = threading.Lock()


def _load_kokoro():
    """Load Kokoro ONNX on CPU only when TTS_ENGINE=kokoro is explicitly requested."""
    global tts
    if tts is not None:
        return tts
    os.environ["ONNXRUNTIME_EXECUTION_PROVIDER"] = "CPUExecutionProvider"
    console.print("[dim yellow]\\[voice]: loading Kokoro TTS fallback on CPU...[/dim yellow]")
    try:
        from kokoro_onnx import Kokoro

        tts = Kokoro(MODEL_PATH, VOICES_PATH)
        console.print("[dim green]\\[voice]: Kokoro fallback ready (CPU).[/dim green]")
    except Exception as _e:
        console.print(f"[bold red]\\[voice]: Kokoro failed to load — {_e}[/bold red]")
        tts = None
    return tts


_piper_voice = None


def _load_piper(model_path: str | None = None):
    global _piper_voice
    if _piper_voice is not None and model_path is None:
        return _piper_voice
    from piper import PiperVoice

    path = model_path or PIPER_MODEL
    _piper_voice = PiperVoice.load(path)
    return _piper_voice


if TTS_ENGINE == "kokoro":
    _load_kokoro()
elif TTS_ENGINE == "piper":
    console.print(f"[dim green]\\[voice]: Piper local neural TTS ready ({os.path.basename(PIPER_MODEL)}).[/dim green]")
elif TTS_ENGINE == "sapi":
    console.print(f"[dim green]\\[voice]: Instant Windows SAPI ready ({VOICE}).[/dim green]")
else:
    console.print(f"[dim green]\\[voice]: Edge TTS ready ({VOICE}).[/dim green]")


# ─── SENTENCE SPLITTER ────────────────────────────────────
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")


def _split_sentences(text: str) -> list[str]:
    """Splits text on sentence boundaries, strips blanks."""
    parts = _SENTENCE_RE.split(text.strip())
    return [p.strip() for p in parts if p.strip()]


# ─── ASYNC RUNNER HELPER ──────────────────────────────────
def _run_coro(coro):
    """Run an async coroutine safely even if the caller is inside an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)

    result: dict = {}

    def _runner():
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join()
    if "error" in result:
        raise result["error"]
    return result["value"]


# ─── CORE SYNTHESIS ───────────────────────────────────────
def synth_mp3_bytes(
    text: str,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
) -> bytes:
    """Synthesise text with Edge TTS and return raw MP3 bytes (clean voice, no FX)."""
    clean_text = _clean_text(text)
    if not clean_text:
        return b""

    import edge_tts

    selected_voice = resolve_voice(clean_text, (voice.strip() if isinstance(voice, str) else "") or None)
    selected_rate = EDGE_RATE if rate is None else rate
    selected_pitch = EDGE_PITCH if pitch is None else pitch

    candidates: list[str] = [selected_voice, selected_voice]
    for fb in ("en-US-AvaNeural", "en-US-AvaMultilingualNeural"):
        if fb not in candidates:
            candidates.append(fb)

    last_err: Exception | None = None
    for attempt, cand_voice in enumerate(candidates):
        async def _grab(v: str = cand_voice) -> bytes:
            buf = bytearray()
            communicate = edge_tts.Communicate(
                clean_text,
                v,
                rate=selected_rate,
                pitch=selected_pitch,
            )
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    buf.extend(chunk["data"])
            return bytes(buf)

        try:
            data = _run_coro(_grab())
            if data:
                if cand_voice != selected_voice:
                    console.print(
                        f"[dim yellow]\\[voice]: {selected_voice} dropped; used fallback {cand_voice}.[/dim yellow]"
                    )
                return data
            last_err = RuntimeError(f"Edge TTS returned empty audio for voice '{cand_voice}'.")
        except Exception as exc:
            last_err = exc
            if attempt < len(candidates) - 1:
                import time

                time.sleep(0.4)

    raise RuntimeError(f"Edge TTS failed after retries/fallbacks: {last_err}")


def _synth_sapi(text: str, voice: str | None = None) -> tuple[np.ndarray, int]:
    """Instant local Windows SAPI synthesis -> (mono float32, sr). Zero network."""
    import tempfile
    import pythoncom
    import soundfile as sf
    import win32com.client

    pythoncom.CoInitialize()
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        speaker = win32com.client.Dispatch("SAPI.SpVoice")
        want = (voice or SAPI_VOICE).lower()
        for v in speaker.GetVoices():
            if want in v.GetDescription().lower():
                speaker.Voice = v
                break
        speaker.Rate = SAPI_RATE
        stream = win32com.client.Dispatch("SAPI.SpFileStream")
        stream.Open(tmp_path, 3)  # SSFMCreateForWrite
        speaker.AudioOutputStream = stream
        speaker.Speak(text)
        stream.Close()
        data, sr = sf.read(tmp_path, dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        return data, int(sr)
    finally:
        pythoncom.CoUninitialize()
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _synth_piper(text: str, voice: str | None = None) -> tuple[np.ndarray, int]:
    """Fast local neural Piper TTS (~190ms hot CPU, zero internet)."""
    import soundfile as sf
    import wave

    name = (voice or "").removeprefix("piper:").strip()
    path = (
        os.path.join(BASE_DIR, "piper_models", f"{name}.onnx")
        if name and os.path.exists(os.path.join(BASE_DIR, "piper_models", f"{name}.onnx"))
        else PIPER_MODEL
    )
    pv = _load_piper(path if path != PIPER_MODEL else None)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        pv.synthesize_wav(text, wf)
    buf.seek(0)
    if buf.getbuffer().nbytes < 44:
        return np.zeros(0, dtype=np.float32), SAMPLE_RATE
    data, sr = sf.read(buf, dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data, int(sr)


def synth(
    text: str,
    voice: str | None = None,
    rate: str | None = None,
    pitch: str | None = None,
) -> tuple[np.ndarray, int]:
    """
    Synthesise text -> (mono float32 audio, sample_rate).
    Safely handles empty, whitespace, non-string, and >800 char text.
    Routes:
      - explicit Neural voice (contains "Neural") -> Edge TTS
      - explicit "piper:..." or TTS_ENGINE="piper" (default) -> fast local Piper (~193ms)
      - explicit "Microsoft ..." or TTS_ENGINE="sapi" -> instant Windows SAPI (83ms)
      - TTS_ENGINE="kokoro" -> local CPU Kokoro fallback
      - otherwise -> Edge TTS
    """
    clean_text = _clean_text(text)
    if not clean_text:
        return np.zeros(0, dtype=np.float32), SAMPLE_RATE

    target_voice = (voice.strip() if isinstance(voice, str) and voice.strip() else VOICE)
    if "neural" in target_voice.lower():
        import soundfile as sf

        mp3 = synth_mp3_bytes(clean_text, voice=target_voice, rate=rate, pitch=pitch)
        if not mp3:
            return np.zeros(0, dtype=np.float32), SAMPLE_RATE
        data, sr = sf.read(io.BytesIO(mp3), dtype="float32")
        if data.ndim > 1:
            data = data.mean(axis=1)
        return data, int(sr)

    if target_voice.lower().startswith("microsoft ") or (TTS_ENGINE == "sapi" and not target_voice.lower().startswith("piper:")):
        return _synth_sapi(clean_text, voice=target_voice)

    if target_voice.lower().startswith("piper:") or TTS_ENGINE == "piper":
        return _synth_piper(clean_text, voice=target_voice)

    if TTS_ENGINE == "kokoro":
        model = _load_kokoro()
        if not model:
            raise RuntimeError("Kokoro TTS fallback is not available.")
        samples, sr = model.create(
            clean_text,
            voice=target_voice or KOKORO_VOICE,
            speed=SPEED,
            lang="en-us",
        )
        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        return audio, int(sr)

    import soundfile as sf

    mp3 = synth_mp3_bytes(clean_text, voice=target_voice, rate=rate, pitch=pitch)
    if not mp3:
        return np.zeros(0, dtype=np.float32), SAMPLE_RATE
    data, sr = sf.read(io.BytesIO(mp3), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data, int(sr)


def wav_bytes(
    audio: np.ndarray,
    sr: int,
    fmt: str = "WAV",
    subtype: str | None = None,
) -> bytes:
    """Encode a numpy float32 audio array into WAV (or other soundfile format) bytes."""
    import soundfile as sf

    out = io.BytesIO()
    sf.write(out, audio, sr, format=fmt, subtype=subtype)
    return out.getvalue()


# ─── CORE SYNTHESISE + PLAY ───────────────────────────────
def _synth_and_play(sentence: str, voice: str | None = None):
    """Synthesises one sentence and blocks until playback is done."""
    clean = _clean_text(sentence)
    if not clean:
        return
    try:
        samples, sr = synth(clean, voice=voice)
        if samples is None or len(samples) == 0:
            return
        with _play_lock:
            sd.play(samples, samplerate=sr)
            sd.wait()
    except Exception as e:
        console.print(f"[bold yellow]\\[voice]: error — {e}[/bold yellow]")


# ─── PUBLIC: SIMPLE SPEAK ─────────────────────────────────
def speak(text: str, voice: str | None = None):
    """
    Blocking speak — synthesises the full text then plays it.
    Use speak_streaming() for best latency.
    """
    clean = _clean_text(text)
    if not clean:
        return
    _synth_and_play(clean, voice=voice)


# ─── PUBLIC: STREAMING SPEAK ──────────────────────────────
def speak_streaming(text: str, voice: str | None = None):
    """
    Non-blocking sentence-streaming TTS.

    Queues every sentence and plays them sequentially in a background daemon
    thread. Returns IMMEDIATELY so the main loop can keep listening/printing
    while Aria speaks.
    """
    clean = _clean_text(text)
    if not clean:
        return

    sentences = _split_sentences(clean)
    if not sentences:
        return

    q: queue.Queue = queue.Queue()
    for s in sentences:
        q.put(s)
    q.put(None)  # sentinel — signals end

    def _worker():
        while True:
            item = q.get()
            if item is None:
                break
            _synth_and_play(item, voice=voice)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()


# ─── TEST ─────────────────────────────────────────────────
if __name__ == "__main__":
    import time

    assert is_hindi("Haan, bilkul! Main Aria hoon. Koi aur baat?")
    assert is_hindi("नमस्ते, मैं आरिया हूँ।")
    assert not is_hindi("Hello. This is Aria speaking. Edge TTS is working cleanly.")

    test = "Hello. This is Aria speaking. Fast, clean Edge TTS is working correctly."
    console.print(f"[bold magenta]Aria ({TTS_ENGINE} / {VOICE}):[/bold magenta] {test}")
    t0 = time.perf_counter()
    audio, sr = synth(test)
    elapsed = time.perf_counter() - t0
    console.print(
        f"[dim green]\\[voice]: synthesised {len(audio)/sr:.2f}s @ {sr}Hz "
        f"in {elapsed:.2f}s[/dim green]"
    )
    speak(test)
