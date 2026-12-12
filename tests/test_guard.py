"""Safety rules of the guard, with the virtual-desktop state simulated."""

import time
import uuid

import pytest

from ycomputer_use import guard as gmod
from ycomputer_use.activity import Activity
from ycomputer_use.config import Config
from ycomputer_use.guard import Blocked, Guard

A = uuid.UUID("11111111-1111-1111-1111-111111111111")
B = uuid.UUID("22222222-2222-2222-2222-222222222222")


@pytest.fixture
def screen(monkeypatch):
    """What Windows would answer; change it to simulate the user switching desktops."""
    state = {"current": A, "ids": [A, B], "on_current": None, "cloaked": False, "input": "Default", "task_view": False}
    monkeypatch.setattr(gmod.vd, "resolve_desktop", lambda spec, clients=(): A)
    monkeypatch.setattr(gmod.vd, "current_desktop", lambda: state["current"])
    monkeypatch.setattr(gmod.vd, "desktop_ids", lambda: list(state["ids"]))
    monkeypatch.setattr(gmod.vd, "on_current_desktop", lambda hwnd: state["on_current"])
    monkeypatch.setattr(gmod.vd, "desktop_name", lambda d: "Desktop 1" if d == A else "Desktop 2")
    monkeypatch.setattr(gmod.vd, "task_view_open", lambda: state["task_view"])
    monkeypatch.setattr(gmod.win32, "is_cloaked", lambda hwnd: state["cloaked"])
    monkeypatch.setattr(gmod.win32, "input_desktop_name", lambda: state["input"])
    return state


@pytest.fixture
def make_guard(screen):
    # A private pause switch per test: never touch the one that real agents on this PC are using.
    name = f"Local\\YcomputerUse.Test.{uuid.uuid4()}"
    return lambda **cfg: Guard(Config(takeover_seconds=0.3, **cfg), Activity(), pause_name=name)


@pytest.fixture
def guard(make_guard):
    return make_guard()


def blocked(fn, *args):
    with pytest.raises(Blocked) as e:
        fn(*args)
    return e.value


def test_allows_input_on_agent_desktop(guard):
    guard.check("input")
    guard.check("pattern")


def test_blocks_the_moment_the_user_is_on_a_new_desktop(guard, screen):
    """No monitor thread runs here: the check itself has to notice."""
    screen["current"] = B
    assert blocked(guard.check, "input").code == "other_desktop"
    assert blocked(guard.check, "pattern").code == "other_desktop"  # background actions are off by default
    screen["current"] = A
    guard.check("input")


def test_brand_new_desktop_is_not_controlled(guard, screen):
    new = uuid.uuid4()
    screen["ids"].append(new)
    screen["current"] = new
    assert blocked(guard.check, "input").code == "other_desktop"


def test_watched_window_reveals_a_switch_before_the_registry_does(guard, screen):
    with guard.acting_scope(sentinel=1234):
        guard.checkpoint("input")
        screen["on_current"] = False  # Explorer moved away; the registry still names the agent desktop
        e = blocked(guard.checkpoint, "input")
        assert e.code == "interrupted" and "switched to another virtual desktop" in str(e)
    screen["on_current"] = None
    with guard.acting_scope(sentinel=1234):
        screen["cloaked"] = True
        assert blocked(guard.checkpoint, "input").code == "interrupted"


def test_task_view_stops_the_agent_until_it_is_closed(guard, screen):
    """Task View shows every desktop and can switch, add and close them."""
    screen["task_view"] = True
    assert blocked(guard.check, "input").code == "task_view"
    assert blocked(guard.check, "pattern").code == "task_view"
    assert not guard.on_screen_now() and "Task View" in guard.status_line()
    screen["task_view"] = False
    guard.check("input")
    assert guard.on_screen_now()


def test_task_view_interrupts_running_action(guard, screen):
    with guard.acting_scope():
        guard.checkpoint("input")
        screen["task_view"] = True
        e = blocked(guard.checkpoint, "input")
        assert e.code == "interrupted" and "opened Task View" in str(e)


def test_background_pattern_actions_opt_in(make_guard, screen):
    guard = make_guard(background_actions=True)
    screen["current"] = B
    guard.check("pattern")
    assert blocked(guard.check, "input").code == "other_desktop"  # real input never goes to another desktop


def test_user_takeover_blocks_then_clears(guard):
    guard.note_physical_input("mouse")
    assert blocked(guard.check, "input").code == "user_active"
    time.sleep(0.35)
    guard.check("input")


def test_takeover_interrupts_running_action(guard):
    with guard.acting_scope():
        guard.note_physical_input("keyboard")
        e = blocked(guard.checkpoint, "input")
        assert e.code == "interrupted" and "keyboard" in str(e)


def test_desktop_switch_interrupts_running_action(guard, screen):
    with guard.acting_scope():
        screen["current"] = B
        assert blocked(guard.checkpoint, "input").code == "interrupted"


def test_the_end_of_an_action_is_noted_for_the_sign_on_the_screen(guard):
    with guard.acting_scope():
        assert not guard.acted_at
    assert time.monotonic() - guard.acted_at < 1


def test_pause_blocks_everything(guard):
    guard.set_paused(True, "test")
    for kind in ("input", "pattern"):
        assert blocked(guard.check, kind).code == "paused"
    guard.set_paused(False, "test")
    guard.check("input")


def test_one_pause_stops_every_connected_client(make_guard):
    claude, codex = make_guard(), make_guard()
    with codex.acting_scope():
        claude.toggle_pause("hotkey")
        assert blocked(codex.checkpoint, "input").code in ("paused", "interrupted")
    assert blocked(codex.check, "input").code == "paused"
    codex.sync_pause()
    assert codex.pause_source
    codex.toggle_pause("viewer")  # and it can be resumed from either side
    claude.check("input")


def test_closed_agent_desktop_stops_agent(guard, screen):
    screen["ids"] = [B]
    screen["current"] = B
    assert blocked(guard.check, "input").code == "desktop_closed"


def test_event_feed_reports_a_switch_that_an_action_noticed_first(guard, screen):
    from types import SimpleNamespace

    from ycomputer_use.events import EventMonitor

    feed = EventMonitor(guard, SimpleNamespace(windows=lambda: []))
    screen["current"] = B
    blocked(guard.check, "input")  # the action sees it before the monitor thread does
    feed._check_desktop()
    screen["current"] = A
    guard.check("input")
    feed._check_desktop()
    texts = [e["text"] for e in feed.since(0)]
    assert len(texts) == 2 and "switched to another" in texts[0] and "switched back" in texts[1]


def test_secure_desktop_blocks_input(guard, screen):
    screen["input"] = "Winlogon"
    assert blocked(guard.check, "input").code == "secure_desktop"


def test_read_only_mode(make_guard):
    guard = make_guard(read_only=True)
    assert blocked(guard.check, "input").code == "read_only"
    assert blocked(guard.check, "pattern").code == "read_only"
