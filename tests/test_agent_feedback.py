"""What an AI agent ran into on its first real try with the server, so it stays fixed."""

from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from ycomputer_use import engine as emod
from ycomputer_use import events as evmod
from ycomputer_use.capture import Monitor, View
from ycomputer_use.engine import Engine, Result
from ycomputer_use.events import EventMonitor
from ycomputer_use.tools import BY_NAME
from ycomputer_use.uia import Node, Renderer
from ycomputer_use.windows import ToolFailure

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 1.0)


# ------------------------------------------------------------------ batch: "tool" names the tool, "action" is its own
@pytest.fixture
def runs():
    eng = Engine.__new__(Engine)
    calls = []

    def fake(name):
        def fn(**kw):
            calls.append((name, kw))
            return Result(f"{name} done")
        return fn

    for name in ("click", "type_text", "press_keys", "scroll", "drag", "move_mouse", "element_action",
                 "window_action", "launch", "wait_for", "clipboard_op"):
        setattr(eng, name, fake(name))
    return SimpleNamespace(eng=eng, calls=calls)


def test_a_step_names_its_tool_and_keeps_its_own_action(runs):
    runs.eng.batch([{"tool": "element_action", "action": "toggle", "element": 4},
                    {"tool": "window_action", "action": "maximize", "window": "#12"},
                    {"tool": "clipboard", "action": "set", "text": "hi"},
                    {"tool": "click", "action": "click", "element": 3}])
    assert runs.calls[0] == ("element_action", {"element": 4, "action": "toggle", "value": ""})
    assert runs.calls[1][0] == "window_action" and runs.calls[1][1]["action"] == "maximize"
    assert runs.calls[2] == ("clipboard_op", {"action": "set", "text": "hi"})
    assert runs.calls[3][0] == "click" and runs.calls[3][1]["element"] == 3


def test_steps_written_the_older_way_still_work(runs):
    runs.eng.batch([{"action": "click", "element": 3}, {"action": "wait", "seconds": 0.5},
                    {"action": "wait_for", "condition": "seconds", "timeout": 0.2, "x": 3, "text": None}])
    assert [c[0] for c in runs.calls] == ["click", "wait_for", "wait_for"]
    assert runs.calls[1][1]["condition"] == "seconds" and runs.calls[1][1]["timeout"] == 0.5


def test_reading_the_clipboard_needs_no_action(runs):
    runs.eng.batch([{"tool": "clipboard"}, {"action": "clipboard"}])
    assert runs.calls == [("clipboard_op", {"action": "get", "text": ""})] * 2


@pytest.mark.parametrize("step, says", [
    ({"action": "toggle", "element": 4}, '{"tool": "element_action", "action": "toggle", ...}'),
    ({"action": "maximize", "window": "#12"}, '{"tool": "window_action", "action": "maximize", ...}'),
    ({"action": "focus", "element": 4}, "is an action of element_action and window_action"),
    ({"action": "element_action", "element": 4}, 'element_action needs its own "action"'),
    ({"tool": "clipboard", "text": "hi"}, 'clipboard needs its own "action"'),
    ({"tool": "element_action", "action": "wiggle", "element": 4}, "must be one of"),
    ({"tool": "teleport"}, "unknown tool 'teleport'"),
    ("click", "must be an object"),
])
def test_a_bad_step_is_caught_before_any_step_runs(runs, step, says):
    with pytest.raises(ToolFailure) as e:
        runs.eng.batch([{"tool": "click", "element": 3}, step])
    assert says in str(e.value) and str(e.value).startswith("step 2") and "Nothing was run." in str(e.value)
    assert runs.calls == []


def test_a_step_that_fails_while_running_stops_the_rest(runs):
    def broken(**kw):
        runs.calls.append(("type_text", kw))
        raise ToolFailure("no field there")

    runs.eng.type_text = broken
    res = runs.eng.batch([{"tool": "click", "element": 3}, {"tool": "type_text", "text": "x"},
                          {"tool": "press_keys", "keys": "enter"}])
    assert [c[0] for c in runs.calls] == ["click", "type_text"]
    assert "Step 2 type_text: FAILED - no field there" in res.text and "Stopped after step 2 of 3." in res.text


def test_the_step_schema_asks_for_the_tool_by_name():
    batch = BY_NAME["batch"]
    items = batch.input_schema()["properties"]["steps"]["items"]
    assert items["required"] == ["tool"] and "toggle" in items["properties"]["action"]["description"]
    assert '{"tool":"element_action","action":"toggle","element":4}' in batch.description


# ------------------------------------------------------------------ "What changed": one line per activation
@pytest.fixture
def feed(monkeypatch):
    titles = {10: "Test window", 20: "Other window"}
    for name, fn in {"GetAncestor": lambda h, flag: h, "window_text": lambda h: titles.get(h, ""),
                     "class_name": lambda h: "AppClass", "window_pid": lambda h: h,
                     "process_name": lambda pid: "app.exe", "IsWindowVisible": lambda h: True,
                     "ex_style": lambda h: 0}.items():
        monkeypatch.setattr(evmod.win32, name, fn)
    desk = SimpleNamespace(visible_to_agent=lambda h: True, forget=lambda h: None)
    return EventMonitor(SimpleNamespace(desktop_active=lambda: True), desk)


def in_front(feed) -> list[int]:
    return [e["hwnd"] for e in feed.since(0) if e["kind"] == "foreground"]


def test_one_activation_reported_several_times_is_one_event(feed):
    for hwnd in (10, 10, 10, 20, 20, 10):
        feed._foreground(hwnd)
    assert in_front(feed) == [10, 20, 10]
    lines = EventMonitor.render(feed.since(0))
    assert sum("now in front" in ln for ln in lines) == 3


def test_a_window_that_was_hidden_and_comes_back_is_news_again(feed):
    w = evmod.win32
    feed._foreground(10)
    feed._on_event(None, w.EVENT_OBJECT_HIDE, 10, w.OBJID_WINDOW, w.CHILDID_SELF, 0, 0)
    feed._foreground(10)
    assert in_front(feed) == [10, 10]


# ------------------------------------------------------------------ read_text(window=): that window, not what covers it
# hwnd: (pid, title, class, rect)
WINDOWS = {
    10: (1, "Target", "TargetClass", (100, 100, 500, 400)),
    20: (2, "Cover", "CoverClass", (300, 250, 700, 600)),  # over the target's bottom-right corner
    30: (1, "", "#32768", (120, 120, 200, 200)),  # a menu of the target's own app
    99: (5, "", "Overlay", (100, 100, 150, 150)),  # this server's own overlay
}


def own_image(size=(400, 300), blank=False):
    img = Image.new("RGB", size, "white")
    if not blank:
        ImageDraw.Draw(img).rectangle((20, 20, 120, 40), fill="black")
        img.putpixel((0, 0), (255, 0, 0))
    return img


@pytest.fixture
def screen(monkeypatch):
    state = SimpleNamespace(z=[10], on_screen=True, sampled=0, printed=[], own=own_image())
    monkeypatch.setattr(emod.win32, "window_pid", lambda h: WINDOWS[h][0])
    monkeypatch.setattr(emod.win32, "window_text", lambda h: WINDOWS[h][1])
    monkeypatch.setattr(emod.win32, "class_name", lambda h: WINDOWS[h][2])
    monkeypatch.setattr(emod.win32, "process_name", lambda pid: f"app{pid}.exe")
    monkeypatch.setattr(emod, "OWN_HWNDS", {99})

    def print_window(hwnd):
        state.printed.append(hwnd)
        return (state.own, WINDOWS[hwnd][3]) if state.own is not None else None

    monkeypatch.setattr(emod.capture, "print_window", print_window)

    def at(x, y):
        state.sampled += 1
        return next((h for h in state.z if WINDOWS[h][3][0] <= x < WINDOWS[h][3][2]
                     and WINDOWS[h][3][1] <= y < WINDOWS[h][3][3]), 0)

    def info(hwnd, _desktop=None, minimized=False):
        pid, title, cls, rect = WINDOWS[hwnd]
        return SimpleNamespace(hwnd=hwnd, pid=pid, title=title, cls=cls, rect=rect, minimized=minimized,
                               label=lambda: f'"{title}" #{hwnd}')

    eng = Engine.__new__(Engine)
    eng.guard = SimpleNamespace(on_screen_now=lambda: state.on_screen)
    eng.desk = SimpleNamespace(window_at=at, resolve=lambda w: info(10), _info=info, desktop_of=lambda h: None)
    eng.view = lambda: VIEW
    state.eng, state.info = eng, info
    return state


REGION = (100, 100, 500, 400)


def test_a_window_nothing_covers_is_read_from_the_screen(screen):
    assert screen.eng._window_image(screen.info(10), REGION) == (None, [])
    assert screen.printed == []


def test_a_covered_window_is_read_from_an_image_of_itself(screen):
    screen.z = [20, 10]
    assert screen.eng._covering(screen.info(10), REGION) == [20]
    img, notes = screen.eng._window_image(screen.info(10), REGION)
    assert img.size == (400, 300) and img.getpixel((0, 0)) == (255, 0, 0)
    assert len(notes) == 1 and "other windows cover part of this window" in notes[0]


def test_the_own_image_is_cut_to_the_part_on_the_monitor(screen):
    screen.z = [20, 10]
    img, _ = screen.eng._window_image(screen.info(10), (150, 100, 500, 400))
    assert img.size == (350, 300) and img.getpixel((0, 0)) == (255, 255, 255)


def test_its_own_menus_and_our_overlay_do_not_count_as_covering(screen):
    screen.z = [99, 30, 10]
    assert screen.eng._covering(screen.info(10), REGION) == []


def test_a_window_that_cannot_draw_itself_falls_back_to_the_screen_with_a_warning(screen):
    screen.z, screen.own = [20, 10], own_image(blank=True)
    img, notes = screen.eng._window_image(screen.info(10), REGION)
    assert img is None and notes[0].startswith("WARNING:") and '"Cover" #20' in notes[0]


def test_away_from_the_agent_desktop_the_screen_is_never_sampled(screen):
    screen.on_screen = False
    img, notes = screen.eng._window_image(screen.info(10), REGION)
    assert img is not None and "not on screen" in notes[0] and screen.sampled == 0
    screen.own = None
    assert screen.eng._window_image(screen.info(10), REGION) == (None, [])  # then the rebuilt desktop is used


def test_read_text_of_a_covered_window_reads_that_window(screen, monkeypatch):
    seen = []
    monkeypatch.setattr(emod.ocr, "available", lambda: True)
    monkeypatch.setattr(emod.ocr, "recognize", lambda img: seen.append(img) or [("Clicks: 3", (10, 20, 80, 16))])
    screen.eng.capture_view = lambda *a: pytest.fail("read the screen, where another window is on top")
    screen.z = [20, 10]
    res = screen.eng.read_text(window="Target")
    assert '"Clicks: 3" @150,128' in res.text and seen[0].size == (400, 300)
    assert res.text.endswith("not from the screen.")


def test_a_batch_step_reads_just_the_words_of_that_window(screen, monkeypatch):
    monkeypatch.setattr(emod.ocr, "available", lambda: True)
    monkeypatch.setattr(emod.ocr, "recognize", lambda img: [("Taps: 1", (10, 20, 80, 16))])
    screen.eng.capture_view = lambda *a: pytest.fail("read the screen, where another window is on top")
    screen.z = [20, 10]
    res = screen.eng.batch([{"tool": "read_text", "window": "Target"}])
    assert res.text.startswith("Step 1 read_text: OCR text (1 lines)") and '\n    "Taps: 1" @150,128' in res.text
    assert res.images == [] and "FAILED" not in res.text


def test_read_text_refuses_a_minimized_window(screen, monkeypatch):
    monkeypatch.setattr(emod.ocr, "available", lambda: True)
    screen.eng.desk.resolve = lambda w: screen.info(10, minimized=True)
    with pytest.raises(ToolFailure, match="minimized"):
        screen.eng.read_text(window="Target")


# ------------------------------------------------------------------ get_ui: say what was left out, and why
def node(role, name="", rect=(0, 0, 10, 10), offscreen=False, children=()):
    return Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=offscreen,
                focused=False, focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None,
                readonly=None, password=False, aid="", cls="", hwnd=1, top=1, rid=None, children=list(children))


def a_long_list():
    items = []
    for i in range(1, 21):  # items 6-20 are scrolled out of the list's view
        r, off = (10, 20 * i, 200, 20 * i + 18), i > 5
        items.append(node("ListItem", f"Item {i}", r, off, [node("Text", f"Item {i}", r, off)]))
    return node("Window", "Test", (0, 0, 400, 300), children=[
        node("List", "Items", (10, 20, 200, 120), children=items), node("Button", "OK", (300, 250, 380, 280))])


@pytest.mark.parametrize("mode", ["interactive", "all"])
def test_items_scrolled_out_of_view_are_counted_once_each(mode):
    r = Renderer(VIEW, (0, 0, 400, 300))
    lines, gone, over = r.tree(a_long_list(), mode, 200)
    assert len(gone) == 15 and over == 0
    note = "\n".join(r.hidden_lines(gone, over, 200))
    assert '15 more out of view' in note and '15 ListItem: "Item 6" ... "Item 20"' in note
    assert "mode=" not in note and "max_items" not in note


def test_a_listing_cut_short_by_max_items_says_so():
    r = Renderer(VIEW, (0, 0, 400, 300))
    lines, gone, over = r.tree(a_long_list(), "interactive", 3)
    assert len(lines) == 3 and over == 4  # the list, items 1-5 and the OK button make 7
    assert f"{over} more not listed (over max_items=3)" in "\n".join(r.hidden_lines(gone, over, 3))


@pytest.fixture
def ui():
    eng = Engine.__new__(Engine)
    win = SimpleNamespace(hwnd=1, rect=(0, 0, 400, 300), minimized=False, maximized=False, label=lambda: '"Test" #1')
    eng.desk = SimpleNamespace(resolve=lambda w: win, popups_over=lambda w: [])
    eng.view = lambda: VIEW
    eng._remember = lambda: win
    eng.guard = SimpleNamespace(on_screen_now=lambda: True)
    return eng


def test_get_ui_never_suggests_the_mode_already_in_use(ui):
    ui.uia = SimpleNamespace(snapshot=lambda hwnd: a_long_list())
    text = ui.get_ui(window="Test", mode="all").text
    assert "15 more out of view" in text and "mode=" not in text
    canvas_app = node("Window", "Canvas app", (0, 0, 400, 300), children=[node("Pane", "", (0, 0, 400, 300))])
    ui.uia = SimpleNamespace(snapshot=lambda hwnd: canvas_app)
    assert "mode=" not in ui.get_ui(window="Test", mode="all").text
    assert "try mode='all'" in ui.get_ui(window="Test", mode="interactive").text


def test_an_empty_subtree_points_to_read_text(ui):
    canvas = node("Pane", "Canvas", (0, 0, 400, 300))
    canvas.id = 212
    ui.uia = SimpleNamespace(get=lambda i: canvas)
    ui._node_window_ok = lambda n: None
    ui._refresh_subtree = lambda n: canvas
    assert "read_text(window=...)" in ui.element_action(212, "get_ui").text
