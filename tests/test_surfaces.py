"""Drawing surfaces get ids: a canvas, picture, map or game view holds no controls, so nothing used to list it.

An AI that was asked to drag from a canvas onto a button by element id had to skip it: the marks of
screenshot(window=, marks=true) listed only controls, so the canvas had no id.
"""

from ycomputer_use.capture import Monitor, View
from ycomputer_use.uia import Node, Renderer

VIEW = View(Monitor(1, 0, 0, 1000, 800, True), 1.0)
TOP = 10
R = Renderer(VIEW, (0, 0, 800, 600))


def node(role, name="", rect=(0, 0, 100, 100), nid=0, hwnd=TOP, children=(), enabled=True, offscreen=False):
    n = Node(el=None, role=role, name=name, value=None, rect=rect, enabled=enabled, offscreen=offscreen, focused=False,
             focusable=False, patterns=frozenset(), toggle=None, expand=None, selected=None, readonly=None,
             password=False, aid="", cls="", hwnd=hwnd, top=TOP, rid=None, children=list(children))
    n.id = nid
    return n


def window(*children):
    return node("Window", "Test app", (0, 0, 800, 600), nid=1, children=children)


def ids(nodes):
    return [n.id for n in nodes]


def app():
    return window(node("Button", "Count me", (10, 10, 100, 40), nid=3),
                  node("Pane", "Canvas", (100, 100, 548, 370), nid=7))


def test_a_named_canvas_is_marked_but_is_still_no_control():
    assert ids(R.markable(app())) == [3, 7]
    assert ids(R.actionable(app())) == [3]  # click(name=) and launch's wait keep looking at controls only


def test_get_ui_lists_the_canvas_too():
    lines = R.tree(app(), "interactive", 50)[0]
    assert any(ln.startswith('[7] Pane "Canvas"') for ln in lines)
    assert any(ln.startswith('[7] Pane "Canvas"') for ln in R.tree(app(), "all", 50)[0])
    assert not any("Canvas" in ln for ln in R.tree(app(), "text", 50)[0])


def test_a_panel_with_controls_in_it_is_a_container_not_a_surface():
    root = window(node("Pane", "Toolbar", (0, 0, 800, 60), nid=5,
                       children=[node("Button", "Save", (10, 10, 60, 40), nid=6)]))
    assert ids(R.markable(root)) == [6]


def test_labels_drawn_on_a_surface_leave_it_a_surface():
    root = window(node("Pane", "Chart", (100, 100, 500, 400), nid=8,
                       children=[node("Text", "Sales", (110, 110, 160, 130), nid=9)]))
    assert ids(R.markable(root)) == [8]
    lines = R.tree(root, "interactive", 50)[0]
    assert lines[0].startswith('[8] Pane "Chart"') and lines[1].startswith('  [9] Text "Sales"')


def test_slivers_and_unnamed_panels_are_left_out():
    root = window(node("Pane", "Divider", (0, 100, 800, 104), nid=11),  # 4 px high
                  node("Pane", "", (100, 100, 500, 400), nid=12))  # no name and no window of its own: layout
    assert ids(R.markable(root)) == []


def test_an_unnamed_view_with_a_window_of_its_own_counts():
    """A game, video or remote-desktop view in a child window rarely has a name."""
    root = window(node("Pane", "", (100, 100, 500, 400), nid=13, hwnd=99))
    assert ids(R.markable(root)) == [13]


def test_of_nested_surfaces_only_the_innermost_is_marked():
    root = window(node("Pane", "Editor", (0, 0, 800, 600), nid=14,
                       children=[node("Pane", "Canvas", (100, 100, 500, 400), nid=15)]))
    assert ids(R.markable(root)) == [15]


def test_hidden_or_disabled_surfaces_are_not_marked():
    root = window(node("Pane", "Canvas", (100, 100, 500, 400), nid=16, offscreen=True),
                  node("Image", "Photo", (100, 100, 500, 400), nid=17, enabled=False))
    assert ids(R.markable(root)) == []


def test_pictures_and_custom_views_count_but_web_groups_do_not():
    """Chromium shows every div as a Group: those would flood the marks."""
    root = window(node("Image", "Map", (0, 0, 300, 300), nid=19),
                  node("Custom", "Scene view", (300, 0, 800, 600), nid=20),
                  node("Group", "Article", (0, 300, 300, 600), nid=21))
    assert ids(R.markable(root)) == [19, 20]


def test_marks_keep_the_order_of_the_window():
    root = window(node("Pane", "Canvas", (100, 100, 500, 400), nid=22),
                  node("Button", "OK", (600, 500, 700, 540), nid=23))
    assert ids(R.markable(root)) == [22, 23]
