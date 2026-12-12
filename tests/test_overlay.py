"""The sign on the screen, painted into a picture in memory instead of a window."""

import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from ycomputer_use import activity as amod
from ycomputer_use import overlay as omod
from ycomputer_use.activity import Activity
from ycomputer_use.capture import Monitor
from ycomputer_use.config import load
from ycomputer_use.overlay import COLORS, Overlay, glow
from ycomputer_use.tools import BY_NAME, Dispatcher

LEFT = Monitor(1, 0, 0, 1280, 720, True)
RIGHT = Monitor(2, 1280, 0, 1920, 1080, False)
RED, ORANGE, DARK = (224, 64, 72), (255, 140, 32), (24, 30, 40)


class Guard:
    user_paused = acting = False
    acted_at = 0.0
    watching: list = []

    def __init__(self):
        self.activity = Activity()

    def desktop_active(self):
        return True


def paint(overlay, monitors):
    """The sign as the window shows it: its colours (premultiplied, as the window is handed them) and how solid it is."""
    w, h = max(m.left + m.width for m in monitors), max(m.top + m.height for m in monitors)
    px = overlay._render(w, h, monitors).astype(int)
    return px[..., 2::-1], px[..., 3]


def box(mask):
    """The box around everything in mask, or None."""
    ys, xs = np.nonzero(mask)
    return (int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1) if len(xs) else None


def where(rgb, color):
    return box((rgb == color).all(2))


@pytest.fixture
def overlay():
    sign = Overlay(Guard(), "acting", "ctrl+alt+p")
    sign.state, sign._watched = "watching", [RIGHT]
    return sign


def test_only_the_watched_monitor_glows(overlay):
    rgb, alpha = paint(overlay, [LEFT, RIGHT])
    assert not alpha[:, :1280].any()  # not a pixel on the other monitor
    across = alpha[540, 1280:]  # a line through the middle of the watched one
    assert across[0] == across[-1] == across.max() > 80  # brightest right at its edges
    assert not alpha[60:-60, 1280 + 60:-60].any()  # and nothing at all in the way of what the user looks at


def test_the_glow_fades_out_smoothly_from_the_edges(overlay):
    overlay.state = "acting"
    rgb, alpha = paint(overlay, [LEFT])
    inward = alpha[360, :640]  # from the left edge to the middle of the screen
    assert inward[0] > 150 and (np.diff(inward) <= 0).all()  # never brighter further in, so no line anywhere
    assert inward[30] < inward[0] / 4 and not inward[72:].any()  # soon faint, and gone within a tenth of the screen
    edge = rgb[360, 0] * 255 / alpha[360, 0]
    assert np.abs(edge - ORANGE).max() <= 3  # in the colour of what the agent is doing
    assert alpha[12, 12] > alpha[12, 150] and alpha[12, 12] > alpha[360, 12]  # the corners bloom a little
    assert alpha[0, 640] == 255  # (the middle of the top edge holds the label)


def test_watching_glows_fainter_and_narrower_than_acting(overlay):
    faint = paint(overlay, [RIGHT])[1][540, 1280:]
    overlay.state = "acting"
    strong = paint(overlay, [RIGHT])[1][540, 1280:]
    assert faint.max() < strong.max() * 0.7 and np.count_nonzero(faint) < np.count_nonzero(strong) * 0.7


def test_the_label_hangs_from_the_top_edge_of_the_watched_monitor(overlay):
    rgb, alpha = paint(overlay, [LEFT, RIGHT])
    l, t, r, b = box(alpha == 255)  # the only solid thing on the screen
    assert t == 0 and abs((l + r) / 2 - (1280 + 960)) <= 1 and 20 < b < 40
    assert (rgb[t:b, l:r] == RED).all(2).mean() > 0.5  # a red tab, with the words on it


def test_every_pixel_is_premultiplied(overlay):
    """What UpdateLayeredWindow needs: no colour stronger than its own pixel's alpha, or Windows paints garbage."""
    overlay.say("Nice cut, right on the beat.", RIGHT.left, RIGHT.top)
    for state in ("watching", "acting", "paused", "idle"):
        overlay.state = state
        rgb, alpha = paint(overlay, [LEFT, RIGHT])
        assert (rgb <= alpha[..., None]).all(), state


def test_a_caption_alone_comes_without_a_glow(overlay):
    overlay.state = "hidden"
    overlay.say("Done, that looked good.", 5, 5)
    rgb, alpha = paint(overlay, [LEFT])
    assert box(alpha > 0) == where(rgb, DARK) and (alpha[alpha > 0] == 255).all()


def test_a_tiny_screen_still_works():
    block = np.zeros((6, 10, 4), np.uint8)
    glow(block, COLORS["acting"], 50, 0.8)
    alpha = block[..., 3]
    assert (alpha == alpha[::-1]).all() and (alpha == alpha[:, ::-1]).all() and alpha.max() == round(0.8 * 255)


def test_the_caption_is_on_the_monitor_it_is_meant_for(overlay):
    overlay.say("Nice cut, right on the beat.", RIGHT.left, RIGHT.top)
    l, t, r, b = where(paint(overlay, [LEFT, RIGHT])[0], DARK)
    assert abs((l + r) / 2 - (1280 + 960)) <= 1 and 900 < t < b < 1060
    overlay.say("And this one is for the other monitor.", 5, 5)
    l, t, r, b = where(paint(overlay, [LEFT, RIGHT])[0], DARK)
    assert 0 < l < r < 1280 and t > 600


def test_a_long_caption_is_wrapped_and_a_big_screen_gets_bigger_letters(overlay):
    overlay.say("word " * 48, RIGHT.left, RIGHT.top)
    l, t, r, b = where(paint(overlay, [LEFT, RIGHT])[0], DARK)
    assert r - l < 1200 and b - t > 60
    big = Monitor(1, 0, 0, 3840, 2160, True)
    overlay._watched = [big]
    overlay.say("word", 0, 0)
    small_screen = where(paint(overlay, [LEFT])[0], DARK)
    big_screen = where(paint(overlay, [big])[0], DARK)
    assert big_screen[3] - big_screen[1] > 1.8 * (small_screen[3] - small_screen[1])


def test_what_the_sign_says(overlay):
    overlay._since = time.monotonic()
    assert "watching this screen live" in overlay._label() and "CTRL+ALT+P" in overlay._label()
    overlay._since -= 60
    assert overlay._label() == "AI is watching"


def test_which_sign_is_shown(overlay):
    guard = overlay.guard = Guard()
    overlay._watched = []
    assert overlay._wanted() == "hidden"
    overlay._watched = [LEFT]
    assert overlay._wanted() == "watching"
    guard.user_paused = True
    assert overlay._wanted() == "paused"
    guard.desktop_active = lambda: False  # the user is on another desktop: nothing is shown there
    assert overlay._wanted() == "hidden"


class Session:
    """An AI at work, on a clock that only the test moves. The sign looks every 120 ms, as its timer does."""

    def __init__(self, monkeypatch):
        self.now = 1000.0
        clock = SimpleNamespace(monotonic=lambda: self.now, time=lambda: self.now)
        monkeypatch.setattr(omod, "time", clock)
        monkeypatch.setattr(amod, "time", clock)
        self.guard = Guard()
        self.sign = Overlay(self.guard, "active", "")

    def wait(self, seconds):
        """Let time pass (the AI thinks, or is finished). Returns the signs that were shown meanwhile, in order."""
        shown, end = [], self.now + seconds - 0.001
        while self.now < end:
            self.now += 0.12
            self.sign._watched = list(self.guard.watching)
            sign = self.sign._wanted()
            if shown[-1:] != [sign]:
                shown.append(sign)
        return shown

    def begin(self, tool):
        self.guard.acting = int(not BY_NAME[tool].read_only)
        return self.guard.activity.start(tool, {})

    def end(self, item):
        if self.guard.acting:
            self.guard.acting, self.guard.acted_at = 0, self.now
        self.guard.activity.finish(item, "ok")

    def call(self, tool, seconds=0.5):
        item = self.begin(tool)
        shown = self.wait(seconds)
        self.end(item)
        return shown


@pytest.fixture
def ai(monkeypatch):
    return Session(monkeypatch)


def test_the_glow_stays_on_while_the_ai_thinks_about_its_next_step(ai):
    # It used to go off 1.2 s after every step, so it flickered through the whole task.
    assert ai.wait(5) == ["hidden"]
    for step in ("click", "type_text", "click"):
        assert ai.call(step) == ["acting"]
        assert ai.wait(59) == ["acting"]  # the longest break measured in real use was 58.8 s
    assert ai.wait(3) == ["acting", "hidden"]  # no step for a minute: it is finished


def test_how_long_it_stays_on_can_be_set(ai):
    assert load([]).overlay_seconds == 60 and load(["--overlay-seconds", "5"]).overlay_seconds == 5
    ai.sign.hold = 5
    ai.call("click")
    assert ai.wait(4.5) == ["acting"] and ai.wait(1) == ["acting", "hidden"]


def test_looking_at_the_screen_keeps_it_on_but_does_not_turn_it_on(ai):
    assert ai.call("get_ui") == ["hidden"] and ai.wait(5) == ["hidden"]
    ai.call("click")
    ai.wait(50)
    ai.call("find", 0)  # over before the sign's timer comes round
    assert ai.wait(59) == ["acting"] and ai.wait(3) == ["acting", "hidden"]
    assert ai.call("get_ui") == ["hidden"]


def test_a_long_wait_keeps_it_on(ai):
    ai.call("launch")
    assert ai.call("wait_for", 300) == ["acting"] and ai.wait(59) == ["acting"]


def test_no_bright_glow_comes_up_after_a_video_it_watched(ai):
    ai.call("click")  # play
    ai.guard.watching = [LEFT]
    assert ai.call("watch", 10) == ["acting", "watching"]
    for _ in range(10):
        assert ai.wait(3) + ai.call("watch", 10) == ["watching", "watching"]
    last = ai.begin("watch")  # stop=true: the recorder ends first, then the call does
    ai.guard.watching = []
    assert ai.wait(1) == ["hidden"]
    ai.end(last)
    assert ai.wait(5) == ["hidden"]


def test_steps_taken_while_it_watches_count_once_watching_is_over(ai):
    ai.guard.watching = [LEFT]
    ai.call("watch", 10)
    ai.wait(50)
    assert ai.call("click") + ai.wait(9) == ["acting", "acting", "watching"]
    ai.guard.watching = []  # nobody asked for a minute, so the recorder stopped by itself
    assert ai.wait(45) == ["acting"]


def test_pressing_stop_in_the_ai_app_turns_it_off(ai):
    app = Dispatcher()
    app.engine = SimpleNamespace(cancelled=threading.Event(), guard=SimpleNamespace(interrupt=threading.Event()),
                                 activity=ai.guard.activity)
    ai.call("click")
    waiting = ai.begin("wait_for")
    assert ai.wait(5) == ["acting"]
    app.interrupt()
    assert ai.wait(1) == ["hidden"]
    ai.end(waiting)
    assert ai.wait(5) == ["hidden"]

    dragging = ai.begin("drag")
    ai.wait(1)
    app.interrupt()  # in the middle of a step: the mouse is let go first
    ai.wait(0.2)
    ai.end(dragging)
    assert ai.wait(2) == ["acting", "hidden"]
    assert ai.call("click") + ai.wait(59) == ["acting", "acting"]  # told to go on


def test_a_pause_and_another_desktop_come_first_and_then_it_is_back(ai):
    ai.call("click")
    ai.guard.user_paused = True
    assert ai.wait(5) == ["paused"]
    ai.guard.user_paused = False
    assert ai.wait(5) == ["acting"]
    ai.guard.desktop_active = lambda: False
    assert ai.call("wait_for", 200) == ["hidden"]  # the AI waits for the user to come back
    ai.guard.desktop_active = lambda: True
    assert ai.wait(5) == ["acting"]


def test_it_comes_back_in_front_when_something_else_went_there(ai, monkeypatch):
    front = []
    monkeypatch.setattr(omod.win32, "ShowWindow", lambda *a: True)
    monkeypatch.setattr(omod.win32, "SetWindowPos", lambda hwnd, after, *a: front.append((round(ai.now), after)))
    ai.sign._show = lambda: None

    def ticks(seconds):
        front.clear()
        for _ in range(round(seconds / 0.12)):
            ai.now += 0.12
            ai.sign._apply()
        return len(front)

    ai.call("click")
    assert 8 <= ticks(10) <= 10  # about once a second, through the thinking too
    assert {after for _, after in front} == {omod.win32.HWND_TOPMOST}
    assert ticks(60) and ticks(10) == 0  # and not at all once it is off
    ai.guard.watching = [LEFT]
    assert ticks(20) <= 2  # a game may be on the screen: left alone, but for the change of the label
