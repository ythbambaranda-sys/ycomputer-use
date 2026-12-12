"""UI Automation: the live accessibility tree of windows on the agent desktop.

Trees are fetched with one cross-process call per window (BuildUpdatedCache on
the whole subtree), then rendered into compact text. Every element gets a
small integer id that stays the same across calls (it is keyed on the UIA
RuntimeId), so the model can say click(element=42).
"""

from __future__ import annotations

import ctypes
import json
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any

import comtypes
import comtypes.client

from . import vdesktop, win32
from .windows import ToolFailure

_mod_lock = threading.Lock()
_mod: Any = None


def U():
    global _mod
    if _mod is None:
        with _mod_lock:
            if _mod is None:
                comtypes.client.GetModule("UIAutomationCore.dll")
                from comtypes.gen import UIAutomationClient

                _mod = UIAutomationClient
    return _mod


ROLE_NAMES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit", 50005: "Hyperlink",
    50006: "Image", 50007: "ListItem", 50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar", 50015: "Slider", 50016: "Spinner",
    50017: "StatusBar", 50018: "Tab", 50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb", 50028: "DataGrid",
    50029: "DataItem", 50030: "Document", 50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator", 50039: "SemanticZoom", 50040: "AppBar",
}
ACTION_ROLES = {
    "Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem", "RadioButton", "Slider",
    "Spinner", "TabItem", "TreeItem", "SplitButton", "DataItem", "HeaderItem",
}
# A drawing surface: a canvas, picture, map, game or remote-desktop view that holds no controls of its own, so nothing
# else gives it an id. One of these roles, named or with a native window of its own, at least SURFACE_MIN px each way.
SURFACE_ROLES = {"Pane", "Custom", "Image", "Document"}
SURFACE_MIN = 40
STRUCTURE_ROLES = {
    "Window", "Pane", "Group", "List", "Tree", "Table", "DataGrid", "Tab", "Menu", "MenuBar", "ToolBar",
    "StatusBar", "Document", "Header", "AppBar", "Calendar",
}
# What screenshot marks leave out, because a number there is clutter:
# - bars: their clickable parts (menu items, tool buttons) have numbers of their own;
# - everything on a window's title bar and scrollbars: window_action and scroll do those jobs.
BAR_ROLES = {"MenuBar", "ToolBar", "StatusBar", "Header", "AppBar"}
UNMARKED_PARTS = {"TitleBar", "ScrollBar"}
# Returned when an app doesn't come back from a UI Automation action, which usually means it opened a modal dialog.
PENDING = ("sent, but the app has not returned yet - it is probably showing a dialog. Until that is closed, get_ui/find "
           "can't read this app: take a screenshot and click by x,y, or use press_keys (enter / esc)")

TOGGLE = {0: "unchecked", 1: "checked", 2: "mixed"}
EXPAND = {0: "collapsed", 1: "expanded", 2: "partly expanded"}


@dataclass
class Node:
    el: Any
    role: str
    name: str
    value: str | None
    rect: tuple[int, int, int, int] | None
    enabled: bool
    offscreen: bool
    focused: bool
    focusable: bool
    patterns: frozenset
    toggle: int | None
    expand: int | None
    selected: bool | None
    readonly: bool | None
    password: bool
    aid: str
    cls: str
    hwnd: int
    top: int
    rid: tuple | None
    children: list["Node"] = field(default_factory=list)
    id: int = 0

    @property
    def interactive(self) -> bool:
        if self.role in ACTION_ROLES:
            return True
        if self.patterns & {"invoke", "toggle", "expand", "select", "value"}:
            return True
        return self.focusable and self.role not in ("Pane", "Window", "Group", "Document", "Text", "Image", "Custom")

    @property
    def center(self) -> tuple[int, int] | None:
        if not self.rect:
            return None
        l, t, r, b = self.rect
        return (l + r) // 2, (t + b) // 2

    def key(self) -> tuple:
        return self.rid or ("~", self.top, self.role, self.name, self.rect)

    def short(self) -> str:
        s = self.role
        if self.name:
            s += " " + json.dumps(self.name[:60], ensure_ascii=False)
        return s


def _rect_ok(r) -> tuple[int, int, int, int] | None:
    try:
        l, t, rr, b = int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:
        return None
    if rr - l <= 0 or b - t <= 0 or l < -30000:
        return None
    return l, t, rr, b


class Registry:
    """Stable small integer ids for UI elements."""

    def __init__(self, cap: int = 8000) -> None:
        self.cap = cap
        self._by_key: dict[tuple, int] = {}
        self._items: OrderedDict[int, Node] = OrderedDict()
        self._next = 1

    def assign(self, node: Node) -> int:
        key = node.key()
        eid = self._by_key.get(key)
        if eid is None or eid not in self._items:
            eid = self._next
            self._next += 1
            self._by_key[key] = eid
        elif not node.top:
            node.top = self._items[eid].top  # keep knowing which window this element belongs to
        self._items[eid] = node
        self._items.move_to_end(eid)
        node.id = eid
        while len(self._items) > self.cap:
            _old_id, old = self._items.popitem(last=False)
            self._by_key.pop(old.key(), None)
        return eid

    def get(self, eid: int) -> Node | None:
        return self._items.get(eid)


class UIA:
    """Owned by the worker thread (COM MTA)."""

    def __init__(self) -> None:
        vdesktop.ensure_com()
        u = U()
        self.u = u
        self.auto = comtypes.client.CreateObject(u.CUIAutomation8, interface=u.IUIAutomation)
        try:
            a2 = self.auto.QueryInterface(u.IUIAutomation2)
            a2.ConnectionTimeout = 2000
            a2.TransactionTimeout = 6000
        except Exception:
            pass
        self.registry = Registry()
        self.slow: dict[int, float] = {}
        self._p = {}
        names = {
            "name": "UIA_NamePropertyId", "ctype": "UIA_ControlTypePropertyId", "rect": "UIA_BoundingRectanglePropertyId",
            "enabled": "UIA_IsEnabledPropertyId", "offscreen": "UIA_IsOffscreenPropertyId",
            "focused": "UIA_HasKeyboardFocusPropertyId", "focusable": "UIA_IsKeyboardFocusablePropertyId",
            "aid": "UIA_AutomationIdPropertyId", "cls": "UIA_ClassNamePropertyId", "rid": "UIA_RuntimeIdPropertyId",
            "hwnd": "UIA_NativeWindowHandlePropertyId", "password": "UIA_IsPasswordPropertyId",
            "invoke": "UIA_IsInvokePatternAvailablePropertyId", "value_pat": "UIA_IsValuePatternAvailablePropertyId",
            "value": "UIA_ValueValuePropertyId", "readonly": "UIA_ValueIsReadOnlyPropertyId",
            "toggle_pat": "UIA_IsTogglePatternAvailablePropertyId", "toggle": "UIA_ToggleToggleStatePropertyId",
            "expand_pat": "UIA_IsExpandCollapsePatternAvailablePropertyId",
            "expand": "UIA_ExpandCollapseExpandCollapseStatePropertyId",
            "select_pat": "UIA_IsSelectionItemPatternAvailablePropertyId",
            "selected": "UIA_SelectionItemIsSelectedPropertyId",
            "scroll_pat": "UIA_IsScrollPatternAvailablePropertyId",
            "scrollitem_pat": "UIA_IsScrollItemPatternAvailablePropertyId",
            "text_pat": "UIA_IsTextPatternAvailablePropertyId", "range_pat": "UIA_IsRangeValuePatternAvailablePropertyId",
            "range": "UIA_RangeValueValuePropertyId", "legacy_pat": "UIA_IsLegacyIAccessiblePatternAvailablePropertyId",
        }
        for key, attr in names.items():
            pid = getattr(u, attr, None)
            if pid is not None:
                self._p[key] = pid
        self.cr_tree = self._cache_request(list(self._p.values()), u.TreeScope_Subtree)
        small = [self._p[k] for k in ("name", "ctype", "rect", "enabled", "focused", "rid", "hwnd", "value", "aid",
                                      "password", "offscreen", "focusable", "invoke", "value_pat", "readonly")
                 if k in self._p]
        self.cr_small = self._cache_request(small, u.TreeScope_Element)

    def _cache_request(self, props: list[int], scope: int):
        cr = self.auto.CreateCacheRequest()
        for pid in props:
            cr.AddProperty(pid)
        cr.TreeScope = scope
        cr.TreeFilter = self.auto.ControlViewCondition
        return cr

    # ------------------------------------------------------------------ node building
    def _get(self, e, key: str):
        pid = self._p.get(key)
        if pid is None:
            return None
        try:
            v = e.GetCachedPropertyValue(pid)
        except Exception:
            return None
        if isinstance(v, (str, bool, int, float, tuple)):
            return v
        return None

    def _node(self, e, top: int) -> Node:
        try:
            ct = int(e.CachedControlType)
        except Exception:
            ct = 0
        role = ROLE_NAMES.get(ct, "Element")
        try:
            name = e.CachedName or ""
        except Exception:
            name = ""
        try:
            rect = _rect_ok(e.CachedBoundingRectangle)
        except Exception:
            rect = None
        pats = set()
        for key, label in (("invoke", "invoke"), ("value_pat", "value"), ("toggle_pat", "toggle"),
                           ("expand_pat", "expand"), ("select_pat", "select"), ("scroll_pat", "scroll"),
                           ("scrollitem_pat", "scrollitem"), ("text_pat", "text"), ("range_pat", "range"),
                           ("legacy_pat", "legacy")):
            if self._get(e, key):
                pats.add(label)
        value = self._get(e, "value") if "value" in pats else None
        if value is None and "range" in pats:
            rv = self._get(e, "range")
            value = None if rv is None else f"{rv:g}" if isinstance(rv, float) else str(rv)
        rid = self._get(e, "rid")
        hwnd = self._get(e, "hwnd") or 0
        return Node(
            el=e,
            role=role,
            name=" ".join(str(name).split()),
            value=value if isinstance(value, str) else None,
            rect=rect,
            enabled=bool(self._get(e, "enabled") if self._get(e, "enabled") is not None else True),
            offscreen=bool(self._get(e, "offscreen")),
            focused=bool(self._get(e, "focused")),
            focusable=bool(self._get(e, "focusable")),
            patterns=frozenset(pats),
            toggle=self._get(e, "toggle") if "toggle" in pats else None,
            expand=self._get(e, "expand") if "expand" in pats else None,
            selected=self._get(e, "selected") if "select" in pats else None,
            readonly=self._get(e, "readonly") if "value" in pats else None,
            password=bool(self._get(e, "password")),
            aid=str(self._get(e, "aid") or ""),
            cls=str(self._get(e, "cls") or ""),
            hwnd=int(hwnd) if isinstance(hwnd, int) else 0,
            top=top,
            rid=tuple(rid) if isinstance(rid, tuple) and rid else None,
        )

    def _build(self, e, top: int, budget: list[int]) -> Node:
        node = self._node(e, top)
        self.registry.assign(node)
        budget[0] -= 1
        if budget[0] <= 0:
            return node
        try:
            kids = e.GetCachedChildren()
        except Exception:
            kids = None
        if kids:
            try:
                n = kids.Length
            except Exception:
                n = 0
            for i in range(n):
                if budget[0] <= 0:
                    break
                try:
                    node.children.append(self._build(kids.GetElement(i), top, budget))
                except Exception:
                    continue
        return node

    # Some apps (hung, suspended, or with broken providers) take many seconds to answer. The COM call can't be
    # cancelled, so it runs on a helper MTA thread and we stop waiting at a deadline; such windows are remembered
    # and skipped by multi-window scans for a while.
    SLOW_FOR = 90.0

    def _fetch(self, hwnd: int):
        box: dict[str, Any] = {}

        def run() -> None:
            vdesktop.ensure_com()
            try:
                box["c"] = self.auto.ElementFromHandle(hwnd).BuildUpdatedCache(self.cr_tree)
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        t = threading.Thread(target=run, daemon=True, name="ycu-uia-fetch")
        t.start()
        return t, box

    def _finish(self, hwnd: int, t: threading.Thread, box: dict, timeout: float, max_nodes: int) -> Node:
        if t.is_alive() or "e" in box:
            self.slow[hwnd] = time.monotonic()
            why = f"within {timeout:.0f}s" if t.is_alive() else f"({box['e'].__class__.__name__})"
            raise ToolFailure(f"Window #{hwnd} did not answer UI Automation {why}; the app may be busy, suspended or "
                              "closed. Use screenshot / read_text (OCR) for it.")
        self.slow.pop(hwnd, None)
        return self._build(box["c"], hwnd, [max_nodes])

    def snapshot(self, hwnd: int, max_nodes: int = 5000, timeout: float = 8.0) -> Node:
        t, box = self._fetch(hwnd)
        t.join(timeout)
        return self._finish(hwnd, t, box, timeout, max_nodes)

    def try_snapshot(self, hwnd: int, timeout: float, max_nodes: int = 1500) -> Node | None:
        """A snapshot for looking at an app that is still starting: None if it doesn't answer in time. Unlike snapshot,
        that doesn't mark the window as slow, which would hide it from find and get_ui for a while."""
        t, box = self._fetch(hwnd)
        t.join(timeout)
        if t.is_alive() or "e" in box:
            return None
        return self._build(box["c"], hwnd, [max_nodes])

    def snapshot_many(self, hwnds: list[int], timeout: float = 3.0, max_nodes: int = 3000) -> list[tuple[int, Node | None, str]]:
        """Fetch several windows in parallel under one deadline; known-slow windows are skipped."""
        now = time.monotonic()
        jobs = []
        for hwnd in hwnds:
            if now - self.slow.get(hwnd, -1e9) < self.SLOW_FOR:
                jobs.append((hwnd, None, None))
            else:
                t, box = self._fetch(hwnd)
                jobs.append((hwnd, t, box))
        deadline = time.monotonic() + timeout
        out: list[tuple[int, Node | None, str]] = []
        for hwnd, t, box in jobs:
            if t is None:
                out.append((hwnd, None, "skipped (not answering UI Automation)"))
                continue
            t.join(max(0.0, deadline - time.monotonic()))
            try:
                out.append((hwnd, self._finish(hwnd, t, box, timeout, max_nodes), ""))
            except ToolFailure as e:
                out.append((hwnd, None, str(e)))
        return out

    def _timed(self, fn, timeout: float):
        """Run a quick UIA call with a deadline. Raises TimeoutError, or the call's own exception."""
        box: dict[str, Any] = {}

        def run() -> None:
            vdesktop.ensure_com()
            try:
                box["v"] = fn()
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        t = threading.Thread(target=run, daemon=True, name="ycu-uia-call")
        t.start()
        t.join(timeout)
        if t.is_alive():
            raise TimeoutError("UI Automation call timed out")
        if "e" in box:
            raise box["e"]
        return box.get("v")

    def focused(self, top: int = 0) -> Node | None:
        """The element with keyboard focus; `top` = the window it is in (the one in front)."""
        try:
            e = self._timed(lambda: self.auto.GetFocusedElementBuildCache(self.cr_small), 1.5)
        except Exception:
            return None
        if not e:
            return None
        node = self._node(e, top)
        self.registry.assign(node)
        return node

    def has_focus(self, node: Node) -> bool:
        try:
            return bool(self._timed(lambda: node.el.CurrentHasKeyboardFocus, 1.5))
        except Exception:
            return False

    def element_at(self, sx: int, sy: int, top: int = 0) -> Node | None:
        try:
            e = self._timed(lambda: self.auto.ElementFromPointBuildCache(self.u.tagPOINT(sx, sy), self.cr_small), 1.0)
        except Exception:
            return None
        if not e:
            return None
        node = self._node(e, top)
        self.registry.assign(node)
        return node

    # ------------------------------------------------------------------ element lookup
    def get(self, eid: int) -> Node:
        node = self.registry.get(int(eid))
        if node is None:
            raise ToolFailure(f"Unknown element id {eid}. Ids come from get_ui / find / screenshot(marks=true); call one "
                              "of them to refresh.")
        return node

    def live_rect(self, node: Node) -> tuple[int, int, int, int] | None:
        try:
            r = self._timed(lambda: node.el.CurrentBoundingRectangle, 3.0)
        except TimeoutError as e:
            raise ToolFailure(f"The app owning element {node.id} is not responding.") from e
        except Exception as e:
            raise ToolFailure(f"Element {node.id} ({node.short()}) no longer exists; the UI changed. Call get_ui again.") from e
        return _rect_ok(r)

    def live_offscreen(self, node: Node) -> bool:
        try:
            return bool(self._timed(lambda: node.el.CurrentIsOffscreen, 2.0))
        except Exception:
            return False

    # ------------------------------------------------------------------ patterns
    def _pattern(self, node: Node, pattern_attr: str, iface_attr: str):
        try:
            unk = node.el.GetCurrentPattern(getattr(self.u, pattern_attr))
            if not unk:
                return None
            return unk.QueryInterface(getattr(self.u, iface_attr))
        except Exception:
            return None

    def invoke(self, node: Node) -> str:
        if node.role in ("Button", "SplitButton") and node.hwnd and "BUTTON" in win32.class_name(node.hwnd).upper():
            # A classic button: have its app press it and move on. UI Automation's own Invoke would stay "busy" until a
            # dialog opened by the button is closed, and until then nothing in that app - the dialog included - can be read.
            BM_CLICK = 0xF5
            if not win32.IsWindowEnabled(node.hwnd):
                raise ToolFailure(f"Element {node.id} ({node.short()}) is disabled.")
            if not win32.PostMessageW(node.hwnd, BM_CLICK, 0, 0):
                raise ToolFailure(f"Element {node.id} ({node.short()}) no longer exists; call get_ui again.")
            return "pressed"
        for attr, iface, call, label in (
            ("UIA_InvokePatternId", "IUIAutomationInvokePattern", lambda p: p.Invoke(), "invoked"),
            ("UIA_TogglePatternId", "IUIAutomationTogglePattern", lambda p: p.Toggle(), "toggled"),
            ("UIA_SelectionItemPatternId", "IUIAutomationSelectionItemPattern", lambda p: p.Select(), "selected"),
            ("UIA_ExpandCollapsePatternId", "IUIAutomationExpandCollapsePattern", lambda p: p.Expand(), "expanded"),
            ("UIA_LegacyIAccessiblePatternId", "IUIAutomationLegacyIAccessiblePattern",
             lambda p: p.DoDefaultAction(), "default action"),
        ):
            pat = self._pattern(node, attr, iface)
            if pat is None:
                continue
            done, err = _call_with_timeout(lambda: call(pat), 2.5)
            if not done:
                return PENDING
            if err is None:
                return label
        raise ToolFailure(f"Element {node.id} ({node.short()}) has no invoke/toggle/select action; use click instead.")

    def toggle(self, node: Node) -> str:
        pat = self._pattern(node, "UIA_TogglePatternId", "IUIAutomationTogglePattern")
        if pat is None:
            raise ToolFailure(f"Element {node.id} ({node.short()}) can't be toggled; use click.")
        done, err = _call_with_timeout(pat.Toggle, 2.5)
        if err:
            raise ToolFailure(f"Toggle failed: {err}")
        if not done:
            return PENDING
        try:
            return "now " + TOGGLE.get(int(pat.CurrentToggleState), "?")
        except Exception:
            return "toggled"

    def expand(self, node: Node, expand: bool) -> str:
        pat = self._pattern(node, "UIA_ExpandCollapsePatternId", "IUIAutomationExpandCollapsePattern")
        if pat is None:
            raise ToolFailure(f"Element {node.id} ({node.short()}) can't expand/collapse; use click.")
        done, err = _call_with_timeout(pat.Expand if expand else pat.Collapse, 2.5)
        if err:
            raise ToolFailure(f"{'Expand' if expand else 'Collapse'} failed: {err}")
        if not done:
            return PENDING
        return "expanded" if expand else "collapsed"

    def select(self, node: Node) -> str:
        pat = self._pattern(node, "UIA_SelectionItemPatternId", "IUIAutomationSelectionItemPattern")
        if pat is None:
            raise ToolFailure(f"Element {node.id} ({node.short()}) can't be selected; use click.")
        done, err = _call_with_timeout(pat.Select, 2.5)
        if err:
            raise ToolFailure(f"Select failed: {err}")
        return "selected" if done else PENDING

    def set_value(self, node: Node, value: str) -> str:
        pat = self._pattern(node, "UIA_ValuePatternId", "IUIAutomationValuePattern")
        if _is_multiline_edit(node.hwnd):
            _replace_edit_text(node, value)
            return self._confirm_value(node, pat, value)
        if pat is not None:
            done, err = _call_with_timeout(lambda: pat.SetValue(value), 3.0)
            if done and err is None:
                return self._confirm_value(node, pat, value)
            if not done:
                return "value sent (app still busy)"
        rpat = self._pattern(node, "UIA_RangeValuePatternId", "IUIAutomationRangeValuePattern")
        if rpat is not None:
            try:
                rpat.SetValue(float(value))
                return "value set"
            except (ValueError, Exception) as e:
                raise ToolFailure(f"Couldn't set range value: {e}") from e
        raise ToolFailure(f"Element {node.id} ({node.short()}) doesn't accept a value directly; use type_text instead.")

    def _confirm_value(self, node: Node, pat, value: str) -> str:
        """Read the field back, so that success is only reported when the text is really in there."""
        if node.password or pat is None:
            return "value set"
        want = _plain_newlines(value)
        now = ""
        for _ in range(6):
            try:
                now = self._timed(lambda: pat.CurrentValue, 2.0) or ""
            except Exception:
                return "value set (could not be read back)"
            if _plain_newlines(now) == want:
                return "value set"
            time.sleep(0.1)
        return f"value sent, but the field now shows {json.dumps(now[:80], ensure_ascii=False)}"

    def focus(self, node: Node) -> str:
        done, err = _call_with_timeout(node.el.SetFocus, 2.0)
        if err:
            raise ToolFailure(f"Couldn't focus element {node.id}: {err}")
        return "focused"

    def scroll_into_view(self, node: Node) -> bool:
        pat = self._pattern(node, "UIA_ScrollItemPatternId", "IUIAutomationScrollItemPattern")
        if pat is None:
            return False
        done, err = _call_with_timeout(pat.ScrollIntoView, 2.0)
        return done and err is None

    def scroll(self, node: Node, direction: str, amount: int) -> str:
        pat = self._pattern(node, "UIA_ScrollPatternId", "IUIAutomationScrollPattern")
        if pat is None:
            raise ToolFailure("not scrollable")
        small_dec, no_amount, small_inc = 1, 2, 4
        h = v = no_amount
        if direction == "down":
            v = small_inc
        elif direction == "up":
            v = small_dec
        elif direction == "right":
            h = small_inc
        elif direction == "left":
            h = small_dec
        for _ in range(max(1, amount)):
            pat.Scroll(h, v)
        return f"scrolled {direction} x{amount}"

    def read_text(self, node: Node, max_chars: int = 20000) -> str:
        pat = self._pattern(node, "UIA_TextPatternId", "IUIAutomationTextPattern")
        if pat is not None:
            try:
                return pat.DocumentRange.GetText(max_chars) or ""
            except Exception:
                pass
        vpat = self._pattern(node, "UIA_ValuePatternId", "IUIAutomationValuePattern")
        if vpat is not None:
            try:
                return (vpat.CurrentValue or "")[:max_chars]
            except Exception:
                pass
        parts: list[str] = []

        def walk(n: Node) -> None:
            if n.name and n.role in ("Text", "Hyperlink", "Edit", "Document", "ListItem", "DataItem", "HeaderItem"):
                parts.append(n.name)
            if n.value and n.value != n.name:
                parts.append(n.value)
            for c in n.children:
                walk(c)

        walk(node)
        return "\n".join(parts)[:max_chars]


def _plain_newlines(s: str) -> str:
    return s.replace("\r\n", "\n").replace("\r", "\n")


def _is_multiline_edit(hwnd: int) -> bool:
    ES_MULTILINE = 0x4
    if not hwnd:
        return False
    cls = win32.class_name(hwnd).upper()
    return "EDIT" in cls and "RICH" not in cls and bool(win32.style(hwnd) & ES_MULTILINE)


def _replace_edit_text(node: Node, value: str) -> None:
    """Fill a classic multi-line text box so that its app notices.

    UI Automation's SetValue uses WM_SETTEXT here, for which Windows sends no change notification on multi-line
    boxes: the text would be visible while the app still believes (and saves) the old one. Replacing the selection
    is what typing or pasting does, and does notify the app.
    """
    ES_READONLY, EM_SETSEL, EM_REPLACESEL = 0x800, 0xB1, 0xC2
    if win32.style(node.hwnd) & ES_READONLY or not win32.IsWindowEnabled(node.hwnd):
        raise ToolFailure(f"Element {node.id} ({node.short()}) is read-only or disabled.")
    buf = ctypes.create_unicode_buffer(_plain_newlines(value).replace("\n", "\r\n"))
    result = win32.ULONG_PTR(0)
    for msg, wparam, lparam in ((EM_SETSEL, 0, -1), (EM_REPLACESEL, 1, ctypes.addressof(buf))):
        if not win32.SendMessageTimeoutW(node.hwnd, msg, wparam, lparam, win32.SMTO_ABORTIFHUNG, 3000,
                                         ctypes.byref(result)):
            raise ToolFailure(f"The app owning element {node.id} is not responding; its text was not changed.")


def _call_with_timeout(fn, timeout: float) -> tuple[bool, Exception | None]:
    """Run a UIA call on a helper MTA thread: some apps block Invoke() until a modal dialog closes."""
    box: dict[str, Exception | None] = {"err": None}

    def run() -> None:
        vdesktop.ensure_com()
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            box["err"] = e

    t = threading.Thread(target=run, daemon=True, name="ycu-uia-call")
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, None
    return True, box["err"]


# --------------------------------------------------------------------------- rendering


def _intersects(a, b) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


class Renderer:
    def __init__(self, view, clip: tuple[int, int, int, int] | None) -> None:
        self.view = view
        self.clip = clip

    def visible(self, n: Node) -> bool:
        if n.offscreen or not n.rect:
            return False
        if self.clip and not _intersects(n.rect, self.clip):
            return False
        return True

    def line(self, n: Node, indent: int, pos: bool = True) -> str:
        """One element as the model reads it; pos adds where its middle is, in full-screenshot pixels."""
        parts = ["  " * indent + f"[{n.id}] {n.role}"]
        if n.name:
            parts.append(json.dumps(n.name[:100], ensure_ascii=False))
        if n.value not in (None, "") and n.value != n.name:
            val = "••••" if n.password else n.value
            parts.append("value=" + json.dumps(val[:120], ensure_ascii=False))
        c = n.center if pos else None
        if c:
            vx, vy = self.view.to_view(*c)
            if 0 <= vx < self.view.img_w and 0 <= vy < self.view.img_h:
                parts.append(f"@{vx},{vy}")
            else:
                parts.append("(outside view)")
        flags = []
        if not n.enabled:
            flags.append("disabled")
        if n.focused:
            flags.append("focused")
        if n.toggle in TOGGLE:
            flags.append(TOGGLE[n.toggle])
        if n.expand in EXPAND:
            flags.append(EXPAND[n.expand])
        if n.selected:
            flags.append("selected")
        if n.readonly and n.role in ("Edit", "Document", "ComboBox"):
            flags.append("readonly")
        if n.offscreen:
            flags.append("offscreen")
        if flags:
            parts.append("(" + ", ".join(flags) + ")")
        return " ".join(parts)

    def tree(self, root: Node, mode: str, max_items: int) -> tuple[list[str], list[Node], int]:
        """(lines, elements out of view - scrolled away or outside the window -, how many more were over max_items)."""
        lines: list[str] = []
        gone: list[Node] = []
        surfaces = self.surfaces(root) if mode != "text" else set()

        def wanted(n: Node, parent_name: str) -> bool:
            if id(n) in surfaces:
                return True
            if mode == "all":
                return bool(n.name or n.value or n.interactive)
            if mode == "text":
                return (bool(n.name) and n.role in ("Text", "Hyperlink", "Document", "HeaderItem", "ListItem", "DataItem",
                                                    "TabItem", "MenuItem", "Button")) or (n.value not in (None, "") and n.role in ("Edit", "Document", "ComboBox"))
            if n.interactive:
                return True
            if n.role == "Text" and n.name and n.name != parent_name:
                return True
            return False

        def emit(n: Node, indent: int, parent_name: str, in_gone: bool) -> list[tuple[Node, int]]:
            out: list[tuple[Node, int]] = []
            vis = self.visible(n) or n is root
            want = n is not root and wanted(n, parent_name)
            take = vis and want
            if want and not vis and not in_gone:
                gone.append(n)  # once per list item, not again for the label inside it
            is_struct = n.role in STRUCTURE_ROLES and bool(n.name) and n is not root and vis and mode != "text"
            child_indent = indent + 1 if (take or is_struct) else indent
            kids: list[tuple[Node, int]] = []
            for c in n.children:
                kids.extend(emit(c, child_indent, n.name or parent_name, in_gone or (want and not vis)))
            if take:
                out.append((n, indent))
            elif is_struct and kids:
                out.append((n, indent))
            out.extend(kids)
            return out

        over = 0
        for n, ind in emit(root, 0, "", False):
            if len(lines) >= max_items:
                over += 1
                continue
            lines.append(self.line(n, ind))
        return lines, gone, over

    @staticmethod
    def hidden_lines(gone: list[Node], over: int, max_items: int) -> list[str]:
        """What a listing left out and how to reach it."""
        out = []
        if gone:
            roles = Counter(n.role for n in gone).most_common()
            kinds = ", ".join(f"{count} {role}" for role, count in roles[:3]) + (", ..." if len(roles) > 3 else "")
            names = [json.dumps(n.name[:40], ensure_ascii=False) for n in gone if n.name]
            if names:
                kinds += ": " + names[0] + (f" ... {names[-1]}" if len(names) > 1 else "")
            out.append(f"  ... {len(gone)} more out of view, scrolled away or outside the window ({kinds}). Get their "
                       "ids with query= or find (click(element=ID) scrolls one into view first), or scroll.")
        if over:
            out.append(f"  ... {over} more not listed (over max_items={max_items}): raise max_items or narrow it down "
                       "with query=.")
        return out

    def matches(self, root: Node, query: str, role: str, max_items: int) -> list[Node]:
        q = query.lower().strip()
        r = role.lower().strip()
        out: list[Node] = []

        def walk(n: Node) -> None:
            if len(out) >= max_items:
                return
            hay = " ".join(x for x in (n.name, n.value or "", n.aid) if x).lower()
            if (not q or q in hay) and (not r or n.role.lower() == r) and (n.name or n.value or n.interactive):
                if n.rect:
                    out.append(n)
            for c in n.children:
                walk(c)

        walk(root)
        out.sort(key=lambda n: (n.offscreen, 0 if n.name.lower() == q else 1, 0 if n.interactive else 1))
        return out[:max_items]

    def actionable(self, root: Node) -> list[Node]:
        out: list[Node] = []

        def walk(n: Node) -> None:
            if n is not root and n.interactive and self.visible(n) and n.enabled:
                out.append(n)
            for c in n.children:
                walk(c)

        walk(root)
        return out

    def markable(self, root: Node) -> list[Node]:
        """What screenshot marks number: the controls, and the drawing surfaces, so those can be clicked and dragged on
        by id too. Not the bars they sit in, nor the parts of title bars and scrollbars (see BAR_ROLES)."""
        surfaces = self.surfaces(root)
        out: list[Node] = []

        def walk(n: Node) -> None:
            if n is not root and n.role in UNMARKED_PARTS:
                return
            if n is not root and (id(n) in surfaces or (n.interactive and n.role not in BAR_ROLES
                                                        and self.visible(n) and n.enabled)):
                out.append(n)
            for c in n.children:
                walk(c)

        walk(root)
        return out

    def labels(self, root: Node, limit: int = 400) -> list[Node]:
        """What screenshot marks keep their number badges off: the visible text labels under root (named Text elements
        nobody can click), and title bars, which show the window's title without a Text element for it."""
        out: list[Node] = []

        def walk(n: Node) -> None:
            if n is not root and self.visible(n) and (
                    n.role == "TitleBar"
                    or (n.role == "Text" and n.name and not n.interactive and len(out) < limit)):
                out.append(n)
            for c in n.children:
                walk(c)

        walk(root)
        return out

    def surfaces(self, root: Node) -> set[int]:
        """id() of each drawing surface under root (see SURFACE_ROLES). When they nest, only the innermost."""
        found: set[int] = set()

        def scan(n: Node) -> tuple[bool, bool]:  # (a control here or inside, a surface inside)
            control = surface = False
            for c in n.children:
                cc, cs = scan(c)
                control, surface = control or cc, surface or cs
            if n is not root and not control and not surface and self._surface(n):
                found.add(id(n))
                surface = True
            return control or n.interactive, surface

        scan(root)
        return found

    def _surface(self, n: Node) -> bool:
        if n.role not in SURFACE_ROLES or n.interactive or not n.enabled or not self.visible(n):
            return False
        if not n.name and not (n.hwnd and n.hwnd != n.top):
            return False
        left, top, right, bottom = n.rect
        return right - left >= SURFACE_MIN and bottom - top >= SURFACE_MIN
