"""The user shares the desktop: if it changed since the model last looked, typing and pixel clicks are refused once."""

from types import SimpleNamespace

import pytest

from ycomputer_use import engine as emod
from ycomputer_use.engine import Engine
from ycomputer_use.guard import Blocked
from ycomputer_use.uia import Node, Registry
from ycomputer_use.windows import ToolFailure

# hwnd: (pid, title, class, rect)
EDITOR, CHAT, MENU, CLIENT, DESKTOP, TASKBAR = 10, 20, 30, 40, 50, 60
WINDOWS = {
    EDITOR: (1, "Editor", "EditorClass", (0, 0, 500, 500)),
    CHAT: (2, "Discord", "ChatClass", (0, 0, 800, 600)),
    MENU: (1, "", "#32768", (100, 100, 200, 300)),
    CLIENT: (9, "Claude", "ClientClass", (0, 0, 900, 900)),
    DESKTOP: (3, "Program Manager", "Progman", (0, 0, 1680, 1050)),
    TASKBAR: (3, "", "Shell_TrayWnd", (0, 1000, 1680, 1050)),
}


@pytest.fixture
def world(monkeypatch):
    """z = windows front to back; the first one that contains a point is the one under it."""
    state = SimpleNamespace(z=[EDITOR, CHAT], under_pointer=None)

    def info(hwnd, _desktop=None):
        pid, title, cls, rect = WINDOWS[hwnd]
        return SimpleNamespace(hwnd=hwnd, pid=pid, title=title, cls=cls, rect=rect, minimized=False,
                               shell=cls == "Shell_TrayWnd",
                               label=lambda: f'"{title}" #{hwnd}')

    def at(x, y):
        return next((h for h in state.z + [DESKTOP]
                     if WINDOWS[h][3][0] <= x < WINDOWS[h][3][2] and WINDOWS[h][3][1] <= y < WINDOWS[h][3][3]), 0)

    monkeypatch.setattr(emod.win32, "window_pid", lambda h: WINDOWS[h][0])
    monkeypatch.setattr(emod.win32, "window_text", lambda h: WINDOWS[h][1])
    monkeypatch.setattr(emod.win32, "class_name", lambda h: WINDOWS[h][2])
    monkeypatch.setattr(emod.win32, "raw_window_rect", lambda h: WINDOWS[h][3])
    monkeypatch.setattr(emod.win32, "process_name", lambda pid: f"app{pid}.exe")
    monkeypatch.setattr(emod, "ensure_not_blocked_window", lambda win: None)

    eng = Engine.__new__(Engine)
    eng.client_pids = {9: "claude.exe"}
    eng.events = SimpleNamespace(last_seq=0)
    eng._seen_fg, eng._seen_layout, eng._odd_shapes = 0, None, set()
    eng.guard = SimpleNamespace(on_screen_now=lambda: True)
    eng.uia = SimpleNamespace(element_at=lambda x, y, top: state.under_pointer)
    eng.desk = SimpleNamespace(
        foreground=lambda: info(state.z[0]) if state.z else None,
        windows=lambda **kw: [info(h) for h in state.z],
        window_at=at, visible_to_agent=lambda h: True, desktop_of=lambda h: None, _info=info,
    )
    state.eng = eng
    return state


def refused(fn, *args, **kw):
    with pytest.raises(Blocked) as e:
        fn(*args, **kw)
    assert e.value.code == "view_changed"
    return str(e.value)


def test_first_untargeted_typing_needs_a_look(world):
    assert "haven't looked" in refused(world.eng._foreground_for_keys)
    assert world.eng._foreground_for_keys().hwnd == EDITOR  # the model was told where the text goes and repeated it


def test_typing_into_the_window_the_model_knows_about(world):
    world.eng._remember()
    assert world.eng._foreground_for_keys().hwnd == EDITOR


def test_user_switched_to_their_chat_meanwhile(world):
    world.eng._remember()
    world.z = [CHAT, EDITOR]
    msg = refused(world.eng._foreground_for_keys)
    assert "Discord" in msg and "Nothing was typed" in msg


def test_menu_of_the_same_app_is_fine(world):
    world.eng._remember()
    world.z = [MENU, EDITOR, CHAT]
    assert world.eng._foreground_for_keys().hwnd == MENU


def test_typing_aimed_at_an_element_does_not_depend_on_the_last_look(world):
    assert world.eng._foreground_for_keys(target=EDITOR).hwnd == EDITOR


def test_never_types_into_the_ai_client(world):
    world.eng._remember()
    world.z = [CLIENT, EDITOR]
    with pytest.raises(Blocked) as e:
        world.eng._foreground_for_keys()
    assert e.value.code == "client_window"


def test_pixel_click_needs_a_screenshot_first(world):
    with pytest.raises(ToolFailure):
        world.eng._check_target_window(50, 50, from_pixels=True)


def test_pixel_click_on_what_the_model_saw(world):
    world.eng._remember()
    assert world.eng._check_target_window(50, 50, from_pixels=True).hwnd == EDITOR
    assert world.eng._check_target_window(1500, 900, from_pixels=True).hwnd == DESKTOP  # empty desktop, as seen


def test_pixel_click_when_something_else_is_there_now(world):
    world.eng._remember()
    world.z = [CHAT, EDITOR]
    assert "Discord" in refused(world.eng._check_target_window, 50, 50, from_pixels=True)
    assert world.eng._check_target_window(50, 50, from_pixels=True).hwnd == CHAT  # looked again, repeated on purpose


def test_pixel_click_after_the_window_was_closed(world):
    world.eng._remember()
    world.z = []
    assert "empty desktop" in refused(world.eng._check_target_window, 50, 50, from_pixels=True)


def test_odd_shaped_window_is_refused_once_not_forever(world):
    """WindowFromPoint can disagree with a window's rectangle (rounded or see-through parts)."""
    world.eng._remember()
    world.eng.desk.window_at = lambda x, y: CHAT  # although EDITOR's rectangle is on top there
    refused(world.eng._check_target_window, 50, 50, from_pixels=True)
    assert world.eng._check_target_window(50, 50, from_pixels=True).hwnd == CHAT


def test_element_clicks_are_not_limited_by_the_last_look(world):
    world.z = [CHAT, EDITOR]
    assert world.eng._check_target_window(50, 50).hwnd == CHAT


def _node(top, rid=(1, 2), aid=""):
    return Node(el=None, role="Edit", name="Notes", value=None, rect=(0, 0, 10, 10), enabled=True, offscreen=False,
                focused=False, focusable=True, patterns=frozenset(), toggle=None, expand=None, selected=None,
                readonly=None, password=False, aid=aid, cls="", hwnd=0, top=top, rid=rid)


def test_task_view_button_is_off_limits_by_pixel_and_by_element(world):
    world.z = [EDITOR, CHAT, TASKBAR]
    world.eng._remember()
    world.under_pointer = _node(TASKBAR, aid="StartButton")
    assert world.eng._check_target_window(620, 1020, from_pixels=True).hwnd == TASKBAR
    world.eng._node_window_ok(world.under_pointer)
    world.under_pointer = _node(TASKBAR, aid="TaskViewButton")
    for attempt in (lambda: world.eng._check_target_window(620, 1020, from_pixels=True),
                    lambda: world.eng._check_target_window(620, 1020),
                    lambda: world.eng._node_window_ok(world.under_pointer)):
        with pytest.raises(Blocked) as e:
            attempt()
        assert e.value.code == "task_view"


def test_element_keeps_its_window_when_seen_again_without_one():
    reg = Registry()
    eid = reg.assign(_node(top=EDITOR))
    assert reg.assign(_node(top=0)) == eid
    assert reg.get(eid).top == EDITOR
