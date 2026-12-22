"""Thread-safe OCR helper.

onnxruntime sessions are not safe to call from a thread other than the one
that created them — doing so causes access-violation crashes on Windows.

This helper maintains a per-thread OCR engine. The first call from a given
thread creates an engine bound to that thread. Subsequent calls from the
same thread reuse it. Calls from other threads create their own engine.

This is the right tradeoff for ScreenSense: we have at most two threads
that do OCR (the watcher's auto-suggest scan, and the on-demand quiz worker),
so we end up with at most two engine instances — a modest memory cost in
exchange for crash-free behavior.
"""
from __future__ import annotations

import os
import sys
import threading
from typing import Callable, Optional, TYPE_CHECKING

from PIL import Image

if TYPE_CHECKING:
    from .watcher import OcrBox


_engines: dict[int, object] = {}
_engines_lock = threading.Lock()


def _get_or_create_engine() -> Optional[object]:
    """Return the OCR engine bound to the *calling* thread, creating it if needed."""
    tid = threading.get_ident()
    with _engines_lock:
        if tid in _engines:
            return _engines[tid]
    # Outside the lock: import + construction can be slow, and we don't want
    # to block other threads' lookups while this one initializes.
    try:
        from rapidocr_onnxruntime import RapidOCR
        # More threads than this makes it slower, not faster. The default 2000 px
        # side limit would shrink the strips used by ocr_full_detail().
        engine = RapidOCR(intra_op_num_threads=min(8, os.cpu_count() or 4), max_side_len=8000)
        print("[ScreenSense] text recognition ready", file=sys.stderr, flush=True)
    except Exception as e:
        print(f"[ScreenSense] text recognition unavailable: {type(e).__name__}: {e}",
              file=sys.stderr, flush=True)
        engine = None
    with _engines_lock:
        # Race-check: another thread might have populated this slot. Unlikely
        # (only one thread per tid by definition) but harmless to handle.
        _engines.setdefault(tid, engine)
        return _engines[tid]


def ocr_image_with_positions(img: Image.Image) -> list["OcrBox"]:
    """Run OCR on a PIL image and return boxes in the image's coordinate space.

    Safe to call from any thread. The engine is created lazily per-thread.
    """
    engine = _get_or_create_engine()
    if engine is None:
        return []

    # Downscale for OCR speed, remember the scale factor to map boxes back.
    small = img.copy()
    small.thumbnail((1280, 720), Image.LANCZOS)
    return _read(engine, small, img.width / small.width, img.height / small.height)


# Full-detail OCR: strip height and overlap in pixels. The overlap has to be
# taller than a line of text, so every line is whole in at least one strip.
_STRIP_H = 1000
_STRIP_OVERLAP = 100


def ocr_full_detail(
    img: Image.Image, should_stop: Callable[[], bool] = lambda: False,
) -> list["OcrBox"]:
    """Like ocr_image_with_positions(), but able to read a whole large desktop.

    That one shrinks everything to 1280x720, which makes normal text on a 4K or
    multi-monitor capture unreadable. This one takes seconds rather than a
    fraction of one, so it's for on-demand use only.
    """
    engine = _get_or_create_engine()
    if engine is None:
        return []

    scale = 1.0 if img.width * img.height <= 6_000_000 else 0.75
    if scale != 1.0:
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)

    boxes: list["OcrBox"] = []
    top = 0
    while not should_stop():
        bottom = min(top + _STRIP_H, img.height)
        if img.height - bottom < _STRIP_OVERLAP * 2:
            bottom = img.height   # no sliver at the end
        strip = img.crop((0, top, img.width, bottom))
        for box in _read(engine, strip, 1 / scale, 1 / scale):
            # Text touching a cut edge is incomplete; the other strip has it whole.
            cut_top = top > 0 and box.y * scale <= 3
            cut_bottom = bottom < img.height and box.bottom * scale >= strip.height - 3
            if cut_top or cut_bottom:
                continue
            box.y += int(top / scale)
            if not any(_same_place(box, b) for b in boxes):
                boxes.append(box)
        if bottom == img.height:
            break
        top = bottom - _STRIP_OVERLAP
    return boxes


def _same_place(a: "OcrBox", b: "OcrBox") -> bool:
    w = min(a.right, b.right) - max(a.x, b.x)
    h = min(a.bottom, b.bottom) - max(a.y, b.y)
    return w > 0 and h > 0 and w * h >= 0.6 * min(a.width * a.height, b.width * b.height)


def _read(engine, img: Image.Image, scale_x: float, scale_y: float) -> list["OcrBox"]:
    """OCR one image as is, multiplying the box coordinates by the scales."""
    from .watcher import OcrBox

    try:
        # use_cls detects upside-down text, which screens don't have.
        result, _ = engine(img, use_cls=False)
    except Exception:
        return []
    if not result:
        return []

    boxes: list[OcrBox] = []
    for entry in result:
        if len(entry) < 2:
            continue
        poly, text = entry[0], entry[1]
        if not text or not poly:
            continue
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        x_min, y_min = min(xs), min(ys)
        x_max, y_max = max(xs), max(ys)
        boxes.append(OcrBox(
            text=text,
            x=int(x_min * scale_x),
            y=int(y_min * scale_y),
            width=int((x_max - x_min) * scale_x),
            height=int((y_max - y_min) * scale_y),
        ))
    return boxes
