"""launch returns once the new window has its controls, so the next find or get_ui sees them.

A Store app (Calculator) first shows an empty frame and moves into it a moment later: the self-test once searched
Calculator for its buttons right after launch and found none.
"""

import threading
from types import SimpleNamespace

import pytest

from ycomputer_use import engine as emod
from ycomputer_use.capture import Monitor, View
from ycomputer_use.engine import Engine, Result
from ycomputer_use.uia import UIA, Node

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 1.0)
FRAME, CORE = 500, 501


def node(role, name="", rect=(0, 0, 10, 10), children=()):
    return Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=False, focused=False,
                focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
                password=False, aid="", cls="", hwnd=FRAME, top=FRAME, rid=None, children=list(children))


def window(n_buttons: int) -> Node:
    return node("Window", "app", (0, 0, 400, 300),
                [node("Button", f"b{i}", (10 * i, 10, 10 * i + 8, 20)) for i in range(n_buttons)])


@pytest.fixture
def run(monkeypatch):
    """launch() on a fake clock. `buttons(hwnd, t)` says how many controls the app part has at time t (None = it
    doesn't answer); the Store app's CoreWindow moves into the frame at `core_at`."""
    st = SimpleNamespace(t=0.0, appears_at=1.0, core_at=None, cls="Notepad", buttons=lambda hwnd, t: 3, looks=[])
    monkeypatch.setattr(emod, "time", SimpleNamespace(monotonic=lambda: st.t,
                                                      sleep=lambda s: setattr(st, "t", st.t + s)))
    monkeypatch.setattr(emod.win32, "FindWindowExW", lambda parent, after, cls, title: (
        CORE if parent == FRAME and cls == "Windows.UI.Core.CoreWindow" and st.core_at is not None
        and st.t >= st.core_at else None))

    def windows():
        return [SimpleNamespace(hwnd=FRAME, title="App", cls=st.cls, label=lambda: '"App" #500')] \
            if st.t >= st.appears_at else []

    def try_snapshot(hwnd, timeout):
        st.looks.append((hwnd, round(st.t, 2)))
        n = st.buttons(hwnd, st.t)
        st.t += 0.1  # a look takes a moment
        return None if n is None else window(n)

    eng = Engine.__new__(Engine)
    eng.view = lambda: VIEW
    eng.desk = SimpleNamespace(windows=windows, launch=lambda target, args: f"started {target}",
                               focus=lambda w: None)
    eng.guard = SimpleNamespace(checkpoint=lambda *a: None)
    eng._is_client_window = lambda w: False
    eng._action = lambda kind, body, **k: Result(body()[0])
    eng.uia = SimpleNamespace(try_snapshot=try_snapshot)

    def go(wait=10.0):
        st.res = eng.launch("app", wait=wait)
        return st.res.text

    st.go = go
    return st


def test_a_window_with_its_controls_is_handed_over_once_they_hold_still(run):
    text = run.go()
    assert text == 'started app; new window "App" #500'
    assert {h for h, _ in run.looks} == {FRAME} and len(run.looks) == 3 and run.t < 1.4 + 1.0


def test_a_window_whose_controls_are_still_coming_is_waited_for(run):
    run.buttons = lambda hwnd, t: 0 if t < 2.2 else (5 if t < 2.8 else 12)
    text = run.go()
    assert "still loading" not in text and run.t >= 2.8
    assert run.buttons(FRAME, run.looks[-1][1]) == run.buttons(FRAME, run.looks[-2][1]) == 12


def test_a_window_that_shows_its_page_a_second_late_is_waited_for(run):
    run.buttons = lambda hwnd, t: 0 if t < 2.6 else 30
    text = run.go()
    assert "still loading" not in text and run.buttons(FRAME, run.looks[-1][1]) == 30


def test_a_game_with_no_controls_is_waited_for_only_briefly(run):
    run.buttons = lambda hwnd, t: 0
    text = run.go()
    assert "still loading" not in text and run.t < 1.4 + Engine.LOAD_STEADY[0] + 0.5


def test_a_store_app_is_read_once_it_has_moved_into_its_frame(run):
    run.cls, run.core_at = "ApplicationFrameWindow", 2.5
    run.buttons = lambda hwnd, t: 0 if t < 3.0 else 40  # its splash screen first, then the calculator
    text = run.go()
    assert "still loading" not in text
    assert {h for h, _ in run.looks} == {CORE}, "only the app part is read, never the empty frame"
    assert run.looks[0][1] >= 2.5 and run.t >= 3.0


def test_a_store_app_that_shows_nothing_in_time_says_it_is_still_loading(run):
    run.cls, run.core_at = "ApplicationFrameWindow", 2.0
    run.buttons = lambda hwnd, t: 0
    text = run.go(wait=10)
    assert text.endswith("It is still loading: wait_for(condition='element', query=...) for a control you need "
                         "before using it.")
    assert 1.0 + 0.4 + Engine.LOAD_WAIT <= run.t <= 1.0 + 0.4 + Engine.LOAD_WAIT + 0.5


def test_an_app_that_does_not_answer_yet_is_not_waited_for_long(run):
    run.buttons = lambda hwnd, t: None
    text = run.go()
    assert "still loading" in text and len(run.looks) == 1


def test_a_window_that_came_late_still_gets_a_look(run):
    run.appears_at = 9.9
    text = run.go(wait=10)
    assert "still loading" not in text and len(run.looks) == 3


def test_no_window_means_no_looks(run):
    run.appears_at = 99
    text = run.go(wait=3)
    assert "no new window appeared" in text and run.looks == []


def test_looking_at_a_starting_app_does_not_mark_it_slow():
    """A window marked slow is left out of find and get_ui for 90 s: a look while it starts must never do that."""
    u = UIA.__new__(UIA)
    u.slow = {}
    release = threading.Event()

    def fetch(hwnd):
        t = threading.Thread(target=release.wait, daemon=True)
        t.start()
        return t, {}

    u._fetch = fetch
    try:
        assert u.try_snapshot(42, timeout=0.05) is None
        assert u.slow == {}
    finally:
        release.set()

    def failing(hwnd):
        t = threading.Thread(target=lambda: None)
        t.start()
        return t, {"e": RuntimeError("gone")}

    u._fetch = failing
    assert u.try_snapshot(42, timeout=0.05) is None and u.slow == {}
