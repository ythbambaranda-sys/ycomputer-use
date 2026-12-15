"""Thin ctypes bindings for the Win32 APIs used by the server.

Everything that talks to user32/gdi32/kernel32 goes through here so that
argument and return types are declared once (important on 64-bit, where an
undeclared HWND would be truncated to 32 bits).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import threading
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

LRESULT = ctypes.c_ssize_t
ULONG_PTR = ctypes.c_size_t
HANDLE = wt.HANDLE


def _fn(dll, name, restype, *argtypes):
    f = getattr(dll, name)
    f.restype = restype
    f.argtypes = list(argtypes)
    return f


# --------------------------------------------------------------------------- structures


class POINT(ctypes.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


RECT = wt.RECT


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _INPUTUNION)]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", RECT),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", wt.BYTE), ("BlendFlags", wt.BYTE), ("SourceConstantAlpha", wt.BYTE), ("AlphaFormat", wt.BYTE)]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class PAINTSTRUCT(ctypes.Structure):
    _fields_ = [
        ("hdc", wt.HDC),
        ("fErase", wt.BOOL),
        ("rcPaint", RECT),
        ("fRestore", wt.BOOL),
        ("fIncUpdate", wt.BOOL),
        ("rgbReserved", ctypes.c_byte * 32),
    ]


class TOKEN_ELEVATION(ctypes.Structure):
    _fields_ = [("TokenIsElevated", wt.DWORD)]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD),
        ("cntUsage", wt.DWORD),
        ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD),
        ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", wt.LONG),
        ("dwFlags", wt.DWORD),
        ("szExeFile", wt.WCHAR * 260),
    ]


# --------------------------------------------------------------------------- callbacks

WINEVENTPROC = ctypes.WINFUNCTYPE(None, HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

# --------------------------------------------------------------------------- constants

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL, MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
MOUSEEVENTF_VIRTUALDESK, MOUSEEVENTF_ABSOLUTE = 0x4000, 0x8000
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, KEYEVENTF_SCANCODE = 0x1, 0x2, 0x4, 0x8
WHEEL_DELTA = 120

SM_CXSCREEN, SM_CYSCREEN = 0, 1
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
SM_SWAPBUTTON = 23

GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_VISIBLE, WS_DISABLED, WS_CHILD, WS_POPUP = 0x10000000, 0x08000000, 0x40000000, 0x80000000
WS_CAPTION, WS_MINIMIZE, WS_MAXIMIZE = 0x00C00000, 0x20000000, 0x01000000
WS_EX_TOPMOST, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW = 0x00000008, 0x00000080, 0x00040000
WS_EX_TRANSPARENT, WS_EX_LAYERED, WS_EX_NOACTIVATE, WS_EX_NOREDIRECTIONBITMAP = 0x20, 0x80000, 0x08000000, 0x00200000
GW_OWNER = 4
GA_PARENT, GA_ROOT, GA_ROOTOWNER = 1, 2, 3
SW_HIDE, SW_SHOWNORMAL, SW_SHOWMINIMIZED, SW_MAXIMIZE, SW_SHOWNOACTIVATE = 0, 1, 2, 3, 4
SW_SHOW, SW_MINIMIZE, SW_SHOWNA, SW_RESTORE = 5, 6, 8, 9
SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x4, 0x10, 0x40
HWND_TOPMOST = -1
WM_CLOSE, WM_QUIT, WM_TIMER, WM_HOTKEY, WM_PAINT, WM_DESTROY, WM_USER = 0x10, 0x12, 0x113, 0x312, 0xF, 0x2, 0x400
WM_NULL, ERROR_ACCESS_DENIED = 0x0, 5
WM_NCHITTEST, HTTRANSPARENT = 0x84, -1
SMTO_ABORTIFHUNG = 0x2
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
WDA_NONE, WDA_EXCLUDEFROMCAPTURE = 0x0, 0x11
PW_RENDERFULLCONTENT = 0x2
LWA_COLORKEY, LWA_ALPHA = 0x1, 0x2
ULW_ALPHA, AC_SRC_OVER, AC_SRC_ALPHA = 0x2, 0x0, 0x1
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenElevation = 20
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000
WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
LLMHF_INJECTED, LLMHF_LOWER_IL_INJECTED = 0x1, 0x2
LLKHF_INJECTED, LLKHF_LOWER_IL_INJECTED = 0x10, 0x2
WINEVENT_OUTOFCONTEXT, WINEVENT_SKIPOWNPROCESS = 0x0, 0x2
OBJID_WINDOW, CHILDID_SELF = 0, 0
PM_REMOVE = 0x1
QS_ALLINPUT = 0x04FF
WAIT_OBJECT_0, WAIT_TIMEOUT = 0x0, 0x102
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x2
DIB_RGB_COLORS, BI_RGB, SRCCOPY = 0, 0, 0x00CC0020
UOI_NAME = 2
DESKTOP_READOBJECTS = 0x0001

EVENT_SYSTEM_ALERT = 0x0002
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MENUPOPUPSTART, EVENT_SYSTEM_MENUPOPUPEND = 0x0006, 0x0007
EVENT_SYSTEM_DIALOGSTART, EVENT_SYSTEM_DIALOGEND = 0x0010, 0x0011
EVENT_SYSTEM_MINIMIZESTART, EVENT_SYSTEM_MINIMIZEEND = 0x0016, 0x0017
EVENT_SYSTEM_DESKTOPSWITCH = 0x0020
EVENT_OBJECT_CREATE, EVENT_OBJECT_DESTROY = 0x8000, 0x8001
EVENT_OBJECT_SHOW, EVENT_OBJECT_HIDE = 0x8002, 0x8003
EVENT_OBJECT_FOCUS = 0x8005
EVENT_OBJECT_NAMECHANGE = 0x800C
EVENT_OBJECT_VALUECHANGE = 0x800E
EVENT_OBJECT_CLOAKED, EVENT_OBJECT_UNCLOAKED = 0x8017, 0x8018

# --------------------------------------------------------------------------- functions

EnumWindows = _fn(user32, "EnumWindows", wt.BOOL, WNDENUMPROC, wt.LPARAM)
IsWindow = _fn(user32, "IsWindow", wt.BOOL, wt.HWND)
IsWindowVisible = _fn(user32, "IsWindowVisible", wt.BOOL, wt.HWND)
IsWindowEnabled = _fn(user32, "IsWindowEnabled", wt.BOOL, wt.HWND)
IsIconic = _fn(user32, "IsIconic", wt.BOOL, wt.HWND)
IsZoomed = _fn(user32, "IsZoomed", wt.BOOL, wt.HWND)
InternalGetWindowText = _fn(user32, "InternalGetWindowText", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
GetClassNameW = _fn(user32, "GetClassNameW", ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
GetWindowThreadProcessId = _fn(user32, "GetWindowThreadProcessId", wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
GetWindowRect = _fn(user32, "GetWindowRect", wt.BOOL, wt.HWND, ctypes.POINTER(RECT))
GetClientRect = _fn(user32, "GetClientRect", wt.BOOL, wt.HWND, ctypes.POINTER(RECT))
GetWindowLongPtrW = _fn(user32, "GetWindowLongPtrW", ctypes.c_ssize_t, wt.HWND, ctypes.c_int)
GetWindow = _fn(user32, "GetWindow", wt.HWND, wt.HWND, wt.UINT)
GetAncestor = _fn(user32, "GetAncestor", wt.HWND, wt.HWND, wt.UINT)
FindWindowExW = _fn(user32, "FindWindowExW", wt.HWND, wt.HWND, wt.HWND, wt.LPCWSTR, wt.LPCWSTR)
GetForegroundWindow = _fn(user32, "GetForegroundWindow", wt.HWND)
SetForegroundWindow = _fn(user32, "SetForegroundWindow", wt.BOOL, wt.HWND)
BringWindowToTop = _fn(user32, "BringWindowToTop", wt.BOOL, wt.HWND)
ShowWindow = _fn(user32, "ShowWindow", wt.BOOL, wt.HWND, ctypes.c_int)
SetWindowPos = _fn(user32, "SetWindowPos", wt.BOOL, wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT)
PostMessageW = _fn(user32, "PostMessageW", wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
SendMessageTimeoutW = _fn(
    user32, "SendMessageTimeoutW", LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ULONG_PTR)
)
WindowFromPoint = _fn(user32, "WindowFromPoint", wt.HWND, POINT)
GetCursorPos = _fn(user32, "GetCursorPos", wt.BOOL, ctypes.POINTER(POINT))
SetCursorPos = _fn(user32, "SetCursorPos", wt.BOOL, ctypes.c_int, ctypes.c_int)
SendInput = _fn(user32, "SendInput", wt.UINT, wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
GetSystemMetrics = _fn(user32, "GetSystemMetrics", ctypes.c_int, ctypes.c_int)
MapVirtualKeyW = _fn(user32, "MapVirtualKeyW", wt.UINT, wt.UINT, wt.UINT)
VkKeyScanW = _fn(user32, "VkKeyScanW", ctypes.c_short, wt.WCHAR)
GetKeyState = _fn(user32, "GetKeyState", ctypes.c_short, ctypes.c_int)
GetAsyncKeyState = _fn(user32, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
AttachThreadInput = _fn(user32, "AttachThreadInput", wt.BOOL, wt.DWORD, wt.DWORD, wt.BOOL)
GetGUIThreadInfo = _fn(user32, "GetGUIThreadInfo", wt.BOOL, wt.DWORD, ctypes.POINTER(GUITHREADINFO))
GetLastInputInfo = _fn(user32, "GetLastInputInfo", wt.BOOL, ctypes.POINTER(LASTINPUTINFO))
SetWinEventHook = _fn(user32, "SetWinEventHook", HANDLE, wt.DWORD, wt.DWORD, wt.HMODULE, WINEVENTPROC, wt.DWORD, wt.DWORD, wt.DWORD)
UnhookWinEvent = _fn(user32, "UnhookWinEvent", wt.BOOL, HANDLE)
SetWindowsHookExW = _fn(user32, "SetWindowsHookExW", HANDLE, ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD)
CallNextHookEx = _fn(user32, "CallNextHookEx", LRESULT, HANDLE, ctypes.c_int, wt.WPARAM, wt.LPARAM)
UnhookWindowsHookEx = _fn(user32, "UnhookWindowsHookEx", wt.BOOL, HANDLE)
GetMessageW = _fn(user32, "GetMessageW", wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
PeekMessageW = _fn(user32, "PeekMessageW", wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT)
TranslateMessage = _fn(user32, "TranslateMessage", wt.BOOL, ctypes.POINTER(wt.MSG))
DispatchMessageW = _fn(user32, "DispatchMessageW", LRESULT, ctypes.POINTER(wt.MSG))
PostThreadMessageW = _fn(user32, "PostThreadMessageW", wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
MsgWaitForMultipleObjects = _fn(
    user32, "MsgWaitForMultipleObjects", wt.DWORD, wt.DWORD, ctypes.POINTER(HANDLE), wt.BOOL, wt.DWORD, wt.DWORD
)
RegisterHotKey = _fn(user32, "RegisterHotKey", wt.BOOL, wt.HWND, ctypes.c_int, wt.UINT, wt.UINT)
UnregisterHotKey = _fn(user32, "UnregisterHotKey", wt.BOOL, wt.HWND, ctypes.c_int)
SetTimer = _fn(user32, "SetTimer", ULONG_PTR, wt.HWND, ULONG_PTR, wt.UINT, ctypes.c_void_p)
OpenInputDesktop = _fn(user32, "OpenInputDesktop", HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
CloseDesktop = _fn(user32, "CloseDesktop", wt.BOOL, HANDLE)
GetUserObjectInformationW = _fn(
    user32, "GetUserObjectInformationW", wt.BOOL, HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)
)
GetDC = _fn(user32, "GetDC", wt.HDC, wt.HWND)
GetWindowDC = _fn(user32, "GetWindowDC", wt.HDC, wt.HWND)
ReleaseDC = _fn(user32, "ReleaseDC", ctypes.c_int, wt.HWND, wt.HDC)
PrintWindow = _fn(user32, "PrintWindow", wt.BOOL, wt.HWND, wt.HDC, wt.UINT)
SetWindowDisplayAffinity = _fn(user32, "SetWindowDisplayAffinity", wt.BOOL, wt.HWND, wt.DWORD)
UpdateLayeredWindow = _fn(
    user32, "UpdateLayeredWindow", wt.BOOL, wt.HWND, wt.HDC, ctypes.POINTER(POINT), ctypes.POINTER(wt.SIZE), wt.HDC,
    ctypes.POINTER(POINT), wt.COLORREF, ctypes.POINTER(BLENDFUNCTION), wt.DWORD
)
MonitorFromPoint = _fn(user32, "MonitorFromPoint", wt.HMONITOR, POINT, wt.DWORD)
MonitorFromWindow = _fn(user32, "MonitorFromWindow", wt.HMONITOR, wt.HWND, wt.DWORD)
GetMonitorInfoW = _fn(user32, "GetMonitorInfoW", wt.BOOL, wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW))
OpenClipboard = _fn(user32, "OpenClipboard", wt.BOOL, wt.HWND)
CloseClipboard = _fn(user32, "CloseClipboard", wt.BOOL)
EmptyClipboard = _fn(user32, "EmptyClipboard", wt.BOOL)
GetClipboardData = _fn(user32, "GetClipboardData", HANDLE, wt.UINT)
SetClipboardData = _fn(user32, "SetClipboardData", HANDLE, wt.UINT, HANDLE)
IsClipboardFormatAvailable = _fn(user32, "IsClipboardFormatAvailable", wt.BOOL, wt.UINT)
RegisterClassExW = _fn(user32, "RegisterClassExW", wt.ATOM, ctypes.POINTER(WNDCLASSEXW))
CreateWindowExW = _fn(
    user32,
    "CreateWindowExW",
    wt.HWND,
    wt.DWORD,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.HWND,
    wt.HMENU,
    wt.HINSTANCE,
    ctypes.c_void_p,
)
DestroyWindow = _fn(user32, "DestroyWindow", wt.BOOL, wt.HWND)
DefWindowProcW = _fn(user32, "DefWindowProcW", LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
PostQuitMessage = _fn(user32, "PostQuitMessage", None, ctypes.c_int)
SetLayeredWindowAttributes = _fn(user32, "SetLayeredWindowAttributes", wt.BOOL, wt.HWND, wt.COLORREF, wt.BYTE, wt.DWORD)
InvalidateRect = _fn(user32, "InvalidateRect", wt.BOOL, wt.HWND, ctypes.POINTER(RECT), wt.BOOL)
BeginPaint = _fn(user32, "BeginPaint", wt.HDC, wt.HWND, ctypes.POINTER(PAINTSTRUCT))
EndPaint = _fn(user32, "EndPaint", wt.BOOL, wt.HWND, ctypes.POINTER(PAINTSTRUCT))
FillRect = _fn(user32, "FillRect", ctypes.c_int, wt.HDC, ctypes.POINTER(RECT), wt.HBRUSH)
DrawTextW = _fn(user32, "DrawTextW", ctypes.c_int, wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(RECT), wt.UINT)
LoadCursorW = _fn(user32, "LoadCursorW", wt.HANDLE, wt.HINSTANCE, ctypes.c_void_p)

GetModuleHandleW = _fn(kernel32, "GetModuleHandleW", wt.HMODULE, wt.LPCWSTR)
GetCurrentThreadId = _fn(kernel32, "GetCurrentThreadId", wt.DWORD)
GetCurrentProcessId = _fn(kernel32, "GetCurrentProcessId", wt.DWORD)
OpenProcess = _fn(kernel32, "OpenProcess", HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
CloseHandle = _fn(kernel32, "CloseHandle", wt.BOOL, HANDLE)
QueryFullProcessImageNameW = _fn(kernel32, "QueryFullProcessImageNameW", wt.BOOL, HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
GlobalAlloc = _fn(kernel32, "GlobalAlloc", HANDLE, wt.UINT, ctypes.c_size_t)
GlobalLock = _fn(kernel32, "GlobalLock", ctypes.c_void_p, HANDLE)
GlobalUnlock = _fn(kernel32, "GlobalUnlock", wt.BOOL, HANDLE)
GlobalFree = _fn(kernel32, "GlobalFree", HANDLE, HANDLE)
GetTickCount = _fn(kernel32, "GetTickCount", wt.DWORD)
CreateEventW = _fn(kernel32, "CreateEventW", HANDLE, ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR)
OpenEventW = _fn(kernel32, "OpenEventW", HANDLE, wt.DWORD, wt.BOOL, wt.LPCWSTR)
SetEvent = _fn(kernel32, "SetEvent", wt.BOOL, HANDLE)
ResetEvent = _fn(kernel32, "ResetEvent", wt.BOOL, HANDLE)
CreateMutexW = _fn(kernel32, "CreateMutexW", HANDLE, ctypes.c_void_p, wt.BOOL, wt.LPCWSTR)
ReleaseMutex = _fn(kernel32, "ReleaseMutex", wt.BOOL, HANDLE)
WaitForSingleObject = _fn(kernel32, "WaitForSingleObject", wt.DWORD, HANDLE, wt.DWORD)
GetFileType = _fn(kernel32, "GetFileType", wt.DWORD, HANDLE)
PeekNamedPipe = _fn(kernel32, "PeekNamedPipe", wt.BOOL, HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                    ctypes.POINTER(wt.DWORD), ctypes.POINTER(wt.DWORD))
ProcessIdToSessionId = _fn(kernel32, "ProcessIdToSessionId", wt.BOOL, wt.DWORD, ctypes.POINTER(wt.DWORD))
CreateToolhelp32Snapshot = _fn(kernel32, "CreateToolhelp32Snapshot", HANDLE, wt.DWORD, wt.DWORD)
Process32FirstW = _fn(kernel32, "Process32FirstW", wt.BOOL, HANDLE, ctypes.POINTER(PROCESSENTRY32W))
Process32NextW = _fn(kernel32, "Process32NextW", wt.BOOL, HANDLE, ctypes.POINTER(PROCESSENTRY32W))

OpenProcessToken = _fn(advapi32, "OpenProcessToken", wt.BOOL, HANDLE, wt.DWORD, ctypes.POINTER(HANDLE))
GetTokenInformation = _fn(advapi32, "GetTokenInformation", wt.BOOL, HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD))
RegNotifyChangeKeyValue = _fn(advapi32, "RegNotifyChangeKeyValue", wt.LONG, HANDLE, wt.BOOL, wt.DWORD, HANDLE, wt.BOOL)

GetStockObject = _fn(gdi32, "GetStockObject", HANDLE, ctypes.c_int)
CreateSolidBrush = _fn(gdi32, "CreateSolidBrush", wt.HBRUSH, wt.COLORREF)
CreateCompatibleDC = _fn(gdi32, "CreateCompatibleDC", wt.HDC, wt.HDC)
CreateCompatibleBitmap = _fn(gdi32, "CreateCompatibleBitmap", wt.HBITMAP, wt.HDC, ctypes.c_int, ctypes.c_int)
CreateDIBSection = _fn(
    gdi32, "CreateDIBSection", wt.HBITMAP, wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT, ctypes.POINTER(ctypes.c_void_p),
    HANDLE, wt.DWORD
)
GdiFlush = _fn(gdi32, "GdiFlush", wt.BOOL)
SelectObject = _fn(gdi32, "SelectObject", HANDLE, wt.HDC, HANDLE)
DeleteObject = _fn(gdi32, "DeleteObject", wt.BOOL, HANDLE)
DeleteDC = _fn(gdi32, "DeleteDC", wt.BOOL, wt.HDC)
GetDIBits = _fn(
    gdi32, "GetDIBits", ctypes.c_int, wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p, ctypes.POINTER(BITMAPINFO), wt.UINT
)
SetBkMode = _fn(gdi32, "SetBkMode", ctypes.c_int, wt.HDC, ctypes.c_int)
SetTextColor = _fn(gdi32, "SetTextColor", wt.COLORREF, wt.HDC, wt.COLORREF)
CreateFontW = _fn(
    gdi32,
    "CreateFontW",
    HANDLE,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.DWORD,
    wt.LPCWSTR,
)

DwmGetWindowAttribute = _fn(dwmapi, "DwmGetWindowAttribute", ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)

# --------------------------------------------------------------------------- DPI


def enable_dpi_awareness() -> str:
    """Make every coordinate in this process a physical pixel.

    Must run before any window, DC or UI Automation call. Returns the mode set.
    """
    try:
        set_ctx = user32.SetProcessDpiAwarenessContext
        set_ctx.restype = wt.BOOL
        set_ctx.argtypes = [ctypes.c_void_p]
        if set_ctx(ctypes.c_void_p(-4)):  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            return "per-monitor-v2"
    except AttributeError:
        pass
    try:
        if ctypes.WinDLL("shcore").SetProcessDpiAwareness(2) == 0:
            return "per-monitor"
    except (AttributeError, OSError):
        pass
    user32.SetProcessDPIAware()
    return "system"


# --------------------------------------------------------------------------- helpers


def h(value) -> int:
    """Normalise an HWND (None / c_void_p / int) to a plain int."""
    if value is None:
        return 0
    if isinstance(value, int):
        return value
    return int(getattr(value, "value", 0) or 0)


def window_text(hwnd: int) -> str:
    """Window title without sending WM_GETTEXT (so a hung app can't block us)."""
    buf = ctypes.create_unicode_buffer(512)
    InternalGetWindowText(hwnd, buf, 512)
    return buf.value


def class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    GetClassNameW(hwnd, buf, 256)
    return buf.value


def window_pid(hwnd: int) -> int:
    pid = wt.DWORD(0)
    GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def window_thread(hwnd: int) -> int:
    return GetWindowThreadProcessId(hwnd, None)


def answers(hwnd: int, timeout: float) -> bool:
    """Wait up to `timeout` seconds for the window's thread to take messages. False = it is still busy (or hung)."""
    res = ULONG_PTR()
    if SendMessageTimeoutW(hwnd, WM_NULL, 0, 0, SMTO_ABORTIFHUNG, max(1, int(timeout * 1000)), ctypes.byref(res)):
        return True
    return ctypes.get_last_error() == ERROR_ACCESS_DENIED or not IsWindow(hwnd)  # can't be asked, or gone


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    """Visible frame bounds (left, top, right, bottom), excluding the invisible resize border."""
    r = RECT()
    if DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def raw_window_rect(hwnd: int) -> tuple[int, int, int, int]:
    r = RECT()
    GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def covers_monitor(hwnd: int) -> bool:
    """Does the window fill its whole monitor, taskbar included?"""
    mi = MONITORINFOEXW()
    mi.cbSize = ctypes.sizeof(mi)
    nearest = 2
    if not GetMonitorInfoW(MonitorFromWindow(hwnd, nearest), ctypes.byref(mi)):
        return True
    l, t, r, b = raw_window_rect(hwnd)
    m = mi.rcMonitor
    return l <= m.left and t <= m.top and r >= m.right and b >= m.bottom


def is_cloaked(hwnd: int) -> bool:
    val = wt.DWORD(0)
    if DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val)) != 0:
        return False
    return val.value != 0


def ex_style(hwnd: int) -> int:
    return GetWindowLongPtrW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF


def style(hwnd: int) -> int:
    return GetWindowLongPtrW(hwnd, GWL_STYLE) & 0xFFFFFFFF


def enum_windows() -> list[int]:
    """All top-level windows, in z-order (topmost first)."""
    out: list[int] = []

    @WNDENUMPROC
    def _cb(hwnd, _lparam):
        out.append(h(hwnd))
        return True

    EnumWindows(_cb, 0)
    return out


def cursor_pos() -> tuple[int, int]:
    p = POINT()
    GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def virtual_screen() -> tuple[int, int, int, int]:
    """(left, top, width, height) of the whole virtual desktop."""
    return (
        GetSystemMetrics(SM_XVIRTUALSCREEN),
        GetSystemMetrics(SM_YVIRTUALSCREEN),
        GetSystemMetrics(SM_CXVIRTUALSCREEN),
        GetSystemMetrics(SM_CYVIRTUALSCREEN),
    )


_proc_cache: dict[int, tuple[float, str]] = {}
_proc_lock = threading.Lock()


def process_path(pid: int) -> str:
    hproc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return ""
    try:
        size = wt.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        CloseHandle(hproc)


def process_name(pid: int) -> str:
    now = time.monotonic()
    with _proc_lock:
        hit = _proc_cache.get(pid)
        if hit and now - hit[0] < 30:
            return hit[1]
    name = os.path.basename(process_path(pid)) or f"pid{pid}"
    with _proc_lock:
        _proc_cache[pid] = (now, name)
    return name


def is_process_elevated(pid: int) -> bool | None:
    """True/False if known; None if we can't tell (access denied usually means elevated)."""
    hproc = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not hproc:
        return None
    try:
        tok = HANDLE()
        if not OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(tok)):
            return None
        try:
            elev = TOKEN_ELEVATION()
            size = wt.DWORD(0)
            if not GetTokenInformation(tok, TokenElevation, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(size)):
                return None
            return bool(elev.TokenIsElevated)
        finally:
            CloseHandle(tok)
    finally:
        CloseHandle(hproc)


def input_desktop_name() -> str | None:
    """Name of the desktop receiving input ("Default" normally; "Winlogon" for UAC/lock)."""
    hdesk = OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not hdesk:
        return None
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wt.DWORD(0)
        if GetUserObjectInformationW(hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            return buf.value
        return None
    finally:
        CloseDesktop(hdesk)


_STOP_ANCESTORS = {
    "explorer.exe", "svchost.exe", "services.exe", "wininit.exe", "winlogon.exe", "sihost.exe", "runtimebroker.exe",
    "applicationframehost.exe", "taskhostw.exe", "userinit.exe", "smss.exe", "csrss.exe", "system",
    "[system process]", "dllhost.exe",
}


def client_process_ids() -> dict[int, str]:
    """Processes above this one (the AI client, its shell and terminal), stopping at the Windows shell.

    Their windows are where the user talks to the AI, so the agent must never type into them.
    """
    TH32CS_SNAPPROCESS = 0x2
    snap = CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    table: dict[int, tuple[int, str]] = {}
    if snap and snap != HANDLE(-1).value:
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(entry)
            ok = Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                table[entry.th32ProcessID] = (entry.th32ParentProcessID, entry.szExeFile)
                ok = Process32NextW(snap, ctypes.byref(entry))
        finally:
            CloseHandle(snap)
    out: dict[int, str] = {}
    pid = os.getpid()
    seen = set()
    while pid in table and pid not in seen:
        seen.add(pid)
        parent, _exe = table[pid]
        if parent not in table:
            break
        pexe = table[parent][1]
        if pexe.lower() in _STOP_ANCESTORS:
            break
        out[parent] = pexe
        pid = parent
    return out


def last_input_tick() -> int:
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    GetLastInputInfo(ctypes.byref(info))
    return info.dwTime
