"""The number badges of screenshot marks hide nothing: not the next row's label, not a text label, not another badge.

In a marked screenshot of a tight list the badges used to cover the start of the row labels: each badge sat just above
its box, which in a list is the row before.
"""

import time
from types import SimpleNamespace

from PIL import Image, ImageDraw

from ycomputer_use import engine as emod
from ycomputer_use.capture import BADGE_H, Monitor, View, badge_spots, draw_marks
from ycomputer_use.engine import Engine
from ycomputer_use.uia import Node, Renderer

W = 15  # width of a two-digit badge


def spots(boxes, size=(400, 300), avoid=(), bounds=None):
    return badge_spots(boxes, [W] * len(boxes), size, avoid, bounds)


def badge(spot):
    return spot[0], spot[1], spot[0] + W, spot[1] + BADGE_H


def overlap(a, b):
    w, h = min(a[2], b[2]) - max(a[0], b[0]), min(a[3], b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def inset(r, d):
    return r[0] + d, r[1] + d, r[2] - d, r[3] - d


def holds(outer, inner):
    return outer[0] <= inner[0] and outer[1] <= inner[1] and outer[2] >= inner[2] and outer[3] >= inner[3]


def rows(left, right, top, n, height=13):
    return [(left, top + k * height, right, top + (k + 1) * height) for k in range(n)]


def hides_nothing(boxes, got):
    """No badge lies on a marked box other than its own and those holding it (a pixel or two along an edge aside)."""
    for i, spot in enumerate(got):
        for j, box in enumerate(boxes):
            if j != i and not holds(box, boxes[i]):
                assert overlap(badge(spot), inset(box, 2)) == 0, (i, j)


def test_a_lone_button_keeps_its_badge_above_its_corner():
    assert spots([(100, 100, 175, 123)]) == [(100, 100 - BADGE_H)]


def test_no_badge_lands_on_another_row_of_a_tight_list():
    lst, items = (60, 40, 260, 240), rows(62, 258, 42, 15)
    got = spots([lst] + items)
    hides_nothing([lst] + items, got)
    assert len({x for x, _ in got[1:]}) == 1  # one tidy column beside the rows
    for a in range(len(got)):  # and no badge on another
        for b in range(a + 1, len(got)):
            assert overlap(inset(badge(got[a]), 1), inset(badge(got[b]), 1)) == 0, (a, b)


def test_with_no_room_beside_the_list_the_badges_go_inside_the_right_ends_of_the_rows():
    left, right = (0, 40, 200, 300), (200, 40, 400, 300)
    a, b = rows(2, 198, 42, 10), rows(202, 398, 42, 10)
    got = spots([left] + a + [right] + b)
    assert got[1:11] == [(198 - W, t) for _, t, _, _ in a]
    assert got[12:] == [(398 - W, t) for _, t, _, _ in b]
    hides_nothing([left] + a + [right] + b, got)


def test_a_label_above_a_field_stays_readable():
    label, field = (20, 20, 80, 34), (20, 36, 220, 58)
    [spot] = spots([field], avoid=[label])
    assert overlap(badge(spot), inset(label, 1)) == 0 and spot[1] == 36  # beside the field instead


def test_toolbar_icons_under_a_menu_bar_get_badges_inside_their_own_boxes():
    menu = [(x, 0, x + 40, 20) for x in (0, 40, 80)]
    icons = [(x, 20, x + 24, 44) for x in (0, 24, 48, 72)]
    search, doc = (96, 20, 400, 44), (0, 44, 400, 300)
    boxes = menu + icons + [search, doc]
    got = spots(boxes)
    for (x, y), (l, t, r, b) in zip(got[3:7], icons, strict=True):
        assert l <= x and x + W <= r and t <= y and y + BADGE_H <= b
    hides_nothing(boxes, got)


def test_the_rows_of_a_list_keep_one_side_when_one_rows_spot_is_taken():
    items, label = rows(102, 300, 50, 6), (40, 63, 100, 76)  # a label just left of the second row
    got = spots(items, avoid=[label])
    assert len({x for x, _ in got}) == 1  # one column, not five numbers on the left and one somewhere else
    assert all(overlap(badge(spot), inset(label, 1)) == 0 for spot in got)


def test_a_sliver_of_a_neighbour_beats_covering_a_buttons_own_text():
    canvas, buttons = (12, 164, 204, 320), [(12, 330, 72, 352), (78, 330, 138, 352), (144, 330, 204, 352)]
    got = spots([canvas] + buttons, size=(420, 362))
    for spot, button in zip(got[1:], buttons, strict=True):
        assert overlap(badge(spot), button) == 0


def test_badges_stay_inside_their_window():
    popup, items = (100, 100, 250, 200), rows(102, 248, 102, 4, height=20)
    got = spots(items, bounds=[popup] * 4)
    assert got == [(248 - W, t) for _, t, _, _ in items]
    assert any(x < popup[0] or y < popup[1] for x, y in spots(items))  # told nothing, they would leave the menu


def test_a_crowded_window_corner_keeps_every_number_and_the_title_clear():
    # A field right under the title bar, and the icon that opens the window's menu. The icon's only free spot is below it,
    # so the field's number has to make room.
    field, icon, minimize, close = (17, 47, 457, 197), (1, 8, 23, 30), (622, 1, 669, 31), (715, 1, 762, 31)
    title_bar, widths = (17, 3, 761, 31), [11, 23, 23, 23]
    got = badge_spots([field, icon, minimize, close], widths, (762, 502), [title_bar])
    badges = [(x, y, x + w, y + BADGE_H) for (x, y), w in zip(got, widths, strict=True)]
    assert got[1] == (1, 30)
    assert all(overlap(a, b) == 0 for i, a in enumerate(badges) for b in badges[:i])
    assert all(overlap(b, inset(title_bar, 1)) == 0 for b in badges)


def test_badges_that_still_cover_each_other_are_placed_again():
    boxes = [(12, 23, 23, 46), (22, 33, 71, 71), (27, 59, 70, 90), (26, 8, 64, 45), (27, 7, 73, 17)]
    widths = [17, 17, 17, 11, 11]
    got = badge_spots(boxes, widths, (160, 110))
    badges = [(x, y, x + w, y + BADGE_H) for (x, y), w in zip(got, widths, strict=True)]
    assert all(overlap(a, b) == 0 for i, a in enumerate(badges) for b in badges[:i])


def test_a_badge_that_fits_nowhere_still_stays_in_the_picture():
    cells = [(x, y, x + 10, y + 10) for y in (0, 10, 20) for x in (0, 10, 20)]
    for x, y in spots(cells, size=(30, 30)):
        assert 0 <= x <= 30 - W and 0 <= y <= 30 - BADGE_H


def test_drawn_badges_leave_every_row_label_readable():
    img = Image.new("RGB", (300, 200), "white")
    items = rows(40, 240, 20, 10, height=16)
    labels = [(46, t + 4, 100, t + 12) for _, t, _, _ in items]
    for l, t, r, b in labels:
        ImageDraw.Draw(img).rectangle([l, t, r - 1, b - 1], fill="black")
    draw_marks(img, [(11 + k, box) for k, box in enumerate(items)])
    for l, t, r, b in labels:
        assert all(img.getpixel((x, y)) == (0, 0, 0) for x in range(l, r) for y in range(t, b)), (l, t)


def test_placing_many_badges_is_quick():
    boxes = [(10 + 62 * c, 10 + 24 * r, 70 + 62 * c, 30 + 24 * r) for r in range(11) for c in range(20)]
    labels = [(14 + (31 * k) % 1240, 12 + (7 * k) % 780, 40 + (31 * k) % 1240, 26 + (7 * k) % 780)
              for k in range(400)]
    started = time.perf_counter()
    got = badge_spots(boxes, [22] * len(boxes), (1280, 800), labels)
    assert len(got) == 220 and time.perf_counter() - started < 1.0


# ------------------------------------------------------------------ where the text labels come from
def node(role, name="", rect=(0, 0, 100, 20), nid=0, top=10, children=(), offscreen=False):
    n = Node(el=None, role=role, name=name, value=None, rect=rect, enabled=True, offscreen=offscreen, focused=False,
             focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
             password=False, aid="", cls="", hwnd=top, top=top, rid=None, children=list(children))
    n.id = nid
    return n


def test_the_labels_are_the_named_text_that_shows():
    r = Renderer(View(Monitor(1, 0, 0, 1000, 800, True), 1.0), (0, 0, 800, 600))
    root = node("Window", "App", (0, 0, 800, 600), children=[
        node("Text", "Name:", (10, 10, 60, 26)),
        node("Text", "", (10, 30, 60, 46)),  # nothing written
        node("Text", "Gone", (10, 50, 60, 66), offscreen=True),
        node("Text", "Elsewhere", (900, 10, 960, 26)),  # outside the window
        node("Button", "OK", (10, 70, 85, 93), children=[node("Text", "OK", (30, 74, 50, 90))])])
    assert [n.name for n in r.labels(root)] == ["Name:", "OK"]
    many = node("Window", "App", (0, 0, 800, 600), children=[node("Text", "a")] * 5)
    assert len(r.labels(many, limit=3)) == 3


def test_bars_caption_buttons_and_scrollbar_parts_get_no_number():
    # Numbers on the window's own buttons and the scrollbar's arrows are clutter: there are better ways to use both.
    r = Renderer(View(Monitor(1, 0, 0, 1000, 800, True), 1.0), (0, 0, 800, 600))
    title = node("TitleBar", "", (0, 0, 800, 30), nid=1, children=[
        node("MenuBar", "System", (0, 0, 22, 22), children=[node("MenuItem", "System", (0, 0, 22, 22), nid=2)]),
        node("Button", "Close", (753, 0, 800, 30), nid=3)])
    title.value, title.patterns = "App", frozenset({"value"})
    menus = node("MenuBar", "Application", (0, 30, 800, 50), nid=4, children=[
        node("MenuItem", "File", (0, 30, 40, 50), nid=5)])
    menus.focusable = True
    scrollbar = node("ScrollBar", "Vertical", (780, 50, 797, 600), children=[
        node("Button", "Line up", (780, 50, 797, 67), nid=6), node("Button", "Page down", (780, 100, 797, 583), nid=7)])
    files = node("List", "Files", (0, 50, 797, 600), nid=8, children=[
        node("ListItem", "report.pdf", (0, 50, 780, 70), nid=9), scrollbar])
    root = node("Window", "App", (0, 0, 800, 600), children=[title, menus, files])
    assert [n.id for n in r.markable(root)] == [5, 9]  # the menu and the row: what you click
    assert [n.id for n in r.labels(root)] == [1]  # and the badges keep off the window's title


FG, POP = 10, 30
RECTS = {FG: (100, 100, 500, 400), POP: (150, 150, 300, 250)}  # a menu open over the window in front
ROOTS = {
    FG: node("Window", "App", RECTS[FG], top=FG, children=[
        node("Text", "Name:", (120, 120, 170, 136), top=FG),
        node("Text", "Under the menu", (160, 160, 260, 176), top=FG),  # the menu hides it: nothing to keep clear
        node("Edit", "Name", (120, 300, 320, 322), nid=4, top=FG)]),
    POP: node("Menu", "", RECTS[POP], top=POP, children=[
        node("MenuItem", "Open", (152, 152, 298, 172), nid=7, top=POP)]),
}


def screen_engine(view):
    def win(h):
        return SimpleNamespace(hwnd=h, rect=RECTS[h], minimized=False, label=lambda: f"#{h}")

    def at(x, y):
        l, t, r, b = RECTS[POP]
        return POP if l <= x < r and t <= y < b else FG

    eng = Engine.__new__(Engine)
    eng.view = lambda: view
    eng.cfg = SimpleNamespace(image_format="png")
    eng.guard = SimpleNamespace(status_line=lambda: "status")
    eng.desk = SimpleNamespace(foreground=lambda: win(FG), popups_over=lambda w: [win(POP)], taskbar=lambda: None,
                               windows=lambda: [win(POP), win(FG)], window_at=at)
    eng.uia = SimpleNamespace(snapshot_many=lambda hwnds, timeout=0: [(h, ROOTS[h], None) for h in hwnds])
    eng._remember = lambda: win(FG)
    eng.capture_view = lambda v: (Image.new("RGB", (1000, 800), "white"), True)
    return eng


def test_the_full_screen_marks_collect_the_labels_that_show_and_each_window():
    labels, frames = [], {}
    nodes = screen_engine(None)._mark_nodes(View(Monitor(1, 0, 0, 1000, 800, True), 1.0), labels=labels,
                                            frames=frames)
    assert [n.id for n in nodes] == [7, 4]
    assert labels == [(120, 120, 170, 136)] and frames == RECTS


def test_a_full_screenshot_hands_the_labels_and_windows_to_the_badges(monkeypatch):
    got = {}
    monkeypatch.setattr(emod.capture, "draw_marks", lambda img, boxes, avoid=(), bounds=None: got.update(
        boxes=boxes, avoid=list(avoid), bounds=bounds))
    monkeypatch.setattr(emod.win32, "cursor_pos", lambda: (0, 0))
    res = screen_engine(View(Monitor(1, 0, 0, 1000, 800, True), 0.5)).screenshot(marks=True)
    assert got["boxes"] == [(7, (76, 76, 149, 86)), (4, (60, 150, 160, 161))]  # all at half size, like the picture
    assert got["avoid"] == [(60, 60, 85, 68)]
    assert got["bounds"] == [(75, 75, 150, 125), (50, 50, 250, 200)]  # the menu's badge stays in the menu
    assert '[7] MenuItem "Open"' in res.text
