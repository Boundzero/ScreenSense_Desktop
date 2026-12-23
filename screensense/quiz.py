"""Quiz mode — identify correct answer(s) to a question on screen and locate them.

Strategy:
  1. OCR the capture with positional data, while the model is answering.
  2. Ask Claude to identify the correct answer(s), returning a structured
     response. Handles single-answer, "select all that apply", and
     "select N" questions.
  3. Match each answer's text against our OCR boxes to find pixel coordinates.
  4. Hand the list of bounding rects to the highlight overlay.

The text-matching step is robust to minor OCR errors (whitespace, casing,
small character substitutions). If matching fails for an answer, we still
show it in the chat panel — the user just doesn't get a highlight for that one.
"""
from __future__ import annotations

import json
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Optional

from PIL import Image
from PySide6.QtCore import QObject, QThread, Signal

from .providers import Provider
from .capture import OcrBox, to_png_bytes


QUIZ_SYSTEM_PROMPT = """You are an exam-helper analyzing a screenshot. Your job
is to identify the correct answer(s) to a question shown in the image.

# When to set found_question

Set found_question: TRUE in ALL of these situations:
  - You see a question with lettered choices (A, B, C, D…)
  - You see a question with numbered choices (1, 2, 3, 4…)
  - You see selectable options with bullets, radio buttons, or checkboxes
  - You see a fill-in-the-blank with selectable options
  - You see ANY test, quiz, exam, survey, or poll content
  - You see what LOOKS like answer choices even if the question stem is
    cut off by the crop — pick the most likely correct one and mark it
    confidence "low"
  - You see a coding question with multiple solution choices
  - You see a medical, legal, technical, or any subject-matter question

Set found_question: FALSE ONLY in these specific situations:
  - The image is a chat window, email, or social media feed
  - The image shows only prose text (article, blog post, documentation)
  - The image shows only an application UI with no test content
  - The image is mostly blank or shows a desktop wallpaper
  - You genuinely see NOTHING that looks like answer choices

# Crucial rule

If you can see ANY indication of selectable answers — even partial, even
unclear, even with a cut-off stem — set found_question to TRUE and pick the
most likely answer. Mark confidence as "low" when uncertain. Users find a
low-confidence guess far more useful than "found_question: false".

# Question types

  - "single"     — one correct answer (the default)
  - "select_n"   — explicitly asks for N answers ("select two", "choose 3")
  - "select_all" — "select all that apply", number unspecified

# Required output format

Respond with ONLY a JSON object — no prose before or after, no markdown:

{
  "found_question": true | false,
  "question": "a short summary of the question — 20 words max, NOT a verbatim transcription. Long scenarios should be condensed.",
  "question_type": "single" | "select_n" | "select_all",
  "answers": [
    {
      "letter": "A" | "B" | "1" | etc. (or null if not letter-keyed),
      "text": "the exact verbatim text of this correct answer as it appears on screen",
      "rationale": "1 sentence on why this answer is correct"
    }
  ],
  "overall_explanation": "1-2 sentence summary (optional)",
  "confidence": "high" | "medium" | "low"
}

# Answer text formatting (CRITICAL)

For each answer's "text" field: copy it EXACTLY as it appears on screen,
including any prefix like "A." or "1)". This is essential — the app uses
this text to locate and highlight the answer on the user's screen via OCR
matching. If the on-screen text is "B. Photosynthesis", write exactly
"B. Photosynthesis" — not "Photosynthesis" alone, not "Option B".

# Count rule

  - For "single" questions: the answers array has EXACTLY ONE entry
  - For "select_n" questions: EXACTLY N entries
  - For "select_all": every correct answer, in screen order (top-to-bottom)"""


@dataclass
class AnswerMatch:
    """One correct answer plus its located position on screen."""
    letter: Optional[str]
    text: str
    rationale: str
    # Set after OCR matching:
    highlight_rect: Optional[tuple[int, int, int, int]] = None
    match_quality: str = "none"


@dataclass
class QuizResult:
    found_question: bool
    question: str
    question_type: str    # "single" | "select_n" | "select_all"
    answers: list[AnswerMatch] = field(default_factory=list)
    overall_explanation: str = ""
    confidence: str = "low"

    @property
    def answer_count(self) -> int:
        return len(self.answers)

    @property
    def matched_count(self) -> int:
        return sum(1 for a in self.answers if a.highlight_rect is not None)


# "A. ", "(b) ", "3) " ... but not the "3." of "3.14".
_PREFIX = re.compile(r"^\s*[(\[]?([A-Za-z]|\d{1,2})\s*[.):\]](?!\d)\s*")
_PREFIX_TIGHT = re.compile(r"^\s*[(\[]?([A-Za-z])\s*[.):\]]\s*")   # OCR's "C.10"


def _split_prefix(text: str) -> tuple[str, str]:
    """Split "B. Paris" into ("b", "Paris"). The letter is "" if there is none."""
    text = unicodedata.normalize("NFKC", text)
    m = _PREFIX_TIGHT.match(text) or _PREFIX.match(text)
    return (m.group(1).lower(), text[m.end():]) if m else ("", text)


def _compact(text: str) -> str:
    """Lowercase without spaces (OCR often loses them). Symbols are kept, since
    they can be the only difference between answers: C++ / C#, 5 / -5."""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text).lower())


def _similarity(target: str, seen: str) -> float:
    """How well on-screen text matches the answer, 0 to 1. Both compacted."""
    if not target or not seen:
        return 0.0
    if target == seen:
        return 1.0
    matcher = SequenceMatcher(None, target, seen, autojunk=False)
    score = matcher.ratio()
    # First line of an answer that wraps onto several lines.
    if 10 <= len(seen) < len(target):
        shared = sum(b.size for b in matcher.get_matching_blocks())
        score = max(score, 0.9 * shared / len(seen) if shared / len(seen) >= 0.85 else 0)
    return score


def _candidates(boxes: list[OcrBox]):
    """Yield (letter, text, rect) for each box, and for each answer that OCR
    split into several boxes on one row ("B." + "The Pacific" + "Ocean")."""
    for box in boxes:
        letter, rest = _split_prefix(box.text)
        yield letter, rest, (box.x, box.y, box.width, box.height)
        if not letter:
            continue
        # The "prefix" may be part of the answer, as in "C:\\Windows".
        yield "", box.text, (box.x, box.y, box.width, box.height)
        row = sorted((b for b in boxes if b is not box and b.x > box.x and _rows_overlap(b, box)),
                     key=lambda b: b.x)
        x, y, right, bottom = box.x, box.y, box.right, box.bottom
        for b in row:
            if _split_prefix(b.text)[0]:
                break   # the next choice in a side-by-side layout
            rest += " " + b.text
            y, right, bottom = min(y, b.y), max(right, b.right), max(bottom, b.bottom)
            yield letter, rest, (x, y, right - x, bottom - y)


def locate_answer(answer_text: str, letter: Optional[str], ocr_boxes: list[OcrBox]) -> tuple[Optional[tuple[int, int, int, int]], str]:
    """Find where the correct answer is on screen.

    Returns (bbox, quality). bbox is (x, y, w, h) in image coords or None. No
    highlight is better than one on the wrong text, so weak matches are dropped.
    """
    text_letter, rest = _split_prefix(answer_text)
    letter = re.sub(r"\W", "", str(letter or "")).lower() or text_letter
    if text_letter and text_letter != letter:
        rest = answer_text   # that wasn't a choice letter, it's part of the answer
    target = _compact(rest) or _compact(answer_text)
    if not target:
        return None, "none"

    best, best_score, best_sim = None, 0.0, 0.0
    same_letter = []
    for seen_letter, seen, rect in _candidates(ocr_boxes):
        sim = _similarity(target, _compact(seen))
        letter_ok = bool(letter) and seen_letter == letter
        if letter_ok:
            same_letter.append(rect)
            needed = 0.4
        else:
            # "10" and "100" are 80% alike: short text has to match exactly.
            needed = 1.0 if len(target) <= 4 else 0.7
        score = sim + (0.2 if letter_ok else 0.0)
        # On ties take the later box: choices come after the question.
        if sim >= needed and score >= best_score:
            best, best_score, best_sim = rect, score, sim
    if best is not None:
        return best, "exact" if best_sim >= 0.9 else "partial"

    # Text unreadable, but only one line on screen has the right letter.
    if len({rect[:2] for rect in same_letter}) == 1:
        return same_letter[-1], "partial"
    return None, "none"


def _rows_overlap(a: OcrBox, b: OcrBox) -> bool:
    """Two boxes are on the same row if their vertical spans overlap by 50%+."""
    overlap_top = max(a.y, b.y)
    overlap_bottom = min(a.bottom, b.bottom)
    overlap = max(0, overlap_bottom - overlap_top)
    smaller_height = min(a.height, b.height)
    return smaller_height > 0 and overlap / smaller_height >= 0.5


class QuizWorker(QObject):
    """Calls the LLM with the screenshot, parses the JSON response."""

    finished = Signal(object)   # emits QuizResult
    failed = Signal(str)

    def __init__(self, provider: Provider, image: Image.Image, ocr_boxes: Optional[list[OcrBox]] = None):
        super().__init__()
        self.provider = provider
        self.image = image
        # If caller already has OCR boxes, use them. Otherwise we'll compute
        # them inside run() — on the worker thread, so the OCR engine ends up
        # bound to the worker thread rather than the main thread.
        self.ocr_boxes = ocr_boxes

    def run(self) -> None:
        import sys
        try:
            png = to_png_bytes(self.image)
            # Ask the model and read the screen at the same time; on a large
            # desktop OCR takes several seconds. OCR stays on this thread,
            # because onnxruntime sessions are bound to the thread that made them.
            with ThreadPoolExecutor(1) as pool:
                reply = pool.submit(
                    self.provider.complete_json,
                    image_png=png,
                    user_text="Analyze this question and return the JSON response.",
                    system_prompt=QUIZ_SYSTEM_PROMPT,
                    # 4000 tokens comfortably covers long technical questions (CCNA,
                    # legal/medical scenarios, code review questions) with multiple
                    # multi-line answer choices plus rationales. 1000 was too tight
                    # and caused mid-string truncation that broke the JSON.
                    max_tokens=4000,
                )
                if self.ocr_boxes is None:
                    from .ocr import ocr_full_detail
                    self.ocr_boxes = ocr_full_detail(
                        self.image,
                        should_stop=lambda: reply.done() and reply.exception() is not None,
                    )
                self._save_diagnostics(png)
                text = reply.result()

            # Log the raw response to stderr for debugging.
            print(f"[ScreenSense quiz] raw response from "
                  f"{self.provider.display_name}:\n{text[:2000]}\n---",
                  file=sys.stderr, flush=True)

            data = self._parse_json(text)
            if data is None:
                # Try to detect the most common failure mode: response was
                # truncated mid-output by hitting max_tokens. Symptoms:
                # opens a JSON object/string but never closes it.
                stripped = text.strip()
                looks_truncated = (
                    stripped.startswith("{")
                    and not stripped.rstrip().endswith("}")
                )

                # Build a preview that shows both beginning and end of the
                # response. Thinking models often emit reasoning at the start
                # and (sometimes) JSON at the end — a beginning-only preview
                # would hide whether the model ever got around to the JSON.
                if len(stripped) > 800:
                    preview = (
                        stripped[:400]
                        + "\n\n  […" + str(len(stripped) - 800) + " chars omitted…]\n\n"
                        + stripped[-400:]
                    )
                else:
                    preview = stripped

                # Also detect "all reasoning, no JSON at all" — when the
                # response has reasoning markers but never produces a JSON
                # object. Worth a distinct message since the fix is different
                # (disable thinking mode, not "try a smaller capture").
                looks_like_pure_reasoning = (
                    "{" not in stripped
                    and any(marker in stripped.lower() for marker in [
                        "the user", "the question", "let me", "analyze",
                        "first,", "step 1", "**1.", "the image",
                    ])
                )

                if looks_truncated:
                    self.failed.emit(
                        "The model's response was cut off before it finished.\n\n"
                        "This usually means the question is unusually long or "
                        "has many answer choices. Things to try:\n"
                        "  • Use region quiz on just the answer choices\n"
                        "  • Switch to a different model from the tray menu\n\n"
                        f"Response so far:\n{preview}"
                    )
                elif looks_like_pure_reasoning:
                    self.failed.emit(
                        "The model wrote reasoning but never produced the JSON "
                        "output.\n\n"
                        "This is common with thinking-mode models that "
                        "explain their answer in prose instead of structured "
                        "output. Try:\n"
                        "  • A non-thinking model (Llama 3.2 Vision, Gemma 3, "
                        "cloud Claude/GPT)\n"
                        "  • Disable thinking mode in Open WebUI's model "
                        "settings if available\n\n"
                        f"Response:\n{preview}"
                    )
                else:
                    self.failed.emit(
                        "Couldn't parse the model's response as JSON.\n\n"
                        "The model returned:\n"
                        f"{preview}\n\n"
                        "Try a different model from the tray menu's AI Provider submenu."
                    )
                return

            answers_raw = data.get("answers") or []
            answers: list[AnswerMatch] = []
            for raw in answers_raw:
                if not isinstance(raw, dict):
                    continue
                ans_text = str(raw.get("text") or "")
                if not ans_text:
                    continue
                answers.append(AnswerMatch(
                    letter=raw.get("letter"),
                    text=ans_text,
                    rationale=str(raw.get("rationale") or ""),
                ))

            result = QuizResult(
                found_question=bool(data.get("found_question", False)),
                question=str(data.get("question") or ""),
                question_type=str(data.get("question_type") or "single"),
                answers=answers,
                overall_explanation=str(data.get("overall_explanation") or ""),
                confidence=str(data.get("confidence") or "low"),
            )

            # Locate each answer independently
            if result.found_question:
                for ans in result.answers:
                    rect, quality = locate_answer(ans.text, ans.letter, self.ocr_boxes)
                    ans.highlight_rect = rect
                    ans.match_quality = quality

            self.finished.emit(result)
        except Exception as e:
            from .providers import humanize_provider_error
            msg = humanize_provider_error(
                e, self.provider.display_name, self.provider.model,
            )
            # Log the exception too, so the diagnostic log shows what went
            # wrong (not just the user-facing panel). Include both the
            # humanized message and the raw exception for full visibility.
            print(f"[ScreenSense quiz] FAILED: {type(e).__name__}: {e}\n"
                  f"Humanized message: {msg}",
                  file=sys.stderr, flush=True)
            self.failed.emit(msg)

    def _save_diagnostics(self, png: bytes) -> None:
        """Save the image we sent, overwriting the last one. This is the only
        way to confirm what the model received when something looks wrong."""
        import sys
        from pathlib import Path
        try:
            if getattr(sys, "frozen", False):
                diag_dir = Path(sys.executable).parent / "diagnostics"
            else:
                diag_dir = Path.cwd() / "diagnostics"
            diag_dir.mkdir(exist_ok=True)
            diag_path = diag_dir / "last_quiz_capture.png"
            diag_path.write_bytes(png)
            print(f"[ScreenSense quiz] saved capture to {diag_path} "
                  f"(image size {self.image.size}, "
                  f"OCR found {len(self.ocr_boxes)} text boxes)",
                  file=sys.stderr, flush=True)
            if self.ocr_boxes:
                sample = " | ".join(b.text for b in self.ocr_boxes[:10])
                print(f"[ScreenSense quiz] OCR sample: {sample[:300]}",
                      file=sys.stderr, flush=True)
        except Exception as e:
            print(f"[ScreenSense quiz] couldn't save diagnostic: {e}",
                  file=sys.stderr, flush=True)

    @staticmethod
    def _parse_json(text: str) -> Optional[dict]:
        """Extract JSON from the model's response, tolerating common quirks.

        Handles:
          - Plain JSON
          - Markdown-fenced JSON (```json ... ``` or ``` ... ```)
          - JSON preceded by chatty preamble ("Here is the JSON:\n{...}")
          - JSON followed by trailing prose
          - Whole response wrapped in a single ```...``` block
        """
        if not text:
            return None
        text = text.strip()

        # Try direct parse first — fastest path when the model behaved.
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

        # Strip leading/trailing markdown fences if present.
        candidate = re.sub(r"^```(?:json|JSON)?\s*\n?", "", text)
        candidate = re.sub(r"\n?\s*```\s*$", "", candidate).strip()
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

        # Look for the FIRST opening brace and try to parse from there. Use a
        # balanced-brace scanner because lazy regex `\{.*?\}` cuts off at the
        # wrong place, and greedy `\{.*\}` grabs trailing junk after the JSON.
        start = text.find("{")
        while start != -1:
            obj = QuizWorker._extract_balanced_object(text, start)
            if obj is not None:
                try:
                    return json.loads(obj)
                except json.JSONDecodeError:
                    pass
            start = text.find("{", start + 1)

        return None

    @staticmethod
    def _extract_balanced_object(text: str, start: int) -> Optional[str]:
        """Given the index of an opening brace, return the matching balanced
        substring. Handles strings (and escapes) so braces inside JSON strings
        don't fool the counter.
        """
        if start >= len(text) or text[start] != "{":
            return None
        depth = 0
        in_string = False
        escape = False
        for i in range(start, len(text)):
            ch = text[i]
            if in_string:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return text[start:i + 1]
        return None


def run_quiz_analysis(
    provider: Provider,
    image: Image.Image,
    ocr_boxes: Optional[list[OcrBox]] = None,
) -> tuple[QuizWorker, QThread]:
    """Kick off quiz analysis. If ocr_boxes is None, OCR runs inside the worker thread.

    Passing None is the *safer* default: the OCR engine binds to the worker
    thread that created it, so there's no risk of cross-thread access crashes.
    """
    thread = QThread()
    worker = QuizWorker(provider, image, ocr_boxes)
    worker.moveToThread(thread)
    thread.started.connect(worker.run)
    return worker, thread
