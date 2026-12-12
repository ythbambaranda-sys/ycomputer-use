"""Which desktop is on screen - also on a PC that never had a second one, where Windows keeps no record of it."""

import uuid
from types import SimpleNamespace

import pytest

from ycomputer_use import vdesktop as vd
from ycomputer_use.activity import Activity
from ycomputer_use.config import Config
from ycomputer_use.guard import Blocked, Guard

A = uuid.UUID("11111111-1111-1111-1111-111111111111")
B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
def pc(monkeypatch):
    """on_screen = what is really showing; record and ids = what Windows wrote down; windows = {hwnd: its desktop};
    pids = {hwnd: its process}; tool and owned = tool windows and dialogs; clients = the processes above the server."""
    state = SimpleNamespace(on_screen=A, record=None, ids=[], windows={1: A, 2: A}, pids={}, tool=set(), owned=set(),
                            clients={})

    def read(path, value):
        if path != vd._REG_PATH:
            return None
        if value == "CurrentVirtualDesktop":
            return state.record.bytes_le if state.record else None
        return b"".join(d.bytes_le for d in state.ids) or None

    monkeypatch.setattr(vd, "_read_binary", read)
    monkeypatch.setattr(vd, "on_current_desktop", lambda h: state.windows[h] == state.on_screen)
    monkeypatch.setattr(vd, "window_desktop", lambda h: state.windows[h])
    monkeypatch.setattr(vd, "task_view_open", lambda: False)
    monkeypatch.setattr(vd.win32, "enum_windows", lambda: list(state.windows))
    monkeypatch.setattr(vd.win32, "IsWindowVisible", lambda h: True)
    monkeypatch.setattr(vd.win32, "is_cloaked", lambda h: state.windows[h] != state.on_screen)
    monkeypatch.setattr(vd.win32, "input_desktop_name", lambda: "Default")
    monkeypatch.setattr(vd.win32, "window_pid", lambda h: state.pids.get(h, 0))
    monkeypatch.setattr(vd.win32, "ex_style", lambda h: vd.win32.WS_EX_TOOLWINDOW if h in state.tool else 0)
    monkeypatch.setattr(vd.win32, "GetWindow", lambda h, kind: 99 if h in state.owned else 0)
    monkeypatch.setattr(vd.win32, "client_process_ids", lambda: dict(state.clients))
    return state


def new_guard():
    return Guard(Config(takeover_seconds=0.1), Activity(), pause_name=f"Local\\YcomputerUse.Test.{uuid.uuid4()}")


def refused(guard):
    with pytest.raises(Blocked) as e:
        guard.check("input")
    return e.value.code


def test_the_record_decides_and_the_windows_fill_in(pc):
    assert vd.current_desktop() == A and vd.resolve_desktop("current") == A and vd.resolve_desktop("1") == A
    pc.record, pc.ids = B, [A, B]  # e.g. a new, still empty desktop
    assert vd.current_desktop() == B


def test_first_extra_desktop_ever_opened_on_a_pc(pc):
    guard = new_guard()
    assert guard.agent_desktop == A and guard.on_screen_now()
    guard.check("input")
    pc.on_screen, pc.record, pc.ids = B, B, [A, B]  # the user presses Win+Ctrl+D
    assert not guard.on_screen_now() and refused(guard) == "other_desktop"
    pc.windows[3] = B  # ...and opens something there
    assert not guard.on_screen_now() and refused(guard) == "other_desktop"
    pc.on_screen = pc.record = A
    assert guard.on_screen_now()
    guard.check("input")


def test_the_same_if_no_window_was_open_to_learn_from(pc):
    pc.windows.clear()
    guard = new_guard()
    guard.check("input")
    pc.on_screen, pc.record, pc.ids = B, B, [A, B]
    assert refused(guard) == "other_desktop"
    assert guard.agent_desktop == A


CLAUDE, TERMINAL, SERVER = 100, 200, 300  # processes: an AI app, the terminal it was started from, the server's launcher


def test_binds_to_the_desktop_of_the_ai_apps_window_not_the_one_on_screen(pc):
    """An AI app may start, or restart, its servers while the user is on another desktop. The server must not take that
    desktop as its own."""
    pc.windows, pc.pids = {1: B, 2: A}, {1: 555, 2: CLAUDE}  # the user's game in front on B; the AI app's window on A
    pc.on_screen, pc.record, pc.ids, pc.clients = B, B, [A, B], {CLAUDE: "claude.exe"}
    assert vd.resolve_desktop("auto", [CLAUDE]) == A and vd.resolve_desktop("current", [CLAUDE]) == B
    guard = new_guard()  # auto is the default
    assert guard.agent_desktop == A and refused(guard) == "other_desktop"
    pc.on_screen = pc.record = A
    guard.check("input")


def test_the_nearest_client_with_an_app_window_decides(pc):
    pc.windows, pc.pids = {1: B, 2: A, 3: B, 4: B}, {1: CLAUDE, 2: CLAUDE, 3: TERMINAL, 4: CLAUDE}
    pc.tool, pc.owned = {1}, {4}  # the app's tool window and dialog on B don't count; its main window does
    pc.on_screen, pc.record, pc.ids = B, B, [A, B]
    assert vd.resolve_desktop("auto", [SERVER, CLAUDE, TERMINAL]) == A  # the app, not the terminal it was started from
    assert vd.resolve_desktop("auto", [SERVER, TERMINAL]) == B  # the terminal, if the AI runs in it
    assert vd.resolve_desktop("auto", [SERVER]) == B  # no window to go by (a scheduled task, say): the one on screen


def test_not_being_able_to_tell_does_not_free_the_agent(pc):
    pc.record, pc.ids = A, [A, B]
    guard = new_guard()
    pc.on_screen, pc.record = B, B
    assert refused(guard) == "other_desktop"
    pc.record, pc.windows = None, {}
    assert not guard.on_screen_now() and refused(guard) == "other_desktop"
