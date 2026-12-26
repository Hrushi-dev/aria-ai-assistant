# -*- coding: utf-8 -*-
"""Generate and time sample audio files for Aria's Edge TTS female voice presets.

Usage:
    python test_voices.py                          # Generate all 5 preset samples (.wav)
    python test_voices.py aria                     # Match a single preset by name/substring
    python test_voices.py 1                        # Match preset by 1-based index
    python test_voices.py en-US-AvaMultilingualNeural --play
    python test_voices.py --format mp3             # Save raw .mp3 instead of .wav
    python test_voices.py --list                   # List available VOICE_PRESETS
"""

from __future__ import annotations

import argparse
import os
import sys
import time

sys.stdout.reconfigure(encoding="utf-8")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import aria_voice  # noqa: E402
from config import EDGE_HINDI_VOICE, EDGE_PITCH, EDGE_RATE, VOICE_PRESETS  # noqa: E402

SAMPLE_DIR = os.path.join(BASE_DIR, "voice_samples")
DEFAULT_EN_TEXT = (
    "Hey there. I'm Aria, your assistant. "
    "My voice is clean, fast, and ready to help."
)
DEFAULT_HI_TEXT = (
    "Haan, bilkul! Main Aria hoon. "
    "Aapka system ab bilkul fast aur ready hai."
)


def _select_presets(query: str | None) -> list[str]:
    if not query:
        return list(VOICE_PRESETS)

    q = query.strip()
    if q.isdigit():
        idx = int(q) - 1
        if 0 <= idx < len(VOICE_PRESETS):
            return [VOICE_PRESETS[idx]]
        raise SystemExit(f"Index out of range: {q} (expected 1..{len(VOICE_PRESETS)})")

    ql = q.lower()
    exact = [v for v in VOICE_PRESETS if v.lower() == ql]
    if exact:
        return exact

    matches = [v for v in VOICE_PRESETS if ql in v.lower()]
    if matches:
        return matches

    # Allow testing any arbitrary Edge TTS voice name too
    return [q]


def _default_text_for(voice: str) -> str:
    if voice.lower().startswith("hi-"):
        return DEFAULT_HI_TEXT
    return DEFAULT_EN_TEXT


def generate_sample(
    voice: str,
    text: str,
    fmt: str = "wav",
    play: bool = False,
) -> dict:
    """Generate one sample file and return timing/metadata."""
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    out_path = os.path.join(SAMPLE_DIR, f"{voice}.{fmt}")

    t0 = time.perf_counter()
    if fmt == "mp3":
        mp3_bytes = aria_voice.synth_mp3_bytes(text, voice=voice)
        elapsed = time.perf_counter() - t0
        with open(out_path, "wb") as f:
            f.write(mp3_bytes)
        duration = None
        sr = aria_voice.SAMPLE_RATE
        size_kb = len(mp3_bytes) / 1024.0
        if play:
            import io
            import sounddevice as sd
            import soundfile as sf

            audio, sr = sf.read(io.BytesIO(mp3_bytes), dtype="float32")
            duration = len(audio) / sr
            sd.play(audio, samplerate=sr)
            sd.wait()
    else:
        audio, sr = aria_voice.synth(text, voice=voice)
        elapsed = time.perf_counter() - t0
        data = aria_voice.wav_bytes(audio, sr, fmt="WAV")
        with open(out_path, "wb") as f:
            f.write(data)
        duration = len(audio) / sr
        size_kb = len(data) / 1024.0
        if play:
            import sounddevice as sd

            sd.play(audio, samplerate=sr)
            sd.wait()

    return {
        "voice": voice,
        "text": text,
        "path": out_path,
        "latency_s": elapsed,
        "duration_s": duration,
        "sample_rate": sr,
        "size_kb": size_kb,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Test Aria Edge TTS female voice presets.")
    parser.add_argument(
        "preset",
        nargs="?",
        default=None,
        help="Optional preset name, substring (e.g. 'aria', 'ava', 'swara'), or index 1-5.",
    )
    parser.add_argument("--text", default=None, help="Custom sentence to synthesize.")
    parser.add_argument(
        "--format",
        choices=("wav", "mp3"),
        default="wav",
        help="Output sample format (default: wav).",
    )
    parser.add_argument("--play", action="store_true", help="Play each sample after generating.")
    parser.add_argument("--list", action="store_true", help="List available presets and exit.")
    args = parser.parse_args()

    if args.list:
        print("Aria Edge TTS VOICE_PRESETS:")
        for i, v in enumerate(VOICE_PRESETS, 1):
            tag = " (default)" if v == aria_voice.EDGE_VOICE else ""
            tag += " (hindi default)" if v == EDGE_HINDI_VOICE else ""
            print(f"  {i}. {v}{tag}")
        return 0

    if aria_voice.TTS_ENGINE != "edge":
        print(f"Note: TTS_ENGINE={aria_voice.TTS_ENGINE!r}; sample generator targets Edge TTS voices.")

    print(
        f"Engine: {aria_voice.TTS_ENGINE} | Default voice: {aria_voice.EDGE_VOICE} | "
        f"Hindi voice: {EDGE_HINDI_VOICE} | Rate: {EDGE_RATE} | Pitch: {EDGE_PITCH}"
    )
    print(f"Saving {args.format.upper()} samples to: {SAMPLE_DIR}\n")

    selected = _select_presets(args.preset)
    results = []
    for voice in selected:
        text = args.text if args.text else _default_text_for(voice)
        try:
            res = generate_sample(voice, text, fmt=args.format, play=args.play)
            results.append(res)
            dur_str = f"{res['duration_s']:.2f}s" if res["duration_s"] is not None else "n/a"
            print(
                f"[OK] {res['voice']:<30} | synth={res['latency_s']:.2f}s | "
                f"audio={dur_str} @ {res['sample_rate']}Hz | {res['size_kb']:.1f} KB | {res['path']}"
            )
        except Exception as e:
            print(f"[FAIL] {voice}: {e}")
            return 1

    avg = sum(r["latency_s"] for r in results) / len(results) if results else 0.0
    print(f"\nGenerated {len(results)} sample(s). Average synth latency: {avg:.2f}s")
    print("To switch Aria's default voice, set EDGE_VOICE in aria-core/.env or aria-voice/config.py.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
