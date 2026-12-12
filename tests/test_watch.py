"""Watching live: the recorder's rules for what it may look at, the video's clock, and what the AI is told."""

import io
import math
import re
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from made_up import SCREEN, SECRET, VIDEO, Player, drums, editor, in_a_window, page, private_page, scene, timeline
from PIL import Image

from ycomputer_use import capture, recorder, watch
from ycomputer_use.capture import Monitor, make_view
from ycomputer_use.events import EventMonitor
from ycomputer_use.guard import Blocked
from ycomputer_use.recorder import Hold, Layout, Pane, Recorder, Tape
from ycomputer_use.sound import Listener
from ycomputer_use.watch import Clock, Story, Watcher, off_beat, share_near, stamp
from ycomputer_use.windows import ToolFailure

MON = Monitor(1, 0, 0, *SCREEN, True)
BROWSER = Pane(11, 101, "app", (0, 0, *SCREEN))
CHAT = Pane(12, 102, "client", (0, 0, 420, 525))
PLAYER = Pane(41, 401, "app", (100, 40, 520, 300))  # a video player's own window, over the browser


# --------------------------------------------------------------------------- the tape


def jpeg(colour=(10, 20, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (40, 30), colour).save(out, "JPEG")
    return out.getvalue()


def test_tape_keeps_the_last_looks_and_forgets_what_it_must():
    tape = Tape((4, 5), size=10)
    for i in range(25):
        tape.add(float(i), np.full((4, 5, 3), i, np.uint8), np.full((4, 5), i, np.uint8))
    t, change, cells = tape.looks(0)
    assert list(t) == list(range(15, 25)) and cells[0, 0, 0, 0] == 15 and change[-1, 0, 0] == 24
    assert tape.span() == (15.0, 24.0)
    tape.forget_after(20.5)
    assert tape.span() == (15.0, 20.0)
    tape.forget_after(3.0)  # older than everything: what was overwritten must not come back
    assert len(tape.looks(0)[0]) == 0 and tape.span() == (0.0, 0.0)
    tape.add(30.0, np.zeros((4, 5, 3), np.uint8), np.zeros((4, 5), np.uint8))
    assert list(tape.looks(0)[0]) == [30.0]


def test_tape_keeps_pictures_up_to_a_weight():
    one = jpeg()
    tape = Tape((4, 5), weight=len(one) * 3)
    for i in range(6):
        tape.keep(float(i), one, (i, 2 * i))
    assert list(tape.times(0)) == [3.0, 4.0, 5.0]
    image, pointer = tape.picture(4.0)
    assert image.size == (40, 30) and pointer == (4, 8)
    assert tape.picture(4.0, "L")[0].mode == "L"
    with pytest.raises(KeyError):
        tape.picture(1.0)
    tape.forget_after(3.5)
    assert list(tape.times(0)) == [3.0]
    tape.clear()
    assert len(tape.times(0)) == 0 and len(tape.looks(0)[0]) == 0


# --------------------------------------------------------------------------- the recorder


class FakeGuard:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.watching = []
        self.user_paused = False
        self.here = True
        self.task_view = False
        self.last_switch = -100.0

    def refresh_desktop(self, sentinel=None) -> bool:
        return self.here and not self.task_view

    def hidden_by(self) -> str:
        return "task_view" if self.task_view else "" if self.here else "other_desktop"

    def _not_here(self) -> Blocked:
        return Blocked("not here", self.hidden_by())


class FakeScreen:
    """Shows a new shade at every look; notes when the guard says that the agent must not look."""

    def __init__(self, guard: FakeGuard) -> None:
        self.guard, self.n, self.secret_looks = guard, 0, 0
        self.leave_during = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def grab(self, box):
        self.n += 1
        if self.n == self.leave_during:  # the user switches in the very moment a picture is taken
            self.guard.here = False
        secret = self.guard.user_paused or not self.guard.refresh_desktop()
        self.secret_looks += secret
        shade = 250 if secret else 40 + self.n * 20 % 100
        raw = bytearray(bytes((shade, shade, shade, 255)) * (SCREEN[0] * SCREEN[1]))
        return SimpleNamespace(size=SCREEN, raw=raw)


@pytest.fixture
def recording(monkeypatch):
    guard = FakeGuard()
    screen = FakeScreen(guard)
    monkeypatch.setattr(recorder.mss, "MSS", lambda: screen)
    monkeypatch.setattr(recorder.capture, "monitors", lambda: [MON])
    monkeypatch.setattr(recorder, "visible_panes", lambda mon, pids: (BROWSER,))
    rec = Recorder(guard, MON, lambda: 0, {})
    rec.start()
    assert rec.ready.wait(3)
    yield guard, screen, rec
    rec.stop()
    rec.join(3)
    assert not rec.is_alive()


def brightest(rec: Recorder) -> int:
    _, _, cells = rec.tape.looks(0)
    return max([0, *(int(c.max()) for c in cells), *(int(np.asarray(rec.tape.picture(float(t))[0]).max()) for t in rec.tape.times(0))])


def test_looks_many_times_a_second_and_says_so(recording):
    guard, _, rec = recording
    time.sleep(0.6)
    assert guard.watching == [MON]
    t, change, _ = rec.tape.looks(0)
    assert len(t) >= 12 and change[2:].min() > 0
    kept = rec.tape.times(0)
    assert 4 <= len(kept) <= 10 and np.diff(kept).min() >= 0.028
    rec.stop()
    rec.join(3)
    assert guard.watching == [] and len(rec.tape.looks(0)[0]) == 0 and len(rec.tape.times(0)) == 0


@pytest.mark.parametrize("what", ["other_desktop", "task_view", "paused"])
def test_never_keeps_anything_while_the_user_is_private(recording, what):
    guard, screen, rec = recording
    time.sleep(0.5)
    if what == "paused":
        guard.user_paused = True
    elif what == "task_view":
        guard.task_view = True
    else:
        guard.here = False
    time.sleep(0.4)
    [hold] = rec.holds
    assert hold.why == what and hold.end is None
    seen = screen.n
    time.sleep(0.3)
    assert screen.n == seen  # it doesn't even look
    assert rec.tape.span()[1] <= hold.start and (not len(rec.tape.times(0)) or rec.tape.times(0)[-1] <= hold.start)
    guard.user_paused = guard.task_view = False
    guard.here = True
    time.sleep(0.4)
    assert rec.holds[0].end is not None and screen.n > seen
    assert brightest(rec) < 200


def test_a_picture_taken_while_the_user_leaves_is_thrown_away(recording):
    guard, screen, rec = recording
    screen.leave_during = screen.n + 3
    time.sleep(0.5)
    assert screen.secret_looks == 1 and rec.holds and brightest(rec) < 200


def test_waits_until_a_desktop_switch_is_over(recording):
    guard, screen, rec = recording
    guard.last_switch = time.monotonic()  # just came back: the animation still shows the other desktop
    time.sleep(0.15)
    seen = screen.n
    time.sleep(0.3)
    assert screen.n == seen
    time.sleep(0.5)
    assert screen.n > seen


def test_stops_by_itself_when_nobody_asks(recording, monkeypatch):
    guard, _, rec = recording
    monkeypatch.setattr(recorder, "IDLE_STOP", 0.2)
    rec.calls = 1
    time.sleep(0.4)
    assert rec.is_alive()  # the AI is waiting for an answer
    rec.calls = 0
    rec.join(2)
    assert not rec.is_alive() and rec.ended == "idle" and guard.watching == []


def test_notes_where_the_watched_window_lies_at_every_look(monkeypatch):
    rec = Recorder(FakeGuard(), MON, lambda: 0, {})
    rec.layouts = [Layout(0.0, (CHAT, PLAYER, BROWSER))]
    where = [PLAYER.rect]
    monkeypatch.setattr(recorder.win32, "window_rect", lambda hwnd: where[0])
    rec._keep_up(PLAYER.hwnd, 0.03)
    assert len(rec.layouts) == 1  # it lies where it lay
    where[0] = (110, 45, 530, 305)
    rec._keep_up(PLAYER.hwnd, 0.07)
    assert rec.layouts[-1].at == 0.07 and rec.layouts[-1].panes == (CHAT, Pane(41, 401, "app", where[0]), BROWSER)
    where[0] = (-900, 45, -480, 305)  # dragged off the monitor
    rec._keep_up(PLAYER.hwnd, 0.1)
    rec._keep_up(99, 0.13)  # not a window that lies on it
    assert len(rec.layouts) == 2


def test_follows_every_step_of_a_drag_of_the_watched_window(recording, monkeypatch):
    _, _, rec = recording
    start = time.perf_counter()

    def where(hwnd: int) -> tuple[int, int, int, int]:  # the user drags it 5 px every 10 ms
        x = 5 * int((time.perf_counter() - start) * 100) % 400
        return x, 40, x + 420, 300

    monkeypatch.setattr(recorder.win32, "window_rect", where)
    monkeypatch.setattr(recorder, "visible_panes", lambda mon, pids: (Pane(41, 401, "app", where(41)), BROWSER))
    time.sleep(0.3)
    before = len(rec.layouts)
    time.sleep(0.6)
    slow = len(rec.layouts) - before  # all windows are looked at every 0.2 s
    rec.follow = 41
    time.sleep(0.05)
    before = len(rec.layouts)
    time.sleep(0.6)
    assert slow <= 5 and len(rec.layouts) - before >= 10


def test_a_window_dragged_in_small_steps_has_not_lain_still():
    rec = Recorder(FakeGuard(), MON, lambda: 0, {})
    rec.layouts = [Layout(0.1 * k, (Pane(41, 401, "app", (100 + 4 * k, 40, 520 + 4 * k, 300)), BROWSER)) for k in range(31)]
    assert rec.settled(5.0, 41) == pytest.approx(3.0)
    assert rec.settled(5.0) > 1.5  # every step on its own is tiny, all of them together are not


# --------------------------------------------------------------------------- the clock


def looks(*parts: tuple[float, bool], start: float = 100.0) -> tuple[np.ndarray, np.ndarray]:
    moving = np.concatenate([np.full(round(s * 30), m) for s, m in parts])
    return start + np.arange(len(moving)) / 30, moving


def silence(a: float, b: float) -> np.ndarray:
    return np.zeros(0)


def music(*whens: tuple[float, float]):
    """Something sounds at these times."""
    at = np.concatenate([np.arange(a, b, 0.01) for a, b in whens])
    return lambda a, b: at[(at >= a) & (at <= b)]


def test_clock_stands_still_in_a_pause_and_goes_on():
    clock = Clock()
    t, moving = looks((1, False), (4, True), (3, False), (2, True), (2.5, False))
    for k in range(0, len(t), 40):  # in portions, as the AI asks for them
        clock.advance(t[k:k + 40], moving[k:k + 40], silence, lambda a, b: False)
    assert abs(clock.at(103.0) - 2.0) < 0.05 and abs(clock.at(106.5) - 4.0) < 0.05
    assert abs(clock.at(109.0) - 5.0) < 0.05 and abs(clock.at(200) - 6.0) < 0.05
    assert clock.run_at(103) == clock.run_at(109) == 1 and not clock.running
    assert abs(clock.real(5.0) - 109.0) < 0.05 and clock.real(50.0) is None


def test_clock_goes_on_through_a_still_shot_with_sound_and_begins_again_after_a_restart():
    t, moving = looks((2, True), (3, False), (2, True))
    clock = Clock()
    clock.advance(t, moving, music((100, 110)), lambda a, b: False)
    assert len(clock.parts) == 1 and abs(clock.at(106.5) - 6.5) < 0.05
    clock = Clock()
    clock.advance(t, moving, silence, lambda a, b: True)  # another picture than before
    assert abs(clock.at(106.5) - 1.5) < 0.05 and clock.run_at(106.5) == 2


def test_the_music_rings_out_after_the_last_picture():
    t, moving = looks((4, True), (5, False))
    clock = Clock()
    for k in range(0, len(t), 30):
        clock.advance(t[k:k + 30], moving[k:k + 30], music((100, 105.5)), lambda a, b: False)
    assert not clock.running and abs(clock.at(200) - 5.5) < 0.05
    clock = Clock()  # in a pause, the last bit of sound may come a little after the last picture
    t, moving = looks((4, True), (3, False), (2, True))
    clock.advance(t, moving, music((100, 104.12), (106.9, 109)), lambda a, b: False)
    assert abs(clock.at(109) - 6.0) < 0.05


def test_the_sound_begins_before_the_picture_moves():
    t, moving = looks((4, False), (3, True))
    clock = Clock()
    clock.advance(t, moving, music((102, 107)), lambda a, b: False)
    assert abs(clock.at(107) - 5.0) < 0.05
    clock = Clock()  # music that has been on all the time says nothing about the video
    clock.advance(t, moving, music((50, 107)), lambda a, b: False)
    assert abs(clock.at(107) - 3.0) < 0.05


def test_something_popping_up_does_not_start_the_clock():
    clock = Clock()
    t, moving = looks((1, False), (0.1, True), (2, False), (2, True))
    clock.advance(t, moving, silence, lambda a, b: False)
    assert abs(clock.parts[0][0] - 103.1) < 0.05


def test_the_players_buttons_do_not_set_a_paused_video_going():
    clock = Clock()
    t, moving = looks((3, True), (2, False), (0.2, True), (3, False), (0.2, True), (2, False), (1, True), (3, False))
    clock.advance(t, moving, silence, lambda a, b: False)
    assert len(clock.parts) == 2 and abs(clock.at(200) - 4.0) < 0.07


def test_times_and_beats():
    assert [stamp(x) for x in (0, 59.96, 61.25, -3)] == ["0:00.0", "1:00.0", "1:01.2", "0:00.0"]
    assert stamp(75.456, 2) == "1:15.46" and stamp(130, 0) == "2:10"
    assert abs(off_beat(10.45, [10.0, 10.5]) + 0.05) < 1e-9 and off_beat(1.0, []) is None
    assert abs(share_near([1.0, 1.05, 3.0], 0.0, 4.0) - (0.19 + 0.14) / 4) < 1e-6


def test_the_numbers_of_the_whole_video():
    story = Story(20.0, [(5.0, 5.0, "cut", 0.01), (10.0, 10.6, "fade", None), (12.0, 12.1, "flash", None), (15.0, 15.0, "cut", 0.2)],
                  [120.0], [(2, 0.25)])
    text = story.tell()
    assert "0:20.0 long, 2 hard cuts, 1 fade, 1 flash effect" in text
    assert "Shots: 4" in text and "shortest 4.40 s at 0:10.6" in text and "longest 5.00 s" in text
    assert "0:00 1, 0:10 2" in text and "1 of 2 cuts are on a beat" in text and "0.5 would be by chance" in text
    assert Story(0.3).tell() == ""


# --------------------------------------------------------------------------- what the AI is told


class FakeRecorder:
    """Has already seen everything; `now` is how far the world has come for the AI."""

    layout, settled = Recorder.layout, Recorder.settled

    def __init__(self, p: Player, layouts=None) -> None:
        self.monitor, self.scale, self.shrink = MON, recorder.footage.reduction(MON.width), 1
        self.cell = self.scale * recorder.CELL
        t, change, cells = p.looks
        self.tape = Tape(cells.shape[1:3])
        for i in range(len(t)):
            self.tape.add(float(t[i]), cells[i], change[i])
        for when, im in p.kept:
            out = io.BytesIO()
            im.save(out, "JPEG", quality=80)
            self.tape.keep(when, out.getvalue(), (300, 200))
        self.layouts = layouts or [Layout(0.0, (CHAT, BROWSER))]
        self.holds, self.calls, self.last_call, self.ended, self.alive = [], 0, 0.0, "", True

    def is_alive(self) -> bool:
        return self.alive

    def stop(self) -> None:
        self.alive = False


def watcher(rec: FakeRecorder, sound: np.ndarray | None = None, monkeypatch=None) -> Watcher:
    view = make_view(MON, 1280, 800)
    guard = FakeGuard()
    engine = SimpleNamespace(cfg=SimpleNamespace(sound=True), view=lambda: view, overlay=None, client_pids={}, guard=guard,
                             cancelled=threading.Event(), monitor_index=1,
                             events=SimpleNamespace(since=lambda n: [], last_seq=0, render=None))
    w = Watcher(engine)
    w.recorder = rec
    w._listen_to = lambda pane: None
    w._name = lambda pane: f'"A page" (browser.exe) #{pane.hwnd}'
    if sound is not None:
        w.pc_sound = Listener()
        w.pc_sound.since = 0.01
        w.pc_sound._packet(sound, 0.0)
    return w


def story_at(w: Watcher, t: float) -> Story:
    return w.stories[w.clock.key, w.clock.run_at(t)]


def answers(w: Watcher, p: Player, *times: float, why: str = "playing") -> list:
    """What the AI is given if it asks at these times."""
    whole, out = FakeRecorder(p).tape, []
    for now in times:
        w.recorder.tape = part = Tape(whole.shape)
        for t, change, cells in zip(*whole.looks(0, now)):
            part.add(float(t), cells, change)
        for t in whole.times(0, now):
            part.keep(float(t), jpeg_of(whole, float(t)))
        out.append(w._report(why, 12, ""))
    return out


def ask(w: Watcher, p: Player, *times: float, why: str = "playing") -> list[str]:
    """What the AI is told if it asks at these times."""
    return [res.text for res in answers(w, p, *times, why=why)]


def cuts_told(*texts: str) -> list[float]:
    return [float(m) for text in texts for m in re.findall(r"\| 0:(\d\d\.\d\d)", text)]


def secrets(images) -> int:
    """How many of these pictures show something private (made_up.SECRET)."""
    n = 0
    for data, _ in images:
        a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB")).astype(int)
        n += int(((a[..., 0] > 235) & (a[..., 1] < 30) & (a[..., 2] > 235)).mean() > 0.003)
    return n


def edit(*shots: float, before: float = 1.0) -> tuple[Player, list[float]]:
    p = Player()
    p.rest(before, page())
    begins = [p.play(s, seed) for seed, s in enumerate(shots)]
    p.rest(2.5)
    return p, begins


def test_tells_the_cuts_in_the_videos_own_time():
    p, begins = edit(1.2, 0.5, 0.5, 1.0, 0.8)
    beat = np.concatenate([np.zeros(48000, np.float32), drums(4.0, 120, first=0.2)])  # beats at 0.2, 0.7, 1.2, 1.7...
    w = watcher(FakeRecorder(p), beat)
    res = w._report("resting", 12, "")
    assert "LIVE 0:00.0-" in res.text and "480x270 at 100,60" in res.text and '"A page" (browser.exe) #11' in res.text
    told = [float(x) for x in re.findall(r"\| 0:(\d\d\.\d\d)", res.text)]
    assert np.allclose(told, [begin - 1.0 for begin in begins[1:]], atol=0.021)
    assert "come to rest" in res.text and len(res.images) == 1
    board = Image.open(io.BytesIO(res.images[0][0]))
    assert board.width * board.height <= recorder.footage.MAX_PIXELS
    assert "Nothing has moved" not in res.text
    w.engine.guard.here = False  # stopping works from anywhere
    end = w.watch(stop=True).text
    assert "4 hard cuts" in end and "Shots: 5" in end and "Nothing of it was kept" in end
    assert not w.active and w.recorder is None


def ear(sound: np.ndarray | None = None, pid: int = 0) -> Listener:
    one = Listener(pid)
    one.since = 0.01
    if sound is not None:
        one._packet(sound, 0.0)
    return one


def test_music_of_another_app_has_nothing_to_do_with_the_cuts():
    p, _ = edit(1.5, 1.5, 1.5, 1.5)
    beat = drums(p.now, 120)
    w = watcher(FakeRecorder(p), beat)
    w.app_sound = ear(pid=101)  # it listens, but the app makes no sound
    res = w._report("resting", 12, "")
    assert "Sound (none from this app itself; this is what else the PC plays)" in res.text and "steady beat, 120" in res.text
    assert "on a beat" not in res.text and "Sound" not in w._finish(12, "").text
    w = watcher(FakeRecorder(p), np.zeros(len(beat), np.float32))
    w.app_sound = ear(beat, 101)
    text = w._report("resting", 12, "").text
    assert "Sound: -" in text and "cuts on a beat" in text
    w = watcher(FakeRecorder(p), beat)  # Windows can't tell the apps apart
    assert "Sound (of the whole PC): -" in w._report("resting", 12, "").text


def test_listens_to_the_app_in_which_something_begins_to_move():
    p, _ = edit(1.0, 1.0)
    w = watcher(FakeRecorder(p))
    heard = []
    w._listen_to = heard.append
    w._listen_early()
    assert heard == [BROWSER]


def test_a_paused_video_is_at_rest_even_if_other_apps_play_on():
    p, _ = edit(1.5, 1.5)
    w = watcher(FakeRecorder(p), drums(p.now, 120))
    w.app_sound = ear(pid=101)
    w._report("playing", 12, "")
    assert not w.clock.running and abs(w.clock.at(p.now) - 3.0) < 0.1


@pytest.mark.parametrize("waited", [0.6, 2.5])  # the AI asks before or after the clock has noticed the pause
def test_pausing_is_not_a_cut(waited):
    p = Player()
    p.play(1.5, 1)
    p.play(1.5, 2)
    paused = p.now
    dark = p.kept[-1][1].copy()
    dark.paste((15, 15, 18), (100, 200, 580, 330))  # the player's bar covers half of the picture
    p.rest(waited, dark)
    rec = FakeRecorder(p)
    w = watcher(rec, np.concatenate([drums(paused, 120), np.zeros(int(48000 * waited), np.float32)]))
    text = w._report("playing", 12, "").text
    assert text.count("| 0:") == 1 and "| 0:01.5" in text or "| 0:01.4" in text
    assert len(story_at(w, p.now).edits) == 1


@pytest.mark.parametrize("page_first", [True, False])  # watching began before the video was there, or while it waited
def test_playing_a_video_that_waited_on_its_first_picture_is_not_a_cut(page_first):
    p = Player()
    if page_first:
        p.rest(1.0, page())
    p.play(1 / 30, 0)  # the player shows the video's first picture ...
    p.rest(2.0)  # ... and waits for the user to press play
    p.play(2.0, 0)
    p.play(1.5, 1)  # the one cut there is
    p.rest(2.5)
    w = watcher(FakeRecorder(p, [Layout(0.0, (BROWSER,))]))
    assert np.allclose(cuts_told(*ask(w, p, p.now)), [2.0], atol=0.03)
    assert "long, 1 hard cut." in w._finish(12, "").text


def two_windows(p: Player, seconds: float, *moving: Pane) -> None:
    """Both windows show a video, but only some of them play."""
    for _ in range(round(seconds * 30)):
        screen = Image.new("RGB", SCREEN, (235, 235, 238))
        for pane, box, seed in ((LEFT, (30, 60, 350, 240), 1), (RIGHT, (420, 20, 840, 500), 2)):
            p.far = getattr(p, "far", {})
            p.far[seed] = p.far.get(seed, 0) + (2 if pane in moving else 0)
            x = 100 - abs(p.far[seed] % 200 - 100)
            screen.paste(scene(seed).crop((x, 10, x + 480, 280)).resize((box[2] - box[0], box[3] - box[1])), box[:2])
        p.show(screen)


LEFT, RIGHT = Pane(21, 201, "app", (0, 0, 400, 525)), Pane(22, 202, "app", (400, 0, 840, 525))


def test_stays_with_the_video_it_is_watching_and_says_when_it_is_another_one(monkeypatch):
    monkeypatch.setattr(watch.win32, "GetForegroundWindow", lambda: RIGHT.hwnd)
    p = Player()
    ends = []
    for moving in ((LEFT,), (LEFT, RIGHT), (RIGHT,), (LEFT,)):
        two_windows(p, 4.0, *moving)
        ends.append(p.now)
    rec = FakeRecorder(p, [Layout(0.0, (LEFT, RIGHT))])
    w = watcher(rec)
    texts, whole = [], rec.tape
    for end in ends:
        rec.tape = part = Tape(whole.shape)
        for t, change, cells in zip(*whole.looks(0, end)):
            part.add(float(t), cells, change)
        for t in whole.times(0, end):
            part.keep(float(t), jpeg_of(whole, float(t)))
        texts.append(w._report("playing", 12, "").text)
    assert "#21" in texts[0] and "another window" not in texts[0]
    assert "playing in" not in texts[1] and "LIVE 0:03." in texts[1] and "-0:07." in texts[1]  # the other is larger, and in front
    assert "Something moves in" in texts[1] and 'watch(window="#22")' in texts[1] and "Something moves" not in texts[3]
    assert "#22" in texts[2] and 'watch(window="#21")' in texts[2]
    assert "#21" in texts[3] and 'watch(window="#22")' in texts[3]
    left = next(clock for place, clock in w.videos if place.pane.hwnd == 21)
    assert left.running and abs(left.at(p.now) - 12.0) < 0.3  # it stood still while the other one played
    assert 'in "A page"' in w._finish(12, "").text


def test_pause_go_to_full_screen_and_play_on():
    p = Player()
    p.play(1.5, 1)
    p.play(1.5, 2)
    p.rest(2.5)
    switched = p.now
    wide, big = Image.new("RGB", SCREEN), (0, 26, 840, 499)
    last = p.kept[-1][1].crop(VIDEO).resize((840, 473))
    still = wide.copy()
    still.paste(last, big[:2])
    p.rest(1.0, still)
    went_on = p.play(1.5, 2, onto=wide, box=big)
    p.play(1.5, 3, onto=wide, box=big)
    p.rest(2.5)
    window, full = Pane(11, 101, "app", (0, 0, 840, 500)), Pane(11, 101, "app", (0, 0, *SCREEN))
    w = watcher(FakeRecorder(p, [Layout(0.0, (window,)), Layout(switched + 0.05, (full,))]))
    texts = ask(w, p, 3.6, 5.4, went_on + 3.2, p.now)
    assert "LIVE 0:00.0-0:03." in texts[0] and "come to rest" not in texts[0]
    assert len(w.videos) == 1 and w.clock.run_at(p.now) == 1 and abs(w.clock.at(p.now) - 6.0) < 0.1
    assert [round(e[0], 1) for e in story_at(w, p.now).edits] == [1.5, 4.5]
    assert "0:06.0 long, 2 hard cuts" in w._finish(12, "").text


def test_looking_around_on_the_page_does_not_lose_the_story():
    p = Player()
    for seed in range(4):
        p.play(1.0, seed)
    p.rest(2.5)
    for i in range(80):  # reads the comments ...
        p.show(page(scrolled=6 * i))
    p.rest(0.5, page(scrolled=474))
    for i in range(80):
        p.show(page(scrolled=474 - 6 * i))
    last = page()
    last.paste(p.kept[0][1].crop(VIDEO), VIDEO[:2])
    back = p.now
    p.play(1.0, 3)  # ... and plays the rest
    p.play(1.0, 4)
    p.play(1.0, 5)
    p.rest(2.5)
    w = watcher(FakeRecorder(p))
    texts = ask(w, p, 4.2, 6.5, 9.5, back, back + 3.0, p.now)
    assert "LIVE 0:00.0" in texts[0]
    story = max(w.stories.values(), key=lambda s: s.length)
    assert abs(story.length - 7.0) < 0.4 and [round(e[0]) for e in story.edits] == [1, 2, 3, 5, 6]


def test_keeps_the_frame_when_something_next_to_the_video_changes():
    p = Player()
    for seed in range(4):
        p.play(0.8, seed)
    w = watcher(FakeRecorder(p))
    w._report("playing", 12, "")
    assert max(abs(a - b) for a, b in zip(w.place.frame, VIDEO)) <= 1
    other = page()
    other.paste((60, 110, 220), (100, 340, 580, 440))  # text below it is selected
    p.play(0.1, 3)
    p.play(0.6, 4, onto=other)
    w.recorder.tape = FakeRecorder(p).tape
    w._report("playing", 12, "")
    assert max(abs(a - b) for a, b in zip(w.place.frame, VIDEO)) <= 1


def test_in_an_editor_it_watches_the_preview_and_shows_the_window_while_the_user_edits():
    p = Player()
    desk = editor()
    p.play(1.0, 0, onto=desk, extra=timeline)
    p.play(1.0, 1, onto=desk, extra=timeline)
    p.play(1.0, 2, onto=desk, extra=timeline)
    stopped = p.kept[-1][1]
    for i in range(60):  # paused; the user scrolls through the timeline
        screen = stopped.copy()
        timeline(screen, 3.0 + i / 20)
        p.show(screen)
    p.rest(1.0)
    p.play(1.0, 2, onto=desk, extra=timeline)  # and plays on
    went_on = p.play(1.0, 3, onto=desk, extra=timeline)
    p.rest(2.5)
    w = watcher(FakeRecorder(p, [Layout(0.0, (BROWSER,))]))
    texts = ask(w, p, 3.2, 5.8, 6.6, p.now)
    assert "LIVE 0:00.0-0:02." in texts[0] and "480x270 at 100,60" in texts[0] and texts[0].count("| 0:") == 2
    assert "SCREEN" in texts[1] and "this window" in texts[1] and "LIVE" not in texts[1]
    assert "LIVE 0:03.0-0:03.3" in texts[2] and "SCREEN" not in texts[2]
    assert "LIVE 0:03.3-0:05.0" in texts[3] and "another window" not in texts[3] and "| 0:04.0" in texts[3]
    assert abs(w.clock.at(went_on) - 4.0) < 0.05 and max(abs(a - b) for a, b in zip(w.place.frame, VIDEO)) <= 1
    assert "0:05.0 long, 3 hard cuts" in w._finish(12, "").text


def test_a_pause_with_work_on_the_timeline_in_between_is_told_in_order():
    """The user pauses, scrolls through the timeline and plays on, all before the AI asks again."""
    p = Player()
    desk = editor()
    p.play(1.5, 0, onto=desk, extra=timeline)
    p.play(1.5, 1, onto=desk, extra=timeline)
    stopped = p.kept[-1][1]
    for i in range(75):
        screen = stopped.copy()
        timeline(screen, 3.0 + i / 20)
        p.show(screen)
    p.rest(0.5)
    p.play(1.0, 1, onto=desk, extra=timeline)
    p.play(1.0, 2, onto=desk, extra=timeline)
    p.rest(2.5)
    w = watcher(FakeRecorder(p, [Layout(0.0, (BROWSER,))]))
    [first, second] = ask(w, p, 2.0, p.now)
    assert "LIVE 0:00.0-0:01." in first and "| 0:01.48" in first
    live, screen, again = second.index("LIVE 0:01.6-0:03.0"), second.index("SCREEN"), second.index("LIVE 0:03.0-0:05.0")
    assert live < screen < again and "| 0:04.0" in second and "(3 images" in second
    assert "0:05.0 long, 2 hard cuts" in w._finish(12, "").text


def test_the_players_buttons_on_a_video_that_stands_still_are_no_news():
    p, _ = edit(1.0, 1.0)
    rec = FakeRecorder(p)
    w = watcher(rec)
    w._report("resting", 12, "")
    last = p.kept[-1][1].copy()
    last.paste((20, 20, 20), (100, 300, 580, 330))  # the bar comes up
    p.rest(0.3, last)
    p.rest(2.0, last)
    rec.tape = FakeRecorder(p).tape
    res = w._report("resting", 12, "")
    assert "LIVE" not in res.text and "come to rest at 0:02.0" in res.text and not res.images


def test_every_call_goes_on_where_the_last_one_ended():
    p, begins = edit(1.0, 0.8, 0.8, 0.8, 0.8, 0.8)
    rec = FakeRecorder(p)
    w = watcher(rec)
    whole = rec.tape
    texts = []
    for now in (3.0, 5.0, p.now):
        part = Tape(whole.shape)
        for t, change, cells in zip(*whole.looks(0, now)):
            part.add(float(t), cells, change)
        for t in whole.times(0, now):
            part.keep(float(t), jpeg_of(whole, float(t)))
        rec.tape = part
        texts.append(w._report("playing", 12, "").text)
    cuts = sum(text.count("| 0:") for text in texts)
    assert cuts == 5 and "playing in" in texts[0] and "playing in" not in texts[1]
    first, second = texts[0].split(":")[1:3], texts[1].split(":")[1:3]
    assert first[1].split("-")[0] != second[1].split("-")[0]
    assert [e[2] for e in story_at(w, p.now).edits] == ["cut"] * 5


def jpeg_of(tape: Tape, t: float) -> bytes:
    return next(data for when, data, _ in tape._pictures if when == t)


def test_scrolling_first_does_not_start_the_videos_clock():
    p = Player()
    p.rest(0.3, page())
    for i in range(40):
        p.show(page(scrolled=8 * i))
    for i in range(40):
        p.show(page(scrolled=312 - 8 * i))
    p.rest(0.5, page())
    start = p.play(1.0, 1)
    p.play(1.5, 2)
    w = watcher(FakeRecorder(p))
    text = w._report("playing", 12, "").text
    assert "SCREEN" in text and "LIVE 0:00.0-0:02." in text and max(abs(a - b) for a, b in zip(w.place.frame, VIDEO)) <= 2
    [cut] = re.findall(r"\| 0:(\d\d\.\d\d)", text)
    assert abs(w.clock.parts[0][0] - start) < 0.05 and abs(float(cut) - 1.0) < 0.03


def test_the_ais_own_window_is_not_worth_watching():
    p = Player()
    chat = page()
    for i in range(60):
        im = chat.copy()
        im.paste((20 * i % 255, 80, 90), (20, 50, 400, 500))  # the chat writes and scrolls
        p.show(im)
    w = watcher(FakeRecorder(p))
    assert len(w._moves(0.0)) == 0
    assert "SCREEN" not in w._report("quiet", 12, "").text


def test_nothing_from_the_time_the_user_was_away():
    p = Player()
    p.play(2.0, 1)
    p.play(2.0, 2)
    p.play(2.0, 3)
    rec = FakeRecorder(p)
    rec.holds = [Hold(1.9, 4.1, "other_desktop")]
    w = watcher(rec)
    res = w._report("playing", 12, "")
    assert "Nothing was watched for 2 s: the user was on another desktop" in res.text
    assert res.text.count("LIVE") == 2 and "| 0:" not in res.text  # no cut is made up from before and after
    rec.holds.append(Hold(p.now, None, "paused"))
    assert "Then the user paused you" in w._report("left", 12, "").text


def test_refuses_while_the_user_is_private_and_waits_politely():
    p, _ = edit(1.0)
    w = watcher(FakeRecorder(p))
    w.engine.guard.user_paused = True
    with pytest.raises(Blocked):
        w.watch()
    w.engine.guard.user_paused = False
    w.engine.guard.here = False
    with pytest.raises(Blocked):
        w.watch()


def test_look_again_closely():
    p, begins = edit(1.2, 0.8, 1.5)
    w = watcher(FakeRecorder(p))
    w._report("resting", 12, "")
    cut = begins[1] - begins[0]
    res = w.watch(replay_from=cut - 0.3, replay_to=cut + 0.3)
    assert res.text.startswith("AGAIN") and "cut at 0:01." in res.text and len(res.images) == 1
    with pytest.raises(ToolFailure, match="not in memory"):
        w.watch(replay_from=500, replay_to=501)


def test_a_part_of_the_screen_chosen_by_the_ai():
    p, _ = edit(1.0, 1.0, before=0.1)
    rec = FakeRecorder(p)
    w = watcher(rec)
    w.engine._to_screen = lambda view, x, y: view.to_screen(x, y)
    w._aim("", VIDEO[0], VIDEO[1], 240, 270, 0)
    assert w.region == (100, 60, 340, 330)
    res = w._report("playing", 12, "")
    assert "240x270 at 100,60" in res.text
    w._aim("auto", -1, -1, -1, -1, 0)
    assert w.region is None


def test_explains_a_black_picture(monkeypatch):
    p = Player()
    p.rest(1.0, Image.new("RGB", SCREEN))
    rec = FakeRecorder(p, [Layout(0.0, (BROWSER,))])
    w = watcher(rec)
    monkeypatch.setattr(watch.win32, "GetForegroundWindow", lambda: BROWSER.hwnd)
    assert "borderless" in w._outlook("quiet", False, False)
    p = Player()
    p.rest(1.0, page())
    w = watcher(FakeRecorder(p, [Layout(0.0, (BROWSER,))]))
    assert "borderless" not in w._outlook("quiet", False, False)


def test_a_window_in_front_of_the_video_is_not_a_cut():
    p = Player()
    p.play(2.0, 1)
    covered = page()
    over = Pane(13, 103, "app", (80, 40, 600, 345))
    t0 = p.now
    for i in range(45):
        im = covered.copy()
        im.paste((30, 120, 60), over.rect)
        p.show(im)
    t1 = p.now
    p.play(2.0, 1)
    rec = FakeRecorder(p, [Layout(0.0, (BROWSER,)), Layout(t0 + 0.1, (over, BROWSER)), Layout(t1 + 0.1, (BROWSER,))])
    text = watcher(rec)._report("playing", 12, "").text
    assert "| 0:" not in text and text.count("LIVE") == 2


# --------------------------------------------------------------------------- windows the user moves, and one window alone

CUTS = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0]
OVER = Pane(51, 501, "app", (400, 200, 700, 400))  # e.g. a chat window that lies on a corner of the player


def between(a: tuple, b: tuple, u: float) -> tuple:
    u = min(1.0, max(0.0, u))
    return tuple(round(x + (y - x) * u) for x, y in zip(a, b))


def dragged(t: float) -> tuple:  # the user drags the player 200 px to the right and 150 px down, from 3.6 s to 4.6 s
    return between(PLAYER.rect, (300, 190, 720, 450), t - 3.6)


def shrunk(t: float) -> tuple:  # ... or makes it smaller
    return between(PLAYER.rect, (100, 40, 400, 210), t - 3.6)


def noted(rects, until: float, every: float) -> list[Layout]:
    """The layouts the recorder notes while the player lies at rects(t): every 0.2 s, or at every look (the watched window)."""
    out = []
    for k in range(int(until / every) + 1):
        rect = rects(k * every)
        if not out or out[-1].panes[0].rect != rect:
            out.append(Layout(k * every, (Pane(41, 401, "app", rect), BROWSER)))
    return out


@pytest.mark.parametrize("rects, window, every", [(dragged, 0, 0.2), (dragged, 41, 0.2), (shrunk, 41, 0.2), (dragged, 41, 1 / 30)])
def test_the_user_moves_the_window_the_video_plays_in(rects, window, every):
    p = Player()
    in_a_window(p, 9.5, rects, CUTS)
    w = watcher(FakeRecorder(p, noted(rects, p.now, every)))
    w.window = window
    said = answers(w, p, 2.5, 4.5, 6.5, 9.5)
    text = "\n".join(res.text for res in said)
    assert np.allclose(cuts_told(text), [1, 2, 3, 5, 6, 7, 8], atol=0.03)  # none made up; the one while it moved isn't seen
    whose = "the window you watch" if window else "the video's window"
    assert f"(The user {'resized' if rects is shrunk else 'moved'} {whose}; the " in text
    assert not any(secrets(res.images) for res in said)  # nothing of what lies behind it
    end = w._finish(12, "").text
    assert len(w.stories) == 1 and "0:09." in end and "7 hard cuts" in end and "s of it played while the user moved" in end


def test_a_player_that_stood_still_while_it_was_dragged_catches_up_without_a_cut():
    p = Player()
    in_a_window(p, 9.5, dragged, CUTS, shows=lambda t: t if t < 3.6 or t >= 5.0 else 3.6)
    w = watcher(FakeRecorder(p, noted(dragged, p.now, 1 / 30)))
    w.window = 41
    assert np.allclose(cuts_told(*ask(w, p, 2.5, 4.5, 6.5, 9.5)), [1, 2, 3, 6, 7, 8], atol=0.03)


def test_paused_moved_and_played_on_is_one_story():
    p = Player()
    in_a_window(p, 11.5, dragged, CUTS, shows=lambda t: t if t < 3.0 else 3.0 if t < 6.0 else t - 3.0)
    w = watcher(FakeRecorder(p, noted(dragged, p.now, 1 / 30)))
    w.window = 41
    assert np.allclose(cuts_told(*ask(w, p, 2.5, 4.5, 6.5, 9.5, 11.5)), CUTS, atol=0.06)
    end = w._finish(12, "").text
    assert len(w.stories) == 1 and "0:08." in end and "8 hard cuts" in end and "while the user moved" not in end


def test_watching_one_window_blacks_out_everything_else():
    soon = Pane(52, 502, "app", (100, 40, 200, 100))  # comes to the front between two looks at the windows
    p = Player()
    p.rest(0.2, page())
    w = watcher(FakeRecorder(p, [Layout(0.0, (OVER, PLAYER, BROWSER)), Layout(1.1, (soon, OVER, PLAYER, BROWSER))]))
    w.window = 41
    white = Image.new("RGB", SCREEN, "white")
    out = np.asarray(w._alone(white, 1.0, (0, 0, *SCREEN), 1).convert("L"))
    assert out[100:300, 200:400].min() == 255 and out[40:200, 200:520].min() == 255  # the window
    assert out[:40].max() == out[300:].max() == out[:, :100].max() == out[:, 520:].max() == 0  # around it
    assert out[200:300, 400:520].max() == 0 and out[40:100, 100:200].max() == 0  # on top of it
    out = np.asarray(w._alone(white.crop(PLAYER.rect), 1.0, PLAYER.rect, 1).convert("L"))  # a picture of only the window
    assert out.shape == (260, 420) and out[160:, 300:].max() == 0 and out[:60, :100].max() == 0 and out[100:, :300].min() == 255


def test_the_storyboard_of_one_window_leaves_out_what_lies_on_it():
    p = Player()
    in_a_window(p, 4.5, lambda t: PLAYER.rect, [1.0, 2.0, 3.0], front=lambda screen: screen.paste(SECRET, OVER.rect))
    w = watcher(FakeRecorder(p, [Layout(0.0, (OVER, PLAYER, BROWSER))]))
    w.window = 41
    res = w._report("playing", 12, "")
    assert res.images and np.allclose(cuts_told(res.text), [1, 2, 3], atol=0.03) and not secrets(res.images)


def coloured(a: np.ndarray) -> np.ndarray:
    """Pixels that aren't grey, white or black."""
    return a.max(axis=2) - a.min(axis=2) > 30


@pytest.mark.parametrize("per, kept", [(1, "JPEG"), (2, "JPEG"), (2, "PNG")])
def test_no_line_of_what_lies_on_or_round_the_window_shows(per, kept):
    """The recorder keeps its pictures as JPEGs, which keep colour at half the resolution: what lies on the watched window,
    and round it, smears its colour a few pixels past its edge. On the live re-test a line of it showed round the black box.
    per=2: a huge screen, whose pictures are kept half as wide. These edges then fall inside a pixel, which holds some of
    both sides even where nothing smears (PNG)."""
    watched, over = Pane(41, 401, "app", (101, 41, 521, 301)), Pane(51, 501, "app", (401, 201, 701, 401))
    screen = Image.new("RGB", SCREEN, SECRET)  # all of it private, ...
    screen.paste((128, 128, 128), watched.rect)  # ... but the grey video the AI watches
    screen.paste((0, 255, 0), over.rect)  # and a window on top of it
    p = Player()
    p.rest(0.1, screen)
    w = watcher(FakeRecorder(p, [Layout(0.0, (over, watched, BROWSER))]))
    w.window = 41
    out = io.BytesIO()
    (screen.reduce(per) if per > 1 else screen).save(out, kept, quality=78)  # as the recorder keeps it
    crop = tuple(v // per for v in watched.rect)
    picture = Image.open(io.BytesIO(out.getvalue())).convert("RGB").crop(crop)
    a = np.asarray(w._alone(picture, 1.0, crop, per, watch.BLEED if kept == "JPEG" else 0)).astype(int)
    assert coloured(a).sum() < (25 if kept == "JPEG" else 1)  # at most a few stray pixels of JPEG's ripples (over 1000 before)
    assert (np.abs(a - 128).max(axis=2) < 12).mean() > 0.7  # and most of the video still shows


def test_no_line_of_another_window_shows_in_the_pictures_of_one_window():
    def grey_under_a_window(screen: Image.Image) -> None:
        screen.paste(screen.crop(PLAYER.rect).convert("L").convert("RGB"), PLAYER.rect[:2])  # a window without colour
        screen.paste((0, 255, 0), OVER.rect)

    p = Player()
    in_a_window(p, 4.5, lambda t: PLAYER.rect, [], front=grey_under_a_window)  # private_page() lies round it
    w = watcher(FakeRecorder(p, [Layout(0.0, (OVER, PLAYER, BROWSER))]))
    w.window = 41
    res = w._report("playing", 12, "")
    assert res.images
    for data, _ in res.images:  # any colour in them came from the window on top, or from round the watched one
        a = np.asarray(Image.open(io.BytesIO(data)).convert("RGB")).astype(int)
        assert coloured(a).sum() < 25 and (a.max(axis=2) > 40).mean() > 0.5  # and the window still shows


@pytest.mark.parametrize("window", [41, 0])
def test_the_first_picture_is_the_window_alone_or_the_whole_screen(monkeypatch, window):
    screen = private_page()
    screen.paste((40, 90, 160), PLAYER.rect)
    screen.paste(SECRET, OVER.rect)
    p = Player()
    p.rest(0.5, screen)
    rec = FakeRecorder(p, [Layout(0.0, (OVER, PLAYER, BROWSER))])
    rec.start, rec.ready = (lambda: None), threading.Event()
    rec.ready.set()
    monkeypatch.setattr(watch, "Recorder", lambda *args: rec)
    monkeypatch.setattr(capture, "monitors", lambda: [MON])
    w = watcher(rec)
    w.engine.cfg.sound = False
    w.engine.capture_view = lambda view: (screen, True)
    w.engine._remember = w.engine._sentinel = lambda: None
    w.window = window
    res = w._begin("")
    first = Image.open(io.BytesIO(res.images[0][0]))
    if window:
        assert "This is that window at this moment (420x260, at 100,40 of a 840x525" in res.text and "blacked out" in res.text
        assert first.size == (420, 260) and not secrets(res.images) and rec.follow == 41
    else:
        assert "This is the whole screen" in res.text and first.size == SCREEN and secrets(res.images) and rec.follow == 0


def test_watching_one_window_tells_nothing_about_the_others():
    before = page()
    before.paste((40, 90, 160), PLAYER.rect)
    after = before.copy()
    after.paste((230, 230, 230), (120, 80, 480, 260))  # a dialog opens in it
    p = Player()
    p.rest(0.5, before)
    p.rest(1.5, after)
    evs =[{"seq": n, "t": time.time(), "mono": 0.0, "kind": "title_changed", "hwnd": hwnd, "title": title, "process": "app.exe",
            "text": ""} for n, hwnd, title in ((1, 11, "A private tab"), (2, 41, "Notes *"))]
    for window in (41, 0):
        w = watcher(FakeRecorder(p, [Layout(0.0, (PLAYER, BROWSER))]))
        w.engine.events = SimpleNamespace(since=lambda n: [e for e in evs if e["seq"] > n], last_seq=2, render=EventMonitor.render)
        w.window = window
        text = w._report("playing", 12, "").text
        assert "SCREEN" in text and '"Notes *"' in text and ("A private tab" in text) == (not window)


def test_explains_a_black_window_that_is_watched(monkeypatch):
    screen = page()
    screen.paste((0, 0, 0), PLAYER.rect)  # protected video: other programs get a black picture of it
    p = Player()
    p.rest(1.0, screen)
    w = watcher(FakeRecorder(p, [Layout(0.0, (PLAYER, BROWSER))]))
    monkeypatch.setattr(watch.win32, "GetForegroundWindow", lambda: BROWSER.hwnd)
    assert w._black() == ""  # the window in front isn't black ...
    w.window = 41
    assert "#41 is mostly black" in w._black()  # ... but the one the AI watches is


def test_the_caption_goes_to_the_monitor_that_is_watched():
    p, _ = edit(1.0)
    w = watcher(FakeRecorder(p))
    assert "switched off" in w._caption("Nice cut!")
    said = []
    w.engine.overlay = SimpleNamespace(say=lambda *a: said.append(a))
    assert w._caption("  Nice\n cut! ") == "" and said == [("Nice cut!", 0, 0)] and w._caption("") == "" and len(said) == 1


def test_waiting(monkeypatch):
    p, _ = edit(3.0)
    rec = FakeRecorder(p)
    w = watcher(rec)
    clock = [p.now]
    monkeypatch.setattr(watch.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(watch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    assert w._wait(20.0) == "resting"
    w.seen = p.now - 1.0
    assert w._wait(4.0) == "quiet" and clock[0] - p.now >= watch.QUIET_WAIT
    w.seen = 0.0
    clock[0] = p.now - 3.0  # it is still playing
    assert w._wait(1.0) == "playing"
    rec.holds.append(Hold(p.now, None, "task_view"))
    assert w._wait(1.0) == "left"
    rec.alive = False
    assert w._wait(1.0) == "ended"
    assert math.isfinite(clock[0]) and capture.monitors()


def test_notices_the_end_soon_after_the_music_has_rung_out(monkeypatch):
    p, _ = edit(1.5, 1.5)  # from 1.0 to 4.0
    p.rest(5.0)
    w = watcher(FakeRecorder(p), np.concatenate([np.zeros(48000, np.float32), drums(5.5, 120), np.zeros(5 * 48000, np.float32)]))
    [text] = ask(w, p, 5.4)
    assert "It goes on" in text and w.clock.running
    clock = [5.4]
    monkeypatch.setattr(watch.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(watch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    w.recorder.tape = FakeRecorder(p).tape
    assert w._wait(4.0) == "resting" and 8.3 < clock[0] < 9.0
    [text] = ask(w, p, clock[0], why="resting")
    assert "come to rest at 0:05." in text and not w.clock.running
    assert "0:05." in w._finish(12, "").text.split("long")[0]


def test_a_still_picture_with_sound_is_not_the_end(monkeypatch):
    p, _ = edit(1.5, 1.5)
    p.rest(30.0)
    w = watcher(FakeRecorder(p), drums(p.now, 120))
    ask(w, p, 5.4)
    clock = [5.4]
    monkeypatch.setattr(watch.time, "perf_counter", lambda: clock[0])
    monkeypatch.setattr(watch.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    w.recorder.tape = FakeRecorder(p).tape
    assert w._wait(4.0) == "quiet"
    [text] = ask(w, p, clock[0], why="quiet")
    assert "still sound" in text and w.clock.running


def test_cancelling_a_call_ends_the_wait():
    p = Player()
    p.rest(1.0, page())
    w = watcher(FakeRecorder(p))
    w.seen = p.now
    threading.Timer(0.3, w.engine.cancelled.set).start()
    begun = time.perf_counter()
    with pytest.raises(Blocked, match="Cancelled"):
        w._wait(4.0)
    assert time.perf_counter() - begun < 2
