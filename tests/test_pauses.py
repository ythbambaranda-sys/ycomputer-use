"""An action answers soon, because the AI thinks for a second or more before its next step anyway. Two things must stay
true all the same: the AI hears of everything an app does, and a step that follows at once finds an app that had its time.
"""

import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
import quiet_app as qa

from ycomputer_use import engine as emod
from ycomputer_use import inputs, win32
from ycomputer_use.engine import Engine
from ycomputer_use.events import EventMonitor
from ycomputer_use.inputs import Mouse, parse_sequence

SOON, DONE = Engine.SOON, Engine.DONE


# ------------------------------------------------------------------ with a real app and Windows' real events
@pytest.fixture(scope="module")
def app():
    child = subprocess.Popen([sys.executable, str(Path(qa.__file__))], stdout=subprocess.PIPE, text=True,
                             creationflags=subprocess.CREATE_NO_WINDOW)
    main = int(child.stdout.readline())
    win = SimpleNamespace(hwnd=main, pid=win32.window_pid(main))
    guard = SimpleNamespace(desktop_active=lambda: True, set_current_desktop=lambda d: None, last_switch=0.0)
    desk = SimpleNamespace(visible_to_agent=lambda h: win32.window_pid(h) == win.pid, forget=lambda h: None,
                           windows=list, foreground=lambda: win, window_at=lambda x, y: main)
    feed = EventMonitor(guard, desk)
    feed.start()
    assert feed.ready.wait(5)
    eng = Engine.__new__(Engine)
    eng.desk, eng.events, eng._told = desk, feed, (0, 0.0)

    def click(how: int, ms: int = 0, quiet: float = SOON, max_wait: float = 3.0):
        """(whether the app answers again, whether its dialog was noticed, seconds)"""
        obs, start = eng._obs_begin(), time.perf_counter()
        win32.PostMessageW(main, qa.CLICK, how, ms)
        ready = eng._settle(obs, (0, 0), quiet, max_wait)
        took = time.perf_counter() - start
        told = [e["title"] for e in feed.since(obs["seq"]) if e["kind"] == "window_opened"]
        time.sleep(max(0.0, ms / 1000 + 0.1 - took))  # let it finish
        win32.PostMessageW(main, qa.CLICK, qa.CLOSES, 0)
        win32.answers(main, 5)
        time.sleep(0.1)
        return ready, told == ["Dialog"], took

    yield SimpleNamespace(click=click, feed=feed, main=main, pid=win.pid)
    feed.stop()
    win32.PostMessageW(main, win32.WM_CLOSE, 0, 0)
    child.wait(5)


def test_a_step_without_a_reaction_is_answered_soon(app):
    ready, told, took = min((app.click(qa.NOTHING) for _ in range(3)), key=lambda r: r[2])
    assert ready and not told and SOON <= took < 0.25


def test_a_dialog_the_app_works_on_for_long_is_waited_for(app):
    ready, told, took = app.click(qa.WORKS, 600)  # far longer than SOON and DONE, and nothing shows meanwhile
    assert ready and told and took > 0.6


def test_once_the_app_is_done_its_dialog_gets_a_moment_to_show(app):
    ready, told, _ = app.click(qa.WORKS_ASIDE, 400)
    assert ready and told


def test_a_dialog_is_waited_for_while_the_app_puts_it_together(app):
    ready, told, _ = app.click(qa.BUILDS, 600)
    assert ready and told


def test_anything_new_in_the_feed_starts_the_quiet_over(app):
    threading.Timer(0.1, app.feed._add, ("menu_opened",)).start()
    start = time.perf_counter()
    app.feed.wait_quiet(SOON, 3.0)
    assert 0.1 + SOON <= time.perf_counter() - start + 0.005 < 0.4


def test_windows_that_other_apps_make_do_not_hold_up_a_step(app):
    start = time.perf_counter()
    win32.PostMessageW(app.main, qa.CLICK, qa.BUILDS, 700)
    app.feed.wait_quiet(SOON, 3.0, apps={app.pid + 1})
    took = time.perf_counter() - start
    time.sleep(0.9 - took)
    win32.PostMessageW(app.main, qa.CLICK, qa.CLOSES, 0)
    assert took < 0.5


def test_an_app_that_stays_busy_does_not_hold_up_a_step_forever(app):
    ready, _, took = app.click(qa.BUSY, 1500, max_wait=0.5)
    assert not ready and 0.45 < took < 1.0


def test_an_app_that_never_stops_changing_does_not_either(app):
    _, _, took = app.click(qa.BUILDS, 1500, max_wait=0.5)
    assert 0.45 < took < 1.0


def test_a_window_that_is_gone_is_not_called_busy(app):
    assert win32.answers(app.main, 1.0)
    win32.PostMessageW(app.main, qa.CLICK, qa.BUSY, 400)
    time.sleep(0.05)
    assert not win32.answers(app.main, 0.1)
    assert win32.answers(app.main, 2.0)  # until it is done
    assert win32.answers(0x7FFFFFF0, 0.1)  # no window has this handle


def test_what_follows_at_once_finds_an_app_that_had_its_time(app):
    assert app.click(qa.ASIDE, 260, quiet=DONE)[1]


# ------------------------------------------------------------------ the engine around it, on a made-up clock
EDITOR, SAVE_AS = 10, 20
TITLES = {EDITOR: "Editor", SAVE_AS: "Save as"}


class Feed:
    """Stands in for the event feed: a wait for quiet takes exactly that long, and `soon` happens on the way."""

    def __init__(self, clock):
        self.clock, self.evs, self.waits, self.soon = clock, [], [], []

    last_seq = property(lambda self: len(self.evs))

    def add(self, hwnd, kind="window_opened"):
        self.evs.append({"seq": len(self.evs) + 1, "t": 0.0, "mono": self.clock.t, "kind": kind, "hwnd": hwnd,
                         "title": TITLES[hwnd], "process": "app.exe", "text": ""})

    def since(self, seq):
        return [e for e in self.evs if e["seq"] > seq]

    def wait_quiet(self, quiet, max_wait, apps=()):
        self.waits.append(round(quiet, 2))
        self.clock.run(quiet)

    def wait_new(self, seq, timeout):
        if not self.since(seq):
            self.clock.run(timeout)
        return self.since(seq)


@pytest.fixture
def world(monkeypatch):
    clock = SimpleNamespace(t=100.0, later=[], front=EDITOR, busy=0.0)

    def run(seconds):
        end = clock.t + seconds
        for at, do in sorted(clock.later, key=lambda x: x[0]):
            if at <= end:
                clock.later.remove((at, do))
                clock.t = at
                do()
        clock.t = end

    def answers(hwnd, timeout):
        wait, clock.busy = min(clock.busy, timeout), max(0.0, clock.busy - timeout)
        clock.run(wait)
        return not clock.busy

    clock.run, clock.slept = run, []
    monkeypatch.setattr(emod, "time", SimpleNamespace(monotonic=lambda: clock.t, time=lambda: clock.t,
                                                      sleep=lambda s: (clock.slept.append(s), run(s))))
    monkeypatch.setattr(emod.win32, "answers", answers)
    monkeypatch.setattr(emod.win32, "window_pid", lambda h: 1)
    monkeypatch.setattr(emod.win32, "raw_window_rect", lambda h: (0, 0, 9, 9))

    def win(hwnd):
        return SimpleNamespace(hwnd=hwnd, pid=1, title=TITLES[hwnd], minimized=False, label=lambda: f'"{TITLES[hwnd]}" #{hwnd}')

    eng = Engine.__new__(Engine)
    eng.events = Feed(clock)
    eng.guard = SimpleNamespace(wait_clear=lambda kind: None, check=lambda kind: None, hidden_by=lambda: "",
                                acting_scope=lambda sentinel: nullcontext(), on_screen_now=lambda: True,
                                agent_desktop=None, checkpoint=lambda *a: None)
    eng.lock = SimpleNamespace(hold=nullcontext)
    eng.desk = SimpleNamespace(foreground=lambda: win(clock.front), window_at=lambda x, y: clock.front,
                               windows=lambda **kw: [win(clock.front)])
    eng.asked_focus = []
    eng.uia = SimpleNamespace(focused=lambda hwnd: eng.asked_focus.append(hwnd))
    eng._told, eng._followed, eng._done_at, eng._seen_fg, eng._seen_layout = (0, 0.0), False, 0.0, EDITOR, []
    eng.screenshot = lambda **kw: emod.Result("Picture", images=[(b"png", "image/png")])
    eng.step = lambda **kw: eng._action("input", lambda: ("Did it.", None), **kw)

    def opens(after):
        def show():
            clock.front = SAVE_AS
            eng.events.add(SAVE_AS)
        clock.later.append((clock.t + after, show))

    clock.eng, clock.opens = eng, opens
    return clock


def test_the_ai_gets_its_answer_soon_but_a_picture_waits(world):
    eng = world.eng
    eng.step()
    eng.step(screenshot=True)
    assert eng.events.waits == [SOON, DONE]


def test_in_a_batch_only_the_last_step_is_answered_soon(world, monkeypatch):
    eng = world.eng
    for name in ("click", "type_text", "press_keys"):
        monkeypatch.setattr(eng, name, lambda **kw: eng.step(), raising=False)
    for name in ("scroll", "drag", "move_mouse", "element_action", "window_action", "launch", "wait_for", "clipboard_op",
                 "read_text"):
        monkeypatch.setattr(eng, name, None, raising=False)
    steps = [{"tool": "click", "element": 3}, {"tool": "press_keys", "keys": "ctrl+o"}, {"tool": "type_text", "text": "x"}]
    eng.batch(steps)
    assert eng.events.waits == [DONE, DONE, SOON]
    eng.events.waits.clear()
    eng.batch(steps, screenshot=True)
    assert eng.events.waits == [DONE] * 3
    eng.events.waits.clear()
    eng.step()  # and after a batch, a single step is quick again
    assert eng.events.waits == [SOON]


def test_shortcuts_with_the_windows_key_are_waited_for_longer(world, monkeypatch):
    eng = world.eng
    eng.keyboard = SimpleNamespace(press_sequence=lambda keys, repeat: 1)
    monkeypatch.setattr(eng, "_foreground_for_keys", lambda: eng.desk.foreground())
    for keys, quiet in (("ctrl+s", SOON), ("win", DONE), ("win+r", DONE), ("ctrl+a, ctrl+c", SOON)):
        assert parse_sequence(keys)
        eng.events.waits.clear()
        eng.press_keys(keys)
        assert eng.events.waits == [quiet], keys


def test_a_call_sent_along_with_an_action_waits_for_the_rest_of_the_time(world):
    eng = world.eng
    world.opens(after=0.3)  # later than the answer to the step, sooner than DONE
    res = eng.step()
    assert "Save as" not in res.text and eng._seen_fg == EDITOR
    eng._in_turn(lambda: None)
    assert eng.events.waits == [SOON, round(DONE - SOON, 2)]
    assert eng._seen_fg == SAVE_AS  # typing into the dialog that the step opened is not refused


def test_a_call_after_some_thinking_does_not_wait(world):
    eng = world.eng
    eng.step()
    world.run(1.0)
    eng._in_turn(lambda: None)
    assert eng.events.waits == [SOON]


def test_a_slow_reaction_is_told_with_the_next_step_and_only_once(world):
    eng = world.eng
    world.opens(after=0.9)
    assert "Save as" not in eng.step().text
    world.run(1.7)  # the AI thinks
    second = eng.step().text
    assert 'Between your last call and this step:\n  #1 -' in second and 'window opened: "Save as"' in second
    assert "What changed" not in second  # it was not this step that opened it
    assert "Between" not in eng.step().text


def test_what_the_ai_has_seen_or_what_is_long_past_is_not_told_as_late(world):
    eng = world.eng
    world.opens(after=0.9)
    eng.step()
    world.run(1.7)
    eng._remember()  # any look at the desktop: get_ui, list_windows, a screenshot ...
    assert "Between" not in eng.step().text
    world.opens(after=60)  # not from that step any more
    eng.step()
    world.run(120)
    res = eng.step().text
    assert "Between" not in res and "What changed" not in res


def test_a_page_that_keeps_changing_its_title_does_not_fill_the_answers(world):
    eng = world.eng
    eng.step()
    for _ in range(5):
        world.run(0.5)
        eng.events.add(EDITOR, "title_changed")
    assert "Between" not in eng.step().text
    world.run(0.5)
    eng.events.add(EDITOR, "title_changed")
    assert "title changed" in eng.wait_for(condition="event", timeout=30).text  # but it can be waited for


def test_waiting_for_an_event_finds_one_that_came_while_the_ai_was_thinking(world):
    eng = world.eng
    world.opens(after=0.9)
    eng.step()
    world.run(1.7)
    start = world.t
    res = eng.wait_for(condition="event", timeout=30)
    assert "Save as" in res.text and world.t == start
    assert "Timed out" in eng.wait_for(condition="event", timeout=30).text  # and not a second time


def test_an_app_that_is_still_busy_is_called_that(world):
    eng = world.eng
    world.busy = 9.0
    res = eng.step().text
    assert "still busy" in res and "No window-level change" not in res
    assert world.t - 100 <= 1.6 and not eng.asked_focus  # nor is it asked anything else, which would only hang
    world.busy = 0.0
    res = eng.step().text
    assert "still busy" not in res and "No window-level change" in res and eng.asked_focus


def test_a_window_that_is_in_front_already_does_not_have_to_come_up(world):
    eng = world.eng
    raised = []
    eng.desk._info = lambda hwnd, d: eng.desk.foreground()
    eng.desk.desktop_of = lambda hwnd: None
    eng.desk.focus = lambda win: raised.append(win.hwnd)
    eng.client_pids = {}
    eng.desk.in_front = lambda hwnd: True
    eng._front(EDITOR)
    assert not raised and not world.slept
    eng.desk.in_front = lambda hwnd: False
    eng._front(EDITOR)
    assert raised == [EDITOR] and sum(world.slept) >= 0.1


# ------------------------------------------------------------------ the mouse
def test_a_click_is_quick_but_still_a_real_movement(monkeypatch):
    log = []
    monkeypatch.setattr(inputs, "time", SimpleNamespace(sleep=lambda s: log.append(s)))
    monkeypatch.setattr(inputs, "_send", lambda batch: log.append({
        win32.MOUSEEVENTF_LEFTDOWN: "press", win32.MOUSEEVENTF_LEFTUP: "release"}.get(batch[0].mi.dwFlags, "move")))
    monkeypatch.setattr(inputs.win32, "cursor_pos", lambda: (0, 0))
    monkeypatch.setattr(inputs.win32, "SetCursorPos", lambda x, y: None)
    monkeypatch.setattr(inputs.win32, "GetSystemMetrics", lambda i: 0 if i == win32.SM_SWAPBUTTON else 1000)
    Mouse(SimpleNamespace(checkpoint=lambda *a: None)).click(300, 200)
    pauses = [x for x in log if isinstance(x, float)]
    assert sum(pauses) <= 0.1
    before = log[:log.index("press")]
    assert before.count("move") >= 3  # apps see the pointer travel ...
    hover = before[len(before) - before[::-1].index("move"):]
    assert sum(hover) >= 0.03  # ... and rest on the target for two frames of a game before the press
    assert log[log.index("press"):] == ["press", 0.015, "release"]
