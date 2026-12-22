"""App-level request flow: fresh captures, overlapping requests, remote triggers.

The overlap test runs in a child process because the bug it guards against
(dropping a running QThread) aborts the interpreter.
"""
import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

PRELUDE = """
import os, sys, time
from types import SimpleNamespace as NS
from PIL import Image
from PySide6.QtCore import QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QApplication
qt = QApplication([])
import screensense.app as A
import screensense.telegram as T
from screensense.providers import Conversation
from screensense.ui import AnswerPanel
from screensense.capture import Frame

class Provider:
    display_name = "Fake"; model = "m"
    def __init__(self): self.seen = []
    def stream(self, conv, system, max_tokens=0):
        turn = conv.turns[-1]
        self.seen.append(turn)
        for _ in range(4):
            time.sleep(0.1)
            yield (turn.text or "shot") + " "

class Screen:
    shots = 0
    fail = False
    panel_visible = None

def grab():
    Screen.panel_visible = app.panel.isVisible()
    if Screen.fail: return None
    Screen.shots += 1
    return Frame(image=Image.new("RGB", (40, 30), (Screen.shots, 0, 0)), timestamp=0)
A.capture.grab_screen = grab

sent = []
T.send_to_telegram = lambda tok, chat, text: sent.append(text)
app = A.ScreenSenseApp.__new__(A.ScreenSenseApp)
QObject.__init__(app)
app.config = NS(output_mode="screen", telegram_token="t", telegram_chat_id="c",
                highlight_enabled=True, highlight_dim_background=True, highlight_pulse=True,
                highlight_color_rgb=(255, 230, 0), highlight_outline_width=8, save=lambda: None)
app.provider = Provider(); app.conversation = Conversation(); app.panel = AnswerPanel()
app._active_highlight = None
app._init_request_state()

def spin(sec):
    # Not qt.quit(): that closes every window.
    loop = QEventLoop(); QTimer.singleShot(int(sec * 1000), loop.quit); loop.exec()
"""


def run_child(body: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    code = PRELUDE + textwrap.dedent(body) + "\nprint('SURVIVED', flush=True)\nos._exit(0)\n"
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, timeout=45,
                          capture_output=True, text=True, encoding="utf-8")


class RequestFlow(unittest.TestCase):
    def check(self, body):
        r = run_child(body)
        self.assertIn("SURVIVED", r.stdout, f"exit {r.returncode}\n{r.stdout}\n{r.stderr}")

    def test_overlapping_requests_keep_only_the_newest(self):
        self.check("""
            app._handle_followup("first")
            QTimer.singleShot(150, lambda: app._handle_followup("second"))
            spin(1.5)
            text = app.panel.body.toPlainText()
            assert text.endswith("second second second second "), text
            assert [t.text for t in app.conversation.turns if t.role == "assistant"] == ["second " * 4]
            assert not app._requests and app._current_request is None
        """)

    def test_every_capture_is_a_new_screenshot_without_our_panel(self):
        self.check("""
            app.panel.show()
            app._capture_and_ask(); spin(1.0)
            assert Screen.panel_visible is False
            assert app.panel.isVisible()
            app._capture_and_ask(); spin(1.0)
            a, b = app.provider.seen
            assert Screen.shots == 2 and a.image_png != b.image_png
        """)

    def test_the_running_app_never_captures_by_itself(self):
        self.check("""
            import mss
            from screensense.config import Config
            from screensense.mouse_hotkeys import MouseHotkeyListener
            opened = []
            mss.mss = lambda *a, **k: opened.append(1)
            Config.load = classmethod(lambda cls: cls())
            A.obtain_provider_and_key = lambda cfg: ("openwebui", "k", "m", {"base_url": "http://127.0.0.1:9"})
            A.HotkeyListener.start = MouseHotkeyListener.start = lambda self: None
            app = A.ScreenSenseApp(qt)
            spin(2.5)
            assert Screen.shots == 0 and not opened
            app.act_ask.trigger(); spin(0.4)
            assert Screen.shots == 1
        """)

    def test_highlight_can_be_turned_off(self):
        self.check("""
            import json
            import screensense.ocr as O
            from screensense.capture import OcrBox
            from screensense.quiz import QuizWorker
            QuizWorker._save_diagnostics = lambda self, png: None
            reads = []
            O.ocr_full_detail = lambda img, should_stop=None: reads.append(1) or [OcrBox("C. 10", 5, 5, 20, 10)]
            app.provider.complete_json = lambda **k: json.dumps({
                "found_question": True, "question": "q", "answers": [{"letter": "C", "text": "C. 10"}]})
            app._capture_and_quiz(); spin(1)
            assert app._active_highlight is not None and len(reads) == 1
            app._toggle_highlight(False)
            assert app._active_highlight is None and app.config.highlight_enabled is False
            app._capture_and_quiz(); spin(1)
            text = app.panel.body.toPlainText()
            assert app._active_highlight is None and len(reads) == 1
            assert "Correct answer (C): C. 10" in text and "locate" not in text, text
        """)

    def test_two_quick_presses_make_one_capture(self):
        self.check("""
            app._capture_and_ask(); app._capture_and_ask(); spin(1.0)
            assert Screen.shots == 1 and len(app.provider.seen) == 1
        """)

    def test_failed_remote_capture_does_not_redirect_the_next_answer(self):
        self.check("""
            Screen.fail = True
            assert app._handle_remote_trigger("ask") == (True, ""); spin(0.4)
            assert len(sent) == 1 and "Couldn't capture" in sent[0], sent
            Screen.fail = False
            app._capture_and_ask(); spin(1.0)
            assert len(sent) == 1 and "shot" in app.panel.body.toPlainText()
        """)

    def test_remote_answer_goes_to_telegram_then_resets(self):
        self.check("""
            app._handle_remote_trigger("ask"); spin(1.0)
            assert sent[-1].startswith("shot") and not app._force_telegram
            assert app.panel.body.toPlainText() == ""
        """)

    def test_enter_during_an_answer_keeps_the_typed_text(self):
        self.check("""
            asked = []
            app.panel.ask_followup.connect(asked.append)
            app.panel.input.setText("one"); app.panel._send()
            app.panel.input.setText("two"); app.panel._send()
            assert asked == ["one"] and app.panel.input.text() == "two"
        """)


if __name__ == "__main__":
    unittest.main()
