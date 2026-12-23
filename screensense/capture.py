"""Screen capture.

Only runs when the user asks for it (hotkey, tray menu, panel button or remote
trigger). Nothing in ScreenSense looks at the screen on its own.
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Optional

import mss
from PIL import Image


@dataclass
class OcrBox:
    """A single recognized text region, in pixels of the image it came from."""
    text: str
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height


@dataclass
class Frame:
    image: Image.Image
    timestamp: float
    # Where the image's top-left pixel is on the desktop. Not (0, 0) for a region,
    # or when a monitor sits left of or above the main one.
    origin: tuple[int, int] = (0, 0)


def to_png_bytes(img: Image.Image, max_side: int = 1568) -> bytes:
    """Resize to Claude's recommended max dimension and encode as PNG."""
    w, h = img.size
    scale = min(1.0, max_side / max(w, h))
    if scale < 1.0:
        img = img.resize((int(w * scale), int(h * scale)), Image.LANCZOS)
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def grab_screen() -> Optional[Frame]:
    """Capture all monitors as one image, or None if that failed."""
    try:
        with mss.mss() as sct:
            monitor = sct.monitors[0]
            raw = sct.grab(monitor)
            img = Image.frombytes("RGB", raw.size, raw.rgb)
            return Frame(image=img, timestamp=time.time(),
                         origin=(monitor["left"], monitor["top"]))
    except Exception as e:
        print(f"[ScreenSense] screen capture failed: {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)
        return None
