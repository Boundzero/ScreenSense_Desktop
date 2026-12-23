"""Open WebUI streaming: failures must never look like an empty answer."""
import contextlib
import io
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from screensense.providers import Conversation, OpenWebUIProvider, Turn, humanize_provider_error


class Handler(BaseHTTPRequestHandler):
    reply = b""

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(self.reply)


class StreamErrors(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.p = OpenWebUIProvider("k", "m", base_url=f"http://127.0.0.1:{cls.srv.server_port}")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def ask(self, reply: bytes, quiz=False) -> str:
        Handler.reply = reply
        with contextlib.redirect_stderr(io.StringIO()):
            if quiz:
                return self.p.complete_json(b"png", "q", "s")
            return "".join(self.p.stream(Conversation(turns=[Turn(role="user", text="hi")]), "s"))

    def test_errors_inside_the_stream_are_raised(self):
        for reply in (
            b'data: {"error":{"message":"CUDA out of memory"}}\n\ndata: [DONE]\n\n',
            b'data: {"error":"CUDA out of memory"}\n\n',
            b'{"error":{"message":"CUDA out of memory"}}\n',
            b'data: {"choices":[{"delta":{"content":"par"}}]}\n\ndata: {"error":"CUDA out of memory"}\n\n',
        ):
            for quiz in (False, True):
                with self.subTest(reply=reply, quiz=quiz):
                    with self.assertRaisesRegex(RuntimeError, "CUDA out of memory") as cm:
                        self.ask(reply, quiz)
                    self.assertIn("CUDA out of memory", humanize_provider_error(cm.exception, "x", "m"))

    def test_ollama_format_error_is_raised(self):
        Handler.reply = b'{"error":"CUDA out of memory"}\n'
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "CUDA out of memory"):
                list(self.p._http_chat_ollama([], 10, stream=True))

    def test_empty_reply_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "empty response"):
            self.ask(b"data: [DONE]\n\n")

    def test_normal_and_reasoning_replies_still_work(self):
        chunk = b'data: {"choices":[{"delta":{"%s":"ok"}}],"error":null}\n\ndata: [DONE]\n\n'
        self.assertEqual(self.ask(chunk % b"content"), "ok")
        self.assertEqual(self.ask(chunk % b"reasoning"), "ok")


if __name__ == "__main__":
    unittest.main()
