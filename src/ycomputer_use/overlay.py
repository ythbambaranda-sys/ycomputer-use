"""On-screen indicator: a click-through glow along the screen's edges + label shown while the AI is acting or watching,
and its live captions. It stays on while the AI thinks about its next step.

The window is excluded from screen capture (WDA_EXCLUDEFROMCAPTURE), so it
never shows up in the screenshots sent to the model, and it is hidden whenever
the agent desktop is not on screen. Every pixel of it has its own transparency (a layered window that is handed whole
pictures with UpdateLayeredWindow), so the glow can fade out softly towards the middle of the screen.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import threading
import time

import numpy as np

from . import win32
from .capture import monitors
from .windows import OWN_HWNDS

COLORS = {"acting": 0x00208CFF, "paused": 0x0007C1FF, "idle": 0x00E09050, "watching": 0x004840E0}  # 0x00bbggrr
# How far the glow reaches in from the edges (a share of the monitor's shorter side) and how strong it is right at the
# edge (0-1). While watching it stays faint and narrow: the user may be looking at a video in full screen.
GLOW = {"acting": (1 / 12, 0.85), "paused": (1 / 12, 0.85), "watching": (1 / 24, 0.5), "idle": (1 / 24, 0.4)}
CAPTION = 0x00281E18
WM_DISPLAYCHANGE = 0x007E
DT_CENTER, DT_VCENTER, DT_WORDBREAK, DT_SINGLELINE, DT_CALCRECT, DT_NOPREFIX = 0x1, 0x4, 0x10, 0x20, 0x400, 0x800


def glow(block: np.ndarray, color: int, reach: int, peak: float) -> None:
    """Light up the inside of the edges of block - one monitor's premultiplied BGRA pixels, all clear - fading inward.

    Right at an edge the light is `peak` strong and falls off quickly, then trails away in a long soft tail: `reach`
    pixels in, it has smoothly faded to nothing, so there is no line anywhere. Where two edges meet, their light adds
    up and the corners bloom a little.
    """
    h, w = block.shape[:2]
    reach = max(1, min(reach, w // 2, h // 2))
    ramp = (1 - np.arange(reach, dtype=np.float32) / reach) ** 3  # 1 at the edge, 0 (with a flat end) at `reach`
    across = np.zeros(w, np.float32)
    across[:reach], across[w - reach:] = ramp, ramp[::-1]
    tint = np.array([(color >> 16) & 0xFF, (color >> 8) & 0xFF, color & 0xFF, 255], np.float32) * peak

    def pixels(strength: np.ndarray) -> np.ndarray:
        return np.rint(strength[..., None] * tint).astype(np.uint8)

    band = pixels(1 - (1 - ramp[:, None]) * (1 - across[None, :]))  # top rows: the top edge's light and the sides'
    block[:reach] = band
    block[h - reach:] = band[::-1]
    block[reach:h - reach, :reach] = pixels(ramp)
    block[reach:h - reach, w - reach:] = pixels(ramp[::-1])


class Canvas:
    """A picture in memory that GDI can write text on and numpy can paint: premultiplied BGRA, top row first."""

    def __init__(self, w: int, h: int) -> None:
        self.w, self.h = w, h
        self.screen = win32.GetDC(None)
        self.dc = win32.CreateCompatibleDC(self.screen)
        self.bitmap = self._old = None
        info = win32.BITMAPINFO()
        head = info.bmiHeader
        head.biSize = ctypes.sizeof(win32.BITMAPINFOHEADER)
        head.biWidth, head.biHeight, head.biPlanes, head.biBitCount = w, -h, 1, 32  # height < 0: top row first
        head.biCompression = win32.BI_RGB
        bits = ctypes.c_void_p()
        self.bitmap = win32.CreateDIBSection(self.dc, ctypes.byref(info), win32.DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not self.bitmap or not bits.value:
            self.close()
            raise OSError(f"could not make a {w}x{h} picture for the on-screen sign")
        self._old = win32.SelectObject(self.dc, self.bitmap)
        self.px = np.ctypeslib.as_array((ctypes.c_uint8 * (w * h * 4)).from_address(bits.value)).reshape(h, w, 4)

    def solid(self, rect) -> None:
        """Make what GDI drew in rect solid: GDI leaves the alpha channel at 0, which would make it see-through."""
        win32.GdiFlush()
        l, t, r, b = max(0, rect.left), max(0, rect.top), min(self.w, rect.right), min(self.h, rect.bottom)
        if r > l and b > t:
            self.px[t:b, l:r, 3] = 255

    def close(self) -> None:
        self.px = None
        if self._old:
            win32.SelectObject(self.dc, self._old)
        if self.bitmap:
            win32.DeleteObject(self.bitmap)
        win32.DeleteDC(self.dc)
        win32.ReleaseDC(None, self.screen)


class Overlay(threading.Thread):
    def __init__(self, guard, mode: str, hotkey: str, hold: float = 60.0) -> None:
        super().__init__(daemon=True, name="ycu-overlay")
        self.guard = guard
        self.mode = mode
        self.hotkey = hotkey
        self.hold = hold  # seconds without a call after which the AI is taken to be finished
        self.hwnd = 0
        self.state = "hidden"
        self._busy = 0.0  # the last sign of life from an AI that has acted and may go on (0 = there is none)
        self._raised = 0.0  # when the window was last put in front
        self._since = 0.0  # when the state last changed
        self._watched: list = []  # the monitors that are being watched live
        self._caption: tuple[str, float, int, int] = ("", 0.0, 0, 0)  # text, until when, a point on the monitor it goes on
        self._painted: tuple = ()
        self.thread_id = 0
        self._wndproc = win32.WNDPROC(self._proc)
        self._fonts: dict[int, int] = {}
        self._origin = (0, 0)

    def say(self, text: str, x: int = 0, y: int = 0) -> None:
        """Show what the AI has to say for a few seconds, at the bottom of the monitor that x,y is on."""
        self._caption = text, time.monotonic() + min(12.0, 4.0 + 0.06 * len(text)), x, y

    # ------------------------------------------------------------------ state
    def _wanted(self) -> str:
        if self.mode == "off" or not self.guard.desktop_active():
            return "hidden"
        if self.guard.user_paused:
            return "paused"
        now = time.monotonic()
        acted = now if self.guard.acting else self.guard.acted_at
        if now - acted < 1.2:
            self._busy = acted
            return "acting"
        if self._watched:
            return "watching"
        if self._on_task(now):
            return "acting"
        return "idle" if self.mode == "always" else "hidden"

    def _on_task(self, now: float) -> bool:
        """The AI has acted, and it is still at it: thinking about its next step, or only looking.

        Nothing tells the server when the AI is finished. It is taken to be when it has made no call for `hold` seconds, or
        when its client gave up on one (the user pressed stop).
        """
        calls = self.guard.activity
        if self._busy and not calls.dropped:
            self._busy = max(self._busy, calls.last_busy())
            if now - self._busy < self.hold:
                return True
        self._busy = 0.0
        return False

    def _label(self) -> str:
        hk = self.hotkey.upper().replace("+", "+") if self.hotkey else ""
        if self.state == "paused":
            return f"AI agent paused  -  {hk} to resume" if hk else "AI agent paused"
        if self.state == "idle":
            return "AI agent connected to this desktop"
        if self.state == "watching":  # short after a moment: the user may be looking at a video in full screen
            return "AI is watching" + (f" this screen live  -  {hk} pauses it" if hk and time.monotonic() - self._since < 6 else "")
        tail = f"  -  {hk} pauses" if hk else ""
        return f"AI is controlling this desktop  -  move the mouse to take over{tail}"

    def _apply(self) -> None:
        self._watched = list(self.guard.watching)
        want = self._wanted()
        if want != self.state:
            self.state, self._since = want, time.monotonic()
        text, until, *_ = self._caption
        if text and time.monotonic() > until:
            self._caption = ("", 0.0, 0, 0)
        if want == "hidden" and self._caption[0] and self.mode != "off" and self.guard.desktop_active():
            want = "caption"  # only the text, no glow
        now = want, self._label() if want not in ("hidden", "caption") else "", self._caption, self._watched
        if now == self._painted:
            if want == "acting" and time.monotonic() - self._raised > 1:
                self._to_front()
            return
        self._painted = now
        if want == "hidden":
            win32.ShowWindow(self.hwnd, win32.SW_HIDE)
            return
        self._show()
        win32.ShowWindow(self.hwnd, win32.SW_SHOWNOACTIVATE)
        self._to_front()

    def _to_front(self) -> None:
        """In front of everything, even of what is always on top. Using the taskbar, for one, puts that in front of the
        glow, which can stay on for a whole task; so this is done again every second."""
        self._raised = time.monotonic()
        win32.SetWindowPos(self.hwnd, win32.HWND_TOPMOST, 0, 0, 0, 0,
                           win32.SWP_NOMOVE | win32.SWP_NOSIZE | win32.SWP_NOACTIVATE)

    # ------------------------------------------------------------------ painting
    def _show(self) -> None:
        """Paint the sign into a picture and hand it to the window, which takes its place and size from it."""
        vx, vy, vw, vh = win32.virtual_screen()
        self._origin = (vx, vy)
        try:
            mons = monitors()
        except Exception:
            mons = []
        canvas = Canvas(vw, vh)
        try:
            self._draw(canvas, mons)
            win32.GdiFlush()
            blend = win32.BLENDFUNCTION(win32.AC_SRC_OVER, 0, 255, win32.AC_SRC_ALPHA)
            win32.UpdateLayeredWindow(self.hwnd, canvas.screen, ctypes.byref(win32.POINT(vx, vy)),
                                      ctypes.byref(wt.SIZE(vw, vh)), canvas.dc, ctypes.byref(win32.POINT(0, 0)), 0,
                                      ctypes.byref(blend), win32.ULW_ALPHA)
        finally:
            canvas.close()

    def _render(self, w: int, h: int, mons) -> np.ndarray:
        """The sign as the window shows it, on a screen of w x h: premultiplied BGRA pixels."""
        canvas = Canvas(w, h)
        try:
            self._draw(canvas, mons)
            win32.GdiFlush()
            return canvas.px.copy()
        finally:
            canvas.close()

    def _draw(self, canvas: Canvas, mons) -> None:
        canvas.px[:] = 0  # see-through everywhere, but for...
        if self.state != "hidden":
            color = COLORS.get(self.state, COLORS["acting"])
            share, peak = GLOW.get(self.state, GLOW["acting"])
            watching = self.state == "watching"
            ox, oy = self._origin
            for m in mons:
                if watching and m not in self._watched:
                    continue
                l, t = m.left - ox, m.top - oy
                block = canvas.px[max(0, t):t + m.height, max(0, l):l + m.width]
                if block.shape[:2] == (m.height, m.width):  # ...the glow along the edges of each monitor it is for
                    glow(block, color, round(min(m.width, m.height) * share), peak)
                if m.primary or watching:
                    self._paint_label(canvas, color, l, t, m)
        self._paint_caption(canvas, mons)

    def _font(self, size: int) -> int:
        if size not in self._fonts:
            self._fonts[size] = win32.CreateFontW(-size, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Segoe UI")
        return self._fonts[size]

    def _paint_label(self, canvas: Canvas, color: int, left: int, top: int, m) -> None:
        """What the sign says, on a tab that hangs from the middle of the monitor's top edge."""
        hdc, text = canvas.dc, self._label()
        high = max(15, m.height // 70)
        old = win32.SelectObject(hdc, self._font(high))
        size = win32.RECT()
        win32.DrawTextW(hdc, text, -1, ctypes.byref(size), DT_SINGLELINE | DT_NOPREFIX | DT_CALCRECT)
        w = min(m.width - 40, size.right + 2 * high)
        left += (m.width - w) // 2
        lab = win32.RECT(left, top, left + w, top + high * 28 // 15)
        brush = win32.CreateSolidBrush(color)
        win32.FillRect(hdc, ctypes.byref(lab), brush)
        win32.DeleteObject(brush)
        win32.SetBkMode(hdc, 1)
        win32.SetTextColor(hdc, 0x00202020 if self.state == "paused" else 0x00FFFFFF)
        win32.DrawTextW(hdc, text, -1, ctypes.byref(lab), DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOPREFIX)
        win32.SelectObject(hdc, old)
        canvas.solid(lab)

    def _paint_caption(self, canvas: Canvas, mons) -> None:
        text, _, x, y = self._caption
        m = next((m for m in mons if m.contains(x, y)), None) or next((m for m in mons if m.primary), None)
        if not text or m is None:
            return
        hdc = canvas.dc
        high = max(19, m.height // 50)
        old = win32.SelectObject(hdc, self._font(high))
        style = DT_CENTER | DT_WORDBREAK | DT_NOPREFIX
        box = win32.RECT(0, 0, min(43 * high, int(m.width * 0.6)), 0)
        win32.DrawTextW(hdc, text, -1, ctypes.byref(box), style | DT_CALCRECT)
        w, h = box.right, box.bottom
        l, b = m.left - self._origin[0] + (m.width - w) // 2, m.top - self._origin[1] + m.height - max(60, m.height // 12)
        back = win32.RECT(l - high * 3 // 4, b - h - high // 2, l + w + high * 3 // 4, b + high // 2)
        brush = win32.CreateSolidBrush(CAPTION)
        win32.FillRect(hdc, ctypes.byref(back), brush)
        win32.DeleteObject(brush)
        win32.SetBkMode(hdc, 1)
        win32.SetTextColor(hdc, 0x00FFFFFF)
        win32.DrawTextW(hdc, text, -1, ctypes.byref(win32.RECT(l, b - h, l + w, b)), style)
        win32.SelectObject(hdc, old)
        canvas.solid(back)

    def _proc(self, hwnd, msg, wparam, lparam):
        if msg == win32.WM_TIMER:
            self._apply()
            return 0
        if msg == WM_DISPLAYCHANGE:
            self._painted = ()  # paint it again, for the new screen
            self._apply()
            return 0
        if msg == win32.WM_NCHITTEST:
            return win32.HTTRANSPARENT
        return win32.DefWindowProcW(hwnd, msg, wparam, lparam)

    # ------------------------------------------------------------------ thread
    def run(self) -> None:
        self.thread_id = win32.GetCurrentThreadId()
        hinst = win32.GetModuleHandleW(None)
        wc = win32.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(wc)
        wc.lpfnWndProc = ctypes.cast(self._wndproc, ctypes.c_void_p)
        wc.hInstance = hinst
        wc.lpszClassName = "YcomputerUseOverlay"
        win32.RegisterClassExW(ctypes.byref(wc))
        ex = (win32.WS_EX_TOPMOST | win32.WS_EX_TOOLWINDOW | win32.WS_EX_LAYERED | win32.WS_EX_TRANSPARENT
              | win32.WS_EX_NOACTIVATE)
        vx, vy, vw, vh = win32.virtual_screen()
        self._origin = (vx, vy)
        self.hwnd = win32.h(win32.CreateWindowExW(ex, "YcomputerUseOverlay", "Ycomputer use indicator",
                                                  win32.WS_POPUP, vx, vy, vw, vh, None, None, hinst, None))
        if not self.hwnd:
            return
        OWN_HWNDS.add(self.hwnd)
        win32.SetWindowDisplayAffinity(self.hwnd, win32.WDA_EXCLUDEFROMCAPTURE)
        win32.SetTimer(self.hwnd, 1, 120, None)
        msg = wt.MSG()
        while win32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            win32.TranslateMessage(ctypes.byref(msg))
            win32.DispatchMessageW(ctypes.byref(msg))
        win32.DestroyWindow(self.hwnd)

    def stop(self) -> None:
        if self.thread_id:
            win32.PostThreadMessageW(self.thread_id, win32.WM_QUIT, 0, 0)
