"""Text recognition with the OCR engine built into Windows (no downloads, no cloud)."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from PIL import Image

Box = tuple[float, float, float, float]  # x, y, width, height in image pixels


@dataclass
class Line:
    text: str
    box: Box
    words: list[tuple[str, Box]]


@dataclass
class Hit:
    """Where a piece of text was found: the words that match it, their box, and the line they are part of."""

    text: str
    box: Box
    exact: bool  # these words are the text asked for (ignoring case and punctuation at their ends)
    line: str

_lock = threading.Lock()
_engine = None
_error: str | None = None


def _get_engine():
    global _engine, _error
    with _lock:
        if _engine is None and _error is None:
            try:
                from winrt.windows.media.ocr import OcrEngine

                _engine = OcrEngine.try_create_from_user_profile_languages()
                if _engine is None:
                    _error = "No OCR language pack is installed (Settings > Time & language > Language)."
            except Exception as e:  # noqa: BLE001
                _error = f"Windows OCR unavailable: {e}"
    return _engine


def available() -> bool:
    return _get_engine() is not None


def recognize(img: Image.Image) -> list[tuple[str, Box]]:
    """Return (line text, (x, y, w, h) in image pixels) for each recognised line."""
    return [(ln.text, ln.box) for ln in recognize_words(img)]


def recognize_words(img: Image.Image) -> list[Line]:
    """Each recognised line with its box and the box of every word in it (image pixels)."""
    engine = _get_engine()
    if engine is None:
        raise RuntimeError(_error or "OCR unavailable")
    from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.storage.streams import DataWriter

    factor = 1.0
    if img.width < 900:  # small crops read better when enlarged
        factor = 2.0
        img = img.resize((int(img.width * 2), int(img.height * 2)), Image.LANCZOS)
    rgba = img.convert("RGBA")
    data = rgba.tobytes("raw", "BGRA")
    writer = DataWriter()
    writer.write_bytes(data)
    bmp = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, rgba.width, rgba.height, BitmapAlphaMode.PREMULTIPLIED
    )
    result = engine.recognize_async(bmp).get()
    lines = []
    for line in result.lines:
        words = [(w.text, (w.bounding_rect.x / factor, w.bounding_rect.y / factor,
                           w.bounding_rect.width / factor, w.bounding_rect.height / factor)) for w in line.words]
        if words:
            lines.append(Line(line.text, union([b for _, b in words]), words))
    return lines


def union(boxes: list[Box]) -> Box:
    x, y = min(b[0] for b in boxes), min(b[1] for b in boxes)
    return x, y, max(b[0] + b[2] for b in boxes) - x, max(b[1] + b[3] for b in boxes) - y


_EDGES = "\"'\u201c\u201d\u2018\u2019()[]{}<>.,:;!?\u2026*\u2022\u00b7-\u2013\u2014|/\\"


def _norm(word: str) -> str:
    return word.casefold().strip(_EDGES)


_LOOK_ALIKE = str.maketrans({"0": "o", "1": "l", "i": "l", "|": "l", "5": "s"})  # what OCR mixes up most


def _loose(word: str) -> str:
    return _norm(word).translate(_LOOK_ALIKE)


def find_text(lines: list[Line], query: str) -> list[Hit]:
    """Where `query` is written. Runs of whole words that are exactly the query come first, then the same allowing for
    letters OCR mixes up ("0K" for "OK"); only when there are none, the shortest runs of words that contain it ("save"
    in "Save As", "count" in "Counter")."""
    want = [w for w in (_norm(x) for x in query.split()) if w]
    if not want:
        return []
    for norm in (_norm, _loose):
        goal = [norm(w) for w in want]
        exact = [_hit(ws, True, ln.text) for ln in lines
                 for ws in _runs(ln, norm, len(goal)) if [w[0] for w in ws] == goal]
        if exact:
            return exact
    partial: list[Hit] = []
    for ln in lines:
        words = [(_norm(t), t, b) for t, b in ln.words]
        # Chinese, Japanese and Korean are read one sign at a time, so for them also look without the spaces.
        glues = (" ", "") if any(ord(c) >= 0x2E80 for c in "".join(want)) else (" ",)
        for glue in glues:
            needle = glue.join(want)
            for i in range(len(words)):
                j = next((j for j in range(i + 1, len(words) + 1)
                          if needle in glue.join(w[0] for w in words[i:j])), None)
                if j is not None and needle not in glue.join(w[0] for w in words[i + 1:j]):
                    partial.append(_hit(words[i:j], False, ln.text))
            if partial and partial[-1].line == ln.text:
                break
    return partial


def _runs(ln: Line, norm, n: int) -> list[list[tuple[str, str, Box]]]:
    words = [(norm(t), t, b) for t, b in ln.words]
    return [words[i:i + n] for i in range(len(words) - n + 1)]


def _hit(words: list[tuple[str, str, Box]], exact: bool, line: str) -> Hit:
    return Hit(" ".join(w[1] for w in words), union([w[2] for w in words]), exact, line)
