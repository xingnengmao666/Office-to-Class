"""Windows classroom notification receiver."""

from __future__ import annotations

from base64 import b64encode, urlsafe_b64decode
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
import math
import msvcrt
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

import updater
from updater import NoRedirect


POLL_SECONDS = 5
REQUEST_TIMEOUT = 12
MAX_BACKOFF = 60
ACCESS_RETRY_SECONDS = 120
MAX_MESSAGE_LENGTH = 500
MAX_FILE_BYTES = 20 * 1024 * 1024
FILE_CHUNK_BYTES = 512 * 1024
FILE_READ_BYTES = 64 * 1024
FILE_NAME_LIMIT = 180
FILE_CHANNEL_REGISTER_SECONDS = 30
FILE_ID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
FILE_SHA256 = re.compile(r"[a-f0-9]{64}")
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(value)
                         for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
FROZEN = getattr(sys, "frozen", False)
RESOURCE_DIR = Path(__file__).resolve().parent
APP_DIR = Path(sys.executable).resolve().parent if FROZEN else RESOURCE_DIR
CONFIG_FILE = APP_DIR / "config.json"
UPDATE_CONFIG_FILE = APP_DIR / "update-source.json"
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
ALERT_RED = "#e34b5b"
FONT = "Microsoft YaHei UI"
DEFAULT_FLASH_COUNT = 10
MAX_FLASH_COUNT = 30
DEFAULT_BORDER_WIDTH = 16
MAX_BORDER_WIDTH = 24
FLASH_DURATION_MS = 600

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
    UPDATE_NOTICE = 0x8019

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
                if action in (0x0202, 0x0203, 0x0400, 0x0401, 0x0405):
                    self.events.put(("restore", None))
                elif action == (0x007B if self.version4 else 0x0205):
                    post_message(hwnd, self.OPEN_MENU, 0, 0)
                return 0
            if message == self.OPEN_MENU:
                self.open_menu(hwnd)
                return 0
            if message == self.UPDATE_NOTICE:
                self.icon.uFlags = 0x0010  # NIF_INFO
                self.icon.szInfoTitle = "教室通知更新已下载"
                self.icon.szInfo = "打开教室通知，在主页点击「重启更新」。"
                self.icon.dwInfoFlags = 0x0091  # INFO | NOSOUND | RESPECT_QUIET_TIME
                notify_icon(1, ctypes.byref(self.icon))
                self.icon.uFlags = 0x0087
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
        data.get("server_url"), data.get("device_token", ""),
        data.get("access_client_id", ""), data.get("access_client_secret", ""),
        allow_unconfigured=True,
    )


def validate_connection(server, token, access_id, access_secret, *, allow_unconfigured=False) -> ConnectionSettings:
    try:
        url = updater.service_url(server)
        if url.query:
            raise ValueError("Unexpected query")
    except ValueError as error:
        raise ValueError("请填写通知服务的 HTTP 或 HTTPS 地址。") from error
    if not (allow_unconfigured and token == "") and (not isinstance(token, str) or not TOKEN.fullmatch(token)):
        raise ValueError("device_token 须填写与 Worker 一致的 43 字符设备令牌。")
    if not isinstance(access_id, str) or not isinstance(access_secret, str):
        raise ValueError("Cloudflare Access 凭据须为文本。")
    access_id, access_secret = access_id.strip(), access_secret.strip()
    if access_id or access_secret:
        if not all(re.fullmatch(r"[!-~]{1,256}", value) for value in (access_id, access_secret)):
            raise ValueError("Cloudflare Access 的 Client ID 和 Client Secret 须成对填写。")
    path = url.path.rstrip("/").removesuffix("/api/receiver/next").removesuffix("/api/receiver")
    return ConnectionSettings(url._replace(path=path).geturl(), token, access_id, access_secret)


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


def load_update_source() -> str:
    try:
        settings = json.loads(UPDATE_CONFIG_FILE.read_text(encoding="utf-8-sig"))
        return updater.service_url(settings["manifest_url"]).geturl()
    except FileNotFoundError:
        return updater.MANIFEST_URL
    except (OSError, ValueError, TypeError, KeyError):
        LOGGER.warning("无法读取更新源设置，使用默认地址。")
        return updater.MANIFEST_URL


@dataclass(frozen=True)
class PopupSettings:
    position: tuple[int, int] | None = None
    flash_count: int = DEFAULT_FLASH_COUNT
    border_width: int = DEFAULT_BORDER_WIDTH


def load_popup_settings(path: Path) -> PopupSettings:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return PopupSettings()
    except (OSError, ValueError):
        LOGGER.info("无法读取弹窗设置，使用默认设置。")
        return PopupSettings()

    if not isinstance(data, dict):
        data = {"position": data}  # Older clients saved only the coordinates or null.
    coordinates = data.get("position")
    position = None
    if (isinstance(coordinates, list) and len(coordinates) == 2
            and all(type(value) is int and value >= 0 for value in coordinates)):
        position = (coordinates[0], coordinates[1])
    count = data.get("flash_count", DEFAULT_FLASH_COUNT)
    width = data.get("border_width", DEFAULT_BORDER_WIDTH)
    if type(count) is not int or not 1 <= count <= MAX_FLASH_COUNT:
        count = DEFAULT_FLASH_COUNT
    if type(width) is not int or not 1 <= width <= MAX_BORDER_WIDTH:
        width = DEFAULT_BORDER_WIDTH
    return PopupSettings(position, count, width)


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


def valid_id(value) -> bool:
    return type(value) is int and 1 <= value <= 2**53 - 1


def valid_message(data, *, notification=False) -> bool:
    return (
        isinstance(data, dict)
        and valid_id(data.get("id"))
        and type(data.get("createdAt")) is int
        and 0 < data["createdAt"] < 32503680000000
        and isinstance(data.get("body"), str)
        and 1 <= len(data["body"]) <= MAX_MESSAGE_LENGTH
        and (not notification or isinstance(data.get("senderName"), str))
    )


def message_time(message):
    return datetime.fromtimestamp(message["createdAt"] / 1000).strftime("%Y-%m-%d %H:%M")


class ClassroomApi:
    def __init__(self, settings: ConnectionSettings):
        self.settings = settings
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
            size_limit = 128 * 1024
            body = response.read(size_limit + 1)
            if len(body) > size_limit:
                raise ValueError("Response exceeds the size limit")
            return json.loads(body)

    def next_message(self) -> dict | None:
        data = self.request("next")
        if data is None:
            return None
        if not valid_message(data, notification=True):
            raise ValueError("Invalid message response")
        return data

    def acknowledge(self, message_id: int) -> None:
        if self.request("ack", {"id": message_id}) is not None:
            raise ValueError("Invalid acknowledgment response")

    def read_page(self, endpoint, before, **query):
        if before is not None:
            query["before"] = before
        if query:
            endpoint += "?" + urlencode(query)
        data = self.request(endpoint)
        if isinstance(data, dict):
            items, cursor = data.get("items"), data.get("nextBefore")
            if (isinstance(items, list)
                    and all(valid_message(item, notification=endpoint.startswith("history")) for item in items)
                    and (cursor is None or (valid_id(cursor) and items and cursor == items[-1]["id"]))):
                return items, cursor
        raise ValueError("Invalid history response")

    def send_reply(self, message_id: int, body: str, request_id: str) -> None:
        if self.request("replies", {"id": message_id, "body": body, "requestId": request_id}) is not None:
            raise ValueError("Invalid reply response")

    def file_channel(self) -> dict | None:
        data = self.request("file-channel")
        if data is None:
            return None
        if (not isinstance(data, dict)
                or not FILE_ID.fullmatch(str(data.get("id", "")))
                or not FILE_SHA256.fullmatch(str(data.get("token", "")))
                or type(data.get("expiresAt")) is not int):
            raise ValueError("Invalid file channel response")
        origin = updater.service_url(data.get("origin", self.origin))
        if origin.path not in {"", "/"} or origin.query:
            raise ValueError("Invalid teacher page origin")
        data["origin"] = f"{origin.scheme}://{origin.netloc}"
        return data

    def register_file_channel(self, channel_id: str, token: str, addresses: list[str], port: int) -> None:
        result = self.request("file-channel", {
            "id": channel_id,
            "token": token,
            "addresses": addresses,
            "port": port,
        })
        if result is not None:
            raise ValueError("Invalid file channel acknowledgment")

    def next_file(self) -> dict | None:
        data = self.request("files/next")
        if data is None:
            return None
        if (not isinstance(data, dict)
                or not FILE_ID.fullmatch(str(data.get("id", "")))
                or not isinstance(data.get("name"), str)
                or type(data.get("size")) is not int
                or not 0 <= data.get("size", -1) <= MAX_FILE_BYTES
                or not FILE_SHA256.fullmatch(str(data.get("sha256", "")))
                or type(data.get("chunkSize")) is not int
                or data["chunkSize"] != FILE_CHUNK_BYTES
                or type(data.get("chunkCount")) is not int
                or data["chunkCount"] != math.ceil(data["size"] / FILE_CHUNK_BYTES)):
            raise ValueError("Invalid file response")
        return data

    def download_file_chunk(self, transfer_id: str, index: int, expected_size: int, on_bytes) -> bytes:
        endpoint = f"files/chunk?{urlencode({'id': transfer_id, 'index': index})}"
        request = Request(self.origin + "/api/receiver/" + endpoint, headers=self.headers)
        try:
            response = self.opener.open(request, timeout=60)
        except HTTPError as error:
            with error:
                rejected = explain_http_error(error)
            raise rejected from None

        with response:
            if response.status != 200 or response.headers.get_content_type() != "application/octet-stream":
                raise ValueError("Unexpected file chunk response")
            body = bytearray()
            while chunk := response.read1(min(FILE_READ_BYTES, expected_size + 1 - len(body))):
                body.extend(chunk)
                if len(body) > expected_size:
                    raise ValueError("File chunk exceeds its declared size")
                on_bytes(len(body))
            if len(body) != expected_size:
                raise ValueError("File chunk has an unexpected size")
            return bytes(body)

    def acknowledge_file(self, transfer_id: str) -> None:
        if self.request("files/ack", {"id": transfer_id}) is not None:
            raise ValueError("Invalid file acknowledgment")


def safe_received_name(value: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f\x7f]', "_", Path(value).name).strip(" .")
    return (name[:FILE_NAME_LIMIT] or "received-file")


class ReceivedFiles:
    def __init__(self, directory: Path):
        self.directory = directory
        self.receipts = directory / ".received"
        self.lock = threading.Lock()

    def existing(self, transfer_id: str) -> Path | None:
        try:
            receipt = json.loads((self.receipts / f"{transfer_id}.json").read_text(encoding="utf-8"))
            path = self.directory / receipt["file"]
            return path if path.is_file() and path.parent == self.directory else None
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def save(self, transfer_id: str, name: str, content: bytes | bytearray, expected_size: int,
             expected_sha256: str) -> Path:
        if not re.fullmatch(r"[a-f0-9-]{36}", transfer_id):
            raise ValueError("Invalid file transfer ID")
        if (not isinstance(expected_size, int) or not 0 <= expected_size <= MAX_FILE_BYTES
                or len(content) != expected_size
                or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
                or not hmac.compare_digest(hashlib.sha256(content).hexdigest(), expected_sha256)):
            raise ValueError("Received file failed its size or checksum check")

        with self.lock:
            if previous := self.existing(transfer_id):
                return previous
            self.directory.mkdir(parents=True, exist_ok=True)
            self.receipts.mkdir(parents=True, exist_ok=True)
            filename = safe_received_name(name)
            prefix = time.strftime("%Y%m%d-%H%M%S")
            target = self.directory / f"{prefix}_{transfer_id[:8]}_{filename}"
            counter = 1
            while target.exists():
                target = self.directory / f"{prefix}_{transfer_id[:8]}_{counter}_{filename}"
                counter += 1
            with tempfile.NamedTemporaryFile(dir=self.directory, prefix=f".{transfer_id}.", delete=False) as file:
                temporary = Path(file.name)
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            try:
                temporary.replace(target)
                write_json(self.receipts / f"{transfer_id}.json", {"file": target.name})
            finally:
                temporary.unlink(missing_ok=True)
            return target


def local_private_addresses() -> list[str]:
    found = set()
    preferred = None
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect(("1.1.1.1", 443))
            preferred = route.getsockname()[0]
            found.add(preferred)
    except OSError:
        pass
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            found.add(item[4][0])
    except OSError:
        pass
    return sorted(
        (address for address in found if any(ipaddress.ip_address(address) in network
                                             for network in PRIVATE_NETWORKS)),
        key=lambda address: (address != preferred, int(ipaddress.ip_address(address))),
    )[:16]


@dataclass(frozen=True)
class IncomingFile:
    id: str
    name: str
    sender: str
    size: int
    via: str


@dataclass(frozen=True)
class FileProgress:
    file: IncomingFile
    transferred: int
    state: str
    path: Path | None = None


class LocalFileUploadServer:
    def __init__(self, channel: dict, origin: str, received: ReceivedFiles, on_progress):
        self.channel_id = channel["id"]
        self.token = channel["token"]
        self.expires_at = channel["expiresAt"]
        self.origin = origin
        self.received = received
        self.on_progress = on_progress
        self.upload_slots = threading.BoundedSemaphore(2)
        self.server = self.make_server()
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, name="classroom-file-api", daemon=True)
        self.thread.start()

    def make_server(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            timeout = 20

            def log_message(self, format_string, *arguments):
                return

            def origin_allowed(self):
                return self.headers.get("Origin") == owner.origin

            def cors_headers(self):
                self.send_header("Access-Control-Allow-Origin", owner.origin)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                if self.headers.get("Access-Control-Request-Private-Network") == "true":
                    self.send_header("Access-Control-Allow-Private-Network", "true")
                self.send_header("Access-Control-Max-Age", "300")
                self.send_header("Vary", "Origin")

            def send_json(self, status: int, payload: dict):
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                if self.origin_allowed():
                    self.cors_headers()
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self):
                if urlsplit(self.path).path not in {"/probe", "/upload"} or not self.origin_allowed():
                    self.send_error(403)
                    return
                self.send_response(204)
                self.cors_headers()
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                url = urlsplit(self.path)
                nonce = parse_qs(url.query).get("nonce", [""])[0]
                if (url.path != "/probe" or not self.origin_allowed()
                        or not FILE_ID.fullmatch(nonce) or time.time() * 1000 >= owner.expires_at):
                    self.send_json(403, {"error": "invalid_probe"})
                    return
                self.send_json(200, {"proof": owner.sign("probe:" + nonce)})

            def do_POST(self):
                if self.path != "/upload":
                    self.send_json(404, {"error": "not_found"})
                    return
                if not self.origin_allowed():
                    self.send_error(403)
                    return
                try:
                    metadata = owner.upload_metadata(self.headers.get("Authorization", ""))
                except (ValueError, TypeError):
                    self.send_json(401, {"error": "file_channel_expired"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "-1"))
                except ValueError:
                    length = -1
                if (metadata["size"] != length
                        or self.headers.get_content_type() != "application/octet-stream"):
                    self.send_json(400, {"error": "invalid_file"})
                    return
                if not owner.upload_slots.acquire(blocking=False):
                    self.send_json(503, {"error": "receiver_busy"})
                    return
                try:
                    self.receive_upload(metadata)
                finally:
                    owner.upload_slots.release()

            def receive_upload(self, metadata):
                transfer = IncomingFile(metadata["id"], metadata["name"], metadata["senderName"],
                                        metadata["size"], "内网直传")
                if path := owner.received.existing(transfer.id):
                    self.send_json(201, {"ok": True, "name": path.name})
                    return
                content = bytearray()
                owner.on_progress(FileProgress(transfer, 0, "receiving"))
                try:
                    while len(content) < transfer.size:
                        chunk = self.rfile.read1(min(FILE_READ_BYTES, transfer.size - len(content)))
                        if not chunk:
                            raise ValueError("LAN upload ended early")
                        content.extend(chunk)
                        owner.on_progress(FileProgress(transfer, len(content), "receiving"))
                    path = owner.received.save(transfer.id, transfer.name, content,
                                               transfer.size, metadata["sha256"])
                except (OSError, ValueError) as error:
                    LOGGER.info("内网文件未能保存（%s）。", type(error).__name__)
                    owner.on_progress(FileProgress(transfer, len(content), "failed"))
                    self.send_json(400, {"error": "file_rejected"})
                    return
                owner.on_progress(FileProgress(transfer, transfer.size, "saved", path))
                self.send_json(201, {"ok": True, "name": path.name})

        server = ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        server.daemon_threads = True
        return server

    def sign(self, value: str) -> str:
        return hmac.new(self.token.encode("ascii"), value.encode("ascii"), hashlib.sha256).hexdigest()

    def upload_metadata(self, authorization: str) -> dict:
        match = re.fullmatch(r"OTC ([A-Za-z0-9_-]{1,2048})\.([a-f0-9]{64})", authorization)
        if not match or not hmac.compare_digest(self.sign("upload:" + match[1]), match[2]):
            raise ValueError("Invalid upload ticket")
        payload = match[1]
        data = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if (not isinstance(data, dict) or data.get("origin") != self.origin
                or type(data.get("expiresAt")) is not int
                or time.time() * 1000 >= min(data["expiresAt"], self.expires_at)
                or not FILE_ID.fullmatch(str(data.get("id", "")))
                or not FILE_SHA256.fullmatch(str(data.get("sha256", "")))
                or type(data.get("size")) is not int or not 0 <= data["size"] <= MAX_FILE_BYTES
                or not isinstance(data.get("name"), str) or not 1 <= len(data["name"]) <= FILE_NAME_LIMIT
                or not isinstance(data.get("senderName"), str) or not data["senderName"]):
            raise ValueError("Invalid upload metadata")
        return data

    def renew(self, expires_at: int) -> None:
        self.expires_at = expires_at

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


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
        self.file_api = ClassroomApi(api.settings)
        self.receipt = receipt
        self.received_files = ReceivedFiles(APP_DIR / "received_files")
        self.events = queue.Queue()
        self.popup_actions = queue.Queue()
        self.stopped = threading.Event()
        self.file_thread = None
        self.file_server = None
        self.file_channel_registration = 0.0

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

    def update_file_channel(self) -> None:
        channel = self.file_api.file_channel()
        if channel is None:
            if self.file_server is not None:
                self.file_server.close()
                self.file_server = None
            return

        if self.file_server is None or self.file_server.channel_id != channel["id"]:
            if self.file_server is not None:
                self.file_server.close()
            self.file_server = LocalFileUploadServer(
                channel, channel["origin"], self.received_files, self.report_file_progress,
            )
            self.file_channel_registration = 0.0
            LOGGER.info("已开启临时内网文件通道，监听端口 %d。", self.file_server.port)

        self.file_server.renew(channel["expiresAt"])
        if time.monotonic() >= self.file_channel_registration:
            self.file_api.register_file_channel(
                channel["id"], channel["token"], local_private_addresses(), self.file_server.port,
            )
            self.file_channel_registration = time.monotonic() + FILE_CHANNEL_REGISTER_SECONDS

    def report_file_progress(self, progress: FileProgress) -> None:
        if not self.stopped.is_set():
            self.events.put(("file-progress", progress))

    def receive_file(self, metadata: dict) -> None:
        sender = metadata.get("senderName")
        transfer = IncomingFile(metadata["id"], metadata["name"],
                                sender if isinstance(sender, str) and sender else "未知老师",
                                metadata["size"], "云端中转")
        if self.received_files.existing(transfer.id) is not None:
            self.file_api.acknowledge_file(transfer.id)
            return

        content = bytearray()
        self.report_file_progress(FileProgress(transfer, 0, "receiving"))

        def on_bytes(count):
            self.report_file_progress(FileProgress(transfer, len(content) + count, "receiving"))

        try:
            for index in range(metadata["chunkCount"]):
                if self.stopped.is_set():
                    return
                size = min(FILE_CHUNK_BYTES, transfer.size - len(content))
                content.extend(self.file_api.download_file_chunk(transfer.id, index, size, on_bytes))
            path = self.received_files.save(transfer.id, transfer.name, content, transfer.size, metadata["sha256"])
        except (RequestRejected, OSError, ValueError):
            self.report_file_progress(FileProgress(transfer, len(content), "retrying"))
            raise
        self.report_file_progress(FileProgress(transfer, transfer.size, "saved", path))
        LOGGER.info("已收到文件并保存到 %s。", path)
        self.file_api.acknowledge_file(transfer.id)

    def run_file_service(self) -> None:
        try:
            while not self.stopped.is_set():
                try:
                    self.update_file_channel()
                except (RequestRejected, OSError, ValueError) as error:
                    LOGGER.info("内网文件通道暂不可用（%s）。", type(error).__name__)
                try:
                    transfer = self.file_api.next_file()
                    if transfer is not None:
                        self.receive_file(transfer)
                except (RequestRejected, OSError, ValueError) as error:
                    LOGGER.info("文件接收暂不可用（%s）。", type(error).__name__)
                self.stopped.wait(POLL_SECONDS)
        finally:
            if self.file_server is not None:
                self.file_server.close()
                self.file_server = None

    def run(self) -> None:
        self.file_thread = threading.Thread(
            target=self.run_file_service, name="classroom-file-receiver", daemon=True,
        )
        self.file_thread.start()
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


class HistoryWindow:
    def __init__(self, owner, connection):
        self.api = ClassroomApi(connection)
        self.messages = {}
        self.message_ids = []
        self.current = None
        self.target = None
        self.replies = []
        self.history_before = None
        self.replies_before = None
        self.drafts = {}
        self.attempts = {}
        self.timer = None

        pixels, fonts = owner.pixels, owner.fonts
        self.window = window = tk.Toplevel(owner.root, bg=SURFACE)
        window.withdraw()
        window.title("通知历史")
        window.protocol("WM_DELETE_WINDOW", window.withdraw)
        left, top, right, bottom = primary_work_area(owner.root)
        width = min(pixels(860), round((right - left) * .94))
        height = min(pixels(620), round((bottom - top) * .9))
        window.geometry(f"{width}x{height}+{(left + right - width) // 2}+{(top + bottom - height) // 2}")
        window.minsize(min(width, pixels(560)), min(height, pixels(420)))

        panel = tk.Frame(window, bg=SURFACE, padx=pixels(18), pady=pixels(15))
        panel.pack(fill="both", expand=True)
        toolbar = tk.Frame(panel, bg=SURFACE)
        toolbar.pack(fill="x", pady=(0, pixels(12)))
        tk.Label(toolbar, text="通知历史", font=fonts["title"], fg=INK, bg=SURFACE).pack(side="left")
        self.refresh = owner.action(toolbar, "刷新", self.load_history)
        self.refresh.pack(side="right")

        content = tk.Frame(panel, bg=SURFACE)
        content.pack(fill="both", expand=True)
        content.columnconfigure(0, weight=1, uniform="history")
        content.columnconfigure(1, weight=2, uniform="history")
        content.rowconfigure(0, weight=1)
        sidebar = tk.Frame(content, bg=SURFACE)
        sidebar.grid(row=0, column=0, sticky="nsew", padx=(0, pixels(14)))
        thread = tk.Frame(content, bg=SURFACE)
        thread.grid(row=0, column=1, sticky="nsew")

        self.older_messages = owner.action(sidebar, "更早通知", lambda: self.load_history(self.history_before))
        self.older_messages.pack(side="bottom", fill="x", pady=(pixels(7), 0))
        list_scroll = ttk.Scrollbar(sidebar, orient="vertical")
        list_scroll.pack(side="right", fill="y")
        self.list = tk.Listbox(
            sidebar, width=1, bg=BACKGROUND, fg=INK, selectbackground=PALE, selectforeground=BLUE,
            font=fonts["small"], relief="flat", highlightthickness=1, highlightbackground=PALE,
            highlightcolor=BLUE, exportselection=False, yscrollcommand=list_scroll.set,
        )
        self.list.pack(side="left", fill="both", expand=True)
        self.list.bind("<<ListboxSelect>>", self.on_select)
        list_scroll.configure(command=self.list.yview)

        reading = tk.Frame(thread, bg=BACKGROUND)
        reading.pack(fill="both", expand=True)
        reply_scroll = ttk.Scrollbar(reading, orient="vertical")
        reply_scroll.pack(side="right", fill="y")
        self.thread_text = tk.Text(
            reading, width=1, height=1, bg=BACKGROUND, fg=INK, font=fonts["body"],
            wrap="word", borderwidth=0, padx=pixels(10), pady=pixels(8), spacing3=pixels(4),
            highlightthickness=1, highlightbackground=PALE, highlightcolor=BLUE,
            state="disabled", yscrollcommand=reply_scroll.set,
        )
        self.thread_text.pack(side="left", fill="both", expand=True)
        reply_scroll.configure(command=self.thread_text.yview)
        self.thread_text.tag_configure("sender", font=fonts["title"], foreground=INK)
        self.thread_text.tag_configure("label", font=fonts["button"], foreground=BLUE)
        self.thread_text.tag_configure("time", font=fonts["small"], foreground=MUTED)

        self.compose = tk.Frame(thread, bg=SURFACE)
        tk.Label(self.compose, text=f"回复老师（最多 {MAX_MESSAGE_LENGTH} 字）",
                 font=fonts["small"], fg=INK, bg=SURFACE).pack(anchor="w", pady=(pixels(7), pixels(2)))
        self.draft = tk.Text(
            self.compose, width=1, height=3, bg=BACKGROUND, fg=INK, font=fonts["body"],
            wrap="word", relief="flat", padx=pixels(8), pady=pixels(4),
            highlightthickness=1, highlightbackground=PALE, highlightcolor=BLUE,
        )
        self.draft.pack(fill="x")
        actions = tk.Frame(self.compose, bg=SURFACE)
        actions.pack(fill="x", pady=(pixels(5), 0))
        self.send = owner.action(actions, "发送回复", self.send_reply, primary=True)
        self.send.pack(side="right")
        self.older_replies = owner.action(actions, "更早回复", lambda: self.load_replies(self.replies_before))
        self.older_replies.pack(side="left")

        self.feedback = tk.StringVar(master=window)
        tk.Label(panel, textvariable=self.feedback, fg=MUTED, bg=SURFACE, font=fonts["small"],
                 wraplength=width - pixels(44), justify="left").pack(anchor="w", pady=(pixels(6), 0))
        self.render_thread()
        self.update_controls()

    def show(self, message=None):
        self.window.deiconify()
        self.window.lift()
        if message is not None:
            self.target = message
        if self.timer is None:
            self.load_history()

    def destroy(self):
        if self.timer is not None:
            self.window.after_cancel(self.timer)
        self.window.destroy()

    def update_controls(self):
        idle = self.timer is None
        states = (
            (self.refresh, idle), (self.list, idle),
            (self.older_messages, idle and self.history_before is not None),
            (self.draft, idle and self.current is not None), (self.send, idle and self.current is not None),
            (self.older_replies, idle and self.replies_before is not None),
        )
        for widget, enabled in states:
            widget.configure(state="normal" if enabled else "disabled")

    def request(self, operation, completed, failure):
        outcome = queue.SimpleQueue()

        def work():
            try:
                outcome.put((operation(), None))
            except (RequestRejected, OSError, ValueError) as error:
                outcome.put((None, error))

        def check():
            try:
                result, error = outcome.get_nowait()
            except queue.Empty:
                self.timer = self.window.after(60, check)
                return
            self.timer = None
            self.update_controls()
            if error is None:
                completed(result)
            else:
                if isinstance(error, RequestRejected):
                    failure_detail = f"（HTTP {error.code}，{error}）"
                else:
                    failure_detail = ""
                self.feedback.set(failure + failure_detail)
            self.open_target()

        self.timer = self.window.after(60, check)
        self.update_controls()
        threading.Thread(target=work, daemon=True, name="classroom-history").start()

    def open_target(self):
        if self.target is None or self.timer is not None:
            return
        message, self.target = self.target, None
        self.messages[message["id"]] = message
        self.select_message(message)

    def load_history(self, before=None):
        self.feedback.set("正在加载通知…")

        def loaded(page):
            items, self.history_before = page
            if before is None:
                self.messages.clear()
                if self.current is not None:
                    self.messages[self.current["id"]] = self.current
            self.messages.update((item["id"], item) for item in items)
            if before is None and self.target is None and items:
                self.target = self.current or items[0]
            self.render_messages()
            self.update_controls()
            self.feedback.set("")

        self.request(lambda: self.api.read_page("history", before), loaded, "无法加载通知，请刷新重试。")

    def render_messages(self):
        self.message_ids = sorted(self.messages, reverse=True)
        first_row = self.list.nearest(0) if self.list.size() else 0
        self.list.delete(0, "end")
        for index, message_id in enumerate(self.message_ids):
            message = self.messages[message_id]
            self.list.insert("end", f'{message["senderName"]}  {message_time(message)}')
            if index % 2 == 0:
                self.list.itemconfigure(index, background=SURFACE)
        self.list.yview(first_row)
        if self.current is not None:
            index = self.message_ids.index(self.current["id"])
            self.list.selection_set(index)
            self.list.activate(index)

    def on_select(self, _event):
        selected = self.list.curselection()
        if selected and self.timer is None:
            message = self.messages[self.message_ids[selected[0]]]
            if message != self.current:
                self.select_message(message)

    def select_message(self, message):
        if self.current is not None:
            self.drafts[self.current["id"]] = self.draft.get("1.0", "end-1c")
        self.current = message
        self.replies = []
        self.replies_before = None
        self.compose.pack(fill="x")
        self.draft.configure(state="normal")
        self.draft.delete("1.0", "end")
        self.draft.insert("1.0", self.drafts.get(message["id"], ""))
        self.render_messages()
        self.list.see(self.message_ids.index(message["id"]))
        self.render_thread()
        self.load_replies()

    def render_thread(self):
        text = self.thread_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        if self.current is None:
            text.insert("end", "暂无通知。", "time")
        else:
            text.insert("end", self.current["senderName"] + "\n", "sender")
            text.insert("end", message_time(self.current) + "\n\n", "time")
            text.insert("end", self.current["body"] + "\n\n")
            for reply in self.replies:
                text.insert("end", "教室回复  ", "label")
                text.insert("end", message_time(reply) + "\n", "time")
                text.insert("end", reply["body"] + "\n\n")
        text.configure(state="disabled")

    def load_replies(self, before=None, *, sent=False):
        message_id = self.current["id"]
        self.feedback.set("回复已发送，正在同步…" if sent else "正在加载回复…")

        def loaded(page):
            items, self.replies_before = page
            if before is None:
                self.replies = items
            else:
                self.replies.extend(items)
            first_line = self.thread_text.index("@0,0")
            self.render_thread()
            if before is not None:
                self.thread_text.yview(first_line)
            self.update_controls()
            self.feedback.set("回复已发送。" if sent else "")

        failure = "回复已发送。加载失败，请刷新重试。" if sent else "无法加载回复，请刷新重试。"
        self.request(lambda: self.api.read_page("replies", before, id=message_id), loaded, failure)

    def send_reply(self):
        message_id = self.current["id"]
        body = self.draft.get("1.0", "end-1c").strip()
        if not 1 <= len(body) <= MAX_MESSAGE_LENGTH or re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", body):
            self.feedback.set(f"请输入 1 至 {MAX_MESSAGE_LENGTH} 字的有效回复。")
            self.draft.focus_set()
            return
        attempt = self.attempts.get(message_id)
        if attempt is None or attempt[0] != body:
            attempt = self.attempts[message_id] = (body, str(uuid4()))
        self.feedback.set("正在发送回复…")

        def sent(_result):
            self.attempts.pop(message_id, None)
            self.draft.delete("1.0", "end")
            self.load_replies(sent=True)

        self.request(lambda: self.api.send_reply(message_id, *attempt), sent, "回复发送结果未确认，请重试。")

    def has_pending_reply(self) -> bool:
        current_id = self.current["id"] if self.current else None
        return (self.timer is not None
                or bool(self.draft.get("1.0", "end-1c").strip())
                or any(draft.strip() for message_id, draft in self.drafts.items() if message_id != current_id))


def file_size_text(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


class FileReceiptWindow:
    def __init__(self, owner, file: IncomingFile, dismiss, offset: int):
        self.window = window = tk.Toplevel(owner.root)
        window.withdraw()
        window.title("教室文件接收")
        window.attributes("-topmost", True)
        window.attributes("-toolwindow", True)
        window.resizable(False, False)
        window.configure(bg=SURFACE)
        window.protocol("WM_DELETE_WINDOW", dismiss)
        window.bind("<Escape>", dismiss)

        pixels = owner.pixels
        panel = tk.Frame(window, bg=SURFACE, padx=pixels(20), pady=pixels(16))
        panel.pack(fill="both", expand=True)
        self.heading = tk.Label(panel, text="正在接收文件", bg=SURFACE, fg=INK,
                                font=owner.fonts["title"])
        self.heading.pack(anchor="w")
        tk.Label(panel, text=file.name, bg=SURFACE, fg=INK, font=owner.fonts["body"],
                 wraplength=pixels(355), justify="left").pack(anchor="w", pady=(pixels(8), 0))
        self.sender = tk.Label(panel, bg=SURFACE, fg=MUTED, font=owner.fonts["small"],
                               wraplength=pixels(355), justify="left")
        self.sender.pack(anchor="w", pady=(pixels(3), pixels(12)))
        self.bar = ttk.Progressbar(panel, orient="horizontal", maximum=100)
        self.bar.pack(fill="x")
        self.detail = tk.Label(panel, bg=SURFACE, fg=MUTED, font=owner.fonts["small"])
        self.detail.pack(anchor="w", pady=(pixels(4), pixels(12)))
        actions = tk.Frame(panel, bg=SURFACE)
        actions.pack(fill="x")
        owner.action(actions, "关闭", dismiss).pack(side="right")
        self.folder = owner.action(actions, "打开收件文件夹", owner.open_received_files, primary=True)
        self.folder.pack(side="right", padx=(0, pixels(8)))
        self.folder.configure(state="disabled")

        window.update_idletasks()
        left, top, right, bottom = primary_work_area(owner.root)
        width, height = max(pixels(400), window.winfo_reqwidth()), window.winfo_reqheight()
        x = max(left, right - width - pixels(22 + offset))
        y = max(top, bottom - height - pixels(58 + offset))
        window.geometry(f"{width}x{height}+{x}+{y}")
        window.deiconify()
        window.lift()

    def update(self, progress: FileProgress) -> None:
        file = progress.file
        percent = (100 if progress.state == "saved" else
                   min(100, progress.transferred * 100 // file.size) if file.size else 0)
        headings = {
            "receiving": "正在接收文件",
            "saved": "已收到文件",
            "retrying": "下载中断，正在重试",
            "failed": "内网接收中断",
        }
        self.heading.configure(text=headings[progress.state])
        self.sender.configure(text=f"发送人  {file.sender}   ·   {file.via}")
        self.bar.configure(value=percent)
        detail = f"{file_size_text(progress.transferred)} / {file_size_text(file.size)}  ·  {percent}%"
        if progress.state == "saved":
            detail += "  ·  已校验并保存"
            self.folder.configure(state="normal")
        self.detail.configure(text=detail)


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
        self.history = None
        self.dismiss_popup = None
        self.file_windows = {}
        self.dismissed_files = set()
        self.active_files = set()
        self.visible = True
        self.quitting = False
        self.disposed = False
        self.start_in_tray = start_in_tray
        self.update_text = tk.StringVar(value=f"客户端 {updater.VERSION}")
        self.update_events = queue.SimpleQueue()
        self.update_lock = threading.Lock()
        self.update_busy = False
        self.update_cancel = threading.Event()
        self.update_source = load_update_source()
        self.update_address = tk.StringVar(value=self.update_source)
        self.update_feedback = tk.StringVar()
        self.update_buttons = []
        self.update_notice = False
        self.staged_update = None
        self.update_helper = None
        self.installing_update = False

        self.status = tk.StringVar(value="正在读取连接设置…")
        self.saved_connection = None
        self.address = tk.StringVar()
        self.token = tk.StringVar()
        self.access_id = tk.StringVar()
        self.access_secret = tk.StringVar()
        self.connection_label = tk.StringVar(value="尚未配置 Worker")
        self.error = tk.StringVar()
        self.popup_settings_file = state_dir / "popup-position.json"
        self.popup_settings = load_popup_settings(self.popup_settings_file)
        self.position_x = tk.StringVar()
        self.position_y = tk.StringVar()
        self.flash_count = tk.StringVar()
        self.border_width = tk.StringVar()
        self.popup_feedback = tk.StringVar()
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
        height = min(self.pixels(432), round((bottom - top) * .9))
        root.geometry(f"{width}x{height}+{(left + right - width) // 2}+{(top + bottom - height) // 2}")
        root.minsize(min(width, self.pixels(445)), min(height, self.pixels(425)))

        self.pages = {
            "home": self.build_home(),
            "client": self.build_client_settings(),
            "settings": self.build_settings(),
            "access": self.build_access_settings(),
            "updates": self.build_update_settings(),
        }
        try:
            initial = load_config()
        except ValueError as error:
            LOGGER.info("连接设置待填写。%s", error)
            self.error.set(str(error))
            self.status.set("尚未连接，请在连接设置中填写地址和令牌。")
            self.page = "settings"
        else:
            self.saved_connection = initial
            self.fill_connection(initial)
            if initial.device_token:
                self.connect(initial)
                self.page = "home"
            else:
                self.status.set("通知地址已保存，填写设备令牌后开始接收。")
                self.page = "settings"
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
        if FROZEN:
            root.after(5000, self.auto_check_update)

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
        self.update_feedback_label.configure(wraplength=self.pixels(450))
        self.popup_feedback_label.configure(wraplength=self.pixels(312))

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
        history_actions = tk.Frame(card, bg=SURFACE)
        history_actions.pack(anchor="w", pady=(self.pixels(14), 0))
        self.history_button = self.action(history_actions, "通知历史", self.open_history, primary=True)
        self.history_button.configure(state="disabled")
        self.history_button.pack(side="left")
        self.file_folder_button = self.action(history_actions, "收到的文件", self.open_received_files)
        self.file_folder_button.pack(side="left", padx=(self.pixels(8), 0))

        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "连接设置", lambda: self.switch_page("settings"), primary=True).pack(side="right")
        self.action(actions, "客户端设置", self.open_client_settings).pack(side="right", padx=(0, self.pixels(8)))
        self.minimize_button = self.action(actions, "最小化到托盘", self.minimize)
        self.minimize_button.pack(side="right", padx=(0, self.pixels(8)))

        update_row = tk.Frame(card, bg=SURFACE)
        update_row.pack(side="bottom", fill="x", pady=(0, self.pixels(8)))
        tk.Label(update_row, textvariable=self.update_text, font=self.fonts["small"],
                 fg=MUTED, bg=SURFACE).pack(side="left")
        self.action(update_row, "更新设置", self.open_update_settings).pack(side="right")
        if FROZEN:
            button = self.action(update_row, "检查更新", self.update_action)
            button.pack(side="right", padx=(0, self.pixels(8)))
            self.update_buttons.append(button)
        return page

    def build_client_settings(self):
        page, card = self.card()
        tk.Label(card, text="客户端设置", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")

        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "返回", lambda: self.switch_page("home")).pack(side="left")
        self.action(actions, "保存设置", self.save_popup_settings, primary=True).pack(side="right")
        self.action(actions, "预览", self.preview_popup).pack(side="right", padx=(0, self.pixels(6)))
        self.action(actions, "恢复右上角", self.reset_position).pack(side="right", padx=(0, self.pixels(6)))

        tk.Label(card, text="从主屏工作区左上角计算，留空则使用右上角。", font=self.fonts["small"],
                 fg=MUTED, bg=SURFACE).pack(anchor="w", pady=(self.pixels(5), 0))
        fields = tk.Frame(card, bg=SURFACE)
        fields.pack(fill="x")
        for column in range(2):
            fields.columnconfigure(column, weight=1, uniform="popup-fields")
        inputs = (
            ("X（像素）", self.position_x), ("Y（像素）", self.position_y),
            (f"闪动次数（1–{MAX_FLASH_COUNT}）", self.flash_count),
            ("红框宽度（像素）", self.border_width),
        )
        for index, (label, value) in enumerate(inputs):
            row, column = divmod(index, 2)
            field = tk.Frame(fields, bg=SURFACE)
            field.grid(row=row, column=column, sticky="ew", padx=(self.pixels(6) * column, 0))
            entry = self.form_entry(field, label, value, self.save_popup_settings)
            if index == 0:
                self.position_entry = entry

        self.popup_feedback_label = tk.Label(card, textvariable=self.popup_feedback, font=self.fonts["small"],
                                             fg=MUTED, bg=SURFACE, wraplength=self.pixels(312), justify="left")
        self.popup_feedback_label.pack(anchor="w", pady=(self.pixels(5), 0))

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
        self.address_entry = self.form_entry(card, "通知服务 URL", self.address, self.save_settings)
        self.form_entry(card, "设备令牌", self.token, self.save_settings, masked=True)
        tk.Label(card, text="可先保存通知地址，稍后再填写设备令牌。", font=self.fonts["small"],
                 fg=MUTED, bg=SURFACE).pack(anchor="w", pady=(self.pixels(5), 0))
        self.settings_feedback = self.connection_feedback(card)
        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "保存设置", self.save_settings, primary=True).pack(side="right")
        self.action(actions, "返回", self.cancel_settings).pack(side="right", padx=(0, self.pixels(8)))
        self.action(actions, "Access 服务认证", lambda: self.switch_page("access")).pack(side="left")
        self.action(actions, "更新设置", self.open_update_settings).pack(side="left", padx=(self.pixels(6), 0))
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
        self.action(actions, "保存设置", self.save_settings, primary=True).pack(side="right")
        self.action(actions, "返回连接设置", lambda: self.switch_page("settings")).pack(
            side="right", padx=(0, self.pixels(8)),
        )
        return page

    def build_update_settings(self):
        page, card = self.card()
        tk.Label(card, text="更新设置", font=self.fonts["title"], fg=INK, bg=SURFACE).pack(anchor="w")
        self.update_entry = self.form_entry(card, "更新清单 URL", self.update_address, self.save_update_source)
        self.update_feedback_label = tk.Label(card, textvariable=self.update_feedback, font=self.fonts["small"],
                                              fg=INK, bg=SURFACE, wraplength=self.pixels(450), justify="left")
        self.update_feedback_label.pack(anchor="w", pady=(self.pixels(8), 0))
        tk.Label(card, textvariable=self.update_text, font=self.fonts["small"], fg=MUTED,
                 bg=SURFACE).pack(anchor="w", pady=(self.pixels(8), 0))
        actions = tk.Frame(card, bg=SURFACE)
        actions.pack(side="bottom", fill="x")
        self.action(actions, "返回", lambda: self.switch_page(self.update_return_page)).pack(side="left")
        self.action(actions, "填入默认地址", lambda: self.update_address.set(updater.MANIFEST_URL)).pack(
            side="left", padx=(self.pixels(6), 0))
        self.action(actions, "保存更新源", self.save_update_source, primary=True).pack(side="right")
        if FROZEN:
            button = self.action(actions, "检查更新", self.update_action)
            button.pack(side="right", padx=(0, self.pixels(6)))
            self.update_buttons.append(button)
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
            elif page == "updates":
                self.update_entry.focus_set()

        self.page_animation.play(375, draw, finish)

    def open_client_settings(self) -> None:
        settings = self.popup_settings
        x, y = settings.position if settings.position is not None else ("", "")
        self.position_x.set(x)
        self.position_y.set(y)
        self.flash_count.set(settings.flash_count)
        self.border_width.set(settings.border_width)
        self.popup_feedback.set("")
        self.switch_page("client")
        self.update_startup("query")

    def position_draft(self) -> tuple[int, int] | None:
        x, y = self.position_x.get().strip(), self.position_y.get().strip()
        if not x and not y:
            return None
        if not all(re.fullmatch(r"[0-9]{1,9}", value) for value in (x, y)):
            raise ValueError("请输入两个非负整数坐标，或将两项留空。")
        return int(x), int(y)

    def popup_settings_draft(self) -> PopupSettings:
        position = self.position_draft()
        count, width = self.flash_count.get().strip(), self.border_width.get().strip()
        if not re.fullmatch(r"[0-9]{1,2}", count) or not 1 <= int(count) <= MAX_FLASH_COUNT:
            raise ValueError(f"闪动次数请输入 1–{MAX_FLASH_COUNT} 之间的整数。")
        if not re.fullmatch(r"[0-9]{1,2}", width) or not 1 <= int(width) <= MAX_BORDER_WIDTH:
            raise ValueError(f"红框宽度请输入 1–{MAX_BORDER_WIDTH} 之间的整数。")
        return PopupSettings(position, int(count), int(width))

    def reset_position(self) -> None:
        self.position_x.set("")
        self.position_y.set("")
        self.popup_feedback.set("点击「保存设置」恢复右上角。")

    def save_popup_settings(self) -> None:
        try:
            settings = self.popup_settings_draft()
            write_json(self.popup_settings_file, {
                "position": settings.position,
                "flash_count": settings.flash_count,
                "border_width": settings.border_width,
            })
        except ValueError as error:
            self.popup_feedback.set(str(error))
            return
        except OSError:
            self.popup_feedback.set("无法保存弹窗设置，请检查本地应用数据目录权限。")
            return
        self.popup_settings = settings
        self.popup_feedback.set("弹窗设置已保存，下条通知生效。")

    def preview_popup(self) -> None:
        if self.popup is not None:
            self.popup_feedback.set("请先关闭正在显示的通知。")
            return
        try:
            settings = self.popup_settings_draft()
        except ValueError as error:
            self.popup_feedback.set(str(error))
            return
        self.popup_feedback.set("")
        self.show_notification(None, None, settings)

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
        self.fill_connection(self.saved_connection)
        self.switch_page("home")

    def save_settings(self) -> None:
        if self.switching:
            return
        try:
            connection = validate_connection(
                self.address.get(), self.token.get(), self.access_id.get(), self.access_secret.get(),
                allow_unconfigured=True,
            )
            active = connection if connection.device_token else None
            if active != self.connection and (self.popup or (self.history and self.history.has_pending_reply())):
                raise ValueError("请先处理当前通知或回复，再保存连接设置。")
            if connection != self.saved_connection:
                save_config(connection)
                self.saved_connection = connection
            if active != self.connection:
                self.connect(active)
            elif not active:
                self.set_status("通知地址已保存，填写设备令牌后开始接收。")
        except ValueError as error:
            self.error.set(str(error))
            return
        except OSError:
            self.error.set("无法保存 config.json，请检查客户端目录的写入权限。")
            return
        self.error.set("")
        self.fill_connection(connection)
        self.switch_page("home")

    def connect(self, connection: ConnectionSettings | None) -> None:
        if self.history is not None:
            self.history.destroy()
            self.history = None
        previous_thread = self.receiver_thread
        if self.receiver is not None:
            self.receiver.stop()
        self.receiver = None
        self.connection = connection
        self.history_button.configure(state="normal" if connection else "disabled")
        self.connection_label.set(connection.origin if connection else "尚未配置通知连接")
        self.switching = True
        self.set_status("正在连接办公室通知…" if connection else "通知地址已保存，填写设备令牌后开始接收。")

        def start():
            if self.quitting:
                return
            if previous_thread and previous_thread.is_alive():
                self.root.after(75, start)
                return
            self.switching = False
            if connection is None:
                return
            LOGGER.info("连接通知服务 %s", connection.origin)
            self.receiver = Receiver(ClassroomApi(connection), PendingReceipt(self.state_dir, connection.origin))
            self.receiver_thread = threading.Thread(
                target=self.receiver.run, name="classroom-receiver", daemon=True,
            )
            self.receiver_thread.start()

        start()

    def open_history(self, message=None):
        if self.connection is None:
            return
        if self.history is None:
            self.history = HistoryWindow(self, self.connection)
        self.history.show(message)

    def open_received_files(self) -> None:
        directory = APP_DIR / "received_files"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            os.startfile(directory)
        except OSError as error:
            LOGGER.info("无法打开收到的文件目录。%s", error)
            self.set_status("无法打开收到的文件目录，请检查客户端所在目录的写入权限。")

    def auto_check_update(self) -> None:
        if not self.quitting:
            self.check_update()
            self.root.after(updater.CHECK_INTERVAL_MS, self.auto_check_update)

    def open_update_settings(self) -> None:
        self.update_return_page = self.page
        self.update_address.set(self.update_source)
        self.update_feedback.set("")
        self.switch_page("updates")

    def save_update_source(self) -> None:
        if self.update_helper is not None:
            self.update_feedback.set("请等待当前重启操作结束后再切换更新源。")
            return
        try:
            url = updater.service_url(self.update_address.get().strip() or updater.MANIFEST_URL).geturl()
            if url != self.update_source:
                write_json(UPDATE_CONFIG_FILE, {"manifest_url": url})
                self.update_source = url
                self.update_cancel.set()
                if self.staged_update is not None:
                    job = self.staged_update[1]
                    threading.Thread(target=updater.cleanup_job, args=(job,), daemon=True).start()
                    self.staged_update = None
                self.update_notice = False
                self.update_text.set(f"客户端 {updater.VERSION}")
                self.configure_updates(text="检查更新")
                if FROZEN:
                    self.check_update(manual=True)
        except ValueError:
            self.update_feedback.set("请填写完整的 HTTP 或 HTTPS 更新清单 URL。")
            return
        except OSError:
            self.update_feedback.set("无法保存更新源，请检查客户端目录的写入权限。")
            return
        self.update_address.set(self.update_source)
        self.update_feedback.set("更新源已保存。")

    def configure_updates(self, **options) -> None:
        for button in self.update_buttons:
            button.configure(**options)

    def check_update(self, *, manual=False) -> None:
        if self.quitting or self.update_busy or self.staged_update is not None:
            return
        self.update_busy = True
        self.update_cancel = cancelled = threading.Event()
        source = self.update_source
        self.configure_updates(state="disabled")
        if manual:
            self.update_text.set("正在检查并下载更新…")

        def work():
            staged = None
            error = None
            try:
                staged = updater.download_update(Path(sys.executable).resolve(), cancelled.is_set, source)
            except updater.REQUEST_ERRORS as failure:
                if not cancelled.is_set():
                    LOGGER.info("无法检查或下载更新（%s）。", type(failure).__name__)
                error = failure
            with self.update_lock:
                if not self.quitting:
                    self.update_events.put((staged, error, manual))
                    return
            if staged is not None:
                updater.cleanup_job(staged[1])

        threading.Thread(target=work, name="classroom-update-check", daemon=True).start()

    def receive_update(self) -> None:
        try:
            staged, error, manual = self.update_events.get_nowait()
        except queue.Empty:
            return
        self.update_busy = False
        self.configure_updates(state="normal")
        if self.update_cancel.is_set():
            if staged is not None:
                threading.Thread(target=updater.cleanup_job, args=(staged[1],), daemon=True).start()
            self.check_update(manual=True)
            return
        self.staged_update = staged
        if self.staged_update is not None:
            release, _job = self.staged_update
            self.update_text.set(f"{release.version} 已下载")
            self.configure_updates(text="重启更新")
            self.update_notice = True
        elif manual and error is not None:
            self.update_text.set("未能检查或下载，请稍后重试。")
        elif manual:
            self.update_text.set(f"{updater.VERSION} 已是最新版本")

    def update_blocked(self) -> bool:
        return (self.popup is not None or self.startup_busy
                or (self.history is not None and self.history.has_pending_reply()))

    def update_action(self) -> None:
        if self.staged_update is None:
            self.check_update(manual=True)
            return
        if self.update_blocked():
            self.update_text.set("请先处理当前通知或回复。")
            return
        release, job = self.staged_update
        if not messagebox.askokcancel("重启更新", f"更新到 {release.version} 并重启教室通知？",
                                     detail=release.notes, parent=self.root):
            return
        if self.quitting or self.update_blocked() or self.staged_update != (release, job):
            return
        try:
            self.update_helper = updater.start_install(job, Path(sys.executable).resolve(), tray=self.start_in_tray)
        except OSError as error:
            LOGGER.info("无法启动更新程序。%s", error)
            self.update_text.set("无法启动更新程序，请重试。")
            return
        self.configure_updates(state="disabled")
        self.update_text.set("正在准备重启…")
        deadline = time.monotonic() + 55

        def restart():
            if self.quitting:
                return
            try:
                if self.update_helper.poll() is not None:
                    for name in ("armed", "cancel"):
                        (job / name).unlink(missing_ok=True)
                    raise OSError("Updater exited before approval")
                if (job / "armed").exists() and not self.update_blocked() and not (job / "cancel").exists():
                    (job / "install").touch()
                    self.installing_update = True
                    self.close()
                    return
                if time.monotonic() >= deadline:
                    (job / "cancel").touch(exist_ok=True)
                elif (job / "armed").exists():
                    self.update_text.set("处理完当前通知或回复后重启。")
            except OSError as error:
                LOGGER.info("未能交接更新。%s", error)
                self.update_text.set("未能开始更新，请重试。")
                if self.update_helper.poll() is None:
                    self.root.after(500, restart)
                    return
                self.configure_updates(state="normal")
                self.update_helper = None
                return
            self.root.after(100, restart)

        self.root.after(100, restart)

    def show_update_result(self, job: Path, attempts=100) -> None:
        messages = {
            "installed": f"已更新到 {updater.VERSION}",
            "restored": "新版启动失败，已恢复上一版。",
            "unchanged": "更新未完成，当前版本已重新启动。",
        }
        try:
            result = (job / "result").read_text(encoding="ascii")
        except OSError:
            result = ""
        if result in messages:
            self.update_text.set(messages[result])
            threading.Thread(target=updater.cleanup_job, args=(job,), daemon=True).start()
        elif attempts:
            self.root.after(200, self.show_update_result, job, attempts - 1)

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
                    elif event == "file-progress":
                        self.show_file_progress(data)
                    else:
                        self.show_notification(data, receiver, self.popup_settings)
            except queue.Empty:
                pass
        if FROZEN and not self.quitting:
            if self.update_busy:
                self.receive_update()
            if self.update_notice and not self.update_blocked():
                self.update_notice = False
                if self.root.state() != "normal" and self.tray.added and self.tray.hwnd:
                    post_message(self.tray.hwnd, self.tray.UPDATE_NOTICE, 0, 0)
        self.root.after(75, self.receive_events)

    def show_file_progress(self, progress: FileProgress) -> None:
        file = progress.file
        if progress.state == "receiving":
            self.active_files.add(file.id)
        else:
            self.active_files.discard(file.id)
        if progress.state == "saved":
            self.set_status(f"已收到文件「{file.name}」")
        if file.id in self.dismissed_files:
            if progress.state in {"saved", "failed"}:
                self.dismissed_files.discard(file.id)
            return
        if file.id not in self.file_windows:
            def dismiss(_event=None):
                self.file_windows.pop(file.id).window.destroy()
                if file.id in self.active_files:
                    self.dismissed_files.add(file.id)

            offset = 20 * (len(self.file_windows) % 4)
            self.file_windows[file.id] = FileReceiptWindow(self, file, dismiss, offset)
        self.file_windows[file.id].update(progress)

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
                          settings: PopupSettings) -> None:
        if self.preview is not None:
            self.preview.destroy()
        preview = message is None
        popup = tk.Toplevel(self.root)
        if preview:
            self.preview = popup
        else:
            self.popup = popup
        popup.withdraw()
        title = "通知弹窗预览" if preview else "办公室通知"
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
        popup.minsize(min(round(width * .85), pixels(340)), min(round(height * .81), pixels(245)))

        border_width = max(1, pixels(settings.border_width))
        border = tk.Canvas(popup, bg=SURFACE, borderwidth=0, highlightthickness=0)
        border.pack(fill="both", expand=True)
        rings = [border.create_rectangle(0, 0, 0, 0, width=1, outline=SURFACE)
                 for _ in range(border_width)]

        def fit_border(event):
            for inset, ring in enumerate(rings):
                border.coords(ring, inset, inset, event.width - 1 - inset, event.height - 1 - inset)

        def color_border(strength):
            for inset, ring in enumerate(rings):
                color = blend_color(SURFACE, ALERT_RED, strength * (1 - inset / border_width))
                border.itemconfigure(ring, outline=color)

        def flash_border(remaining):
            def next_flash():
                if remaining > 1:
                    flash_border(remaining - 1)

            border_motion.play(FLASH_DURATION_MS, color_border, next_flash,
                               easing=lambda progress: (1 - math.cos(math.tau * progress)) / 2, fps=30)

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
        meta = tk.Frame(header, bg=SURFACE)
        meta.pack(fill="x")
        tk.Label(meta, text="发送人", font=face(13, "bold"), fg=BLUE, bg=SURFACE).pack(side="left")
        if preview:
            sender_name = "示例老师"
            sent_at = "位置预览"
            body = "移到合适的位置后，点击「使用此位置」回填坐标。"
        else:
            sender_name = message["senderName"]
            sent_at = message_time(message)
            body = message["body"]
        tk.Label(meta, text=sent_at, font=face(13), fg=MUTED, bg=SURFACE).pack(side="right")
        sender_font = tkfont.Font(popup, family=FONT, size=-pixels(27), weight="bold")
        sender = tk.Label(header, text=sender_name, font=sender_font, fg=INK, bg=SURFACE, justify="left")
        sender.pack(anchor="w", pady=(pixels(3), 0))
        sender_width = sender_font.measure(sender_name)

        def fit_sender(event):
            available = max(1, event.width - 2 * pixels(21))
            sender_font.configure(size=-pixels(18 if sender_width > 2 * available else 27))
            sender.configure(wraplength=available)

        header.bind("<Configure>", fit_sender)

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
            if motion_enabled():
                flash_border(settings.flash_count)
            else:
                color_border(1.0)

        def finish_close():
            popup.destroy()
            if receiver is not None:
                receiver.popup_actions.put("closed")

        def use_preview_position():
            x, y, _, _ = window_bounds(popup)
            work_left, work_top, work_right, work_bottom = primary_work_area(self.root)
            self.position_x.set(max(0, min(x, work_right - outer_width) - work_left))
            self.position_y.set(max(0, min(y, work_bottom - outer_height) - work_top))
            self.popup_feedback.set("坐标已填写，点击「保存设置」应用。")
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
        else:
            def reply():
                dismiss()
                self.open_history(message)

            reply_button = tk.Button(footer, text="回复老师", command=reply, font=face(14, "bold"),
                                     bg=BACKGROUND, fg=INK, activebackground=PALE, relief="flat",
                                     padx=pixels(12), pady=pixels(5),
                                     highlightthickness=max(1, pixels(1)), highlightcolor=BLUE)
            reply_button.pack(side="right", padx=(0, pixels(8)))

        popup.bind("<Escape>", dismiss)
        popup.bind("<Destroy>", cancel_popup_animations, add="+")
        popup.protocol("WM_DELETE_WINDOW", dismiss)
        popup.deiconify()
        popup.update_idletasks()
        freeze_layout()
        _, _, outer_width, outer_height = window_bounds(popup)
        position = settings.position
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
        with self.update_lock:
            self.quitting = True
            self.update_cancel.set()
            staged = self.staged_update
            if self.update_busy:
                try:
                    staged, _error, _manual = self.update_events.get_nowait()
                except queue.Empty:
                    pass
        if staged is not None and not self.installing_update:
            job = staged[1]
            if self.update_helper is None or self.update_helper.poll() is not None:
                updater.cleanup_job(job)
            else:
                try:
                    (job / "cancel").touch(exist_ok=True)
                except OSError as error:
                    LOGGER.info("未能取消更新交接。%s", error)
        self.window_animation.cancel()
        self.page_animation.cancel()
        self.status_animation.cancel()
        if self.history is not None:
            self.history.destroy()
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
    arguments = sys.argv[1:]
    start_in_tray = "--tray" in arguments
    arguments = [value for value in arguments if value != "--tray"]
    update_job = None
    update_probe = False
    if FROZEN and arguments:
        if len(arguments) == 3 and arguments[0] == "--apply-update" and arguments[2].isdecimal():
            updater.apply_update(Path(arguments[1]), int(arguments[2]), tray=start_in_tray)
            return
        update_probe = arguments[0] == "--update-ready"
        if update_probe or arguments[0] == "--update-result":
            if (len(arguments) != (3 if update_probe else 2)
                    or update_probe and arguments[2] != str(updater.BUILD)):
                return
            update_job = Path(arguments[1])
            if not updater.valid_job(update_job, Path(sys.executable).resolve()):
                return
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
        if not start_in_tray and not update_probe:
            messagebox.showerror("教室通知", "接收端已经运行，或本地状态目录不可写。", parent=root)
        root.destroy()
        return

    with instance_lock:
        window = ClassroomWindow(root, state_dir, start_in_tray=start_in_tray)
        if update_job is not None:
            if update_probe:
                root.after(500, (update_job / "ready").touch)
            root.after(750, window.show_update_result, update_job)
        try:
            root.mainloop()
        except KeyboardInterrupt:
            window.dispose()
        LOGGER.info("接收端已退出。")


if __name__ == "__main__":
    if sys.stderr is not None:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    main()
