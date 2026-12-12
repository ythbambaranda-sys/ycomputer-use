"""Safety gate: decides whether the agent may act right now.

Rules (checked before every action and between the steps of long actions):

* The agent is bound to one virtual desktop. Real mouse/keyboard input is only
  sent while that desktop is the one on screen, so a desktop the user opens or
  switches to is never touched. Windows on other desktops are never listed,
  captured or reported.
* Task View shows and controls every desktop, so while it is open the agent
  neither sees the screen nor acts.
* If the user physically touches the mouse or keyboard, the agent yields
  (in-flight actions stop, new ones wait until the user is idle again).
* The user can pause the agent at any time (hotkey or live viewer). The pause
  is shared by every ycomputer-use process, so one key press stops all
  connected AI clients.
* Secure desktops (UAC prompts, lock screen) are off limits.
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import contextmanager
from typing import Callable

from . import vdesktop as vd
from . import win32

PAUSE_EVENT = "Local\\YcomputerUse.Paused"


class Blocked(Exception):
    """An action was refused to protect the user. Not a bug: the message tells the model what to do."""

    def __init__(self, message: str, code: str) -> None:
        super().__init__(message)
        self.code = code


class SharedPause:
    """Pause switch shared by all server processes of this Windows session (a named manual-reset event)."""

    def __init__(self, name: str) -> None:
        self.handle = win32.CreateEventW(None, True, False, name)
        self._local = False  # only used if Windows refuses to create the event

    def get(self) -> bool:
        if not self.handle:
            return self._local
        return win32.WaitForSingleObject(self.handle, 0) == win32.WAIT_OBJECT_0

    def set(self, paused: bool) -> None:
        self._local = paused
        if self.handle:
            (win32.SetEvent if paused else win32.ResetEvent)(self.handle)


class Guard:
    def __init__(self, cfg, activity, pause_name: str = PAUSE_EVENT) -> None:
        self.cfg = cfg
        self.activity = activity
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.agent_desktop: uuid.UUID | None = vd.resolve_desktop(cfg.desktop, win32.client_process_ids())
        self.current_desktop: uuid.UUID | None = vd.current_desktop()
        if self.agent_desktop is None and cfg.desktop.lower() not in ("current", "here", "auto", ""):
            raise SystemExit(f"ycomputer-use: no virtual desktop matches --desktop {cfg.desktop!r}")
        self._known_desktops = vd.desktop_ids()
        self._pause = SharedPause(pause_name)
        self._known_paused = self._pause.get()
        self.pause_source = "another AI client" if self._known_paused else ""
        self.last_physical = 0.0
        self.last_physical_kind = ""
        self.last_switch = 0.0  # when the desktop on screen last changed
        self.sentinel = 0  # a window on the agent desktop, watched while acting (see refresh_desktop)
        self.acting = 0
        self.acted_at = 0.0  # when the last action ended
        self.watching: list = []  # the monitors that are being watched live right now (recorder.py)
        self.interrupt = threading.Event()
        self.listeners: list[Callable[[str], None]] = []
        self.hotkey_state = "starting"  # ok | shared | taken | disabled

    # ------------------------------------------------------------------ state
    @property
    def agent_name(self) -> str:
        return vd.desktop_name(self.agent_desktop) if self.agent_desktop else "this desktop"

    @property
    def user_paused(self) -> bool:
        return self._pause.get()

    def desktop_active(self) -> bool:
        """Is the agent desktop on screen, as of the last update? See refresh_desktop() for a live answer."""
        if self.agent_desktop is None:  # virtual desktops unavailable: single desktop
            return True
        return self.current_desktop == self.agent_desktop

    def hidden_by(self) -> str:
        """What keeps the agent from seeing its desktop: 'task_view', 'other_desktop', or '' if it is on screen.

        Asks Windows instead of trusting the last update (cheap, no side effects).
        """
        if vd.task_view_open():
            return "task_view"
        if self.agent_desktop is not None and (vd.current_desktop() or self.current_desktop) != self.agent_desktop:
            return "other_desktop"
        return ""

    def on_screen_now(self) -> bool:
        return not self.hidden_by()

    def refresh_desktop(self, sentinel: int | None = None) -> bool:
        """Is the agent desktop on screen (and not covered by Task View) at this very moment?

        Never relies on the monitor thread having noticed a switch. Explorer may also move away a moment before it
        updates the registry, so while acting we additionally watch a window that lives on the agent desktop: the
        instant Windows cloaks it, or says it is not on the current desktop, the user has left.
        """
        self.set_current_desktop(vd.current_desktop())
        if not self.desktop_active() or vd.task_view_open():
            return False
        s = self.sentinel if sentinel is None else sentinel
        return not (s and (win32.is_cloaked(s) or vd.on_current_desktop(s) is False))

    def agent_desktop_exists(self) -> bool:
        if self.agent_desktop is None or not self._known_desktops:
            return True
        return self.agent_desktop in self._known_desktops

    def user_active_age(self) -> float | None:
        age = time.monotonic() - self.last_physical
        return age if age < self.cfg.takeover_seconds else None

    def _emit(self, what: str) -> None:
        for fn in list(self.listeners):
            try:
                fn(what)
            except Exception:
                pass

    # ------------------------------------------------------------------ updates (from monitor threads)
    def set_current_desktop(self, desktop: uuid.UUID | None) -> bool:
        with self.cond:
            if desktop is None or desktop == self.current_desktop:  # None = can't tell right now: keep what we know
                return False
            was_active = self.desktop_active()
            if self.agent_desktop is None:  # nothing to go by until now; the agent's desktop is the one that came first
                self.agent_desktop = next(iter(vd.desktop_ids()), desktop)
            self.current_desktop = desktop
            self.last_switch = time.monotonic()
            self._known_desktops = vd.desktop_ids()
            now_active = self.desktop_active()
            if was_active and not now_active and self.acting:
                self.interrupt.set()
            self.cond.notify_all()
        if was_active != now_active:
            self._emit("desktop_active" if now_active else "desktop_inactive")
        return True

    def note_physical_input(self, kind: str, age: float = 0.0) -> None:
        # Called for every *physical* (non-injected) input event, possibly from a low-level hook: keep it tiny.
        self.last_physical = time.monotonic() - age
        self.last_physical_kind = kind
        if self.acting and self.desktop_active():
            self.interrupt.set()

    def set_paused(self, paused: bool, source: str) -> None:
        with self.cond:
            if self.user_paused == paused:
                return
            self._pause.set(paused)
            self._known_paused = paused
            self.pause_source = source if paused else ""
            if paused:
                self.interrupt.set()
            self.cond.notify_all()
        self._emit("paused" if paused else "resumed")
        self.activity.note(("Paused" if paused else "Resumed") + f" by the user ({source})", "warn" if paused else "info")

    def toggle_pause(self, source: str) -> None:
        self.set_paused(not self.user_paused, source)

    def sync_pause(self) -> None:
        """Notice a pause/resume that was made in another server process (called regularly by a monitor thread)."""
        with self.cond:
            now = self.user_paused
            if now == self._known_paused:
                return
            self._known_paused = now
            self.pause_source = "another AI client's hotkey or viewer" if now else ""
            if now:
                self.interrupt.set()
            self.cond.notify_all()
        self._emit("paused" if now else "resumed")
        self.activity.note(("Paused" if now else "Resumed") + " by the user (from another AI client)", "warn" if now else "info")

    def rebind(self, desktop: uuid.UUID | None) -> None:
        """Only reachable from the user-facing viewer, never from a model tool."""
        with self.cond:
            self.agent_desktop = desktop
            self._known_desktops = vd.desktop_ids()
            self.cond.notify_all()
        self._emit("desktop_active" if self.desktop_active() else "desktop_inactive")
        self.activity.note(f"Agent re-bound to {self.agent_name} by the user", "warn")

    # ------------------------------------------------------------------ checks
    def _not_here(self, note: str = "") -> Blocked:
        if vd.task_view_open():
            return Blocked(
                "Paused: Task View is open. It shows and controls all of the user's desktops, so this agent neither "
                "sees nor touches it. Actions resume when the user closes it; call wait_for(condition='desktop_active', "
                "timeout=120) to wait for that instead of retrying." + note,
                "task_view",
            )
        return Blocked(
            f"Paused: the user is on another virtual desktop. This agent is bound to '{self.agent_name}' and never "
            "sees or controls other desktops. Actions resume automatically when the user switches back; call "
            "wait_for(condition='desktop_active', timeout=120) to wait for that instead of retrying." + note,
            "other_desktop",
        )

    def check(self, kind: str) -> None:
        """kind = 'input' (mouse/keyboard/clipboard/launch/focus) or 'pattern' (UI Automation, no mouse)."""
        if getattr(self.cfg, "read_only", False):
            raise Blocked("This server runs in read-only (observe) mode: you can look at the agent desktop but not act. "
                          "Tell the user what you would do instead.", "read_only")
        if self.user_paused:
            raise Blocked(
                "Paused by the user (pause hotkey or live viewer). Do not keep retrying: call "
                "wait_for(condition='resumed', timeout=300) or ask the user to resume.",
                "paused",
            )
        active = self.refresh_desktop()
        if not self.agent_desktop_exists():
            raise Blocked(
                f"The agent's virtual desktop ('{self.agent_name}') was closed, so the agent is stopped. The user can "
                "re-bind it from the live viewer or restart the MCP server.",
                "desktop_closed",
            )
        if kind == "input":
            if not active:
                raise self._not_here()
            name = win32.input_desktop_name()
            if name is None or name.lower() != "default":
                raise Blocked(
                    "A secure Windows screen is showing (UAC prompt, lock screen or Ctrl+Alt+Del). Only the user can "
                    "interact with it; wait_for(condition='user_idle') and try again later.",
                    "secure_desktop",
                )
        elif kind == "pattern":
            if not active and not self.cfg.background_actions:
                raise self._not_here(" (Background UI Automation actions are disabled; the user can enable them with "
                                     "--background-actions.)")
        if active:
            age = self.user_active_age()
            if age is not None:
                raise Blocked(
                    f"The user is using the mouse/keyboard right now (last input {age:.1f}s ago), so the agent yields "
                    "control. Wait a moment and retry, or call wait_for(condition='user_idle').",
                    "user_active",
                )

    def wait_clear(self, kind: str, timeout: float | None = None) -> None:
        """Like check(), but rides out the short 'user is typing' window before giving up."""
        deadline = time.monotonic() + (timeout if timeout is not None else self.cfg.takeover_seconds + 1.5)
        while True:
            try:
                self.check(kind)
                return
            except Blocked as b:
                if b.code != "user_active" or time.monotonic() >= deadline:
                    raise
            time.sleep(0.05)

    def checkpoint(self, kind: str = "input", progress: str = "") -> None:
        """Call between the steps of a long action (typing, dragging...)."""
        here = self.refresh_desktop()
        if self.interrupt.is_set() or not here:
            self.interrupt.clear()
            if self.user_paused:
                why = "the user paused the agent"
            elif not here:
                why = ("the user opened Task View" if vd.task_view_open()
                       else "the user switched to another virtual desktop")
            elif self.user_active_age() is not None:
                why = f"the user touched the {self.last_physical_kind}"
            else:
                why = "it was cancelled"
            raise Blocked(
                f"Stopped mid-action because {why}{(' (' + progress + ')') if progress else ''}. The agent yields "
                "control; re-check the screen before continuing.",
                "interrupted",
            )
        self.check(kind)

    @contextmanager
    def acting_scope(self, sentinel: int = 0):
        with self.lock:
            self.acting += 1
            if self.acting == 1:
                self.interrupt.clear()
                self.sentinel = sentinel
        self._emit("acting")
        try:
            yield
        finally:
            with self.lock:
                self.acting -= 1
                self.acted_at = time.monotonic()
                if not self.acting:
                    self.sentinel = 0
            if not self.acting:
                self._emit("idle")

    # ------------------------------------------------------------------ waiting helpers
    def wait_until(self, predicate: Callable[[], bool], timeout: float, poll: float = 0.1) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self.cond:
            while not predicate():
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cond.wait(min(poll, left))
        return True

    def status_line(self) -> str:
        where = {"": "on screen", "task_view": "hidden while Task View is open",
                 "other_desktop": "NOT on screen - user is elsewhere"}[self.hidden_by()]
        parts = [f"agent desktop: {self.agent_name} ({where})"]
        if self.user_paused:
            parts.append(f"PAUSED by user ({self.pause_source})")
        age = self.user_active_age()
        if age is not None and self.desktop_active():
            parts.append(f"user active {age:.1f}s ago")
        return "; ".join(parts)


class ActionLock:
    """Cross-process mutex so two AI clients never drive the mouse at the same time."""

    def __init__(self, name: str = "Local\\YcomputerUse.Input") -> None:
        self.handle = win32.CreateMutexW(None, False, name)

    @contextmanager
    def hold(self, timeout: float = 15.0):
        if not self.handle:
            yield
            return
        rc = win32.WaitForSingleObject(self.handle, int(timeout * 1000))
        if rc not in (0x0, 0x80):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise Blocked(
                "Another AI agent (a second MCP client) is controlling the mouse/keyboard right now. Try again shortly.",
                "busy",
            )
        try:
            yield
        finally:
            win32.ReleaseMutex(self.handle)
