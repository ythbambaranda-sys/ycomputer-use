"""Screen capture, coordinate mapping and image annotation.

Coordinates exchanged with the model are "view" coordinates: pixels of the
(downscaled) screenshot image of the current monitor. `View` converts between
view and physical screen coordinates.
"""

from __future__ import annotations

import ctypes
import io
import os
from collections.abc import Sequence
from dataclasses import dataclass

import mss
from PIL import Image, ImageDraw, ImageFont

from . import win32


@dataclass(frozen=True)
class Monitor:
    index: int
    left: int
    top: int
    width: int
    height: int
    primary: bool

    def contains(self, sx: int, sy: int) -> bool:
        return self.left <= sx < self.left + self.width and self.top <= sy < self.top + self.height


def monitors() -> list[Monitor]:
    with mss.MSS() as s:
        mons = s.monitors[1:]
    out = [
        Monitor(i + 1, m["left"], m["top"], m["width"], m["height"], m["left"] == 0 and m["top"] == 0)
        for i, m in enumerate(mons)
    ]
    if out and not any(m.primary for m in out):
        out[0] = Monitor(out[0].index, out[0].left, out[0].top, out[0].width, out[0].height, True)
    return out


def primary_monitor() -> Monitor:
    mons = monitors()
    return next(m for m in mons if m.primary)


@dataclass(frozen=True)
class View:
    monitor: Monitor
    scale: float

    @property
    def img_w(self) -> int:
        return max(1, int(round(self.monitor.width * self.scale)))

    @property
    def img_h(self) -> int:
        return max(1, int(round(self.monitor.height * self.scale)))

    def to_screen(self, x: float, y: float) -> tuple[int, int]:
        return (
            self.monitor.left + int(round(x / self.scale)),
            self.monitor.top + int(round(y / self.scale)),
        )

    def to_view(self, sx: float, sy: float) -> tuple[int, int]:
        return (
            int(round((sx - self.monitor.left) * self.scale)),
            int(round((sy - self.monitor.top) * self.scale)),
        )

    def rect_to_view(self, rect: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
        l, t = self.to_view(rect[0], rect[1])
        r, b = self.to_view(rect[2], rect[3])
        return l, t, r, b

    def describe(self) -> str:
        m = self.monitor
        return (
            f"view = monitor {m.index} ({m.width}x{m.height} at {m.left},{m.top}) scaled to {self.img_w}x{self.img_h} "
            f"(x{self.scale:.3f})"
        )


def make_view(mon: Monitor, max_w: int, max_h: int) -> View:
    scale = min(1.0, max_w / mon.width, max_h / mon.height)
    return View(mon, scale)


# --------------------------------------------------------------------------- grabbing


def grab(mon: Monitor) -> Image.Image:
    with mss.MSS() as s:
        shot = s.grab({"left": mon.left, "top": mon.top, "width": mon.width, "height": mon.height})
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def grab_rect(left: int, top: int, width: int, height: int) -> Image.Image:
    with mss.MSS() as s:
        shot = s.grab({"left": left, "top": top, "width": width, "height": height})
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def print_window(hwnd: int) -> tuple[Image.Image, tuple[int, int, int, int]] | None:
    """Render one window off-screen (works for windows on a hidden virtual desktop).

    Returns the image cropped to the visible frame and that frame's screen rect.
    """
    l, t, r, b = win32.raw_window_rect(hwnd)
    w, hgt = r - l, b - t
    if w <= 0 or hgt <= 0 or w > 16384 or hgt > 16384:
        return None
    screen_dc = win32.GetDC(None)
    mem_dc = win32.CreateCompatibleDC(screen_dc)
    bmp = win32.CreateCompatibleBitmap(screen_dc, w, hgt)
    old = win32.SelectObject(mem_dc, bmp)
    try:
        if not win32.PrintWindow(hwnd, mem_dc, win32.PW_RENDERFULLCONTENT):
            return None
        bmi = win32.BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(win32.BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -hgt
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = win32.BI_RGB
        buf = ctypes.create_string_buffer(w * hgt * 4)
        if not win32.GetDIBits(mem_dc, bmp, 0, hgt, buf, ctypes.byref(bmi), win32.DIB_RGB_COLORS):
            return None
        img = Image.frombuffer("RGB", (w, hgt), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        win32.SelectObject(mem_dc, old)
        win32.DeleteObject(bmp)
        win32.DeleteDC(mem_dc)
        win32.ReleaseDC(None, screen_dc)
    fl, ft, fr, fb = win32.window_rect(hwnd)
    crop = (max(0, fl - l), max(0, ft - t), min(w, fr - l), min(hgt, fb - t))
    if crop[2] - crop[0] > 0 and crop[3] - crop[1] > 0:
        img = img.crop(crop)
        return img, (l + crop[0], t + crop[1], l + crop[2], t + crop[3])
    return img, (l, t, r, b)


def is_blank(img: Image.Image) -> bool:
    """One flat colour: what PrintWindow gives for a window that can't draw itself into an image."""
    ext = img.getextrema()
    return all(hi - lo < 6 for lo, hi in (ext if isinstance(ext[0], tuple) else (ext,)))


def composite(mon: Monitor, hwnds_top_first: list[int]) -> Image.Image:
    """Rebuild what the agent desktop looks like from its windows (used when it is not on screen)."""
    canvas = Image.new("RGB", (mon.width, mon.height), (24, 28, 36))
    for hwnd in reversed(hwnds_top_first):
        if win32.IsIconic(hwnd):
            continue
        got = print_window(hwnd)
        if not got:
            continue
        img, (l, t, _r, _b) = got
        canvas.paste(img, (l - mon.left, t - mon.top))
    return canvas


def placeholder(mon: Monitor, text: str) -> Image.Image:
    img = Image.new("RGB", (mon.width, mon.height), (24, 28, 36))
    d = ImageDraw.Draw(img)
    f = font(max(18, mon.width // 50))
    tw = d.textlength(text, font=f)
    d.text(((mon.width - tw) / 2, mon.height / 2 - 20), text, fill=(200, 205, 215), font=f)
    return img


# --------------------------------------------------------------------------- encoding


def scale_to_view(img: Image.Image, view: View) -> Image.Image:
    if view.scale >= 0.999:
        return img
    return img.resize((view.img_w, view.img_h), Image.LANCZOS)


def encode(img: Image.Image, fmt: str = "png", quality: int = 80) -> tuple[bytes, str]:
    buf = io.BytesIO()
    if fmt == "jpeg":
        img.convert("RGB").save(buf, "JPEG", quality=quality, optimize=False)
        return buf.getvalue(), "image/jpeg"
    img.save(buf, "PNG", compress_level=3)
    return buf.getvalue(), "image/png"


# --------------------------------------------------------------------------- drawing

_FONT_CACHE: dict[int, ImageFont.ImageFont] = {}


def font(size: int) -> ImageFont.ImageFont:
    f = _FONT_CACHE.get(size)
    if f is None:
        windir = os.environ.get("WINDIR", r"C:\Windows")
        for name in ("segoeuib.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
            try:
                f = ImageFont.truetype(os.path.join(windir, "Fonts", name), size)
                break
            except OSError:
                continue
        if f is None:
            f = ImageFont.load_default()
        _FONT_CACHE[size] = f
    return f


def draw_cursor(img: Image.Image, x: int, y: int) -> None:
    if not (0 <= x < img.width and 0 <= y < img.height):
        return
    d = ImageDraw.Draw(img)
    pts = [(x, y), (x, y + 17), (x + 4, y + 13), (x + 7, y + 20), (x + 10, y + 19), (x + 7, y + 12), (x + 12, y + 12)]
    d.polygon(pts, fill=(255, 255, 255), outline=(0, 0, 0))


Box = tuple[int, int, int, int]  # (left, top, right, bottom)
_MARK_COLORS = [(230, 57, 70), (29, 120, 255), (0, 166, 90), (255, 140, 0), (142, 68, 173), (0, 150, 170)]


def draw_marks(img: Image.Image, marks: list[tuple[int, Box]], avoid: Sequence[Box] = (),
               bounds: Sequence[Box | None] | None = None) -> None:
    """Draw a box and a number badge for each mark: (element id, (l, t, r, b) in image coordinates).

    Each badge goes where it hides nothing (see badge_spots): `avoid` holds the text labels to keep clear, and
    `bounds` each mark's window, which its badge stays inside. All boxes are drawn first, so no outline crosses a
    number.
    """
    d = ImageDraw.Draw(img)
    f = font(11)
    widths = [int(d.textlength(str(eid), font=f)) + 5 for eid, _ in marks]
    spots = badge_spots([box for _, box in marks], widths, img.size, avoid, bounds)
    for eid, (l, t, r, b) in marks:
        d.rectangle([l, t, max(l + 1, r - 1), max(t + 1, b - 1)], outline=_MARK_COLORS[eid % len(_MARK_COLORS)],
                    width=1)
    for (eid, _), w, (x, y) in zip(marks, widths, spots, strict=True):
        d.rectangle([x, y, x + w - 1, y + BADGE_H - 1], fill=_MARK_COLORS[eid % len(_MARK_COLORS)])
        d.text((x + 2, y - 1), str(eid), fill=(255, 255, 255), font=f)


BADGE_H = 13  # height of a mark's number badge, in pixels
# Where a badge can go, best first when two spots hide equally little. A spot inside the box covers some of the
# element's own content, so it costs a share of that area: a row's right end is usually blank, its left end holds its
# label.
_KINDS = ("above", "left", "right", "inside right", "below", "inside left")
_OWN_SHARE = {"inside right": 0.4, "inside left": 0.6}


def badge_spots(boxes: Sequence[Box], widths: Sequence[int], size: tuple[int, int], avoid: Sequence[Box] = (),
                bounds: Sequence[Box | None] | None = None) -> list[tuple[int, int]]:
    """Top-left corner of each box's number badge (widths[i] x BADGE_H pixels), placed so badges hide nothing.

    In a tight list the usual spot, just above a row, is the row before it, right where its label starts. So each badge
    goes where it hides least: above the box's top-left corner (the usual place), left or right of the box, inside its
    top-right corner, below it, or inside its top-left corner. Covering another badge is never done while any other
    spot is left. Covering another marked box counts (except the boxes holding this one: a row's badge may sit inside
    its list, never on the next row), and so does covering a text label in `avoid`. Covering the element's own content
    costs a share. A pixel or two along an edge doesn't count. Badges stay inside the picture, and inside their mark's
    window (bounds[i]) where they fit. Boxes that line up as the rows of a list or a strip of buttons all take the same
    spot, the one whose worst case is best, so their numbers form a tidy column or row. Boxes with the fewest free
    spots are placed first, so a small icon in a corner keeps its only free spot; badges that still cover each other
    are then placed again.
    """
    W, H, h = size[0], size[1], BADGE_H
    n, base = len(boxes), len(boxes) + len(avoid)
    picture = (0, 0, W, H)
    frames = [(max(0, f[0]), max(0, f[1]), min(W, f[2]), min(H, f[3])) if f else picture
              for f in (bounds[i] if bounds else None for i in range(n))]
    grid = _Grid(W, H)
    for i, box in enumerate(boxes):
        grid.add(i, _inset(box, 2))
    for j, rect in enumerate(avoid):
        grid.add(n + j, _inset(rect, 1))

    def cost(i: int, kind: str, frame: Box, badges: bool = True) -> float | None:
        """What box i's badge would hide at that kind of spot; None when the spot leaves the frame."""
        w = widths[i]
        x, y = _spot_at(kind, boxes[i], w)
        if x < frame[0] or y < frame[1] or x + w > frame[2] or y + h > frame[3]:
            return None
        spot = (x, y, x + w, y + h)
        hidden = _OWN_SHARE.get(kind, 0) * _overlap(spot, boxes[i])
        for k, rect in grid.near(spot):
            if k >= base:  # another badge's number
                hidden += 1000 * _overlap(spot, rect) if badges else 0
            elif k >= n or not (k == i or _holds(boxes[k], boxes[i])):
                hidden += _overlap(spot, rect)
        return hidden

    def choose(members: list[int], frame_of) -> str | None:
        """The kind of spot whose worst case over the members hides least (ties: least in all, then _KINDS order)."""
        best, score = None, None
        for kind in _KINDS:
            costs = [cost(i, kind, frame_of(i)) for i in members]
            if None in costs:
                continue
            key = (max(costs), sum(costs))
            if score is None or key < score:
                best, score = kind, key
        return best

    def free_spots(run: list[int]) -> int:
        """How many kinds of spot would hide nothing at all for every box in the run, other badges aside."""
        return sum(all(cost(i, kind, frames[i], badges=False) == 0 for i in run)
                   for kind in _KINDS if kind not in _OWN_SHARE)

    spots: list[tuple[int, int]] = [(0, 0)] * n

    def place(run: list[int]) -> None:
        for i in run:
            grid.remove(base + i)
        shared = choose(run, lambda k: frames[k]) if len(run) > 1 else None
        for i in run:
            kind = shared or choose([i], lambda k: frames[k]) or choose([i], lambda k: picture)
            if kind:
                x, y = _spot_at(kind, boxes[i], widths[i])
            else:  # the picture is smaller than every spot: keep the badge as far in as it goes
                x, y = min(max(boxes[i][0], 0), max(0, W - widths[i])), min(max(boxes[i][1], 0), max(0, H - h))
            spots[i] = (x, y)
            grid.add(base + i, _inset((x, y, x + widths[i], y + h), 1))

    def covers_badge(i: int) -> bool:
        x, y = spots[i]
        spot = (x, y, x + widths[i], y + h)
        return any(k >= base and k != base + i and _overlap(spot, rect) for k, rect in grid.near(spot))

    runs = sorted(_runs(boxes), key=free_spots)  # ties keep the reading order
    for run in runs:
        place(run)
    for _ in range(2):
        clashing = [run for run in runs if any(covers_badge(i) for i in run)]
        if not clashing:
            break
        for run in clashing:
            place(run)
    return spots


def _spot_at(kind: str, box: Box, w: int) -> tuple[int, int]:
    l, t, r, b = box
    return {"above": (l, t - BADGE_H), "left": (l - w - 1, t), "right": (r + 1, t), "inside right": (r - w, t),
            "below": (l, b), "inside left": (l, t)}[kind]


def _runs(boxes: Sequence[Box]) -> list[list[int]]:
    """Box indexes grouped into runs: consecutive boxes that line up as the rows of a list (same left and right, each
    just below the one before) or as a strip (same top and bottom, each just right of the one before)."""
    runs: list[list[int]] = []
    way = ""
    for i, b in enumerate(boxes):
        if runs:
            a = boxes[runs[-1][-1]]
            if abs(a[0] - b[0]) <= 2 and abs(a[2] - b[2]) <= 2 and abs(b[1] - a[3]) <= 2:
                now = "column"
            elif abs(a[1] - b[1]) <= 2 and abs(a[3] - b[3]) <= 2 and abs(b[0] - a[2]) <= 2:
                now = "strip"
            else:
                now = ""
            if now and (len(runs[-1]) == 1 or now == way):
                runs[-1].append(i)
                way = now
                continue
        runs.append([i])
        way = ""
    return runs


def _overlap(a: Box, b: Box) -> int:
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def _holds(outer: Box, inner: Box) -> bool:
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def _inset(rect: Box, d: int) -> Box:
    """rect shrunk by d on each side where it is big enough: touching or grazing an edge hides nothing."""
    l, t, r, b = rect
    dx, dy = d * (r - l > 2 * d + 1), d * (b - t > 2 * d + 1)
    return l + dx, t + dy, r - dx, b - dy


class _Grid:
    """Rectangles in 64 px buckets, so each badge spot is checked only against what is near it."""

    CELL = 64

    def __init__(self, w: int, h: int) -> None:
        self.cells: dict[tuple[int, int], list[int]] = {}
        self.rects: dict[int, Box] = {}
        self.last = (max(0, (w - 1) // self.CELL), max(0, (h - 1) // self.CELL))

    def _span(self, rect: Box) -> tuple[range, range]:
        c, (lx, ly) = self.CELL, self.last
        return (range(max(0, rect[0] // c), min(lx, (rect[2] - 1) // c) + 1),
                range(max(0, rect[1] // c), min(ly, (rect[3] - 1) // c) + 1))

    def add(self, key: int, rect: Box) -> None:
        if rect[2] <= rect[0] or rect[3] <= rect[1]:
            return
        self.rects[key] = rect
        xs, ys = self._span(rect)
        for gy in ys:
            for gx in xs:
                self.cells.setdefault((gx, gy), []).append(key)

    def remove(self, key: int) -> None:
        self.rects.pop(key, None)  # its cells keep the key; near() skips keys without a rectangle

    def near(self, rect: Box) -> list[tuple[int, Box]]:
        xs, ys = self._span(rect)
        keys = {k for gy in ys for gx in xs for k in self.cells.get((gx, gy), ())}
        return [(k, self.rects[k]) for k in keys if k in self.rects]


def draw_grid(img: Image.Image, step: int = 100) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    f = font(10)
    for x in range(step, img.width, step):
        d.line([(x, 0), (x, img.height)], fill=(255, 0, 80, 90), width=1)
        d.text((x + 2, 2), str(x), fill=(255, 0, 80, 230), font=f)
    for y in range(step, img.height, step):
        d.line([(0, y), (img.width, y)], fill=(255, 0, 80, 90), width=1)
        d.text((2, y + 1), str(y), fill=(255, 0, 80, 230), font=f)


def draw_click_marker(img: Image.Image, x: int, y: int, alpha: int = 220) -> None:
    d = ImageDraw.Draw(img, "RGBA")
    for rad, a in ((16, alpha // 3), (10, alpha // 2), (4, alpha)):
        d.ellipse([x - rad, y - rad, x + rad, y + rad], outline=(255, 70, 70, a), width=3)


def thumb_signature(img: Image.Image) -> bytes:
    """Tiny grayscale fingerprint used to detect whether the screen changed."""
    return img.convert("L").resize((64, 40), Image.BILINEAR).tobytes()


def signature_diff(a: bytes, b: bytes) -> float:
    if not a or not b or len(a) != len(b):
        return 1.0
    changed = sum(1 for x, y in zip(a, b) if abs(x - y) > 12)
    return changed / len(a)
