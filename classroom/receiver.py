"""Windows classroom notification receiver."""

from __future__ import annotations

from base64 import b64encode
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import logging
import math
import msvcrt
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


POLL_SECONDS = 5
REQUEST_TIMEOUT = 12
MAX_BACKOFF = 60
ACCESS_RETRY_SECONDS = 120
FROZEN = getattr(sys, "frozen", False)
RESOURCE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else RESOURCE_DIR
CONFIG_FILE = APP_DIR / "config.json"
ICON_FILE = RESOURCE_DIR / "receiver.ico"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
LOGGER = logging.getLogger(__name__)

STARTUP_TASK_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$taskName = 'OfficeToClass-Receiver-' + $identity.User.Value
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$task = $null
try {
    $task = $folder.GetTask($taskName)
} catch {
    if ($_.Exception.GetBaseException().HResult -ne -2147024894) { throw }
}

$arguments = $env:OFFICE_TO_CLASS_STARTUP_ARGUMENTS
$executable = $env:OFFICE_TO_CLASS_STARTUP_EXECUTABLE
switch ($env:OFFICE_TO_CLASS_STARTUP_MODE) {
    'enable' {
        $definition = $scheduler.NewTask(0)
        $definition.RegistrationInfo.Description = 'Start Office to Class Receiver at sign-in.'
        $definition.Principal.UserId = $identity.Name
        $definition.Principal.LogonType = 3 # Interactive token
        $definition.Principal.RunLevel = 0 # Least privilege
        $definition.Settings.ExecutionTimeLimit = 'PT0S'
        $definition.Settings.DisallowStartIfOnBatteries = $false
        $definition.Settings.StopIfGoingOnBatteries = $false
        $definition.Settings.MultipleInstances = 2 # Ignore a new instance
        $trigger = $definition.Triggers.Create(9) # Logon
        $trigger.UserId = $identity.Name
        $action = $definition.Actions.Create(0) # Execute
        $action.Path = $executable
        $action.Arguments = $arguments
        $action.WorkingDirectory = $env:OFFICE_TO_CLASS_STARTUP_DIRECTORY
        $task = $folder.RegisterTaskDefinition($taskName, $definition, 6, $identity.Name, $null, 3, $null)
    }
    'disable' {
        if ($task) { $folder.DeleteTask($taskName, 0) }
        $task = $null
    }
}
if (!$task -or !$task.Enabled) {
    'off'
} else {
    $action = $task.Definition.Actions.Item(1)
    if ($action.Arguments -ine $arguments -or $action.Path -ine $executable) {
        'stale'
    } else {
        'on'
    }
}
"""

INK = "#192230"
MUTED = "#4c5970"
SURFACE = "#ffffff"
BACKGROUND = "#f3f5f8"
BLUE = "#005ecb"
BLUE_HOVER = "#0873e8"
PALE = "#e8eff8"
FONT = "Microsoft YaHei UI"

SPRING = (
    (0.00, 0.00), (0.08, 0.115), (0.16, 0.435), (0.26, 0.78),
    (0.36, 1.022), (0.46, 1.079), (0.57, 1.055), (0.68, 1.021),
    (0.80, 0.997), (0.90, 0.998), (1.00, 1.00),
)

USER32 = ctypes.WinDLL("user32", use_last_error=True)
SHELL32 = ctypes.WinDLL("shell32", use_last_error=True)
KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
POINTER = ctypes.c_void_p
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t
WINDOW_PROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


def win_api(library, name, restype, *argtypes):
    function = getattr(library, name)
    function.restype = restype
    function.argtypes = argtypes
    return function


get_ancestor = win_api(USER32, "GetAncestor", wintypes.HWND, wintypes.HWND, wintypes.UINT)
get_window_rect = win_api(
    USER32, "GetWindowRect", wintypes.BOOL, wintypes.HWND, ctypes.POINTER(wintypes.RECT),
)
set_window_pos = win_api(
    USER32, "SetWindowPos", wintypes.BOOL, wintypes.HWND, wintypes.HWND,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
)
system_parameters = win_api(
    USER32, "SystemParametersInfoW", wintypes.BOOL, wintypes.UINT, wintypes.UINT, POINTER, wintypes.UINT,
)
default_window_proc = win_api(
    USER32, "DefWindowProcW", LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM,
)
load_icon = win_api(USER32, "LoadIconW", wintypes.HICON, wintypes.HINSTANCE, POINTER)
load_image = win_api(
    USER32, "LoadImageW", wintypes.HANDLE, wintypes.HINSTANCE, wintypes.LPCWSTR,
    wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT,
)
destroy_icon = win_api(USER32, "DestroyIcon", wintypes.BOOL, wintypes.HICON)
set_dll_directory = win_api(KERNEL32, "SetDllDirectoryW", wintypes.BOOL, wintypes.LPCWSTR)
register_message = win_api(USER32, "RegisterWindowMessageW", wintypes.UINT, wintypes.LPCWSTR)
set_foreground_window = win_api(USER32, "SetForegroundWindow", wintypes.BOOL, wintypes.HWND)
create_popup_menu = win_api(USER32, "CreatePopupMenu", wintypes.HMENU)
append_menu = win_api(
    USER32, "AppendMenuW", wintypes.BOOL, wintypes.HMENU, wintypes.UINT, WPARAM, wintypes.LPCWSTR,
)
get_cursor_pos = win_api(USER32, "GetCursorPos", wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
track_popup_menu = win_api(
    USER32, "TrackPopupMenu", wintypes.UINT, wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, wintypes.HWND, POINTER,
)
destroy_menu = win_api(USER32, "DestroyMenu", wintypes.BOOL, wintypes.HMENU)
post_message = win_api(USER32, "PostMessageW", wintypes.BOOL, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)


class WindowClass(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WINDOW_PROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class TrayMessage(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", WPARAM), ("lParam", LPARAM), ("time", wintypes.DWORD),
        ("pt", wintypes.POINT), ("lPrivate", wintypes.DWORD),
    ]


module_handle = win_api(KERNEL32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
register_class = win_api(USER32, "RegisterClassW", wintypes.ATOM, ctypes.POINTER(WindowClass))
unregister_class = win_api(USER32, "UnregisterClassW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.HINSTANCE)
create_window = win_api(
    USER32, "CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, POINTER,
)
destroy_window = win_api(USER32, "DestroyWindow", wintypes.BOOL, wintypes.HWND)
get_message = win_api(
    USER32, "GetMessageW", wintypes.BOOL, ctypes.POINTER(TrayMessage),
    wintypes.HWND, wintypes.UINT, wintypes.UINT,
)
translate_message = win_api(USER32, "TranslateMessage", wintypes.BOOL, ctypes.POINTER(TrayMessage))
dispatch_message = win_api(USER32, "DispatchMessageW", LRESULT, ctypes.POINTER(TrayMessage))
post_quit_message = win_api(USER32, "PostQuitMessage", None, ctypes.c_int)


class NotifyIconData(ctypes.Structure):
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
        ("guidItem", ctypes.c_uint32 * 4),
        ("hBalloonIcon", wintypes.HICON),
    ]


notify_icon = win_api(
    SHELL32, "Shell_NotifyIconW", wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(NotifyIconData),
)


def enable_dpi_awareness() -> None:
    try:
        set_awareness = win_api(USER32, "SetProcessDpiAwarenessContext", wintypes.BOOL, POINTER)
    except AttributeError:
        USER32.SetProcessDPIAware()
        return
    context = POINTER(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
    if not set_awareness(context):
        win_api(USER32, "SetThreadDpiAwarenessContext", POINTER, POINTER)(context)


def screen_scale(hwnd=None) -> float:
    try:
        if hwnd:
            dpi = win_api(USER32, "GetDpiForWindow", wintypes.UINT, wintypes.HWND)(hwnd)
        else:
            dpi = win_api(USER32, "GetDpiForSystem", wintypes.UINT)()
    except AttributeError:
        dpi = 96
    return (dpi or 96) / 96


def hwnd_for(window):
    hwnd = window.winfo_id()
    return get_ancestor(hwnd, 2) or hwnd


def window_bounds(window) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    get_window_rect(hwnd_for(window), ctypes.byref(rect))
    return rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top


def primary_work_area(root) -> tuple[int, int, int, int]:
    rect = wintypes.RECT()
    if system_parameters(0x0030, 0, ctypes.byref(rect), 0):
        return rect.left, rect.top, rect.right, rect.bottom
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight()


def motion_enabled() -> bool:
    enabled = wintypes.BOOL(True)
    system_parameters(0x1042, 0, ctypes.byref(enabled), 0)
    return bool(enabled.value)


def spring_value(position: float) -> float:
    for (left, start), (right, end) in zip(SPRING, SPRING[1:]):
        if position <= right:
            return start + (end - start) * (position - left) / (right - left)
    return 1.0


class Animation:
    def __init__(self, widget):
        self.widget = widget
        self.timer = None

    def cancel(self) -> None:
        if self.timer is not None:
            self.widget.after_cancel(self.timer)
            self.timer = None

    def play(self, milliseconds, draw, finish=lambda: None, *, easing=spring_value, fps=60) -> None:
        self.cancel()
        if not motion_enabled():
            draw(1.0)
            finish()
            return
        started = time.perf_counter()
        duration = milliseconds / 1000
        interval = 1 / fps
        next_frame = started

        def schedule():
            nonlocal next_frame
            now = time.perf_counter()
            next_frame += interval
            if next_frame <= now:
                next_frame += (int((now - next_frame) / interval) + 1) * interval
            delay = min(next_frame, started + duration) - now
            self.timer = self.widget.after(max(1, math.ceil(delay * 1000)), tick)

        def tick():
            self.timer = None
            elapsed = min((time.perf_counter() - started) / duration, 1.0)
            draw(easing(elapsed))
            if elapsed < 1:
                schedule()
            else:
                finish()

        draw(0.0)
        schedule()


def animate_window(window, animation, start, end, alpha_start, alpha_end, duration, finish) -> None:
    hwnd = hwnd_for(window)
    previous_bounds = None
    previous_opacity = None

    def draw(amount):
        nonlocal previous_bounds, previous_opacity
        bounds = tuple(round(a + (b - a) * amount) for a, b in zip(start, end))
        if bounds != previous_bounds:
            flags = 0x0014  # SWP_NOZORDER | SWP_NOACTIVATE
            if previous_bounds is not None and bounds[2:] == previous_bounds[2:]:
                flags |= 0x0001  # SWP_NOSIZE
            set_window_pos(hwnd, None, *bounds, flags)
            previous_bounds = bounds
        opacity = round(255 * min(1.0, max(0.0, alpha_start + (alpha_end - alpha_start) * amount)))
        if opacity != previous_opacity:
            window.attributes("-alpha", opacity / 255)
            previous_opacity = opacity

    animation.play(duration, draw, finish)


class TrayIcon:
    CALLBACK = 0x8017
    OPEN_MENU = 0x8018

    def __init__(self):
        self.events = queue.SimpleQueue()
        self.closed = threading.Event()
        self.hwnd = None
        self.added = False
        self.version4 = False
        self.menu_open = False
        self.taskbar_created = 0
        self.icon = NotifyIconData()
        self.thread = threading.Thread(target=self.run, name="classroom-tray", daemon=True)
        self.thread.start()

    def run(self) -> None:
        instance = module_handle(None)
        class_name = f"OfficeToClass.Tray.{id(self):x}"
        window_class = WindowClass()
        window_class.lpfnWndProc = WINDOW_PROC(self.window_proc)
        window_class.hInstance = instance
        window_class.lpszClassName = class_name
        if not register_class(ctypes.byref(window_class)):
            LOGGER.info("无法注册 Windows 托盘窗口（%d）。", ctypes.get_last_error())
            self.events.put(("availability", False))
            return

        custom_icon = None
        try:
            self.taskbar_created = register_message("TaskbarCreated")
            self.hwnd = create_window(0, class_name, "", 0, 0, 0, 0, 0, None, None, instance, None)
            if not self.hwnd:
                raise ctypes.WinError(ctypes.get_last_error())
            self.icon.cbSize = ctypes.sizeof(self.icon)
            self.icon.hWnd = self.hwnd
            self.icon.uID = 1
            self.icon.uFlags = 0x0087  # MESSAGE | ICON | TIP | SHOWTIP
            self.icon.uCallbackMessage = self.CALLBACK
            size = round(16 * screen_scale())
            custom_icon = load_image(None, str(ICON_FILE), 1, size, size, 0x0010)  # IMAGE_ICON | LR_LOADFROMFILE
            self.icon.hIcon = custom_icon or load_icon(None, POINTER(32516))  # IDI_INFORMATION
            self.icon.szTip = "教室通知"
            if self.closed.is_set():
                return

            self.add()
            message = TrayMessage()
            pointer = ctypes.byref(message)
            while True:
                result = get_message(pointer, None, 0, 0)
                if result == -1:
                    raise ctypes.WinError(ctypes.get_last_error())
                if result == 0:
                    break
                translate_message(pointer)
                dispatch_message(pointer)
        except OSError as error:
            LOGGER.info("无法使用 Windows 托盘。%s", error)
            self.events.put(("availability", False))
        finally:
            if self.hwnd:
                destroy_window(self.hwnd)
            if custom_icon:
                destroy_icon(custom_icon)
            unregister_class(class_name, instance)

    def add(self) -> None:
        if self.closed.is_set():
            return
        self.added = bool(notify_icon(0, ctypes.byref(self.icon)))
        if self.added:
            self.icon.uVersion = 4
            self.version4 = bool(notify_icon(4, ctypes.byref(self.icon)))
        self.events.put(("availability", self.added))

    def open_menu(self, hwnd) -> None:
        if self.menu_open or self.closed.is_set():
            return
        menu = create_popup_menu()
        if not menu:
            return
        self.menu_open = True
        try:
            append_menu(menu, 0, 1, "打开教室通知")
            append_menu(menu, 0x0800, 0, None)
            append_menu(menu, 0, 2, "退出")
            point = wintypes.POINT()
            get_cursor_pos(ctypes.byref(point))
            set_foreground_window(hwnd)
            choice = track_popup_menu(menu, 0x0182, point.x, point.y, 0, hwnd, None)
            post_message(hwnd, 0, 0, 0)
        finally:
            destroy_menu(menu)
            self.menu_open = False
        if choice == 1:
            self.events.put(("restore", None))
        elif choice == 2:
            self.events.put(("exit", None))

    def window_proc(self, hwnd, message, wparam, lparam):
        if message == 0x0002:  # WM_DESTROY
            if self.added:
                notify_icon(2, ctypes.byref(self.icon))
                self.added = False
            self.hwnd = None
            post_quit_message(0)
            return 0
        if not self.closed.is_set():
            if message == self.CALLBACK:
                action = lparam & 0xFFFF
                if action in (0x0202, 0x0203, 0x0400, 0x0401):
                    self.events.put(("restore", None))
                elif action == (0x007B if self.version4 else 0x0205):
                    post_message(hwnd, self.OPEN_MENU, 0, 0)
                return 0
            if message == self.OPEN_MENU:
                self.open_menu(hwnd)
                return 0
            if self.taskbar_created and message == self.taskbar_created:
                self.add()
                return 0
        return default_window_proc(hwnd, message, wparam, lparam)

    def close(self) -> None:
        self.closed.set()
        if hwnd := self.hwnd:
            post_message(hwnd, 0x001F, 0, 0)  # WM_CANCELMODE
            post_message(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        self.thread.join(timeout=.35)


@dataclass(frozen=True)
class ConnectionSettings:
    origin: str
    device_token: str = field(repr=False)
    access_client_id: str = ""
    access_client_secret: str = field(default="", repr=False)


def load_config() -> ConnectionSettings:
    try:
        data = json.loads(CONFIG_FILE.read_text(encoding="utf-8-sig"))
    except FileNotFoundError as error:
        raise ValueError("请填写 Worker URL 和设备令牌。") from error
    except (OSError, ValueError) as error:
        raise ValueError("原有配置无法读取，请重新填写连接设置。") from error

    if not isinstance(data, dict):
        raise ValueError("config.json 须为 JSON 对象。")
    return validate_connection(
        data.get("server_url"), data.get("device_token"),
        data.get("access_client_id", ""), data.get("access_client_secret", ""),
    )


def validate_connection(server, token, access_id, access_secret) -> ConnectionSettings:
    if not isinstance(server, str):
        raise ValueError("请在 server_url 填写 Worker 的 HTTPS 地址。")
    try:
        url = urlsplit(server.strip())
        valid = (
            url.scheme == "https" and url.hostname and url.username is None
            and url.password is None and url.path in ("", "/")
            and not url.query and not url.fragment and url.port in (None, 443)
            and not any(char.isspace() for char in url.netloc)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("server_url 须为 Worker 的 HTTPS 根地址。")
    if not isinstance(token, str) or not TOKEN.fullmatch(token):
        raise ValueError("device_token 须填写与 Worker 一致的 43 字符设备令牌。")
    if not isinstance(access_id, str) or not isinstance(access_secret, str):
        raise ValueError("Cloudflare Access 凭据须为文本。")
    access_id, access_secret = access_id.strip(), access_secret.strip()
    if access_id or access_secret:
        if not all(re.fullmatch(r"[!-~]{1,256}", value) for value in (access_id, access_secret)):
            raise ValueError("Cloudflare Access 的 Client ID 和 Client Secret 须成对填写。")
    hostname = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    return ConnectionSettings(f"https://{hostname}", token, access_id, access_secret)


def save_config(connection: ConnectionSettings) -> None:
    data = {"server_url": connection.origin, "device_token": connection.device_token}
    if connection.access_client_id:
        data["access_client_id"] = connection.access_client_id
        data["access_client_secret"] = connection.access_client_secret
    write_json(CONFIG_FILE, data)


def write_json(path: Path, data) -> None:
    pending = path.with_suffix(".json.tmp")
    try:
        pending.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def load_popup_position(path: Path) -> tuple[int, int] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data is None:
            return None
        if isinstance(data, list) and len(data) == 2 and all(type(value) is int and value >= 0 for value in data):
            return data[0], data[1]
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        pass
    LOGGER.info("无法读取弹窗位置，使用默认右上角。")
    return None


def startup_task(mode: str) -> str:
    executable = Path(sys.executable).resolve()
    arguments = "--tray"
    if not FROZEN:
        windowed = executable.with_name("pythonw.exe")
        if executable.name.lower() == "python.exe" and windowed.is_file():
            executable = windowed
        arguments = f'"{Path(__file__).resolve()}" --tray'
    env = os.environ.copy()
    env["OFFICE_TO_CLASS_STARTUP_MODE"] = mode
    env["OFFICE_TO_CLASS_STARTUP_EXECUTABLE"] = str(executable)
    env["OFFICE_TO_CLASS_STARTUP_ARGUMENTS"] = arguments
    env["OFFICE_TO_CLASS_STARTUP_DIRECTORY"] = str(APP_DIR)
    system = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    powershell = system / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    command = b64encode(STARTUP_TASK_SCRIPT.encode("utf-16le")).decode("ascii")
    # Let system PowerShell use Windows DLLs rather than the extracted bundle.
    if FROZEN:
        set_dll_directory(None)
    try:
        process = subprocess.Popen(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    finally:
        if FROZEN:
            set_dll_directory(str(RESOURCE_DIR))
    with process:
        try:
            output, error = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    state = output.strip()
    if process.returncode or state not in {"on", "off", "stale"}:
        raise OSError(error.strip() or f"PowerShell exit code {process.returncode}")
    return state


def lock_instance(state_dir: Path):
    handle = (state_dir / "receiver.lock").open("a+b")
    try:
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return handle
    except OSError:
        handle.close()
        raise


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class RequestRejected(Exception):
    def __init__(self, code: int, detail: str, retry_after: int, ray: str):
        super().__init__(detail)
        self.code = code
        self.retry_after = retry_after
        self.ray = ray


def retry_after_seconds(value: str) -> int:
    if not value or len(value) > 128:
        return 0
    try:
        seconds = int(value)
    except ValueError:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            seconds = int((target - datetime.now(timezone.utc)).total_seconds()) + 1
        except (ValueError, TypeError, OverflowError):
            return 0
    return max(0, min(seconds, 3600))


def explain_http_error(error: HTTPError) -> RequestRejected:
    headers = error.headers
    code = error.code
    ray = headers.get("CF-Ray", "")
    if not re.fullmatch(r"[a-zA-Z0-9-]{1,64}", ray):
        ray = ""
    delay = retry_after_seconds(headers.get("Retry-After", ""))

    if headers.get("CF-Mitigated", "").strip().lower() == "challenge":
        return RequestRejected(code, "Cloudflare 对接收 API 返回了浏览器挑战", max(delay, ACCESS_RETRY_SECONDS), ray)
    if 300 <= code < 400:
        try:
            destination = urlsplit(headers.get("Location", ""))
            via_access = (
                (destination.hostname or "").endswith(".cloudflareaccess.com")
                or destination.path.startswith("/cdn-cgi/access/")
            )
        except ValueError:
            via_access = False
        detail = (
            "Cloudflare Access 要求登录，请检查设备服务令牌和 Service Auth 策略" if via_access
            else "接收 API 地址发生了重定向，请检查连接设置"
        )
        return RequestRejected(code, detail, max(delay, ACCESS_RETRY_SECONDS), ray)

    worker_error = None
    if code in (401, 503) and headers.get_content_type() == "application/json":
        try:
            body = json.loads(error.read(2048))
            if isinstance(body, dict):
                worker_error = body.get("error")
        except (OSError, ValueError):
            pass

    if code == 401 and worker_error == "receiver_unauthorized":
        detail = "Worker 拒绝了设备令牌，请检查连接设置"
        delay = max(delay, MAX_BACKOFF)
    elif code in (401, 403):
        detail = "接收 API 请求被拒绝"
        if ray:
            detail += "，请用 Ray ID 核对 Cloudflare 日志"
        delay = max(delay, ACCESS_RETRY_SECONDS)
    elif code == 429:
        detail = "接收 API 请求被限流"
        delay = max(delay, MAX_BACKOFF)
    elif code == 503 and worker_error == "receiver_unconfigured":
        detail = "Worker 尚未配置设备令牌"
        delay = max(delay, MAX_BACKOFF)
    else:
        detail = "接收 API 请求失败"
    return RequestRejected(code, detail, delay, ray)


class ClassroomApi:
    def __init__(self, settings: ConnectionSettings):
        self.origin = settings.origin
        self.headers = {
            "Authorization": f"Bearer {settings.device_token}",
            "Accept": "application/json",
            "User-Agent": "OfficeToClass-Receiver",
        }
        if settings.access_client_id:
            self.headers["CF-Access-Client-Id"] = settings.access_client_id
            self.headers["CF-Access-Client-Secret"] = settings.access_client_secret
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, endpoint: str, payload: dict | None = None):
        headers = self.headers.copy()
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")

        request = Request(self.origin + "/api/receiver/" + endpoint, data=data, headers=headers)
        try:
            response = self.opener.open(request, timeout=REQUEST_TIMEOUT)
        except HTTPError as error:
            with error:
                rejected = explain_http_error(error)
            raise rejected from None

        with response:
            if response.status == 204:
                return None
            if response.status != 200 or payload is not None or response.headers.get_content_type() != "application/json":
                raise ValueError("Unexpected receiver API response")
            body = response.read(16385)
            if len(body) > 16384:
                raise ValueError("Response exceeds the size limit")
            return json.loads(body)

    def next_message(self) -> dict | None:
        data = self.request("next")
        if data is None:
            return None
        if (
            not isinstance(data, dict)
            or type(data.get("id")) is not int or data["id"] < 1
            or type(data.get("createdAt")) is not int
            or not 0 < data["createdAt"] < 32503680000000
            or not isinstance(data.get("body"), str)
            or not 1 <= len(data["body"]) <= 500
            or not isinstance(data.get("senderName"), str)
        ):
            raise ValueError("Invalid message response")
        return data

    def acknowledge(self, message_id: int) -> None:
        if self.request("ack", {"id": message_id}) is not None:
            raise ValueError("Invalid acknowledgment response")


class PendingReceipt:
    def __init__(self, state_dir: Path, origin: str):
        origin_key = hashlib.sha256(origin.encode("utf-8")).hexdigest()[:32]
        self.path = state_dir / f"receipt-{origin_key}.txt"

    def load(self) -> int | None:
        try:
            message_id = int(self.path.read_text(encoding="ascii").strip())
        except FileNotFoundError:
            return None
        if not 1 <= message_id <= 2**53 - 1:
            raise ValueError("Invalid receipt")
        return message_id

    def save(self, message_id: int) -> None:
        temporary = self.path.with_suffix(".tmp")
        with temporary.open("w", encoding="ascii") as file:
            file.write(f"{message_id}\n")
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(self.path)

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


class ReceiverStopped(Exception):
    pass


class Receiver:
    def __init__(self, api: ClassroomApi, receipt: PendingReceipt):
        self.api = api
        self.receipt = receipt
        self.events = queue.Queue()
        self.popup_actions = queue.Queue()
        self.stopped = threading.Event()

    def status(self, text: str) -> None:
        self.events.put(("status", text))

    def retry(self, operation, failure_message: str):
        delay = POLL_SECONDS
        while not self.stopped.is_set():
            try:
                return operation()
            except RequestRejected as error:
                wait = max(delay, error.retry_after)
                ray = f"，Ray ID {error.ray}" if error.ray else ""
                detail = f"{error}（HTTP {error.code}{ray}）"
                self.status(f"{detail}。{wait} 秒后重试。")
                LOGGER.info("%s。%d 秒后重试。", detail, wait)
            except (OSError, ValueError) as error:
                wait = delay
                self.status(failure_message)
                LOGGER.info("%s（%s），%d 秒后重试。", failure_message.rstrip("…"), type(error).__name__, delay)
            self.stopped.wait(wait)
            delay = min(delay * 2, MAX_BACKOFF)
        raise ReceiverStopped

    def finish_receipt(self, message_id: int) -> None:
        self.api.acknowledge(message_id)
        self.receipt.clear()
        LOGGER.info("服务端已确认通知 #%d 的显示回执。", message_id)

    def run(self) -> None:
        try:
            pending = self.retry(self.receipt.load, "无法读取本地回执，正在重试…")
            if pending is not None:
                LOGGER.info("正在补交通知 #%d 的显示回执。", pending)
                self.retry(lambda: self.finish_receipt(pending), "正在重新同步显示回执…")

            while not self.stopped.is_set():
                message = self.retry(self.api.next_message, "与通知服务的连接已中断，正在重连…")
                if message is None:
                    LOGGER.info("轮询成功，暂无待显示通知。")
                    self.status("接收中，等待办公室通知。")
                    self.stopped.wait(POLL_SECONDS)
                    continue

                LOGGER.info("收到通知 #%d，正在打开弹窗。", message["id"])
                self.status("正在显示办公室通知。")
                self.events.put(("message", message))
                if self.popup_actions.get() != "shown":
                    return
                message_id = message["id"]
                LOGGER.info("通知 #%d 已弹出，正在保存显示回执。", message_id)
                self.retry(lambda: self.receipt.save(message_id), "无法保存本地回执，正在重试…")
                self.retry(lambda: self.finish_receipt(message_id), "通知已显示，正在重新同步回执…")
                self.status("正在显示办公室通知。")
                if self.popup_actions.get() != "closed":
                    return
                LOGGER.info("通知 #%d 的弹窗已关闭。", message_id)
        except ReceiverStopped:
            pass

    def stop(self) -> None:
        self.stopped.set()
        self.popup_actions.put("stop")


class ClassroomWindow:
    def __init__(self, root: tk.Tk, state_dir: Path, *, start_in_tray: bool):
        self.root = root
        self.state_dir = state_dir
        self.scale = screen_scale()
        self.window_animation = Animation(root)
        self.page_animation = Animation(root)
        self.status_animation = Animation(root)
        self.receiver = None
        self.receiver_thread = None
        self.connection = None
        self.switching = False
        self.tray = None
        self.popup = None
        self.preview = None
        self.dismiss_popup = None
        self.visible = True
        self.quitting = False
        self.disposed = False

        self.status = tk.StringVar(value="正在读取连接设置…")
        self.address = tk.StringVar()
        self.token = tk.StringVar()
        self.access_id = tk.StringVar()
        self.access_secret = tk.StringVar()
        self.connection_label = tk.StringVar(value="尚未配置 Worker")
        self.error = tk.StringVar()
        self.position_file = state_dir / "popup-position.json"
        self.popup_position = load_popup_position(self.position_file)
        self.position_x = tk.StringVar()
        self.position_y = tk.StringVar()
        self.position_feedback = tk.StringVar()
        self.startup_status = tk.StringVar(value="开机自启")
        self.startup_events = queue.SimpleQueue()
        self.startup_busy = False
        self.font_sizes = {"title": (25, "bold"), "body": (15, "normal"), "small": (13, "normal"),
                           "button": (14, "bold")}
        self.fonts = {
            key: tkfont.Font(root, family=FONT, size=-self.pixels(size), weight=weight)
            for key, (size, weight) in self.font_sizes.items()
        }

        root.title("教室通知")
        root.configure(bg=BACKGROUND)
        root.protocol("WM_DELETE_WINDOW", self.close)
        left, top, right, bottom = primary_work_area(root)
        width = min(self.pixels(560), round((right - left) * .9))
        height = min(self.pixels(398), round((bottom - top) * .9))
        root.geometry(f"{width}x{height}+{(left + right - width) // 2}+{(top + bottom - height) // 2}")
        root.minsize(min(width, self.pixels(410)), min(height, self.pixels(325)))

        self.pages = {
            "home": self.build_home(),
            "client": self.build_client_settings(),
            "settings": self.build_settings(),
            "access": self.build_access_settings(),
        }
        try:
            initial = load_config()
        except ValueError as error:
            LOGGER.info("连接设置待填写。%s", error)
            self.error.set(str(error))
            self.status.set("尚未连接，请在连接设置中填写地址和令牌。")
            self.page = "settings"
        else:
            self.fill_connection(initial)
            self.connect(initial)
            self.page = "home"
        self.pages[self.page].place(relwidth=1, relheight=1)

        root.attributes("-alpha", 0)
        root.deiconify()
        root.update_idletasks()
        self.tray = TrayIcon()
        self.normal_bounds = window_bounds(root)
        self.root.bind("<Configure>", self.apply_dpi, add="+")
        self.root.bind("<Unmap>", self.on_unmap, add="+")
        self.apply_dpi()
        if start_in_tray and self.connection is not None:
            self.visible = False
            root.withdraw()
        else:
            x, y, w, h = self.normal_bounds
            animate_window(root, self.window_animation, (x, y + self.pixels(16), w, h),
                           self.normal_bounds, 0, 1, 420, lambda: None)
        root.after(75, self.receive_events)

    def pixels(self, amount: int) -> int:
        return round(amount * self.scale)

    def apply_dpi(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self.visible and self.window_animation.timer is None and self.root.state() == "normal":
            self.normal_bounds = window_bounds(self.root)
        scale = screen_scale(hwnd_for(self.root))
        if scale == self.scale:
            return
        self.scale = scale
        self.root.tk.call("tk", "scaling", 96 * scale / 72)
        for key, (size, _) in self.font_sizes.items():
            self.fonts[key].configure(size=-self.pixels(size))
        self.status_label.configure(wraplength=self.pixels(415))
        self.settings_feedback.configure(wraplength=self.pixels(450))
        self.access_feedback.configure(wraplength=self.pixels(450))
        self.position_label.configure(wraplength=self.pixels(312))

    def card(self):
        page = tk.Frame(self.root, bg=BACKGROUND)
        panel = tk.Frame(page, bg=SURFACE, padx=self.pixels(24), pady=self.pixels(20))
        panel.pack(fill="both", expand=True, padx=self.pixels(15), pady=self.pixels(15))
        return page, panel

    def action(self, parent, title, handler, primary=False):
        normal, hover = (BLUE, BLUE_HOVER) if primary else (BACKGROUND, PALE)
        button = tk.Button(
            parent, text=title, command=handler, font=self.fonts["button"],
            fg=SURFACE if primary else INK, bg=normal, activebackground=hover,
            activeforeground=SURFACE if primary else INK, relief="flat",
            padx=self.pixels(13), pady=self.pixels(7), cursor="hand2",
            highlightthickness=max(1, self.pixels(1)), highlightcolor=BLUE,
            highlightbackground=SURFACE,
        )
        motion = Animation(button)

        def to_color(destination):
            current = button.cget("bg")
            motion.play(320, lambda step: button.configure(bg=blend_color(current, destination, step)))

        button.bind("<Enter>", lambda _event: to_color(hover))
        button.bind("<Leave>", lambda _event: to_color(normal))
        button.bind("<Destroy>", lambda _event: motion.cancel(), add="+")
        return button

    def build_home(self):
        page, card = self.card()
        tk.Label(card, text="教室通知", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")
        tk.Label(card, textvariable=self.connection_label, font=self.fonts["small"], fg=MUTED,
                 bg=SURFACE, anchor="w").pack(fill="x", pady=(self.pixels(5), self.pixels(18)))

        details = tk.Frame(card, bg=BACKGROUND, padx=self.pixels(15), pady=self.pixels(13))
        details.pack(fill="x")
        tk.Label(details, text="接收状态", font=self.fonts["button"], fg=INK, bg=BACKGROUND).pack(anchor="w")
        self.status_label = tk.Label(details, textvariable=self.status, font=self.fonts["body"], fg=INK,
                                     bg=BACKGROUND, wraplength=self.pixels(415), justify="left")
        self.status_label.pack(anchor="w", pady=(self.pixels(5), 0))

        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "连接设置", lambda: self.switch_page("settings"), primary=True).pack(side="right")
        self.action(actions, "客户端设置", self.open_client_settings).pack(side="right", padx=(0, self.pixels(8)))
        self.minimize_button = self.action(actions, "最小化到托盘", self.minimize)
        self.minimize_button.pack(side="right", padx=(0, self.pixels(8)))
        return page

    def build_client_settings(self):
        page, card = self.card()
        tk.Label(card, text="客户端设置", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")

        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "返回", lambda: self.switch_page("home")).pack(side="left")
        self.action(actions, "保存位置", self.save_position, primary=True).pack(side="right")
        self.action(actions, "预览", self.preview_position).pack(side="right", padx=(0, self.pixels(6)))
        self.action(actions, "恢复右上角", self.reset_position).pack(side="right", padx=(0, self.pixels(6)))

        tk.Label(card, text="从主屏工作区左上角计算，留空则使用右上角。", font=self.fonts["small"],
                 fg=MUTED, bg=SURFACE).pack(anchor="w", pady=(self.pixels(5), 0))
        fields = tk.Frame(card, bg=SURFACE)
        fields.pack(fill="x")
        for column, (label, value) in enumerate((("X（像素）", self.position_x), ("Y（像素）", self.position_y))):
            field = tk.Frame(fields, bg=SURFACE)
            field.grid(row=0, column=column, sticky="ew", padx=(self.pixels(6) * column, 0))
            fields.columnconfigure(column, weight=1, uniform="coordinates")
            entry = self.form_entry(field, label, value, self.save_position)
            if column == 0:
                self.position_entry = entry

        self.position_label = tk.Label(card, textvariable=self.position_feedback, font=self.fonts["small"],
                                       fg=MUTED, bg=SURFACE, wraplength=self.pixels(312), justify="left")
        self.position_label.pack(anchor="w", pady=(self.pixels(5), 0))

        startup = tk.Frame(card, bg=SURFACE)
        startup.pack(fill="x", pady=(self.pixels(9), 0))
        tk.Label(startup, textvariable=self.startup_status, font=self.fonts["small"],
                 fg=INK, bg=SURFACE).pack(side="left")
        self.startup_disable = self.action(startup, "关闭", lambda: self.update_startup("disable"))
        self.startup_disable.pack(side="right")
        self.startup_enable = self.action(startup, "启用", lambda: self.update_startup("enable"))
        self.startup_enable.pack(side="right", padx=(0, self.pixels(6)))
        return page

    def build_settings(self):
        page, card = self.card()
        tk.Label(card, text="连接设置", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")
        self.address_entry = self.form_entry(card, "接收 API 地址", self.address, self.save_settings)
        self.form_entry(card, "设备令牌", self.token, self.save_settings, masked=True)
        self.settings_feedback = self.connection_feedback(card)
        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "保存并连接", self.save_settings, primary=True).pack(side="right")
        self.action(actions, "返回", self.cancel_settings).pack(side="right", padx=(0, self.pixels(8)))
        self.action(actions, "Access 服务认证", lambda: self.switch_page("access")).pack(side="left")
        return page

    def build_access_settings(self):
        page, card = self.card()
        tk.Label(card, text="Cloudflare Access", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")
        tk.Label(card, text="接收 API 启用了 Service Auth 时填写。",
                 font=self.fonts["small"], fg=MUTED, bg=SURFACE).pack(anchor="w")
        self.access_entry = self.form_entry(card, "Client ID", self.access_id, self.save_settings)
        self.form_entry(card, "Client Secret", self.access_secret, self.save_settings, masked=True)
        self.access_feedback = self.connection_feedback(card)
        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "保存并连接", self.save_settings, primary=True).pack(side="right")
        self.action(actions, "返回连接设置", lambda: self.switch_page("settings")).pack(
            side="right", padx=(0, self.pixels(8)),
        )
        return page

    def form_entry(self, card, label, value, submit, masked=False):
        tk.Label(card, text=label, font=self.fonts["button"], fg=INK, bg=SURFACE).pack(
            anchor="w", pady=(self.pixels(13), self.pixels(3)),
        )
        entry = tk.Entry(card, textvariable=value, show="*" if masked else "", font=self.fonts["body"], width=1,
                         fg=INK, bg=BACKGROUND, insertbackground=INK, relief="flat",
                         highlightthickness=max(1, self.pixels(1)), highlightcolor=BLUE, highlightbackground=PALE)
        entry.pack(fill="x", ipady=self.pixels(5))
        entry.bind("<Return>", lambda _event: submit())
        return entry

    def connection_feedback(self, card):
        label = tk.Label(card, textvariable=self.error, font=self.fonts["small"],
                         fg="#a92334", bg=SURFACE, wraplength=self.pixels(450), justify="left")
        label.pack(anchor="w", pady=(self.pixels(8), 0))
        return label

    def set_status(self, text: str) -> None:
        if self.status.get() == text:
            return
        self.status.set(text)
        self.status_animation.play(340, lambda step: self.status_label.configure(fg=blend_color(MUTED, INK, step)))

    def switch_page(self, page: str) -> None:
        if self.page == page or self.quitting:
            return
        if self.preview is not None:
            self.preview.destroy()
        previous = self.pages[self.page]
        incoming = self.pages[page]
        order = tuple(self.pages)
        offset = self.pixels(52 if order.index(page) > order.index(self.page) else -52)
        self.page = page

        def draw(step):
            previous.place(relwidth=1, relheight=1, x=round(-offset * step))
            incoming.place(relwidth=1, relheight=1, x=round(offset * (1 - step)))
            incoming.lift()

        def finish():
            for frame in self.pages.values():
                if frame is not incoming:
                    frame.place_forget()
            incoming.place(relwidth=1, relheight=1, x=0)
            if page == "settings":
                self.address_entry.focus_set()
            elif page == "access":
                self.access_entry.focus_set()
            elif page == "client":
                self.position_entry.focus_set()

        self.page_animation.play(375, draw, finish)

    def open_client_settings(self) -> None:
        x, y = self.popup_position if self.popup_position is not None else ("", "")
        self.position_x.set(x)
        self.position_y.set(y)
        self.position_feedback.set("")
        self.switch_page("client")
        self.update_startup("query")

    def position_draft(self) -> tuple[int, int] | None:
        x, y = self.position_x.get().strip(), self.position_y.get().strip()
        if not x and not y:
            return None
        if not all(re.fullmatch(r"[0-9]{1,9}", value) for value in (x, y)):
            raise ValueError("请输入两个非负整数坐标，或将两项留空。")
        return int(x), int(y)

    def reset_position(self) -> None:
        self.position_x.set("")
        self.position_y.set("")
        self.position_feedback.set("点击「保存位置」恢复右上角。")

    def save_position(self) -> None:
        try:
            position = self.position_draft()
            write_json(self.position_file, position)
        except ValueError as error:
            self.position_feedback.set(str(error))
            return
        except OSError:
            self.position_feedback.set("无法保存位置，请检查本地应用数据目录权限。")
            return
        self.popup_position = position
        self.position_feedback.set("位置已保存，下条通知生效。")

    def preview_position(self) -> None:
        if self.popup is not None:
            self.position_feedback.set("请先关闭正在显示的通知。")
            return
        try:
            position = self.position_draft()
        except ValueError as error:
            self.position_feedback.set(str(error))
            return
        self.position_feedback.set("")
        self.show_notification(None, None, position)

    def update_startup(self, mode: str) -> None:
        if self.startup_busy:
            return
        self.startup_busy = True
        self.startup_status.set("开机自启 · 正在读取" if mode == "query" else "开机自启 · 正在更新")
        self.startup_enable.configure(state="disabled")
        self.startup_disable.configure(state="disabled")

        def update():
            try:
                state = startup_task(mode)
            except (OSError, subprocess.TimeoutExpired) as error:
                LOGGER.info("无法管理 Windows 计划任务。%s", error)
                state = "error"
            self.startup_events.put(state)

        threading.Thread(target=update, name="classroom-startup-task", daemon=True).start()

    def fill_connection(self, connection: ConnectionSettings | None) -> None:
        self.address.set(connection.origin if connection else "")
        self.token.set(connection.device_token if connection else "")
        self.access_id.set(connection.access_client_id if connection else "")
        self.access_secret.set(connection.access_client_secret if connection else "")

    def cancel_settings(self) -> None:
        self.error.set("")
        self.fill_connection(self.connection)
        self.switch_page("home")

    def save_settings(self) -> None:
        if self.switching:
            return
        try:
            connection = validate_connection(
                self.address.get(), self.token.get(), self.access_id.get(), self.access_secret.get(),
            )
            if connection != self.connection:
                if self.popup is not None:
                    raise ValueError("请先关闭正在显示的通知，再更新连接设置。")
                save_config(connection)
                self.connect(connection)
        except ValueError as error:
            self.error.set(str(error))
            return
        except OSError:
            self.error.set("无法保存 config.json，请检查客户端目录的写入权限。")
            return
        self.error.set("")
        self.fill_connection(connection)
        self.switch_page("home")

    def connect(self, connection: ConnectionSettings) -> None:
        previous_thread = self.receiver_thread
        if self.receiver is not None:
            self.receiver.stop()
        self.receiver = None
        self.connection = connection
        self.connection_label.set(connection.origin)
        self.switching = True
        self.set_status("正在连接办公室通知…")

        def start():
            if self.quitting:
                return
            if previous_thread and previous_thread.is_alive():
                self.root.after(75, start)
                return
            LOGGER.info("连接通知服务 %s", connection.origin)
            self.receiver = Receiver(ClassroomApi(connection), PendingReceipt(self.state_dir, connection.origin))
            self.receiver_thread = threading.Thread(
                target=self.receiver.run, name="classroom-receiver", daemon=True,
            )
            self.receiver_thread.start()
            self.switching = False

        start()

    def receive_events(self) -> None:
        if self.disposed:
            return
        if self.startup_busy:
            try:
                state = self.startup_events.get_nowait()
            except queue.Empty:
                pass
            else:
                self.startup_busy = False
                labels = {"on": "已启用", "off": "已关闭", "stale": "请重新启用", "error": "无法访问计划任务"}
                self.startup_status.set(f"开机自启 · {labels[state]}")
                self.startup_enable.configure(state="disabled" if state == "on" else "normal")
                self.startup_disable.configure(state="disabled" if state == "off" else "normal")
        if self.tray is not None and not self.quitting:
            try:
                while True:
                    event, data = self.tray.events.get_nowait()
                    if event == "restore":
                        self.restore()
                    elif event == "exit":
                        self.close()
                        break
                    else:
                        self.minimize_button.configure(text="最小化到托盘" if data else "最小化")
                        if not data and not self.visible:
                            self.restore()
            except queue.Empty:
                pass
        receiver = self.receiver
        if receiver is not None and not self.quitting:
            try:
                while True:
                    event, data = receiver.events.get_nowait()
                    if event == "status":
                        self.set_status(data)
                    else:
                        self.show_notification(data, receiver, self.popup_position)
            except queue.Empty:
                pass
        self.root.after(75, self.receive_events)

    def tray_bounds(self, bounds):
        _, _, width, height = bounds
        _, _, right, bottom = primary_work_area(self.root)
        width, height = round(width * .76), round(height * .76)
        return right - width - self.pixels(20), bottom - height - self.pixels(12), width, height

    def minimize(self) -> None:
        if not self.visible or self.quitting:
            return
        if self.tray is None or not self.tray.added:
            self.root.iconify()
            return
        self.visible = False
        self.normal_bounds = window_bounds(self.root)
        animate_window(self.root, self.window_animation, self.normal_bounds,
                       self.tray_bounds(self.normal_bounds), float(self.root.attributes("-alpha")), 0, 280,
                       self.root.withdraw)

    def on_unmap(self, event) -> None:
        if (event.widget is self.root and self.visible and not self.quitting
                and self.tray and self.tray.added and self.root.state() == "iconic"):
            self.visible = False
            self.window_animation.cancel()
            self.root.attributes("-alpha", 0)
            self.root.withdraw()

    def restore(self) -> None:
        if self.quitting:
            return
        if self.visible:
            self.root.deiconify()
            self.root.lift()
            set_foreground_window(hwnd_for(self.root))
            return
        self.visible = True
        if self.root.state() == "withdrawn":
            start = self.tray_bounds(self.normal_bounds)
            self.root.deiconify()
            self.root.update_idletasks()
        else:
            start = window_bounds(self.root)
        self.root.lift()
        set_foreground_window(hwnd_for(self.root))
        animate_window(self.root, self.window_animation, start, self.normal_bounds,
                       float(self.root.attributes("-alpha")), 1, 420, lambda: None)

    def show_notification(self, message: dict | None, receiver: Receiver | None,
                          position: tuple[int, int] | None) -> None:
        if self.preview is not None:
            self.preview.destroy()
        preview = message is None
        popup = tk.Toplevel(self.root)
        if preview:
            self.preview = popup
        else:
            self.popup = popup
        popup.withdraw()
        title = "弹窗位置预览" if preview else "办公室通知"
        popup.title(title)
        popup.configure(bg=SURFACE)
        popup.attributes("-topmost", True)
        popup.attributes("-toolwindow", True)
        popup.attributes("-alpha", 0)
        motion = Animation(popup)
        border_motion = Animation(popup)

        scale = screen_scale()
        pixels = lambda value: round(scale * value)
        left, top, right, bottom = primary_work_area(self.root)
        margin = pixels(22)
        width = min(pixels(590), round((right - left) * .82))
        height = min(pixels(363), round((bottom - top) * .76))
        popup.geometry(f"{width}x{height}+{right - margin - width}+{top + margin}")
        popup.minsize(min(round(width * .85), pixels(310)), min(round(height * .81), pixels(206)))

        border_width = max(3, pixels(6))
        border = tk.Canvas(popup, bg=SURFACE, borderwidth=0, highlightthickness=0)
        border.pack(fill="both", expand=True)
        rings = [border.create_rectangle(0, 0, 0, 0, width=1, outline=SURFACE)
                 for _ in range(border_width)]

        def fit_border(event):
            for inset, ring in enumerate(rings):
                border.coords(ring, inset, inset, event.width - 1 - inset, event.height - 1 - inset)

        def pulse_border(progress):
            wave = (1 - math.cos(2 * math.tau * progress)) / 2
            strength = .2 + .8 * wave * (1 - .45 * progress)
            for inset, ring in enumerate(rings):
                color = blend_color(SURFACE, "#f6a3ac", strength * (1 - inset / border_width))
                border.itemconfigure(ring, outline=color)

        border.bind("<Configure>", fit_border)
        viewport = tk.Frame(border, bg=SURFACE)
        viewport.pack(fill="both", expand=True, padx=border_width, pady=border_width)
        panel = tk.Frame(viewport, bg=SURFACE)
        panel.place(relwidth=1, relheight=1)

        def freeze_layout():
            # Clip the laid-out text during the spring instead of rewrapping it each frame.
            panel.place_configure(width=panel.winfo_width(), height=panel.winfo_height(),
                                  relwidth="", relheight="")

        def face(size, weight="normal"):
            return FONT, -pixels(size), weight

        header = tk.Frame(panel, bg=SURFACE, padx=pixels(21))
        header.pack(fill="x", pady=(pixels(14), pixels(10)))
        tk.Label(header, text=title, font=face(22, "bold"), fg=INK, bg=SURFACE).pack(anchor="w")
        if message is None:
            subtitle = "拖动窗口标题栏来调整位置"
            body = "移到合适的位置后，点击「使用此位置」回填坐标。"
        else:
            sent_at = datetime.fromtimestamp(message["createdAt"] / 1000).strftime("%Y-%m-%d %H:%M")
            subtitle = f'{message["senderName"]}  ·  {sent_at}'
            body = message["body"]
        tk.Label(header, text=subtitle, font=face(13), fg=MUTED,
                 bg=SURFACE, wraplength=width - 2 * (pixels(21) + border_width),
                 justify="left").pack(anchor="w", pady=(pixels(4), 0))

        footer = tk.Frame(panel, bg=SURFACE, padx=pixels(21))
        footer.pack(side="bottom", fill="x", pady=(pixels(9), pixels(10)))
        content = tk.Frame(panel, bg=BACKGROUND)
        content.pack(fill="both", expand=True, padx=pixels(21))
        text = tk.Text(content, bg=BACKGROUND, fg=INK, font=face(25),
                       wrap="word", borderwidth=0, highlightthickness=0, padx=pixels(12), pady=pixels(9),
                       spacing3=pixels(6), cursor="arrow")
        scrollbar = ttk.Scrollbar(content, orient="vertical", command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        text.pack(side="left", fill="both", expand=True)
        text.insert("1.0", body)
        text.configure(state="disabled")

        shown = False
        closing = False

        def mark_shown():
            nonlocal shown
            if receiver is not None and not shown and popup.winfo_viewable() and float(popup.attributes("-alpha")) > 0:
                shown = True
                receiver.popup_actions.put("shown")

        def finish_open():
            panel.place_configure(width="", height="", relwidth=1, relheight=1)
            if preview:
                apply_preview.configure(state="normal")
            else:
                popup.after_idle(mark_shown)

        def finish_close():
            popup.destroy()
            if receiver is not None:
                receiver.popup_actions.put("closed")

        def use_preview_position():
            x, y, _, _ = window_bounds(popup)
            work_left, work_top, work_right, work_bottom = primary_work_area(self.root)
            self.position_x.set(max(0, min(x, work_right - outer_width) - work_left))
            self.position_y.set(max(0, min(y, work_bottom - outer_height) - work_top))
            self.position_feedback.set("坐标已填写，点击「保存位置」应用。")
            dismiss()

        def dismiss(_event=None):
            nonlocal closing
            if not closing:
                mark_shown()
                if preview or shown:
                    closing = True
                    if preview:
                        apply_preview.configure(state="disabled")
                    border_motion.cancel()
                    freeze_layout()
                    animate_window(popup, motion, window_bounds(popup), start,
                                   float(popup.attributes("-alpha")), 0, 265, finish_close)
            return "break"

        def cancel_popup_animations(event):
            if event.widget is popup:
                motion.cancel()
                border_motion.cancel()
                if preview:
                    self.preview = None
                else:
                    self.popup = None
                    self.dismiss_popup = None

        if not preview:
            self.dismiss_popup = dismiss
        button = tk.Button(footer, text="关闭", command=dismiss, font=face(14, "bold"),
                           bg=BLUE, fg=SURFACE, activebackground=BLUE_HOVER, activeforeground=SURFACE,
                           relief="flat", padx=pixels(16), pady=pixels(5),
                           highlightthickness=max(1, pixels(1)), highlightcolor=BLUE)
        button.pack(side="right")
        if preview:
            apply_preview = self.action(footer, "使用此位置", use_preview_position)
            apply_preview.configure(state="disabled")
            apply_preview.pack(side="right", padx=(0, pixels(8)))

        popup.bind("<Escape>", dismiss)
        popup.bind("<Destroy>", cancel_popup_animations, add="+")
        popup.protocol("WM_DELETE_WINDOW", dismiss)
        popup.deiconify()
        popup.update_idletasks()
        freeze_layout()
        _, _, outer_width, outer_height = window_bounds(popup)
        if position is None:
            x, y = right - margin - outer_width, top + margin
        else:
            x, y = left + position[0], top + position[1]
        x = max(left, min(x, right - outer_width))
        y = max(top, min(y, bottom - outer_height))
        end = (x, y, outer_width, outer_height)
        small_w, small_h = round(outer_width * .85), round(outer_height * .81)
        start = (x + outer_width - small_w + margin - round(margin * .4), y - margin - pixels(18),
                 small_w, small_h)
        popup.lift()
        button.focus_set()
        animate_window(popup, motion, start, end, 0, 1, 420, finish_open)
        border_motion.play(1120, pulse_border, easing=lambda progress: progress, fps=30)

    def close(self) -> None:
        if self.quitting:
            return
        self.quitting = True
        if self.dismiss_popup:
            self.dismiss_popup()
        if self.root.state() == "withdrawn":
            self.root.after(280 if self.popup else 0, self.dispose)
            return
        x, y, width, height = window_bounds(self.root)
        animate_window(self.root, self.window_animation, (x, y, width, height),
                       (x, y + self.pixels(18), width, height),
                       float(self.root.attributes("-alpha")), 0, 280, self.dispose)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed = True
        self.window_animation.cancel()
        self.page_animation.cancel()
        self.status_animation.cancel()
        if self.receiver is not None:
            self.receiver.stop()
        if self.tray is not None:
            self.tray.close()
        self.root.destroy()


def blend_color(start: str, end: str, step: float) -> str:
    step = max(0.0, min(step, 1.0))
    colors = (round(int(start[i:i + 2], 16) * (1 - step) + int(end[i:i + 2], 16) * step) for i in (1, 3, 5))
    return "#" + "".join(f"{channel:02x}" for channel in colors)


def main() -> None:
    start_in_tray = "--tray" in sys.argv[1:]
    enable_dpi_awareness()
    root = tk.Tk()
    root.withdraw()
    if ICON_FILE.is_file():
        try:
            root.iconbitmap(default=str(ICON_FILE))
        except tk.TclError as error:
            LOGGER.info("无法加载窗口图标。%s", error)
    if sys.version_info < (3, 11):
        LOGGER.info("此客户端需要 Python 3.11 或更新版本。")
        messagebox.showerror("教室通知", "请安装 Python 3.11 或更新版本并启用 Tcl/Tk。", parent=root)
        root.destroy()
        return

    try:
        local_app_data = os.environ.get("LOCALAPPDATA")
        state_dir = (Path(local_app_data) if local_app_data else Path.home()) / "OfficeToClass"
        state_dir.mkdir(parents=True, exist_ok=True)
        instance_lock = lock_instance(state_dir)
    except OSError:
        LOGGER.info("接收端已经运行，或本地状态目录不可写。")
        if not start_in_tray:
            messagebox.showerror("教室通知", "接收端已经运行，或本地状态目录不可写。", parent=root)
        root.destroy()
        return

    with instance_lock:
        window = ClassroomWindow(root, state_dir, start_in_tray=start_in_tray)
        try:
            root.mainloop()
        except KeyboardInterrupt:
            window.dispose()
        LOGGER.info("接收端已退出。")


if __name__ == "__main__":
    if sys.stderr is not None:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    main()
