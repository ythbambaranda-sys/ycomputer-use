"""The `watch` tool: the AI looks on live, like somebody in a screen share.

No chat model takes in video, and MCP has no way to push one. So the PC does the watching, without a gap (recorder.py,
sound.py), and the model calls `watch` again and again. Each call returns everything that happened since the one before:
the pictures that matter on one storyboard, the exact times of the cuts, and what the sound did. The model is a few
seconds behind, like anybody who has to put it into words first, but it misses nothing.

The times it gets are those of the video: the clock starts when the picture starts to move and stands still in a pause.
"""

from __future__ import annotations

import logging
import math
import statistics
import time
from contextlib import contextmanager
from dataclasses import dataclass, field, replace

import numpy as np
from PIL import Image, ImageDraw

from . import capture, footage, win32
from .engine import Result
from .footage import MIN_AREA, MIN_CELLS, NOISE, Box, Edit, Pick, Shot
from .guard import Blocked
from .recorder import IDLE_STOP, SAFETY, Pane, Recorder
from .sound import Heard, Listener, app_pid
from .windows import ToolFailure

log = logging.getLogger("ycomputer_use.watch")

REST = 1.5  # seconds without movement: paused, or over
PAUSE = 1.0  # ... and without sound: the clock stands still
QUIET_WAIT = 25.0  # how long a call waits for something to move
LONGEST = 10.0  # seconds that go on one storyboard
BOARDS = 3  # storyboards per call, if the AI took long to ask
TOLERANCE = 0.07  # a cut this close to a beat counts as on it
SHIFT_BEFORE, SHIFT_AFTER = 0.25, 0.2  # around a window being moved: looks that may already, or still, show it on its way
BLEED = 4  # pixels a colour smears past its edge in the recorder's pictures (JPEG keeps colour at half the resolution)
INF = math.inf


def stamp(seconds: float, digits: int = 1) -> str:
    """12.34 -> 0:12.3"""
    seconds = round(max(0.0, seconds), digits)
    minutes = int(seconds // 60)
    return f"{minutes}:{seconds - 60 * minutes:0{3 + digits if digits else 2}.{digits}f}"


# --------------------------------------------------------------------------- the video's own time


class Clock:
    """The time in one video. It runs while that plays, stands still in a pause and begins again after a restart."""

    def __init__(self, key: int = 0) -> None:
        self.parts: list[tuple[float, float, float, int]] = []  # real start, real end, video time at the start, run
        self.key = key  # which video
        self.upto = 0.0  # it has taken in everything until then ...
        self.still: np.ndarray | None = None  # ... and this is what the picture was like
        self.last = 0.0  # when it last moved

    @property
    def running(self) -> bool:
        return bool(self.parts) and self.parts[-1][1] == INF

    def at(self, t: float) -> float:
        for start, end, first, _ in reversed(self.parts):
            if t >= start:
                return first + min(t, end) - start
        return 0.0

    def run_at(self, t: float) -> int:
        """Which time through the video this was."""
        return next((run for start, _, _, run in reversed(self.parts) if t >= start), 1)

    def playing(self, t: float, slack: float = 0.1) -> bool:
        """Did the video play at t? Before it began, and in a pause, the picture changes only because the user does something."""
        return any(start - slack <= t <= end + slack for start, end, *_ in self.parts)

    def real(self, video: float) -> float | None:
        """When this moment of the video was on the screen, the last time it was."""
        for start, end, first, _ in reversed(self.parts):
            if first - 1e-6 <= video <= first + end - start + 0.25:
                return start + video - first
        return None

    def by_user(self, start: float, end: float) -> bool:
        """Did the picture change because the video was started or stopped (the player's bar comes up, a still goes away)?"""
        return any(start - 0.15 <= begin <= end + 0.05 or begin < start and stop - 0.35 <= end <= stop + 0.05
                   for begin, stop, *_ in self.parts)

    def advance(self, t: np.ndarray, moving: np.ndarray, sounds, jumped) -> None:
        """Take in looks (their times, and whether the picture moved in them).

        sounds(a, b) = the moments in between with any sound; jumped(a, b) = the picture at b is another one than at a.
        """
        for i in np.flatnonzero(moving):
            now = float(t[i])
            begin = float(t[i - 1]) if i and t[i] - t[i - 1] < 0.1 else now  # the look before still showed the first picture
            if self.running:
                self._rest(now, PAUSE, sounds)
            if not self.running:
                # Something popping up, or the player's buttons, isn't the video: it has to go on moving, or there has to be sound.
                soon = (t >= now) & (t <= now + 0.7)
                if soon.sum() >= 5 and moving[soon].mean() < 0.4 and not len(sounds(now, now + 0.7)):
                    continue
                self._start(self._came_back(begin, sounds), now, jumped)
            self.last = now
        if len(t):
            self.upto = float(t[-1])
            if self.running:
                self._rest(self.upto, REST, sounds)

    def _rest(self, until: float, longer: float, sounds) -> None:
        """Stop it if, since the last movement, there was a time without any sound either that is too long for a still picture."""
        if until - self.last > longer:
            signs = np.r_[self.last, sounds(self.last + 0.25, until), until]
            gaps = np.flatnonzero(np.diff(signs) > longer)
            if len(gaps):
                self.halt(float(signs[gaps[0]]))

    @staticmethod
    def _came_back(begin: float, sounds) -> float:
        """The sound may have begun before the picture moved: a title that stands still, a black screen."""
        heard = sounds(begin - 10, begin)
        if not len(heard) or begin - heard[-1] > PAUSE:
            return begin
        gaps = np.flatnonzero(np.diff(heard) > PAUSE)
        first = float(heard[gaps[-1] + 1] if len(gaps) else heard[0])
        return first if begin - 10 + PAUSE < first < begin - 0.25 else begin

    def halt(self, t: float | None = None) -> None:
        start, _, first, run = self.parts[-1]
        self.parts[-1] = (start, max(start, self.last if t is None else t), first, run)

    def _start(self, begin: float, now: float, jumped) -> None:
        if not self.parts:
            self.parts.append((begin, INF, 0.0, 1))
            return
        _, end, _, run = self.parts[-1]
        begin = max(begin, end)
        self.parts.append((begin, INF, 0.0, run + 1) if jumped(end, now) else (begin, INF, self.at(end), run))


# --------------------------------------------------------------------------- cuts against the sound


def marks(heard: Heard | None) -> list[float]:
    """The moments in the sound that a cut could be on. Empty if there are too many to mean anything (speech)."""
    if heard is None or heard.silent:
        return []
    loose = [h for h in heard.hits if all(abs(h - b) > 0.06 for b in heard.beats)]
    if not heard.beats and len(loose) > 2.5 * max(1.0, heard.end - heard.start):
        return []
    return sorted(heard.beats + loose)


def off_beat(t: float, marks_: list[float]) -> float | None:
    """Seconds from the nearest mark to t (negative = before it)."""
    return min((t - m for m in marks_), key=abs, default=None)


def share_near(marks_: list[float], start: float, end: float) -> float:
    """How much of the time lies within the tolerance of a mark: the share of cuts that would hit one by chance."""
    covered, upto = 0.0, start
    for m in marks_:
        a, b = max(upto, m - TOLERANCE), min(end, m + TOLERANCE)
        if b > a:
            covered, upto = covered + b - a, b
    return covered / max(1e-6, end - start)


@dataclass
class Story:
    """What is remembered of the whole video, for the verdict at the end."""

    length: float = 0.0
    edits: list[tuple[float, float, str, float | None]] = field(default_factory=list)  # start, end, kind, off the beat
    tempos: list[float] = field(default_factory=list)
    chances: list[tuple[int, float]] = field(default_factory=list)  # cuts, share of them that chance would put on a beat
    where: str = ""  # the window
    unseen: float = 0.0  # seconds of it that played while the user moved the window: nothing in them could be judged

    def tell(self, say_where: bool = False) -> str:
        if self.length < 1:
            return ""
        joins = [e for e in self.edits if e[2] != "flash"]
        kinds = {k: sum(1 for e in self.edits if e[2] == k) for k in ("cut", "transition", "fade", "flash")}
        names = {"cut": "hard cut", "transition": "quick transition", "fade": "fade", "flash": "flash effect"}
        lines = [f"The whole thing as you saw it{' in ' + self.where if say_where else ''}: {stamp(self.length)} long, "
                 + (", ".join(f"{n} {names[k]}{'s' if n > 1 else ''}" for k, n in kinds.items() if n) or "no cuts at all") + "."]
        starts = [0.0] + [e[0] if e[2] == "cut" else e[1] for e in joins]
        ends = [e[0] for e in joins] + [self.length]
        shots = [(b - a, a) for a, b in zip(starts, ends) if b - a >= 0.07]
        if len(shots) > 1:
            lengths = [s for s, _ in shots]
            short, long_ = min(shots), max(shots)
            lines.append(f"Shots: {len(shots)}, {statistics.mean(lengths):.2f} s on average (median {statistics.median(lengths):.2f} s), "
                         f"the shortest {short[0]:.2f} s at {stamp(short[1])}, the longest {long_[0]:.2f} s at {stamp(long_[1])}.")
            step = 10 if self.length <= 120 else 30
            lines.append(f"Cuts and transitions per {step} s: " + ", ".join(
                f"{stamp(a, 0)} {sum(1 for e in joins if a <= (e[0] + e[1]) / 2 < a + step)}" for a in range(0, math.ceil(self.length), step)))
        timed = [e for e in self.edits if e[3] is not None and e[2] in ("cut", "transition")]
        if timed:
            on = sum(1 for e in timed if abs(e[3]) <= TOLERANCE)
            chance = sum(n * p for n, p in self.chances)
            beat = f"a steady beat, about {statistics.median(self.tempos):.0f} a minute; " if self.tempos else ""
            lines.append(f"Sound: {beat}{on} of {len(timed)} cuts are on a beat or a hit (within {TOLERANCE:.2f} s; about "
                         f"{chance:.{0 if chance >= 3 else 1}f} would be by chance).")
        if self.unseen >= 0.5:
            lines.append(f"{self.unseen:.1f} s of it played while the user moved the window: cuts in there are missing above.")
        lines.append("These numbers are measured. A very subtle jump cut in shaky footage can be missing.")
        return "\n".join(lines)


# --------------------------------------------------------------------------- words


def tell_shots(shots: list[Shot], edits: list[Edit], clock: Clock) -> str:
    """The shots in order. | stands for a hard cut, everything else between two shots is named."""
    joins = [e for e in edits if e.kind != "flash" and shots[0].start < e.at < shots[-1].end]
    flashes = [e for e in edits if e.kind == "flash"]
    tail = f" Flash at {', '.join(stamp(clock.at(e.at), 2) for e in flashes)}." if flashes else ""
    if not joins or len(shots) != len(joins) + 1:
        return f"One shot, no cut, {shots[0].movement}.{tail}"
    out = [f"until {stamp(clock.at(joins[0].at if joins[0].kind == 'cut' else joins[0].start), 2)} {shots[0].movement}"]
    for k, e in enumerate(joins):
        hard = e.kind == "cut"
        begin = clock.at(e.at if hard else e.end)
        if not hard:
            out.append(f"{e.name} {stamp(clock.at(e.start), 2)}-{stamp(begin, 2)}")
        if k + 1 < len(joins):
            after = joins[k + 1]
            end = clock.at(after.at if after.kind == "cut" else after.start)
            out.append(f"{stamp(begin, 2)} {shots[k + 1].movement} {end - begin:.2f} s")
        else:
            out.append(f"{stamp(begin, 2)} {shots[k + 1].movement}, goes on")
    return "Shots: " + " | ".join(out) + "." + tail


def tell_sound(heard: Heard | None, edits: list[Edit], clock: Clock, level_before: float | None = None, whose: str = "") -> str:
    if heard is None:
        return ""
    if heard.silent:
        return "Sound: silent."
    out = f"Sound{whose}: {heard.average:.0f} dB on average, peaks {heard.loudest:.0f} dB"
    if level_before is not None and abs(heard.average - level_before) >= 4:
        out += f" ({abs(heard.average - level_before):.0f} dB {'louder' if heard.average > level_before else 'quieter'} than before)"
    if heard.tempo and heard.beats:
        out += f"; steady beat, {heard.tempo:.0f} a minute (every {60 / heard.tempo:.2f} s, one at {stamp(clock.at(heard.beats[0]), 2)})"
    elif heard.hits and marks(heard):
        out += f"; no steady beat, sudden sounds at {', '.join(stamp(clock.at(h), 2) for h in heard.hits[:8])}"
    else:
        out += "; no steady beat"
    beats = marks(heard)
    cuts = [e for e in edits if e.kind in ("cut", "transition")]
    if beats and cuts:
        off = [(e, off_beat(e.at, beats)) for e in cuts]
        on = [e for e, d in off if abs(d) <= TOLERANCE]
        out += f". {len(on)} of {len(cuts)} cuts on a beat or hit" if len(cuts) > 1 else \
            f". The cut is {'on' if on else 'not on'} a beat or hit"
        late = [f"{stamp(clock.at(e.at), 2)} is {abs(d):.2f} s {'late' if d > 0 else 'early'}"
                for e, d in off if TOLERANCE < abs(d) <= 0.2]
        if late:
            out += "; " + ", ".join(late[:6])
    return out + "."


# --------------------------------------------------------------------------- watching


@dataclass
class Place:
    """Where the AI looks."""

    box: Box  # what is analysed, in cells
    pane: Pane | None = None  # the window it is in
    video: bool = False  # something plays there like a video
    frame: Box | None = None  # the exact picture in pixels of the monitor (None = show the whole window or screen)
    score: float = 0.0  # how well the frame fits (see footage.find_frame)
    sure: bool = False
    since: float = 0.0  # it has been there, with nothing new in front of it, since this time
    scrolled: bool = False  # until then, the user was scrolling the page

    def same_video(self, other: Place | None) -> bool:
        """Could this be the same video in another size or place (full screen)?"""
        if other is None or not (self.sure and other.sure):
            return False
        (a, b), (c, d) = ((f[2] - f[0], f[3] - f[1]) for f in (self.frame, other.frame))
        return abs(a * d / (b * c) - 1) < 0.02


@dataclass
class Part:
    """A stretch of time, ready to be told."""

    lines: list[str]
    image: tuple[bytes, str] | None


class Watcher:
    """One AI looking on. All methods run on the engine's worker thread."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.recorder: Recorder | None = None
        self.window = 0  # the AI chose to watch only this window ...
        self.region: Box | None = None  # ... or this part of the screen (pixels from the monitor's top left corner)
        self.pc_sound: Listener | None = None
        self.app_sound: Listener | None = None
        self._fresh()

    def _fresh(self) -> None:
        self.seen = 0.0  # the AI knows everything up to here
        self.place: Place | None = None  # where a video was last playing
        self.watched: dict[int, float] = {}  # window: how many seconds of it the AI has seen playing
        self.others: list[Pane] = []  # other windows in which something plays as well ...
        self.mentioned: set[int] = set()  # ... and those the AI knows about
        self.shown: tuple[Box, np.ndarray] | None = None  # the last picture the AI was given, as cells
        self.told: tuple | None = None  # the place it was last told about
        self._keys = 0
        self.clock = Clock()
        self.videos: list[tuple[Place, Clock]] = []  # everything that has been playing, and where it was last seen
        self.stories: dict[tuple[int, int], Story] = {}  # one for every time through a video
        self.level: tuple[bool, float] | None = None  # how loud the last stretch was (only the app's own sound?, average)
        self.shifted: list[tuple[float, float, int, str]] = []  # windows the user moved: from, to, which, what (see _shifts)
        self.events = 0
        self.wall = time.time() - time.perf_counter()

    @property
    def active(self) -> bool:
        return self.recorder is not None and self.recorder.is_alive()

    # ------------------------------------------------------------------ the tool
    def watch(self, seconds: float = 4.0, window: str = "", x: int = -1, y: int = -1, width: int = -1, height: int = -1,
              monitor: int = 0, frames: int = 12, replay_from: float = -1.0, replay_to: float = -1.0, say: str = "",
              stop: bool = False) -> Result:
        seconds, frames = max(1.0, min(20.0, seconds)), max(1, min(16, frames))
        note = self._caption(say)
        if stop:
            return self._finish(frames, note)
        self._may_look()
        self._aim(window, x, y, width, height, monitor)
        if replay_from >= 0 or replay_to >= 0:
            return self._replay(replay_from, replay_to, frames)
        if not self.active:
            return self._begin(note)
        with self._answering():
            why = self._wait(seconds)
            if why != "ended":
                try:
                    return self._report(why, frames, note)
                except (KeyError, IndexError, ValueError):
                    if self.active:
                        raise
        return self._begin(note)  # the recorder has ended, perhaps in the middle of the report

    def stop(self) -> None:
        for thread in (self.recorder, self.pc_sound, self.app_sound):
            if thread is not None:
                thread.stop()
        self.recorder = self.pc_sound = self.app_sound = None

    # ------------------------------------------------------------------ may it, and what
    def _may_look(self) -> None:
        g = self.engine.guard
        if g.user_paused:
            raise Blocked("Paused by the user (pause hotkey or live viewer), so you can't watch either. Call "
                          "wait_for(condition='resumed', timeout=300) or ask the user to resume.", "paused")
        if g.hidden_by():
            raise g._not_here()

    def _aim(self, window: str, x: int, y: int, width: int, height: int, monitor: int) -> None:
        eng = self.engine
        if monitor:
            if not any(m.index == monitor for m in capture.monitors()):
                raise ToolFailure(f"No monitor {monitor}. Monitors: {eng._monitor_list()}")
            eng.monitor_index = monitor
        before = self.window, self.region
        if window.strip().lower() in ("auto", "all", "screen"):
            self.window, self.region = 0, None
        elif window:
            win = eng.desk.resolve(window)
            if win.minimized:
                raise ToolFailure(f"{win.label()} is minimized, so there is nothing to see. Ask the user to open it.")
            middle = (win.rect[0] + win.rect[2]) // 2, (win.rect[1] + win.rect[3]) // 2
            on = next((m for m in capture.monitors() if m.contains(*middle)), None)
            if on:
                eng.monitor_index = on.index
            self.window, self.region = win.hwnd, None
        if width > 0 and height > 0:
            view = eng.view()
            left, top = eng._to_screen(view, max(0, x), max(0, y))
            right, bottom = view.to_screen(min(view.img_w, max(0, x) + width), min(view.img_h, max(0, y) + height))
            mon = view.monitor
            self.region, self.window = (left - mon.left, top - mon.top, right - mon.left, bottom - mon.top), 0
        if (self.window, self.region) != before:
            self.place = self.shown = self.told = None
            self.others = []
            self._keep_up()
        if self.active and self.recorder.monitor != eng.view().monitor:
            self.stop()  # another monitor: start afresh there

    # ------------------------------------------------------------------ begin and end
    def _begin(self, note: str) -> Result:
        eng = self.engine
        old = self.recorder.ended if self.recorder else ""
        self.stop()
        self._fresh()
        view = eng.view()
        eng._remember()
        self.recorder = rec = Recorder(eng.guard, view.monitor, eng._sentinel, eng.client_pids)
        self._keep_up()
        rec.start()
        if eng.cfg.sound:
            self.pc_sound = Listener()
            self.pc_sound.start()
        with self._answering():
            img, live = eng.capture_view(view)
            rec.ready.wait(3)
            if not live or not rec.ready.is_set():
                self._may_look()
                if not rec.is_alive() or not rec.ready.is_set():
                    raise ToolFailure("The screen can't be looked at right now (a UAC prompt or the lock screen?). Try again.")
            self.seen = rec.tape.span()[0] or time.perf_counter()
            _, _, cells = rec.tape.looks(0, self.seen)
            layout = rec.layout(INF)
            pane = layout.find(self.window) if self.window else None
            if len(cells):
                h, w = rec.tape.shape
                l, t, r, b = box = self._cells(pane.rect) if pane else (0, 0, w, h)
                self.shown = box, np.where(self._others(layout)[..., None], cells[-1], 0)[t:b, l:r]
            self.events = eng.events.last_seq
            self._listen_to(pane)
            if pane is not None:  # the AI chose to watch this window: it sees that, and nothing else
                l, t, r, b = pane.rect
                img = self._alone(img.crop(pane.rect), INF, pane.rect, 1)
                size = max(1, round((r - l) * view.scale)), max(1, round((b - t) * view.scale))
                data = capture.encode(img.resize(size, Image.LANCZOS) if size != img.size else img, "jpeg", 82)
            else:
                data = capture.encode(capture.scale_to_view(img, view), "jpeg", 82)
        lines = []
        if old:
            lines.append({"idle": f"(Watching had ended by itself, because you hadn't called for {IDLE_STOP:.0f} s. It begins anew.)",
                          "display": "(The screen changed its resolution, so watching begins anew.)"}[old])
        sound = ", with sound levels" if eng.cfg.sound else ""
        if pane is not None:
            x, y = view.to_view(view.monitor.left + pane.rect[0], view.monitor.top + pane.rect[1])
            lines.append(f"You are watching {self._name(pane)} live now{sound}. This is that window at this moment ({size[0]}x{size[1]}, "
                         f"at {x},{y} of a {view.img_w}x{view.img_h} screenshot). As you asked to see only this window, anything "
                         "that lies on top of it is blacked out.")
        else:
            lines.append(f"You are watching live now{sound}. This is the whole screen at this moment ({view.img_w}x{view.img_h}; "
                         "coordinates for other tools are pixels of this image).")
        lines.append(self._black())
        if len(capture.monitors()) > 1:
            lines.append(f"Monitors: {eng._monitor_list()}; you watch number {view.monitor.index}. monitor=N watches another one.")
        lines.append("The PC now looks 30 times a second. Every further call of watch returns all that happened since the one "
                     "before, so you miss nothing while you write. Tell the user in one sentence that you are watching (and to press "
                     "play, if it is about a video), and call watch again at once. From then on: one or two sentences of live "
                     "reaction, call watch again, and so on until they are done. Save the verdict for the end; watch(stop=true) then "
                     "gives you the numbers of the whole video.")
        return Result("\n".join(line for line in (*lines, note) if line), images=[data])

    def _finish(self, frames: int, note: str) -> Result:
        out = Result("")
        if self.active:
            try:
                out = self._report("stop", frames, "")
            except ToolFailure:  # the window is gone; the numbers are still there
                pass
        self.stop()
        story = max(self.stories.values(), key=lambda s: s.length, default=Story())
        told = story.tell(len({s.where for s in self.stories.values()}) > 1)
        lines = [out.text, told, "You have stopped watching. Nothing of it was kept.", note]
        out.text = "\n".join(line for line in lines if line)
        return out

    @contextmanager
    def _answering(self):
        """Keeps the recorder from thinking the AI has lost interest."""
        rec = self.recorder
        rec.calls += 1
        try:
            yield
            rec.last_call = time.perf_counter()
        except BaseException:
            rec.last_call = time.perf_counter() - IDLE_STOP + 20  # cancelled or blocked: give it 20 s to come back
            raise
        finally:
            rec.calls -= 1

    # ------------------------------------------------------------------ waiting
    def _wait(self, seconds: float) -> str:
        """Until there is something to tell: playing | resting | quiet | left (the user went elsewhere) | ended."""
        cancelled = self.engine.cancelled
        cancelled.clear()
        called = time.perf_counter()
        listening = self.place is not None and self.place.video
        while True:
            rec, now = self.recorder, time.perf_counter()
            if cancelled.is_set():
                raise Blocked("Cancelled.", "cancelled")
            if not rec.is_alive():
                return "ended"
            moves = self._moves(self.seen)
            if rec.holds and rec.holds[-1].end is None:
                if len(moves):
                    return "left"
                self._may_look()
                if now - called > 5:
                    raise ToolFailure("The screen can't be looked at right now (a UAC prompt or the lock screen?). Try again.")
            else:
                if not listening and len(moves) >= 3:
                    listening = True
                    self._listen_early()
                still = REST + SAFETY + 0.15  # a little more than the clock needs to notice it
                last = moves[-1] if len(moves) else self.clock.last if self.clock.running else now
                if now - last >= still and self._quiet(now - still, now):
                    return "resting"
                if len(moves) and now - moves[0] >= seconds + SAFETY:
                    return "playing"
                if not len(moves) and now - called >= QUIET_WAIT:
                    return "quiet"
            time.sleep(0.1)

    def _moves(self, since: float) -> np.ndarray:
        """When something moved: in the video if there is one, or else in any window but the AI's own."""
        rec = self.recorder
        t, change = rec.tape.changes(since + 1e-6)
        if not len(t):
            return t
        layout = rec.layout(INF)
        place = self._present(self.place)
        if place and place.video:
            l, top, r, b = place.box
            moved = t[(change[:, top:b, l:r] >= NOISE).sum((1, 2)) >= MIN_CELLS]
            if len(moved) or self.region:
                return moved
        return t[((change >= NOISE) & self._others(layout)).sum((1, 2)) >= MIN_CELLS]

    def _others(self, layout) -> np.ndarray:
        """The cells of everything that may be worth watching: not the AI's own window, not the taskbar or wallpaper."""
        rec = self.recorder
        owner = layout.owners(rec.tape.shape, rec.cell)
        kinds = [i for i, p in enumerate(layout.panes) if (p.hwnd == self.window if self.window else p.kind == "app")]
        return np.isin(owner, kinds)

    # ------------------------------------------------------------------ where to look
    def _cells(self, rect: Box) -> Box:
        h, w = self.recorder.tape.shape
        c = self.recorder.cell
        return (min(w - 1, rect[0] // c), min(h - 1, rect[1] // c),
                max(1, min(w, math.ceil(rect[2] / c))), max(1, min(h, math.ceil(rect[3] / c))))

    def _place(self, a: float, z: float) -> Place:
        """Where the action was in this stretch."""
        rec = self.recorder
        if self.region:
            return Place(self._cells(self.region), None, True, self.region)
        layout = rec.layout(z)
        owner = layout.owners(rec.tape.shape, rec.cell)
        front = win32.h(win32.GetForegroundWindow())
        main = max(self.watched, key=self.watched.get, default=0)
        moving: list[tuple] = []
        for i, pane in enumerate(layout.panes):
            if pane.hwnd != self.window if self.window else pane.kind != "app":
                continue
            mine = owner == i
            if mine.sum() < 20:
                continue
            t, change = rec.tape.changes(max(z - 12, rec.settled(z, pane.hwnd) + 0.2), z)
            if not len(t):
                continue
            change = np.where(mine, change, 0)
            known = self.place if self.place and self.place.video and self.place.pane and self.place.pane.hwnd == pane.hwnd else None
            if known is not None and known.pane != pane:
                known = self._moved(known, pane, z)  # the user moved or resized the window, and the video in it went along
            lately = change[t > max(a, z - 12)] >= NOISE

            def moved(box: Box) -> bool:
                return bool(len(lately)) and bool((lately[:, box[1]:box[3], box[0]:box[2]].sum((1, 2)) >= MIN_CELLS).any())

            found = [m for m in footage.moving_areas(t, change) if moved(m.box)]
            playing = known is not None and moved(known.box)
            if found or playing:
                size = max(footage.area(m.box) for m in found) if found else footage.area(known.box)
                loyal = 10 if pane.hwnd == main else 3 if known else 1  # other things may move on the screen as well
                moving.append((size * (2 if pane.hwnd == front else 1) * loyal, pane, found, known, playing))
        moving.sort(key=lambda m: -m[0])
        self.others = [m[1] for m in moving[1:]]
        if moving:
            return self._framed(a, z, *moving[0][1:])
        pane = layout.find(self.window) if self.window else None
        if self.window and pane is None:
            self.window = 0
            raise ToolFailure("The window you were watching is gone (closed or minimized). watch() without window looks at the "
                              "whole screen again.")
        h, w = rec.tape.shape
        return Place(self._cells(pane.rect) if pane else (0, 0, w, h), pane, since=rec.settled(z, pane.hwnd) if pane else rec.settled(z))

    def _framed(self, a: float, z: float, pane: Pane, found: list[footage.Movement], known: Place | None,
                playing: bool) -> Place:
        """The exact frame of the video, from what moves in the window and what the window looks like.

        More than one thing may move in it, like an editor's preview and its timeline. The video the AI is watching keeps its
        frame while anything in that frame moves (playing = it moved in this stretch). If only something else in its window
        moves, and that is no video, the AI is shown the whole window: the user is doing something there.
        """
        rec = self.recorder
        scale = rec.shrink
        since = rec.settled(z, pane.hwnd)

        def grey(t: float) -> np.ndarray:
            return self._grey(pane, t)

        def in_window(box: Box) -> Box:
            return self._in_window(pane, box)

        def pixels(box: Box) -> Box:
            return in_window(tuple(v * rec.cell for v in box))

        times = rec.tape.times(max(z - 4, since), z)
        boxes = [pixels(m.box) for m in found]
        frames: list[footage.Frame | None] = [None] * len(found)
        if found and len(times):
            some = times[np.unique(np.linspace(0, len(times) - 1, 4).round().astype(int))]
            pictures = [grey(float(t)) for t in some]
            frames = [footage.find_frame(pictures, box, [pixels(b) for b in m.outline], rec.cell * 3 // 2 // scale)
                      for m, box in zip(found, boxes)]
        pick = footage.best_frame(boxes, frames)
        if known:
            mine = [i for i, m in enumerate(found) if footage.inside(m.box, known.box, 1)]
            elsewhere = pick >= 0 and frames[pick].sure and not known.sure and pick not in mine
            if not found or mine and not elsewhere:
                # Still the same video. A frame found now takes over if it fits better and holds all that moves in it.
                k = footage.best_frame([boxes[i] for i in mine], [frames[i] for i in mine])
                new = frames[mine[k]] if k >= 0 else None
                holds = new is not None and all(footage.covered(boxes[i], new.box) >= 0.7 for i in mine)
                if not (holds and (known.frame is None or new.sure and (not known.sure or new.score > known.score + 0.1))):
                    return replace(known, since=since)
                pick = mine[k]
            elif known.sure and len(times) and self._shows(known, float(times[-1])):
                if playing and any(footage.inside(known.box, m.box, 2) for m in found):
                    return replace(known, since=since)  # something next to it has changed too, but its borders are still there
                if pick < 0 or not frames[pick].sure:
                    return Place(self._cells(pane.rect), pane, since=since)  # it stands still; the user does something else
        new = frames[pick] if pick >= 0 else None
        if new is None:
            box = found[0].box
            for b in found[0].outline:
                if footage.overlap(b, box) >= 0.3:
                    box = footage.join(box, b)
            return Place(box, pane, True, since=since)
        l, t, r, b = new.box
        left, top = pane.rect[:2]
        frame = left + l * scale, top + t * scale, left + r * scale, top + b * scale
        if known and known.frame and max(abs(x - y) for x, y in zip(frame, known.frame)) <= 3:
            return replace(known, since=since, score=max(known.score, new.score), sure=known.sure or new.sure)
        place = Place(self._frame_box(frame), pane, True, frame, new.score, new.sure, since)
        scrolled = self._page_moved(place, a, z, new.box, grey)
        return replace(place, since=scrolled, scrolled=True) if scrolled > since else place

    def _grey(self, pane: Pane, t: float) -> np.ndarray:
        """The kept picture at t of this window, in grey."""
        rec = self.recorder
        image, _ = rec.tape.picture(t, "L")
        left, top, right, bottom = pane.rect
        return np.asarray(image.crop((left // rec.shrink, top // rec.shrink, right // rec.shrink, bottom // rec.shrink)))

    def _in_window(self, pane: Pane, box: Box) -> Box:
        """Pixels of the monitor -> pixels of the window's kept pictures."""
        l, t, r, b = box
        left, top, s = pane.rect[0], pane.rect[1], self.recorder.shrink
        return (l - left) // s, (t - top) // s, (r - left) // s, (b - top) // s

    def _frame_box(self, frame: Box) -> Box:
        """The cells that a frame (in pixels of the monitor) covers."""
        c, (h, w) = self.recorder.cell, self.recorder.tape.shape
        l, t, r, b = (round(v / c) for v in frame)
        return min(max(0, l), w - 1), min(max(0, t), h - 1), max(1, min(r, w)), max(1, min(b, h))

    def _moved(self, place: Place, pane: Pane, z: float = INF) -> Place:
        """The same place after the user moved or resized its window: its frame goes along, and grows or shrinks with it.
        After a move that is exact. After resizing it is a guess, until the frame is found anew."""
        (l, t, r, b), (left, top, right, bottom) = place.pane.rect, pane.rect
        sx, sy = (right - left) / max(1, r - l), (bottom - top) / max(1, b - t)

        def along(box: Box) -> Box:
            return (round(left + (box[0] - l) * sx), round(top + (box[1] - t) * sy),
                    round(left + (box[2] - l) * sx), round(top + (box[3] - t) * sy))

        c = self.recorder.cell
        frame = along(place.frame) if place.frame else None
        box = self._frame_box(frame) if frame else self._frame_box(along(tuple(v * c for v in place.box)))
        same = abs(sx - 1) < 0.01 and abs(sy - 1) < 0.01
        return replace(place, box=box, pane=pane, frame=frame, sure=place.sure and same, since=self.recorder.settled(z, pane.hwnd))

    def _present(self, place: Place | None, z: float = INF) -> Place | None:
        """Where this place is at z: where it was, or moved along with its window. None if the window is gone."""
        if place is None or place.pane is None:
            return place
        pane = self.recorder.layout(z).find(place.pane.hwnd)
        return None if pane is None else place if pane == place.pane else self._moved(place, pane, z)

    def _there(self, pane: Pane | None, times: np.ndarray) -> np.ndarray:
        """Those of the kept pictures' times at which this window lay where it lies in `pane`. The others would show what
        was there before it came, or after it had gone on (the windows are looked at every 0.2 s, the watched one always)."""
        if pane is None or not len(times):
            return times
        lay = self.recorder.layout
        keep = [all((p := lay(float(x) + d).find(pane.hwnd)) is not None and p.rect == pane.rect for d in (0.0, 0.25)) for x in times]
        return times[np.array(keep, bool)]

    def _shows(self, place: Place, t: float) -> bool:
        """Is this video still where it was at t: can the borders of its frame be seen in the last picture kept by then?"""
        times = self.recorder.tape.times(0, t)
        if place.frame is None or place.pane is None or not len(times):
            return False
        return min(footage.frame_shows(self._grey(place.pane, float(times[-1])), self._in_window(place.pane, place.frame))) >= 0.4

    def _page_moved(self, place: Place, a: float, z: float, frame: Box, grey) -> float:
        """Until when the page around a newly found video was scrolled: before that, the video was somewhere else."""
        rec = self.recorder
        owner = rec.layout(z).owners(rec.tape.shape, rec.cell)
        around = owner == next((i for i, p in enumerate(rec.layout(z).panes) if p.hwnd == place.pane.hwnd), -2)
        l, t, r, b = place.box
        around[t:b, l:r] = False
        if around.sum() < 60:
            return 0.0
        when, change = rec.tape.changes(max(a - 2, place.since), z)
        moved = when[(change[:, around] >= NOISE).mean(1) >= 0.08] if len(when) else when
        times = [[float(m[0]), float(m[-1])] for m in np.split(moved, np.flatnonzero(np.diff(moved) > 0.3) + 1) if len(m)]
        for first, last in times[:-5:-1]:
            before, after = rec.tape.times(0, first - 0.01), rec.tape.times(last + 0.02, last + 1.5)
            if len(before) and len(after):
                was, now = (footage.frame_shows(grey(float(x)), frame) for x in (before[-1], after[0]))
                if any(n >= 0.3 and w < 0.4 * n for w, n in zip(was, now)):
                    return last
        return 0.0

    def _given_way(self, a: float, z: float) -> list[float]:
        """Where to split a..z because the video it was watching stood still while something else moved like a video: in
        another window, or in its own (the user works on the timeline of an editor). Before the video moved, between, after."""
        rec, known = self.recorder, self._present(self.place, z)
        if not (known and known.video and known.pane) or self.region:
            return []
        layout = rec.layout(z)
        mine = next((i for i, p in enumerate(layout.panes) if p == known.pane), None)
        t, change, _ = self._looks(a, z, known)
        moves = t[(change >= NOISE).sum((1, 2)) >= MIN_CELLS]
        if mine is None or not len(moves):
            return []
        own = layout.owners(rec.tape.shape, rec.cell) == mine
        others, inside = self._others(layout) & ~own, self._others(layout) & own  # other windows; its own around it
        l, top, r, b = known.box
        inside[top:b, l:r] = False
        still = [(a, float(moves[0]) - 0.03)] if moves[0] - a >= REST else []
        still += [(float(x) + 0.03, float(y) - 0.03) for x, y in zip(moves, moves[1:]) if y - x >= REST]
        still += [(float(moves[-1]) + 0.03, z)] if z - moves[-1] >= REST else []
        cuts: list[float] = []
        for first, last in still:
            t, change = rec.tape.changes(first, last)
            if not len(t):
                continue
            # In its own window only while it is still there: if the page was scrolled, it is no longer where it was.
            if footage.moving_areas(t, np.where(others, change, 0)) or (
                    known.sure and self._shows(known, last) and footage.moving_areas(t, np.where(inside, change, 0))):
                cuts += [x for x in (first, last) if a < x < z]
        return cuts

    def _stretches(self, a: float, z: float) -> list[tuple[float, float, Place]]:
        """Split a..z where pictures can't be compared: while nothing was watched, or when the user moved the video."""
        rec = self.recorder
        watched = [(a, z)]
        gaps = [(hold.start, INF if hold.end is None else hold.end) for hold in list(rec.holds)]
        gaps += [(s, e) for s, e, *_ in self.shifted]  # a window being dragged: its picture moves as a whole, nothing in it can be judged
        for start, end in gaps:
            watched = [piece for s, e in watched for piece in ((s, min(e, start)), (max(s, end), e)) if piece[1] > piece[0]]
        if watched and (cuts := self._given_way(*watched[-1])):
            s, e = watched.pop()
            points = [s, *cuts, e]
            watched += [(x, y) for x, y in zip(points, points[1:]) if y > x]
        out = []
        for s, e in reversed(watched):
            page: Place | None = None
            for n in range(8):
                if e - s < 0.3:
                    break
                place = page or self._place(s, e)
                since = place.since if n < 7 else s
                if since <= s + 0.1:
                    out.append((s, e, place))
                    break
                if not place.video:
                    out.append((since, e, place))
                elif e - since > 0.5:
                    out.append((since + 0.2, e, place))
                if place.scrolled:  # what comes before that isn't a video
                    page = Place(self._cells(place.pane.rect), place.pane)
                e = since - 0.25
        out.reverse()
        for k in range(len(out) - 1, 0, -1):  # windows opening and closing on a desktop are one story
            (s, _, one), (_, e, two) = out[k - 1:k + 1]
            if not one.video and not two.video and one.box == two.box and not any(s < h.start < e for h in rec.holds):
                out[k - 1:k + 1] = [(s, e, two)]
        long = max(LONGEST, sum(e - s for s, e, _ in out) / BOARDS)
        pieces = []
        for s, e, place in out:
            n = math.ceil((e - s) / long - 0.1) or 1
            pieces += [(s + (e - s) * k / n, s + (e - s) * (k + 1) / n, place) for k in range(n)]
        return pieces

    # ------------------------------------------------------------------ windows the user moves
    def _keep_up(self) -> None:
        """Tell the recorder which window to keep an eye on: the one the AI chose, or the one the video plays in."""
        if self.recorder is not None:
            place = self.place if self.place and self.place.video else None
            self.recorder.follow = self.window or (place.pane.hwnd if place and place.pane else 0)

    def _followed(self) -> set[int] | None:
        """The windows whose moves matter: the one the AI chose, or those it has seen a video in. None = any, until then."""
        if self.region:
            return set()
        if self.window:
            return {self.window}
        return {p.pane.hwnd for p, _ in self.videos if p.pane} or None

    def _shifts(self, a: float, z: float) -> list[tuple[float, float, int, str]]:
        """When the user moved or resized a window that matters, between a and z: (from, to, window, what). The margins hold
        the looks that may already, or still, show it on its way."""
        rec, which = self.recorder, self._followed()
        if which is not None and not which:
            return []
        layouts = [x for x in list(rec.layouts) if x.at >= a - 30]
        steps: dict[int, list[tuple[float, Box, Box]]] = {}
        for before, x in zip(layouts, layouts[1:]):
            was = {p.hwnd: p.rect for p in before.panes}
            for p in x.panes:
                if p.kind == "app" and (which is None or p.hwnd in which) and was.get(p.hwnd, p.rect) != p.rect:
                    steps.setdefault(p.hwnd, []).append((x.at, was[p.hwnd], p.rect))
        out = []
        for hwnd, done in steps.items():
            group = [done[0]]
            for step in [*done[1:], None]:
                if step is not None and step[0] - group[-1][0] <= SHIFT_BEFORE + SHIFT_AFTER:
                    group.append(step)
                    continue
                start, end = group[0][0] - SHIFT_BEFORE, group[-1][0] + SHIFT_AFTER
                if end > a and start < z:
                    out.append((start, end, hwnd, self._what(group[0][1], group[-1][2])))
                group = [step]
        return sorted(out)

    def _what(self, old: Box, new: Box) -> str:
        mon = self.recorder.monitor
        full = (0, 0, mon.width, mon.height)
        if new == full != old:
            return "went full screen"
        if old == full != new:
            return "left full screen"
        return "resized" if (old[2] - old[0], old[3] - old[1]) != (new[2] - new[0], new[3] - new[1]) else "moved"

    def _shift_note(self, start: float, end: float, hwnd: int, what: str) -> str:
        video = self.place.pane.hwnd if self.place and self.place.video and self.place.pane else 0
        whose = "the window you watch" if hwnd == self.window else "the video's window" if hwnd == video else "a window"
        if "full screen" in what:
            return f"({whose[0].upper()}{whose[1:]} {what}.)"
        return f"(The user {what} {whose}; the {end - start:.1f} s in which it was on its way aren't shown.)"

    # ------------------------------------------------------------------ sound
    def _ear(self, a: float) -> tuple[Listener | None, bool]:
        """(who heard what played since a, was it only the app that is watched?) If not, it was everything the PC plays."""
        app, pc = self.app_sound, self.pc_sound
        if app is not None and app.since and app.since <= a + 0.5:
            return app, True
        return (pc if pc is not None and pc.since else None), False

    def _sounds(self, a: float, z: float) -> np.ndarray:
        """The moments with any sound. Where nothing was measured, there may have been one."""
        ear, _ = self._ear(a)
        return np.zeros(0) if ear is None else np.r_[np.arange(a, min(z, ear.since), 0.5), ear.loud(a, z)]

    def _quiet(self, a: float, z: float) -> bool:
        ear, _ = self._ear(a)
        return ear is None or not len(ear.loud(a, z))

    def _listen_early(self) -> None:
        """Begin to listen to the window in which most is moving, so that the sound of a video is there from its start."""
        rec = self.recorder
        layout = rec.layout(INF)
        _, change = rec.tape.changes(self.seen)
        owner = np.where(self._others(layout), layout.owners(rec.tape.shape, rec.cell), -1)
        moved = [int(((change >= NOISE) & (owner == i)).sum()) if len(change) else 0 for i in range(len(layout.panes))]
        if any(moved):
            self._listen_to(layout.panes[int(np.argmax(moved))])

    def _listen_to(self, pane: Pane | None) -> None:
        if pane is None or self.pc_sound is None:
            return
        pid = app_pid(pane.hwnd)
        if pid and (self.app_sound is None or self.app_sound.pid != pid):
            if self.app_sound is not None:
                self.app_sound.stop()
            self.app_sound = Listener(pid)
            self.app_sound.start()

    # ------------------------------------------------------------------ telling
    def _name(self, pane: Pane) -> str:
        title = win32.window_text(pane.hwnd)
        process = win32.process_name(pane.pid)
        return f'"{title}" ({process}) #{pane.hwnd}' if title else f"{process} #{pane.hwnd}"

    def _report(self, why: str, frames: int, note: str) -> Result:
        rec = self.recorder
        oldest, newest = rec.tape.span()
        a, z = max(self.seen, oldest), newest - (0 if why == "left" else SAFETY)
        lines: list[str] = []
        if a > self.seen + 0.5 and self.seen:
            lines.append(f"(You took so long that {a - self.seen:.0f} s in between are no longer in memory.)")
        for hold in list(rec.holds):
            end = INF if hold.end is None else hold.end
            if hold.end is not None and self.seen < end <= z + SAFETY:
                lines.append(f"(Nothing was watched for {end - hold.start:.0f} s: {_HELD[hold.why]}.)")
        parts: list[Part] = []
        video, ran = False, self.clock.running
        self.shifted = self._shifts(a, z) if z > a else []
        notes = sorted((e, s, hwnd, what) for s, e, hwnd, what in self.shifted if a < e <= z)
        if z > a:
            for s, e, place in self._stretches(a, z):
                while notes and notes[0][0] <= s + 0.05:
                    end, start, hwnd, what = notes.pop(0)
                    parts.append(Part([self._shift_note(start, end, hwnd, what)], None))
                part = self._video(s, e, place, frames) if place.video else self._screen(s, e, place, frames)
                video = place.video and bool(self.clock.parts)
                if part:
                    parts.append(part)
            parts += [Part([self._shift_note(start, end, hwnd, what)], None) for end, start, hwnd, what in notes]
            self.seen = z
        if self.clock.running and self.clock.upto < z:  # nothing has moved in the video. Is there still sound?
            place = self._present(self.place, z)
            if place is not None:
                self._follow(self.clock.upto, z, place)
                story = self.stories.get((self.clock.key, self.clock.run_at(z)))
                if story:
                    story.length = max(story.length, self.clock.at(z))
            else:
                self.clock.halt()  # the window is gone
        if self.place and self.place.pane and self.clock.parts:  # what played while the user moved its window wasn't seen
            for s, e, hwnd, _ in self.shifted:
                story = self.stories.get((self.clock.key, self.clock.run_at(s)))
                if a < e <= z and hwnd == self.place.pane.hwnd and story is not None:
                    story.unseen += max(0.0, self.clock.at(e) - self.clock.at(s))
        self._keep_up()
        video = video or ran and not self.clock.running
        for part in parts:
            lines += part.lines
        images = [p.image for p in parts if p.image]
        if len(images) > 1:
            lines.append(f"({len(images)} images, oldest first, one for each stretch above.)")
        if video and self.place.pane:
            self.mentioned.add(self.place.pane.hwnd)
            for pane in self.others[:2]:
                if pane.hwnd not in self.mentioned:
                    self.mentioned.add(pane.hwnd)
                    lines.append(f'Something moves in {self._name(pane)} too. If the user means that one, call watch(window="#{pane.hwnd}").')
        if why == "resting" and video and self.clock.running:
            why = "playing"  # the video stands still, but by now the AI looks at something else that goes on
        lines.append(self._outlook(why, video, bool(parts)))
        if note:
            lines.append(note)
        return Result("\n".join(line for line in lines if line), images=images)

    def _outlook(self, why: str, video: bool, something: bool) -> str:
        """Where things stand, and what to do next."""
        at = f" at {stamp(self.clock.at(self.seen))}" if self.clock.parts else ""
        if why == "stop":
            return ""
        if why == "left":
            return f"Then {_HELD[self.recorder.holds[-1].why]}, so you can't see anything at the moment."
        if why == "quiet":
            black = self._black()
            if at and self.clock.running:
                return f"Nothing has moved for {QUIET_WAIT:.0f} s, but there is still sound. Call watch again."
            if at:
                return (f"Nothing has moved for {QUIET_WAIT:.0f} s; the video stands still{at}. If it is over, call watch(stop=true) and "
                        f"give your verdict. If it is only paused, call watch again. {black}").rstrip()
            return (f"Nothing has moved for {QUIET_WAIT:.0f} s. You are still watching: tell the user once that you are ready, and call "
                    f"watch again. {black}").rstrip()
        if why == "resting" and video:
            return (f"The picture has come to rest{at} (a pause, or the end). Say what you think of it so far, then call watch again to "
                    "see what comes next, or watch(stop=true) if it is over.")
        if why == "resting":
            return "Nothing moves at the moment. Call watch again to keep looking."
        if not something:
            return "Hardly anything has changed since then. Call watch again."
        return f"It goes on ({time.perf_counter() - self.seen:.1f} s ahead of you). React in a sentence, then call watch again."

    def _black(self) -> str:
        """Windows hands out protected video, and games in exclusive full screen, as a black picture. Explain that."""
        rec = self.recorder
        layout = rec.layout(INF)
        which = self.window or win32.h(win32.GetForegroundWindow())  # watching one window, nothing is said about another
        pane = next((i for i, p in enumerate(layout.panes) if p.hwnd == which and p.kind == "app"), None)
        _, _, cells = rec.tape.looks(rec.tape.span()[1])
        if pane is None or not len(cells):
            return ""
        mine = layout.owners(rec.tape.shape, rec.cell) == pane
        if (mine.sum() < MIN_AREA if self.window else mine.mean() < 0.15) or (cells[-1][mine].max(1) <= 3).mean() < 0.6:
            return ""
        return (f"{self._name(layout.panes[pane])} is mostly black. If the user sees a picture there, Windows doesn't let other programs "
                "see it: protected video (Netflix and the like), or a game in exclusive full screen - switching that to borderless "
                "window helps.")

    def _looks(self, a: float, z: float, place: Place, context: bool = False) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """(times, change, cells) of the place, without what other windows do in front of it.

        context = also a little of what came before and after, if it can be compared: a cut is judged by what is around it.
        """
        rec = self.recorder
        layout = rec.layout(z)
        l, top, r, b = place.box
        if context:
            a = max(a - 1.0, min(a, place.since))
            z += SAFETY if rec.layout(z + SAFETY + 0.25) is layout else 0.0
        t, change, cells = rec.tape.looks(a, z)
        change, cells = change[:, top:b, l:r], cells[:, top:b, l:r]
        if place.pane is not None and len(t):
            owner = layout.owners(rec.tape.shape, rec.cell)[top:b, l:r]
            mine = next((i for i, p in enumerate(layout.panes) if p.hwnd == place.pane.hwnd), None)
            if mine is not None and not (owner == mine).all():
                change = np.where(owner == mine, change, 0)
        return t, change, cells

    def _new_clock(self) -> Clock:
        self._keys += 1
        return Clock(self._keys)

    def _follow(self, a: float, z: float, place: Place) -> None:
        """Let the clock of this video take in what the picture did from a to z."""
        rec, last = self.recorder, self.place
        mine = [(p, c) for p, c in self.videos if (p.pane and p.pane.hwnd) == (place.pane and place.pane.hwnd)]
        before, old = next(((p, c) for p, c in mine[::-1] if p.frame == place.frame), mine[-1] if mine else (None, None))
        again = next((c for p, c in mine[::-1] if place.same_video(p)), None)
        if old is None:
            self.clock = self._new_clock()
        elif before.frame == place.frame or place.frame is None and last is before and not before.sure:
            self.clock = old
        elif before.pane is not None and before.pane != place.pane:
            self.clock = old  # the user moved or resized its window: the video in it goes on
        else:  # the same video in another size or place, or something else in the same window
            self.clock = again or Clock(old.key)
        clock, fresh = self.clock, old is not None and self.clock is not old and again is None
        # It may have begun before it could be recognised as a video, or have played on while the AI looked at another window.
        # But before `since` its window lay elsewhere: what was in this place then has nothing to do with it.
        a = max(place.since, min(a, max(rec.tape.span()[0], place.since + 0.2, clock.upto)))
        self.place = place
        self._listen_to(place.pane)
        l, top, r, b = place.box
        t, change, cells = self._looks(a, z, place)
        shifts = [(s, e) for s, e, hwnd, _ in self.shifted if place.pane and hwnd == place.pane.hwnd]
        if shifts and len(t):  # while its window was dragged, the picture moved as a whole: that says nothing about the video
            keep = np.all([(t < s) | (t > e) for s, e in shifts], axis=0)
            t, change, cells = t[keep], change[keep], cells[keep]

        def jumped(stopped: float, now: float) -> bool:
            """Is it another picture than the one at which it stopped?"""
            _, _, seen = rec.tape.looks(max(stopped - 0.05, place.since + 0.2), now + 0.12)
            if not len(seen):
                return False
            here = len(seen) > 1 and stopped >= place.since + 0.2  # it stopped in this place, and that is still on the tape
            was = _small(seen[0][top:b, l:r]) if here else clock.still
            return was is not None and _another_picture(was, _small(seen[-1][top:b, l:r]))

        def went_on(end: float) -> bool:
            """Did the video play on behind the user dragging its window? Then it moves as soon as the window lies still (a
            player that stood still while dragged catches up). Yes, as long as that can't be told yet."""
            if z < end + 0.5:
                return True
            there = self._present(place, end + 0.25)  # where it was right after that
            if there is None:
                return False
            _, moved, _ = self._looks(end, end + 0.5, there)
            return bool(((moved >= NOISE).sum((1, 2)) >= MIN_CELLS).any())

        def signs(x: float, y: float) -> np.ndarray:
            """The moments with sound, and those in which the user dragged the window of a video that played on behind it."""
            heard = self._sounds(x, y)
            if not clock.running:  # a video that had been paused before its window was moved didn't go on
                return heard
            dragged = [np.arange(max(x, s), min(y, e), 0.1) for s, e in shifts if s < y and e > x and went_on(e)]
            return np.sort(np.concatenate([heard, *dragged])) if dragged else heard

        clock.advance(t, (change >= NOISE).sum((1, 2)) >= MIN_CELLS, signs, jumped)
        if len(cells):
            clock.still = _small(cells[-1])
        if fresh and old.parts and clock.parts and abs(old.parts[0][0] - clock.parts[0][0]) > 0.5:  # not the same, better framed
            if before.sure:
                clock.key = self._new_clock().key  # another video; the story of the first one stays
            else:  # it was something like a page being scrolled
                self.videos = [(p, c) for p, c in self.videos if c is not old]
                self.stories = {key: story for key, story in self.stories.items() if key[0] != old.key}
        elif fresh:
            self.videos = [(p, c) for p, c in self.videos if c is not old]
        self.videos = [(p, c) for p, c in self.videos if c is not clock] + [(place, clock)]

    def _video(self, a: float, z: float, place: Place, most: int) -> Part | None:
        rec = self.recorder
        self._follow(a, z, place)
        t, change, cells = self._looks(a, z, place, context=True)
        moving = (change >= NOISE).sum((1, 2)) >= MIN_CELLS
        clock = self.clock
        moves = t[moving & (t > a) & (t <= z)]
        if clock.parts:  # what moved before the video began to play, like its first picture coming up, is no part of it
            moves = moves[moves >= clock.parts[0][0] - 0.05]
        if not len(moves):
            return None
        # Long standstills before and after are not worth a picture.
        a = a if moves[0] - a < 1.0 else float(moves[0]) - 0.1
        z = z if z - moves[-1] < 1.0 else float(moves[-1]) + 0.1

        def just_paused(e: Edit) -> bool:
            """The player's bar came up, and since then nothing moves and nothing sounds."""
            after = t > e.end + 0.35
            return after.sum() >= 4 and not moving[after].any() and self._quiet(e.end + 0.15, float(t[-1]))

        ends = [end for _, end, hwnd, _ in self.shifted if place.pane and hwnd == place.pane.hwnd]

        def caught_up(e: Edit) -> bool:
            """Some players stand still while their window is dragged, then jump to where the video has got to: no cut."""
            return any(-SHIFT_AFTER <= e.start - end <= 3.0 and not moving[(t > end) & (t < e.start - 0.01)].any() for end in ends)

        edits = [e for e in footage.find_edits(t, change, cells) if a < e.at <= z and clock.playing(e.at)
                 and not clock.by_user(e.start, e.end) and not just_paused(e) and not caught_up(e)]
        shots = footage.find_shots(a, z, edits, t, change)
        times = self._there(place.pane, rec.tape.times(a - 0.2, z))
        before = self.shown[1] if self.shown and self.shown[0] == place.box else None
        picks = footage.choose(shots, edits, times, t, cells, most, before) if len(times) else []
        if not picks and len(times) and before is None:
            picks = [Pick(len(times) - 1, "")]
        if clock.at(z) - clock.at(a) < 0.3 and (not picks or before is not None and footage.news(
                before, _look_at(t, cells, times[picks[-1].index])) < 0.3):
            return None  # the video stands still; that was only the player's buttons
        ear, own = self._ear(max(a, float(moves[0]) - 0.1))
        heard, whose, level = ear.heard(a, z) if ear else None, "" if own else " (of the whole PC)", None
        if own and not ear.sounded and self.pc_sound is not None:  # perhaps the user has music on
            others = self.pc_sound.heard(a, z)
            if not others.silent:
                heard, whose = others, " (none from this app itself; this is what else the PC plays)"
        mine = heard if ear and (not own or ear.sounded) else None  # does it have anything to do with the video?
        if mine is not None and not mine.silent:
            level = self.level[1] if self.level and self.level[0] == own else None
            self.level = own, mine.average
        if place.pane:
            self.watched[place.pane.hwnd] = self.watched.get(place.pane.hwnd, 0.0) + z - a
        self._remember_story(a, z, edits, mine, self._name(place.pane) if place.pane else "this part of the screen")

        span = f"{stamp(clock.at(a))}-{stamp(clock.at(z))}"
        lines = [f"LIVE {span}" + self._where(place, picks)]
        if picks:
            lines.append(tell_shots(shots, edits, clock))
        else:
            lines.append("Looks the same as in your last picture (hardly any movement).")
        lines.append(tell_sound(heard, edits if mine is not None else [], clock, level, whose))
        return Part(lines, self._board(place, picks, times, t, cells, lambda x, d: stamp(clock.at(x), d)))

    def _screen(self, a: float, z: float, place: Place, most: int) -> Part | None:
        """Nothing plays: show what the screen (or the window) looks like when something in it changed."""
        rec, eng = self.recorder, self.engine
        t, change, cells = rec.tape.looks(a - 0.1, z)
        l, top, r, b = place.box
        layout = rec.layout(z)
        others = self._others(layout)[top:b, l:r]
        change, cells = np.where(others, change[:, top:b, l:r], 0), np.where(others[..., None], cells[:, top:b, l:r], 0)
        touched = (change[t > a] >= NOISE).any(0)
        times = self._there(place.pane, rec.tape.times(a, z))
        if not touched.any() or not len(times):
            return None
        before = self.shown[1] if self.shown and self.shown[0] == place.box else None
        shot = Shot(a, z, 0.0, False)
        picks = footage.choose([shot], [], times, t, cells, min(most, 4), before)
        last = _look_at(t, cells, times[-1])
        known = _look_at(t, cells, times[picks[-1].index]) if picks else before
        if known is None or footage.news(known, last) > 0.0015:
            picks = [p for p in picks if p.index != len(times) - 1][-3:] + [Pick(len(times) - 1, "")]
        if not picks:
            return None
        clock = lambda x, d=0: time.strftime("%H:%M:%S", time.localtime(self.wall + x))  # noqa: E731
        owner = layout.owners(rec.tape.shape, rec.cell)[top:b, l:r]
        names = [self._name(layout.panes[i]) for i in np.unique(owner[touched]) if i >= 0][:3]
        what = "this window" if place.pane else "the whole screen" if place.box[2:] == rec.tape.shape[::-1] else "this part"
        lines = [f"SCREEN {clock(a)}-{clock(z)}: nothing plays like a video, but something changed in {', '.join(names) or 'the picture'}. "
                 f"The image shows {what}; the arrow is the mouse pointer."]
        # Watching one window, the AI is told only what that window did: other windows' titles are none of its business.
        evs = [e for e in eng.events.since(self.events) if e["kind"] != "user" and (not self.window or e["hwnd"] == self.window)]
        self.events = eng.events.last_seq
        if evs:
            lines += ["  " + line for line in eng.events.render(evs, base=None, limit=6)]
        return Part(lines, self._board(place, picks, times, t, cells, clock))

    def _where(self, place: Place, picks: list[Pick]) -> str:
        """Said once for every place: what the pictures show."""
        key = (place.box, place.pane and place.pane.hwnd)
        if key == self.told or not picks:
            return ":"
        before, self.told = self.told, key
        l, t, r, b = self._pixels(place)
        view = self.engine.view()
        vl, vt = view.to_view(view.monitor.left + l, view.monitor.top + t)
        size = f"{round((r - l) * view.scale)}x{round((b - t) * view.scale)} at {vl},{vt} of the screenshot"
        of = f" in {self._name(place.pane)}" if place.pane else ""
        what = "only the video" if place.frame else "the whole window"
        other = (f' This is another window than before. If the user means that one, call watch(window="#{before[1]}") to stay with it.'
                 if before and before[1] and before[1] != key[1] else "")
        return (f": playing{of}. The storyboard shows {what} ({size}), in order, each picture with its time in the video; an orange "
                f"time marks the first picture of a new shot. In the text, | is a hard cut.{other}")

    def _remember_story(self, a: float, z: float, edits: list[Edit], heard: Heard | None, where: str) -> None:
        clock = self.clock
        beats = marks(heard)
        story = self.stories.setdefault((clock.key, clock.run_at(z)), Story(where=where))
        for e in edits:
            off = off_beat(e.at, beats) if beats and e.kind in ("cut", "transition") else None
            at = clock.at(e.at)
            mine = self.stories.setdefault((clock.key, clock.run_at(e.at)), Story(where=where))
            mine.edits.append((at, at, e.kind, off) if e.kind == "cut" else (clock.at(e.start), clock.at(e.end), e.kind, off))
        story.length = max(story.length, clock.at(z))
        if heard is not None and heard.tempo:
            story.tempos.append(heard.tempo)
        timed = sum(1 for e in edits if e.kind in ("cut", "transition"))
        if beats and timed:
            story.chances.append((timed, share_near(beats, a, z)))

    # ------------------------------------------------------------------ pictures
    def _pixels(self, place: Place) -> Box:
        """What the pictures show, in pixels from the monitor's top left corner."""
        mon = self.recorder.monitor
        l, t, r, b = place.frame or (place.pane.rect if place.pane else (0, 0, mon.width, mon.height))
        return l, t, max(l + 16, r), max(t + 16, b)

    def _board(self, place: Place, picks: list[Pick], times: np.ndarray, t: np.ndarray, cells: np.ndarray,
               label) -> tuple[bytes, str] | None:
        if not picks:
            return None
        rec = self.recorder
        crop = tuple(v // rec.shrink for v in self._pixels(place))
        pictures, labels, marked, pointers = [], [], [], []
        close = min(np.diff([times[p.index] for p in picks]), default=1.0) < 0.1
        for p in picks:
            try:
                picture, (x, y) = rec.tape.picture(float(times[p.index]))
            except KeyError:  # pushed out of memory in this very moment
                continue
            picture = picture.crop(crop)
            pictures.append(self._alone(picture, float(times[p.index]), crop, rec.shrink, BLEED) if self.window else picture)
            pointers.append((x - crop[0], y - crop[1]))
            text = label(float(times[p.index]), 2 if close else 1)
            labels.append(f"{text} {p.note}" if p.note not in ("", "cut") else text)
            marked.append(p.note == "cut")
        if not pictures:
            return None
        self.shown = place.box, _look_at(t, cells, times[picks[-1].index])
        pointer = None if place.video else capture.draw_cursor
        return capture.encode(footage.storyboard(pictures, labels, marked, capture.font, pointers, pointer), "jpeg", 82)

    def _alone(self, picture: Image.Image, t: float, crop: Box, per: int, bleed: int = 0) -> Image.Image:
        """Black out whatever in this picture isn't the window the AI chose to watch: what lay on top of it at t, and around
        it. That window is all it asked to see. crop = where the picture lies (in its own pixels; per = monitor pixels in one).
        bleed = how many pixels of the picture a colour may have smeared past its edge (a kept picture is a JPEG): the black
        reaches that far over the watched window's own edge and past the edges of what lies on it, so no line of them shows."""
        rec = self.recorder
        mask = Image.new("L", picture.size, 0)
        draw = ImageDraw.Draw(mask)

        def paint(rect: Box, fill: int) -> None:
            if fill:  # the watched window: only the pixels that are wholly of it, less the edge another colour smeared into
                l, top, r, b = -(-rect[0] // per) + bleed, -(-rect[1] // per) + bleed, rect[2] // per - bleed, rect[3] // per - bleed
            else:  # what lies on it: every pixel that it touches, and the edge it smeared into
                l, top, r, b = rect[0] // per - bleed, rect[1] // per - bleed, -(-rect[2] // per) + bleed, -(-rect[3] // per) + bleed
            if r > l and b > top:
                draw.rectangle([l - crop[0], top - crop[1], r - crop[0] - 1, b - crop[1] - 1], fill=fill)

        layouts = [rec.layout(t), rec.layout(t + 0.25)]  # other windows are only looked at every 0.2 s: one may come sooner
        for k, layout in enumerate(layouts):
            mine = next((i for i, p in enumerate(layout.panes) if p.hwnd == self.window), None)
            if mine is None:
                continue
            if k == 0:
                paint(layout.panes[mine].rect, 255)
            for pane in layout.panes[:mine]:  # in front of it
                paint(pane.rect, 0)
        return Image.composite(picture, Image.new(picture.mode, picture.size), mask)

    def _replay(self, first: float, last: float, frames: int) -> Result:
        """Look again at a stretch of the video, in as many pictures as fit."""
        if not self.active or not self.clock.parts or self.place is None:
            raise ToolFailure("There is nothing to look at again yet: call watch() first, while something plays.")
        with self._answering():
            rec, clock = self.recorder, self.clock
            first = max(0.0, first if first >= 0 else last - 2)
            last = max(first + 0.2, last if last >= 0 else first + 2)
            a, z = clock.real(first), clock.real(last)
            z = min(self.seen if z is None else z, rec.tape.span()[1] - SAFETY)
            times = rec.tape.times(a, z) if a is not None else np.zeros(0)
            if not len(times):
                kept = rec.tape.times(0, self.seen)
                since = f" Still there: {stamp(clock.at(kept[0]))}-{stamp(clock.at(self.seen))}." if len(kept) else ""
                raise ToolFailure(f"{stamp(first)}-{stamp(last)} is not in memory (it holds about the last minute).{since}")
            place = self.place if self.place.pane is None or rec.settled(z, self.place.pane.hwnd) <= a + 0.5 else self._place(a, z)
            t, change, cells = self._looks(a, z, place, context=True)
            edits = [e for e in footage.find_edits(t, change, cells) if a - 0.05 <= e.at <= z + 0.05 and clock.playing(e.at)]
            some = np.unique(np.linspace(0, len(times) - 1, min(frames, len(times))).round().astype(int))
            firsts = [next((int(i) for i in some if times[i] >= e.end - 0.02), -1) for e in edits if e.kind != "flash"]
            picks = [Pick(int(i), "cut" if int(i) in firsts else "") for i in some]
            shown = self.shown
            image = self._board(place, picks, times, t, cells, lambda x, d: stamp(clock.at(x), 2))
            self.shown = shown
            words = ", ".join(f"{e.kind} at {stamp(clock.at(e.at), 2)}" if e.kind == "cut" else
                              f"{e.name} {stamp(clock.at(e.start), 2)}-{stamp(clock.at(e.end), 2)}" for e in edits)
            text = (f"AGAIN {stamp(clock.at(a), 2)}-{stamp(clock.at(z), 2)}, {len(picks)} of the {len(times)} pictures kept from it "
                    f"(about 10 a second): {words or 'no cut'}. The live video went on meanwhile; call watch to catch up.")
            return Result(text, images=[image] if image else [])

    # ------------------------------------------------------------------ talking back
    def _caption(self, say: str) -> str:
        say = " ".join(say.split())
        if not say:
            return ""
        overlay = self.engine.overlay
        if overlay is None:
            return "(The caption wasn't shown: the on-screen indicator is switched off.)"
        mon = self.engine.view().monitor
        overlay.say(say[:240], mon.left, mon.top)
        return ""


_HELD = {"paused": "the user paused you", "other_desktop": "the user was on another desktop", "task_view": "Task View was open",
         "locked": "Windows showed a protected screen (a UAC prompt or the lock screen)"}


def _look_at(t: np.ndarray, cells: np.ndarray, when: float) -> np.ndarray:
    """The cells of the look at which a picture was kept."""
    return cells[min(len(t) - 1, int(np.searchsorted(t, when - 1e-6)))]


def _small(cells: np.ndarray) -> np.ndarray:
    """A picture of 16x9 whatever the size of the video on the screen."""
    return np.asarray(Image.fromarray(cells).resize((16, 9), Image.BOX))


def _another_picture(a: np.ndarray, b: np.ndarray) -> bool:
    """Is this a different scene (as opposed to the same one, perhaps dimmed or with the player's buttons on top)?"""
    x, y = a.mean(2).ravel(), b.mean(2).ravel()
    if min(x.std(), y.std()) < 3:
        return abs(float(x.mean() - y.mean())) > 30 or max(x.std(), y.std()) > 12
    return float(np.corrcoef(x, y)[0, 1]) < 0.7
