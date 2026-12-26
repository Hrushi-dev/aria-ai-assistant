# -*- coding: utf-8 -*-
# ─── aria_ears.py ─────────────────────────────────────────
# Aria's hearing — Speech to Text.
#
# How it works:
#   1. sounddevice records audio from your mic into a numpy array
#   2. soundfile saves that array as a temp .wav file
#   3. faster-whisper transcribes the .wav into text
#   4. the text gets returned to main.py
#
# The WhisperModel is loaded ONCE when this module is imported.
# Loading it every time you speak would be slow.

import sounddevice as sd
import soundfile as sf
import numpy as np
import tempfile
import os
import logging

# Suppress Hugging Face warnings before importing faster_whisper
os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
logging.getLogger("huggingface_hub").setLevel(logging.ERROR)

from faster_whisper import WhisperModel
from rich.console import Console

console = Console()

# ─── SETTINGS (matched to OpenUltron ultron_desktop.py) ────
import collections
import re

SAMPLE_RATE    = 16000   # 16kHz — whisper's preferred sample rate
CHANNELS       = 1       # mono audio — one mic, one channel
CHUNK          = 1024    # ~64 ms per audio block
SILENCE_SEC    = 0.9     # snappy pause stop (Ultron-style)
STARTUP_SEC    = 5.0     # return early if speech never starts
RECORD_SECONDS = 20      # safety ceiling (matches Ultron)
MODEL_SIZE     = os.getenv("ARIA_WHISPER_MODEL", "base.en")
_STT_HINTS     = (
    "Aria, YouTube, Opera, Chrome, Brave, Telegram, Gmail, email, calendar, Google, calculator, "
    "send mail, check my emails, open the first link, open that, open this, open a new tab, "
    "scroll down, scroll up, close youtube, close that tab, screenshot of that, minimize everything, "
    "download it, type in the search box, press enter, "
    "first one, second one, third one, play, click, type, press enter, yes send it, cancel."
)
_STT_HOTWORDS  = os.getenv("ARIA_STT_HOTWORDS", "Aria YouTube Telegram Gmail Opera Google").strip() or None
_HALLUCINATION = re.compile(
    r"^\W*(thank you(?: very much)?|thanks for watching|you|bye|\.+|okay)\W*$", re.I
)

# ─── LOAD MODEL ONCE ──────────────────────────────────────
console.print(f"[dim yellow]\\[ears]: loading whisper '{MODEL_SIZE}' model...[/dim yellow]")
try:
    model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8", local_files_only=True)
except Exception:
    try:
        model = WhisperModel(MODEL_SIZE, device="cpu", compute_type="int8")
    except Exception:
        MODEL_SIZE = "base"
        model = WhisperModel("base", device="cpu", compute_type="int8", local_files_only=True)
console.print(f"[dim green]\\[ears]: whisper '{MODEL_SIZE}' ready.[/dim green]")


# ─── RECORD FROM MIC (ADAPTIVE NOISE FLOOR + PRE-BUFFER) ──
def _rms_int16(data: bytes) -> float:
    import struct

    n = len(data) // 2
    if n == 0:
        return 0.0
    shorts = struct.unpack(f"{n}h", data[: n * 2])
    return (sum(s * s for s in shorts) / n) ** 0.5


def record_audio() -> str:
    """
    Records from the default mic using OpenUltron's recipe:
      - 0.4 s pre-buffer so soft starts of words are never clipped
      - adaptive noise floor (trigger > max(noise * 3, 500), stay > max(noise * 1.8, 250))
      - stops ~0.9s after speech ends
      - 0.25s silence tail appended so endings aren't misheard
    """
    console.print("[bold red]\\[ears]: listening (OpenUltron adaptive STT)...[/bold red]")

    chunks_per_sec = SAMPLE_RATE / CHUNK
    silence_chunks = max(1, int(SILENCE_SEC * chunks_per_sec))
    startup_chunks = max(1, int(STARTUP_SEC * chunks_per_sec))
    max_chunks = max(1, int(RECORD_SECONDS * chunks_per_sec))

    pre: collections.deque = collections.deque(maxlen=6)  # ~0.38s pre-buffer
    frames: list[np.ndarray] = []
    has_speech = False
    silent_run = 0
    noise = 300.0
    seen = 0

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE,
        channels=CHANNELS,
        dtype="int16",
        blocksize=CHUNK,
    ) as stream:
        for _ in range(max_chunks):
            raw, _ = stream.read(CHUNK)
            data = bytes(raw)
            seen += 1
            amp = _rms_int16(data)
            arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0

            if not has_speech:
                if amp > max(noise * 3.0, 500.0):
                    has_speech = True
                    frames.extend(pre)
                    frames.append(arr)
                    pre.clear()
                    silent_run = 0
                else:
                    pre.append(arr)
                    noise = noise * 0.98 + amp * 0.02
                    if seen >= startup_chunks:
                        console.print("[dim red]\\[ears]: no speech detected.[/dim red]")
                        break
            else:
                frames.append(arr)
                if amp < max(noise * 1.8, 250.0):
                    silent_run += 1
                    if silent_run >= silence_chunks:
                        break
                else:
                    silent_run = 0

    console.print(f"[dim red]\\[ears]: captured {len(frames) / chunks_per_sec:.1f}s.[/dim red]")
    if not has_speech or not frames:
        return ""

    audio_data = np.concatenate([*frames, np.zeros(SAMPLE_RATE // 4, np.float32)], axis=0)
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp_path = tmp.name
    tmp.close()
    try:
        sf.write(tmp_path, audio_data, SAMPLE_RATE)
        return tmp_path
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return ""


# ─── TRANSCRIBE AUDIO ─────────────────────────────────────
def _safe_remove(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def transcribe(audio_path: str, cleanup: bool = True) -> str:
    """
    Transcribes a WAV file using OpenUltron's exact Whisper settings:
      - base.en, beam_size=5, vad_filter=True, 0.25s silence tail pad,
        initial_prompt hints, hotwords, and hallucination filter.
    """
    if not isinstance(audio_path, str) or not audio_path.strip():
        return ""
    path = audio_path.strip()
    if not os.path.exists(path) or not os.path.isfile(path):
        return ""

    try:
        size = os.path.getsize(path)
        if size < 44:
            return ""

        try:
            audio, sr = sf.read(path, dtype="float32")
            if sr <= 0 or len(audio) < int(sr * 0.1):
                return ""
            if audio.ndim > 1:
                audio = audio.mean(axis=1)
        except Exception:
            return ""

        # Pad 0.25s silence so Whisper doesn't clip final words
        audio = np.concatenate([audio, np.zeros(int(sr) // 4, np.float32)])

        segments, _ = model.transcribe(
            audio,
            language="en",
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=_STT_HINTS,
            hotwords=_STT_HOTWORDS,
        )

        transcript = " ".join(seg.text for seg in segments).strip()
        if not transcript or _HALLUCINATION.match(transcript):
            return ""
        return transcript

    except Exception as e:
        console.print(f"[bold yellow]\\[ears]: transcribe error — {e}[/bold yellow]")
        return ""

    finally:
        if cleanup:
            _safe_remove(path)


# ─── MAIN LISTEN FUNCTION ─────────────────────────────────
def listen() -> str:
    """
    The only function main.py needs to call.
    Records audio, transcribes it, returns the text.

    Returns empty string if nothing was heard or transcription failed.
    """
    audio_path = None
    try:
        audio_path = record_audio()
        if not audio_path:
            return ""
        text = transcribe(audio_path)  # transcribe() deletes the file on success
        audio_path = None              # mark as cleaned up

        if text:
            console.print(f"[dim blue][ears]: heard → '{text}'[/dim blue]")
        else:
            console.print("[dim blue][ears]: heard nothing.[/dim blue]")

        return text

    except Exception as e:
        console.print(f"[bold yellow][ears]: error — {e}[/bold yellow]")
        return ""

    finally:
        # BUG-07 FIX: always clean up temp file if transcribe() failed before deletion
        if audio_path and os.path.exists(audio_path):
            try:
                os.remove(audio_path)
            except OSError:
                pass

# ─── TEST ─────────────────────────────────────────────────
if __name__ == "__main__":
    print(listen())