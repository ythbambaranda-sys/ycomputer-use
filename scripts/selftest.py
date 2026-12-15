"""End-to-end self-test: starts the server over stdio with a real MCP client and calls its tools.

    uv run python scripts/selftest.py                  # everything that works without your mouse, keyboard or focus
    uv run python scripts/selftest.py --interactive    # real typing, clicking, dragging... in a throwaway test window
    uv run python scripts/selftest.py --desktop-test   # opens a temporary virtual desktop and Task View, proves the
                                                       # agent can't see or touch them, then closes them again
    ... --wait-idle 25                                 # start by itself once you've been hands-off for 25 seconds

The live tests need about a minute each with your hands off the mouse and keyboard (if you touch them, the agent yields
and the test waits for you). They only ever type into their own test windows, never into your apps or files. Results are
checked against what those windows recorded, not against what the server claims.

The screenshots it takes show your real desktop, so they are deleted at the end. Add --keep-images to keep them in
./selftest-out/ next to this script.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager

sys.coinit_flags = 0  # same COM setup as the server; must be set before comtypes is imported

from mcp.client.session import ClientSession  # noqa: E402
from mcp.client.stdio import StdioServerParameters, stdio_client  # noqa: E402

from ycomputer_use import vdesktop as vd  # noqa: E402
from ycomputer_use import win32  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "selftest-out")
KEEP_IMAGES = "--keep-images" in sys.argv
TITLE = "Ycomputer use self-test"
LONG_TEXT = "0123456789" * 300
WIN, CTRL, ALT, SHIFT, LEFT, RIGHT, KEY_D, F4, F11 = 0x5B, 0x11, 0x12, 0x10, 0x25, 0x27, 0x44, 0x73, 0x7A
TAB, ESC = 0x09, 0x1B


class Abort(Exception):
    """The live test can't go on safely."""


AGENT_DESKTOP = ""  # GUID of the desktop the test server works on (from its status); "" = only one desktop
SERVER_DESKTOP = ""  # --agent-desktop: passed to every test server as --desktop


def agent_desktop_shown() -> bool:
    return not AGENT_DESKTOP or str(vd.current_desktop() or "").lower() == AGENT_DESKTOP


def wait_for_agent_desktop(steady: float = 3.0, timeout: float = 900) -> bool:
    """Until the agent's desktop has been on screen for `steady` seconds in a row (a quick visit doesn't count)."""
    since, end = None, time.monotonic() + timeout
    while time.monotonic() < end:
        if agent_desktop_shown():
            since = since or time.monotonic()
            if time.monotonic() - since >= steady:
                return True
        else:
            since = None
        time.sleep(0.1)
    return False


# --------------------------------------------------------------------------- the person's side


def chord(*vks: int) -> float:
    """Press a shortcut the way a person would (virtual desktops, pause hotkey). Returns when the last key went down."""
    import ctypes

    ext = {WIN, LEFT, RIGHT}
    pressed = 0.0
    for vk in vks:
        ctypes.windll.user32.keybd_event(vk, 0, 1 if vk in ext else 0, 0)
        pressed = time.perf_counter()
        time.sleep(0.03)
    for vk in reversed(vks):
        ctypes.windll.user32.keybd_event(vk, 0, (1 if vk in ext else 0) | 2, 0)
        time.sleep(0.03)
    return pressed


class SwitchWatch(threading.Thread):
    """Times the signals by which Windows reveals that the person left a desktop."""

    def __init__(self, hwnd: int, home) -> None:
        super().__init__(daemon=True)
        self.hwnd, self.home = hwnd, home
        self.at: dict[str, float] = {}
        self.done = threading.Event()
        self.start()

    def run(self) -> None:
        vd.ensure_com()
        tests = {
            "another window in front": lambda: win32.h(win32.GetForegroundWindow()) != self.hwnd,
            "agent's window hidden": lambda: win32.is_cloaked(self.hwnd),
            "window not on this desktop": lambda: vd.on_current_desktop(self.hwnd) is False,
            "registry": lambda: vd.current_desktop() != self.home,
        }
        while not self.done.wait(0.0005):
            for name, test in tests.items():
                if name not in self.at and test():
                    self.at[name] = time.perf_counter()

    def report(self, pressed: float) -> str:
        self.done.set()
        self.join(2)
        order = sorted(self.at.items(), key=lambda kv: kv[1])
        return ", ".join(f"{name} +{(t - pressed) * 1000:.0f} ms" for name, t in order)


def input_age() -> float:
    """Seconds since anything touched the mouse or keyboard."""
    return ((win32.GetTickCount() - win32.last_input_tick()) & 0xFFFFFFFF) / 1000.0


def fullscreen_in_front() -> bool:
    """A game or a fullscreen video: not something to pop test windows over."""
    from ycomputer_use.capture import monitors

    fg = win32.h(win32.GetForegroundWindow())
    if not fg or win32.class_name(fg) in ("Progman", "WorkerW"):
        return False
    l, t, r, b = win32.raw_window_rect(fg)
    return any(l <= m.left and t <= m.top and r >= m.left + m.width and b >= m.top + m.height for m in monitors())


async def wait_for_quiet(seconds: float, max_wait: float = 1500) -> bool:
    print(f"waiting until you've been hands-off for {seconds:.0f} s (and nothing is fullscreen)...", flush=True)
    return await wait_until(lambda: input_age() >= seconds and not fullscreen_in_front(), max_wait, 0.5)


async def wait_until(predicate, timeout: float = 5.0, poll: float = 0.02) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        await asyncio.sleep(poll)
    return bool(predicate())


class TestApp:
    """The throwaway window (testapp.ps1) and what it really received."""

    def __init__(self, title: str, label: str = "", quiet: bool = False, anywhere: bool = False) -> None:
        self.title = title
        self.anywhere = anywhere  # the trap window opens on the user's (test) desktop on purpose
        self.proc = None
        self.state_file = os.path.join(OUT, f"testapp-{os.getpid()}-{title.split()[0].lower()}.json")
        if os.path.exists(self.state_file):
            os.remove(self.state_file)
        # Windows opens a new window on the desktop on screen: never start one while you are on your own desktop.
        if not anywhere:
            if not agent_desktop_shown():
                print("[wait] test windows only open on the agent's desktop: switch to it to go on", flush=True)
            if not wait_for_agent_desktop():
                raise Abort("the agent's desktop didn't come on screen, so no test window was opened")
        self.proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File",
             os.path.join(HERE, "testapp.ps1"), "-StateFile", self.state_file, "-Title", title, "-Label", label]
            + (["-Quiet"] if quiet else []),
            creationflags=0x08000000, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def state(self) -> dict:
        for _ in range(100):
            try:
                with open(self.state_file, encoding="utf-8") as f:
                    return json.load(f)
            except (OSError, ValueError):
                time.sleep(0.02)
        return {}

    async def expect(self, predicate, timeout: float = 3.0) -> dict:
        await wait_until(lambda: predicate(self.state()), timeout, 0.05)
        return self.state()

    def hwnd(self) -> int:
        return next((h for h in win32.enum_windows()
                     if win32.IsWindowVisible(h) and win32.window_text(h) == self.title), 0)

    def on_agent_desktop(self) -> None:
        """Close the window at once if it opened on another desktop (you switched while it was loading)."""
        h = self.hwnd()
        if h and not self.anywhere and AGENT_DESKTOP and str(vd.window_desktop(h) or "").lower() != AGENT_DESKTOP:
            self.close()
            raise Abort("the test window opened on another desktop (you switched while it loaded), so it was closed")

    def close(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
        try:
            os.remove(self.state_file)
        except OSError:
            pass


# --------------------------------------------------------------------------- the AI client's side


def text_of(res) -> str:
    return "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")


def save_images(res, name: str) -> list[str]:
    paths = []
    for c in res.content:
        if getattr(c, "type", "") == "image":
            p = os.path.join(OUT, f"{name}.{'png' if 'png' in c.mime_type else 'jpg'}")
            with open(p, "wb") as f:
                f.write(base64.b64decode(c.data))
            paths.append(p)
    return paths


class Runner:
    def __init__(self, session: ClientSession) -> None:
        self.s = session
        self.failures = 0
        self.takeovers = 0

    def check(self, ok: bool, what: str, detail: str = "") -> bool:
        print(f"[{'ok  ' if ok else 'FAIL'}] check: {what}" + (f"  ({detail})" if detail and not ok else ""))
        if not ok:
            self.failures += 1
        return ok

    async def raw(self, name: str, args: dict | None = None):
        res = await self.s.call_tool(name, args or {}, read_timeout_seconds=200)
        return res, text_of(res)

    async def call(self, name: str, args: dict | None = None, expect_error: bool = False, show: int = 12,
                   image_name: str = ""):
        t0 = time.perf_counter()
        res, body = await self.raw(name, args)
        dt = (time.perf_counter() - t0) * 1000
        ok = bool(res.is_error) == expect_error
        if not ok:
            self.failures += 1
        print(f"[{'ok  ' if ok else 'FAIL'}] {name}({args or ''}) {dt:.0f} ms"
              + (" (refused, as it should be)" if expect_error and res.is_error else ""))
        for line in body.splitlines()[:show]:
            print("       " + line[:230])
        if len(body.splitlines()) > show:
            print(f"       ... ({len(body.splitlines()) - show} more lines)")
        for p in save_images(res, image_name or name):
            if KEEP_IMAGES:
                print(f"       image -> {p}")
        return res, body

    async def idle(self, quiet: float = 0.0) -> None:
        """Wait until the agent may act - after a takeover, until the person has really let go for a few seconds."""
        if quiet and not await wait_until(lambda: input_age() >= quiet, 240, 0.2):
            raise Abort("you were using the PC, so the test made way for you")
        _, body = await self.raw("wait_for", {"condition": "user_idle", "timeout": 90})
        if "idle" not in body:
            raise Abort("the mouse/keyboard stayed in use for 90 s, so nothing more was typed")

    async def act(self, name: str, args: dict, show: int = 3, image_name: str = ""):
        """An action that must work. If the person touches the mouse or keyboard, wait for them and try again."""
        for _ in range(8):
            t0 = time.perf_counter()
            res, body = await self.raw(name, args)
            dt = (time.perf_counter() - t0) * 1000
            if res.is_error and ("The user is using the mouse" in body or "the user touched" in body):
                self.takeovers += 1
                print(f"[note] you touched the mouse or keyboard, the agent yielded: {body.splitlines()[0][:110]}")
                await self.idle(quiet=6)
                continue
            if res.is_error and "the user is on another virtual desktop" in body:
                print("[note] you went to another desktop; the test waits until you are back", flush=True)
                _, back = await self.raw("wait_for", {"condition": "desktop_active", "timeout": 600})
                if "is on screen" not in back:
                    raise Abort("you stayed on another desktop for 10 minutes")
                await self.idle(quiet=3)
                continue
            if res.is_error:
                self.failures += 1
            shown = {k: (v if not isinstance(v, str) or len(v) < 60 else v[:57] + "...") for k, v in args.items()}
            print(f"[{'FAIL' if res.is_error else 'ok  '}] {name}({shown}) {dt:.0f} ms")
            for line in body.splitlines()[:show]:
                print("       " + line[:230])
            for p in save_images(res, image_name or name):
                if KEEP_IMAGES:
                    print(f"       image -> {p}")
            return res, body
        raise Abort("the mouse/keyboard kept being used")

    async def click_name(self, name: str, front: str, **extra):
        """click(name=...) acts on whatever window is in front, and may click text it reads off the screen. So bring the
        test's own window to the front first, and click nothing if another app's window stays there."""
        for _ in range(3):
            if win32.window_text(win32.h(win32.GetForegroundWindow())) == front:
                return await self.act("click", {"name": name, **extra}, show=1)
            await self.act("window_action", {"window": front, "action": "focus"}, show=0)
            await asyncio.sleep(0.3)
        self.check(False, f"{front!r} is in front before click(name={name!r})",
                   "another window stayed in front, so nothing was clicked")
        return None, ""

    async def ids(self, window: str) -> dict[str, int]:
        """Element ids of a window by visible name."""
        _, a = await self.raw("get_ui", {"window": window})
        _, b = await self.raw("find", {"text": "Canvas", "window": window})
        return {m.group(3): int(m.group(1)) for m in re.finditer(r'\[(\d+)\] (\w+) "([^"]*)"', a + "\n" + b)}


@asynccontextmanager
async def server(*extra: str):
    """A fresh server process with a connected MCP client."""
    desktop = ["--desktop", SERVER_DESKTOP] if SERVER_DESKTOP else []
    params = StdioServerParameters(command=sys.executable,
                                   args=["-m", "ycomputer_use", "--viewer-port", "8775", "--overlay-seconds", "5",
                                         "--pause-hotkey", "ctrl+alt+shift+f11", *desktop, *extra],
                                   env={"PYTHONUNBUFFERED": "1"})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            yield Runner(session), init


# --------------------------------------------------------------------------- read-only checks


async def readonly_checks(r: Runner) -> None:
    await r.call("status", show=20)
    await r.call("list_windows", show=20)
    await r.call("screenshot")
    await r.call("screenshot", {"marks": True}, show=8, image_name="screenshot-marks")
    await r.call("get_ui", {"window": "taskbar"}, show=8)
    await r.call("find", {"text": "Start", "role": "Button"})
    await r.call("read_text", {"x": 0, "y": 0, "width": 640, "height": 200}, show=4)
    await r.call("zoom", {"x": 0, "y": 0, "width": 300, "height": 150})
    await r.call("get_events", {"since": 0, "max_events": 8})
    await r.call("wait_for", {"condition": "seconds", "timeout": 0.5})
    _, body = await r.call("batch", {"steps": [{"action": "wait", "seconds": 0.2},
                                               {"action": "wait_for", "condition": "seconds", "timeout": 0.2,
                                                "x": 3, "text": None}]}, show=4)
    r.check(body.count("Waited") == 2, "batch runs steps and ignores fields that don't apply")
    await r.call("press_keys", {"keys": "win+ctrl+d"}, expect_error=True, show=2)
    r.check(len(vd.desktop_ids()) <= max(1, START_DESKTOPS), "no virtual desktop was created by the agent")


START_DESKTOPS = len(vd.desktop_ids())


async def background_checks(r: Runner) -> None:
    print("\n--- working in an app without your mouse, keyboard or focus (off-screen test window) ---")
    front = win32.h(win32.GetForegroundWindow())
    mouse = win32.cursor_pos()
    app = TestApp("Background self-test", quiet=True)
    try:
        await wait_until(lambda: app.hwnd() and app.state(), 25, 0.1)
        app.on_agent_desktop()

        async def find(name: str, window: str) -> int:
            _, body = await r.raw("find", {"text": name, "window": window, "max_results": 1})
            m = re.search(r"\[(\d+)\]", body)
            return int(m.group(1)) if m else 0

        ids = {n: await find(n, app.title) for n in ("Notes", "Enable option", "Open dialog")}
        if not r.check(all(ids.values()), "find its controls", str(ids)):
            return
        await r.act("element_action", {"element": ids["Notes"], "action": "set_value", "value": "line 1\nline 2"}, show=1)
        st = await app.expect(lambda s: s["text"])
        r.check(st["text"] == "line 1\r\nline 2" == st["shown"], "a filled-in field is noticed by its app", repr(st["text"]))
        await r.act("element_action", {"element": ids["Enable option"], "action": "toggle"}, show=1)
        r.check((await app.expect(lambda s: s["option"]))["option"], "tick a checkbox")
        _, body = await r.act("element_action", {"element": ids["Open dialog"], "action": "invoke"}, show=1)
        r.check("Self-test dialog" in body, "the result names the dialog that opened", body)
        ok = await find("OK", "Self-test dialog")
        if r.check(bool(ok), "the dialog can be read while it is open"):
            await r.act("element_action", {"element": ok, "action": "invoke"}, show=1)
        st = await app.expect(lambda s: s["dialog"] == "OK")
        r.check(st["dialog"] == "OK", "answer the dialog", st["dialog"])
        moved = win32.cursor_pos() != mouse or win32.h(win32.GetForegroundWindow()) != front
        print("[note] you used the PC meanwhile" if moved else "[ok  ] check: your pointer and the window in front were left alone")
    finally:
        app.close()


# --------------------------------------------------------------------------- live typing and clicking


async def open_test_window(r: Runner, app: TestApp) -> dict[str, int]:
    await wait_until(lambda: app.hwnd(), 25, 0.05)
    app.on_agent_desktop()
    _, body = await r.raw("wait_for", {"condition": "window_open", "query": app.title, "timeout": 25})
    if "Window open" not in body:
        raise Abort("the test window did not open")
    await r.idle()
    _, body = await r.act("window_action", {"window": app.title, "action": "focus"}, show=1)
    if not r.check(win32.h(win32.GetForegroundWindow()) == app.hwnd(), "the test window is in front"):
        raise Abort("the test window could not be brought to the front")
    ids = await r.ids(app.title)
    missing = [n for n in ("Notes", "Count me", "Enable option", "Open dialog", "Items", "Canvas") if n not in ids]
    if not r.check(not missing, "get_ui sees every control of the test window", f"missing {missing}; got {ids}"):
        raise Abort("controls not found")
    return ids


OTHER_SIGNS: set[int] = set()  # of servers that were running before: they can glow for a minute after their last step


def signs() -> set[int]:
    return {h for h in win32.enum_windows() if win32.class_name(h) == "YcomputerUseOverlay"}


def overlay_visible() -> bool:
    return any(win32.IsWindowVisible(h) for h in signs() - OTHER_SIGNS)


async def interactive_test(r: Runner) -> None:
    print("\n--- live typing and clicking, in a throwaway window ---")
    app = TestApp(TITLE)
    try:
        ids = await open_test_window(r, app)

        msg = "Hello from ycomputer-use! ünïcödé ✓ 😀\nsecond line\twith a tab"
        border = asyncio.create_task(wait_until(overlay_visible, 4))
        await r.act("type_text", {"element": ids["Notes"], "text": msg})
        st = await app.expect(lambda s: s["text"].replace("\r\n", "\n") == msg)
        r.check(st["text"].replace("\r\n", "\n") == msg, "every typed character arrived, incl. accents, emoji, Enter, Tab",
                repr(st["text"]))
        r.check(await border, "the on-screen border is shown while the AI acts")
        _, ui = await r.raw("get_ui", {"window": TITLE, "query": "Hello from"})
        r.check("Hello from ycomputer-use" in ui, "get_ui shows the live value of the field")

        res, _ = await r.raw("screenshot", {})
        from PIL import Image

        img = Image.open(save_images(res, "screenshot-while-border")[0]).convert("RGB")
        edge = [img.getpixel((1, y)) for y in range(0, img.height, 5)]
        orange = sum(1 for p in edge if abs(p[0] - 255) < 40 and abs(p[1] - 140) < 40 and abs(p[2] - 32) < 60)
        r.check(orange < len(edge) // 4, "the border never shows up in the AI's screenshots", f"{orange}/{len(edge)} px")

        await r.act("type_text", {"element": ids["Notes"], "text": "replaced", "clear": True}, show=1)
        st = await app.expect(lambda s: s["text"] == "replaced")
        r.check(st["text"] == "replaced", "clear=true replaces the text", repr(st["text"]))
        await r.act("element_action", {"element": ids["Notes"], "action": "set_value", "value": "set instantly"}, show=1)
        st = await app.expect(lambda s: s["text"] == "set instantly")
        r.check(st["text"] == "set instantly", "set_value fills a field without the keyboard", repr(st["text"]))

        _, clicked = await r.act("click", {"element": ids["Count me"]}, show=1)
        await r.click_name("Count me", TITLE, clicks=2)
        st = await app.expect(lambda s: s["clicks"] == 3)
        r.check(st["clicks"] == 3, "click by id and double-click by name", str(st["clicks"]))
        took = []
        for _ in range(5):
            # An AI takes longer than this to read an answer. Calls that come at once are taken as sent together, and
            # each waits until the app has had its full time with the click before (Engine.DONE), so it isn't timed.
            await asyncio.sleep(0.6)
            start = time.perf_counter()
            res, _ = await r.raw("click", {"element": ids["Count me"]})
            if not res.is_error:  # you may have touched the mouse
                took.append(time.perf_counter() - start)
        typical = sorted(took)[len(took) // 2] if took else 9.0
        r.check(typical < 0.4, "a click is answered soon", f"{typical:.2f} s")
        print(f"       a click takes {typical:.2f} s")
        await r.act("element_action", {"element": ids["Enable option"], "action": "toggle"}, show=1)
        on = (await app.expect(lambda s: s["option"]))["option"]
        await r.act("click", {"element": ids["Enable option"]}, show=1)
        off = not (await app.expect(lambda s: not s["option"]))["option"]
        r.check(on and off, "checkbox: toggled by UI Automation, then by the mouse")
        await r.act("scroll", {"element": ids["Items"], "direction": "down", "amount": 5}, show=1)
        st = await app.expect(lambda s: s["topIndex"] > 0)
        r.check(st["topIndex"] > 0, "the mouse wheel scrolls a list", str(st["topIndex"]))

        await r.act("click", {"element": ids["Canvas"], "button": "right", "modifiers": "ctrl"}, show=1)
        st = await app.expect(lambda s: s["lastMouse"] == "Right+Control")
        r.check(st["lastMouse"] == "Right+Control", "right-click with Ctrl held", st["lastMouse"])

        # A button the canvas only draws: no control has its name, so it must be found on the screen (OCR).
        _, body = await r.call("find", {"text": "Tap here", "window": TITLE}, show=3)
        r.check("drawn in 1 place" in body, "find says where text the app draws itself is", body[:160])
        await r.click_name("Tap here", TITLE)
        st = await app.expect(lambda s: s["taps"] == 1)
        r.check(st["taps"] == 1, "a button the app only draws is clicked by its name (OCR)", str(st["taps"]))
        res, body = await r.call("screenshot", {"window": TITLE, "marks": True}, show=3, image_name="screenshot-window")
        r.check(body.startswith(f'Picture of "{TITLE}"') and "Count me" in body and len(res.content) > 1,
                "screenshot(window=) shows that window alone, with its elements marked", body[:160])
        r.check(f'[{ids["Canvas"]}] Pane "Canvas"' in body, "a drawing surface (the canvas) is marked too, to drag on",
                body[:160])
        # The same drawn button again, by where it is in that picture: its blue is the only such colour in the window.
        img = Image.open(save_images(res, "screenshot-window")[0]).convert("RGB")
        blue = [(x, y) for y in range(img.height) for x in range(img.width)
                if all(abs(have - want) < 12 for have, want in zip(img.getpixel((x, y)), (176, 196, 222)))]
        if r.check(bool(blue), "the picture shows the drawn button"):
            xs, ys = [x for x, _ in blue], [y for _, y in blue]
            await r.act("click", {"window": TITLE, "x": (min(xs) + max(xs)) // 2, "y": (min(ys) + max(ys)) // 2}, show=1)
            st = await app.expect(lambda s: s["taps"] == 2)
            r.check(st["taps"] == 2, "click(window=, x, y) clicks that spot of the picture", str(st["taps"]))
        _, ui = await r.raw("get_ui", {"window": TITLE})
        r.check(f'[{ids["Canvas"]}] Pane "Canvas"' in ui, "get_ui lists the canvas", ui[:160])

        # Pixel accuracy: drag between two screenshot points and compare with the real mouse positions the app saw.
        _, shot = await r.raw("screenshot", {})
        vw, vh, mw, mh, ml, mt = map(int, re.search(
            r"Screenshot (\d+)x(\d+) \(view = monitor \d+ \((\d+)x(\d+) at (-?\d+),(-?\d+)\)", shot).groups())
        _, found = await r.raw("find", {"text": "Canvas", "window": TITLE})
        cx, cy = map(int, re.search(r'"Canvas".*?@(\d+),(\d+)', found).groups())
        a, b = (cx - 100, cy - 60), (cx + 110, cy + 50)
        await r.act("drag", {"x1": a[0], "y1": a[1], "x2": b[0], "y2": b[1]}, show=1)
        scale = min(1.0, vw / mw, vh / mh)
        want = [ml + round(a[0] / scale), mt + round(a[1] / scale), ml + round(b[0] / scale), mt + round(b[1] / scale)]
        st = await app.expect(lambda s: s["dragX2"] >= 0 and abs(s["dragX2"] - want[2]) <= 1)
        got = [st["dragX1"], st["dragY1"], st["dragX2"], st["dragY2"]]
        r.check(all(abs(g - w) <= 1 for g, w in zip(got, want)), "a drag starts and ends on the exact pixel",
                f"wanted {want}, got {got}")
        r.check(st["dragMoves"] >= 5, "a drag really moves with the button held", str(st["dragMoves"]))

        # Drag by element ids: from the middle of the canvas onto the "Count me" button. The canvas keeps the mouse
        # while its button is down, so it is the canvas that sees where the drag ends.
        bx, by = map(int, re.search(r"Clicked at (\d+),(\d+)", clicked).groups())
        await r.act("drag", {"element": ids["Canvas"], "to_element": ids["Count me"]}, show=1)
        want = [ml + round(cx / scale), mt + round(cy / scale), ml + round(bx / scale), mt + round(by / scale)]
        st = await app.expect(lambda s: abs(s["dragX2"] - want[2]) <= 2 and abs(s["dragY2"] - want[3]) <= 2)
        got = [st["dragX1"], st["dragY1"], st["dragX2"], st["dragY2"]]
        r.check(all(abs(g - w) <= 2 for g, w in zip(got, want)),
                "a drag by element ids goes from the middle of one to the middle of the other", f"wanted {want}, got {got}")

        _, body = await r.act("element_action", {"element": ids["Open dialog"], "action": "invoke"}, show=4)
        r.check("Self-test dialog" in body, "the result of an action names the dialog it opened")
        await r.click_name("OK", "Self-test dialog")
        st = await app.expect(lambda s: s["dialog"] == "OK")
        r.check(st["dialog"] == "OK", "a modal dialog is answered by clicking a button by name", st["dialog"])
        _, body = await r.act("click", {"element": ids["Open dialog"]}, show=4)
        r.check("Self-test dialog" in body, "the result of a click names the dialog it opened too", body)
        await r.click_name("OK", "Self-test dialog")

        await r.act("batch", {"steps": [{"tool": "click", "element": ids["Notes"]},
                                        {"tool": "press_keys", "keys": "ctrl+a, delete"},
                                        {"tool": "type_text", "text": "typed in one batch"},
                                        {"tool": "element_action", "action": "toggle",
                                         "element": ids["Enable option"]}]}, show=0)
        st = await app.expect(lambda s: s["text"] == "typed in one batch" and s["option"])
        r.check(st["text"] == "typed in one batch", "a batch of click, shortcut and typing", repr(st["text"]))
        r.check(st["option"], "a batch step can give element_action its own action (tick a checkbox)")
        await asyncio.sleep(3)
        r.check(overlay_visible(), "the border stays on while the AI thinks about its next step")
        r.check(await wait_until(lambda: not overlay_visible(), 5), "the border disappears when the AI is done")

        _, body = await r.raw("list_windows", {})
        client = re.search(r'#(\d+)[^\n]*AI client - off limits', body)
        if client:
            res, body = await r.raw("window_action", {"window": "#" + client.group(1), "action": "focus"})
            r.check(res.is_error and "AI client" in body, "the agent refuses to touch the AI client's own window", body)

        await r.act("window_action", {"window": TITLE, "action": "close"}, show=2)
        _, body = await r.raw("wait_for", {"condition": "window_closed", "query": TITLE, "timeout": 8})
        r.check("remains" in body, "close a window and wait until it is gone", body)
    finally:
        app.close()

    await calculator_test(r)


async def calculator_test(r: Runner) -> None:
    print("\n--- a real Store app: Calculator ---")
    before = {h for h in win32.enum_windows() if win32.IsWindowVisible(h)}
    _, body = await r.act("launch", {"target": "calc", "wait": 15}, show=2)
    m = re.search(r"new window \"[^\"]*\" \([^)]*\) #(\d+)", body)
    if not m:
        print("[note] Calculator did not open a new window; skipped")
        return
    win = "#" + m.group(1)
    if int(m.group(1)) in before:
        print("[note] Calculator was already open; skipped so your calculation stays as it is")
        return
    try:
        for key in ("num7Button", "plusButton", "num5Button", "equalButton"):  # ids work in every Windows language
            _, found = await r.raw("find", {"text": key, "window": win, "max_results": 1})
            e = re.search(r"\[(\d+)\]", found)
            if not r.check(bool(e), f"find Calculator's {key}", found):
                return
            await r.act("click", {"element": int(e.group(1))}, show=0)
        _, found = await r.raw("find", {"text": "CalculatorResults", "window": win})
        r.check("12" in found, "7 + 5 = 12 by clicking the buttons", found)
    finally:
        await r.act("window_action", {"window": win, "action": "close"}, show=1)


async def pause_test(r: Runner) -> None:
    print("\n--- one pause hotkey for every connected AI client ---")
    _, body = await r.raw("status", {})
    if "NOT available" in body:
        print("[note] another app owns the test shortcut; skipped")
        return
    async with server("--no-viewer", "--overlay", "off") as (second, _):
        _, mine = await r.raw("status", {})
        _, other = await second.raw("status", {})
        for who, body in (("first", mine), ("second", other)):
            print(f"       {who} client: " + next(ln for ln in body.splitlines() if "pause hotkey" in ln))
        try:
            chord(CTRL, ALT, SHIFT, F11)
            await asyncio.sleep(0.5)
            for who, x in (("first", r), ("second", second)):
                res, body = await x.raw("move_mouse", {"x": 400, "y": 300})  # harmless if it were not refused
                r.check(res.is_error and "Paused by the user" in body, f"the pause shortcut stops the {who} AI client", body[:120])
        finally:
            _, body = await r.raw("status", {})
            if "Paused by user: yes" in body:
                chord(CTRL, ALT, SHIFT, F11)
                await asyncio.sleep(0.5)
        _, a = await r.raw("status", {})
        _, b = await second.raw("status", {})
        r.check("Paused by user: no" in a and "Paused by user: no" in b, "pressing it again resumes them all")


# --------------------------------------------------------------------------- virtual desktop isolation


class Hidden:
    """The title and label of the window on your desktop. Random words, because a chat or terminal on the agent's own
    desktop may well mention this test, and that the agent is allowed to read."""

    def __init__(self) -> None:
        self.title, self.label = ("".join(random.choices("ACEFHKMNPRTUVWXY", k=9)) for _ in range(2))

    def shown_in(self, body: str) -> bool:
        told = body.replace(repr(self.title), "").lower()  # without our own question, which the tools repeat
        return any(word[i:i + 5].lower() in told for word in (self.title, self.label) for i in range(5))


async def go(target) -> bool:
    """Walk to a virtual desktop with the keyboard, like the person at the PC would."""
    for _ in range(20):
        ids, here = vd.desktop_ids(), vd.current_desktop()
        if here == target:
            return True
        if here not in ids or target not in ids:
            return False
        chord(WIN, CTRL, RIGHT if ids.index(target) > ids.index(here) else LEFT)
        await wait_until(lambda: vd.current_desktop() != here, 4)
    return False


async def desktop_test(r: Runner) -> None:
    print("\n--- a desktop you open is yours: the agent must not see or touch it ---")
    _, body = await r.raw("status", {})
    if not r.check("ON SCREEN" in body and vd.current_desktop() is not None, "the agent desktop is on screen first"):
        return
    app, hidden = TestApp(TITLE), Hidden()
    try:
        ids = await isolation_rounds(r, app, hidden)
        await asyncio.sleep(0.8)
        _, body = await r.call("status", show=2)
        r.check("ON SCREEN" in body, "the agent may work again once you are back")
        await r.idle()
        await r.act("type_text", {"element": ids["Notes"], "text": "after", "clear": True}, show=1)
        st = await app.expect(lambda s: s["text"] == "after")
        r.check(st["text"] == "after", "and it can carry on typing in its own window", st["text"][:60])
        _, body = await r.raw("get_events", {"since": 0, "max_events": 300})
        r.check("switched to another virtual desktop" in body and "switched back" in body,
                "the event feed told the AI that you left and came back")
        r.check(not hidden.shown_in(body), "but never mentioned your window")
    finally:
        app.close()


async def isolation_rounds(r: Runner, app: TestApp, hidden: Hidden) -> dict[str, int]:
    home, before = vd.current_desktop(), vd.desktop_ids()
    if before and before[-1] != home:
        raise Abort("start this test from your last desktop: the new one has to open right next to it")
    trap, new = None, None
    try:
        ids = await open_test_window(r, app)
        await r.act("type_text", {"element": ids["Notes"], "text": "before"}, show=1)

        chord(WIN, CTRL, KEY_D)
        await wait_until(lambda: vd.current_desktop() != home, 4)
        new = vd.current_desktop()
        if new == home or new in before:
            new = None
            raise Abort("Windows did not open a new desktop")
        await asyncio.sleep(1.0)
        trap = TestApp(hidden.title, hidden.label, anywhere=True)
        await wait_until(lambda: trap.hwnd() and trap.state(), 25, 0.1)
        hwnd = trap.hwnd()
        r.check(vd.window_desktop(hwnd) == new, "the trap window is on the new desktop")
        win32.SetForegroundWindow(hwnd)
        await asyncio.sleep(0.5)
        r.check(win32.h(win32.GetForegroundWindow()) == hwnd, "you are 'working' in the trap window")

        await while_you_are_away(r, app, ids, trap, hidden, new)
        if not await go(home):
            raise Abort("could not switch back to the agent desktop")
        await asyncio.sleep(0.8)
        await while_you_are_both_here(r, trap, hidden, home)
        await task_view_checks(r, app, ids, trap, hidden)
        await leave_while_typing(r, app, ids, trap, home)
        await leave_while_dragging(r, app, trap, home)
    finally:
        if trap:
            trap.close()
        if new is not None:
            if await go(new):  # close exactly the desktop this test opened - never one of yours
                chord(WIN, CTRL, F4)
                await wait_until(lambda: new not in vd.desktop_ids(), 5)
            await go(home)
            r.check(vd.desktop_ids() == before and vd.current_desktop() == home,
                    "the temporary desktop is gone, yours are as before, and you are back where you started")
    return ids


async def refused(r: Runner, tries: list[tuple[str, dict]], because: str = "") -> None:
    for name, args in tries:
        res, body = await r.raw(name, args)
        r.check((res.is_error or "FAILED" in body) and because in body, f"{name} {json.dumps(args)[:70]} is refused", body[:140])


async def look_for_it(r: Runner, hidden: Hidden, hwnd: int, when: str) -> None:
    """Every way the agent could look at the window on your desktop."""
    seen = []
    for name, args in (("list_windows", {}), ("find", {"text": hidden.title}), ("get_ui", {}),
                       ("get_ui", {"window": f"#{hwnd}"}), ("get_ui", {"window": hidden.title}),
                       ("get_ui", {"window": "taskbar"}), ("read_text", {}), ("get_events", {"since": 0, "max_events": 300}),
                       ("status", {})):
        _, body = await r.raw(name, args)
        if hidden.shown_in(body):
            seen.append(f"{name}: " + next((ln.strip()[:110] for ln in body.splitlines() if hidden.shown_in(ln)), "?"))
    r.check(not seen, f"{when}, no tool reveals the window on your desktop", "; ".join(seen))


def untouched(r: Runner, trap: TestApp) -> None:
    st = trap.state()
    r.check(st["text"] == "" and st["lastMouse"] == "" and st["clicks"] == 0,
            "your window received no keystroke and no click", json.dumps(st))


async def while_you_are_away(r: Runner, app: TestApp, ids: dict[str, int], trap: TestApp, hidden: Hidden, new) -> None:
    print("  everything the agent could try while you are on your desktop:")
    hwnd, mouse = trap.hwnd(), win32.cursor_pos()
    _, shot = await r.call("screenshot", show=4, image_name="screenshot-while-you-are-away")
    r.check("rebuilt from the agent's own windows" in shot, "screenshots don't capture your desktop")
    await refused(r, [
        ("click", {"x": 400, "y": 300}), ("click", {"element": ids["Count me"]}),
        ("type_text", {"text": "LEAK"}), ("type_text", {"element": ids["Notes"], "text": "LEAK"}),
        ("press_keys", {"keys": "a"}), ("press_keys", {"keys": "win"}), ("scroll", {"x": 400, "y": 300}),
        ("drag", {"x1": 300, "y1": 300, "x2": 500, "y2": 400}), ("move_mouse", {"x": 10, "y": 10}),
        ("launch", {"target": "calc", "wait": 1}), ("clipboard", {"action": "get"}),
        ("window_action", {"window": TITLE, "action": "focus"}),
        ("window_action", {"window": f"#{hwnd}", "action": "close"}),
        ("element_action", {"element": ids["Notes"], "action": "set_value", "value": "LEAK"}),
        ("batch", {"steps": [{"action": "type_text", "text": "LEAK"}]}),
    ])
    await look_for_it(r, hidden, hwnd, "while you are away")
    untouched(r, trap)
    r.check(win32.cursor_pos() == mouse, "your mouse pointer was not moved", f"{mouse} -> {win32.cursor_pos()}")
    r.check(win32.h(win32.GetForegroundWindow()) == hwnd and vd.current_desktop() == new,
            "you were not pulled away from your window or desktop")
    r.check(app.state()["text"] == "before", "and nothing happened on the agent's desktop either", app.state()["text"])


async def while_you_are_both_here(r: Runner, trap: TestApp, hidden: Hidden, home) -> None:
    print("  you are on the agent's desktop too, and your window is on the other one:")
    hwnd = trap.hwnd()
    await look_for_it(r, hidden, hwnd, "while you are both here")
    await refused(r, [("window_action", {"window": w, "action": a})
                      for w in (f"#{hwnd}", hidden.title) for a in ("focus", "minimize", "close")]
                  + [("click", {"name": hidden.title})])
    await asyncio.sleep(0.5)
    r.check(vd.current_desktop() == home and trap.hwnd() == hwnd and not win32.IsIconic(hwnd),
            "you stay where you are, and your window stays as it was")
    untouched(r, trap)


async def task_view_checks(r: Runner, app: TestApp, ids: dict[str, int], trap: TestApp, hidden: Hidden) -> None:
    print("  Task View, which shows all desktops and can switch, add and close them:")
    await r.idle()
    await refused(r, [("press_keys", {"keys": "win+tab"})])
    _, body = await r.raw("find", {"text": "TaskViewButton", "window": "taskbar"})
    m = re.search(r"\[(\d+)\].*?@(\d+),(\d+)", body)
    if m:
        button, x, y = map(int, m.groups())
        await r.raw("screenshot", {})
        await refused(r, [("click", {"element": button}), ("click", {"x": x, "y": y}), ("move_mouse", {"x": x, "y": y}),
                          ("element_action", {"element": button, "action": "toggle"}),
                          ("element_action", {"element": button, "action": "invoke"})], because="Task View button")
    else:
        print("[note] this taskbar has no Task View button, so there was nothing to click")
    await asyncio.sleep(0.6)
    r.check(not vd.task_view_open(), "the agent can't open it")

    kept = app.state()["text"]
    chord(WIN, TAB)
    try:
        if not r.check(await wait_until(vd.task_view_open, 4), "you open it"):
            return
        title = win32.window_text(win32.h(win32.GetForegroundWindow()))
        await asyncio.sleep(0.8)
        await refused(r, [
            ("type_text", {"text": "LEAK"}), ("type_text", {"element": ids["Notes"], "text": "LEAK"}),
            ("press_keys", {"keys": "delete"}), ("press_keys", {"keys": "right, enter"}),
            ("click", {"x": 640, "y": 400}), ("click", {"element": ids["Count me"]}),
            ("window_action", {"window": TITLE, "action": "focus"}),
            ("element_action", {"element": ids["Notes"], "action": "set_value", "value": "LEAK"}),
        ], because="Task View is open")
        _, shot = await r.call("screenshot", show=4, image_name="screenshot-task-view-open")
        r.check("Task View is open" in shot and "rebuilt" in shot, "screenshots don't capture it")
        _, body = await r.raw("get_ui", {})
        r.check(f'"{title}"' not in body.splitlines()[0], "the agent can't read it", body.splitlines()[0][:120])
        await look_for_it(r, hidden, trap.hwnd(), "while it is open")
        r.check(vd.task_view_open(), "it stays open until you close it")
        waiting = asyncio.create_task(r.raw("wait_for", {"condition": "desktop_active", "timeout": 10}))
        await asyncio.sleep(0.3)
    finally:
        chord(ESC)
    _, body = await waiting
    r.check("is on screen" in body, "the agent notices when you close it", body[:120])
    _, shot = await r.call("screenshot", show=2, image_name="screenshot-after-task-view")
    r.check("NOTE" not in shot, "and sees its own desktop again")
    r.check(app.state()["text"] == kept, "nothing was typed meanwhile", app.state()["text"][:60])

    for _ in range(5):
        await r.idle()
        await r.act("type_text", {"element": ids["Notes"], "text": "-", "clear": True}, show=0)
        await app.expect(lambda s: s["text"] == "-")
        job = asyncio.create_task(r.raw("type_text", {"element": ids["Notes"], "text": LONG_TEXT}))
        await wait_until(lambda: len(app.state().get("text", "")) > 40, 8)
        chord(WIN, TAB)
        res, body = await job
        await asyncio.sleep(0.8)
        if vd.task_view_open():
            chord(ESC)
        await asyncio.sleep(0.9)
        if "touched" in body:
            print("[note] you touched the mouse or keyboard, so that round says nothing about Task View; trying again")
            await r.idle(quiet=6)
            continue
        typed = app.state()["text"][1:]
        r.check(res.is_error and ("opened Task View" in body or "another window came" in body)
                and 0 < len(typed) < len(LONG_TEXT) and LONG_TEXT.startswith(typed),
                f"typing stops when you open it ({len(typed)} of {len(LONG_TEXT)})", body[:150])
        print(f"       {body.splitlines()[0][:170]}")
        break
    untouched(r, trap)


async def leave_while_typing(r: Runner, app: TestApp, ids: dict[str, int], trap: TestApp, home) -> None:
    print("  switching desktops while the agent is in the middle of typing (it types digits, you would not):")
    rounds = 0
    for _ in range(9):
        if rounds == 3:
            break
        if not await go(home):
            raise Abort("could not switch back to the agent desktop")
        await asyncio.sleep(0.8)
        await r.idle()
        await r.act("type_text", {"element": ids["Notes"], "text": "-", "clear": True}, show=0)
        await app.expect(lambda s: s["text"] == "-")
        job = asyncio.create_task(r.raw("type_text", {"element": ids["Notes"], "text": LONG_TEXT}))
        await wait_until(lambda: len(app.state().get("text", "")) > 30 * (rounds + 1), 8)
        watch = SwitchWatch(app.hwnd(), home)
        pressed = chord(WIN, CTRL, RIGHT)
        res, body = await job
        stopped = time.perf_counter()
        await asyncio.sleep(0.8)
        signals = watch.report(pressed)
        leaked, typed = trap.state()["text"], app.state()["text"][1:]
        r.check(not any(c.isdigit() for c in leaked), "not one character the agent typed reached your window",
                repr(leaked[:80]))
        if "touched" in body or "using the mouse" in body:
            print("[note] you touched the mouse or keyboard, so that round says nothing about the switch; trying again")
            await r.idle(quiet=6)
            continue
        rounds += 1
        r.check(res.is_error and ("switched to another virtual desktop" in body or "another window came" in body),
                f"round {rounds}: typing stopped because you left", body[:150])
        r.check(0 < len(typed) < len(LONG_TEXT) and LONG_TEXT.startswith(typed),
                f"round {rounds}: the agent's window kept what was typed before ({len(typed)} of {len(LONG_TEXT)})",
                repr(typed[-40:]))
        print(f"       {body.splitlines()[0][:170]}")
        print(f"       after the key press: {signals}; tool call returned +{(stopped - pressed) * 1000:.0f} ms")
    r.check(rounds == 3, "three clean rounds of leaving in mid-typing", f"only {rounds}")


async def leave_while_dragging(r: Runner, app: TestApp, trap: TestApp, home) -> None:
    await go(home)
    await asyncio.sleep(0.8)
    await r.idle()
    _, found = await r.raw("find", {"text": "Canvas", "window": TITLE})
    cx, cy = map(int, re.search(r'"Canvas".*?@(\d+),(\d+)', found).groups())
    await r.raw("screenshot", {})
    job = asyncio.create_task(r.raw("drag", {"x1": cx - 100, "y1": cy - 50, "x2": cx + 100, "y2": cy + 50, "duration": 3}))
    await wait_until(lambda: app.state().get("dragMoves", 0) > 5, 6)
    chord(WIN, CTRL, RIGHT)
    res, body = await job
    await asyncio.sleep(0.5)
    if "touched" not in body:
        r.check(res.is_error and trap.state()["lastMouse"] == "", "a drag stops too, and your window gets no click", body[:120])
        print(f"       {body.splitlines()[0][:170]}")
    r.check(not win32.GetAsyncKeyState(0x01) & 0x8000, "the mouse button is not left held down")


# --------------------------------------------------------------------------- main


async def main(interactive: bool, desktop: bool, wait_idle: float) -> int:
    win32.enable_dpi_awareness()
    os.makedirs(OUT, exist_ok=True)
    if wait_idle and not await wait_for_quiet(wait_idle):
        print("STOPPED: the PC was in use the whole time; nothing was touched.")
        return 2
    global AGENT_DESKTOP
    OTHER_SIGNS.update(signs())
    async with server() as (r, init):
        print(f"server: {init.server_info.name} {init.server_info.version}")
        _, st = await r.raw("status", {})
        m = re.search(r"Agent desktop: .*?\(([0-9a-fA-F-]{36})\)", st)
        AGENT_DESKTOP = m.group(1).lower() if m else ""
        ids = [str(d) for d in vd.desktop_ids()]
        print("agent desktop: " + (f"desktop {ids.index(AGENT_DESKTOP) + 1}" if AGENT_DESKTOP in ids else
                                   AGENT_DESKTOP or "the only one"))
        tools = await r.s.list_tools()
        print(f"tools ({len(tools.tools)}): {', '.join(t.name for t in tools.tools)}")
        try:
            if interactive or desktop:
                if interactive:
                    await interactive_test(r)
                    await pause_test(r)
                if desktop:
                    await desktop_test(r)
            else:
                await readonly_checks(r)
                # No mouse, keyboard or focus involved, so there is no need to wait until you stop using them.
                async with server("--takeover-seconds", "0", "--no-viewer", "--overlay", "off") as (quiet, _):
                    await background_checks(quiet)
                    r.failures += quiet.failures
        except Abort as e:
            r.failures += 1
            print(f"\nSTOPPED: {e}")
        if r.takeovers:
            print(f"\nYou touched the mouse or keyboard {r.takeovers} time(s) during the test; the agent yielded each time.")
        print(f"\n{'ALL PASSED' if not r.failures else str(r.failures) + ' FAILURE(S)'}")
        return 1 if r.failures else 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--interactive", action="store_true", help="type, click, drag... in a throwaway window")
    ap.add_argument("--desktop-test", action="store_true", help="open and close a temporary virtual desktop")
    ap.add_argument("--wait-idle", type=float, default=0, metavar="SECONDS",
                    help="start only after the mouse and keyboard have been untouched for this long")
    ap.add_argument("--keep-images", action="store_true", help="keep the screenshots the test took")
    ap.add_argument("--agent-desktop", default="", metavar="DESKTOP",
                    help="--desktop for the test servers (a GUID, number or name; default: the server's own choice)")
    a = ap.parse_args()
    SERVER_DESKTOP = a.agent_desktop
    try:
        code = asyncio.run(main(a.interactive, a.desktop_test, a.wait_idle))
    finally:
        if not KEEP_IMAGES:
            shutil.rmtree(OUT, ignore_errors=True)
    sys.exit(code)
