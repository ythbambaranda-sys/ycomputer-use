"""Text an app draws itself (games, canvases, custom UIs) can be found and clicked like a control."""

from types import SimpleNamespace

import pytest
from PIL import Image

from ycomputer_use import engine as emod
from ycomputer_use import ocr
from ycomputer_use.capture import Monitor, View
from ycomputer_use.engine import Engine, Result
from ycomputer_use.uia import Node
from ycomputer_use.windows import ToolFailure

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 1.0)


def line(*words, x=0.0, y=0.0, h=12.0):
    """An OCR line whose words sit side by side, 10 px per letter and 5 px apart, starting at x,y."""
    out = []
    for w in words:
        out.append((w, (x, y, 10.0 * len(w), h)))
        x += 10.0 * len(w) + 5
    return ocr.Line(" ".join(words), ocr.union([b for _, b in out]), out)


# ------------------------------------------------------------------ matching words
def found(lines, query):
    return [(h.text, h.exact, tuple(round(v) for v in h.box)) for h in ocr.find_text(lines, query)]


def test_a_word_inside_a_line_is_found_on_its_own():
    assert found([line("File", "Edit", "View")], "edit") == [("Edit", True, (45, 0, 40, 12))]


def test_several_words_case_and_punctuation():
    lines = [line("Count", "me"), line("Clicks:", "3", y=20), line("Save", "As...", y=40)]
    assert found(lines, "count me") == [("Count me", True, (0, 0, 75, 12))]
    assert found(lines, "CLICKS") == [("Clicks:", True, (0, 20, 70, 12))]
    assert found(lines, "Save as") == [("Save As...", True, (0, 40, 95, 12))]


def test_letters_ocr_mixes_up_still_match_but_only_when_nothing_matches_as_read():
    # Real Windows OCR read a drawn "OK" as "0K" (zero), and capital I / small l / 1 look alike too.
    assert found([line("0K", x=300)], "ok") == [("0K", True, (300, 0, 20, 12))]
    assert [t for t, _, _ in found([line("Fi1e", "SaIes")], "file sales")] == ["Fi1e SaIes"]
    assert [t for t, _, _ in found([line("0K"), line("OK", y=20)], "OK")] == ["OK"]


def test_whole_words_win_over_parts_of_words():
    lines = [line("Counter", "value"), line("Count", y=20)]
    assert found(lines, "count") == [("Count", True, (0, 20, 50, 12))]


def test_parts_of_words_when_nothing_matches_whole():
    lines = [line("Counter", "value"), line("Recount", "all", y=20)]
    assert [(t, e) for t, e, _ in found(lines, "count")] == [("Counter", False), ("Recount", False)]
    assert found([line("at", "end")], "tend") == []  # no matching across the space between two words


def test_chinese_read_one_sign_at_a_time():
    assert [t for t, _, _ in found([line("保", "存", "文", "件")], "保存")] == ["保 存"]


def test_nothing_to_look_for():
    assert found([line("Save")], " ") == [] and found([line("Save")], "...") == []


# ------------------------------------------------------------------ click(name=) and find(): a desktop to try them on
FG, COVER, MENU = 10, 20, 30
WINDOWS = {  # hwnd: (pid, title, class, rect)
    FG: (1, "Canvas app", "AppClass", (100, 100, 500, 400)),
    COVER: (2, "Cover", "CoverClass", (300, 250, 700, 600)),
    MENU: (1, "", "#32768", (120, 120, 220, 220)),
}


def node(role, name="", rect=(0, 0, 10, 10), nid=0, children=()):
    n = Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=False, focused=False,
             focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
             password=False, aid="", cls="", hwnd=FG, top=FG, rid=None, children=list(children))
    n.id = nid
    return n


@pytest.fixture
def app(monkeypatch):
    st = SimpleNamespace(z=[FG], popups=[], on_screen=True, roots={}, ocr={}, grabbed=[], clicks=[], printed=[],
                         ocr_on=True)
    monkeypatch.setattr(emod.win32, "window_pid", lambda h: WINDOWS[h][0])
    monkeypatch.setattr(emod.win32, "window_text", lambda h: WINDOWS[h][1])
    monkeypatch.setattr(emod.win32, "class_name", lambda h: WINDOWS[h][2])
    monkeypatch.setattr(emod.win32, "process_name", lambda pid: f"app{pid}.exe")
    monkeypatch.setattr(emod, "OWN_HWNDS", set())
    monkeypatch.setattr(emod.ocr, "available", lambda: st.ocr_on)
    # OCR answers by the size of the picture it gets: each window's picture is as big as the window.
    monkeypatch.setattr(emod.ocr, "recognize_words", lambda img: st.ocr.get(img.size, []))
    monkeypatch.setattr(emod.capture, "print_window",
                        lambda h: st.printed.append(h) or (Image.new("RGB", (400, 300), "gray"), WINDOWS[h][3]))

    def win(hwnd):
        pid, title, cls, rect = WINDOWS[hwnd]
        return SimpleNamespace(hwnd=hwnd, pid=pid, title=title, cls=cls, rect=rect, minimized=False,
                               label=lambda: f'"{title}" #{hwnd}')

    def at(x, y):
        return next((h for h in st.z if WINDOWS[h][3][0] <= x < WINDOWS[h][3][2]
                     and WINDOWS[h][3][1] <= y < WINDOWS[h][3][3]), 0)

    def snapshot_many(hwnds, timeout=0):
        for h in hwnds:
            yield h, st.roots.get(h, node("Window", WINDOWS[h][1], WINDOWS[h][3])), None

    eng = Engine.__new__(Engine)
    eng.view = lambda: VIEW
    eng.guard = SimpleNamespace(on_screen_now=lambda: st.on_screen)
    eng.desk = SimpleNamespace(foreground=lambda: win(FG), popups_over=lambda w: [win(h) for h in st.popups],
                               taskbar=lambda: None, window_at=at, resolve=lambda w: win(FG),
                               _info=lambda h, d=None: win(h), desktop_of=lambda h: None, windows=lambda: [win(FG)])
    eng.uia = SimpleNamespace(snapshot_many=snapshot_many)

    def grab_live(l, t, w, h):
        st.grabbed.append((l, t, w, h))
        return Image.new("RGB", (w, h), "white") if st.on_screen else None

    eng.grab_live = grab_live
    eng.capture_view = lambda view, rect: (Image.new("RGB", (rect[2] - rect[0], rect[3] - rect[1]), "white"), True)
    eng.mouse = SimpleNamespace(click=lambda sx, sy, *a: st.clicks.append((sx, sy)))
    eng._check_target_window = lambda *a, **k: None
    eng._element_point = lambda n: n.center
    eng._action = lambda kind, body, *a, **k: (lambda text_point: Result(text_point[0], point=text_point[1]))(body())
    st.eng, st.win = eng, win
    return st


def test_a_control_with_that_name_is_clicked_without_reading_the_screen(app):
    app.roots[FG] = node("Window", "Canvas app", (100, 100, 500, 400),
                         children=[node("Button", "Count me", (140, 150, 240, 180), nid=3)])
    res = app.eng.click(name="Count me")
    assert app.clicks == [(190, 165)] and "[3] Button" in res.text and app.grabbed == []


def test_text_the_app_draws_itself_is_clicked_in_its_middle(app):
    app.ocr[(400, 300)] = [line("Clicks:", "3", x=10, y=200), line("Count", "me", x=20, y=30)]
    res = app.eng.click(name="count me")
    assert app.grabbed == [(100, 100, 400, 300)]  # just the window in front, as the screen shows it
    assert app.clicks == [(157, 136)]  # words at 20..95 x 30..42 inside the window at 100,100
    assert 'the text "Count me" (read off the screen: no control has that name)' in res.text


def test_text_another_window_covers_there_is_not_clicked(app):
    app.z = [COVER, FG]
    app.ocr[(400, 300)] = [line("Play", x=250, y=200)]  # screen 350..390 x 300..312: under the cover
    with pytest.raises(ToolFailure, match="no such text shows"):
        app.eng.click(name="Play")
    assert app.clicks == []


def test_the_same_text_in_two_places_is_not_guessed(app):
    app.ocr[(400, 300)] = [line("OK", x=20, y=30), line("OK", x=200, y=250)]
    with pytest.raises(ToolFailure) as e:
        app.eng.click(name="ok")
    assert 'shows in 2 places: "OK" @130,136; "OK" @310,356' in str(e.value) and "Nothing was clicked" in str(e.value)
    assert app.clicks == []


def test_a_whole_word_is_preferred_to_part_of_a_word(app):
    app.ocr[(400, 300)] = [line("Counter", x=20, y=30), line("Count", x=20, y=80)]
    app.eng.click(name="Count")
    assert app.clicks == [(145, 186)]


def test_an_open_menu_seen_through_its_window_is_one_place(app):
    app.popups, app.z = [MENU], [MENU, FG]
    app.ocr[(100, 100)] = [line("Open", x=10, y=10)]  # the menu at 120,120
    app.ocr[(400, 300)] = [line("Open", x=30, y=30)]  # the same words in the picture of the window under it
    app.eng.click(name="Open")
    assert app.clicks == [(150, 136)]


def test_without_ocr_the_old_answer(app):
    app.ocr_on = False
    with pytest.raises(ToolFailure, match="No control named 'Play'"):
        app.eng.click(name="Play")


def test_away_from_the_agent_desktop_nothing_is_read_or_clicked(app):
    app.on_screen = False
    app.ocr[(400, 300)] = [line("Play", x=20, y=30)]
    with pytest.raises(ToolFailure):
        app.eng.click(name="Play")
    assert app.clicks == []


def test_find_reports_drawn_text_with_where_it_is(app):
    app.ocr[(400, 300)] = [line("Clicks:", "3", x=10, y=200)]
    text = app.eng.find(text="clicks").text
    assert "but that text is drawn in 1 place(s)" in text
    assert 'In "Canvas app" #10: "Clicks:" @145,306 (in the line "Clicks: 3")' in text


def test_find_reads_a_covered_window_from_its_own_image(app):
    app.z = [COVER, FG]
    app.ocr[(400, 300)] = [line("Clicks:", "3", x=10, y=200)]
    text = app.eng.find(text="Clicks", window="Canvas app").text
    assert app.printed == [FG] and '"Clicks:" @145,306' in text


def test_find_with_a_role_only_looks_for_elements(app):
    app.ocr[(400, 300)] = [line("Clicks:", "3", x=10, y=200)]
    assert app.eng.find(text="clicks", role="Button").text.startswith("No element matching")
    assert app.grabbed == []
