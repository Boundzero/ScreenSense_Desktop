"""Finding the right answer on screen, and drawing the box in the right place."""
import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageDraw, ImageFont
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication

import screensense.highlight as H
from screensense.ocr import ocr_full_detail
from screensense.quiz import locate_answer
from screensense.capture import OcrBox


def rows(*texts):
    """One OCR box per row; a list puts several boxes side by side."""
    out = []
    for i, t in enumerate(texts):
        for j, part in enumerate(t if isinstance(t, list) else [t]):
            out.append(OcrBox(part, 100 + j * 200, i * 50, 150, 20))
    return out


class LocateAnswer(unittest.TestCase):
    def row(self, text, letter, *texts):
        rect, _ = locate_answer(text, letter, rows(*texts))
        return None if rect is None else rect[1] // 50

    def test_picks_the_answer_line(self):
        cats = ("How many of the 100 cats are left?", "A. 1", "B. 100", "C. 10", "D. 1000")
        cases = [
            ("C. 10", "C", cats, 3),
            ("10", None, ("Of 100 cats, 10 left?", "100", "1000", "10"), 3),
            ("C. 10", "C", ("100 cats?", "A.1", "B.100", "C.10"), 3),
            ("B. Paris", "B", ("Is Paris or London the capital?", "A. London", "B. Paris"), 2),
            ("Paris", "B", ("Is Paris or London the capital?", "A. London", "(b) Paris"), 2),
            ("B. C#", "B", ("Which?", "A. C++", "B. C#", "C. C"), 2),
            ("A. -5", "A", ("Which?", "A. -5", "B. 5"), 1),
            ("B. 3.14", "B", ("What is pi?", "A. 3.41", "B. 3.14", "C. 4.13"), 2),
            ("3.14", None, ("What is pi?", "3.41", "3.14"), 2),
            ("C:\\Windows", None, ("Which folder?", "C:\\Users", "C:\\Windows"), 2),
            # Two questions visible, same letters
            ("B. Venus", "B", ("Q1", "A. Mars", "B. Earth", "Q2", "A. Moon", "B. Venus"), 5),
            # OCR misread some characters
            ("C. Photosynthesis", "C", ("Which?", "A. Osmosis", "B. Mitosis", "C.Ph0tosynthesls"), 3),
            # Answer wraps; OCR has its first line
            ("B. The router forwards the packet to the default gateway because no route matches", "B",
             ("Why?", "A. The router drops the packet", "B. The router forwards the packet to the", "default gateway because no route matches"), 2),
            # Near-identical choices
            ("D. It is not encrypted", "D", ("Which?", "A. It is encrypted", "D. It is not encrypted"), 2),
        ]
        for text, letter, screen, want in cases:
            with self.subTest(text=text, screen=screen):
                self.assertEqual(self.row(text, letter, *screen), want)

    def test_split_and_side_by_side_choices(self):
        rect, _ = locate_answer("B. The Pacific Ocean", "B", rows(["A.", "Atlantic"], ["B.", "The Pacific", "Ocean"]))
        self.assertEqual(rect, (100, 50, 550, 20))
        rect, _ = locate_answer("B. Paris", "B", rows(["A. Rome", "B. Paris", "C. Oslo"]))
        self.assertEqual(rect, (300, 0, 150, 20))
        rect, _ = locate_answer("A. Rome", "A", rows(["A.", "Rome", "B.", "Paris"]))
        self.assertEqual(rect, (100, 0, 350, 20))

    def test_no_highlight_rather_than_a_wrong_one(self):
        self.assertIsNone(self.row("C. 10", "C", "How many of the 100 cats?", "100", "1000"))
        self.assertIsNone(self.row("B. Paris", "B", "Is Paris or London the capital of France?"))
        self.assertIsNone(self.row("", None, "x"))
        self.assertEqual(locate_answer("A. x", "A", []), (None, "none"))


class LargeScreen(unittest.TestCase):
    def test_reads_normal_text_on_a_5120x3600_desktop(self):
        img = Image.new("RGB", (5120, 3600), "white")
        draw = ImageDraw.Draw(img)
        font = ImageFont.truetype("arial.ttf", 20)
        # The rows cross the seams between strips.
        placed = {}
        for i in range(24):
            y = 1100 + i * 37
            placed[f"Choice number {i + 100}"] = y
            draw.text((2000, y), f"Choice number {i + 100}", font=font, fill="black")
        boxes = ocr_full_detail(img)
        self.assertEqual(len(boxes), len(placed), [b.text for b in boxes])
        for text, y in placed.items():
            rect, quality = locate_answer(text, None, boxes)
            self.assertIsNotNone(rect, text)
            self.assertLess(abs(rect[1] - y), 12, text)
            self.assertLess(abs(rect[0] - 2000), 12, text)

    def test_stops_early_when_asked(self):
        self.assertEqual(ocr_full_detail(Image.new("RGB", (50, 50)), should_stop=lambda: True), [])


class FakeScreen:
    def __init__(self, x, y, w, h, dpr):
        self._g, self._d = QRect(x, y, w, h), dpr

    def geometry(self):
        return self._g

    def devicePixelRatio(self):
        return self._d


class MixedScales(unittest.TestCase):
    def test_each_monitor_uses_its_own_scale(self):
        main, upper = FakeScreen(0, 0, 3413, 1440, 1.5), FakeScreen(1343, -1440, 2048, 1152, 1.25)
        with mock.patch.object(H, "QGuiApplication") as app:
            app.screens.return_value = [main, upper]
            app.primaryScreen.return_value = main
            self.assertEqual(H.to_logical((300, 600, 150, 30)), (200, 400, 100, 20))
            self.assertEqual(H.to_logical((1343 + 250, -1440 + 500, 125, 25)), (1343 + 200, -1440 + 400, 100, 20))
            self.assertIs(H.screen_at(2000, -100), upper)



class ClickToClear(unittest.TestCase):
    def setUp(self):
        self.qt = QApplication.instance() or QApplication([])
        self.down, self.pos = set(), QPoint(0, 0)
        for target, fake in ((H, "_is_down"), (H.QCursor, "pos")):
            value = (lambda vk: vk in self.down) if fake == "_is_down" else (lambda: self.pos)
            patch = mock.patch.object(target, fake, value)
            patch.start(); self.addCleanup(patch.stop)

    def overlay(self, *rects):
        o = H.HighlightOverlay([H.HighlightTarget(r, "x") for r in rects], pulse=False)
        self.closed = []
        o.dismissed.connect(lambda: self.closed.append(1))
        o._poll_input()
        return o

    def press(self, o, key, x=0, y=0):
        self.pos = o.geometry().topLeft() + QPoint(x, y)
        self.down = {key}; o._poll_input()
        self.down = set(); o._poll_input()

    def test_clicking_the_answer_closes_it_once(self):
        o = self.overlay((100, 100, 80, 20))
        self.press(o, H.VK_LBUTTON, 400, 300)
        self.assertEqual(self.closed, [])
        self.press(o, H.VK_LBUTTON, 140, 110)
        o._dismiss()
        self.assertEqual(self.closed, [1])

    def test_several_answers_clear_one_at_a_time(self):
        o = self.overlay((100, 100, 80, 20), (100, 200, 80, 20))
        self.press(o, H.VK_LBUTTON, 140, 110)
        self.press(o, H.VK_LBUTTON, 140, 110)
        self.assertEqual((o._clicked, self.closed), ({0}, []))
        o.grab()   # still paints
        self.press(o, H.VK_LBUTTON, 140, 210)
        self.assertEqual(self.closed, [1])

    def test_escape_closes_all_and_a_held_button_does_not(self):
        self.down, self.pos = {H.VK_LBUTTON}, QPoint(140, 110)
        o = self.overlay((100, 100, 80, 20), (100, 200, 80, 20))
        self.assertEqual((o._clicked, self.closed), (set(), []))
        self.press(o, H.VK_ESCAPE)
        self.assertEqual(self.closed, [1])


if __name__ == "__main__":
    unittest.main()
