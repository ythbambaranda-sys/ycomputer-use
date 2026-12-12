"""Real mouse and keyboard input via SendInput.

Every multi-step operation calls `guard.checkpoint()` between steps, so it
stops the moment the user grabs the mouse, presses the pause hotkey or
switches to another virtual desktop.
"""

from __future__ import annotations

import ctypes
import time
from typing import Callable

from . import vdesktop as vd
from . import win32
from .guard import Blocked, Guard

# --------------------------------------------------------------------------- key names

VK: dict[str, int] = {
    "backspace": 0x08, "bksp": 0x08, "tab": 0x09, "clear": 0x0C, "enter": 0x0D, "return": 0x0D,
    "shift": 0x10, "ctrl": 0x11, "control": 0x11, "alt": 0x12, "menu": 0x12, "pause": 0x13, "break": 0x13,
    "capslock": 0x14, "caps": 0x14, "esc": 0x1B, "escape": 0x1B, "space": 0x20, "spacebar": 0x20,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "arrowleft": 0x25, "up": 0x26, "arrowup": 0x26, "right": 0x27, "arrowright": 0x27,
    "down": 0x28, "arrowdown": 0x28, "printscreen": 0x2C, "prtsc": 0x2C, "prtscr": 0x2C, "snapshot": 0x2C,
    "insert": 0x2D, "ins": 0x2D, "delete": 0x2E, "del": 0x2E,
    "win": 0x5B, "windows": 0x5B, "super": 0x5B, "meta": 0x5B, "cmd": 0x5B, "lwin": 0x5B, "rwin": 0x5C,
    "apps": 0x5D, "contextmenu": 0x5D, "application": 0x5D,
    "multiply": 0x6A, "add": 0x6B, "separator": 0x6C, "subtract": 0x6D, "decimal": 0x6E, "divide": 0x6F,
    "numlock": 0x90, "scrolllock": 0x91, "lshift": 0xA0, "rshift": 0xA1, "lctrl": 0xA2, "rctrl": 0xA3,
    "lalt": 0xA4, "ralt": 0xA5, "altgr": 0xA5,
    "browserback": 0xA6, "browserforward": 0xA7, "browserrefresh": 0xA8, "browserhome": 0xAC,
    "volumemute": 0xAD, "mute": 0xAD, "volumedown": 0xAE, "volumeup": 0xAF,
    "medianext": 0xB0, "nexttrack": 0xB0, "mediaprev": 0xB1, "prevtrack": 0xB1, "mediastop": 0xB2,
    "playpause": 0xB3, "mediaplaypause": 0xB3,
}
for _i in range(10):
    VK[f"numpad{_i}"] = 0x60 + _i
    VK[f"num{_i}"] = 0x60 + _i
for _i in range(1, 25):
    VK[f"f{_i}"] = 0x6F + _i

CHAR_ALIASES = {
    "plus": "+", "minus": "-", "dash": "-", "hyphen": "-", "equal": "=", "equals": "=", "comma": ",",
    "period": ".", "dot": ".", "slash": "/", "backslash": "\\", "semicolon": ";", "colon": ":",
    "quote": "'", "apostrophe": "'", "doublequote": '"', "backquote": "`", "backtick": "`", "grave": "`",
    "tilde": "~", "bracketleft": "[", "leftbracket": "[", "bracketright": "]", "rightbracket": "]",
    "braceleft": "{", "braceright": "}", "lessthan": "<", "greaterthan": ">", "question": "?",
    "exclamation": "!", "at": "@", "hash": "#", "dollar": "$", "percent": "%", "caret": "^",
    "ampersand": "&", "asterisk": "*", "star": "*", "underscore": "_", "pipe": "|",
}

EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0x6F, 0x90,
                0xA3, 0xA5} | set(range(0xA6, 0xB8))
MODIFIER_VKS = {0x10, 0x11, 0x12, 0x5B, 0x5C, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5}
_MOD_ORDER = {0x11: 0, 0xA2: 0, 0xA3: 0, 0x12: 1, 0xA4: 1, 0xA5: 1, 0x10: 2, 0xA0: 2, 0xA1: 2, 0x5B: 3, 0x5C: 3}

# Shortcuts that would reveal or jump to other virtual desktops (Task View, desktop switching).
_BLOCKED_COMBOS = [
    ({0x5B}, 0x09),  # Win+Tab (Task View)
    ({0x5B, 0x11}, 0x25), ({0x5B, 0x11}, 0x27),  # Win+Ctrl+Left/Right (switch desktop)
    ({0x5B, 0x11}, 0x44),  # Win+Ctrl+D (new desktop)
    ({0x5B, 0x11}, 0x73),  # Win+Ctrl+F4 (close desktop)
]


def _norm_mod(vk: int) -> int:
    return {0xA0: 0x10, 0xA1: 0x10, 0xA2: 0x11, 0xA3: 0x11, 0xA4: 0x12, 0xA5: 0x12, 0x5C: 0x5B}.get(vk, vk)


def parse_key(token: str) -> tuple[int, set[int]]:
    """One key name -> (virtual key, modifiers it implicitly needs, e.g. shift for '?')."""
    raw = token.strip()
    low = raw.lower().replace("_", "").replace(" ", "")
    if low in VK:
        return VK[low], set()
    ch = CHAR_ALIASES.get(low, raw if len(raw) == 1 else None)
    if ch is None:
        raise ValueError(f"Unknown key {token!r}. Use names like ctrl, shift, alt, win, enter, esc, tab, f5, up, "
                         "pagedown, delete, home, a, 1, or characters like - = / ,")
    if "a" <= ch.lower() <= "z":
        return ord(ch.upper()), set()  # combos are case-insensitive: "ctrl+S" == "ctrl+s"
    if "0" <= ch <= "9":
        return ord(ch), set()
    res = win32.VkKeyScanW(ch)
    if res == -1:
        raise ValueError(f"Key {token!r} can't be typed on the current keyboard layout; use type_text for it")
    vk = res & 0xFF
    shift_state = (res >> 8) & 0xFF
    mods = set()
    if shift_state & 1:
        mods.add(0x10)
    if shift_state & 2:
        mods.add(0x11)
    if shift_state & 4:
        mods.add(0x12)
    return vk, mods


def parse_combo(combo: str) -> list[int]:
    """'ctrl+shift+s' -> [VK_CONTROL, VK_SHIFT, 'S']; modifiers first, main key last."""
    combo = combo.strip()
    if not combo:
        raise ValueError("empty key combination")
    parts = combo.split("+")
    tokens: list[str] = []
    i = 0
    while i < len(parts):
        p = parts[i]
        if p == "" and i + 1 < len(parts) and parts[i + 1] == "":
            tokens.append("+")  # "ctrl++" -> ctrl, +
            i += 2
            continue
        if p != "":
            tokens.append(p)
        i += 1
    if not tokens:
        tokens = ["+"]
    parsed = [parse_key(t) for t in tokens]
    main, main_implied = parsed[-1]
    mods: list[int] = []
    for vk, _implied in parsed[:-1]:
        if vk not in MODIFIER_VKS:
            raise ValueError(f"{combo!r} has two non-modifier keys; separate keys in a sequence with commas")
        if vk not in mods:
            mods.append(vk)
    for m in main_implied:
        if _norm_mod(m) not in {_norm_mod(x) for x in mods}:
            mods.append(m)
    mods.sort(key=lambda v: _MOD_ORDER.get(v, 9))
    return mods + [main]


def parse_sequence(keys: str) -> list[list[int]]:
    """'ctrl+a, delete' or 'ctrl+a delete' -> list of combos."""
    out = []
    for chunk in keys.replace(",", " ").split():
        out.append(parse_combo(chunk))
    if not out:
        raise ValueError("no keys given")
    return out


def combo_blocked(vks: list[int]) -> bool:
    mods = {_norm_mod(v) for v in vks[:-1]}
    main = vks[-1]
    if main == 0x09 and 0x12 in mods:  # Alt+Tab
        return vd.alt_tab_lists_all()
    if 0x5B in mods and (main == 0x54 or 0x30 <= main <= 0x39):  # Win+T, Win+1...0: pick a window from the taskbar
        return vd.taskbar_lists_all()
    return any(mods == m and main == k for m, k in _BLOCKED_COMBOS)


# --------------------------------------------------------------------------- low level


LAST_INJECT_TICK = 0  # GetTickCount() of our latest SendInput, so idle polling can tell our input from the user's


def _send(inputs: list[win32.INPUT]) -> int:
    global LAST_INJECT_TICK
    if not inputs:
        return 0
    arr = (win32.INPUT * len(inputs))(*inputs)
    LAST_INJECT_TICK = win32.GetTickCount()
    n = win32.SendInput(len(inputs), arr, ctypes.sizeof(win32.INPUT))
    LAST_INJECT_TICK = win32.GetTickCount()
    return n


def _key_input(vk: int, up: bool) -> win32.INPUT:
    inp = win32.INPUT(type=win32.INPUT_KEYBOARD)
    inp.ki.wVk = vk
    inp.ki.wScan = win32.MapVirtualKeyW(vk, 0) & 0xFF
    flags = win32.KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED_VKS:
        flags |= win32.KEYEVENTF_EXTENDEDKEY
    inp.ki.dwFlags = flags
    return inp


def _unicode_input(code_unit: int, up: bool) -> win32.INPUT:
    inp = win32.INPUT(type=win32.INPUT_KEYBOARD)
    inp.ki.wVk = 0
    inp.ki.wScan = code_unit
    inp.ki.dwFlags = win32.KEYEVENTF_UNICODE | (win32.KEYEVENTF_KEYUP if up else 0)
    return inp


def _mouse_input(flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> win32.INPUT:
    inp = win32.INPUT(type=win32.INPUT_MOUSE)
    inp.mi.dx = dx
    inp.mi.dy = dy
    inp.mi.mouseData = ctypes.c_uint32(data).value
    inp.mi.dwFlags = flags
    return inp


def physical_modifiers_down() -> list[str]:
    names = {0x10: "shift", 0x11: "ctrl", 0x12: "alt", 0x5B: "win", 0x5C: "win"}
    return sorted({n for vk, n in names.items() if win32.GetAsyncKeyState(vk) & 0x8000})


# --------------------------------------------------------------------------- keyboard


class Keyboard:
    def __init__(self, guard: Guard) -> None:
        self.guard = guard

    def press_combo(self, vks: list[int]) -> None:
        if combo_blocked(vks):
            raise Blocked(
                "Shortcuts that show or switch to other virtual desktops are disabled: those belong to the user and are "
                "off limits to the agent. Use list_windows and window_action(action='focus') to change windows.",
                "blocked_shortcut",
            )
        downs = [_key_input(vk, False) for vk in vks]
        ups = [_key_input(vk, True) for vk in reversed(vks)]
        try:
            for inp in downs:
                _send([inp])
                time.sleep(0.008)
        finally:
            for inp in ups:
                _send([inp])
                time.sleep(0.004)

    def press_sequence(self, keys: str, repeat: int = 1, same_window: Callable[[], bool] | None = None) -> int:
        combos = parse_sequence(keys)
        n = 0
        for r in range(max(1, repeat)):
            for combo in combos:
                progress = f"{n} of {len(combos) * max(1, repeat)} key presses done"
                self.guard.checkpoint("input", progress)
                if same_window is not None and not same_window():
                    raise Blocked(f"Stopped because another window came to the front ({progress}). Check what is in "
                                  "front before continuing.", "interrupted")
                self.press_combo(combo)
                n += 1
                time.sleep(0.03)
        return n

    def type_text(self, text: str, same_window: Callable[[], bool], chunk: int = 8, delay: float = 0.006) -> int:
        """Type any Unicode text. Newlines become Enter, tabs become Tab.

        Keystrokes always go to the window in front, so right before every small burst this re-checks that the agent
        desktop is still on screen and that `same_window()` still holds. If the user switches desktops or windows, or
        something pops up, typing stops there instead of spilling into the wrong place.
        """
        stuck = physical_modifiers_down()
        if stuck:
            raise Blocked(f"Modifier keys are physically held down ({', '.join(stuck)}); the user seems to be typing.",
                          "user_active")
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        pending: list[win32.INPUT] = []
        waiting = 0  # characters in `pending`
        typed = 0

        def send(inputs: list[win32.INPUT], count: int) -> None:
            nonlocal typed
            progress = f"typed {typed} of {len(text)} characters"
            self.guard.checkpoint("input", progress)
            if not same_window():
                raise Blocked(f"Stopped mid-typing because another window came to the front ({progress}). Check what is "
                              "in front before continuing.", "interrupted")
            _send(inputs)
            typed += count
            time.sleep(delay)

        def flush() -> None:
            nonlocal pending, waiting
            if pending:
                batch, n = pending, waiting
                pending, waiting = [], 0
                send(batch, n)

        for ch in text:
            if ch in "\n\t":
                flush()
                vk = 0x0D if ch == "\n" else 0x09
                send([_key_input(vk, False), _key_input(vk, True)], 1)
                continue
            data = ch.encode("utf-16-le")
            for k in range(0, len(data), 2):
                unit = int.from_bytes(data[k : k + 2], "little")
                pending.append(_unicode_input(unit, False))
                pending.append(_unicode_input(unit, True))
            waiting += 1
            if waiting >= chunk:
                flush()
        flush()
        return typed


# --------------------------------------------------------------------------- mouse

_BUTTONS = {
    "left": (win32.MOUSEEVENTF_LEFTDOWN, win32.MOUSEEVENTF_LEFTUP),
    "right": (win32.MOUSEEVENTF_RIGHTDOWN, win32.MOUSEEVENTF_RIGHTUP),
    "middle": (win32.MOUSEEVENTF_MIDDLEDOWN, win32.MOUSEEVENTF_MIDDLEUP),
}


class Mouse:
    def __init__(self, guard: Guard) -> None:
        self.guard = guard

    def _button_flags(self, button: str) -> tuple[int, int]:
        button = button.lower()
        if button not in _BUTTONS:
            raise ValueError("button must be left, right or middle")
        if win32.GetSystemMetrics(win32.SM_SWAPBUTTON) and button in ("left", "right"):
            button = "right" if button == "left" else "left"  # SendInput uses physical buttons
        return _BUTTONS[button]

    def move(self, sx: int, sy: int) -> None:
        vx, vy, vw, vh = win32.virtual_screen()
        nx = int(round((sx - vx) * 65535 / max(vw - 1, 1)))
        ny = int(round((sy - vy) * 65535 / max(vh - 1, 1)))
        flags = win32.MOUSEEVENTF_MOVE | win32.MOUSEEVENTF_ABSOLUTE | win32.MOUSEEVENTF_VIRTUALDESK
        _send([_mouse_input(flags, nx, ny)])
        cx, cy = win32.cursor_pos()
        if abs(cx - sx) > 1 or abs(cy - sy) > 1:
            win32.SetCursorPos(sx, sy)

    def glide(self, sx: int, sy: int, duration: float = 0.12, steps: int = 8) -> None:
        """Move in a few steps so hover effects and drag targets see real movement."""
        x0, y0 = win32.cursor_pos()
        steps = max(1, steps)
        for i in range(1, steps + 1):
            t = i / steps
            t = t * t * (3 - 2 * t)  # ease in/out
            self.move(int(round(x0 + (sx - x0) * t)), int(round(y0 + (sy - y0) * t)))
            if duration > 0:
                time.sleep(duration / steps)

    def click(self, sx: int, sy: int, button: str = "left", count: int = 1, mod_vks: list[int] | None = None) -> None:
        down, up = self._button_flags(button)
        self.glide(sx, sy)
        time.sleep(0.03)
        self.guard.checkpoint("input", "moved to target, not clicked yet")
        mod_vks = mod_vks or []
        for vk in mod_vks:
            _send([_key_input(vk, False)])
        try:
            for i in range(max(1, count)):
                _send([_mouse_input(down)])
                time.sleep(0.015)
                _send([_mouse_input(up)])
                if i + 1 < count:
                    time.sleep(0.06)
        finally:
            for vk in reversed(mod_vks):
                _send([_key_input(vk, True)])

    def scroll(self, sx: int, sy: int, dx: int, dy: int) -> None:
        """dy > 0 scrolls down, dx > 0 scrolls right (in wheel notches)."""
        self.glide(sx, sy, duration=0.06, steps=4)
        for i in range(abs(dy)):
            self.guard.checkpoint("input", f"scrolled {i} of {abs(dy)}")
            _send([_mouse_input(win32.MOUSEEVENTF_WHEEL, data=-win32.WHEEL_DELTA if dy > 0 else win32.WHEEL_DELTA)])
            time.sleep(0.03)
        for i in range(abs(dx)):
            self.guard.checkpoint("input", f"scrolled {i} of {abs(dx)}")
            _send([_mouse_input(win32.MOUSEEVENTF_HWHEEL, data=win32.WHEEL_DELTA if dx > 0 else -win32.WHEEL_DELTA)])
            time.sleep(0.03)

    def drag(self, x1: int, y1: int, x2: int, y2: int, button: str = "left", duration: float = 0.5) -> None:
        down, up = self._button_flags(button)
        self.glide(x1, y1)
        time.sleep(0.05)
        self.guard.checkpoint("input", "at drag start")
        _send([_mouse_input(down)])
        released = False
        try:
            time.sleep(0.08)
            steps = max(10, int(duration * 60))
            for i in range(1, steps + 1):
                if i % 5 == 0:
                    self.guard.checkpoint("input", "mid-drag")
                t = i / steps
                t = t * t * (3 - 2 * t)
                self.move(int(round(x1 + (x2 - x1) * t)), int(round(y1 + (y2 - y1) * t)))
                time.sleep(max(duration, 0.1) / steps)
            time.sleep(0.08)
            _send([_mouse_input(up)])
            released = True
        finally:
            if not released:
                _send([_mouse_input(up)])

    def nudge(self) -> None:
        """A zero-distance relative move: counts as input from this process (helps SetForegroundWindow)."""
        _send([_mouse_input(win32.MOUSEEVENTF_MOVE, 0, 0)])
