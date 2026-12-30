"""Zero-dependency Windows system tray & autostart helpers for via54dl."""

from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import os
import sys
import threading
from typing import Callable, Optional

RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEFAULT_APP_NAME = "via54Download"


def default_autostart_command() -> str:
    """Build the default Windows Run registry command to launch in background."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}" --background'
    exe = sys.executable
    if os.name == "nt":
        candidate = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.isfile(candidate):
            exe = candidate
    return f'"{exe}" -m via54dl.gui --background'


def is_autostart_enabled(app_name: str = DEFAULT_APP_NAME) -> bool:
    """Return True if HKCU Run contains an entry for app_name."""
    if os.name != "nt":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, app_name)
            return bool(str(val or "").strip())
    except OSError:
        return False


def set_autostart(enabled: bool, command: Optional[str] = None,
                  app_name: str = DEFAULT_APP_NAME) -> bool:
    """Enable or disable HKCU Run autostart entry. Returns resulting enabled state."""
    if os.name != "nt":
        return False
    import winreg
    if enabled:
        cmd = command or default_autostart_command()
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key, app_name, 0, winreg.REG_SZ, cmd)
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY_PATH, 0, winreg.KEY_WRITE) as key:
            winreg.DeleteValue(key, app_name)
    except FileNotFoundError as exc:
        _dl_logger.debug("ignored: %s", exc)
    return False


IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010


def _find_bundled_ico() -> Optional[str]:
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "via54dl", "assets", "via54Download.ico"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "via54Download.ico"))
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    ULONG_PTR = ctypes.c_size_t

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_COMMAND = 0x0111
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_APP = 0x8000
    WM_TRAYICON = WM_APP + 1

    NIN_BALLOONUSERCLICK = 0x0405

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002

    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIF_INFO = 0x00000010

    NIIF_INFO = 0x00000001

    IDI_APPLICATION = 32512
    MF_STRING = 0x00000000
    MF_SEPARATOR = 0x00000800
    TPM_RIGHTBUTTON = 0x0002
    TPM_RETURNCMD = 0x0100
    TPM_NONOTIFY = 0x0080

    ID_SHOW = 1001
    ID_NEW_TASK = 1002
    ID_QUIT = 1003

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ULONG_PTR, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, wintypes.HWND, wintypes.LPVOID,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    shell32.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT]
    shell32.ExtractIconW.restype = wintypes.HICON
    user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = wintypes.HICON


class WindowsTrayIcon:
    """Zero-dependency Windows notification area icon + context menu."""

    def __init__(
        self,
        tooltip: str = "via54Download",
        on_show: Optional[Callable[[], None]] = None,
        on_new: Optional[Callable[[], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
    ) -> None:
        self._tooltip = tooltip[:127]
        self._on_show = on_show
        self._on_new = on_new
        self._on_quit = on_quit
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._stopped = False
        self._thread: Optional[threading.Thread] = None
        self._hwnd: Optional[int] = None
        self._hicon: Optional[int] = None
        self._wnd_proc_ref = None
        self._wm_taskbar_created = 0

    def start(self) -> bool:
        if os.name != "nt" or os.environ.get("VIA54_DISABLE_TRAY") == "1":
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stopped = False
        self._ready.clear()
        self._thread = threading.Thread(target=self._run, name="via54dl-tray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd is not None

    def stop(self) -> None:
        self._stopped = True
        hwnd = self._hwnd
        if os.name == "nt" and hwnd:
            with self._lock:
                self._remove_icon(hwnd)
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._hwnd = None

    def set_tooltip(self, text: str) -> None:
        self._tooltip = (text or "via54Download")[:127]
        hwnd = self._hwnd
        if os.name != "nt" or not hwnd or self._stopped:
            return
        with self._lock:
            nid = self._base_nid(hwnd, NIF_TIP)
            nid.szTip = self._tooltip
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def notify(self, title: str, message: str) -> None:
        hwnd = self._hwnd
        if os.name != "nt" or not hwnd or self._stopped:
            return
        with self._lock:
            nid = self._base_nid(hwnd, NIF_INFO)
            nid.szInfoTitle = (title or "via54Download")[:63]
            nid.szInfo = (message or "")[:255]
            nid.dwInfoFlags = NIIF_INFO
            shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid))

    def _base_nid(self, hwnd: int, flags: int) -> "NOTIFYICONDATAW":
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = flags
        return nid

    def _add_icon(self, hwnd: int) -> None:
        nid = self._base_nid(hwnd, NIF_MESSAGE | NIF_ICON | NIF_TIP)
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = self._tooltip
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

    def _remove_icon(self, hwnd: int) -> None:
        nid = self._base_nid(hwnd, 0)
        try:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _invoke(self, cb: Optional[Callable[[], None]]) -> None:
        if cb is not None:
            try:
                cb()
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _show_menu(self, hwnd: int) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            user32.AppendMenuW(menu, MF_STRING, ID_SHOW, "打开主窗口")
            user32.AppendMenuW(menu, MF_STRING, ID_NEW_TASK, "新建下载")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, ID_QUIT, "退出程序")
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenu(
                menu,
                TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x, pt.y, 0, hwnd, None,
            )
            if cmd == ID_SHOW:
                self._invoke(self._on_show)
            elif cmd == ID_NEW_TASK:
                self._invoke(self._on_new)
            elif cmd == ID_QUIT:
                self._invoke(self._on_quit)
        finally:
            user32.DestroyMenu(menu)

    def _run(self) -> None:
        hinst = kernel32.GetModuleHandleW(None)
        class_name = f"via54dlTrayWindow_{os.getpid()}_{id(self)}"
        self._wm_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        hicon = None
        ico_file = _find_bundled_ico()
        if ico_file:
            loaded = user32.LoadImageW(None, ico_file, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
            if loaded:
                hicon = loaded
        if not hicon and getattr(sys, "frozen", False):
            extracted = shell32.ExtractIconW(hinst, sys.executable, 0)
            if extracted and extracted not in (0, 1):
                hicon = extracted
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.cast(IDI_APPLICATION, wintypes.LPCWSTR))
        self._hicon = hicon

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == self._wm_taskbar_created and self._wm_taskbar_created != 0:
                with self._lock:
                    self._add_icon(hwnd)
                return 0
            if msg == WM_TRAYICON:
                event = lparam & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_BALLOONUSERCLICK):
                    self._invoke(self._on_show)
                elif event == WM_RBUTTONUP:
                    self._show_menu(hwnd)
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == ID_SHOW:
                    self._invoke(self._on_show)
                elif cmd == ID_NEW_TASK:
                    self._invoke(self._on_new)
                elif cmd == ID_QUIT:
                    self._invoke(self._on_quit)
                return 0
            if msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wnd_proc_ref = WNDPROC(wnd_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wnd_proc_ref
        wc.hInstance = hinst
        wc.hIcon = hicon
        wc.lpszClassName = class_name

        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            self._ready.set()
            return

        hwnd = user32.CreateWindowExW(
            0, class_name, "via54dlTray", 0,
            0, 0, 0, 0, None, None, hinst, None,
        )
        if not hwnd:
            user32.UnregisterClassW(class_name, hinst)
            self._ready.set()
            return

        self._hwnd = hwnd
        with self._lock:
            self._add_icon(hwnd)
        self._ready.set()

        msg = wintypes.MSG()
        while not self._stopped and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        with self._lock:
            self._remove_icon(hwnd)
        self._hwnd = None
        try:
            user32.UnregisterClassW(class_name, hinst)
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
