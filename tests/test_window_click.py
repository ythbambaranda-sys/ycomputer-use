"""click(window=, x, y): a spot in the picture screenshot(window=) gave of one window, found again on the screen.

That picture has its own size, so for things an app draws itself, with no text and no element id, an AI would otherwise
have to turn the picture's pixels into full-screenshot pixels by hand.
"""

from types import SimpleNamespace

import pytest
from PIL import Image

from ycomputer_use import engine as emod
from ycomputer_use.capture import Monitor, View
from ycomputer_use.engine import Engine, Result
from ycomputer_use.guard import Blocked
from ycomputer_use.tools import BY_NAME
from ycomputer_use.uia import Node
from ycomputer_use.windows import ToolFailure

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 0.5)  # full screenshots are half size
APP, OTHER, MENU = 10, 20, 30
INFO = {APP: (1, "Canvas app", "AppClass"), OTHER: (2, "Other", "OtherClass"), MENU: (1, "", "#32768")}


@pytest.fixture
def app(monkeypatch):
    st = SimpleNamespace(z=[APP, OTHER], minimized=set(), stuck=False, clicks=[], raised=[], searched=[],
                         rect={APP: (100, 100, 500, 400), OTHER: (300, 250, 700, 600), MENU: (120, 140, 220, 240)})
    monkeypatch.setattr(emod.win32, "window_pid", lambda h: INFO[h][0])
    monkeypatch.setattr(emod.win32, "window_text", lambda h: INFO[h][1])
    monkeypatch.setattr(emod.win32, "class_name", lambda h: INFO[h][2])
    monkeypatch.setattr(emod.win32, "process_name", lambda pid: f"app{pid}.exe")
    monkeypatch.setattr(emod.win32, "raw_window_rect", lambda h: st.rect[h])
    monkeypatch.setattr(emod, "OWN_HWNDS", set())
    monkeypatch.setattr(emod.capture, "print_window", lambda h: (Image.effect_noise(size(st.rect[h]), 50).convert("RGB"),
                                                                 st.rect[h]))

    def size(rect):
        return rect[2] - rect[0], rect[3] - rect[1]

    def win(hwnd):
        pid, title, cls = INFO[hwnd]
        away = hwnd in st.minimized
        return SimpleNamespace(hwnd=hwnd, pid=pid, title=title, cls=cls, process=f"app{pid}.exe", shell=False,
                               rect=(-32000, -32000, -31840, -31972) if away else st.rect[hwnd], minimized=away,
                               label=lambda: f'"{title}" #{hwnd}')

    def window_at(x, y):
        return next((h for h in st.z if h not in st.minimized and st.rect[h][0] <= x < st.rect[h][2]
                     and st.rect[h][1] <= y < st.rect[h][3]), 0)

    def front(hwnd):
        st.raised.append(hwnd)
        st.minimized.discard(hwnd)
        if not st.stuck:
            st.z = [hwnd] + [h for h in st.z if h != hwnd]

    def snapshot_many(hwnds, timeout):
        st.searched.append(list(hwnds))
        return [(h, node("Window", INFO[h][1], children=[node("Button", "Save", (140, 140, 200, 170), 5, top=h)]), None)
                for h in hwnds]

    names = {"Canvas app": APP, "Other": OTHER}
    eng = Engine.__new__(Engine)
    eng.cfg = SimpleNamespace(max_width=1280, max_height=800, image_format="png")
    eng.view = lambda: VIEW
    eng.guard = SimpleNamespace(on_screen_now=lambda: True, status_line=lambda: "status")
    eng.events = SimpleNamespace(last_seq=0)
    eng.desk = SimpleNamespace(resolve=lambda w: win(names[w] if w in names else int(w.lstrip("#"))), window_at=window_at,
                               foreground=lambda: win(st.z[0]), popups_over=lambda w: [], taskbar=lambda: win(OTHER),
                               windows=lambda **k: [win(h) for h in st.z], visible_to_agent=lambda h: True,
                               _info=lambda h, d=None: win(h), desktop_of=lambda h: None)
    eng.uia = SimpleNamespace(element_at=lambda *a: None, snapshot_many=snapshot_many)
    eng.capture_view = lambda view, rect: (Image.new("RGB", size(rect)), True)
    eng.mouse = SimpleNamespace(click=lambda sx, sy, *a: st.clicks.append((sx, sy)))
    eng.client_pids, eng._pictures, eng._seen_layout, eng._odd_shapes, eng._seen_fg = {}, {}, None, set(), 0
    eng._front = front
    eng._element_point = lambda n: ((n.rect[0] + n.rect[2]) // 2, (n.rect[1] + n.rect[3]) // 2)
    eng._action = lambda kind, body, *a, **k: (lambda done: Result(done[0], point=done[1]))(body())
    st.eng = eng
    return st


def node(role, name="", rect=(0, 0, 10, 10), nid=0, top=APP, children=()):
    n = Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=False, focused=False,
             focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
             password=False, aid="", cls="", hwnd=top, top=top, rid=None, children=list(children))
    n.id = nid
    return n


def test_a_spot_in_the_picture_is_clicked_where_the_window_is(app):
    app.eng.screenshot(window="Canvas app")
    res = app.eng.click(window="Canvas app", x=240, y=65)
    assert app.clicks == [(340, 165)]
    assert res.text == 'Clicked at 170,82 (240,65 in the picture of "Canvas app" #10)'


def test_a_picture_made_smaller_is_scaled_back(app):
    app.eng.cfg.max_width = app.eng.cfg.max_height = 200  # the 400x300 window comes as 200x150
    app.eng.screenshot(window="Canvas app")
    app.eng.click(window="#10", x=120, y=32)
    assert app.clicks == [(341, 165)]  # the middle of that picture pixel


def test_a_window_that_moved_since_is_clicked_at_its_new_place(app):
    app.eng.screenshot(window="Canvas app")
    app.rect[APP] = (500, 300, 900, 600)
    app.eng.click(window="Canvas app", x=240, y=65)
    assert app.clicks == [(740, 365)]


def test_a_window_that_changed_size_needs_a_new_picture(app):
    app.eng.screenshot(window="Canvas app")
    app.rect[APP] = (100, 100, 520, 400)
    with pytest.raises(ToolFailure, match='changed size since that picture.*screenshot\\(window="#10"\\)'):
        app.eng.click(window="Canvas app", x=240, y=65)
    assert app.clicks == []


def test_without_a_picture_it_asks_for_one(app):
    app.eng.screenshot(window="Other")
    with pytest.raises(ToolFailure, match='there is none yet: call screenshot\\(window="#10"\\) first'):
        app.eng.click(window="Canvas app", x=240, y=65)
    assert app.clicks == []


def test_full_screenshot_pixels_past_the_picture_are_refused(app):
    app.eng.screenshot(window="Canvas app")
    with pytest.raises(ToolFailure, match=r"\(450,120\) is outside the picture .* \(0..399, 0..299\)"):
        app.eng.click(window="Canvas app", x=450, y=120)
    assert app.clicks == []


def test_a_window_covered_at_that_spot_comes_to_the_front_first(app):
    app.z = [OTHER, APP]
    app.eng.screenshot(window="Canvas app")
    app.eng.click(window="Canvas app", x=50, y=50)  # this corner of it shows
    assert app.raised == [] and app.clicks == [(150, 150)]
    app.eng.click(window="Canvas app", x=250, y=200)
    assert app.raised == [APP] and app.clicks[1:] == [(350, 300)]


def test_a_spot_that_stays_covered_is_not_clicked(app):
    app.z, app.stuck = [OTHER, APP], True  # an always-on-top window, or the app's own dialog
    app.eng.screenshot(window="Canvas app")
    with pytest.raises(ToolFailure, match='covered by "Other" #20'):
        app.eng.click(window="Canvas app", x=250, y=200)
    assert app.clicks == []


def test_a_window_minimized_since_is_restored(app):
    app.eng.screenshot(window="Canvas app")
    app.minimized.add(APP)
    app.eng.click(window="Canvas app", x=240, y=65)
    assert app.raised == [APP] and app.clicks == [(340, 165)]


def test_a_menu_that_closed_since_the_picture_is_not_clicked_through(app):
    app.z = [MENU, APP, OTHER]
    app.eng.screenshot(window="Canvas app")  # with the menu open on it
    app.z = [APP, OTHER]
    with pytest.raises(Blocked, match="The screen changed since your last look"):
        app.eng.click(window="Canvas app", x=40, y=60)
    assert app.clicks == []


def test_a_name_is_looked_for_only_in_that_window(app):
    app.z = [OTHER, APP]
    res = app.eng.click(window="Canvas app", name="Save")
    assert app.raised == [APP] and app.searched == [[APP]]  # neither the window that was in front nor the taskbar
    assert app.clicks == [(170, 155)] and "[5] Button" in res.text


def test_the_schema_and_a_batch_step_take_the_window():
    assert "pixels of its own picture" in BY_NAME["click"].input_schema()["properties"]["window"]["description"]
    steps = BY_NAME["batch"].input_schema()["properties"]["steps"]["items"]["properties"]
    assert "click: x,y are pixels of that window's own picture" in steps["window"]["description"]
    eng, got = Engine.__new__(Engine), []
    eng.click = lambda **kw: got.append(kw) or Result("clicked")
    eng.batch([{"tool": "click", "window": "Canvas app", "x": 240, "y": 65}])
    assert (got[0]["window"], got[0]["x"], got[0]["y"]) == ("Canvas app", 240, 65)
