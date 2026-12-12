"""Measures what the PC is playing while the AI watches: loudness, hits (drums, impacts) and tempo.

Nothing is recorded: each hundredth of a second of sound is reduced to nine numbers and then forgotten. No sound ever
reaches the AI, so a voice call that happens to be running stays private.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import math
import threading
import time
from dataclasses import dataclass, field

import comtypes
import numpy as np
from comtypes import COMMETHOD, GUID, HRESULT, COMObject, IUnknown

from . import win32
from .vdesktop import ensure_com

log = logging.getLogger("ycomputer_use.sound")

RATE = 48000
HOP = 480  # one measurement per 10 ms
WINDOW = 1024
PER_SECOND = RATE // HOP
EDGES = (40, 120, 250, 500, 1000, 2000, 4000, 8000, 16000)  # Hz, borders of the eight bands
WEIGHTS = np.array([2, 2, 1, 1, 1, 1, 0.5, 0.5], np.float32) / 9  # beats live in the low bands
DELAY = 0.008  # a hit shows up this much late in the measurements
SILENCE = -70.0  # dB

# --------------------------------------------------------------------------- measuring


class Meter:
    """Turns sound samples into rows of (energy in each band..., peak), one per 10 ms."""

    def __init__(self) -> None:
        self._window = np.hanning(WINDOW).astype(np.float32)
        bins = np.arange(WINDOW // 2 + 1) * RATE / WINDOW
        self._bands = np.stack([(bins >= lo) & (bins < hi) for lo, hi in zip(EDGES, EDGES[1:])], 1).astype(np.float32)
        self._bands[1, 0] = 1  # the lowest band is narrower than the steps between the bins
        self.reset()

    def reset(self) -> None:
        self._held = np.zeros(WINDOW - HOP, np.float32)

    def feed(self, mono: np.ndarray) -> np.ndarray:
        data = np.concatenate([self._held, mono])
        n = (len(data) - (WINDOW - HOP)) // HOP
        if n <= 0:
            self._held = data
            return np.zeros((0, len(WEIGHTS) + 1), np.float32)
        frames = np.lib.stride_tricks.sliding_window_view(data, WINDOW)[::HOP][:n]
        power = np.abs(np.fft.rfft(frames * self._window, axis=1)) ** 2 / WINDOW ** 2
        peaks = np.abs(frames[:, -HOP:]).max(1)
        self._held = data[n * HOP:].copy()
        return np.concatenate([power.astype(np.float32) @ self._bands, peaks[:, None]], 1)


def rises(bands: np.ndarray) -> np.ndarray:
    """How suddenly it gets louder, per row, in dB averaged over the bands."""
    db = 10 * np.log10(bands + 1e-12)
    db = np.maximum(db, max(float(db.max()) - 55, -95.0))
    up = np.zeros(len(db), np.float32)
    if len(db) > 2:
        up[2:] = np.maximum(db[2:] - db[:-2], 0) @ WEIGHTS
    return up


def find_hits(bands: np.ndarray) -> list[tuple[int, float]]:
    """The strong hits as (row, strength): what people would clap to, not every hi-hat."""
    up = rises(bands)
    if len(up) < 10 or up.max() < 2:
        return []
    total = 10 * np.log10(bands.sum(1) + 1e-12)
    peaks = []
    for i in np.flatnonzero(up >= 2):
        near = up[max(0, i - 8):i + 9]
        if up[i] < near.max() or (i > 0 and up[i - 1] == up[i]):
            continue
        # In wind or a fan's hum the bands jump about, but the sound as a whole stays as loud as it was.
        if i < 3 or total[i:i + 2].max() - total[i - 3:i - 1].mean() < 1:
            continue
        around = up[max(0, i - PER_SECOND):i + PER_SECOND]
        if up[i] >= 1.5 + 2.5 * float(np.median(around)):
            peaks.append((int(i), float(up[i])))
    if not peaks:
        return []
    strong = float(np.percentile([s for _, s in peaks], 90))
    return [(i, s) for i, s in peaks if s >= 0.5 * strong]


def find_tempo(bands: np.ndarray) -> float | None:
    """Beats per minute, or None if there is no steady beat. Needs about five seconds."""
    up = rises(bands)
    if len(up) < 5 * PER_SECOND or up.max() < 2:
        return None
    x = np.minimum(up, np.percentile(up, 99)) - up.mean()
    size = 1 << (2 * len(x) - 1).bit_length()
    spectrum = np.fft.rfft(x, size)
    acf = np.fft.irfft(spectrum * np.conj(spectrum), size)[:len(x)]
    if acf[0] <= 0:
        return None
    acf = acf / acf[0] * len(x) / (len(x) - np.arange(len(x)))  # long lags have less to go by
    acf = np.maximum.reduce([acf, np.r_[acf[1:], 0], np.r_[0, acf[:-1]]])  # a beat may fall between two rows
    best = None
    for lag in range(30, 101):  # 200 to 60 beats a minute
        multiples = [m * lag for m in (1, 2, 4) if m * lag < len(acf) // 2]
        if not multiples:
            continue
        bpm = 60 * PER_SECOND / lag
        score = float(np.mean(acf[multiples])) * math.exp(-0.5 * (math.log2(bpm / 120) / 0.9) ** 2)
        if best is None or score > best[0]:
            best = (score, lag, float(acf[lag]))
    if best is None or best[2] < 0.25:
        return None
    lag = float(best[1])
    for m in (2, 4, 8, 16):  # measure over more beats to get the fraction right
        middle = round(m * lag)
        if middle + 3 >= len(acf) // 2:
            break
        near = acf[middle - 3:middle + 4]
        top = np.flatnonzero(near >= near.max() - 1e-9)
        lag = (middle - 3 + float(top.mean())) / m
    return 60 * PER_SECOND / lag


def find_beats(bands: np.ndarray, tempo: float) -> np.ndarray:
    """Rows (with fractions) on which the beats of this tempo fall, also those that nothing loud marks."""
    up = rises(bands)
    up = np.minimum(up, np.percentile(up, 99))
    period = 60 * PER_SECOND / tempo
    at = np.arange(len(up))
    best = max(np.arange(0, period, 0.5), key=lambda first: float(np.interp(np.arange(first, len(up), period), at, up).mean()))
    return np.arange(best, len(up), period)


@dataclass
class Heard:
    """What was measured in a stretch of time."""

    start: float
    end: float
    loudest: float = -math.inf  # dB, 0 = as loud as it goes
    average: float = -math.inf
    hits: list[float] = field(default_factory=list)
    tempo: float | None = None
    beats: list[float] = field(default_factory=list)  # only with a steady tempo

    @property
    def silent(self) -> bool:
        return self.loudest < SILENCE


def summarise(start: float, rows: np.ndarray, since: float, until: float) -> Heard:
    """rows begin at `start` and may reach back before `since`: hits and tempo are judged with what came before."""
    out = Heard(since, until)
    if not len(rows):
        return out
    when = start + np.arange(len(rows)) / PER_SECOND
    own = (when >= since) & (when < until)
    if not own.any():
        return out
    peak = float(rows[own, -1].max())
    if peak > 0:
        out.loudest = 20 * math.log10(peak)
    energy = float(rows[own, :-1].sum(1).mean())
    if energy > 0:
        out.average = 10 * math.log10(energy)
    if not out.silent:
        bands = rows[:, :-1]
        out.hits = [float(when[i]) - DELAY for i, _ in find_hits(bands) if since <= when[i] - DELAY < until]
        out.tempo = find_tempo(bands)
        if out.tempo:
            beats = start + find_beats(bands, out.tempo) / PER_SECOND - DELAY
            out.beats = [float(b) for b in beats if since <= b < until]
    return out


# --------------------------------------------------------------------------- Windows audio (WASAPI loopback)

_P = ctypes.POINTER
_CLSCTX_ALL = comtypes.CLSCTX_ALL
_LOOPBACK, _CONVERT, _GOOD_QUALITY = 0x00020000, 0x80000000, 0x08000000
_SILENT, _BAD_TIME = 0x2, 0x4


class _WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("tag", wt.WORD), ("channels", wt.WORD), ("rate", wt.DWORD), ("bytes_per_second", wt.DWORD),
                ("block", wt.WORD), ("bits", wt.WORD), ("extra", wt.WORD)]


class _IAudioCaptureClient(IUnknown):
    _iid_ = GUID("{C8ADBD64-E71E-48A0-A4DE-185C395CD317}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetBuffer", (["out"], _P(ctypes.c_void_p)), (["out"], _P(wt.UINT)),
                  (["out"], _P(wt.DWORD)), (["out"], _P(ctypes.c_ulonglong)), (["out"], _P(ctypes.c_ulonglong))),
        COMMETHOD([], HRESULT, "ReleaseBuffer", (["in"], wt.UINT)),
        COMMETHOD([], HRESULT, "GetNextPacketSize", (["out"], _P(wt.UINT))),
    ]


class _IAudioClient(IUnknown):
    _iid_ = GUID("{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Initialize", (["in"], wt.DWORD), (["in"], wt.DWORD), (["in"], ctypes.c_longlong),
                  (["in"], ctypes.c_longlong), (["in"], ctypes.c_void_p), (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "GetBufferSize", (["out"], _P(wt.UINT))),
        COMMETHOD([], HRESULT, "GetStreamLatency", (["out"], _P(ctypes.c_longlong))),
        COMMETHOD([], HRESULT, "GetCurrentPadding", (["out"], _P(wt.UINT))),
        COMMETHOD([], HRESULT, "IsFormatSupported", (["in"], wt.DWORD), (["in"], ctypes.c_void_p),
                  (["in"], ctypes.c_void_p)),
        COMMETHOD([], HRESULT, "GetMixFormat", (["out"], _P(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "GetDevicePeriod", (["out"], _P(ctypes.c_longlong)), (["out"], _P(ctypes.c_longlong))),
        COMMETHOD([], HRESULT, "Start"),
        COMMETHOD([], HRESULT, "Stop"),
        COMMETHOD([], HRESULT, "Reset"),
        COMMETHOD([], HRESULT, "SetEventHandle", (["in"], wt.HANDLE)),
        COMMETHOD([], HRESULT, "GetService", (["in"], _P(GUID)), (["out"], _P(ctypes.c_void_p))),
    ]


class _IMMDevice(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Activate", (["in"], _P(GUID)), (["in"], wt.DWORD), (["in"], ctypes.c_void_p),
                  (["out"], _P(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "OpenPropertyStore", (["in"], wt.DWORD), (["out"], _P(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "GetId", (["out"], _P(ctypes.c_void_p))),
    ]


class _IMMDeviceEnumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        COMMETHOD([], HRESULT, "EnumAudioEndpoints", (["in"], wt.DWORD), (["in"], wt.DWORD),
                  (["out"], _P(ctypes.c_void_p))),
        COMMETHOD([], HRESULT, "GetDefaultAudioEndpoint", (["in"], wt.DWORD), (["in"], wt.DWORD),
                  (["out"], _P(_P(_IMMDevice)))),
    ]


class _IActivateOperation(IUnknown):
    _iid_ = GUID("{72A22D78-CDE4-431D-B8CC-843A71199B6D}")
    _methods_ = [COMMETHOD([], HRESULT, "GetActivateResult", (["out"], _P(HRESULT)), (["out"], _P(_P(IUnknown))))]


class _IActivateHandler(IUnknown):
    _iid_ = GUID("{41D949AB-9862-444A-80F6-C261334DA5EB}")
    _methods_ = [COMMETHOD([], HRESULT, "ActivateCompleted", (["in"], _P(_IActivateOperation), "operation"))]


class _IAgileObject(IUnknown):
    _iid_ = GUID("{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
    _methods_ = []


class _Activated(COMObject):
    _com_interfaces_ = [_IActivateHandler, _IAgileObject]

    def __init__(self) -> None:
        super().__init__()
        self.done = threading.Event()

    def ActivateCompleted(self, operation):
        self.done.set()
        return 0


class _ProcessParams(ctypes.Structure):
    _fields_ = [("kind", wt.DWORD), ("pid", wt.DWORD), ("mode", wt.DWORD)]


class _PROPVARIANT(ctypes.Structure):
    _fields_ = [("vt", wt.USHORT), ("r1", wt.WORD), ("r2", wt.WORD), ("r3", wt.WORD), ("size", wt.ULONG),
                ("data", ctypes.c_void_p)]


def _open_everything() -> _IAudioClient:
    """The sound of the whole PC, as it goes to the default speakers or headphones."""
    devices = comtypes.CoCreateInstance(GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), interface=_IMMDeviceEnumerator,
                                        clsctx=_CLSCTX_ALL)
    device = devices.GetDefaultAudioEndpoint(0, 0)  # playback, default role
    return ctypes.cast(device.Activate(ctypes.byref(_IAudioClient._iid_), _CLSCTX_ALL, None), _P(_IAudioClient))


def _open_app(pid: int) -> _IAudioClient:
    """The sound of one app (the process and its children). Windows 10 version 2004 and later."""
    params = _ProcessParams(1, pid, 0)  # process loopback, include the child processes
    prop = _PROPVARIANT()
    prop.vt, prop.size = 65, ctypes.sizeof(params)  # VT_BLOB
    prop.data = ctypes.addressof(params)
    activate = ctypes.OleDLL("Mmdevapi").ActivateAudioInterfaceAsync
    activate.argtypes = [wt.LPCWSTR, _P(GUID), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    waiter = _Activated()
    handler = waiter.QueryInterface(_IActivateHandler)
    operation = _P(_IActivateOperation)()
    activate("VAD\\Process_Loopback", ctypes.byref(_IAudioClient._iid_), ctypes.byref(prop),
             ctypes.cast(handler, ctypes.c_void_p), ctypes.byref(operation))
    if not waiter.done.wait(5):
        raise OSError("Windows did not answer the request for this app's sound")
    code, unknown = operation.GetActivateResult()
    if code:
        raise OSError(f"no access to this app's sound ({code & 0xFFFFFFFF:#010x})")
    return unknown.QueryInterface(_IAudioClient)


class Listener(threading.Thread):
    """Measures the sound of one app (pid) or of the whole PC (pid 0) until stopped, and keeps the last minutes of it."""

    KEEP = 180 * PER_SECOND

    def __init__(self, pid: int = 0) -> None:
        super().__init__(daemon=True, name=f"ycu-sound-{pid or 'all'}")
        self.pid = pid
        self.error = ""
        self.since = 0.0  # when it began to listen (0 = it can't)
        self.sounded = False  # has there ever been a sound?
        self._rows = np.zeros((self.KEEP, len(WEIGHTS) + 1), np.float32)
        self._count = 0  # rows measured so far; row i is kept at i % KEEP
        self._start = 0.0  # perf_counter() at row 0
        self._frames = 0  # samples received so far, gaps included
        self._lock = threading.Lock()
        self._quit = threading.Event()
        self._meter = Meter()
        self._pending: list[np.ndarray] = []

    # ------------------------------------------------------------------ reading
    def rows(self, since: float, until: float) -> tuple[float, np.ndarray]:
        """(time of the first row, rows) for a stretch of time. What wasn't measured is silence."""
        with self._lock:
            if not self._count:
                return since, np.zeros((0, self._rows.shape[1]), np.float32)
            first = max(0, self._count - self.KEEP, math.floor((since - self._start) * PER_SECOND))
            last = max(first, math.ceil((until - self._start) * PER_SECOND))
            have = min(last, self._count)
            out = np.zeros((min(last - first, self.KEEP), self._rows.shape[1]), np.float32)
            if have > first:
                out[:have - first] = self._rows[np.arange(first, have) % self.KEEP]
            return self._start + first / PER_SECOND, out

    def heard(self, since: float, until: float) -> Heard:
        start, rows = self.rows(since - 12, until)
        return summarise(start, rows, since, until)

    def loud(self, since: float, until: float) -> np.ndarray:
        """The moments (one per 10 ms) at which there was any sound."""
        start, rows = self.rows(since, until)
        at = start + np.arange(len(rows)) / PER_SECOND
        return at[(rows[:, -1] >= 10 ** (SILENCE / 20)) & (at >= since) & (at <= until)]

    # ------------------------------------------------------------------ measuring
    def _store(self, mono: np.ndarray) -> None:
        rows = self._meter.feed(mono)
        if len(rows):
            rows = rows[-self.KEEP:]
            with self._lock:
                self._rows[np.arange(self._count, self._count + len(rows)) % self.KEEP] = rows
                self._count += len(rows)
            if not self.sounded and rows[:, -1].max() >= 10 ** (SILENCE / 20):
                self.sounded = True

    def _packet(self, mono: np.ndarray, when: float | None) -> None:
        if when is not None:
            if not self._frames:
                self._start = when
            missing = int((when - self._start) * RATE) - self._frames
            if missing > 0.03 * RATE:  # nothing was playing for a while, so Windows sent nothing
                missing = min(missing, self.KEEP * HOP)
                self._store(np.zeros(missing, np.float32))
                self._frames += missing
        self._store(mono)
        self._frames += len(mono)

    def run(self) -> None:
        ensure_com()
        failures = 0
        while not self._quit.is_set():
            try:
                self._listen()
                failures = 0
            except Exception as e:  # unplugged headphones, a changed device, an app that ended...
                failures += 1
                self.error = str(e) or type(e).__name__
                log.info("sound of %s: %s", self.pid or "the PC", self.error)
                if failures >= 5:
                    return
            self._quit.wait(1.0)

    def _listen(self) -> None:
        client = _open_app(self.pid) if self.pid else _open_everything()
        fmt = _WAVEFORMATEX(3, 2, RATE, RATE * 8, 8, 32, 0)  # 32-bit float, stereo; Windows converts
        client.Initialize(0, _LOOPBACK | _CONVERT | _GOOD_QUALITY, 2_000_000, 0, ctypes.byref(fmt), None)
        capture = ctypes.cast(client.GetService(ctypes.byref(_IAudioCaptureClient._iid_)), _P(_IAudioCaptureClient))
        freq, now = ctypes.c_longlong(), ctypes.c_longlong()
        win32.kernel32.QueryPerformanceFrequency(ctypes.byref(freq))
        win32.kernel32.QueryPerformanceCounter(ctypes.byref(now))
        clock = time.perf_counter() - now.value / freq.value  # Windows' sound clock -> ours
        client.Start()
        self.since = self.since or time.perf_counter()
        self.error = ""
        try:
            while not self._quit.wait(0.025):
                while capture.GetNextPacketSize():
                    data, n, flags, _, stamp = capture.GetBuffer()
                    if flags & _SILENT or not n:
                        mono = np.zeros(n, np.float32)
                    else:
                        mono = np.ctypeslib.as_array(ctypes.cast(data, _P(ctypes.c_float)), (n * 2,)).reshape(-1, 2).mean(1)
                    capture.ReleaseBuffer(n)
                    self._packet(mono, None if flags & _BAD_TIME else stamp / 1e7 + clock)
        finally:
            client.Stop()

    def stop(self) -> None:
        self._quit.set()


def app_pid(hwnd: int) -> int:
    """The process whose sound belongs to a window (Store apps are framed by a window of another process)."""
    pid = win32.window_pid(hwnd)
    if win32.class_name(hwnd) == "ApplicationFrameWindow":
        inner = win32.h(win32.FindWindowExW(hwnd, None, "Windows.UI.Core.CoreWindow", None))
        if inner:
            pid = win32.window_pid(inner) or pid
    return pid
