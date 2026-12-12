"""screenshot(window=): a closer look at one window, even covered or with the agent desktop away; drag by element."""

from types import SimpleNamespace

import pytest
from PIL import Image

from ycomputer_use import engine as emod
from ycomputer_use.capture import Monitor, View
from ycomputer_use.engine import Engine, Result
from ycomputer_use.tools import BY_NAME
from ycomputer_use.uia import Node
from ycomputer_use.windows import ToolFailure

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 1.0)
APP, COVER, WIDE, AWAY = 10, 20, 40, 50
WINDOWS = {  # hwnd: (pid, title, class, rect)
    APP: (1, "Canvas app", "AppClass", (100, 100, 500, 400)),
    COVER: (2, "Cover", "CoverClass", (300, 250, 700, 600)),
    WIDE: (3, "Wide", "WideClass", (800, 100, 1200, 400)),  # half of it is past the monitor's right edge
    AWAY: (4, "Elsewhere", "AwayClass", (1100, 100, 1400, 400)),  # not on this monitor at all
}


def node(role, name="", rect=(0, 0, 10, 10), nid=0, top=APP, children=()):
    n = Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=False, focused=False,
             focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
             password=False, aid="", cls="", hwnd=top, top=top, rid=None, children=list(children))
    n.id = nid
    return n


@pytest.fixture
def shot(monkeypatch):
    st = SimpleNamespace(z=[APP], on_screen=True, minimized=False, captured=[], printed=[], marks=[], labels=[],
                         roots={})
    monkeypatch.setattr(emod.win32, "window_pid", lambda h: WINDOWS[h][0])
    monkeypatch.setattr(emod.win32, "window_text", lambda h: WINDOWS[h][1])
    monkeypatch.setattr(emod.win32, "class_name", lambda h: WINDOWS[h][2])
    monkeypatch.setattr(emod.win32, "process_name", lambda pid: f"app{pid}.exe")
    monkeypatch.setattr(emod, "OWN_HWNDS", set())

    def print_window(h):
        st.printed.append(h)
        l, t, r, b = WINDOWS[h][3]
        img = Image.new("RGB", (r - l, b - t), "white")
        img.putpixel((0, 0), (255, 0, 0))  # not one flat colour: the window really drew itself
        return img, WINDOWS[h][3]

    monkeypatch.setattr(emod.capture, "print_window", print_window)
    monkeypatch.setattr(emod.capture, "draw_marks",
                        lambda img, boxes, avoid=(), bounds=None: (st.marks.extend(boxes), st.labels.extend(avoid)))

    def win(hwnd):
        pid, title, cls, rect = WINDOWS[hwnd]
        return SimpleNamespace(hwnd=hwnd, pid=pid, title=title, cls=cls, rect=rect, minimized=st.minimized,
                               label=lambda: f'"{title}" #{hwnd}')

    def capture_view(view, rect):
        st.captured.append(rect)
        return Image.new("RGB", (rect[2] - rect[0], rect[3] - rect[1]), "blue"), st.on_screen

    eng = Engine.__new__(Engine)
    eng.cfg = SimpleNamespace(max_width=1280, max_height=800, image_format="png")
    eng.view = lambda: VIEW
    eng._pictures = {}
    eng.guard = SimpleNamespace(on_screen_now=lambda: st.on_screen, status_line=lambda: "status")
    eng.desk = SimpleNamespace(resolve=lambda w: win({"": APP, "Canvas app": APP, "Wide": WIDE, "Elsewhere": AWAY}[w]),
                               window_at=lambda x, y: next((h for h in st.z if WINDOWS[h][3][0] <= x < WINDOWS[h][3][2]
                                                            and WINDOWS[h][3][1] <= y < WINDOWS[h][3][3]), 0),
                               _info=lambda h, d=None: win(h), desktop_of=lambda h: None)
    eng.uia = SimpleNamespace(snapshot=lambda hwnd: st.roots[hwnd])
    eng._remember = lambda: win(APP) if st.on_screen else None
    eng.capture_view = capture_view
    st.eng = eng
    return st


def picture(res: Result) -> Image.Image:
    import io

    assert len(res.images) == 1
    return Image.open(io.BytesIO(res.images[0][0]))


def test_a_window_nothing_covers_is_taken_from_the_screen(shot):
    res = shot.eng.screenshot(window="Canvas app")
    assert shot.captured == [(100, 100, 500, 400)] and shot.printed == []
    assert picture(res).size == (400, 300)
    assert res.text.startswith('Picture of "Canvas app" #10 alone, 400x300 (its real size). Click a spot in it with '
                               'click(window="#10", x=, y=) in this picture\'s pixels')
    assert "x,y for scroll, drag and move_mouse mean the full screenshot, where this window spans 100,100 to 500,400" in \
        res.text


def test_a_covered_window_shows_itself_not_what_covers_it(shot):
    shot.z = [COVER, APP]
    res = shot.eng.screenshot(window="Canvas app")
    assert shot.printed == [APP] and shot.captured == []
    assert picture(res).getpixel((0, 0)) == (255, 0, 0)
    assert "this picture is the window's own image of itself, not the screen" in res.text


def test_away_from_the_agent_desktop_the_window_still_shows_itself(shot):
    shot.on_screen = False
    res = shot.eng.screenshot(window="Canvas app")
    assert shot.printed == [APP] and shot.captured == []
    assert "the agent desktop is not on screen; this picture is the window's own image" in res.text


def test_a_big_window_is_made_to_fit(shot):
    shot.eng.cfg.max_width = shot.eng.cfg.max_height = 200
    res = shot.eng.screenshot(window="Canvas app")
    assert picture(res).size == (200, 150) and "(x0.50 of its real size)" in res.text


def test_marks_number_that_windows_elements_in_the_picture(shot):
    shot.eng.cfg.max_width = shot.eng.cfg.max_height = 200
    shot.roots[APP] = node("Window", "Canvas app", (100, 100, 500, 400), children=[
        node("Button", "Count me", (140, 150, 240, 180), nid=3),
        node("CheckBox", "Enable option", (380, 350, 520, 390), nid=4)])  # runs past the window's right edge
    res = shot.eng.screenshot(window="Canvas app", marks=True)
    assert shot.marks == [(3, (20, 25, 70, 40)), (4, (140, 125, 200, 145))]
    assert "Marked elements (2;" in res.text and '[3] Button "Count me"' in res.text and "[4] CheckBox" in res.text
    assert "@" not in res.text  # full-screenshot positions would not match this picture


def test_marks_give_the_canvas_an_id_to_drag_on(shot):
    shot.roots[APP] = node("Window", "Canvas app", (100, 100, 500, 400), children=[
        node("Button", "Count me", (140, 150, 240, 180), nid=3),
        node("Pane", "Canvas", (200, 200, 480, 380), nid=7)])
    res = shot.eng.screenshot(window="Canvas app", marks=True)
    assert shot.marks == [(3, (40, 50, 140, 80)), (7, (100, 100, 380, 280))]
    assert '[7] Pane "Canvas"' in res.text and "drag(element=ID, ...)" in res.text


def test_the_badges_are_told_where_the_window_shows_text_labels(shot):
    shot.roots[APP] = node("Window", "Canvas app", (100, 100, 500, 400), children=[
        node("Text", "Name:", (120, 120, 170, 136)),
        node("Edit", "Name", (120, 138, 320, 160), nid=4),
        node("Text", "", (120, 170, 170, 186)),  # nothing written: nothing to hide
        node("Text", "Past the edge", (480, 300, 600, 320))])  # partly outside the window: only its part shows
    shot.eng.screenshot(window="Canvas app", marks=True)
    assert shot.marks == [(4, (20, 38, 220, 60))]
    assert shot.labels == [(20, 20, 70, 36), (380, 200, 400, 220)]


def test_a_window_that_does_not_answer_still_gets_its_picture(shot):
    def hung(hwnd):
        raise ToolFailure("not answering")

    shot.eng.uia = SimpleNamespace(snapshot=hung)
    res = shot.eng.screenshot(window="Canvas app", marks=True)
    assert len(res.images) == 1 and "Nothing is marked: this window is not answering" in res.text


def test_only_the_part_on_this_monitor_is_shown_and_marked(shot):
    shot.roots[WIDE] = node("Window", "Wide", (800, 100, 1200, 400), top=WIDE, children=[
        node("Button", "Here", (850, 150, 950, 180), nid=6, top=WIDE),
        node("Button", "Past the edge", (1050, 150, 1150, 180), nid=7, top=WIDE)])
    res = shot.eng.screenshot(window="Wide", marks=True)
    assert shot.captured == [(800, 100, 1000, 400)] and picture(res).size == (200, 300)
    assert [m[0] for m in shot.marks] == [6] and "[7]" not in res.text


def test_a_minimized_window_or_one_on_another_monitor_is_refused(shot):
    with pytest.raises(ToolFailure, match="not on the monitor being viewed"):
        shot.eng.screenshot(window="Elsewhere")
    shot.minimized = True
    with pytest.raises(ToolFailure, match="minimized"):
        shot.eng.screenshot(window="Canvas app")


def test_the_grid_is_in_the_pictures_own_pixels(shot):
    plain, grid = picture(shot.eng.screenshot(window="Canvas app")), picture(shot.eng.screenshot(window="Canvas app",
                                                                                                grid=True))
    changed = {x for x in range(400) if plain.getpixel((x, 250)) != grid.getpixel((x, 250))}
    assert changed == {100, 200, 300}  # 250 is between the labels along the top and the horizontal lines


# ------------------------------------------------------------------ drag: each end by element id or by x,y
@pytest.fixture
def drags():
    st = SimpleNamespace(done=[], checks=[], reach=True, points={4: (150, 160), 7: (420, 380)})
    nodes = {4: node("ListItem", "report.pdf", nid=4, top=APP), 7: node("TreeItem", "Archive", nid=7, top=COVER)}
    eng = Engine.__new__(Engine)
    eng.view = lambda: VIEW
    eng.uia = SimpleNamespace(get=lambda i: nodes[i])
    eng._element_point = lambda n: st.points[n.id]
    eng._reaches = lambda point, top: st.reach
    eng._check_target_window = lambda sx, sy, from_pixels=False: st.checks.append(((sx, sy), from_pixels))
    eng.mouse = SimpleNamespace(drag=lambda *a: st.done.append(a))
    eng._action = lambda kind, body, *a, **k: (lambda text_point: Result(text_point[0], point=text_point[1]))(body())
    st.eng = eng
    return st


def test_drag_one_element_onto_another(drags):
    res = drags.eng.drag(element=4, to_element=7)
    assert drags.done == [(150, 160, 420, 380, "left", 0.5)]
    assert res.text == 'Dragged from [4] ListItem "report.pdf" to [7] TreeItem "Archive"'
    assert drags.checks == [((150, 160), False), ((420, 380), False)]


def test_drag_an_element_to_a_point_and_the_old_way(drags):
    drags.eng.drag(element=4, x2=300, y2=200)
    drags.eng.drag(x1=10, y1=20, x2=30, y2=40, duration=1.0)
    assert drags.done == [(150, 160, 300, 200, "left", 0.5), (10, 20, 30, 40, "left", 1.0)]
    assert drags.checks[1] == ((300, 200), True) and drags.checks[2:] == [((10, 20), True), ((30, 40), True)]


def test_a_drag_needs_both_ends(drags):
    with pytest.raises(ToolFailure, match="give the drag's end: to_element or x2,y2"):
        drags.eng.drag(element=4)
    with pytest.raises(ToolFailure, match="give the drag's start: element or x1,y1"):
        drags.eng.drag(to_element=7)
    assert drags.done == []


def test_a_start_the_drop_targets_window_now_covers_is_not_dragged(drags):
    drags.reach = False
    with pytest.raises(ToolFailure, match="overlap"):
        drags.eng.drag(element=4, to_element=7)
    assert drags.done == []


def test_drag_by_element_in_a_batch_and_in_the_schema():
    schema = BY_NAME["drag"].input_schema()
    assert "required" not in schema and {"element", "to_element"} <= set(schema["properties"])
    eng = Engine.__new__(Engine)
    got = []
    eng.drag = lambda **kw: got.append(kw) or Result("dragged")
    eng.batch([{"tool": "drag", "element": 4, "to_element": 7}])
    assert got[0]["element"] == 4 and got[0]["to_element"] == 7 and got[0]["x1"] == -1
    items = BY_NAME["batch"].input_schema()["properties"]["steps"]["items"]
    assert "to_element" in items["properties"]
