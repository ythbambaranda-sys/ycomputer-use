"""Places where Windows shows every desktop: Task View, and (if set that way) the taskbar and Alt+Tab."""

import uuid
from types import SimpleNamespace

import pytest

from ycomputer_use import vdesktop as vd
from ycomputer_use import windows as wmod
from ycomputer_use.inputs import combo_blocked, parse_combo
from ycomputer_use.windows import Desk, ToolFailure

TASKBAR, ALT_TAB = "VirtualDesktopTaskbarFilter", "VirtualDesktopAltTabFilter"


@pytest.fixture
def pc(monkeypatch):
    """The window in front, and which lists are set to 'On all desktops' in Settings."""
    state = SimpleNamespace(cls="Chrome_WidgetWin_1", covers=False, all=set())
    monkeypatch.setattr(vd.win32, "GetForegroundWindow", lambda: 77)
    monkeypatch.setattr(vd.win32, "class_name", lambda h: state.cls)
    monkeypatch.setattr(vd.win32, "covers_monitor", lambda h: state.covers)
    monkeypatch.setattr(vd, "_lists_all_desktops", lambda setting: setting in state.all)
    return state


def test_recognises_task_view(pc):
    assert not vd.task_view_open()
    for cls in ("XamlExplorerHostIslandWindow", "MultitaskingViewFrame"):
        pc.cls, pc.covers = cls, True
        assert vd.task_view_open()
    pc.cls = "GLFW30"  # a fullscreen game
    assert not vd.task_view_open()


def test_alt_tab_switcher_only_counts_if_it_lists_all_desktops(pc):
    pc.cls, pc.covers = "XamlExplorerHostIslandWindow", False
    assert not vd.task_view_open()
    pc.all = {ALT_TAB}
    assert vd.task_view_open()


def test_window_switching_shortcuts(pc):
    for keys in ("alt+tab", "alt+shift+tab", "ctrl+alt+tab", "win+1", "win+t"):
        assert not combo_blocked(parse_combo(keys)), keys
    pc.all = {ALT_TAB}
    assert combo_blocked(parse_combo("alt+tab")) and combo_blocked(parse_combo("ctrl+alt+tab"))
    assert not combo_blocked(parse_combo("win+1"))
    pc.all = {TASKBAR}
    assert combo_blocked(parse_combo("win+1")) and combo_blocked(parse_combo("win+t"))
    assert not combo_blocked(parse_combo("alt+tab")) and not combo_blocked(parse_combo("win+r"))


def test_taskbar_is_left_alone_if_it_lists_all_desktops(pc, monkeypatch):
    here = {"on_screen": True}
    desk = Desk(SimpleNamespace(agent_desktop=uuid.uuid4(), on_screen_now=lambda: here["on_screen"]))
    monkeypatch.setattr(desk, "desktop_of", lambda h: None)
    monkeypatch.setattr(wmod.win32, "GetAncestor", lambda h, kind: h)
    monkeypatch.setattr(wmod.win32, "is_cloaked", lambda h: False)
    pc.cls = "Shell_TrayWnd"
    assert desk.visible_to_agent(60)
    pc.all = {TASKBAR}
    assert not desk.visible_to_agent(60) and desk.taskbar() is None
    with pytest.raises(ToolFailure, match="all desktops"):
        desk.resolve("taskbar")
    pc.all, here["on_screen"] = set(), False  # normal setting, but the user is elsewhere or has Task View open
    assert not desk.visible_to_agent(60) and desk.taskbar() is None
