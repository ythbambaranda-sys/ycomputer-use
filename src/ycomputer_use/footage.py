"""What happens in a stretch of screen footage: where the picture moves, its cuts and fades, and which pictures show it.

The watcher (watch.py) takes a "look" at the screen about 30 times a second. A look is a small summary: the screen is
split into cells, and for each cell it has the average colour and how much the cell changed since the look before.
Everything here works on looks and makes no Windows calls, so it can be tested with made-up footage.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageChops, ImageDraw

CELL = 8  # a cell is 8x8 pixels of the reduced picture (about 24x24 on a Full HD screen)
NOISE = 2  # a cell "changed" from here (0-255). A screen has no camera noise: whatever stands still changes by exactly 0
MIN_CELLS = 6  # fewer changed cells are a text cursor, a clock or a loading circle: nothing worth watching
MIN_AREA = 20  # cells of the smallest video

INFINITE = 10 ** 6

Box = tuple[int, int, int, int]  # left, top, right, bottom


# --------------------------------------------------------------------------- looks


def reduction(width: int) -> int:
    """How much a screen of this width is scaled down before it is split into cells."""
    return max(1, round(width / 560))


def look(small: Image.Image, before: Image.Image | None) -> tuple[np.ndarray, np.ndarray]:
    """(cells, change) of a reduced picture: average colour of each cell, and how much it changed (0-255)."""
    cells = np.asarray(small.reduce(CELL))[..., :3]
    if before is None:
        return cells, np.zeros(cells.shape[:2], np.uint8)
    return cells, np.asarray(ImageChops.difference(small, before).reduce(CELL))[..., :3].max(2)


# --------------------------------------------------------------------------- where


def main_block(mask: np.ndarray) -> tuple[Box, float] | None:
    """The main block of True cells and how full it is. Stray cells around it (a clock, a timeline) are left out."""
    left, top, right, bottom = 0, 0, mask.shape[1], mask.shape[0]
    for _ in range(3):
        rows = mask[top:bottom, left:right].sum(1)
        if not rows.any():
            return None
        keep = np.flatnonzero(rows >= 0.3 * rows.max())
        top, bottom = top + int(keep[0]), top + int(keep[-1]) + 1
        cols = mask[top:bottom, left:right].sum(0)
        keep = np.flatnonzero(cols >= 0.3 * cols.max())
        left, right = left + int(keep[0]), left + int(keep[-1]) + 1
    return (left, top, right, bottom), float(mask[top:bottom, left:right].mean())


def area(box: Box) -> int:
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


def join(a: Box, b: Box) -> Box:
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def inside(a: Box, b: Box, slack: int = 0) -> bool:
    return (a[0] >= b[0] - slack and a[1] >= b[1] - slack and a[2] <= b[2] + slack and a[3] <= b[3] + slack)


def overlap(a: Box, b: Box) -> float:
    """1 = the same box, 0 = apart."""
    common = area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))
    return common / max(1, area(a) + area(b) - common)


def covered(box: Box, by: Box) -> float:
    """How much of box lies in by, 0-1."""
    return area((max(box[0], by[0]), max(box[1], by[1]), min(box[2], by[2]), min(box[3], by[3]))) / max(1, area(box))


@dataclass
class Movement:
    """The part of a window that moves like a video or a game."""

    box: Box  # what moves at the moment; the picture may be larger than that (a sky, a wall behind somebody who talks)
    outline: list[Box]  # the block that changed, for each of the latest looks in which most of it did


def moving_area(t: np.ndarray, change: np.ndarray) -> Movement | None:
    """Where a video (or a game) is playing in these looks, or None if nothing looks like one.

    A video changes nearly all the time, or - a slide show - again and again all at once. The looks in which most of it
    changed show its outline best: at a cut, every cell of it changes at the same moment.
    """
    changed = change >= NOISE
    count = changed.sum((1, 2))
    if len(t) < 5 or (count >= MIN_CELLS).sum() < 3:
        return None
    outline = _blocks(t, changed, count)
    # What counts is where it moves now: before, the user may have scrolled the page or opened something.
    recent: list[Box] = []
    for seconds in (1.5, 4.0, INFINITE):
        recent = [b for _, b in _blocks(t, changed, np.where(t > t[-1] - seconds, count, 0))]
        if len(recent) >= 5:
            break
    if not recent:
        return None
    cover = np.zeros(changed.shape[1:], np.int16)
    for left, top, right, bottom in recent:
        cover[top:bottom, left:right] += 1
    box = main_block(cover >= max(1, 0.25 * len(recent)))[0]
    left, top, right, bottom = box
    moving = changed[:, top:bottom, left:right].sum((1, 2)) >= MIN_CELLS
    times = [when for when, b in outline if overlap(b, box) >= 0.7]
    separate = 1 + int((np.diff(times) > 0.25).sum()) if times else 0
    if moving.mean() < 0.5 and separate < 3 and not _kept_moving(t, moving):
        return None
    return Movement(box, recent)


def moving_areas(t: np.ndarray, change: np.ndarray) -> list[Movement]:
    """Everything in these looks that moves like a video: all of it taken together, and every part that moves on its own.

    The parts may belong together (two people talking in a room) or not (an editor's preview and its timeline). The frames
    around them tell.
    """
    parts = _parts(t, change)
    ways = [np.zeros(change.shape[1:], bool)]
    if len(parts) > 1:
        ways += [np.any([p for p in parts if p is not part], axis=0) for part in parts[:3]]
    out: list[Movement] = []
    for others in ways:
        one = moving_area(t, np.where(others, 0, change))
        if one and not any(overlap(one.box, o.box) > 0.8 for o in out):
            out.append(one)
    return out


def _parts(t: np.ndarray, change: np.ndarray, seconds: float = 4.0) -> list[np.ndarray]:
    """The larger parts that have changed lately and don't touch each other, the largest first."""
    changed = change >= NOISE
    moved = np.flatnonzero(changed.sum((1, 2)) >= MIN_CELLS)
    if not len(moved):
        return []
    left = changed[t > t[moved[-1]] - seconds].sum(0) >= 2
    h, w = left.shape
    out = []
    for start in np.argwhere(left):
        if not left[tuple(start)]:
            continue
        part, todo = np.zeros((h, w), bool), [tuple(start)]
        left[todo[0]] = False
        while todo:
            y, x = todo.pop()
            part[y, x] = True
            for n in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= n[0] < h and 0 <= n[1] < w and left[n]:
                    left[n] = False
                    todo.append(n)
        if part.sum() >= 2 * MIN_AREA:
            out.append(part)
    return sorted(out, key=lambda p: -int(p.sum()))


def _kept_moving(t: np.ndarray, moving: np.ndarray, seconds: float = 1.8) -> bool:
    """Did it move that long without a break, the last time it moved? How long it stood still before doesn't matter."""
    when = t[moving]
    if len(when) < 5:
        return False
    breaks = np.flatnonzero(np.diff(when) > 0.5)
    first = when[breaks[-1] + 1] if len(breaks) else when[0]
    return when[-1] - first >= seconds and moving[(t >= first) & (t <= when[-1])].mean() >= 0.5


def _blocks(t: np.ndarray, changed: np.ndarray, count: np.ndarray) -> list[tuple[float, Box]]:
    """(time, block that changed) of the looks in which most changed."""
    full = np.flatnonzero(count >= max(MIN_CELLS, 0.6 * count.max()))
    if len(full) > 16:
        full = full[np.linspace(0, len(full) - 1, 16).astype(int)]
    return [(float(t[i]), block) for i in full if (block := _solid_block(changed[i]))]


def _solid_block(mask: np.ndarray) -> Box | None:
    found = main_block(mask)
    return found[0] if found and found[1] >= 0.5 and area(found[0]) >= MIN_AREA and min(_size(found[0])) >= 4 else None


def _size(box: Box) -> tuple[int, int]:
    return box[2] - box[0], box[3] - box[1]


# --------------------------------------------------------------------------- the exact frame

SHAPES = (16 / 9, 9 / 16, 4 / 3, 1.0, 4 / 5, 21 / 9, 2.39)  # width / height of most videos
WINDOW_EDGE = 0.45  # what the edge of the window itself is worth as a border (a sharp border inside the window: up to 1)


@dataclass
class Frame:
    """The exact frame of a video, in pixels of the pictures it was found in."""

    box: Box
    score: float
    sure: bool


def find_frame(pictures: list[np.ndarray], core: Box, outline: list[Box], slack: int) -> Frame | None:
    """The frame of the video that moves in `core`, from grey pictures of its window. All boxes are in pixels.

    What moves is often only a part of the picture. But a video has four straight borders, with a plain background right
    outside, that stay where they are when the picture changes; and mostly it has one of a few shapes. `outline` is what
    changed whenever most of it did; `slack` is how far off the core can be (one and a half cells).
    """
    h, w = pictures[0].shape
    grey = [p.astype(np.int16) for p in pictures]
    turned = [g.T for g in grey]
    l0, t0, r0, b0 = (max(0, core[0]), max(0, core[1]), min(w, core[2]), min(h, core[3]))
    slack_x, slack_y = min(slack, (r0 - l0) // 4), min(slack, (b0 - t0) // 4)
    tops = _borders(grey, l0, r0, 0, t0 + slack_y, 1, [b[1] for b in outline], slack)
    bottoms = _borders(grey, l0, r0, b0 - slack_y, h, -1, [b[3] for b in outline], slack)
    lefts = _borders(turned, t0, b0, 0, l0 + slack_x, 1, [b[0] for b in outline], slack)
    rights = _borders(turned, t0, b0, r0 - slack_x, w, -1, [b[2] for b in outline], slack)

    # How good every border is over the length it would have, for all combinations at once: [left, top, right, bottom].
    top = _sides(grey, tops, 1, lefts, rights)[:, :, :, None]  # [left, top, right]
    bottom = _sides(grey, bottoms, -1, lefts, rights).transpose(0, 2, 1)[:, None, :, :]
    left = _sides(turned, lefts, 1, tops, bottoms).transpose(1, 0, 2)[:, :, None, :]  # [left, top, bottom]
    right = _sides(turned, rights, -1, tops, bottoms).transpose(0, 1, 2)[None, :, :, :]
    good = (top + bottom + left + right) / 4

    def ended(places: np.ndarray, side: int) -> np.ndarray:
        """How often what changed ended here, 0-1."""
        seen = np.array([b[side] for b in outline] or [-INFINITE])
        return (np.abs(places[:, None] - seen) <= 0.75 * slack).mean(1)

    by_left, by_top = ended(lefts, 0)[:, None, None, None], ended(tops, 1)[None, :, None, None]
    by_right, by_bottom = ended(rights, 2)[None, None, :, None], ended(bottoms, 3)[None, None, None, :]
    votes = (by_left + by_top + by_right + by_bottom) / 4
    # Either all of the picture moves, then the movement has ended at each border; or only a part does, then each has to show.
    moves = np.minimum(np.minimum(by_left, by_right), np.minimum(by_top, by_bottom))
    shows = np.minimum(np.minimum(left, right), np.minimum(top, bottom))
    wide = (rights[None, :] - lefts[:, None])[:, None, :, None].astype(float)
    high = (bottoms[None, :] - tops[:, None])[None, :, None, :].astype(float)
    off = np.min([np.abs(wide - high * s) / np.maximum(1.0, s) for s in SHAPES], axis=0)  # pixels from the next usual shape
    usual = np.clip(1.5 - off / np.maximum(2.0, 0.004 * high), 0, 1)
    closed = np.clip((shows - 0.3) / 0.4, 0, 1)  # four clear borders around what moves
    score = np.where((moves >= 0.4) | (shows >= 0.2), good + 0.3 * usual + 0.6 * votes + 0.3 * closed, 0)
    i, j, k, m = np.unravel_index(int(score.argmax()), score.shape)
    box = int(lefts[i]), int(tops[j]), int(rights[k]), int(bottoms[m])
    if not score[i, j, k, m] or good[i, j, k, m] < 0.2 or min(_size(box)) < 3 * slack:
        return None
    sure = bool(usual[i, j, k, m] > 0 and (moves[i, j, k, m] >= 0.6 or shows[i, j, k, m] >= 0.3))
    if not sure and score[i, j, k, m] < 0.75:
        return None
    return Frame(box, float(score[i, j, k, m]), sure)


def rank(frame: Frame | None) -> tuple[bool, float]:
    """For choosing between frames: a sure one counts more than any other."""
    return (frame.sure, frame.score) if frame else (False, 0.0)


def best_frame(moving: list[Box], frames: list[Frame | None]) -> int:
    """Which of the frames found around these moving boxes (one each, all in pixels) is the video's: its index, or -1.

    A sure frame beats any other. Of two sure frames that line up, one around the other (two clips stacked in a short), the
    one around more of what moves wins.
    """
    order = sorted(range(len(frames)), key=lambda i: rank(frames[i]), reverse=True)
    if not order or frames[order[0]] is None:
        return -1

    def holds(frame: Frame) -> int:
        return sum(covered(box, frame.box) >= 0.7 for box in moving)

    best = order[0]
    for i in order[1:]:
        one, other = frames[best], frames[i]
        if (other is not None and one.sure and other.sure and covered(one.box, other.box) >= 0.98 and _lined_up(one.box, other.box)
                and holds(other) > holds(one)):
            best = i
    return best


def _lined_up(a: Box, b: Box, slack: int = 3) -> bool:
    """Do they share their left and right border, or their top and bottom?"""
    return (abs(a[0] - b[0]) <= slack and abs(a[2] - b[2]) <= slack) or (abs(a[1] - b[1]) <= slack and abs(a[3] - b[3]) <= slack)


def frame_shows(picture: np.ndarray, box: Box) -> tuple[float, float]:
    """How well the borders of a frame can be seen in this grey picture, 0-1: (top and bottom, left and right)."""
    grey = picture.astype(np.int16)
    left, top, right, bottom = box

    def border(lines: np.ndarray, at: int, inwards: int, part: slice) -> float:
        if not 0 < at < len(lines):
            return 0.0  # the window ends here
        plain, beyond = _outside([lines], np.array([at]), inwards, part)
        return float(_quality(_steps([lines], np.array([at]), part).mean(2), plain.mean(2), beyond.std(3).max(1)).mean())

    return (max(border(grey, top, 1, slice(left, right)), border(grey, bottom, -1, slice(left, right))),
            max(border(grey.T, left, 1, slice(top, bottom)), border(grey.T, right, -1, slice(top, bottom))))


def _steps(lines: list[np.ndarray], at: np.ndarray, part: slice) -> np.ndarray:
    """0-1: how large the step in brightness is at these lines, as [picture, line, along it]."""
    last = len(lines[0]) - 1
    out = []
    for g in lines:
        g = g[:, part]
        out.append(np.minimum(np.abs(g[np.clip(at, 0, last)] + g[np.clip(at + 1, 0, last)]
                                     - g[np.clip(at - 1, 0, last)] - g[np.clip(at - 2, 0, last)]), 48))
    return np.stack(out).astype(np.float32) / 48


def _outside(lines: list[np.ndarray], at: np.ndarray, inwards: int, part: slice) -> tuple[np.ndarray, np.ndarray]:
    """What is 3 and 8 pixels outside of these borders: (no texture? [picture, border, along], brightness [picture,
    distance, border, along]). inwards: 1 = the video begins at this line, -1 = it ends there."""
    away = np.stack([at - 3, at - 8] if inwards == 1 else [at + 2, at + 7])
    beyond = np.stack([g[:, part][np.clip(away, 0, len(g) - 1)] for g in lines])
    plain = np.zeros(beyond.shape, np.float32)
    plain[..., 2:-2] = np.abs(beyond[..., 4:] - beyond[..., :-4]) <= 5
    plain[..., :2], plain[..., -2:] = plain[..., 2:3], plain[..., -3:-2]
    return plain.mean(1), beyond.astype(np.float32)


def _quality(step: np.ndarray, plain: np.ndarray, spread: np.ndarray) -> np.ndarray:
    """0-1: a sharp step all along, with no texture outside; best of all one colour (a wall in the video has shades)."""
    return step * np.clip((plain - 0.75) / 0.2, 0, 1) * (0.4 + 0.6 * np.clip((15 - spread) / 12, 0, 1))


def _borders(lines: list[np.ndarray], a: int, z: int, first: int, last: int, inwards: int, seen: list[int],
             slack: int) -> np.ndarray:
    """The lines between first and last that may be a border: the sharpest, the edge of the window, where changes ended."""
    at = np.arange(first, last + 1)
    part = slice(a, z, 3)
    step = np.concatenate([_steps(lines, at[k:k + 128], part).mean(2) for k in range(0, len(at), 128)], 1)  # [picture, line]
    sharp = np.pad(step.mean(0), 3)
    peak = np.flatnonzero((sharp[3:-3] >= 0.05) & (sharp[3:-3] >= np.lib.stride_tricks.sliding_window_view(sharp, 7).max(1)))
    quality = np.zeros(len(at))
    if len(peak):
        plain, beyond = _outside(lines, at[peak], inwards, part)
        quality[peak] = _quality(step[:, peak], plain.mean(2), beyond.std(3).max(1)).mean(0)
    out = [0 if inwards == 1 else len(lines[0])]
    quality[np.abs(at - out[0]) < 3] = 0
    for _ in range(7):
        best = int(quality.argmax())
        if quality[best] < 0.05:
            break
        out.append(int(at[best]))
        quality[max(0, best - 4):best + 5] = 0
    if seen:
        ended = min(max(first, int(np.median(seen))), last)
        if min(abs(ended - o) for o in out) > slack:
            out.append(ended)
    return np.array(out)


def _sides(lines: list[np.ndarray], at: np.ndarray, inwards: int, starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """[start, place, end] -> how good a border from start to end would be there."""
    step = _steps(lines, at, slice(None))
    plain, beyond = _outside(lines, at, inwards, slice(None))
    a, z = starts, np.maximum(ends, starts.min() + 1)

    def mean(x: np.ndarray) -> np.ndarray:
        total = np.concatenate([np.zeros((*x.shape[:-1], 1)), np.cumsum(x, -1, dtype=np.float64)], -1)
        return (total[..., None, z] - total[..., a, None]) / np.maximum(1, z[None, :] - a[:, None])

    spread = np.sqrt(np.maximum(0, mean(beyond ** 2) - mean(beyond) ** 2)).max(1)
    out = _quality(mean(step), mean(plain), spread).mean(0)  # [place, start, end]
    for k, place in enumerate(at):
        if place <= 0 or place >= len(lines[0]):  # the window ends here: is there a picture, or only plain background?
            line = np.stack([g[min(max(place, 0), len(g) - 1) + (2 if inwards == 1 else -2)] for g in lines])
            out[k] = WINDOW_EDGE if np.median(line[:, a.min():z.max()].std(1)) > 4 else WINDOW_EDGE / 3
    return out.transpose(1, 0, 2)


# --------------------------------------------------------------------------- edits


@dataclass
class Edit:
    """Something the editor did: kind = cut | transition (a quick one, like a whip pan) | fade | flash (an effect)."""

    start: float
    end: float
    kind: str
    through: str = ""  # a fade can go to, from or through black or white
    first: float = 0.0  # of a cut: the first look that showed something else (a white flash may come before the new shot)

    @property
    def at(self) -> float:
        return (self.start + (self.first or self.end)) / 2

    @property
    def name(self) -> str:
        return f"{self.kind} {self.through}".strip()


def _distance(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())


def find_edits(t: np.ndarray, change: np.ndarray, cells: np.ndarray) -> list[Edit]:
    """Cuts, quick transitions, fades and flashes in looks at one picture (already cropped to it), oldest first."""
    if len(t) < 4:
        return []
    fades = _find_fades(t, change, cells)
    fading = np.zeros(len(t), bool)
    for f in fades:
        fading |= (t > f.start - 0.02) & (t <= f.end + 0.02)
    jumps = _find_jumps(t, change, cells, fading)
    out: list[Edit] = []
    for e in sorted(fades + jumps, key=lambda e: e.start):
        before = out[-1] if out else None
        if before and before.through.startswith("to ") and e.kind != "flash" and e.start - before.end < 0.4 and (
                e.kind != "fade" or e.through == "from " + before.through[3:]):
            before.end, before.through = e.end, "through " + before.through[3:]  # out and in again: one and the same edit
        elif before and before.kind == "fade" and e.kind == "cut" and e.start - before.end < 0.1:
            before.end = e.end  # the last bit of the fade went too fast for a look
        else:
            out.append(e)
    return out


def _colour_change(cells: np.ndarray) -> np.ndarray:
    """How much the mix of colours changed from one look to the next, wherever in the picture they are.

    Camera moves and shaking carry the same colours along; a cut brings new ones.
    """
    mix = np.sort(cells.reshape(len(cells), -1, 3), axis=1).astype(np.int16)
    return np.r_[0.0, np.abs(np.diff(mix, axis=0)).mean((1, 2))]


def _find_jumps(t: np.ndarray, change: np.ndarray, cells: np.ndarray, fading: np.ndarray) -> list[Edit]:
    n = len(t)
    level = change.mean((1, 2))
    spread = (change >= 5).mean((1, 2))
    colour = _colour_change(cells)
    jump = np.zeros(n, bool)
    still = ~fading

    def usual(x: np.ndarray, i: int) -> float:
        """What is normal around look i, on the livelier side of it (an edit itself is too short to count)."""
        sides = (np.arange(max(1, i - 10), i), np.arange(i + 1, min(n, i + 11)))
        return max((float(np.median(x[side[still[side]]])) for side in sides if still[side].any()), default=0.0)

    for i in np.flatnonzero((spread >= 0.3) & (level >= 4) & still):
        if i == 0:
            continue
        near = [j for j in range(max(1, i - 5), min(n, i + 6)) if j != i and still[j]]
        runner_up = float(np.sort(level[near])[-2:][0]) if near else 0.0
        new_colours = colour[i] >= 4 + 4 * usual(colour, i) and level[i] >= 3 + 1.3 * usual(level, i)
        jump[i] = new_colours or level[i] >= 4 + 2.5 * runner_up
    # Looks that jump one after the other (or with a repeated video frame between them) belong to the same edit.
    runs: list[list[int]] = []
    for i in np.flatnonzero(jump):
        if runs and i - runs[-1][1] <= 2 and t[i] - t[runs[-1][1]] <= 0.1:
            runs[-1][1] = int(i)
        else:
            runs.append([int(i), int(i)])
    out: list[Edit] = []
    k = 0
    while k < len(runs):
        first, last = runs[k]
        before = cells[first - 1]
        most = max(_distance(before, cells[j]) for j in range(first, last + 1))
        back = None  # the look at which the old picture is there again: not a cut but a flash, a glitch, a shake
        for m in range(k, len(runs)):
            if t[runs[m][1]] - t[first] > 0.2:
                break
            after = cells[min(runs[m][1] + 1, n - 1)]
            if _distance(before, after) < 0.3 * most and news(before, after) < 0.4:
                back = m
        if back is not None:
            out.append(Edit(float(t[first - 1]), float(t[runs[back][1]]), "flash"))
            k = back + 1
            continue
        start, end = float(t[first - 1]), float(t[last])
        if end - start <= 0.7:  # anything longer is wild movement, not one edit
            out.append(Edit(start, end, "cut", first=float(t[first])) if last - first < 3 else Edit(start, end, "transition"))
        k += 1
    return out


def _plain(cells: np.ndarray, prefix: str) -> str:
    """'from black' / 'to white' if that is all there is in these cells.

    The outermost also show what is around the video, and the player's buttons may lie on top of it.
    """
    inner = (cells[1:-1, 1:-1] if min(cells.shape[:2]) > 4 else cells).reshape(-1, 3)
    if (inner.max(1) <= 24).mean() >= 0.8 and np.median(inner) <= 8:
        return prefix + "black"
    return prefix + "white" if (inner.min(1) >= 231).mean() >= 0.8 and np.median(inner) >= 247 else ""


def _find_fades(t: np.ndarray, change: np.ndarray, cells: np.ndarray) -> list[Edit]:
    """Cross-fades and fades to or from black: every picture on the way is a blend of the first and the last one."""
    level = change.mean((1, 2))
    every = max(1, round(0.06 / max(1e-3, float(np.median(np.diff(t))))))
    at = np.arange(0, len(t), every)
    h, w = cells.shape[1] // 2 * 2, cells.shape[2] // 2 * 2
    if min(h, w) >= 8:  # quarter the work; a blend shows just as well in larger cells
        few = cells[at][:, :h, :w].reshape(len(at), h // 2, 2, w // 2, 2, 3).mean((2, 4), dtype=np.float32)
    else:
        few = cells[at].astype(np.float32)
    when, few = t[at], few.reshape(len(at), -1)
    found: list[tuple[float, Edit]] = []
    for seconds in (0.5, 0.9, 1.5):
        for a in range(len(when)):
            b = int(np.searchsorted(when, when[a] + seconds))
            if b >= len(when):
                break
            way = few[b] - few[a]
            far = float(np.abs(way).mean())
            if far < 8 or b - a < 5:
                continue
            between = few[a + 1:b] - few[a]
            share = between @ way / float(way @ way)
            steps = np.diff(np.r_[0.0, share, 1.0])
            if ((share > 0.12) & (share < 0.88)).sum() < 3 or steps.min() < -0.06 or steps.max() > 0.45:
                continue
            off = np.linalg.norm(between - share[:, None] * way, axis=1) / float(np.linalg.norm(way))
            if off.max() > 0.3:
                continue
            on_way = np.flatnonzero((share > 0.04) & (share < 0.96))
            start, end = float(when[a + on_way[0]]), float(when[min(b, a + 2 + on_way[-1])])
            # A slow pan over soft colours also looks like a blend. But it moves on at the same pace, with the same colours.
            own = np.sort(level[(t > start) & (t <= end)])
            own = own[:-2] if len(own) > 6 else own  # a flash or a cut would count for two
            plain = _plain(cells[at[a]], "from "), _plain(cells[at[b]], "to ")
            near = np.zeros(len(t), bool)
            for side, held in zip(((t > start - 0.6) & (t <= start), (t > end) & (t <= end + 0.6)), plain):
                if held or side.any() and (level[side] >= 0.5).mean() >= 0.2:  # a paused picture tells nothing; black does
                    near |= side
            pace = float(own.mean()) / max(0.2, float(np.median(level[near])) if near.any() else 0.0)
            mix = np.abs(np.sort(few[a].reshape(-1, 3), 0) - np.sort(few[b].reshape(-1, 3), 0)).mean() / far
            if end - start >= 0.15 and (pace >= 2.5 or pace >= 1.4 and mix >= 0.5):
                found.append((far, Edit(start, end, "fade", plain[0] or plain[1])))
    out: list[Edit] = []
    for _, e in sorted(found, key=lambda f: -f[0]):
        if not any(e.start < o.end and e.end > o.start for o in out):
            out.append(e)
    return out


# --------------------------------------------------------------------------- shots


@dataclass
class Shot:
    start: float
    end: float
    speed: float  # average change per second
    cut: bool  # begins with an edit (as opposed to: it was already running)

    @property
    def movement(self) -> str:
        return "still" if self.speed < 3 else "calm" if self.speed < 100 else "lively" if self.speed < 300 else "fast"


def find_shots(start: float, end: float, edits: list[Edit], t: np.ndarray, change: np.ndarray) -> list[Shot]:
    """The stretches between the edits (a flash doesn't end a shot) from start to end."""
    level = change.mean((1, 2))
    plain = np.ones(len(t), bool)
    for e in edits:
        plain &= ~((t > e.start) & (t <= e.end))
    borders = [(start, start, False)] + [(e.start, e.end, True) for e in edits
                                         if e.kind != "flash" and start < e.at < end]
    out = []
    for k, (_, begin, cut) in enumerate(borders):
        stop = borders[k + 1][0] if k + 1 < len(borders) else end
        own = (t > begin) & (t <= stop) & plain
        pace = float(level[own].sum()) / max(0.03, stop - begin) if own.any() else 0.0
        out.append(Shot(begin, max(begin, stop), pace, cut))
    return out


# --------------------------------------------------------------------------- which pictures


@dataclass
class Pick:
    index: int  # which of the kept pictures
    note: str  # "" | "cut" (first picture after one) | "fade" | "transition" | "flash" (in the middle of one)


def news(a: np.ndarray, b: np.ndarray) -> float:
    """Share of the picture that shows something in b that a didn't have at that spot or right next to it.

    The "right next to it" keeps a shaky hand or a slow drift from counting as news.
    """
    wide = np.pad(a.astype(np.int16), ((1, 1), (1, 1), (0, 0)), mode="edge")
    h, w = a.shape[:2]
    around = np.stack([wide[y:y + h, x:x + w] for y in range(3) for x in range(3)])
    b = b.astype(np.int16)
    return float(((b > around.max(0) + 12) | (b < around.min(0) - 12)).any(2).mean())


def choose(shots: list[Shot], edits: list[Edit], kept: np.ndarray, t: np.ndarray, cells: np.ndarray, most: int,
           shown: np.ndarray | None = None) -> list[Pick]:
    """Pick the pictures that tell the story, oldest first.

    kept = times of the pictures that were kept; shown = the cells of the last one the AI has seen. Every shot gets a
    picture if there is room, then every transition, then the shots in which the most happens get more. What would look
    like a copy of the picture before it is left out, except that a long calm shot is shown again every few seconds.
    """
    def at(i: int) -> np.ndarray:
        return cells[min(len(t) - 1, int(np.searchsorted(t, kept[i] - 1e-6)))]

    own = []
    for k, s in enumerate(shots):
        own.append(np.flatnonzero((kept >= s.start - (0 if s.cut else 0.12)) & (kept < s.end + (0.02 if s is shots[-1] else 0))))
    usable = [k for k in range(len(shots)) if len(own[k])]
    if len(usable) > most:
        usable = [usable[i] for i in np.linspace(0, len(usable) - 1, most).round().astype(int)]
    between = []
    for e in edits:
        during = np.flatnonzero((kept > e.start) & (kept < e.end))
        if len(during) and e.kind != "cut":
            between.append((int(during[np.abs(kept[during] - e.at).argmin()]), e.kind))
    between = between[:max(0, most - len(usable))]

    steps: dict[int, np.ndarray] = {}  # per shot: how much new there was to see by each of its pictures
    for k in usable:
        mine = own[k]
        fresh = [0.0]
        for i, j in zip(mine[:-1], mine[1:]):
            fresh.append(min(0.5, 1.5 * news(at(i), at(j))) + 0.35 * float(kept[j] - kept[i]))
        steps[k] = np.cumsum(fresh)
    tiles = {k: 1 for k in usable}
    room = most - len(usable) - len(between)
    while room > 0 and usable:
        k = max(usable, key=lambda k: steps[k][-1] / (tiles[k] + 0.3))
        if steps[k][-1] / (tiles[k] + 0.3) < 0.5 or tiles[k] >= len(own[k]):
            break
        tiles[k] += 1
        room -= 1

    picks: list[tuple[int, str]] = list(between)
    for k in usable:
        if steps[k][-1] > 0:
            places = np.interp([(j + 0.5) / tiles[k] * steps[k][-1] for j in range(tiles[k])], steps[k], np.arange(len(own[k])))
        else:
            places = np.array([(len(own[k]) - 1) / 2])
        for n, place in enumerate(places.round().astype(int)):
            picks.append((int(own[k][place]), "cut" if shots[k].cut and n == 0 else ""))
    out: list[Pick] = []
    last = None
    for i, note in sorted(dict(sorted(picks, key=lambda p: p[1] == "")[::-1]).items()):
        now = at(i)
        if not note and shown is not None and news(shown, now) < 0.04 and (last is None or kept[i] - last < 2.0):
            continue
        out.append(Pick(i, note))
        shown, last = now, kept[i]
    return out


# --------------------------------------------------------------------------- storyboard

MAX_SIDE, MAX_PIXELS = 1568, 1_150_000  # what Claude takes without scaling it down again (about 1,500 tokens)


def layout(n: int, aspect: float) -> tuple[int, int, int, int]:
    """(columns, rows, tile width, tile height) that shows n pictures as large as possible, on a board that isn't a strip."""
    best = None
    for cols in range(1, n + 1):
        rows = math.ceil(n / cols)
        w = min(MAX_SIDE / cols, MAX_SIDE / rows * aspect, math.sqrt(MAX_PIXELS * aspect / (cols * rows)))
        score = w * (1 - 0.1 * abs(math.log(cols * aspect / rows / 1.4)))
        if best is None or score > best[0]:
            best = (score, w, cols, rows)
    _, w, cols, rows = best
    return cols, rows, max(16, int(w)), max(16, int(w / aspect))


def storyboard(pictures: list[Image.Image], labels: list[str], marked: list[bool], font, pointers: list[tuple[int, int]] = (),
               draw_pointer=None) -> Image.Image:
    """One image with all pictures, left to right and top to bottom, each with its time. marked = right after a cut.

    font(size) gives a font; draw_pointer(image, x, y) draws a mouse pointer. pointers = where it was in each picture.
    """
    gap = 4
    aspect = pictures[0].width / pictures[0].height
    cols, _, w, h = layout(len(pictures), aspect)
    w, h = w - gap, h - gap
    if w > pictures[0].width * 1.5:  # nothing to gain from blowing small pictures up any further
        w = int(pictures[0].width * 1.5)
        h = int(w / aspect)
    rows = math.ceil(len(pictures) / cols)
    board = Image.new("RGB", (min(cols, len(pictures)) * (w + gap) - gap, rows * (h + gap) - gap), (18, 20, 26))
    draw = ImageDraw.Draw(board, "RGBA")
    size = max(13, min(20, w // 22))
    f = font(size)
    for k, (pic, label) in enumerate(zip(pictures, labels)):
        x, y = k % cols * (w + gap), k // cols * (h + gap)
        tile = pic.resize((w, h), Image.LANCZOS if w < pic.width else Image.BICUBIC)
        if draw_pointer and 0 <= pointers[k][0] < pic.width and 0 <= pointers[k][1] < pic.height:
            draw_pointer(tile, pointers[k][0] * w // pic.width, pointers[k][1] * h // pic.height)
        board.paste(tile, (x, y))
        tw = int(draw.textlength(label, font=f)) + 12
        draw.rectangle([x, y, x + tw, y + size + 7], fill=(220, 70, 40, 235) if marked[k] else (10, 12, 18, 190))
        draw.text((x + 6, y + 1), label, fill=(255, 255, 255, 255), font=f)
    return board
