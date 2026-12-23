"""Capture-excluded, click-through Win32 status indicator for Computer Use."""

from __future__ import annotations

import ctypes as c
import os
import threading
from ctypes import wintypes as w

WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

LWA_ALPHA = 0x00000002
WDA_EXCLUDEFROMCAPTURE = 0x00000011

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_ERASEBKGND = 0x0014
WM_APP_UPDATE = 0x8001

DT_LEFT = 0x00000000
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
DT_END_ELLIPSIS = 0x00008000
TRANSPARENT = 1
SM_CXSCREEN = 0

RUNNING_TEXT = "RepoCoder 运行中 · Esc 暂停 · 双击 Esc 急停"
PAUSED_TEXT = "RepoCoder 已暂停 · 回工作台继续或终止"

_STATE_LOCK = threading.Lock()
_ACTIVE_HWND = 0
_CLASS_NAME = "RepoCoderDesktopIndicator"
_CLASS_REGISTERED = False
_WNDPROC_REF = None
_INSTANCES: dict[int, "Indicator"] = {}


def active_hwnd() -> int:
    with _STATE_LOCK:
        return _ACTIVE_HWND


def _set_active_hwnd(hwnd: int) -> None:
    global _ACTIVE_HWND
    with _STATE_LOCK:
        _ACTIVE_HWND = int(hwnd or 0)


def _rgb(r: int, g: int, b: int) -> int:
    return (b << 16) | (g << 8) | r


class _WNDCLASSW(c.Structure):
    _fields_ = [
        ("style", w.UINT),
        ("lpfnWndProc", c.c_void_p),
        ("cbClsExtra", c.c_int),
        ("cbWndExtra", c.c_int),
        ("hInstance", w.HINSTANCE),
        ("hIcon", w.HICON),
        ("hCursor", w.HANDLE),
        ("hbrBackground", w.HBRUSH),
        ("lpszMenuName", w.LPCWSTR),
        ("lpszClassName", w.LPCWSTR),
    ]


class _PAINTSTRUCT(c.Structure):
    _fields_ = [
        ("hdc", w.HDC),
        ("fErase", w.BOOL),
        ("rcPaint", w.RECT),
        ("fRestore", w.BOOL),
        ("fIncUpdate", w.BOOL),
        ("rgbReserved", w.BYTE * 32),
    ]


if os.name == "nt":
    _user32 = c.WinDLL("user32", use_last_error=True)
    _gdi32 = c.WinDLL("gdi32", use_last_error=True)
    _kernel32 = c.WinDLL("kernel32", use_last_error=True)

    _LRESULT = c.c_ssize_t
    _WNDPROCTYPE = c.WINFUNCTYPE(_LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

    _user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.RegisterClassW.argtypes = [c.POINTER(_WNDCLASSW)]
    _user32.RegisterClassW.restype = w.ATOM
    _user32.CreateWindowExW.argtypes = [
        w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
        c.c_int, c.c_int, c.c_int, c.c_int,
        w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID,
    ]
    _user32.CreateWindowExW.restype = w.HWND
    _user32.SetWindowDisplayAffinity.argtypes = [w.HWND, w.DWORD]
    _user32.SetWindowDisplayAffinity.restype = w.BOOL
    _user32.SetLayeredWindowAttributes.argtypes = [w.HWND, w.COLORREF, w.BYTE, w.DWORD]
    _user32.SetLayeredWindowAttributes.restype = w.BOOL
    _user32.ShowWindow.argtypes = [w.HWND, c.c_int]
    _user32.ShowWindow.restype = w.BOOL
    _user32.UpdateWindow.argtypes = [w.HWND]
    _user32.UpdateWindow.restype = w.BOOL
    _user32.InvalidateRect.argtypes = [w.HWND, c.POINTER(w.RECT), w.BOOL]
    _user32.InvalidateRect.restype = w.BOOL
    _user32.PostMessageW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM]
    _user32.PostMessageW.restype = w.BOOL
    _user32.DestroyWindow.argtypes = [w.HWND]
    _user32.DestroyWindow.restype = w.BOOL
    _user32.GetMessageW.argtypes = [c.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]
    _user32.GetMessageW.restype = w.BOOL
    _user32.TranslateMessage.argtypes = [c.POINTER(w.MSG)]
    _user32.DispatchMessageW.argtypes = [c.POINTER(w.MSG)]
    _user32.PostQuitMessage.argtypes = [c.c_int]
    _user32.BeginPaint.argtypes = [w.HWND, c.POINTER(_PAINTSTRUCT)]
    _user32.BeginPaint.restype = w.HDC
    _user32.EndPaint.argtypes = [w.HWND, c.POINTER(_PAINTSTRUCT)]
    _user32.GetClientRect.argtypes = [w.HWND, c.POINTER(w.RECT)]
    _user32.FillRect.argtypes = [w.HDC, c.POINTER(w.RECT), w.HBRUSH]
    _user32.DrawTextW.argtypes = [w.HDC, w.LPCWSTR, c.c_int, c.POINTER(w.RECT), w.UINT]
    _user32.GetSystemMetrics.argtypes = [c.c_int]
    _user32.GetSystemMetrics.restype = c.c_int

    _gdi32.CreateSolidBrush.argtypes = [w.COLORREF]
    _gdi32.CreateSolidBrush.restype = w.HBRUSH
    _gdi32.CreatePen.argtypes = [c.c_int, c.c_int, w.COLORREF]
    _gdi32.CreatePen.restype = w.HPEN
    _gdi32.SelectObject.argtypes = [w.HDC, w.HGDIOBJ]
    _gdi32.SelectObject.restype = w.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [w.HGDIOBJ]
    _gdi32.SetBkMode.argtypes = [w.HDC, c.c_int]
    _gdi32.SetTextColor.argtypes = [w.HDC, w.COLORREF]
    _gdi32.Ellipse.argtypes = [w.HDC, c.c_int, c.c_int, c.c_int, c.c_int]
    _gdi32.RoundRect.argtypes = [w.HDC, c.c_int, c.c_int, c.c_int, c.c_int, c.c_int, c.c_int]
    _gdi32.CreateFontW.argtypes = [
        c.c_int, c.c_int, c.c_int, c.c_int, c.c_int,
        w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD,
        w.LPCWSTR,
    ]
    _gdi32.CreateFontW.restype = w.HFONT

    _kernel32.GetModuleHandleW.argtypes = [w.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = w.HMODULE


def _paint_indicator(hwnd: int, inst: "Indicator") -> None:
    ps = _PAINTSTRUCT()
    hdc = _user32.BeginPaint(hwnd, c.byref(ps))
    if not hdc:
        return
    try:
        rect = w.RECT()
        _user32.GetClientRect(hwnd, c.byref(rect))
        state, text = inst.snapshot()
        paused = state == "paused"
        bg_color = _rgb(66, 38, 12) if paused else _rgb(20, 26, 38)
        border_color = _rgb(217, 119, 6) if paused else _rgb(56, 189, 248)
        dot_color = _rgb(251, 191, 36) if paused else _rgb(56, 189, 248)
        text_color = _rgb(248, 250, 252)

        bg_brush = _gdi32.CreateSolidBrush(bg_color)
        border_pen = _gdi32.CreatePen(0, 1, border_color)
        old_brush = _gdi32.SelectObject(hdc, bg_brush)
        old_pen = _gdi32.SelectObject(hdc, border_pen)
        _gdi32.RoundRect(hdc, 0, 0, rect.right, rect.bottom, 10, 10)
        _gdi32.SelectObject(hdc, old_brush)
        _gdi32.SelectObject(hdc, old_pen)
        _gdi32.DeleteObject(bg_brush)
        _gdi32.DeleteObject(border_pen)

        dot_brush = _gdi32.CreateSolidBrush(dot_color)
        dot_pen = _gdi32.CreatePen(0, 1, dot_color)
        old_brush = _gdi32.SelectObject(hdc, dot_brush)
        old_pen = _gdi32.SelectObject(hdc, dot_pen)
        cy = rect.bottom // 2
        _gdi32.Ellipse(hdc, 12, cy - 4, 20, cy + 4)
        _gdi32.SelectObject(hdc, old_brush)
        _gdi32.SelectObject(hdc, old_pen)
        _gdi32.DeleteObject(dot_brush)
        _gdi32.DeleteObject(dot_pen)

        font = _gdi32.CreateFontW(
            -13, 0, 0, 0, 600, 0, 0, 0, 1, 0, 0, 5, 0, "Microsoft YaHei UI"
        )
        old_font = _gdi32.SelectObject(hdc, font) if font else None
        _gdi32.SetBkMode(hdc, TRANSPARENT)
        _gdi32.SetTextColor(hdc, text_color)
        text_rect = w.RECT(28, 0, rect.right - 12, rect.bottom)
        _user32.DrawTextW(hdc, text, -1, c.byref(text_rect), DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS)
        if old_font:
            _gdi32.SelectObject(hdc, old_font)
        if font:
            _gdi32.DeleteObject(font)
    finally:
        _user32.EndPaint(hwnd, c.byref(ps))


def _wnd_proc(hwnd, msg, wparam, lparam):
    inst = _INSTANCES.get(int(hwnd))
    if msg == WM_ERASEBKGND:
        return 1
    if msg == WM_PAINT and inst is not None:
        _paint_indicator(hwnd, inst)
        return 0
    if msg == WM_APP_UPDATE and inst is not None:
        state, _ = inst.snapshot()
        if state == "hidden":
            _user32.ShowWindow(hwnd, SW_HIDE)
        else:
            _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            _user32.InvalidateRect(hwnd, None, False)
            _user32.UpdateWindow(hwnd)
        return 0
    if msg == WM_CLOSE:
        _user32.DestroyWindow(hwnd)
        return 0
    if msg == WM_DESTROY:
        _INSTANCES.pop(int(hwnd), None)
        if active_hwnd() == int(hwnd):
            _set_active_hwnd(0)
        _user32.PostQuitMessage(0)
        return 0
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _ensure_class() -> bool:
    global _CLASS_REGISTERED, _WNDPROC_REF
    with _STATE_LOCK:
        if _CLASS_REGISTERED:
            return True
        _WNDPROC_REF = _WNDPROCTYPE(_wnd_proc)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = c.cast(_WNDPROC_REF, c.c_void_p).value
        wc.hInstance = _kernel32.GetModuleHandleW(None)
        wc.lpszClassName = _CLASS_NAME
        atom = _user32.RegisterClassW(c.byref(wc))
        if atom or c.get_last_error() == 1410:  # ERROR_CLASS_ALREADY_EXISTS
            _CLASS_REGISTERED = True
            return True
        return False


class Indicator:
    """Capture-excluded top-center status bar for Computer Use."""

    def __init__(self, enabled: bool | None = None):
        if enabled is None:
            enabled = os.name == "nt" and os.getenv("REPOCODER_DESKTOP_INDICATOR", "1") != "0"
        self.enabled = bool(enabled) and os.name == "nt"
        self._lock = threading.Lock()
        self._state = "running"
        self._text = RUNNING_TEXT
        self._hwnd = 0
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self.supported = False

    def snapshot(self) -> tuple[str, str]:
        with self._lock:
            return self._state, self._text

    def start(self, state: str = "running", text: str | None = None) -> bool:
        if not self.enabled:
            return False
        self._set_state(state, text)
        if self._thread and self._thread.is_alive():
            self.update(state, text)
            return self.supported
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="desktop-indicator", daemon=True)
        self._thread.start()
        self._ready.wait(0.8)
        return self.supported

    def _set_state(self, state: str, text: str | None = None) -> None:
        with self._lock:
            self._state = state
            if text is not None:
                self._text = text
            elif state == "paused":
                self._text = PAUSED_TEXT
            else:
                self._text = RUNNING_TEXT

    def update(self, state: str, text: str | None = None) -> None:
        self._set_state(state, text)
        hwnd = self._hwnd
        if hwnd and os.name == "nt":
            _user32.PostMessageW(hwnd, WM_APP_UPDATE, 0, 0)

    def close(self) -> None:
        hwnd = self._hwnd
        self._hwnd = 0
        if hwnd and os.name == "nt":
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(1.0)
        self._thread = None
        self.supported = False

    def _run(self) -> None:
        hwnd = 0
        try:
            if not _ensure_class():
                return
            screen_w = _user32.GetSystemMetrics(SM_CXSCREEN) or 1920
            width = min(400, max(300, screen_w - 40))
            height = 30
            x = max(0, (screen_w - width) // 2)
            y = 8
            ex_style = (
                WS_EX_TOPMOST
                | WS_EX_TOOLWINDOW
                | WS_EX_LAYERED
                | WS_EX_TRANSPARENT
                | WS_EX_NOACTIVATE
            )
            hinst = _kernel32.GetModuleHandleW(None)
            hwnd = _user32.CreateWindowExW(
                ex_style, _CLASS_NAME, "RepoCoder Desktop Status", WS_POPUP,
                x, y, width, height, None, None, hinst, None,
            )
            if not hwnd:
                return
            # Mandatory: exclude from all screen captures/OCR/vision; abort if unsupported.
            if not _user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE):
                _user32.DestroyWindow(hwnd)
                hwnd = 0
                return
            _user32.SetLayeredWindowAttributes(hwnd, 0, 232, LWA_ALPHA)
            self._hwnd = int(hwnd)
            _INSTANCES[int(hwnd)] = self
            _set_active_hwnd(int(hwnd))
            self.supported = True
            state, _ = self.snapshot()
            if state != "hidden":
                _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                _user32.UpdateWindow(hwnd)
        except Exception:
            if hwnd:
                try:
                    _user32.DestroyWindow(hwnd)
                except Exception:
                    pass
            return
        finally:
            self._ready.set()

        msg = w.MSG()
        while _user32.GetMessageW(c.byref(msg), None, 0, 0) > 0:
            _user32.TranslateMessage(c.byref(msg))
            _user32.DispatchMessageW(c.byref(msg))
        self._hwnd = 0
