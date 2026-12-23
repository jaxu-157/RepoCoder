"""Native Win32 input and foreground-window capture, using physical pixels."""

import ctypes as c
import time
import secrets
from contextlib import contextmanager
from ctypes import wintypes as w

user = c.WinDLL("user32", use_last_error=True)
user.GetForegroundWindow.restype = w.HWND
user.SetThreadDpiAwarenessContext.restype = c.c_void_p
user.SetThreadDpiAwarenessContext.argtypes = [c.c_void_p]
user.GetAsyncKeyState.restype = c.c_short
user.MapVirtualKeyW.argtypes = [w.UINT, w.UINT]
user.MapVirtualKeyW.restype = w.UINT


class Mouse(c.Structure):
    _fields_ = [
        ("x", w.LONG),
        ("y", w.LONG),
        ("data", w.DWORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", c.c_size_t),
    ]


class Key(c.Structure):
    _fields_ = [
        ("vk", w.WORD),
        ("scan", w.WORD),
        ("flags", w.DWORD),
        ("time", w.DWORD),
        ("extra", c.c_size_t),
    ]


class Payload(c.Union):
    _fields_ = [("mouse", Mouse), ("key", Key)]


class Input(c.Structure):
    _fields_ = [("kind", w.DWORD), ("payload", Payload)]


KEYS = {
    "ctrl": 17,
    "shift": 16,
    "alt": 18,
    "enter": 13,
    "tab": 9,
    "space": 32,
    "esc": 27,
    "backspace": 8,
    "delete": 46,
    "left": 37,
    "up": 38,
    "right": 39,
    "down": 40,
    "home": 36,
    "end": 35,
    "pageup": 33,
    "pagedown": 34,
    "win": 91,
    **{f"f{i}": 111 + i for i in range(1, 13)},
}


def keycode(name):
    name = name.lower()
    if len(name) == 1 and name.isascii() and name.isalnum():
        return ord(name.upper())
    if name not in KEYS:
        raise ValueError("未知按键，请使用字母、数字或标准键名")
    return KEYS[name]


# SendInput propagates dwExtraInfo to both low-level input hooks.
INPUT_TAG = secrets.randbits(31) or 1


def emit(event):
    if event.kind == 1:
        event.payload.key.extra = INPUT_TAG
    else:
        event.payload.mouse.extra = INPUT_TAG
    if user.SendInput(1, c.byref(event), c.sizeof(Input)) != 1:
        raise OSError("系统未接受模拟输入，检查窗口权限")


def keyboard(vk, up=False, unit=0):
    scan = unit if unit else (user.MapVirtualKeyW(vk, 0) & 0xFF)
    flags = 4 if unit else 1 if vk in (33, 34, 35, 36, 37, 38, 39, 40, 46, 91) else 0
    emit(Input(1, Payload(key=Key(vk, scan, flags | (2 if up else 0)))))


def mouse(flags, x=0, y=0, data=0):
    emit(Input(0, Payload(mouse=Mouse(x, y, data, flags))))


def emergency():
    return all(user.GetAsyncKeyState(k) & 0x8000 for k in (17, 18, 123))


def foreground():
    return user.GetForegroundWindow() or 0


def identity(hwnd):
    buf = c.create_unicode_buffer(160)
    pid = w.DWORD()
    user.GetWindowThreadProcessId(w.HWND(hwnd), c.byref(pid))
    user.GetClassNameW(w.HWND(hwnd), buf, len(buf))
    return pid.value, buf.value


def dpi(hwnd):
    return user.GetDpiForWindow(w.HWND(hwnd))


def title(hwnd):
    buf = c.create_unicode_buffer(512)
    user.GetWindowTextW(w.HWND(hwnd), buf, len(buf))
    return buf.value


def windows():
    from . import indicator

    skip = indicator.active_hwnd()
    found = []

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(hwnd, _):
        if skip and hwnd == skip:
            return True
        h = w.HWND(hwnd)
        if user.IsWindowVisible(h):
            buf = c.create_unicode_buffer(350)
            if user.GetWindowTextW(h, buf, len(buf)):
                found.append(
                    {"id": hwnd, "title": buf.value, "active": hwnd == foreground()}
                )
        return True

    user.EnumWindows(collect, 0)
    return found[:100]


def find_workbench():
    for item in windows():
        if "repocoder 工作台" in item["title"].lower():
            return int(item["id"])
    return 0


def _wait_foreground(hwnd, seconds):
    until = time.monotonic() + seconds
    while foreground() != hwnd and time.monotonic() < until:
        time.sleep(0.03)
    return foreground() == hwnd


def focus(hwnd, mode):
    h = w.HWND(hwnd)
    if not user.IsWindow(h):
        raise ValueError("窗口不存在")
    if mode == "minimize":
        user.ShowWindow(h, 6)
        return
    if mode == "maximize":
        user.ShowWindow(h, 3)
    elif user.IsIconic(h) or mode == "restore":
        user.ShowWindow(h, 9)
    user.SetForegroundWindow(h)
    if _wait_foreground(hwnd, 0.35):
        return
    # Local auto-recovery for Windows foreground lock: briefly attach thread input queues.
    kernel = c.WinDLL("kernel32", use_last_error=True)
    cur_tid = kernel.GetCurrentThreadId()
    fg = foreground()
    fg_tid = user.GetWindowThreadProcessId(w.HWND(fg), None) if fg else 0
    tgt_tid = user.GetWindowThreadProcessId(h, None)
    attached = []
    try:
        for tid in dict.fromkeys(t for t in (fg_tid, tgt_tid) if t and t != cur_tid):
            if user.AttachThreadInput(cur_tid, tid, True):
                attached.append(tid)
        if user.IsIconic(h):
            user.ShowWindow(h, 9)
        else:
            user.ShowWindow(h, 5)
        user.BringWindowToTop(h)
        user.SetForegroundWindow(h)
    finally:
        for tid in reversed(attached):
            user.AttachThreadInput(cur_tid, tid, False)
    if _wait_foreground(hwnd, 0.5):
        return
    # Last-resort local retry with AllowSetForegroundWindow(-1) before failing.
    user.AllowSetForegroundWindow(w.DWORD(0xFFFFFFFF))
    user.ShowWindow(h, 9 if user.IsIconic(h) else 5)
    user.BringWindowToTop(h)
    user.SetForegroundWindow(h)
    if _wait_foreground(hwnd, 0.35):
        return
    raise RuntimeError("未能切换前台窗口，请先手动聚焦")


def bounds(hwnd):
    if not hwnd or foreground() != hwnd or user.IsIconic(w.HWND(hwnd)):
        raise RuntimeError("前台窗口已改变，请重新观察")
    rect = w.RECT()
    if not user.GetWindowRect(w.HWND(hwnd), c.byref(rect)):
        raise OSError("窗口尺寸不可用")
    x, y, width, height = [user.GetSystemMetrics(i) for i in (76, 77, 78, 79)]
    return (
        max(x, rect.left),
        max(y, rect.top),
        min(x + width, rect.right),
        min(y + height, rect.bottom),
    )


def capture(box):
    from PIL import ImageGrab

    return ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")


def move(x, y):
    left, top, width, height = (user.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    if not (left <= x < left + width and top <= y < top + height):
        raise RuntimeError("坐标已移出桌面，请重新观察")
    # Absolute virtual-desktop pixel centers. Tag moves just like button events.
    mouse(0xC001, int((x-left+.5)*65536/width), int((y-top+.5)*65536/height))


def confirm_pointer(x, y):
    point = w.POINT()
    if not user.GetCursorPos(c.byref(point)) or (point.x, point.y) != (x, y):
        raise RuntimeError("光标偏离目标，取消点击并重新观察")


@contextmanager
def source(box):
    """Allocate GDI resources once on the capture thread."""
    import logging
    import os

    from PIL import Image

    backend = os.getenv("REPOCODER_CAPTURE_BACKEND", "mss").strip().lower()
    if backend not in ("mss", "pillow", "dxgi", "winrt", "auto"):
        raise ValueError("未知桌面采集后端")
    if backend == "pillow":
        yield lambda: capture(box)
        return
    camera = None
    if (
        backend in ("auto", "dxgi", "winrt")
        and min(box[:2]) >= 0
        and box[2] <= user.GetSystemMetrics(0)
        and box[3] <= user.GetSystemMetrics(1)
    ):
        try:
            import dxcam

            camera = dxcam.create(
                output_idx=None,
                backend="dxgi" if backend == "auto" else backend,
                output_color="RGB",
            )
        except Exception as exc:  # noqa: BLE001 - optional native backends raise COM or driver errors
            logging.getLogger(__name__).info("切换到 MSS: %s", type(exc).__name__)

    try:
        from mss import MSS

        grabber = MSS()
    except (ImportError, OSError, RuntimeError):
        if camera:
            camera.release()
        yield lambda: capture(box)
        return
    with grabber:

        def grab():
            nonlocal camera
            if camera is not None:
                try:
                    data = camera.grab(region=box, new_frame_only=True)
                    if data is not None:
                        return Image.fromarray(data)
                except Exception as exc:  # noqa: BLE001 - a lost capture device falls back to MSS
                    logging.getLogger(__name__).info(
                        "采集后端失效，使用 MSS: %s", type(exc).__name__
                    )
                    camera.release()
                    camera = None
            data = grabber.grab(box)
            return Image.frombytes("RGB", data.size, data.bgra, "raw", "BGRX")

        try:
            yield grab
        finally:
            if camera is not None:
                camera.release()


class MouseEvent(c.Structure):
    _fields_ = [("pt", w.POINT), ("data", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


class KeyEvent(c.Structure):
    _fields_ = [("vk", w.DWORD), ("scan", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", c.c_size_t)]


@contextmanager
def physical_input():
    """Observe only while the desktop lease is held. Never suppress user input."""
    from app.computer.takeover import Intent
    intent = Intent()
    proc = c.WINFUNCTYPE(c.c_ssize_t, c.c_int, w.WPARAM, w.LPARAM)
    install = user.SetWindowsHookExW
    install.restype = w.HANDLE
    install.argtypes = [c.c_int, proc, w.HINSTANCE, w.DWORD]
    forward = user.CallNextHookEx
    forward.restype = c.c_ssize_t
    forward.argtypes = [w.HANDLE, c.c_int, w.WPARAM, w.LPARAM]
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.GetModuleHandleW.restype = w.HMODULE
    module = kernel.GetModuleHandleW(None)
    failure = []

    @proc
    def observe(code, message, address):
        if code == 0:
            try:
                if message in (0x100, 0x101, 0x104, 0x105):
                    key = KeyEvent.from_address(address)
                    intent.keyboard(escape=key.vk == 27, down=message in (0x100, 0x104),
                                    own=bool(key.flags & 16) and key.extra == INPUT_TAG)
                else:
                    event = MouseEvent.from_address(address)
                    intent.mouse((event.pt.x, event.pt.y), move=message == 0x200,
                                 own=bool(event.flags & 1) and event.extra == INPUT_TAG)
            except Exception:
                failure.append(True)
        return forward(None, code, message, address)

    def activity():
        msg = w.MSG()
        while user.PeekMessageW(c.byref(msg), None, 0, 0, 1):
            user.DispatchMessageW(c.byref(msg))
        if failure:
            raise RuntimeError("接管监听异常")
        return intent.poll()

    activity.intent = intent
    handles = []
    previous = user.SetThreadDpiAwarenessContext(-4)
    try:
        point = w.POINT()
        if user.GetCursorPos(c.byref(point)):
            intent.anchor = (point.x, point.y)
        for kind in (14, 13):  # WH_MOUSE_LL, WH_KEYBOARD_LL
            handle = install(kind, observe, module, 0)
            if not handle:
                raise c.WinError(c.get_last_error())
            handles.append(handle)
        yield activity
    finally:
        for handle in reversed(handles):
            user.UnhookWindowsHookEx(w.HANDLE(handle))
        if previous:
            user.SetThreadDpiAwarenessContext(previous)


def owned_menu(hwnd, popup):
    if not popup or not user.IsWindowVisible(w.HWND(popup)):
        return False
    pid, kind = identity(popup)
    if not pid or pid != identity(hwnd)[0] or kind not in {
        "#32768", "Microsoft.UI.Content.PopupWindowSiteBridge",
        "Xaml_WindowedPopupClass", "Windows.UI.Core.CoreWindow.Popup"
    }:
        return False
    user.GetWindow.restype = w.HWND
    for _ in range(8):
        popup = user.GetWindow(w.HWND(popup), 4)  # GW_OWNER
        if not popup or identity(popup)[0] != pid:
            return False
        if popup == hwnd:
            return True
    return False


def menus(hwnd):
    found = []
    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def collect(other, _):
        if other != hwnd and owned_menu(hwnd,other):
            rect = w.RECT()
            if user.GetWindowRect(w.HWND(other),c.byref(rect)):
                found.append((other,rect.left,rect.top,rect.right,rect.bottom))
        return True
    user.EnumWindows(collect,0)
    return found


def hit(hwnd, x, y):
    user.WindowFromPoint.restype = w.HWND
    user.GetAncestor.restype = w.HWND
    target = user.WindowFromPoint(w.POINT(x, y))
    top = user.GetAncestor(w.HWND(target), 2) if target else None
    if top != hwnd and not owned_menu(hwnd, top):
        same = bool(top and identity(top)[0]==identity(hwnd)[0])
        why = "同进程未确认的浮层" if same else "其他进程窗口或目标消失"
        raise RuntimeError(f"目标被其他窗口遮挡（{why}），重新观察前台及弹窗，勿重试旧坐标")
    return top


def request_close(hwnd, expected):
    """WM_CLOSE lets the application display its normal save prompt."""
    if foreground() != hwnd or identity(hwnd) != expected:
        raise RuntimeError("窗口身份已改变，取消关闭")
    if not user.PostMessageW(w.HWND(hwnd), 0x0010, 0, 0):
        raise c.WinError(c.get_last_error())
