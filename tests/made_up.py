"""Made-up footage and sound for the tests of live watching: what happens in it is known exactly."""

import numpy as np
from PIL import Image, ImageDraw

from ycomputer_use import footage

SCREEN = (840, 525)
VIDEO = (100, 60, 580, 330)  # 480x270
PAGE = (245, 245, 248)


def scene(seed: int) -> Image.Image:
    """A picture of large soft blobs, bigger than the video so that the camera can move over it."""
    blobs = np.random.default_rng(seed).integers(0, 256, (6, 9, 3), dtype=np.uint8)
    return Image.fromarray(blobs).resize((640, 360), Image.BICUBIC)


def page(scrolled: int = 0) -> Image.Image:
    """A web page with a header, text below the video and a column of small pictures next to it."""
    im = Image.new("RGB", SCREEN, PAGE)
    d = ImageDraw.Draw(im)
    for i in range(12):
        im.paste(scene(100 + i).resize((120, 60)), (620, 60 + 70 * i - scrolled))
        d.text((104, 345 + 18 * i - scrolled), "a line of text under the video " * 2, fill=(20, 20, 20))
    d.rectangle([0, 0, 840, 40], fill=(60, 64, 72))
    return im


class Player:
    """Looks at a screen on which a video plays, as the recorder would."""

    def __init__(self, rate: float = 30.0) -> None:
        self.rate = rate
        self.t: list[float] = []
        self.cells: list[np.ndarray] = []
        self.change: list[np.ndarray] = []
        self.kept: list[tuple[float, Image.Image]] = []
        self._before = None
        self._camera: tuple[int, float] = (-1, 0.0)  # which scene it looks at, how far it has come
        self.now = 0.0

    def show(self, screen: Image.Image) -> None:
        small = screen.convert("RGBX").reduce(footage.reduction(SCREEN[0]))
        cells, change = footage.look(small, self._before)
        self._before = small
        self.t.append(self.now)
        self.cells.append(cells)
        self.change.append(change)
        if change.max() >= footage.NOISE and (not self.kept or self.now - self.kept[-1][0] >= 0.095) or not self.kept:
            self.kept.append((self.now, screen))
        self.now += 1 / self.rate

    def play(self, seconds: float, seed: int, onto: Image.Image | None = None, box=VIDEO, speed: float = 60.0, blend=None,
             part: tuple[int, int, int, int] | None = None, buttons: bool = False, extra=None) -> float:
        """One shot with a drifting camera (the same seed again: it goes on); returns when it began.

        blend(u) = (colour, share) to fade it from or to a colour; part = only this part of the video moves;
        buttons = the player's bar lies on top of it; extra(screen, now) draws whatever else changes on the screen.
        """
        begin, photo = self.now, scene(seed)
        base = onto or page()
        way = self._camera[1] if self._camera[0] == seed else 0.0
        for i in range(round(seconds * self.rate)):
            way += speed / self.rate
            x = int(150 - abs(way % 300 - 150))  # to the right and back again
            self._camera = seed, way
            frame = photo.crop((x, 20, x + 480, 290))
            if part:
                still = photo.crop((0, 20, 480, 290))
                still.paste(frame.crop(part), part[:2])
                frame = still
            if blend:
                colour, share = blend(i / (seconds * self.rate))
                frame = Image.blend(frame, Image.new("RGB", frame.size, colour), share)
            if buttons:
                d = ImageDraw.Draw(frame)
                d.rectangle([14, 248, 466, 252], fill="white")
                for x in (16, 380, 414, 448):
                    d.rectangle([x, 226, x + 12, 238], fill="white")
                d.text((40, 226), "0:04 / 0:36", fill="white")
            screen = base.copy()
            screen.paste(frame.resize((box[2] - box[0], box[3] - box[1])), box[:2])
            if extra:
                extra(screen, self.now)
            self.show(screen)
        return begin

    def rest(self, seconds: float, screen: Image.Image | None = None) -> None:
        screen = screen or (self.kept[-1][1] if self.kept else page())
        for _ in range(round(seconds * self.rate)):
            self.show(screen)

    @property
    def looks(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        return np.array(self.t), np.stack(self.change), np.stack(self.cells)


SECRET = (255, 0, 255)  # something private of the user's, pure magenta so that it can be found in any picture
BAR = 24  # a player window's title bar


def private_page() -> Image.Image:
    """The user's page, with something private on its lower part."""
    im = page()
    ImageDraw.Draw(im).rectangle([0, 300, 840, 525], fill=SECRET)
    return im


def in_a_window(p: Player, seconds: float, rects, cuts: list[float], shows=lambda t: t, front=None) -> None:
    """A video in a player window that lies at rects(t) at time t, over private_page(). The video cuts to a new shot at these
    moments of it, and at time t the player shows the moment shows(t) (a player may pause or freeze). front(screen) draws
    what lies on top of it."""
    back, end = private_page(), p.now + seconds
    while p.now < end - 1e-6:
        moment = shows(p.now)
        shot = sum(1 for c in cuts if c <= moment)
        way = (moment - max([0.0, *(c for c in cuts if c <= moment)])) * 60 + 2
        x = int(150 - abs(way % 300 - 150))
        left, top, right, bottom = rects(p.now)
        screen = back.copy()
        ImageDraw.Draw(screen).rectangle([left, top, right - 1, top + BAR - 1], fill=(36, 36, 40))
        screen.paste(scene(shot).crop((x, 20, x + 480, 290)).resize((right - left, bottom - top - BAR)), (left, top + BAR))
        if front:
            front(screen)
        p.show(screen)


def editor() -> Image.Image:
    """A video editor: a dark window with its panels; the preview is at VIDEO, the timeline below it."""
    im = Image.new("RGB", SCREEN, (30, 30, 32))
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, 840, 24], fill=(20, 20, 22))
    d.text((10, 6), "File   Edit   View        my_edit_v3", fill=(200, 200, 200))
    d.rectangle([600, 40, 830, 340], fill=(40, 40, 44))
    for i in range(9):
        d.text((610, 50 + 30 * i), f"Parameter {i}     {7 * i} %", fill=(190, 190, 190))
    d.rectangle([0, 360, 840, 525], fill=(26, 26, 28))
    timeline(im, 0.0)
    return im


_STRIP = Image.new("RGB", (2600, 90), (26, 26, 28))
for _k in range(20):
    _STRIP.paste(scene(200 + _k).resize((120, 44)), (10 + 130 * _k, 6))
    ImageDraw.Draw(_STRIP).rectangle([10 + 130 * _k, 58, 120 + 130 * _k, 84], fill=(40 + 9 * _k, 120, 90))


def timeline(screen: Image.Image, now: float, speed: float = 120.0) -> None:
    """The editor's timeline: clips with little pictures and the music below them. It scrolls along while the video plays."""
    x = int(now * speed) % (_STRIP.width - 800)
    screen.paste(_STRIP.crop((x, 0, x + 800, 90)), (20, 390))


def in_video(t: np.ndarray, change: np.ndarray, cells: np.ndarray, box=VIDEO):
    c = footage.reduction(SCREEN[0]) * footage.CELL
    l, top, r, b = (round(v / c) for v in box)
    return t, change[:, top:b, l:r], cells[:, top:b, l:r]


def drums(seconds: float, bpm: float, rate: int = 48000, first: float = 0.0) -> np.ndarray:
    """A kick on every beat over a quiet chord."""
    x = np.zeros(int(seconds * rate), np.float32)
    t = np.arange(int(0.2 * rate)) / rate
    kick = (np.sin(2 * np.pi * 60 * t) * np.exp(-t * 16)).astype(np.float32)
    for k in range(int((seconds - first) * bpm / 60 + 1e-6)):
        i = int((first + k * 60 / bpm) * rate)
        n = min(len(kick), len(x) - i)
        x[i:i + n] += 0.6 * kick[:n]
    tone = np.arange(len(x)) / rate
    return x + 0.02 * (np.sin(2 * np.pi * 220 * tone) + np.sin(2 * np.pi * 330 * tone)).astype(np.float32)
