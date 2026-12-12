"""The MCP tool surface, defined once as data.

Both transports use this module: the dependency-free stdio front end (fast
startup) and the SDK-based Streamable HTTP server. Schemas are deliberately
flat (no anyOf/$ref/additionalProperties) so Claude, Gemini and OpenAI models
all accept them. This module must stay import-light: no MCP SDK, no pydantic.
"""

from __future__ import annotations

import base64
import logging
import threading
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("ycomputer_use")

REQUIRED = object()

INSTRUCTIONS = """\
Ycomputer use: live computer use on Windows. You control ONE virtual desktop (the "agent desktop"). Other virtual desktops belong to
the user: you can't see or touch them. If the user switches to another desktop, moves the mouse or types, your input
pauses automatically - then call wait_for(condition='desktop_active' or 'user_idle') instead of retrying.
Work from structure, not pixels: get_ui / find return element ids with live state; act with click(element=ID),
type_text(element=ID, ...) or element_action. Every action reports what changed (new windows, dialogs, focus, titles),
so take screenshots only when you need to see visuals. Use wait_for to wait for loading instead of polling.
Text an app draws itself (games, canvases) is not in get_ui: click(name='...') finds it on the screen, read_text reads it.
When the user wants you to look on live - rate this video edit, watch me play, see what I do wrong - use watch: call it again
and again, with one sentence of reaction in between, until they are done. Don't take screenshots or ask for the file instead.
Coordinates are pixels of the latest full screenshot; to click a spot in a window's own picture, give click that window= too.
Never type into the AI client's own window.
"""

# What an AI app that lists MCP resources shows when the user types @ (Claude Code in a terminal, Gemini CLI).
RESOURCE = {
    "uri": "ycomputer://desktop",
    "name": "Ycomputer use",
    "title": "Ycomputer use",
    "description": "Let the AI use this PC live: adds how its desktop looks right now, with the windows on it",
    "mimeType": "text/plain",
}
RESOURCE_INTRO = """\
Ycomputer use: the tools of the ycomputer-use server let you use this PC live. If a message mentions this, do what it asks
with those tools. The desktop you work on, at this moment:
"""


@dataclass
class P:
    name: str
    type: str  # integer | number | boolean | string | array
    description: str
    default: Any = REQUIRED
    enum: list[str] | None = None
    items: dict | None = None

    def schema(self) -> dict:
        s: dict[str, Any] = {"type": self.type, "description": self.description}
        if self.type == "array":
            s["items"] = self.items or {"type": "object"}
        if self.enum:
            s["enum"] = list(self.enum)
        if self.default is not REQUIRED:
            s["default"] = self.default
        return s


@dataclass
class ToolSpec:
    name: str
    description: str
    params: list[P] = field(default_factory=list)
    method: str = ""
    read_only: bool = False
    title: str = ""

    def input_schema(self) -> dict:
        schema: dict[str, Any] = {"type": "object", "properties": {p.name: p.schema() for p in self.params}}
        required = [p.name for p in self.params if p.default is REQUIRED]
        if required:
            schema["required"] = required
        return schema

    def annotations(self) -> dict:
        return {"title": self.title or self.name.replace("_", " ").title(), "readOnlyHint": self.read_only,
                "destructiveHint": not self.read_only, "openWorldHint": False}

    def to_mcp(self) -> dict:
        return {"name": self.name, "title": self.annotations()["title"], "description": self.description,
                "inputSchema": self.input_schema(), "annotations": self.annotations()}


def _x(desc="X in screenshot pixels (-1 = not used)"):
    return P("x", "integer", desc, -1)


def _y(desc="Y in screenshot pixels (-1 = not used)"):
    return P("y", "integer", desc, -1)


def _elem(default: Any = 0):
    return P("element", "integer", "Element id from get_ui / find / screenshot(marks=true) (0 = not used)", default)


def _shot():
    return P("screenshot", "boolean", "Also return a screenshot after the action", False)


# Every field a batch step may carry, declared explicitly: some models only emit properties the schema names.
_STEP_FIELDS = {
    "tool": ("string", "Tool to run: click, type_text, press_keys, scroll, drag, move_mouse, element_action, "
                       "window_action, launch, wait_for, wait, clipboard, screenshot, read_text"),
    "action": ("string", "Only for element_action (invoke, toggle, select, expand, collapse, focus, set_value, "
                         "scroll_into_view, scroll_up, scroll_down, read, get_ui), window_action (focus, minimize, "
                         "maximize, restore, close, move, resize) and clipboard (get, set)"),
    "x": ("integer", "X in screenshot pixels"), "y": ("integer", "Y in screenshot pixels"),
    "element": ("integer", "Element id (drag: the one to drag)"),
    "name": ("string", "click: visible control name, or text the screen shows"),
    "button": ("string", "left, right or middle"), "clicks": ("integer", "1, 2 or 3"),
    "modifiers": ("string", "Keys held while clicking, e.g. ctrl"), "text": ("string", "Text to type / clipboard text"),
    "clear": ("boolean", "type_text: clear the field first"), "enter": ("boolean", "type_text: press Enter after"),
    "keys": ("string", "press_keys: e.g. ctrl+s"), "repeat": ("integer", "press_keys: repeat count"),
    "direction": ("string", "scroll: up, down, left, right"), "amount": ("integer", "scroll: wheel notches"),
    "x1": ("integer", "drag start X"), "y1": ("integer", "drag start Y"), "x2": ("integer", "drag end X"),
    "y2": ("integer", "drag end Y"), "duration": ("number", "drag: seconds"),
    "to_element": ("integer", "drag: element id to drop on"),
    "value": ("string", "element_action value"),
    "window": ("string", "window_action / screenshot / read_text: window title, process or #handle; click: x,y are "
                         "pixels of that window's own picture"),
    "marks": ("boolean", "screenshot: number the elements"),
    "width": ("integer", "window_action resize width / read_text region width"),
    "height": ("integer", "window_action resize height / read_text region height"),
    "target": ("string", "launch: app, file or URL"), "arguments": ("string", "launch: command-line arguments"),
    "wait": ("number", "launch: seconds to wait for the window"),
    "condition": ("string", "wait_for: condition"), "query": ("string", "wait_for: what to look for"),
    "timeout": ("number", "wait_for: max seconds"), "seconds": ("number", "wait: seconds to pause"),
}
STEP_ITEMS = {
    "type": "object",
    "properties": {k: {"type": t, "description": d} for k, (t, d) in _STEP_FIELDS.items()},
    "required": ["tool"],
}


TOOLS: list[ToolSpec] = [
    # ------------------------------------------------------------------ perception
    ToolSpec("status", "Agent state: the virtual desktop it is bound to and whether it is on screen, pause state, "
             "monitors, live-viewer URL and safety settings. Call this first if actions are being blocked.",
             [], "status", read_only=True),
    ToolSpec("list_windows", "List the windows on the agent desktop, front to back, with #handle, process, position "
             "(screenshot pixels) and state.", [], "list_windows", read_only=True),
    ToolSpec("screenshot", "See the agent desktop right now (image of the current monitor + what is in front). "
             "Coordinates for click / scroll / drag / move_mouse are pixels in this image. marks=true numbers every "
             "clickable element and drawing surface (canvas, picture, game view) so you can act by id (most "
             "reliable). window= gives a closer look at one window instead, even where other windows cover it or "
             "while the user is on another desktop (act on it by element id, click(name=...), or click(window=, x, y) "
             "in that picture's pixels). For reading and acting, get_ui is cheaper and more precise.",
             [P("monitor", "integer", "Monitor number to view (0 = keep current; 1 = first)", 0),
              P("marks", "boolean", "Draw numbered boxes on clickable elements and drawing surfaces, and list them",
                False),
              P("grid", "boolean", "Overlay a labelled 100px coordinate grid", False),
              P("window", "string", "Just this window (title, process or #handle), at up to its real size; '' = the "
                "whole monitor", "")],
             "screenshot", read_only=True),
    ToolSpec("zoom", "Close-up of part of the screen at full resolution, to read small text or icons. Coordinates for "
             "actions still refer to the normal screenshot.",
             [P("x", "integer", "Left of region (screenshot pixels)"), P("y", "integer", "Top of region (screenshot pixels)"),
              P("width", "integer", "Region width (screenshot pixels)"),
              P("height", "integer", "Region height (screenshot pixels)")],
             "zoom", read_only=True),
    ToolSpec("get_ui", "Live structure of a window from the Windows accessibility tree: buttons, fields, menus, list "
             "items, links, text, drawing surfaces (canvas, picture, game view)... each with an id, its current "
             "value/state (checked, expanded, focused, disabled) and position. Default: the window in front plus any "
             "open menu. Act with click(element=id), type_text(element=id, ...), drag(element=id, ...), "
             "element_action(id, ...). Ids stay the same across calls. Text an app draws itself (canvas, game, video) "
             "is not in this tree: use read_text for it.",
             [P("window", "string", "Window title text, process name, #handle or 'taskbar' ('' = window in front)", ""),
              P("mode", "string", "interactive = controls + labels; all = every named element; text = readable text",
                "interactive", ["interactive", "all", "text"]),
              P("query", "string", "Only elements whose name/value contains this text", ""),
              P("max_items", "integer", "Maximum elements to list", 200)],
             "get_ui", read_only=True),
    ToolSpec("find", "Find elements by visible text and/or role across the agent desktop's windows. Returns ids and "
             "positions. If no element matches, it looks for the text drawn on the screen (OCR) in the window in "
             "front, or in the window given, and says where it is.",
             [P("text", "string", "Text the element shows or is named (case-insensitive, partial)", ""),
              P("role", "string", "Optional role: Button, Edit, MenuItem, ListItem, Hyperlink, CheckBox, TabItem, "
                "TreeItem, ComboBox, Text...", ""),
              P("window", "string", "Limit to one window (title, process, #handle); '' = all agent windows + taskbar", ""),
              P("max_results", "integer", "Maximum matches", 20)],
             "find", read_only=True),
    ToolSpec("read_text", "Read on-screen text with the built-in Windows OCR (for images, canvases, games, remote "
             "desktops, or when the client can't show images). Returns text lines with positions in screenshot pixels.",
             [_x(), _y(), P("width", "integer", "Region width in screenshot pixels (-1 = whole screen)", -1),
              P("height", "integer", "Region height in screenshot pixels (-1 = whole screen)", -1),
              P("window", "string", "Read just this window (title, process or #handle), even where other windows "
                "cover it", "")],
             "read_text", read_only=True),
    ToolSpec("get_events", "Live feed of what happened on the agent desktop: windows opened/closed, focus and title "
             "changes, menus, dialogs, desktop switches. Use since=<latest id> to get only new events.",
             [P("since", "integer", "Last event id you have seen (0 = recent history)", 0),
              P("wait", "number", "Seconds to wait for new events if there are none yet", 0.0),
              P("max_events", "integer", "Maximum events to return", 50)],
             "get_events", read_only=True),
    ToolSpec("wait_for", "Wait until something happens, then return immediately: screen_stable (loading/animation "
             "finished), screen_change, window_open / window_closed (query = title text), element / element_gone "
             "(query = element text), text (query visible on screen via OCR), title (window in front contains query), "
             "event (any window event), seconds (plain wait), user_idle, desktop_active (user came back to the agent "
             "desktop, or closed Task View), resumed.",
             [P("condition", "string", "What to wait for", "screen_stable",
                ["screen_stable", "screen_change", "window_open", "window_closed", "element", "element_gone", "text",
                 "title", "event", "seconds", "user_idle", "desktop_active", "resumed"]),
              P("query", "string", "Window title / element text / screen text to look for", ""),
              P("timeout", "number", "Maximum seconds to wait", 10.0)],
             "wait_for", read_only=True),
    ToolSpec("watch", "Watch the screen live, like somebody in a screen share. Use it when the user plays a video, games or shows you "
             "something and wants you to follow, comment or rate it. The first call starts it. Then call it again and again with only "
             "a sentence or two of reaction in between: the PC looks 30 times a second, and every call returns everything since the "
             "call before, so you miss nothing while you write. It finds what is playing by itself. You get one storyboard of the "
             "moments that matter, each with its time in the video; the exact times of cuts, fades and flashes; how lively each shot "
             "is; how loud the sound is, its beat, and which cuts are on it. If nothing plays, you see what changed on the screen. "
             "Keep going until the user is done or the video is over, then call it with stop=true for the numbers of the whole video "
             "and give your verdict. You get measurements of the sound, not the sound: you can't judge the choice of music or "
             "understand speech, so don't pretend to.",
             [P("seconds", "number", "How much new footage to wait for (1-20). Less = you react faster, more = fewer calls", 4.0),
              P("say", "string", "Your reaction to what you just saw, in one short sentence. The user reads it on their screen while the "
                "video goes on (they look at the video, not at the chat)", ""),
              P("window", "string", "Watch only this window (title, process or #handle); 'auto' = whatever plays. Stays set", ""),
              P("x", "integer", "Watch only a part of the screen: its left edge (screenshot pixels)", -1),
              P("y", "integer", "Its top edge", -1),
              P("width", "integer", "Its width (-1 = no fixed part)", -1),
              P("height", "integer", "Its height (-1 = no fixed part)", -1),
              P("monitor", "integer", "Monitor to watch (0 = keep current)", 0),
              P("frames", "integer", "Most pictures on one storyboard (1-16). Fewer are larger", 12),
              P("replay_from", "number", "Look again, picture by picture, at a moment you have just seen: from this second of the "
                "video (-1 = no replay). About the last minute is kept", -1.0),
              P("replay_to", "number", "... to this second", -1.0),
              P("stop", "boolean", "Stop watching; returns the rest and the numbers of the whole video", False)],
             "watch", read_only=True),
    # ------------------------------------------------------------------ actions
    ToolSpec("click", "Click with the real mouse: by element id (best), by name, or at x,y (screenshot pixels). "
             "Reports what was clicked and what changed (new windows/dialogs/menus, focus, titles).",
             [_x(), _y(), _elem(),
              P("name", "string", "Visible name of a control in the window in front, e.g. 'Save'. If no control has "
                "it, the text as the screen shows it (OCR), for apps that draw their own buttons", ""),
              P("window", "string", "Click in this window (title, process or #handle), brought to the front if "
                "covered: x,y are then pixels of its own picture from screenshot(window=...), and name is looked for "
                "only there", ""),
              P("button", "string", "Mouse button", "left", ["left", "right", "middle"]),
              P("clicks", "integer", "1 = click, 2 = double-click, 3 = triple-click", 1),
              P("modifiers", "string", "Keys held during the click, e.g. 'ctrl' or 'shift+ctrl'", ""),
              _shot()],
             "click"),
    ToolSpec("type_text", "Type text with the real keyboard into the focused control (or into element=id after "
             "focusing it).",
             [P("text", "string", "Text to type (any Unicode; newline = Enter, tab = Tab)"),
              P("element", "integer", "Focus this element id first (0 = type into the focused control)", 0),
              P("clear", "boolean", "Select all and delete existing text first", False),
              P("enter", "boolean", "Press Enter after typing", False),
              _shot()],
             "type_text"),
    ToolSpec("press_keys", "Press keys / keyboard shortcuts in the window in front.",
             [P("keys", "string", "e.g. 'enter', 'ctrl+s', 'alt+f4', 'win+r', 'ctrl+shift+esc', or a sequence "
                "'ctrl+a, delete'"),
              P("repeat", "integer", "Repeat the whole sequence this many times", 1),
              _shot()],
             "press_keys"),
    ToolSpec("scroll", "Scroll with the mouse wheel at x,y, over an element, or over the middle of the window in front.",
             [P("direction", "string", "Scroll direction", "down", ["up", "down", "left", "right"]),
              P("amount", "integer", "Mouse-wheel notches (about 3 lines each)", 3),
              _x(), _y(), _elem(), _shot()],
             "scroll"),
    ToolSpec("drag", "Press, move and release the mouse: drag files, sliders, selections, window edges. Give each "
             "end as an element id (element, to_element) or as x,y; e.g. drag(element=12, to_element=30) drops a file "
             "on a folder.",
             [P("x1", "integer", "Start X (screenshot pixels; -1 = use element)", -1),
              P("y1", "integer", "Start Y (screenshot pixels; -1 = use element)", -1),
              P("x2", "integer", "End X (screenshot pixels; -1 = use to_element)", -1),
              P("y2", "integer", "End Y (screenshot pixels; -1 = use to_element)", -1),
              P("element", "integer", "Element id to drag from (0 = use x1,y1)", 0),
              P("to_element", "integer", "Element id to drop on (0 = use x2,y2)", 0),
              P("button", "string", "Mouse button to hold", "left", ["left", "right", "middle"]),
              P("duration", "number", "Seconds the drag takes", 0.5),
              _shot()],
             "drag"),
    ToolSpec("move_mouse", "Hover the mouse over x,y or an element (shows tooltips, hover menus).",
             [_x(), _y(), _elem()], "move_mouse"),
    ToolSpec("element_action", "Operate an element through UI Automation without moving the mouse: invoke (press a "
             "button/link/menu item), toggle, select, expand/collapse, focus, set_value (fill a field instantly), "
             "scroll_into_view, scroll_up/down, read (full text of a document or field), get_ui (that element's "
             "subtree).",
             [P("element", "integer", "Element id from get_ui / find / screenshot marks"),
              P("action", "string", "What to do", REQUIRED,
                ["invoke", "toggle", "select", "expand", "collapse", "focus", "set_value", "scroll_into_view",
                 "scroll_up", "scroll_down", "read", "get_ui"]),
              P("value", "string", "Text for set_value, or steps for scroll_up/scroll_down", ""),
              _shot()],
             "element_action"),
    ToolSpec("window_action", "Bring a window to the front, minimize/maximize/restore/close it, or move/resize it.",
             [P("window", "string", "Window title text, process name or #handle (from list_windows)"),
              P("action", "string", "What to do", REQUIRED,
                ["focus", "minimize", "maximize", "restore", "close", "move", "resize"]),
              _x(), _y(),
              P("width", "integer", "New width in screenshot pixels (resize)", -1),
              P("height", "integer", "New height in screenshot pixels (resize)", -1)],
             "window_action"),
    ToolSpec("launch", "Open an app, file, folder or URL on the agent desktop and bring its window to the front. "
             "Returns once the window has loaded its controls (or says it is still loading).",
             [P("target", "string", "App name ('notepad', 'calc', 'Microsoft Edge'), Start-menu app name, file/folder "
                "path, or URL"),
              P("arguments", "string", "Command-line arguments for an executable", ""),
              P("wait", "number", "Seconds to wait for its window", 10.0)],
             "launch"),
    ToolSpec("clipboard", "Read or set the clipboard text (only while the agent desktop is on screen). Paste with "
             "press_keys('ctrl+v').",
             [P("action", "string", "get = read the clipboard text, set = replace it", "get", ["get", "set"]),
              P("text", "string", "Text to put on the clipboard (action=set)", "")],
             "clipboard_op"),
    ToolSpec("batch", "Run several actions in one call (fast, no round trips). Each step names its tool in \"tool\" "
             "and adds that tool's arguments; element_action, window_action and clipboard take their own \"action\". "
             'Example steps: [{"tool":"click","element":12},{"tool":"type_text","text":"hello"},'
             '{"tool":"element_action","action":"toggle","element":4},{"tool":"press_keys","keys":"enter"},'
             '{"tool":"wait","seconds":1},{"tool":"wait_for","condition":"window_open","query":"Save"}]. Tools: '
             "click, type_text, press_keys, scroll, drag, move_mouse, element_action, window_action, launch, "
             "wait_for, wait, clipboard, screenshot, read_text. To check the result, end with "
             '{"tool":"read_text","window":"<title>"} (just the words in that window, cheapest) or '
             '{"tool":"screenshot","window":"<title>"} (a picture of just that window; up to 3 screenshot steps). '
             "Every step is checked before the first one runs. Stops early if a step fails or the user takes over.",
             [P("steps", "array", "Steps: objects with 'tool' plus that tool's arguments ('action' only for "
                "element_action, window_action and clipboard)", items=STEP_ITEMS),
              P("stop_on_error", "boolean", "Stop at the first failed step", True),
              P("screenshot", "boolean", "Return a screenshot of the whole monitor after the last step (for one "
                "window, end with a screenshot step instead)", False)],
             "batch"),
]

BY_NAME = {t.name: t for t in TOOLS}


class ArgError(ValueError):
    pass


def coerce_args(spec: ToolSpec, args: dict | None) -> dict:
    """Validate and convert arguments against the flat schema (forgiving about numbers sent as strings)."""
    args = dict(args or {})
    known = {p.name for p in spec.params}
    unknown = [k for k in args if k not in known]
    if unknown:
        raise ArgError(f"unknown argument(s) {', '.join(unknown)} for {spec.name}; valid: {', '.join(sorted(known)) or 'none'}")
    out: dict[str, Any] = {}
    for p in spec.params:
        if p.name not in args or args[p.name] is None:
            if p.default is REQUIRED:
                raise ArgError(f"{spec.name} needs '{p.name}' ({p.description})")
            out[p.name] = p.default
            continue
        v = args[p.name]
        try:
            if p.type == "integer":
                if isinstance(v, bool):
                    raise ValueError
                if isinstance(v, float):
                    if not v.is_integer():
                        v = round(v)
                v = int(v) if not isinstance(v, str) else int(float(v.strip()))
            elif p.type == "number":
                if isinstance(v, bool):
                    raise ValueError
                v = float(v)
            elif p.type == "boolean":
                if isinstance(v, str):
                    low = v.strip().lower()
                    if low not in ("true", "false", "1", "0", "yes", "no"):
                        raise ValueError
                    v = low in ("true", "1", "yes")
                elif isinstance(v, (int, float)):
                    v = bool(v)
                elif not isinstance(v, bool):
                    raise ValueError
            elif p.type == "string":
                if isinstance(v, (dict, list)):
                    raise ValueError
                v = str(v)
            elif p.type == "array":
                if not isinstance(v, list):
                    raise ValueError
        except (TypeError, ValueError):
            raise ArgError(f"'{p.name}' must be {p.type} ({p.description}); got {v!r}") from None
        if p.enum and v not in p.enum:
            raise ArgError(f"'{p.name}' must be one of {', '.join(p.enum)}; got {v!r}")
        out[p.name] = v
    return out


# --------------------------------------------------------------------------- dispatch


class Dispatcher:
    """Runs tool calls against the engine once it is ready (it starts in the background)."""

    def __init__(self) -> None:
        self.engine = None
        self.ready = threading.Event()
        self.error: str | None = None

    def set_engine(self, engine) -> None:
        self.engine = engine
        self.ready.set()

    def fail(self, message: str) -> None:
        self.error = message
        self.ready.set()

    def call(self, name: str, arguments: dict | None) -> dict:
        """Synchronous call; returns an MCP CallToolResult as a plain dict (camelCase keys)."""
        spec = BY_NAME.get(name)
        if spec is None:
            return _error(f"Unknown tool {name!r}. Available: {', '.join(BY_NAME)}")
        try:
            args = coerce_args(spec, arguments)
        except ArgError as e:
            return _error(f"Error: {e}")
        if not self.ready.wait(60):
            return _error("The desktop engine is still starting; try again in a few seconds.")
        if self.error or self.engine is None:
            return _error(f"The desktop engine failed to start: {self.error}")
        eng = self.engine
        from .guard import Blocked
        from .windows import ToolFailure

        item = eng.activity.start(name, args)
        try:
            res = eng.run_sync(getattr(eng, spec.method), **args)
        except Blocked as b:
            eng.activity.finish(item, "blocked", str(b))
            return _error("BLOCKED: " + str(b))
        except (ToolFailure, ValueError) as e:
            eng.activity.finish(item, "error", str(e))
            return _error(f"Error: {e}")
        except Exception as e:  # noqa: BLE001
            log.exception("tool %s crashed", name)
            eng.activity.finish(item, "error", f"{type(e).__name__}: {e}")
            return _error(f"Internal error ({type(e).__name__}): {e}")
        eng.activity.finish(item, "ok", res.summary, res.point)
        content: list[dict] = [{"type": "text", "text": res.text}]
        for data, mime in res.images:
            content.append({"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": mime})
        return {"content": content, "isError": bool(res.is_error)}

    def read_resource(self, uri: str) -> str | None:
        """The text an app adds to the message when the user picks our entry behind @, or None for any other address."""
        if uri != RESOURCE["uri"]:
            return None
        return RESOURCE_INTRO + self.call("list_windows", {})["content"][0]["text"]

    def interrupt(self) -> None:
        """Client cancelled a request: stop the in-flight action at its next checkpoint."""
        if self.engine is not None:
            self.engine.cancelled.set()
            self.engine.guard.interrupt.set()
            self.engine.activity.dropped = True  # most likely the user pressed stop: the glow goes off


def _error(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": True}
