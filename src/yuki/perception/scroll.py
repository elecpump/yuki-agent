import ctypes
import threading
import time
from ctypes import wintypes
from typing import Callable

from yuki.logger import get_logger

logger = get_logger("yuki.perception.scroll")

WM_INPUT = 0x00FF
WM_TIMER = 0x0113
WM_QUIT = 0x0012
VK_PRIOR = 0x21
VK_NEXT = 0x22
RID_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x100
RIDEV_REMOVE = 1
WHEEL_FLAGS = 0x0400 | 0x0800


class _Device(ctypes.Structure):
    _fields_ = [
        ("page", wintypes.USHORT),
        ("usage", wintypes.USHORT),
        ("flags", wintypes.DWORD),
        ("target", wintypes.HWND),
    ]


class _Header(ctypes.Structure):
    _fields_ = [
        ("kind", wintypes.DWORD),
        ("size", wintypes.DWORD),
        ("device", wintypes.HANDLE),
        ("param", wintypes.WPARAM),
    ]


class _Mouse(ctypes.Structure):
    # RAWMOUSE button union starts at offset 4, aligned to ULONG.
    _fields_ = [
        ("flags", wintypes.ULONG),
        ("buttons", wintypes.ULONG),
        ("unused", wintypes.ULONG * 4),
    ]


class _Packet(ctypes.Structure):
    _fields_ = [("header", _Header), ("mouse", _Mouse)]


class _UnavailableApi:
    def __init__(self, name: str) -> None:
        self.name = name

    def __call__(self, *args, **kwargs):
        raise RuntimeError(f"win32 API {self.name} unavailable on this platform")


class _UnavailableWin32:
    def __getattr__(self, name: str):
        api = _UnavailableApi(name)
        setattr(self, name, api)
        return api


try:
    _user32 = ctypes.windll.user32
    _kernel32 = getattr(ctypes.windll, "kernel32")
except (AttributeError, OSError):
    _user32 = _UnavailableWin32()
    _kernel32 = _UnavailableWin32()
_user32.GetRawInputData.restype = wintypes.UINT
_user32.GetRawInputData.argtypes = [
    wintypes.HANDLE, wintypes.UINT, ctypes.POINTER(_Packet),
    ctypes.POINTER(wintypes.UINT), wintypes.UINT,
]
_user32.RegisterRawInputDevices.argtypes = [
    ctypes.POINTER(_Device), wintypes.UINT, wintypes.UINT,
]
_user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
_user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
]


def _wheel_event(handle: int) -> bool:
    packet = _Packet()
    size = wintypes.UINT(ctypes.sizeof(packet))
    count = _user32.GetRawInputData(
        handle, RID_INPUT, ctypes.byref(packet), ctypes.byref(size), ctypes.sizeof(_Header)
    )
    return (
        count == ctypes.sizeof(packet)
        and packet.header.kind == 0
        and bool(packet.mouse.buttons & WHEEL_FLAGS)
    )


class _ScrollHookState:
    on_scroll: Callable[[], None] | None = None
    thread: threading.Thread | None = None
    thread_id: int | None = None


_state = _ScrollHookState()


class ScrollHook:
    """Observe wheel notifications asynchronously, never intercept desktop input."""

    def __init__(self, on_scroll: Callable[[], None], logger=None) -> None:
        self._on_scroll = on_scroll
        self._running = False

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        _state.on_scroll = self._on_scroll
        _state.thread = threading.Thread(target=self._run_hooks, name="yuki-scroll", daemon=True)
        _state.thread.start()

    def _run_hooks(self) -> None:
        import win32gui

        # A message-only window receives copies of mouse events even when Yuki
        # is in the background. Only wheel flags are inspected.
        hwnd = win32gui.CreateWindowEx(0, "STATIC", "", 0, 0, 0, 0, 0, -3, 0, 0, None)
        device = _Device(1, 2, RIDEV_INPUTSINK, hwnd)
        registered = _user32.RegisterRawInputDevices(ctypes.byref(device), 1, ctypes.sizeof(device))
        try:
            if not registered:
                logger.warning("mouse wheel notification registration failed")
            _user32.SetTimer(hwnd, 1, 50, None)
            _state.thread_id = _kernel32.GetCurrentThreadId()
            msg = wintypes.MSG()
            while self._running and _user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_INPUT and _wheel_event(msg.lParam):
                    self._on_scroll()
                elif msg.message == WM_TIMER and any(
                    _user32.GetAsyncKeyState(key) & 0x8000 for key in (VK_PRIOR, VK_NEXT)
                ):
                    self._on_scroll()
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            _user32.KillTimer(hwnd, 1)
            if registered:
                remove = _Device(1, 2, RIDEV_REMOVE, None)
                _user32.RegisterRawInputDevices(ctypes.byref(remove), 1, ctypes.sizeof(remove))
            win32gui.DestroyWindow(hwnd)

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        thread = _state.thread
        thread_id = _state.thread_id
        if thread_id is not None:
            _user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        _state.on_scroll = None
        _state.thread = None
        _state.thread_id = None


class ScrollIdleDetector:
    """滚动静止检测：300ms 内无滚动活动即为静止（纯逻辑，可注入时钟）。"""

    def __init__(
        self,
        idle_ms: int = 300,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._idle_ms = idle_ms
        self._clock = clock
        self.last_activity: float | None = None

    def on_scroll_activity(self) -> None:
        self.last_activity = self._clock()

    def is_idle(self, now: float | None = None) -> bool:
        now = now if now is not None else self._clock()
        if self.last_activity is None:
            return True
        return now - self.last_activity >= self._idle_ms / 1000.0
