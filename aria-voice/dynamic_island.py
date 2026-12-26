# -*- coding: utf-8 -*-
"""Dynamic Island overlay for Aria: a sleek always-on-top pill at the top center
of the screen showing live state (Listening / Hearing / Thinking / Speaking) and
the live transcription of what you said.

Drawn 2x supersampled with Pillow onto a borderless transparent Tk window so
edges stay crisp (inspired by OpenUltron's pilot_pill.py).
"""

from __future__ import annotations

import functools
import math
import queue
import threading
import time
import tkinter as tk

from PIL import Image, ImageDraw, ImageFont, ImageTk

KEY = (1, 2, 3)  # chroma-key background -> made transparent by Windows/Tk
BASE_W, H = 480, 48
MAX_W = 720
SS = 2  # supersampling for smooth rounded edges

ACCENT = {
    "idle": (110, 120, 140),
    "listening": (255, 72, 88),    # soft red mic live
    "hearing": (56, 189, 248),     # cyan: transcribing what you said
    "thinking": (255, 186, 66),    # amber: LLM thinking
    "speaking": (46, 229, 157),    # emerald: Aria speaking
    "error": (255, 80, 80),
}

LABELS = {
    "idle": "ARIA",
    "listening": "LISTENING",
    "hearing": "HEARD",
    "thinking": "THINKING",
    "speaking": "ARIA",
    "error": "ALERT",
}


@functools.cache
def _font(name: str, size: int, variation: str = "") -> ImageFont.FreeTypeFont:
    try:
        f = ImageFont.truetype(name, size)
        if variation:
            f.set_variation_by_name(variation)
        return f
    except OSError:
        return ImageFont.load_default(size)


def _mix(a: tuple[int, ...], b: tuple[int, ...], t: float) -> tuple[int, ...]:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b, strict=False))


def render_pill(state: str, text: str, tick: int, width: int = BASE_W) -> Image.Image:
    """Render one smooth Dynamic Island frame."""
    st = state if state in ACCENT else "idle"
    acc = ACCENT[st]
    active = st in ("listening", "hearing", "thinking", "speaking")
    s = SS
    w, h = round(width * s), round(H * s)

    img = Image.new("RGB", (w, h), KEY)

    # Dark glass capsule vertical gradient
    grad = Image.new("RGB", (1, h))
    for y in range(h):
        grad.putpixel((0, y), _mix((22, 25, 33), (10, 11, 16), y / h))
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2, fill=255)
    img.paste(grad.resize((w, h)), (0, 0), mask)

    d = ImageDraw.Draw(img)
    u = s
    rim = _mix((42, 46, 56), acc, 0.72 if active else 0.35)
    d.rounded_rectangle(
        (u * 0.5, u * 0.5, w - u * 1.5, h - u * 1.5),
        radius=h // 2,
        outline=rim,
        width=round(u * 1.2),
    )

    # Left status reticle / pulsing core
    cx, cy, r = 26 * u, h / 2, 10 * u
    spin = (tick * 11) % 360 if active else 0
    for q in range(3):
        a = spin + q * 120
        d.arc((cx - r, cy - r, cx + r, cy + r), a, a + 68, fill=acc, width=round(u * 1.6))
    pulse = 0.5 + 0.5 * math.sin(tick * (0.55 if active else 0.18))
    core = r * (0.28 + 0.12 * pulse)
    d.ellipse((cx - core, cy - core, cx + core, cy + core), fill=acc)

    # State badge
    x = 46 * u
    badge_font = _font("bahnschrift.ttf", round(12 * s), "SemiBold Condensed")
    badge = LABELS.get(st, "ARIA")
    d.text((x, cy), badge, font=badge_font, fill=acc, anchor="lm")
    x += d.textlength(badge, font=badge_font) + 10 * u

    # Divider
    d.line((x, cy - 9 * u, x, cy + 9 * u), fill=(48, 53, 66), width=round(u))
    x += 11 * u

    # Live transcript / status text (truncated cleanly to fit)
    text_font = _font("segoeui.ttf", round(12 * s))
    right = w - 20 * u
    msg = " ".join((text or "").split())
    if not msg:
        msg = "Standing by..."
    avail = max(40 * u, right - x)
    if d.textlength(msg, font=text_font) > avail:
        while msg and d.textlength("…" + msg, font=text_font) > avail:
            msg = msg[1:]
        msg = "…" + msg.lstrip()
    color = (240, 244, 250) if st in ("hearing", "speaking") else (196, 204, 218)
    d.text((x, cy), msg, font=text_font, fill=color, anchor="lm")

    # Subtle bottom activity sweep while listening/thinking/speaking
    if active:
        span, y = w * 0.20, h - 3.2 * u
        head = ((tick * 0.04) % 1.3 - 0.15) * w
        for i in range(18):
            t = i / 17
            x0 = head - span * (1 - t)
            seg = (x0, y, x0 + span / 17 + 1, y + 1.4 * u)
            if h / 2 < seg[0] < w - h / 2:
                d.rectangle(seg, fill=_mix((10, 11, 16), acc, t ** 2))

    return img.resize((round(width), round(H)), Image.LANCZOS)


class DynamicIsland:
    """Thread-safe floating Dynamic Island pill at the top center of the screen."""

    def __init__(self) -> None:
        self._q: queue.Queue[tuple[str, str] | None] = queue.Queue()
        self._ready = threading.Event()
        self._state = "idle"
        self._text = "Standing by..."
        self._thread: threading.Thread | None = None

    def start(self) -> "DynamicIsland":
        if self._thread and self._thread.is_alive():
            return self
        self._thread = threading.Thread(target=self._run, name="aria-island", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)
        return self

    def update(self, state: str, text: str = "") -> None:
        """Update the pill's state and live transcript text from any thread."""
        self._q.put((state, text))

    def close(self) -> None:
        self._q.put(None)

    def _run(self) -> None:
        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        key_hex = f"#{KEY[0]:02x}{KEY[1]:02x}{KEY[2]:02x}"
        root.configure(bg=key_hex)
        try:
            root.attributes("-transparentcolor", key_hex)
        except tk.TclError:
            pass

        sw = root.winfo_screenwidth()
        cur_w = BASE_W
        root.geometry(f"{cur_w}x{H}+{(sw - cur_w) // 2}+14")

        label = tk.Label(root, bg=key_hex, bd=0, highlightthickness=0)
        label.pack(fill="both", expand=True)

        # Allow dragging vertically/horizontally if user wants to reposition it
        drag = {"x": 0, "y": 0}
        label.bind("<ButtonPress-1>", lambda e: drag.update(x=e.x, y=e.y))
        label.bind(
            "<B1-Motion>",
            lambda e: root.geometry(f"+{root.winfo_x() + e.x - drag['x']}+{root.winfo_y() + e.y - drag['y']}"),
        )

        self._ready.set()
        tick = 0
        photo_ref: list[ImageTk.PhotoImage] = []

        def loop() -> None:
            nonlocal tick, cur_w
            try:
                while True:
                    item = self._q.get_nowait()
                    if item is None:
                        root.destroy()
                        return
                    self._state, self._text = item
            except queue.Empty:
                pass

            # Grow slightly for longer transcripts, shrink back when short
            want_w = min(MAX_W, max(BASE_W, 180 + len(self._text or "") * 7))
            if abs(want_w - cur_w) > 2:
                cur_w = round(cur_w + (want_w - cur_w) * 0.25)
                x = (sw - cur_w) // 2
                y = root.winfo_y() if root.winfo_y() >= 0 else 14
                root.geometry(f"{cur_w}x{H}+{x}+{y}")

            frame = render_pill(self._state, self._text, tick, cur_w)
            photo = ImageTk.PhotoImage(frame)
            label.configure(image=photo)
            photo_ref[:] = [photo]
            tick += 1
            root.after(70, loop)

        loop()
        root.mainloop()


if __name__ == "__main__":
    # Quick self-test: cycle states visibly for ~6 seconds
    island = DynamicIsland().start()
    island.update("listening", "Speak now...")
    time.sleep(1.8)
    island.update("hearing", "All set, sir. Open Opera and check my email.")
    time.sleep(2.2)
    island.update("thinking", "Routing to Gemini...")
    time.sleep(1.2)
    island.update("speaking", "Opera is up, sir.")
    time.sleep(1.8)
    island.close()
    print("dynamic island ok")
