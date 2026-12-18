from __future__ import annotations

import base64
import ctypes
import json
import os
import subprocess
import sys
import math
import queue
import random
import re
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from adb_controller import ADBController, ADBError
from video_stream import H264Stream, StreamError

try:  # 可选依赖：拖放文件到手机画面（缺了不影响其他功能，可用菜单选文件）
    from tkinterdnd2 import DND_FILES, DND_TEXT, TkinterDnD
except Exception:  # pragma: no cover
    DND_FILES = DND_TEXT = None
    TkinterDnD = None

try:
    import lab_features
except Exception:  # pragma: no cover
    lab_features = None

try:  # 副脑：自然语言指挥 / 盯梢 / 语音播报（缺了不影响主界面）
    import phone_brain
except Exception:  # pragma: no cover
    phone_brain = None


# 定时任务要在无人值守时跑，所以锁屏密码必须跨进程存活。落盘前用 Windows DPAPI
# 加密（密钥绑当前用户，拷到别的机器/别的账户都解不开），绝不写明文。
SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"


# ---------------------------------------------------------------- 密码加密（DPAPI）
class _BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _dpapi(data: bytes, protect: bool) -> bytes | None:
    """True=加密，False=解密。非 Windows 返回 None，调用方自行降级。"""
    if not sys.platform.startswith("win"):
        return None
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    src, out = _blob(data), _BLOB()
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)
        )
    if not ok:
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def encrypt_secret(text: str) -> str:
    """加密成 base64 串；失败返回空串，由调用方决定怎么退化。"""
    blob = _dpapi(text.encode("utf-8"), True)
    return base64.b64encode(blob).decode("ascii") if blob else ""


def decrypt_secret(token: str) -> str | None:
    try:
        blob = _dpapi(base64.b64decode(token), False)
    except (ValueError, TypeError):
        return None
    return blob.decode("utf-8", "replace") if blob else None

DEFAULT_SETTINGS: dict = {
    "pin": "0000",
    "pattern": False,
    "last_device": "",
    # 连过的无线地址都记下来：手机 IP 没变、但程序重开或电脑重启后就找不到它了，
    # 这里就是那份「存过的 IP」清单。最新的排前面。
    # [{"serial": "192.168.1.100:5555", "model": "SM_G9750", "last_seen": "2026-12-11 09:20"}]
    "wifi_history": [],
    "schedule": {
        "enabled": False,
        # 每个时间点一条：想早上和下班各跑一次就加两条
        # [{"hour": 8, "minute": 50, "mode": "workday", "last_run": ""}]
        # 区间随机的那条多三个字段：rand / end_hour / end_minute
        "entries": [],
    },
    # 副脑：语音播报 / 警觉（新验证码自动播报）
    "brain_voice": True,
    "brain_awake": True,
}

MAX_WIFI_HISTORY = 8

SCHEDULE_MODES: list[tuple[str, str]] = [
    ("workday", "工作日（法定节假日休 · 调休补班上）"),
    ("everyday", "每天"),
    ("once", "只跑一次"),
]

MODE_SHORT = {"workday": "工作日", "everyday": "每天", "once": "一次"}

PICK_FMT = "%Y-%m-%d %H:%M"


# ---------------------------------------------------------------- 法定节假日 / 调休（2026–2027）
# 依据：国务院办公厅 2026 年（2025-11-04 发布）、2027 年（2026-11-05 发布）
# 《部分节假日安排的通知》。只作用于「工作日」模式：放假日期跳过，调休补班的周末照常。
_CN_HOLIDAY_RANGES: list[tuple[str, str]] = [
    # 2026
    ("2026-01-01", "2026-01-03"),  # 元旦
    ("2026-02-15", "2026-02-23"),  # 春节
    ("2026-04-04", "2026-04-06"),  # 清明
    ("2026-05-01", "2026-05-05"),  # 劳动节
    ("2026-06-19", "2026-06-21"),  # 端午
    ("2026-09-25", "2026-09-27"),  # 中秋
    ("2026-10-01", "2026-10-07"),  # 国庆
    # 2027
    ("2027-01-01", "2027-01-03"),  # 元旦
    ("2027-02-05", "2027-02-13"),  # 春节
    ("2027-04-03", "2027-04-05"),  # 清明
    ("2027-05-01", "2027-05-05"),  # 劳动节
    ("2027-06-09", "2027-06-09"),  # 端午
    ("2027-09-15", "2027-09-15"),  # 中秋
    ("2027-10-01", "2027-10-07"),  # 国庆
]
_CN_MAKEUP_DAYS: set[str] = {
    # 2026 调休上班的周末
    "2026-01-04", "2026-02-14", "2026-02-28", "2026-05-09", "2026-09-20", "2026-10-10",
    # 2027 调休上班的周末
    "2027-01-31", "2027-02-14", "2027-05-08", "2027-09-26", "2027-10-09",
}


def _expand_date_ranges(ranges: list[tuple[str, str]]) -> set[str]:
    days: set[str] = set()
    for start, end in ranges:
        cur = datetime.strptime(start, "%Y-%m-%d")
        stop = datetime.strptime(end, "%Y-%m-%d")
        while cur <= stop:
            days.add(f"{cur:%Y-%m-%d}")
            cur += timedelta(days=1)
    return days


CN_HOLIDAY_OFF: set[str] = _expand_date_ranges(_CN_HOLIDAY_RANGES)
CN_CALENDAR_YEARS = (2026, 2027)


def is_cn_holiday(day: datetime) -> bool:
    """这一天是不是国家法定放假日（含春节/国庆长假里的调休假期）。"""
    return f"{day:%Y-%m-%d}" in CN_HOLIDAY_OFF


def is_cn_workday(day: datetime) -> bool:
    """工作日：平时周一至周五；法定假日跳过；调休补班的周末算上班。"""
    key = f"{day:%Y-%m-%d}"
    if key in _CN_MAKEUP_DAYS:
        return True
    if key in CN_HOLIDAY_OFF:
        return False
    return day.weekday() < 5


def normalize_entry(raw: dict) -> dict | None:
    """把一条定时配置洗成固定形状，脏数据返回 None（用完就丢）。

    区间随机的条目多三个字段：`rand` / `end_hour` / `end_minute`，外加一个
    `pick`（当天抽中的执行时刻，"2026-12-11 08:26"）。`pick` 必须留住——界面显示的
    「下次 08:26」和实际触发的时刻得是同一个，不能每读一遍就重抽一次。
    """
    try:
        hour = int(raw.get("hour"))
        minute = int(raw.get("minute"))
    except (TypeError, ValueError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    mode = raw.get("mode")
    if mode not in dict(SCHEDULE_MODES):
        mode = "workday"
    entry = {
        "hour": hour,
        "minute": minute,
        "mode": mode,
        "last_run": str(raw.get("last_run") or ""),
    }

    rand = bool(raw.get("rand"))
    end_hour = end_minute = 0
    if rand:
        try:
            end_hour = int(raw.get("end_hour"))
            end_minute = int(raw.get("end_minute"))
        except (TypeError, ValueError):
            rand = False
        else:
            if not (0 <= end_hour <= 23 and 0 <= end_minute <= 59):
                rand = False
            elif (end_hour, end_minute) <= (hour, minute):
                # 区间必须往后：08:30~08:20 这种是填错了，直接当普通时间点
                rand = False
    if rand:
        entry["rand"] = True
        entry["end_hour"] = end_hour
        entry["end_minute"] = end_minute
        pick = str(raw.get("pick") or "")
        if len(pick) == 16:
            entry["pick"] = pick
    return entry


_TRAY_WINDOWS: dict[int, "HotkeyThread"] = {}

WNDPROC_TYPE = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t
)


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC_TYPE),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HANDLE),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _NOTIFYICONDATAW(ctypes.Structure):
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
        ("guidItem", _GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class HotkeyThread(threading.Thread):
    """全局热键（老板键）+ 系统托盘：同一个 Win32 消息循环线程。

    - 热键：`RegisterHotKey(None, ...)` 把 WM_HOTKEY 投到注册它的线程队列，必须自己 GetMessage；
      触发后只往 app 的 events 塞 ("hotkey", name)，由 Tk 主线程处理，不跨线程碰控件。
    - 托盘：建一个隐藏窗口接收托盘回调（Shell_NotifyIconW），左键/右键只塞
      ("tray", "show" / "menu") 给 Tk；右键菜单用 tk.Menu 在 Tk 线程弹出，退出/恢复都在主线程做。
    """

    MOD_ALT = 0x0001
    MOD_CONTROL = 0x0002
    MOD_SHIFT = 0x0004
    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    WM_DESTROY = 0x0002
    WM_TRAY = 0x8001  # WM_APP + 1
    TRAY_UID = 1
    NIM_ADD = 0x00000000
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205
    WM_CONTEXTMENU = 0x007B

    def __init__(self, events: queue.Queue, groups: list, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.events = events
        # groups: [(name, [(hotkey_id, modifiers, virtual_key, label), ...])]
        # 同一 name 按顺序试，谁先注册成功用谁（首选键可能被别的软件占了，比如输入法/截图）
        self.groups = groups
        self.stop_event = stop_event
        self._tid: int | None = None
        self._hwnd = None
        self._wndproc_ref = None
        self._hIcon = None
        self._nid: _NOTIFYICONDATAW | None = None
        self._tray_added = False
        self._user32 = None
        self._shell32 = None
        self._taskbar_created_msg = 0

    # ------------------------------------------------------------ Win32 声明
    @staticmethod
    def _configure(user32, kernel32, shell32) -> None:
        DWORD, UINT, BOOL, HWND = wintypes.DWORD, wintypes.UINT, wintypes.BOOL, wintypes.HWND
        LONG_PTR, SIZE_T = ctypes.c_ssize_t, ctypes.c_size_t
        user32.RegisterHotKey.argtypes = [HWND, ctypes.c_int, UINT, UINT]
        user32.RegisterHotKey.restype = BOOL
        user32.UnregisterHotKey.argtypes = [HWND, ctypes.c_int]
        user32.UnregisterHotKey.restype = BOOL
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, UINT, UINT, UINT]
        user32.PeekMessageW.restype = BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), HWND, UINT, UINT]
        user32.GetMessageW.restype = ctypes.c_int
        user32.PostThreadMessageW.argtypes = [DWORD, UINT, SIZE_T, LONG_PTR]
        user32.PostThreadMessageW.restype = BOOL
        user32.PostQuitMessage.argtypes = [ctypes.c_int]
        user32.PostQuitMessage.restype = None
        user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        user32.CreateWindowExW.argtypes = [
            DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            HWND, ctypes.c_void_p, wintypes.HINSTANCE, ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = HWND
        user32.DefWindowProcW.argtypes = [HWND, UINT, SIZE_T, LONG_PTR]
        user32.DefWindowProcW.restype = LONG_PTR
        user32.DestroyWindow.argtypes = [HWND]
        user32.DestroyWindow.restype = BOOL
        user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadCursorW.restype = ctypes.c_void_p
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, UINT, ctypes.c_int, ctypes.c_int, UINT]
        user32.LoadImageW.restype = ctypes.c_void_p
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = ctypes.c_void_p
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = UINT
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = LONG_PTR
        shell32.Shell_NotifyIconW.argtypes = [DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
        shell32.Shell_NotifyIconW.restype = BOOL
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    # ------------------------------------------------------------ 托盘
    def _load_icon(self, user32):
        icon_file = Path(__file__).resolve().parent / "assets" / "tray.ico"
        icon = None
        if icon_file.exists():
            # IMAGE_ICON = 1, LR_LOADFROMFILE = 0x10
            icon = user32.LoadImageW(None, str(icon_file), 1, 0, 0, 0x0010)
        if not icon:
            icon = user32.LoadIconW(None, ctypes.c_void_p(32512))  # IDI_APPLICATION 兜底
        return icon

    def _create_tray_window(self, user32, kernel32):
        hinst = kernel32.GetModuleHandleW(None)
        self._wndproc_ref = WNDPROC_TYPE(self._wnd_proc)
        wc = _WNDCLASSW()
        wc.style = 0
        wc.lpfnWndProc = self._wndproc_ref
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = 0
        wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(32512))  # IDC_ARROW
        wc.hbrBackground = 0
        wc.lpszMenuName = None
        wc.lpszClassName = "PhoneMirrorTrayWnd"
        user32.RegisterClassW(ctypes.byref(wc))
        hwnd = user32.CreateWindowExW(
            0, "PhoneMirrorTrayWnd", "PhoneMirrorTray",
            0, 0, 0, 0, 0, None, None, hinst, None,
        )
        if not hwnd:
            return None
        self._hwnd = int(hwnd)
        _TRAY_WINDOWS[self._hwnd] = self
        return hwnd

    def _tray_add(self) -> bool:
        if not self._hwnd or self._shell32 is None or not self._hIcon:
            return False
        nid = _NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(_NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = self.TRAY_UID
        nid.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        nid.hIcon = self._hIcon
        nid.szTip = "PhoneMirror · 右键显示主窗口 / 退出"
        self._nid = nid
        for _ in range(6):
            if self._shell32.Shell_NotifyIconW(self.NIM_ADD, ctypes.byref(nid)):
                self._tray_added = True
                return True
            time.sleep(0.25)
        return False

    def _tray_remove(self) -> None:
        if self._tray_added and self._shell32 is not None and self._nid is not None:
            try:
                self._shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(self._nid))
            except Exception:
                pass
        self._tray_added = False

    def _wnd_proc(self, hwnd, msg, wparam, lparam):
        if msg == self.WM_TRAY:
            code = int(lparam) & 0xFFFF
            if code in (self.WM_RBUTTONUP, self.WM_CONTEXTMENU):
                self.events.put(("tray", "menu"))
            elif code in (self.WM_LBUTTONUP, self.WM_LBUTTONDBLCLK):
                self.events.put(("tray", "show"))
            return 0
        if self._taskbar_created_msg and msg == self._taskbar_created_msg:
            # 资源管理器重启（Explorer 崩溃/重启）托盘会被清空，重新挂上
            self._tray_added = False
            self._tray_add()
            return 0
        if msg == self.WM_DESTROY:
            try:
                ctypes.windll.user32.PostQuitMessage(0)
            except Exception:
                pass
            return 0
        try:
            return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)
        except Exception:
            return 0

    # ------------------------------------------------------------ 主循环
    def run(self) -> None:
        if not sys.platform.startswith("win"):
            return
        try:
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            kernel32 = ctypes.windll.kernel32
            self._user32, self._shell32 = user32, shell32
            self._configure(user32, kernel32, shell32)
            msg = wintypes.MSG()
            # 先摸一次消息队列，确保 PostThreadMessage / 热键有地方投递
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self._tid = kernel32.GetCurrentThreadId()
            try:
                self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")
            except Exception:
                self._taskbar_created_msg = 0

            # 托盘不依赖热键：哪怕热键全被占，也要有图标能恢复/退出
            try:
                self._hIcon = self._load_icon(user32)
                hwnd = self._create_tray_window(user32, kernel32)
                if hwnd and self._tray_add():
                    self.events.put(("tray_ready", True))
                else:
                    self.events.put(("tray_error", "托盘图标创建失败（热键仍可用）"))
            except Exception as exc:
                self.events.put(("tray_error", f"托盘初始化异常：{exc}"))

            mapping: dict[int, str] = {}
            labels: dict[str, str] = {}
            for name, choices in self.groups:
                for hid, mods, vk, label in choices:
                    if hid in mapping:
                        continue
                    if user32.RegisterHotKey(None, hid, mods, vk):
                        mapping[hid] = name
                        labels[name] = label
                        break
                else:
                    self.events.put(("hotkey_error", name))
            self.events.put(("hotkeys_ready", labels))
            while not self.stop_event.is_set():
                got = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if got <= 0:
                    break
                if msg.message == self.WM_HOTKEY:
                    if msg.wParam in mapping:
                        self.events.put(("hotkey", mapping[msg.wParam]))
                else:
                    # 托盘回调等窗口消息必须 Dispatch 才会进 _wnd_proc（GetMessage 只取不派发）
                    user32.DispatchMessageW(ctypes.byref(msg))
            for hid in mapping:
                user32.UnregisterHotKey(None, hid)
            self._tray_remove()
            if self._hwnd:
                _TRAY_WINDOWS.pop(self._hwnd, None)
                try:
                    user32.DestroyWindow(self._hwnd)
                except Exception:
                    pass
                self._hwnd = None
        except Exception as exc:  # 热键/托盘不可用不该影响主功能
            self.events.put(("hotkey_error", f"热键线程异常：{exc}"))

    def stop(self) -> None:
        """让阻塞在 GetMessage 的线程退出（PostThreadMessage 投 WM_QUIT）。"""
        tid = self._tid
        if not tid or not sys.platform.startswith("win"):
            return
        try:
            ctypes.windll.user32.PostThreadMessageW(tid, self.WM_QUIT, 0, 0)
        except Exception:
            pass


class CaptureThread(threading.Thread):
    """Device supervisor: picks a live video stream or stills, guards the link.

    The video path is the default because a stills frame of a photo wallpaper
    is a 6 MB PNG (~2.5 s); the H.264 session pushes deltas at ~35 fps instead.
    Stills stay available as the compatibility fallback.
    """

    def __init__(
        self,
        controller: ADBController,
        serial_getter,
        events: queue.Queue,
        stop_event: threading.Event,
        frame_sink,
        mode_getter,
        stream_size_getter,
    ):
        super().__init__(daemon=True)
        self.controller = controller
        self.serial_getter = serial_getter
        self.events = events
        self.stop_event = stop_event
        self.frame_sink = frame_sink
        self.mode_getter = mode_getter
        self.stream_size_getter = stream_size_getter
        self._stream: H264Stream | None = None
        self.stream_failures = 0
        # 主动打断（切模式、一键解锁后恢复）和"真的断了"必须区分开，
        # 否则每次正常打断都会误记一次失败，两次之后就被降级成截图模式。
        self._interrupted = False
        # 一键流程解锁成功后用它把锁屏轮询立刻叫醒，省掉 2 秒等待 + 一次 dumpsys
        self._resume = threading.Event()
        # 老板键隐身：暂停取流（视频会话断开、不再抓截图），恢复后自动接着推
        self._paused = threading.Event()

    def resume_now(self) -> None:
        """一键流程解锁成功后调用：立刻跳出锁屏轮询、重开视频流。"""
        self._resume.set()

    def pause(self) -> None:
        """隐身期间彻底停止取流，不在后台空耗带宽与电量。"""
        self._paused.set()
        self.interrupt()

    def unpause(self) -> None:
        self._paused.clear()
        self._interrupted = False

    def interrupt(self) -> None:
        """Break the current video session so the loop re-reads the mode."""
        self.stream_failures = 0
        self._interrupted = True
        stream, self._stream = self._stream, None
        if stream:
            stream.stop()

    def _stream_session(self, serial: str) -> str:
        size = self.stream_size_getter()
        bitrate = "16M" if size[0] >= 1080 else "8M"
        stream = H264Stream(self.controller.adb_path, serial, size, bitrate=bitrate)
        self._stream = stream
        finish = threading.Event()
        reason = ["timeout"]

        def watchdog() -> None:
            # screenrecord keeps running while the keyguard is up but ships no
            # viewable pixels, and a dropped cable ends the pipe silently.
            ticks = 0
            while not finish.wait(1.5):
                if finish.is_set() or self.stop_event.is_set():
                    return
                ticks += 1
                try:
                    if self.controller.is_locked(serial):
                        reason[0] = "locked"
                        self.events.put(("locked", True))
                        stream.stop()
                        return
                    if ticks % 2 == 0 and not self.controller.device_present(serial):
                        reason[0] = "link"
                        self.events.put(("link", True))
                        stream.stop()
                        return
                except ADBError:
                    pass

        threading.Thread(target=watchdog, daemon=True).start()
        try:
            stream.start()
            for arr in stream.frames():
                if self.stop_event.is_set() or self._paused.is_set():
                    reason[0] = "stopped"
                    if self._paused.is_set():
                        self._interrupted = True
                    break
                self.frame_sink(arr, stream.width, stream.height)
        except StreamError as exc:
            reason[0] = "error"
            self.events.put(("stream_error", str(exc)))
        except Exception as exc:  # never let one session take the app down
            reason[0] = "error"
            self.events.put(("stream_error", f"视频流异常：{exc}"))
        finally:
            finish.set()
            stream.stop()
            if self._stream is stream:
                self._stream = None

        elapsed = time.monotonic() - stream.started_at
        if self._interrupted:
            # 主动打断：不计数、不报错，直接按 stopped 处理让循环重开
            self._interrupted = False
            reason[0] = "stopped"
        elif reason[0] == "timeout" and elapsed < 30:
            # Ended far too early to be the 172 s cap: treat as a failure.
            reason[0] = "error"
            self.events.put(("stream_error", "视频流提前结束"))
        return reason[0]

    def run(self) -> None:
        consecutive_errors = 0
        grab_times: list[float] = []
        lock_paused = False
        link_down = False
        while not self.stop_event.is_set():
            if self._paused.is_set():
                # 公司里老板键一按：连视频流都不留，只等下一条指令
                self.stop_event.wait(0.12)
                continue
            serial = self.serial_getter()
            if not serial:
                self.stop_event.wait(0.2)
                continue

            # Android returns zero bytes from screencap while a secure keyguard
            # is up, so retrying is pointless: poll the keyguard instead and
            # resume as soon as the user unlocks on the phone.
            if lock_paused:
                if self._resume.is_set():
                    # 一键流程刚刚确认解锁成功：直接重开流，跳过 dumpsys 确认
                    # （无线下每个 adb 调用约 0.9 秒，能省则省）
                    self._resume.clear()
                    lock_paused = False
                    self.events.put(("locked", False))
                    consecutive_errors = 0
                    continue
                try:
                    if not self.controller.is_locked(serial):
                        lock_paused = False
                        self.events.put(("locked", False))
                        consecutive_errors = 0
                        continue
                except ADBError:
                    pass
                self.stop_event.wait(0.4)
                continue

            # A yanked cable or an expired USB authorization drops the device
            # off adb entirely; nudge it back instead of failing forever.
            if link_down:
                if self.controller.try_recover(serial):
                    link_down = False
                    self.events.put(("link", False))
                    consecutive_errors = 0
                else:
                    self.stop_event.wait(2.5)
                continue

            if self.mode_getter() and self.stream_failures < 2:
                reason = self._stream_session(serial)
                if reason == "locked":
                    lock_paused = True
                    # 清掉可能残留的放行标志，免得下次锁屏一秒就"假解锁"
                    self._resume.clear()
                elif reason == "link":
                    link_down = True
                elif reason == "timeout":
                    # Hit the 180 s cap: restart immediately, the gap is ~1 s.
                    self.stream_failures = 0
                elif reason == "stopped":
                    self.stop_event.wait(0.15)
                else:
                    self.stream_failures += 1
                    if self.stream_failures >= 2:
                        self.events.put(("stream_fallback", "视频流不可用，已自动切到截图模式"))
                    self.stop_event.wait(0.6)
                continue

            try:
                started = time.monotonic()
                frame = self.controller.screenshot(serial)
                elapsed = time.monotonic() - started
                grab_times.append(elapsed)
                consecutive_errors = 0
                self.frame_sink(frame, *frame.size)
                if len(grab_times) >= 10:
                    self.events.put(
                        ("timing", (sum(grab_times) / len(grab_times), max(grab_times),
                                    self.controller.last_channel))
                    )
                    grab_times = []
                self.stop_event.wait(0.05)
            except ADBError as exc:
                message = str(exc)
                if "not found" in message or "offline" in message or "no devices" in message:
                    link_down = True
                    self.events.put(("link", True))
                    continue
                # Zero-byte screencap means a secure keyguard, not a broken
                # transport: check that before counting it as an error.
                try:
                    if self.controller.is_locked(serial):
                        lock_paused = True
                        self.events.put(("locked", True))
                        continue
                except ADBError:
                    pass
                consecutive_errors += 1
                if consecutive_errors >= 2:
                    self.events.put(("error", message))
                self.stop_event.wait(0.6)
            except Exception as exc:  # keep the UI alive on unexpected device errors
                consecutive_errors += 1
                if consecutive_errors >= 2:
                    self.events.put(("error", f"截图线程异常：{exc}"))
                self.stop_event.wait(0.8)


class WirelessDialog(tk.Toplevel):
    """无线（Wi-Fi）连接向导。

    两种方式都收在这一个窗口，主界面只留一个「无线…」按钮：
      · 用 USB 起个头 `adb tcpip 5555` → `adb connect ip:5555`
        最省事，任何安卓版本都能用；代价是手机重启后要再插一次线。
      · 官方无线调试 `adb pair` → `adb connect`（Android 11+）
        配对一次后重启也还在，端口是手机随机给的。
    """

    def __init__(self, app: "PhoneMirrorApp"):
        super().__init__(app.root)
        self.app = app
        self.controller = app.controller
        self.title("无线连接（Wi-Fi ADB）")
        self.resizable(False, False)
        self.transient(app.root)

        pad = ttk.Frame(self, padding=14)
        pad.pack(fill="both", expand=True)

        ttk.Label(
            pad,
            text="手机与电脑必须在同一个 Wi-Fi 下",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            pad,
            text="第一次需要数据线：点「用 USB 开启无线」把手机切到 TCP 模式，\n"
                 "成功后就能拔线。手机重启后需要再插一次线开启。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(4, 12))

        addr = ttk.Frame(pad)
        addr.pack(fill="x")
        ttk.Label(addr, text="手机 IP").pack(side="left")
        self.ip_var = tk.StringVar()
        ttk.Entry(addr, textvariable=self.ip_var, width=16).pack(side="left", padx=(6, 10))
        ttk.Label(addr, text="端口").pack(side="left")
        self.port_var = tk.StringVar(value="5555")
        ttk.Entry(addr, textvariable=self.port_var, width=7).pack(side="left", padx=(6, 0))

        # 存过的地址：手机 IP 一变或者程序放久了，这里就是那份记忆
        hist = ttk.Frame(pad)
        hist.pack(fill="x", pady=(10, 0))
        ttk.Label(hist, text="存过的地址").pack(side="left")
        self.hist_var = tk.StringVar()
        self.hist_combo = ttk.Combobox(
            hist, textvariable=self.hist_var, width=26, state="readonly"
        )
        self.hist_combo.pack(side="left", padx=(6, 6))
        self.hist_combo.bind("<<ComboboxSelected>>", self._pick_history)
        ttk.Button(hist, text="删除", width=6, command=self._drop_history).pack(side="left")
        self._fill_history()

        self.usb_btn = ttk.Button(
            pad, text="用 USB 开启无线（推荐）", style="Primary.TButton", command=self._via_usb
        )
        self.usb_btn.pack(fill="x", pady=(12, 4))
        self.direct_btn = ttk.Button(
            pad, text="直接连接（之前开过无线调试）", command=self._direct
        )
        self.direct_btn.pack(fill="x", pady=2)

        pair_box = ttk.LabelFrame(pad, text="官方无线调试配对（Android 11+）", padding=8)
        pair_box.pack(fill="x", pady=(12, 0))
        pair_row = ttk.Frame(pair_box)
        pair_row.pack(fill="x")
        ttk.Label(pair_row, text="配对端口").pack(side="left")
        self.pair_port_var = tk.StringVar()
        ttk.Entry(pair_row, textvariable=self.pair_port_var, width=8).pack(side="left", padx=(6, 8))
        ttk.Label(pair_row, text="配对码").pack(side="left")
        self.pair_code_var = tk.StringVar()
        ttk.Entry(pair_row, textvariable=self.pair_code_var, width=9).pack(side="left", padx=(6, 0))
        self.pair_btn = ttk.Button(pair_box, text="配对", command=self._pair)
        self.pair_btn.pack(fill="x", pady=(8, 0))
        ttk.Label(
            pair_box,
            text="手机：开发者选项 → 无线调试 → 使用配对码配对设备",
            style="Hint.TLabel",
        ).pack(anchor="w", pady=(6, 0))

        self.status_var = tk.StringVar(value="")
        ttk.Label(
            pad, textvariable=self.status_var, justify="left", wraplength=340
        ).pack(anchor="w", pady=(12, 0))
        ttk.Button(pad, text="关闭", command=self.destroy).pack(anchor="e", pady=(10, 0))

        self._prefill_ip()

    # ---------- 内部 ----------

    def _fill_history(self) -> None:
        self._hist_map: dict[str, str] = {}
        values: list[str] = []
        for item in self.app._wifi_history():
            label = f"{item.get('model') or '未知'} · {item['serial']}"
            self._hist_map[label] = item["serial"]
            values.append(label)
        self.hist_combo["values"] = values
        self.hist_combo.configure(state="readonly")
        if values:
            self.hist_var.set(values[0])
            self._apply_history(values[0])
        else:
            self.hist_var.set("")

    def _apply_history(self, label: str) -> None:
        serial = self._hist_map.get(label)
        if not serial:
            return
        if self.controller.is_network_serial(serial):
            host, _, port = serial.rpartition(":")
            if host and port.isdigit():
                self.ip_var.set(host)
                self.port_var.set(port)
                return
        self.ip_var.set(serial)

    def _pick_history(self, _event=None) -> None:
        self._apply_history(self.hist_var.get())

    def _drop_history(self) -> None:
        serial = self._hist_map.get(self.hist_var.get())
        if not serial:
            self.status_var.set("这里还没有存过的地址")
            return
        self.app.forget_wireless(serial)
        self._fill_history()
        self.status_var.set(f"已从记忆里删掉 {serial}")

    def _prefill_ip(self) -> None:
        serial = self.app.serial
        if not serial:
            self.status_var.set("手机还没连上：先插数据线连一次，或手动填手机 Wi-Fi 的 IP。")
            return

        def work() -> None:
            try:
                ip = self.controller.device_ip(serial)
            except ADBError as exc:
                self.after(0, lambda: self.status_var.set(str(exc)))
                return
            self.after(0, lambda: self.ip_var.set(ip))

        threading.Thread(target=work, daemon=True).start()

    def _set_busy(self, busy: bool) -> None:
        state = "disabled" if busy else "normal"
        for button in (self.usb_btn, self.direct_btn, self.pair_btn):
            button.configure(state=state)

    def _address(self) -> tuple[str, int]:
        ip = self.ip_var.get().strip()
        if not ip:
            raise ADBError("请先填手机 IP（手机 Wi-Fi 设置里能看到）")
        try:
            port = int(self.port_var.get().strip() or "5555")
        except ValueError as exc:
            raise ADBError("端口必须是数字") from exc
        return ip, port

    def _run(self, message: str, task) -> None:
        self._set_busy(True)
        self.status_var.set(message)

        def work() -> None:
            try:
                serial, text = task()
            except ADBError as exc:
                self.after(0, lambda m=str(exc): self._finish(False, m, None))
                return
            except Exception as exc:  # 网络层的意外错误不能把窗口带崩
                self.after(0, lambda m=str(exc): self._finish(False, f"失败：{m}", None))
                return
            self.after(0, lambda: self._finish(True, text, serial))

        threading.Thread(target=work, daemon=True).start()

    def _finish(self, ok: bool, text: str, serial: str | None) -> None:
        self._set_busy(False)
        self.status_var.set(text)
        self.app._log(text)
        if ok and serial:
            if self.app.activate_serial(serial):
                self.after(900, self.destroy)

    def _via_usb(self) -> None:
        serial = self.app.serial
        if not serial:
            messagebox.showwarning("无线连接", "先用数据线连上手机，才能用这个方式开启无线", parent=self)
            return
        if self.controller.is_network_serial(serial):
            messagebox.showinfo("无线连接", "当前已经是无线连接了", parent=self)
            return
        try:
            ip, port = self._address()
        except ADBError as exc:
            self.status_var.set(str(exc))
            return

        def task() -> tuple[str, str]:
            # 手机 IP 以手机自己报的为准：万一输入框里是旧地址就不用白等
            target = self.controller.start_wireless(serial, port)
            return target, f"已切到无线：{target}（现在可以拔数据线了）"

        self._run(f"正在把 adbd 切到 TCP {port}（USB 会断开一下）…", task)

    def _direct(self) -> None:
        try:
            ip, port = self._address()
        except ADBError as exc:
            self.status_var.set(str(exc))
            return

        def task() -> tuple[str, str]:
            output = self.controller.connect_tcp(ip, port)
            return f"{ip}:{port}", f"无线连接成功：{output}"

        self._run(f"正在连接 {ip}:{port}…", task)

    def _pair(self) -> None:
        ip = self.ip_var.get().strip()
        port_text = self.pair_port_var.get().strip()
        code = self.pair_code_var.get().strip()
        if not ip or not port_text or not code:
            self.status_var.set("配对需要填：手机 IP、配对端口、6 位配对码")
            return
        try:
            pair_port = int(port_text)
        except ValueError:
            self.status_var.set("配对端口必须是数字")
            return

        def task() -> tuple[None, str]:
            output = self.controller.pair_wireless(ip, pair_port, code)
            return None, (
                f"{output}\n配对成功。现在到手机「无线调试」页看「IP 地址和端口」，"
                "把那个端口填到上面，再点「直接连接」。"
            )

        self._run("正在与手机配对…", task)


class ScheduleDialog(tk.Toplevel):
    """定时自动执行（解锁 + 打开钉钉）的设置窗口。

    支持多个时间点：早上到公司一次、下班再一次这种需求很常见，所以这里是
    「列表 + 添加」而不是一个孤零零的时间框。做成独立窗口是为了不挤右侧那
    250 px 的面板——一行放不下「时间 + 重复方式」，硬塞会把底部的 FPS 挤到
    窗口外（之前踩过）。
    """

    def __init__(self, app: "PhoneMirrorApp"):
        super().__init__(app.root)
        self.app = app
        self.title("定时自动执行")
        self.resizable(False, False)
        self.transient(app.root)

        cfg = app._schedule_cfg()
        # 在副本上编辑：直接点「关闭」不该在配置里留下痕迹
        self.entries: list[dict] = [dict(entry) for entry in cfg.get("entries", [])]

        pad = ttk.Frame(self, padding=14)
        pad.pack(fill="both", expand=True)

        ttk.Label(
            pad,
            text="到点自动：唤醒 → 解锁 → 打开钉钉",
            font=("Microsoft YaHei UI", 10, "bold"),
        ).pack(anchor="w")
        ttk.Label(
            pad,
            text="程序要保持运行，电脑不能睡眠（睡眠期间不会触发）。\n"
                 "手机没连上时会按上次连接的设备自动重连一次。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(4, 10))

        self.enabled_var = tk.BooleanVar(value=bool(cfg.get("enabled")))
        ttk.Checkbutton(
            pad,
            text="启用定时（保存后长期有效，重启程序也留着）",
            variable=self.enabled_var,
            command=self._refresh_next,
        ).pack(anchor="w")

        box = ttk.LabelFrame(pad, text="时间点（可以加多条）", padding=8)
        box.pack(fill="x", pady=(10, 0))
        self.listbox = tk.Listbox(
            box,
            height=4,
            activestyle="none",
            font=("Consolas", 9),
            exportselection=False,
        )
        self.listbox.pack(fill="x")

        edit = ttk.Frame(box)
        edit.pack(fill="x", pady=(8, 0))
        self.hour_var = tk.StringVar(value="08")
        self.minute_var = tk.StringVar(value="20")
        ttk.Label(edit, text="时间").pack(side="left")
        ttk.Spinbox(
            edit, from_=0, to=23, width=4, textvariable=self.hour_var, format="%02.0f", wrap=True
        ).pack(side="left", padx=(4, 0))
        ttk.Label(edit, text=":").pack(side="left")
        ttk.Spinbox(
            edit, from_=0, to=59, width=4, textvariable=self.minute_var, format="%02.0f", wrap=True
        ).pack(side="left")
        ttk.Label(edit, text="到").pack(side="left", padx=(10, 4))
        self.end_hour_var = tk.StringVar(value="08")
        self.end_minute_var = tk.StringVar(value="30")
        self.end_hour_spin = ttk.Spinbox(
            edit, from_=0, to=23, width=4, textvariable=self.end_hour_var, format="%02.0f", wrap=True
        )
        self.end_hour_spin.pack(side="left")
        ttk.Label(edit, text=":").pack(side="left")
        self.end_minute_spin = ttk.Spinbox(
            edit, from_=0, to=59, width=4, textvariable=self.end_minute_var, format="%02.0f", wrap=True
        )
        self.end_minute_spin.pack(side="left")
        self.end_hour_spin.configure(state="disabled")
        self.end_minute_spin.configure(state="disabled")

        # 区间随机：勾上后「时间 ~ 到」变成一个窗口，程序在里面随机挑一分钟执行；
        # 抽中的点写进条目里，界面显示的时刻就是真会执行的时刻。
        self.rand_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            box,
            text="区间随机（在上面那个区间里随机挑一分钟执行）",
            variable=self.rand_var,
            command=self._toggle_rand,
        ).pack(anchor="w", pady=(6, 0))

        edit2 = ttk.Frame(box)
        edit2.pack(fill="x", pady=(8, 0))
        ttk.Label(edit2, text="重复").pack(side="left")
        self.mode_var = tk.StringVar(value=SCHEDULE_MODES[0][1])
        ttk.Combobox(
            edit2,
            textvariable=self.mode_var,
            width=30,
            state="readonly",
            values=[label for _key, label in SCHEDULE_MODES],
        ).pack(side="left", padx=(4, 8))
        ttk.Button(edit2, text="添加", command=self._add).pack(side="left")

        row = ttk.Frame(box)
        row.pack(fill="x", pady=(6, 0))
        ttk.Button(row, text="删除选中", command=self._remove).pack(side="left")
        self.next_var = tk.StringVar()
        ttk.Label(row, textvariable=self.next_var, style="Status.TLabel").pack(
            side="left", padx=(10, 0)
        )

        ttk.Label(
            pad,
            text="勾上「区间随机」后，「时间 ~ 到」就是一个窗口：程序在里面随机挑一分钟执行，\n"
                 "每天挑的点都不一样。窗口里没跑成的话，超出 5 分钟后不再补。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(10, 0))
        ttk.Label(
            pad,
            text="工作日按国家法定节假日安排：法定节假日跳过，调休补班的周末照常执行\n"
                 "（已内置 2026–2027 年国务院办公厅放假安排，之后年份按周一至周五判断）。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Label(
            pad,
            text="勾上「区间随机」后，「时间 ~ 到」就是一个窗口：程序在里面随机挑一分钟执行，\n"
                 "每天挑的点都不一样。窗口里没跑成的话，超出 5 分钟后不再补。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(8, 0))
        ttk.Label(
            pad,
            text="提示：锁屏密码 / 图案点序用的是主界面上填的那一份。",
            style="Hint.TLabel",
            justify="left",
        ).pack(anchor="w", pady=(4, 0))

        buttons = ttk.Frame(pad)
        buttons.pack(fill="x", pady=(12, 0))
        ttk.Button(buttons, text="保存", style="Primary.TButton", command=self._save).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(buttons, text="立即试跑", command=self._run_now).pack(
            side="left", fill="x", expand=True, padx=(8, 0)
        )
        ttk.Button(buttons, text="关闭", command=self.destroy).pack(
            side="left", fill="x", expand=True, padx=(8, 0)
        )

        self._render()
        self.update_idletasks()
        self._center()

    def _center(self) -> None:
        root = self.app.root
        x = root.winfo_rootx() + max(0, (root.winfo_width() - self.winfo_width()) // 2)
        y = root.winfo_rooty() + max(0, (root.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{x}+{y}")

    def _toggle_rand(self) -> None:
        state = "normal" if self.rand_var.get() else "disabled"
        self.end_hour_spin.configure(state=state)
        self.end_minute_spin.configure(state=state)

    def _render(self) -> None:
        self.entries.sort(key=lambda e: (int(e["hour"]), int(e["minute"]), str(e.get("mode"))))
        self.listbox.delete(0, "end")
        for entry in self.entries:
            when = f"{int(entry['hour']):02d}:{int(entry['minute']):02d}"
            tag = " 随机" if entry.get("rand") else ""
            if entry.get("rand"):
                when += f"~{int(entry['end_hour']):02d}:{int(entry['end_minute']):02d}"
            mode = MODE_SHORT.get(entry.get("mode"), "")
            done = "  已执行" if entry.get("mode") == "once" and entry.get("last_run") else ""
            self.listbox.insert("end", f"{when}  {mode}{tag}{done}")
        self._refresh_next()

    def _refresh_next(self) -> None:
        if not self.entries:
            self.next_var.set("还没有时间点")
            return
        if not self.enabled_var.get():
            self.next_var.set("当前未启用")
            return
        now = datetime.now()
        runs = [run for run in (self.app._entry_next_run(entry, now) for entry in self.entries) if run]
        if not runs:
            self.next_var.set("这些时间点都跑过了")
            return
        nxt = min(runs)
        # 区间随机的条目要显示抽中的那一刻，不然「下次 08:26」看着像凭空来的
        random_entry = next(
            (
                entry
                for entry in self.entries
                if entry.get("rand") and self.app._entry_next_run(entry, now) == nxt
            ),
            None,
        )
        tail = ""
        if random_entry:
            tail = (
                f" · 区间 {int(random_entry['hour']):02d}:{int(random_entry['minute']):02d}"
                f"~{int(random_entry['end_hour']):02d}:{int(random_entry['end_minute']):02d}"
            )
        if is_cn_holiday(now) and any(e.get("mode") == "workday" for e in self.entries):
            tail += " · 今日节假日跳过"
        self.next_var.set(f"下次 {nxt:%m-%d %H:%M}（{'一二三四五六日'[nxt.weekday()]}）{tail}")

    def _read_spin(self) -> tuple[int, int] | None:
        try:
            hour = int(self.hour_var.get())
            minute = int(self.minute_var.get())
        except ValueError:
            self.next_var.set("时间要填 0-23 与 0-59")
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            self.next_var.set("时间要填 0-23 与 0-59")
            return None
        return hour, minute

    def _read_end(self) -> tuple[int, int] | None:
        try:
            hour = int(self.end_hour_var.get())
            minute = int(self.end_minute_var.get())
        except ValueError:
            self.next_var.set("区间的结束时间要填 0-23 与 0-59")
            return None
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            self.next_var.set("区间的结束时间要填 0-23 与 0-59")
            return None
        return hour, minute

    def _add(self) -> None:
        parsed = self._read_spin()
        if parsed is None:
            return
        hour, minute = parsed
        mode = next(
            (key for key, label in SCHEDULE_MODES if label == self.mode_var.get()), "workday"
        )
        entry = {"hour": hour, "minute": minute, "mode": mode, "last_run": ""}
        if self.rand_var.get():
            end = self._read_end()
            if end is None:
                return
            if end <= (hour, minute):
                self.next_var.set("区间要往后：结束时间得晚于开始时间")
                return
            entry.update({"rand": True, "end_hour": end[0], "end_minute": end[1]})
        duplicate = any(
            e["hour"] == hour
            and e["minute"] == minute
            and e.get("mode") == mode
            and bool(e.get("rand")) == bool(entry.get("rand"))
            and (not entry.get("rand") or (e.get("end_hour"), e.get("end_minute")) == (entry.get("end_hour"), entry.get("end_minute")))
            for e in self.entries
        )
        if duplicate:
            self.next_var.set("这个时间点已经有了")
            return
        self.entries.append(entry)
        self._render()

    def _remove(self) -> None:
        selection = self.listbox.curselection()
        if not selection:
            self.next_var.set("先在列表里选一条")
            return
        index = selection[0]
        if 0 <= index < len(self.entries):
            del self.entries[index]
        self._render()

    def _save(self) -> None:
        cfg = self.app._schedule_cfg()
        cfg["entries"] = [dict(entry) for entry in self.entries]
        cfg["enabled"] = bool(self.enabled_var.get()) and bool(self.entries)
        self.app._save_settings()
        self.app._refresh_schedule_btn()
        if not self.entries:
            self.app._log("定时任务：没有时间点，等于关闭")
        else:
            listed = "、".join(
                f"{int(e['hour']):02d}:{int(e['minute']):02d} {MODE_SHORT.get(e['mode'], '')}"
                + (
                    f"（随机 {int(e['end_hour']):02d}:{int(e['end_minute']):02d} 内）"
                    if e.get("rand")
                    else ""
                )
                for e in cfg["entries"]
            )
            self.app._log(f"定时任务已{'启用' if cfg['enabled'] else '关闭'}：{listed}")
        self.destroy()

    def _run_now(self) -> None:
        self.app._log("手动试跑定时任务…")
        self.app._run_scheduled_job()


class PhoneMirrorApp:
    LOCK_HINT = "手机已锁屏/息屏：画面被系统屏蔽，点「一键解锁 + 打开钉钉」继续"
    PAD_HINT = "手机已锁屏：可在左侧键盘或电脑键盘输入密码解锁"
    LINK_HINT = "设备已断开：请检查数据线，或在手机上确认 USB 调试授权"
    PAD_LAYOUT = [
        ("1", "2", "3"),
        ("4", "5", "6"),
        ("7", "8", "9"),
        ("del", "0", "ok"),
    ]
    PAD_LABELS = {"del": "删除", "ok": "确定"}
    # 迷你悬浮窗：初始/最小尺寸、顶部拖动条高度
    MINI_W, MINI_H = 176, 372
    MINI_BAR_H = 20
    MINI_MIN_W, MINI_MIN_H = 120, 220

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("PhoneMirror - 安卓手机控制端")
        self.root.geometry("1180x900")
        self.root.minsize(940, 700)

        self.controller = ADBController()
        self.settings = self._load_settings()
        self.schedule_run_seq = 0
        self.serial: str | None = None
        self.device_info = None
        self.phone_size: tuple[int, int] = (0, 0)
        self.phone_image: Image.Image | None = None
        self.photo_image: ImageTk.PhotoImage | None = None
        self.frame_size: tuple[int, int] = (0, 0)
        self.display_scale = 1.0
        self.image_offset = (0, 0)
        # Newest decoded frame only: producer runs at ~35 fps, the UI may be
        # slower, and queueing frames would turn lag into permanent delay.
        self._frame_lock = threading.Lock()
        self._pending_frame = None
        self._backdrop: Image.Image | None = None
        self._image_item: int | None = None
        self._last_layout: tuple[int, int, int, int] | None = None
        self.stream_var = None
        self.press_xy: tuple[int, int] | None = None
        self.events: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.capture_thread: CaptureThread | None = None
        self.last_frame_time = 0.0
        self.fps = 0.0
        self.ok_status = "就绪"
        self.error_active = False
        self.locked = False
        self.link_down = False
        self.last_log_text = ""
        self.last_log_time = 0.0
        # 启动后只自动重连一次，失败了别每 5 秒重试
        self._auto_reconnect_tried = False
        # Keyguard PIN pad learned from the accessibility tree: screencap is
        # blocked while the bouncer is up, but the layout is still readable.
        self.keypad_map: dict[str, tuple[int, int]] = {}
        self.pin_buffer = ""
        self.pad_busy = False
        self.pin_check_seq = 0
        self.pad_hint = "正在读取锁屏键盘…\n若长时间无响应，说明锁屏不是数字密码"
        # 锁屏提示面板的标题：息屏和锁屏分开说，别让「息屏」看着像出了故障
        self.lock_title = "手机已锁屏"
        # One-tap flow (unlock -> DingTalk) runs on a worker thread; while it is
        # in flight the capture thread's lock events must not repaint the UI.
        self.quick_busy = False
        self.quick_btn: ttk.Button | None = None
        self.pin_var: tk.StringVar | None = None
        # 小米/红米没开「USB 调试（安全设置）」时，所有模拟点击都会被系统拒绝。
        # 连上就探一次，把原因直接摆在界面上，而不是等用户点了一屏报错才发现。
        self.inject_denied = False
        self.inject_hint: ttk.Label | None = None

        # 老板键（Ctrl+Alt+Q）与迷你悬浮窗（Ctrl+Alt+M）：上班摸鱼两件套
        # 标签先放首选键，热键线程注册成功后会按实际生效的那组刷新（首选被占用会自动换）
        self._hotkey_labels = {"boss": "Ctrl+Alt+Q", "mini": "Ctrl+Alt+M", "brain": "Ctrl+Alt+J"}
        self.boss_hidden = False
        self._hidden_dialogs: list[tk.Toplevel] = []
        self._mini_was_open = False
        self.mini_win: tk.Toplevel | None = None
        self.mini_label: tk.Label | None = None
        self.mini_active = False
        self._mini_photo: ImageTk.PhotoImage | None = None
        self._mini_moved = False
        self._mini_press_xy = (0, 0)
        self._mini_origin = (0, 0)
        # 迷你窗：位置/大小（改大小后按这个渲染，不依赖 winfo 何时刷新）
        self._mini_x = self._mini_y = 0
        self._mini_w, self._mini_h = self.MINI_W, self.MINI_H
        self._mini_grip: tk.Label | None = None
        self._mini_img_map: tuple[float, int, int, int, int] | None = None
        self._mini_resizing = ""
        self._mini_resize_start = (0, 0, 0, 0)
        self._mini_touch: tuple[int, int, int, int] | None = None
        self.hotkey_thread: HotkeyThread | None = None
        self._tray_menu_win: tk.Toplevel | None = None
        self.autopilot_dlg = None
        self.notif_sprite = None
        self.brain_window = None
        self.brain_engine = None

        self._build_ui()
        if lab_features is not None:
            self.notif_sprite = lab_features.NotificationSprite(self, self.root)
        self._start_hotkeys()
        self._start_capture_thread()
        self.root.after(40, self._poll_events)
        self.root.after(16, self._pump_frame)
        self.root.after(300, self.refresh_devices)
        self.root.after(5000, self._auto_refresh)
        self.root.after(8000, self._schedule_tick)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        style = ttk.Style()
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Title.TLabel", font=("Microsoft YaHei UI", 15, "bold"))
        style.configure("Hint.TLabel", foreground="#666666", font=("Microsoft YaHei UI", 9))
        style.configure("Status.TLabel", foreground="#1f6f43", font=("Microsoft YaHei UI", 9))
        style.configure("Warn.TLabel", foreground="#b42318", font=("Microsoft YaHei UI", 9))
        style.configure("Primary.TButton", font=("Microsoft YaHei UI", 10, "bold"), padding=(4, 9))

        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="PhoneMirror", style="Title.TLabel").pack(side="left")
        ttk.Label(top, text="电脑控制安卓手机", style="Hint.TLabel").pack(side="left", padx=(10, 18))

        ttk.Label(top, text="设备").pack(side="left")
        self.device_var = tk.StringVar()
        self.device_combo = ttk.Combobox(top, textvariable=self.device_var, width=34, state="readonly")
        self.device_combo.pack(side="left", padx=(6, 6))

        self.refresh_btn = ttk.Button(top, text="刷新设备", command=self.refresh_devices)
        self.refresh_btn.pack(side="left")
        self.connect_btn = ttk.Button(top, text="连接", command=self.connect_device)
        self.connect_btn.pack(side="left", padx=(6, 0))
        self.disconnect_btn = ttk.Button(top, text="断开", command=self.disconnect_device, state="disabled")
        self.disconnect_btn.pack(side="left", padx=(6, 0))
        self.wireless_btn = ttk.Button(top, text="无线…", command=self.open_wireless_dialog)
        self.wireless_btn.pack(side="left", padx=(6, 0))

        # 黑科技菜单：① 代驾 ③ 停格镜 ⑤ 义眼 ⑥ 招魂（② 传送门 = 直接往画面上拖文件）
        self.lab_btn = ttk.Menubutton(top, text="黑科技 ▾")
        self.lab_menu = tk.Menu(self.lab_btn, tearoff=0)
        self.lab_menu.add_command(label="① AI 代驾（指令代驾）…", command=self.open_autopilot)
        self.lab_menu.add_command(label="③ 时空停格镜（冻结画面）", command=self.open_freeze_lens)
        self.lab_menu.add_command(label="⑤ 手机义眼（当扫描仪）…", command=self.open_scanner)
        self.lab_menu.add_separator()
        self.lab_menu.add_command(label="② 传送门：选文件传到手机…", command=self._portal_pick_files)
        self.lab_menu.add_command(label="② 传送门：取回手机当前画面", command=self._portal_pull_screenshot)
        self.lab_menu.add_separator()
        self.sprite_var = tk.BooleanVar(value=False)
        self.lab_menu.add_checkbutton(
            label="⑥ 招魂（通知精灵）", variable=self.sprite_var, command=self._toggle_sprite
        )
        self.lab_btn.configure(menu=self.lab_menu)
        self.lab_btn.pack(side="left", padx=(6, 0))

        # 副脑：整个系统的「贾维斯」入口（Ctrl+Alt+J 也能呼出）
        self.brain_btn = ttk.Button(top, text="✦ 副脑", command=self.open_brain)
        self.brain_btn.pack(side="left", padx=(6, 0))

        self.status_var = tk.StringVar(value=f"ADB 就绪 | {self.controller.version.splitlines()[0]}")
        ttk.Label(self.root, textvariable=self.status_var, style="Status.TLabel", padding=(10, 4)).pack(fill="x")

        body = ttk.Frame(self.root, padding=(10, 4))
        body.pack(fill="both", expand=True)

        left = ttk.LabelFrame(body, text="手机画面（左键点击 / 拖拽 / 右键长按）", padding=6)
        left.pack(side="left", fill="both", expand=True)

        self.canvas = tk.Canvas(left, bg="#111111", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda _e: self._render_frame())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", self._on_long_press)
        self.root.bind("<Key>", self._on_key)
        self.root.bind("<Control-u>", lambda _e: self.wake_lock_screen())

        right = ttk.Frame(body, width=250)
        right.pack(side="right", fill="y", padx=(10, 0))
        right.pack_propagate(False)

        info = ttk.LabelFrame(right, text="设备信息", padding=10)
        info.pack(fill="x")
        self.info_var = tk.StringVar(value="未连接")
        ttk.Label(info, textvariable=self.info_var, justify="left", wraplength=220).pack(anchor="w")

        # 默认不占位，只有检测到点击被系统拒绝时才显形。
        # 挂在 info 框内部而不是右侧根容器：pack 的顺序就是显示顺序，挂在根上
        # 会在最后追加，结果被挤到窗口底边外（实测被裁掉）。
        self.inject_hint_var = tk.StringVar(value="")
        self.inject_hint = ttk.Label(
            info,
            textvariable=self.inject_hint_var,
            style="Warn.TLabel",
            wraplength=210,
            justify="left",
        )

        keys = ttk.LabelFrame(right, text="快捷按键", padding=8)
        keys.pack(fill="x", pady=(6, 0))
        grid = ttk.Frame(keys)
        grid.pack(fill="x")
        buttons = [
            ("Home", "HOME"),
            ("返回", "BACK"),
            ("任务", "APP_SWITCH"),
            ("回车", "ENTER"),
            ("音量-", "VOLUME_DOWN"),
            ("音量+", "VOLUME_UP"),
            ("亮屏", "WAKEUP"),
            ("息屏", "SLEEP"),
        ]
        for index, (label, key) in enumerate(buttons):
            row, col = divmod(index, 2)
            ttk.Button(grid, text=label, command=lambda k=key: self._send_key(k)).grid(
                row=row, column=col, sticky="ew", padx=3, pady=2
            )
            grid.columnconfigure(col, weight=1)

        text_box = ttk.LabelFrame(right, text="文本输入（英文 / 数字）", padding=8)
        text_box.pack(fill="x", pady=(6, 0))
        self.text_var = tk.StringVar()
        text_row = ttk.Frame(text_box)
        text_row.pack(fill="x")
        self.text_entry = ttk.Entry(text_row, textvariable=self.text_var)
        self.text_entry.pack(side="left", fill="x", expand=True)
        self.text_entry.bind("<Return>", lambda _e: self._send_text())
        ttk.Button(text_row, text="发送", command=self._send_text).pack(side="left", padx=(6, 0))

        tools = ttk.LabelFrame(right, text="工具", padding=8)
        tools.pack(fill="x", pady=(6, 0))

        # 一键流程放在最上面：这是日常最高频的操作，其他按钮都是手动兜底。
        self.quick_btn = ttk.Button(
            tools,
            text="一键解锁 + 打开钉钉",
            style="Primary.TButton",
            command=self.one_tap_dingtalk,
        )
        self.quick_btn.pack(fill="x", pady=(0, 6))

        pin_row = ttk.Frame(tools)
        pin_row.pack(fill="x", pady=(0, 6))
        ttk.Label(pin_row, text="锁屏密码").pack(side="left")
        self.pin_var = tk.StringVar(value=str(self.settings.get("pin") or "0000"))
        ttk.Entry(pin_row, textvariable=self.pin_var, width=10).pack(
            side="left", padx=(6, 0), fill="x", expand=True
        )

        # 图案锁没有可点的键，要用 motionevent 画连续轨迹；点序按 3×3 键盘位填
        self.pattern_var = tk.BooleanVar(value=bool(self.settings.get("pattern")))
        self.pattern_check = ttk.Checkbutton(
            tools,
            text="图案锁（上面填点序，如 L 形 = 14789）",
            variable=self.pattern_var,
            command=self._save_settings,
        )
        self.pattern_check.pack(fill="x", pady=(0, 4))

        # 定时自动执行：日常打卡的核心需求，入口跟一键流程放在同一组里。
        self.schedule_btn = ttk.Button(
            tools, text="定时自动执行…", command=self.open_schedule_dialog
        )
        self.schedule_btn.pack(fill="x", pady=(0, 4))
        self._refresh_schedule_btn()

        # 老板键 + 迷你悬浮：按钮给鼠标党，全局热键给「手还在键盘上」的时候
        nav_row = ttk.Frame(tools)
        nav_row.pack(fill="x", pady=(0, 2))
        ttk.Button(nav_row, text="老板键隐身", command=self.toggle_boss).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(nav_row, text="迷你悬浮", command=self.toggle_mini).pack(
            side="left", fill="x", expand=True, padx=(6, 0)
        )
        self.hotkey_var = tk.StringVar(value=self._hotkey_hint_text())
        ttk.Label(tools, textvariable=self.hotkey_var, style="Hint.TLabel").pack(
            anchor="w", pady=(0, 4)
        )

        self.unlock_btn = ttk.Button(
            tools, text="唤出解锁键盘", command=self.wake_lock_screen
        )
        self.unlock_btn.pack(fill="x", pady=(0, 4))
        self.stream_var = tk.BooleanVar(value=True)
        self.stream_check = ttk.Checkbutton(
            tools,
            text="流畅投屏（视频流 ~35fps）",
            variable=self.stream_var,
            command=self._toggle_stream_mode,
        )
        self.stream_check.pack(fill="x", pady=(0, 2))
        self.lowres_var = tk.BooleanVar(value=False)
        self.lowres_check = ttk.Checkbutton(
            tools,
            text="低画质提速（截图模式）",
            variable=self.lowres_var,
            command=self._toggle_lowres,
        )
        self.lowres_check.pack(fill="x", pady=(0, 4))
        self.lowres_check.configure(state="disabled")

        file_row = ttk.Frame(tools)
        file_row.pack(fill="x", pady=(2, 0))
        ttk.Button(file_row, text="保存截图", command=self.save_screenshot).pack(
            side="left", fill="x", expand=True
        )
        ttk.Button(file_row, text="安装 APK", command=self.install_apk).pack(
            side="left", fill="x", expand=True, padx=(6, 0)
        )

        self.fps_var = tk.StringVar(value="FPS: --")
        ttk.Label(right, textvariable=self.fps_var, style="Hint.TLabel").pack(anchor="e", pady=(6, 0))

        log_frame = ttk.LabelFrame(self.root, text="运行日志", padding=6)
        log_frame.pack(fill="x", padx=10, pady=(6, 10))
        self.log_text = tk.Text(log_frame, height=4, wrap="word", state="disabled", font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True)
        self._init_portal_dnd()

    # ------------------------------------------------------------------ 黑科技入口
    def _init_portal_dnd(self) -> None:
        """注册拖放目标：文件/文字直接拖进手机画面 = 传送门。缺 tkinterdnd2 时静默跳过。"""
        if DND_FILES is None:
            return
        try:
            self.canvas.drop_target_register(DND_FILES, DND_TEXT)
            self.canvas.dnd_bind("<<Drop>>", self._on_portal_drop)
            self._portal_dnd_ready = True
        except Exception as exc:
            self._portal_dnd_ready = False
            self._log(f"传送门拖放未启用（{exc}）；仍可用菜单「传送门：选文件传到手机…」")

    def _on_portal_drop(self, event):
        raw = getattr(event, "data", "") or ""
        files: list[Path] = []
        text = raw.strip()
        candidates: list[str] = []
        if text.startswith("{"):
            # tkdnd 对带空格/多文件的路径用 {path} {path} 包装；别让 backslash 被 Tcl 转义
            try:
                candidates = list(self.root.tk.splitlist(text))
            except Exception:
                candidates = []
        elif text:
            candidates = [text]
        found = [Path(c) for c in candidates if c and Path(c).exists()]
        if not found and text and not text.startswith("{"):
            # 没被大括号包住的多个路径（空格分隔）
            for token in text.split():
                try:
                    if Path(token).exists():
                        found.append(Path(token))
                except (OSError, ValueError):
                    continue
        files = found
        if files:
            self._portal_push_files(files)
        elif text:
            self._portal_send_text(text)
        return getattr(event, "action", "copy")

    def _portal_pick_files(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.root, title="传送门：选择要传到手机的文件")
        if paths:
            self._portal_push_files([Path(p) for p in paths])

    def _portal_push_files(self, files: list[Path]) -> None:
        if not self.serial:
            self._set_status("传送门：请先连接手机", error=True)
            return
        self._portal_ripple()
        self._set_status(f"传送门：正在把 {len(files)} 个文件送到手机 Download…")
        controller, serial = self.controller, self.serial

        def work():
            ok, fail = [], []
            for path in files:
                name = path.name
                try:
                    controller.push_file(serial, path, f"/sdcard/Download/{name}")
                    ok.append(name)
                except Exception as exc:
                    fail.append(f"{name}（{exc}）")
            if ok and len(ok) == 1:
                message = f"传送门：已送到手机 Download/{ok[0]}"
            elif ok:
                message = f"传送门：已送 {len(ok)} 个文件到手机 Download/"
            else:
                message = ""
            if fail:
                message = (message + "；" if message else "传送门失败：") + "未送达：" + "、".join(fail[:2])
            self.events.put(("portal_result", (message, bool(ok))))

        threading.Thread(target=work, daemon=True).start()

    def _portal_send_text(self, text: str) -> None:
        if not self.serial:
            self._set_status("传送门：请先连接手机", error=True)
            return
        if len(text) > 4000:
            text = text[:4000]
        self._portal_ripple()
        self._set_status(f"传送门：正在把 {len(text)} 个字符送进手机输入框…")
        controller, serial = self.controller, self.serial

        def work():
            try:
                controller.type_text(serial, text)
                self.events.put(("portal_result", (f"传送门：文字已送进手机当前输入框（{len(text)} 字）", True)))
            except Exception as exc:
                self.events.put(("portal_result", (f"传送门失败：{exc}", False)))

        threading.Thread(target=work, daemon=True).start()

    def _portal_pull_screenshot(self) -> None:
        if not self.serial:
            self._set_status("传送门：请先连接手机", error=True)
            return
        self._portal_ripple()
        self._set_status("传送门：正在取回手机当前画面…")
        controller, serial = self.controller, self.serial

        def work():
            try:
                image = controller.screenshot(serial)
                desktop = Path.home() / "Desktop"
                base = desktop if desktop.exists() else Path.home()
                folder = base / "PhoneMirror传送门"
                folder.mkdir(parents=True, exist_ok=True)
                out = folder / f"手机画面_{datetime.now():%Y%m%d_%H%M%S}.png"
                image.save(out, "PNG")
                self.events.put(("portal_result", (f"传送门：已取回手机画面 → {out}", True)))
            except Exception as exc:
                self.events.put(("portal_result", (f"传送门失败：{exc}", False)))

        threading.Thread(target=work, daemon=True).start()

    def _portal_ripple(self) -> None:
        """传送门动画：画面中心扩散三圈青色涟漪（主窗可见时）。"""
        try:
            if not self.root.winfo_viewable() or not self.canvas.winfo_ismapped():
                return
            width = max(self.canvas.winfo_width(), 1)
            height = max(self.canvas.winfo_height(), 1)
            cx, cy = width // 2, height // 2
            tag = f"portal_{time.time_ns()}"
            max_r = int(min(width, height) * 0.28)
            for index in range(3):
                r = 24 + index * 18
                self.canvas.create_oval(
                    cx - r, cy - r, cx + r, cy + r, outline="#22d3ee", width=2, tags=tag
                )
            steps = 8

            def step(n=0):
                try:
                    self.canvas.delete(tag)
                    if n >= steps:
                        return
                    rr = 24 + int(max_r * (n + 1) / steps)
                    color = "#67e8f9" if n < 4 else "#a78bfa"
                    for index in range(3):
                        r = rr - index * 16
                        if r > 6:
                            self.canvas.create_oval(
                                cx - r, cy - r, cx + r, cy + r,
                                outline=color, width=2 if n < 4 else 1, tags=tag,
                            )
                    self.root.after(55, lambda: step(n + 1))
                except tk.TclError:
                    pass

            step(0)
        except tk.TclError:
            pass

    def _toggle_sprite(self) -> None:
        if self.notif_sprite is None:
            self._set_status("招魂模块不可用", error=True)
            self.sprite_var.set(False)
            return
        if self.sprite_var.get():
            self.notif_sprite.enable()
        else:
            self.notif_sprite.disable()

    def open_brain(self) -> None:
        """呼出/收起 PhoneMind 副脑指挥中心（Ctrl+Alt+J / 顶栏 ✦ 副脑 / 托盘菜单）。"""
        if phone_brain is None:
            self._set_status("副脑模块不可用（phone_brain.py 缺失）", error=True)
            return
        if self.brain_window is not None:
            try:
                if self.brain_window.winfo_exists():
                    if self.brain_window.state() == "normal":
                        self.brain_window.show_window()
                    else:
                        self.brain_window.show_window()
                    return
            except tk.TclError:
                pass
        if not self.serial:
            self._log("副脑：还没连上手机，先打开着；连上后就能使唤它。")
        self.brain_engine = phone_brain.BrainEngine(self)
        self.brain_window = phone_brain.BrainWindow(self, self.brain_engine)

    def open_autopilot(self) -> None:
        if lab_features is None:
            self._set_status("AI 代驾模块不可用", error=True)
            return
        if not self.serial:
            self._set_status("请先连接手机再开 AI 代驾", error=True)
            return
        if self.locked:
            self._set_status("手机锁屏中：先解锁（或点一键解锁 + 打开钉钉）再开代驾", error=True)
            return
        if self.autopilot_dlg is not None and self.autopilot_dlg.winfo_exists():
            self.autopilot_dlg.lift()
            self.autopilot_dlg.focus_force()
            return
        self.autopilot_dlg = lab_features.AutopilotDialog(self)

    def open_freeze_lens(self) -> None:
        if lab_features is None:
            self._set_status("时空停格镜模块不可用", error=True)
            return
        if self.phone_image is None:
            self._set_status("还没有手机画面：等投屏出现后再开时空停格镜", error=True)
            return
        lab_features.FreezeLensDialog(self, self.phone_image.copy())

    def open_scanner(self) -> None:
        if lab_features is None:
            self._set_status("手机义眼模块不可用", error=True)
            return
        if not self.serial:
            self._set_status("请先连接手机再开手机义眼", error=True)
            return
        lab_features.ScannerDialog(self)

    def _on_emergency_stop(self) -> None:
        dlg = self.autopilot_dlg
        stopped = False
        if dlg is not None and dlg.winfo_exists():
            stopped = dlg.emergency_stop("热键接管")
        if not stopped:
            self._log("已接管：当前没有正在执行的代驾任务")

    def _agent_point(self, x: int, y: int) -> None:
        """代驾点击标记：在投屏画面上闪一个圈（主窗不可见就跳过）。"""
        try:
            if not self.phone_image or self.locked or self.link_down:
                return
            if not self.root.winfo_viewable():
                return
            ref_w, ref_h = self.frame_size if self.frame_size[0] else self.phone_image.size
            ratio_x = self.phone_size[0] / ref_w if ref_w else 1.0
            ratio_y = self.phone_size[1] / ref_h if ref_h else 1.0
            ox, oy = self.image_offset
            cx = ox + (x / max(ratio_x, 1e-6)) * self.display_scale
            cy = oy + (y / max(ratio_y, 1e-6)) * self.display_scale
            tag = f"agent_{time.time_ns()}"
            for radius, width in ((11, 4), (28, 2)):
                self.canvas.create_oval(cx - radius, cy - radius, cx + radius, cy + radius, outline="#22d3ee", width=width, tags=tag)
            self.canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill="#f0abfc", outline="", tags=tag)
            self.root.after(900, lambda: self.canvas.delete(tag))
        except tk.TclError:
            pass

    # ------------------------------------------------------------------ 设置持久化
    def _load_settings(self) -> dict:
        """读 settings.json，缺字段就用默认值补齐（旧版本文件也能直接吃）。"""
        data = json.loads(json.dumps(DEFAULT_SETTINGS))
        try:
            stored = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return data
        if not isinstance(stored, dict):
            return data
        for key, value in stored.items():
            if key == "schedule":
                continue
            if key in data:
                data[key] = value

        # 加密字段优先于明文；解不开（换了机器/账户）就退回默认值，让用户重填一次。
        token = stored.get("pin_enc")
        if isinstance(token, str) and token:
            plain = decrypt_secret(token)
            if plain is not None:
                data["pin"] = plain

        schedule = stored.get("schedule")
        if isinstance(schedule, dict):
            cfg = data["schedule"]
            cfg["enabled"] = bool(schedule.get("enabled"))
            raw_entries = schedule.get("entries")
            if isinstance(raw_entries, list):
                cfg["entries"] = [
                    entry for entry in (normalize_entry(e) for e in raw_entries if isinstance(e, dict)) if entry
                ]
            elif "hour" in schedule and "minute" in schedule:
                # 旧版只有单个时间点：自动升级成一条，不让用户白设一次
                legacy = normalize_entry(schedule)
                cfg["entries"] = [legacy] if legacy else []

        history = data.get("wifi_history")
        cleaned: list[dict] = []
        seen: set[str] = set()
        if isinstance(history, list):
            for item in history:
                if not isinstance(item, dict):
                    continue
                serial = str(item.get("serial") or "").strip()
                if not serial or serial in seen:
                    continue
                seen.add(serial)
                cleaned.append(
                    {
                        "serial": serial,
                        "model": str(item.get("model") or ""),
                        "last_seen": str(item.get("last_seen") or ""),
                    }
                )
        data["wifi_history"] = cleaned[:MAX_WIFI_HISTORY]
        return data

    def _save_settings(self) -> None:
        if self.pin_var is not None:
            self.settings["pin"] = self.pin_var.get().strip()
        if getattr(self, "pattern_var", None) is not None:
            self.settings["pattern"] = bool(self.pattern_var.get())
        payload = dict(self.settings)
        pin = str(payload.pop("pin", "") or "")
        payload.pop("pin_enc", None)
        if pin:
            token = encrypt_secret(pin)
            if token:
                payload["pin_enc"] = token
            else:
                # 加密不可用（非 Windows）才退化成明文，并标注出来免得误以为安全
                payload["pin"] = pin
                payload["pin_plain"] = True
        try:
            SETTINGS_FILE.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            if hasattr(self, "log_text"):
                self._log(f"设置保存失败：{exc}")

    # ------------------------------------------------------------------ 定时任务
    def _schedule_cfg(self) -> dict:
        cfg = self.settings.get("schedule")
        if not isinstance(cfg, dict):
            cfg = {"enabled": False, "entries": []}
            self.settings["schedule"] = cfg
        entries = cfg.get("entries")
        if not isinstance(entries, list):
            entries = []
            cfg["entries"] = entries
        # 就地洗数据而不是每读一次重建一批 dict：区间随机抽中的 `pick` 存在条目里，
        # 一旦对象被换掉，界面显示的「下次 08:26」和真正触发的时刻就对不上了。
        cleaned: list[dict] = []
        for raw in entries:
            if not isinstance(raw, dict):
                continue
            clean = normalize_entry(raw)
            if not clean:
                continue
            raw.clear()
            raw.update(clean)
            cleaned.append(raw)
        if len(cleaned) != len(entries):
            entries[:] = cleaned
        return cfg

    @staticmethod
    def _entry_allows_day(entry: dict, day: datetime) -> bool:
        if entry.get("mode") == "workday":
            # 按国家法定节假日/调休走：春节等长假跳过，调休补班的周末照常执行
            return is_cn_workday(day)
        return True

    @staticmethod
    def _entry_window(entry: dict, day: datetime) -> tuple[datetime, datetime]:
        """这条时间点在 `day` 那天的执行窗口；普通条目首尾同一个时刻。"""
        start = day.replace(
            hour=int(entry["hour"]), minute=int(entry["minute"]), second=0, microsecond=0
        )
        if not entry.get("rand"):
            return start, start
        end = day.replace(
            hour=int(entry["end_hour"]),
            minute=int(entry["end_minute"]),
            second=0,
            microsecond=0,
        )
        return start, end

    def _entry_pick(self, entry: dict, day: datetime) -> datetime:
        """区间随机：当天第一次问时抽一个点，之后当天不再变。

        存进条目而不是每次现算，是为了「界面上显示 08:26」就等于「真的 08:26 跑」。
        """
        start, end = self._entry_window(entry, day)
        stamp = str(entry.get("pick") or "")
        if stamp[:10] == f"{day:%Y-%m-%d}":
            try:
                picked = datetime.strptime(stamp, PICK_FMT)
            except ValueError:
                picked = None
            if picked is not None and start <= picked <= end:
                return picked
        span = int((end - start).total_seconds())
        # 抽到区间两端也允许，但点得是整分钟，跟界面上的时:分对得上
        offset = random.randint(0, span // 60) * 60 if span >= 60 else 0
        picked = start + timedelta(seconds=offset)
        entry["pick"] = picked.strftime(PICK_FMT)
        return picked

    def _entry_next_run(self, entry: dict, now: datetime | None = None) -> datetime | None:
        """这条时间点的下一次执行时刻；一次性且已跑过就没有了。"""
        if entry.get("mode") == "once" and entry.get("last_run"):
            return None
        now = now or datetime.now()
        # 得能跨过春节 9 天连休 + 周末：只看 8 天会在长假第一天误报「已跑完」
        for offset in range(0, 32):
            day = now + timedelta(days=offset)
            if not self._entry_allows_day(entry, day):
                continue
            start, end = self._entry_window(entry, day)
            if entry.get("rand"):
                # 只要窗口还没过完，今天这一趟就还可能在等（电脑刚从睡眠醒来也算）。
                # 但今天已经跑过的那次不能再当成"下一次"——否则跑完后整段窗口内
                # 界面都会停在已经过去的时刻（比如 09:24 还写着「最近 08:26」）。
                if now <= end:
                    key = f"{day:%Y-%m-%d} 随机 {start:%H:%M}-{end:%H:%M}"
                    if entry.get("last_run") != key:
                        return self._entry_pick(entry, day)
                continue
            if start > now:
                return start
        return None

    def _next_schedule_run(self, cfg: dict | None = None) -> datetime | None:
        cfg = cfg or self._schedule_cfg()
        if not cfg.get("enabled"):
            return None
        now = datetime.now()
        candidates = [
            run for run in (self._entry_next_run(entry, now) for entry in cfg["entries"]) if run
        ]
        return min(candidates) if candidates else None

    @staticmethod
    def _when_label(when: datetime, now: datetime | None = None) -> str:
        """下一次执行的显示：不是今天就带上日期，别让「08:26」看着像今天已经过了。"""
        now = now or datetime.now()
        days = (when.date() - now.date()).days
        if days == 0:
            return f"{when:%H:%M}"
        if days == 1:
            return f"明天 {when:%H:%M}"
        return f"{when:%m-%d} {when:%H:%M}"

    def _schedule_summary(self, cfg: dict | None = None) -> str:
        cfg = cfg or self._schedule_cfg()
        entries = cfg.get("entries") or []
        if not entries:
            return "未设置时间"
        nearest = self._next_schedule_run(cfg)
        if nearest is None:
            return "已跑完"
        when_next = self._when_label(nearest)
        # 今天正赶上法定假日：说清楚工作日条目是被跳过了，而不是程序没跑
        holiday_note = (
            " · 今日节假日跳过"
            if is_cn_holiday(datetime.now())
            and any(e.get("mode") == "workday" for e in entries)
            else ""
        )
        if len(entries) == 1:
            entry = entries[0]
            when = f"{int(entry['hour']):02d}:{int(entry['minute']):02d}"
            if entry.get("rand"):
                when += f"~{int(entry['end_hour']):02d}:{int(entry['end_minute']):02d}"
            return f"{when_next} {MODE_SHORT.get(entry.get('mode'), '')} {when}{' 随机' if entry.get('rand') else ''}{holiday_note}"
        return f"{len(entries)} 个时间·最近 {when_next}{holiday_note}"

    def _refresh_schedule_btn(self) -> None:
        btn = getattr(self, "schedule_btn", None)
        if btn is None:
            return
        cfg = self._schedule_cfg()
        if not cfg.get("enabled"):
            text = "定时自动执行…"
        else:
            text = f"定时：{self._schedule_summary(cfg)}"
        if getattr(self, "_sched_btn_text", None) == text:
            return
        self._sched_btn_text = text
        btn.configure(text=text)

    def open_schedule_dialog(self) -> None:
        ScheduleDialog(self)

    def _schedule_tick(self) -> None:
        try:
            self._check_schedule()
            # 时间在走：跨过下一次的点、或进入第二天，按钮上的「最近 xx:xx」得跟着变，
            # 不能只在触发那一刻算一次然后一直挂着过期的字。
            self._refresh_schedule_btn()
        except Exception as exc:
            self._log(f"定时检查异常：{exc}")
        finally:
            if not self.stop_event.is_set():
                self.root.after(15000, self._schedule_tick)

    def _check_schedule(self) -> None:
        cfg = self._schedule_cfg()
        if not cfg.get("enabled") or not cfg["entries"]:
            return
        now = datetime.now()
        grace = timedelta(seconds=300)
        due: list[tuple[dict, datetime]] = []
        for entry in cfg["entries"]:
            if not self._entry_allows_day(entry, now):
                continue
            start, end = self._entry_window(entry, now)
            if entry.get("rand"):
                # 抽中的点还没到就先等着；窗口结束后 5 分钟仍允许补跑
                if now < start or now > end + grace:
                    continue
                picked = self._entry_pick(entry, now)
                if now < picked:
                    continue
                key = f"{now:%Y-%m-%d} 随机 {start:%H:%M}-{end:%H:%M}"
                if entry.get("last_run") == key:
                    continue
                entry["last_run"] = key
                due.append((entry, picked))
                continue
            delta = (now - start).total_seconds()
            # 只认目标时刻之后的 5 分钟：程序刚启动、电脑刚唤醒时补跑半夜的班毫无意义。
            if not (0 <= delta <= 300):
                continue
            key = f"{now:%Y-%m-%d} {int(entry['hour']):02d}:{int(entry['minute']):02d}"
            if entry.get("last_run") == key:
                continue
            entry["last_run"] = key
            due.append((entry, start))
        if not due:
            return
        self._save_settings()
        self._refresh_schedule_btn()
        stamps = "、".join(f"{run:%H:%M}" for _entry, run in due)
        self._log(f"定时任务触发（{stamps}）：一键解锁 + 打开钉钉")
        # 同一分钟撞车的多个时间点只跑一次，别解锁两遍
        self._run_scheduled_job()

    def _ensure_device_for_job(self) -> tuple[bool, str]:
        """开跑前把设备弄上线：当前设备 → 扫一遍 → 按记下的地址逐个重连。"""
        if self.serial:
            try:
                if self.controller.connect(self.serial).state == "device":
                    return True, ""
            except ADBError:
                pass
        remembered = str(self.settings.get("last_device") or "").strip()
        try:
            online = [d for d in self.controller.list_devices() if d.state == "device"]
        except ADBError as exc:
            return False, str(exc)
        pick = next((d for d in online if d.serial == remembered), None) or (online[0] if online else None)
        if pick is not None:
            return (True, "") if self.activate_serial(pick.serial) else (False, "设备连接失败")
        # 无线设备掉线后不会自己回来。按存过的地址一个个试（最新的先试），
        # 手机换了 IP 的时候，靠后面的旧地址还有机会撞上。
        candidates: list[str] = []
        if remembered and self.controller.is_network_serial(remembered):
            candidates.append(remembered)
        candidates += [item["serial"] for item in self._wifi_history()]
        errors: list[str] = []
        for serial in dict.fromkeys(candidates):
            host, _, port = serial.rpartition(":")
            try:
                self.controller.connect_tcp(host, int(port))
            except (ADBError, ValueError) as exc:
                errors.append(f"{serial}：{exc}")
                continue
            if self.activate_serial(serial):
                return True, ""
            errors.append(f"{serial}：连接上了但不可用")
        if errors:
            return False, f"手机不在线（试了 {len(errors)} 个地址），请检查 Wi-Fi"
        return False, "没有可用设备，请先连接手机"

    def _run_scheduled_job(self) -> None:
        if self.quick_busy:
            self._log("定时任务跳过：一键流程正在执行")
            return
        ok, message = self._ensure_device_for_job()
        if not ok:
            self._set_status(f"定时任务跳过：{message}", error=True)
            self._log(f"定时任务跳过：{message}")
            return
        self.one_tap_dingtalk()

    def _start_capture_thread(self) -> None:
        if self.capture_thread and self.capture_thread.is_alive():
            return
        self.capture_thread = CaptureThread(
            self.controller,
            lambda: self.serial,
            self.events,
            self.stop_event,
            self._on_frame,
            lambda: bool(self.stream_var.get()),
            self._stream_size,
        )
        self.capture_thread.start()

    def _stream_size(self) -> tuple[int, int]:
        """Half the panel resolution keeps the encoder cheap and the picture sharp."""
        width, height = self.phone_size
        if width <= 0 or height <= 0:
            return (720, 1520)
        return (max(2, (width // 2) // 2 * 2), max(2, (height // 2) // 2 * 2))

    def _on_frame(self, payload, width: int, height: int) -> None:
        """Called from the capture thread: keep only the freshest frame."""
        with self._frame_lock:
            self._pending_frame = (payload, width, height)

    def _pump_frame(self) -> None:
        with self._frame_lock:
            pending, self._pending_frame = self._pending_frame, None
        if pending is not None:
            self._apply_frame(*pending)
        if not self.stop_event.is_set():
            self.root.after(16, self._pump_frame)

    def _apply_frame(self, payload, width: int, height: int) -> None:
        image = payload if isinstance(payload, Image.Image) else Image.fromarray(payload)
        self.phone_image = image
        self.frame_size = (width or image.width, height or image.height)
        now = time.monotonic()
        if self.last_frame_time:
            instant = 1.0 / max(now - self.last_frame_time, 0.001)
            self.fps = self.fps * 0.8 + instant * 0.2 if self.fps else instant
        self.last_frame_time = now
        self.fps_var.set(f"FPS: {self.fps:.1f}")
        if self.mini_active and self.mini_win is not None:
            # 主窗收起来了：只画迷你窗，省掉大画布的缩放和拷贝
            self._render_mini()
        else:
            self._render_frame()
        self._clear_error()

    def _toggle_stream_mode(self) -> None:
        enabled = bool(self.stream_var.get())
        self.lowres_check.configure(state="disabled" if enabled else "normal")
        if enabled and self.lowres_var.get() and self.serial:
            # Never stream a resolution we downgraded for the stills path.
            self.lowres_var.set(False)
            self._toggle_lowres()
        self._log("已切换为流畅投屏（H.264 视频流）" if enabled else "已切换为截图模式（兼容）")
        if self.capture_thread:
            self.capture_thread.interrupt()

    # ---------------------------------------------------- 老板键 / 迷你悬浮窗
    def _hotkey_hint_text(self) -> str:
        return (
            f"热键 {self._hotkey_labels.get('boss', '--')} 隐身 · "
            f"{self._hotkey_labels.get('mini', '--')} 迷你 · "
            f"{self._hotkey_labels.get('brain', '--')} 副脑"
        )

    def _start_hotkeys(self) -> None:
        if not sys.platform.startswith("win"):
            return
        ctrl_alt = HotkeyThread.MOD_CONTROL | HotkeyThread.MOD_ALT
        ctrl_shift = HotkeyThread.MOD_CONTROL | HotkeyThread.MOD_SHIFT
        # 同组按顺序试；Ctrl+Alt+Q 在不少办公机上已被输入法/词典占用，自动降级到 Ctrl+Shift+Q
        groups = [
            (
                "boss",
                [
                    (1, ctrl_alt, 0x51, "Ctrl+Alt+Q"),
                    (2, ctrl_shift, 0x51, "Ctrl+Shift+Q"),
                    (3, ctrl_alt, 0x58, "Ctrl+Alt+X"),
                    (4, ctrl_alt, 0x48, "Ctrl+Alt+H"),
                ],
            ),
            (
                "mini",
                [
                    (5, ctrl_alt, 0x4D, "Ctrl+Alt+M"),
                    (6, ctrl_shift, 0x4D, "Ctrl+Shift+M"),
                ],
            ),
            # 代驾紧急接管：任何窗口按了都立刻停下，后续步骤不再执行
            (
                "stop",
                [
                    (7, ctrl_alt, 0x53, "Ctrl+Alt+S"),
                    (8, ctrl_shift, 0x53, "Ctrl+Shift+S"),
                ],
            ),
            # 副脑指挥中心：随时呼出/收起（主窗隐身或迷你时也能按）
            (
                "brain",
                [
                    (9, ctrl_alt, 0x4A, "Ctrl+Alt+J"),
                    (10, ctrl_shift, 0x4A, "Ctrl+Shift+J"),
                ],
            ),
        ]
        self.hotkey_thread = HotkeyThread(self.events, groups, self.stop_event)
        self.hotkey_thread.start()

    def _set_capture_paused(self, paused: bool) -> None:
        thread = self.capture_thread
        if thread is None:
            return
        if paused:
            thread.pause()
        else:
            thread.unpause()

    def _hide_dialogs(self) -> None:
        self._hidden_dialogs = []
        for win in list(self.root.winfo_children()):
            if not isinstance(win, tk.Toplevel) or win is self.mini_win:
                continue
            try:
                if win.winfo_exists() and win.state() != "withdrawn":
                    win.withdraw()
                    self._hidden_dialogs.append(win)
            except tk.TclError:
                pass

    def _restore_dialogs(self) -> None:
        for win in self._hidden_dialogs:
            try:
                if win.winfo_exists():
                    win.deiconify()
                    win.lift()
            except tk.TclError:
                pass
        self._hidden_dialogs = []

    # ---------- 托盘右键小菜单（自绘 Toplevel；主窗/迷你窗都收起时也能显示）
    def _show_tray_menu(self, entries=None, x=None, y=None) -> None:
        """弹出小菜单。默认是托盘右键菜单（贴右下角）；迷你窗右键时传入 entries 与鼠标坐标。"""
        self._close_tray_menu()
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.configure(bg="#c9d1d9")
        frame = tk.Frame(top, bg="#ffffff")
        frame.pack(fill="both", expand=True, padx=1, pady=1)
        if entries is None:
            entries = [
                ("显示主窗口", self.show_main_window),
                ("副脑指挥中心", self.open_brain),
                ("迷你悬浮", self._enter_mini_from_tray),
                None,
                ("退出 PhoneMirror", self._on_close),
            ]
        for entry in entries:
            if entry is None:
                tk.Frame(frame, bg="#e5e7eb", height=1).pack(fill="x", padx=8, pady=4)
                continue
            text, command = entry
            item = tk.Label(
                frame, text=text, bg="#ffffff", fg="#1f2328",
                font=("Microsoft YaHei UI", 9), anchor="w",
                padx=16, pady=6, width=18, cursor="hand2",
            )
            item.pack(fill="x")
            item.bind("<Enter>", lambda _e, w=item: w.configure(bg="#e8f3ff"))
            item.bind("<Leave>", lambda _e, w=item: w.configure(bg="#ffffff"))
            item.bind("<Button-1>", lambda _e, c=command: self._run_tray_menu(c))
        top.update_idletasks()
        width = max(top.winfo_reqwidth(), 150)
        height = max(top.winfo_reqheight(), 90)
        screen_w = top.winfo_screenwidth()
        screen_h = top.winfo_screenheight()
        if x is None or y is None:
            x = max(0, screen_w - width - 16)
            y = max(0, screen_h - height - 56)
        else:
            x = max(0, min(int(x), max(0, screen_w - width - 8)))
            y = max(0, min(int(y), max(0, screen_h - height - 8)))
        top.geometry(f"{width}x{height}+{x}+{y}")
        top.deiconify()
        top.lift()
        try:
            top.focus_force()
        except tk.TclError:
            pass
        top.bind("<Escape>", lambda _e: self._close_tray_menu())
        top.bind("<FocusOut>", self._on_tray_menu_focus_out)
        self._tray_menu_win = top
        top.after(90, self._tray_menu_watch)

    def _on_tray_menu_focus_out(self, _event: tk.Event) -> None:
        top = self._tray_menu_win
        if top is not None and top.winfo_exists():
            # 延迟一点：点菜单项时也可能先触发 FocusOut
            top.after(120, self._close_tray_menu_if_outside)

    def _tray_menu_inside(self, top: tk.Toplevel) -> bool:
        try:
            px, py = self.root.winfo_pointerxy()
            mx, my = top.winfo_rootx(), top.winfo_rooty()
            return mx <= px < mx + top.winfo_width() and my <= py < my + top.winfo_height()
        except tk.TclError:
            return True

    def _close_tray_menu_if_outside(self) -> None:
        top = self._tray_menu_win
        if top is None or not top.winfo_exists():
            return
        if not self._tray_menu_inside(top):
            self._close_tray_menu()

    def _tray_menu_watch(self) -> None:
        """窗口收起时 FocusOut 不一定来：轮询鼠标，点到菜单外就收起。"""
        top = self._tray_menu_win
        if top is None or not top.winfo_exists():
            return
        try:
            pressed = bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
            if pressed and not self._tray_menu_inside(top):
                self._close_tray_menu()
                return
            top.after(80, self._tray_menu_watch)
        except tk.TclError:
            return

    def _run_tray_menu(self, command) -> None:
        self._close_tray_menu()
        if command is not None:
            command()

    def _close_tray_menu(self) -> None:
        top, self._tray_menu_win = self._tray_menu_win, None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass

    def show_main_window(self) -> None:
        """托盘「显示主窗口」/ 左键点托盘：不管在隐身还是迷你态，都回到主界面并拉到最前。"""
        self._close_tray_menu()
        self.boss_hidden = False
        self._mini_was_open = False
        self._set_capture_paused(False)
        if self.mini_active or (self.mini_win is not None and self.mini_win.winfo_exists()):
            self._exit_mini()
        else:
            self.root.deiconify()
            self._restore_dialogs()
            self.root.lift()
            self.root.update_idletasks()
            self._render_frame()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(180, self._drop_topmost)
            self.root.focus_force()
        except tk.TclError:
            pass

    def _enter_mini_from_tray(self) -> None:
        if self.boss_hidden:
            self.show_main_window()
        if self.mini_active and self.mini_win is not None:
            try:
                self.mini_win.lift()
            except tk.TclError:
                pass
            return
        self._enter_mini()

    def toggle_boss(self) -> None:
        if self.boss_hidden:
            self._show_from_boss()
        else:
            self._enter_boss()

    def _enter_boss(self) -> None:
        """老板键隐身：主窗、对话框、迷你窗全收，同时停掉取流，不留后台流量。"""
        if self.boss_hidden:
            return
        self._hide_dialogs()
        self._mini_was_open = bool(self.mini_active and self.mini_win is not None)
        if self._mini_was_open and self.mini_win is not None:
            try:
                self.mini_win.withdraw()
            except tk.TclError:
                pass
        self.boss_hidden = True
        self._set_capture_paused(True)
        with self._frame_lock:
            self._pending_frame = None
        self.root.withdraw()

    def _show_from_boss(self) -> None:
        if not self.boss_hidden:
            return
        self.boss_hidden = False
        self._set_capture_paused(False)
        self._restore_dialogs()
        if self._mini_was_open and self.mini_active and self.mini_win is not None:
            try:
                self.mini_win.deiconify()
                self.mini_win.attributes("-topmost", True)
                self.mini_win.lift()
            except tk.TclError:
                pass
            self._mini_was_open = False
            self._render_mini()
            return
        self._mini_was_open = False
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.attributes("-topmost", True)
            self.root.after(180, self._drop_topmost)
            self.root.focus_force()
        except tk.TclError:
            pass
        self._render_frame()

    def _drop_topmost(self) -> None:
        try:
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass

    def toggle_mini(self) -> None:
        if self.boss_hidden:
            self._show_from_boss()
            return
        if self.mini_win is not None and self.mini_win.winfo_exists():
            self._exit_mini()
        else:
            self._enter_mini()

    def _enter_mini(self) -> None:
        if self.mini_win is not None and self.mini_win.winfo_exists():
            return
        self._hide_dialogs()
        self._close_tray_menu()
        top = tk.Toplevel(self.root)
        top.withdraw()
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        try:
            top.attributes("-alpha", 0.78)
        except tk.TclError:
            pass
        top.configure(bg="#2a3644")
        width, height = self.MINI_W, self.MINI_H
        screen_w = top.winfo_screenwidth()
        x = max(0, screen_w - width - 22)
        y = 84
        self._mini_x, self._mini_y, self._mini_w, self._mini_h = x, y, width, height
        top.geometry(f"{width}x{height}+{x}+{y}")

        outer = tk.Frame(top, bg="#2a3644")
        outer.pack(fill="both", expand=True, padx=1, pady=1)

        # 顶部窄条：左边拖动移动窗口，右边 ⤢ 回主窗口
        bar = tk.Frame(outer, bg="#1b2533", height=self.MINI_BAR_H)
        bar.pack(fill="x", side="top")
        bar.pack_propagate(False)
        handle = tk.Label(
            bar, text="⠿ PhoneMirror", bg="#1b2533", fg="#8fa3b8",
            font=("Microsoft YaHei UI", 8), anchor="w", padx=6, cursor="fleur",
        )
        handle.pack(side="left", fill="y")
        zoom = tk.Label(
            bar, text="⤢", bg="#1b2533", fg="#9fd6ff",
            font=("Microsoft YaHei UI", 10), padx=6, cursor="hand2",
        )
        zoom.pack(side="right", fill="y")
        zoom.bind("<Button-1>", lambda _e: self._exit_mini())
        for widget in (bar, handle, zoom):
            widget.bind("<Button-3>", self._mini_menu)
        for widget in (bar, handle):
            widget.bind("<ButtonPress-1>", self._mini_move_press)
            widget.bind("<B1-Motion>", self._mini_move_drag)
            widget.bind("<Enter>", lambda _e: self._mini_alpha(1.0))
            widget.bind("<Leave>", lambda _e: self._mini_alpha(0.78))

        # 画面区：点击=点手机，按住拖=滑手机；靠右/下边缘可拉大小
        label = tk.Label(
            outer, bg="#000000", fg="#8a8a8a",
            font=("Microsoft YaHei UI", 9), text="手机画面\n加载中…", justify="center",
        )
        label.pack(fill="both", expand=True)
        label.bind("<Enter>", lambda _e: self._mini_alpha(1.0))
        label.bind("<Leave>", lambda _e: self._mini_alpha(0.78))
        label.bind("<ButtonPress-1>", self._mini_press)
        label.bind("<B1-Motion>", self._mini_drag)
        label.bind("<ButtonRelease-1>", self._mini_release)
        label.bind("<Motion>", self._mini_hover)
        label.bind("<Button-3>", self._mini_menu)

        # 右下角缩放把手
        grip = tk.Label(
            outer, text="◢", bg="#101a26", fg="#7d93a8",
            font=("Microsoft YaHei UI", 9), cursor="size_nw_se",
        )
        grip.place(relx=1.0, rely=1.0, anchor="se", width=16, height=16)
        grip.bind("<ButtonPress-1>", self._mini_resize_press)
        grip.bind("<B1-Motion>", self._mini_resize_drag)
        grip.bind("<ButtonRelease-1>", self._mini_resize_release)
        grip.bind("<Button-3>", self._mini_menu)

        self.mini_win = top
        self.mini_label = label
        self._mini_grip = grip
        self._mini_photo = None
        self._mini_img_map = None
        self._mini_moved = False
        self._mini_resizing = ""
        self._mini_touch = None
        self.mini_active = True
        self.root.withdraw()
        top.deiconify()
        top.update_idletasks()
        self._render_mini()
        self._log("迷你悬浮窗：直接在画面里点/滑操作手机；拖标题条移动，拖右下角改大小")

    def _exit_mini(self) -> None:
        self.mini_active = False
        self._mini_resizing = ""
        self._mini_touch = None
        top, self.mini_win = self.mini_win, None
        self.mini_label = None
        self._mini_grip = None
        self._mini_photo = None
        self._mini_img_map = None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass
        self.root.deiconify()
        self.root.lift()
        self._restore_dialogs()
        try:
            self.root.focus_force()
        except tk.TclError:
            pass
        self.root.update_idletasks()
        self._render_frame()
        self._log("已从迷你悬浮窗回到主界面")

    def _mini_alpha(self, value: float) -> None:
        if self.mini_win is None:
            return
        try:
            self.mini_win.attributes("-alpha", value)
        except tk.TclError:
            pass

    # ---------- 迷你窗：拖顶部标题条移动窗口
    def _mini_move_press(self, event: tk.Event) -> None:
        self._mini_press_xy = (event.x_root, event.y_root)
        if self.mini_win is not None:
            self._mini_origin = (self.mini_win.winfo_x(), self.mini_win.winfo_y())

    def _mini_move_drag(self, event: tk.Event) -> None:
        if self.mini_win is None:
            return
        dx = event.x_root - self._mini_press_xy[0]
        dy = event.y_root - self._mini_press_xy[1]
        screen_w = self.mini_win.winfo_screenwidth()
        nx = max(0, min(self._mini_origin[0] + dx, max(0, screen_w - self._mini_w)))
        ny = max(0, self._mini_origin[1] + dy)
        self._mini_x, self._mini_y = nx, ny
        try:
            self.mini_win.geometry(f"+{nx}+{ny}")
        except tk.TclError:
            pass

    # ---------- 迷你窗：改大小（右下角把手 / 画面右、下边缘）
    def _mini_apply_size(self, width: float, height: float) -> None:
        if self.mini_win is None:
            return
        max_w = max(self.MINI_MIN_W, self.mini_win.winfo_screenwidth() - self._mini_x - 4)
        max_h = max(self.MINI_MIN_H, self.mini_win.winfo_screenheight() - self._mini_y - 4)
        width = int(max(self.MINI_MIN_W, min(max_w, width)))
        height = int(max(self.MINI_MIN_H, min(max_h, height)))
        if (width, height) == (self._mini_w, self._mini_h):
            return
        self._mini_w, self._mini_h = width, height
        try:
            self.mini_win.geometry(f"{width}x{height}+{self._mini_x}+{self._mini_y}")
            self.mini_win.update_idletasks()
        except tk.TclError:
            return
        self._render_mini()

    def _mini_resize_press(self, event: tk.Event) -> None:
        self._mini_resizing = "se"
        self._mini_resize_start = (event.x_root, event.y_root, self._mini_w, self._mini_h)
        self._mini_touch = None

    def _mini_resize_drag(self, event: tk.Event) -> None:
        if self.mini_win is None or not self._mini_resizing:
            return
        sx, sy, sw, sh = self._mini_resize_start
        self._mini_apply_size(sw + (event.x_root - sx), sh + (event.y_root - sy))

    def _mini_resize_release(self, _event: tk.Event) -> None:
        self._mini_resizing = ""

    # ---------- 迷你窗：画面里的点 / 滑 = 直接操作手机
    def _mini_hover(self, event: tk.Event) -> None:
        """鼠标靠近画面右/下边缘时换成缩放光标，提示这里能拖大小。"""
        label = self.mini_label
        if label is None:
            return
        w = label.winfo_width()
        h = label.winfo_height()
        near_e = event.x >= w - 6
        near_s = event.y >= h - 6
        if near_e and near_s:
            cursor = "size_nw_se"
        elif near_e:
            cursor = "size_we"
        elif near_s:
            cursor = "size_ns"
        else:
            cursor = ""
        try:
            label.configure(cursor=cursor)
        except tk.TclError:
            pass

    def _mini_press(self, event: tk.Event) -> None:
        if self.mini_label is None:
            return
        self._mini_press_xy = (event.x_root, event.y_root)
        self._mini_moved = False
        self._mini_touch = None
        # 画面右/下边缘 5px 内按下 → 当作拉大小，不点手机
        w = self.mini_label.winfo_width()
        h = self.mini_label.winfo_height()
        near_e = event.x >= w - 5
        near_s = event.y >= h - 5
        if near_e or near_s:
            if near_e and near_s:
                self._mini_resizing = "se"
            elif near_e:
                self._mini_resizing = "e"
            else:
                self._mini_resizing = "s"
            self._mini_resize_start = (event.x_root, event.y_root, self._mini_w, self._mini_h)
            return
        if self.locked or self.link_down or not self.serial:
            return
        self._mini_touch = (event.x, event.y, event.x, event.y)

    def _mini_drag(self, event: tk.Event) -> None:
        if self._mini_resizing:
            if self.mini_win is None:
                return
            sx, sy, sw, sh = self._mini_resize_start
            dx = event.x_root - sx
            dy = event.y_root - sy
            new_w = sw + dx if "e" in self._mini_resizing else sw
            new_h = sh + dy if "s" in self._mini_resizing else sh
            self._mini_apply_size(new_w, new_h)
            return
        if not self._mini_touch:
            return
        x0, y0, _, _ = self._mini_touch
        dx = event.x_root - self._mini_press_xy[0]
        dy = event.y_root - self._mini_press_xy[1]
        if abs(dx) + abs(dy) > 5:
            self._mini_moved = True
        self._mini_touch = (x0, y0, event.x, event.y)

    def _mini_release(self, event: tk.Event) -> None:
        if self._mini_resizing:
            self._mini_resizing = ""
            return
        touch, self._mini_touch = self._mini_touch, None
        if not touch or not self.serial:
            return
        x0, y0, x1, y1 = touch
        start = self._mini_to_phone(x0, y0)
        end = self._mini_to_phone(x1, y1)
        if start is None or end is None:
            return
        try:
            if not self._mini_moved:
                self.controller.tap(self.serial, start[0], start[1])
            else:
                distance = math.hypot(x1 - x0, y1 - y0)
                duration = max(180, min(1200, int(distance * 3)))
                self.controller.swipe(self.serial, start[0], start[1], end[0], end[1], duration)
        except ADBError as exc:
            self._fail_input(exc)

    def _mini_to_phone(self, x: int, y: int) -> tuple[int, int] | None:
        """把迷你窗画面里的坐标换算成手机屏幕坐标。"""
        info = self._mini_img_map
        if not info or not self.phone_image:
            return None
        scale, offx, offy, disp_w, disp_h = info
        if not (offx <= x <= offx + disp_w and offy <= y <= offy + disp_h):
            return None
        ref_w, ref_h = self.frame_size if self.frame_size[0] else self.phone_image.size
        ratio_x = self.phone_size[0] / ref_w if self.phone_size[0] else 1.0
        ratio_y = self.phone_size[1] / ref_h if self.phone_size[1] else 1.0
        px = int((x - offx) / max(scale, 1e-4) * ratio_x)
        py = int((y - offy) / max(scale, 1e-4) * ratio_y)
        if self.phone_size[0]:
            px = max(0, min(self.phone_size[0] - 1, px))
        if self.phone_size[1]:
            py = max(0, min(self.phone_size[1] - 1, py))
        return px, py

    def _mini_menu(self, event: tk.Event) -> None:
        # 主窗在迷你态是 withdraw 的，tk.Menu 贴不出来 → 用自绘小菜单
        self._show_tray_menu(
            entries=[
                ("回到主窗口", self._exit_mini),
                None,
                ("退出 PhoneMirror", self._on_close),
            ],
            x=event.x_root,
            y=event.y_root,
        )

    def _mini_notice(self, text: str) -> None:
        """迷你窗里没有画面可画时（锁屏/断线）给一行提示，别停着旧画面误导人。"""
        if self.mini_label is None:
            return
        try:
            self._mini_photo = None
            self._mini_img_map = None
            self.mini_label.configure(image="", text=text, fg="#e6a23c", font=("Microsoft YaHei UI", 10))
        except tk.TclError:
            pass

    def _render_mini(self) -> None:
        label = self.mini_label
        if label is None or self.phone_image is None:
            return
        try:
            w = max(self._mini_w - 2, 1)
            h = max(self._mini_h - 2 - self.MINI_BAR_H, 1)
            if w <= 20 or h <= 20:
                return
            source = self.phone_image
            frame = source.copy()
            frame.thumbnail((w, h), Image.Resampling.BILINEAR)
            disp_w, disp_h = frame.size
            scale = disp_w / max(source.width, 1)
            offx = (w - disp_w) // 2
            offy = (h - disp_h) // 2
            # Tk Label 的 image 在标签内居中显示，这里的偏移要和它一致
            self._mini_img_map = (scale, offx, offy, disp_w, disp_h)
            self._mini_photo = ImageTk.PhotoImage(frame)
            label.configure(image=self._mini_photo, text="", compound="center")
        except (tk.TclError, ValueError):
            pass

    def _set_status(self, text: str, error: bool = False) -> None:
        self.status_var.set(text)
        style = ttk.Style()
        style.configure("Status.TLabel", foreground=("#b42318" if error else "#1f6f43"))
        self.error_active = error
        if not error:
            self.ok_status = text

    def _clear_error(self) -> None:
        if not self.error_active:
            return
        if self.link_down:
            target = self.LINK_HINT
        elif self.locked:
            target = self.LOCK_HINT
        else:
            target = self.ok_status
        if self.status_var.get() != target:
            self._set_status(target, error=self.link_down or self.locked)

    def _draw_notice(self, title: str, body: str, color: str = "#e6a23c") -> None:
        self._reset_canvas()
        width = max(self.canvas.winfo_width(), 1)
        height = max(self.canvas.winfo_height(), 1)
        self.canvas.create_text(
            width // 2,
            height // 2 - 26,
            text=title,
            fill=color,
            font=("Microsoft YaHei UI", 16, "bold"),
        )
        self.canvas.create_text(
            width // 2,
            height // 2 + 30,
            text=body,
            fill="#999999",
            font=("Microsoft YaHei UI", 10),
            justify="center",
        )

    def _draw_lock_overlay(self) -> None:
        """Render a blind PIN pad while screencap is blocked by FLAG_SECURE."""
        if not self.keypad_map:
            self._draw_notice(self.lock_title, self.pad_hint, color="#e6a23c")
            return

        self._reset_canvas()
        width = max(self.canvas.winfo_width(), 1)
        height = max(self.canvas.winfo_height(), 1)

        self.canvas.create_text(
            width // 2,
            24,
            text="手机已锁屏 · 画面被系统屏蔽，但可用此键盘盲打解锁",
            fill="#e6a23c",
            font=("Microsoft YaHei UI", 11, "bold"),
        )
        dots = "●" * len(self.pin_buffer) if self.pin_buffer else "尚未输入"
        self.canvas.create_text(
            width // 2,
            56,
            text=dots,
            fill=("#e5e7eb" if self.pin_buffer else "#6b7280"),
            font=("Microsoft YaHei UI", 14),
        )

        pad_w = min(width - 80, 330)
        pad_h = min(height - 140, 400)
        cell_w = pad_w / 3
        cell_h = pad_h / 4
        left = (width - pad_w) / 2
        top = 92

        for row, keys in enumerate(self.PAD_LAYOUT):
            for col, key in enumerate(keys):
                x1 = left + col * cell_w + 5
                y1 = top + row * cell_h + 5
                x2 = left + (col + 1) * cell_w - 5
                y2 = top + (row + 1) * cell_h - 5
                tags = ("pad", f"pk_{key}")
                self.canvas.create_rectangle(
                    x1, y1, x2, y2, fill="#243044", outline="#3b4a63", width=1, tags=tags
                )
                self.canvas.create_text(
                    (x1 + x2) / 2,
                    (y1 + y2) / 2,
                    text=self.PAD_LABELS.get(key, key),
                    fill="#e5e7eb",
                    font=("Microsoft YaHei UI", 15 if len(key) == 1 else 12, "bold"),
                    tags=tags,
                )

        self.canvas.create_text(
            width // 2,
            top + pad_h + 26,
            text="也可以直接用电脑键盘输入数字，退格键删除，回车提交",
            fill="#6b7280",
            font=("Microsoft YaHei UI", 9),
        )

    def _keypad_hit(self, x: int, y: int) -> str | None:
        for item in self.canvas.find_overlapping(x, y, x, y):
            for tag in self.canvas.gettags(item):
                if tag.startswith("pk_"):
                    return tag[3:]
        return None

    def _enter_locked_state(self) -> None:
        """锁屏/息屏只报状态，绝不自动去读密码键盘。

        以前这里会立刻 dump 一次无障碍树把键盘摆出来，结果点一下「息屏」
        自己就蹦出键盘，而且每次息屏都白跑一次 2.5 秒的 dump、还要连带
        一次上滑（可能把别人的锁屏界面推走）。现在想要键盘就明确点
        「唤出解锁键盘」或「一键解锁 + 打开钉钉」，画面区只给一行提示。

        标题不区分"息屏"和"锁屏"：三星 AOD 下 mWakefulness 会漂、mScreenState
        恒为 ON，没有可靠的判据，写死一个反而更容易说错。
        """
        self.pin_buffer = ""
        self.keypad_map = {}
        self.lock_title = "手机已锁屏"
        self.pad_hint = (
            "画面区黑屏属于正常现象\n"
            "点「亮屏」点亮，或点「一键解锁 + 打开钉钉」直接进"
        )
        self._log("手机已锁屏/息屏：画面被系统屏蔽（未自动读取键盘）")
        self._set_status(self.LOCK_HINT, error=True)
        self._draw_lock_overlay()
        if self.mini_active:
            self._mini_notice("手机已锁屏\n点小窗放大后解锁")

    # 一键流程要拉起的应用。默认钉钉，可在 settings.json 里用
    # target_package / target_activity 换成任意应用（查法：
    # adb shell cmd package resolve-activity --brief <包名>）。
    DEFAULT_PACKAGE = "com.alibaba.android.rimet"
    DEFAULT_ACTIVITY = "com.alibaba.android.rimet.biz.LaunchHomeActivity"

    def _target_app(self) -> tuple[str, str]:
        pkg = str(self.settings.get("target_package") or self.DEFAULT_PACKAGE).strip()
        act = str(self.settings.get("target_activity") or self.DEFAULT_ACTIVITY).strip()
        return pkg, act

    def one_tap_dingtalk(self) -> None:
        """One button: wake -> unlock with the PIN -> bring DingTalk to front.

        Runs on a worker thread so the mirror keeps painting. The PIN never
        leaves this machine: it is only turned into blind tap events, and a
        rejected PIN stops the flow instead of retrying into a lockout.
        """
        if not self.serial:
            self._set_status("请先连接设备", error=True)
            self._log("请先连接设备，再点「一键解锁 + 打开钉钉」")
            return
        if self.quick_busy:
            return
        pin = (self.pin_var.get() if self.pin_var else "").strip()
        pattern_mode = bool(self.pattern_var.get()) if hasattr(self, "pattern_var") else False
        if pattern_mode and len("".join(ch for ch in pin if ch in "123456789")) < 4:
            self._set_status("图案至少要连 4 个点，例：14789", error=True)
            return
        serial = self.serial
        self.quick_busy = True
        if self.quick_btn:
            self.quick_btn.configure(state="disabled")
        kind = "图案" if pattern_mode else "密码"
        self._log(f"一键流程开始：{kind}解锁（{len(pin)} 位）→ 打开钉钉")

        def step(text: str) -> None:
            self.root.after(0, lambda: self._log(text))

        def worker() -> None:
            try:
                # WAKEUP 幂等（亮着也不会灭），不用先探测屏幕状态：三星 AOD 下
                # mWakefulness 会在 Awake/Dozing 之间漂，判断反而容易漏掉唤醒。
                step("唤醒屏幕…")
                self.controller.keyevent(serial, "WAKEUP")
                time.sleep(0.7)

                # unlock_with_pin 内部已经查过一次锁屏状态，这里不再重复查：
                # 无线下每个 adb 调用约 0.9 秒，白花一次就是近 1 秒。
                step("解锁中…")
                if pattern_mode:
                    unlocked, detail = self.controller.unlock_with_pattern(serial, pin)
                else:
                    unlocked, detail = self.controller.unlock_with_pin(serial, pin)
                step(detail)
                if not unlocked:
                    self.root.after(0, lambda: self._finish_quick(False, detail))
                    return

                # 关键顺序：先把视频流叫醒，再去拉应用。
                # screenrecord 只在画面有变化时出帧，如果等启动动画播完才开流，
                # 编码器要一直等到下一次屏幕刷新（实测黑屏 10.5 秒 → 6.3 秒）。
                self.root.after(0, self._resume_frames)
                time.sleep(0.35)
                pkg, act = self._target_app()
                step("正在打开应用…")
                focused = self.controller.launch_app(serial, pkg, act)
                if focused.startswith(pkg + "/"):
                    page = focused.split("/", 1)[1]
                    self.root.after(0, lambda: self._finish_quick(True, f"钉钉已在前台：{page}"))
                else:
                    self.root.after(
                        0,
                        lambda: self._finish_quick(False, f"钉钉未起来（当前前台：{focused or '未知'}）"),
                    )
            except ADBError as exc:
                message = str(exc)
                self.root.after(0, lambda: self._finish_quick(False, message))
            except Exception as exc:  # 一键流程不能把界面带崩
                message = f"一键流程异常：{exc}"
                self.root.after(0, lambda: self._finish_quick(False, message))

        threading.Thread(target=worker, daemon=True).start()

    def _resume_frames(self) -> None:
        """解锁成功立刻放行采集线程（不能等流程全部走完再恢复画面）。

        一键流程会在拉应用之前调这里：那时钉钉的启动动画正在播，画面一直在变，
        视频流能马上出帧；拖到动画结束再恢复就是黑屏干等。
        """
        self.locked = False
        self.pin_buffer = ""
        self.keypad_map = {}
        self.pad_hint = ""
        self._render_frame()
        if self.capture_thread:
            self.capture_thread.resume_now()

    def _finish_quick(self, ok: bool, detail: str) -> None:
        self.quick_busy = False
        if self.quick_btn:
            self.quick_btn.configure(state="normal")
        self._set_status(detail, error=not ok)
        self._log(detail)
        if not ok:
            return
        # 锁屏已解除：清掉盲打面板的所有状态。视频流早在拉应用之前就已经叫醒
        # （见 _resume_frames），这里只补一次状态收尾，不再 interrupt —— 那会把
        # 刚起来的会话又打断，重新走一次黑屏。
        self._resume_frames()

    def wake_lock_screen(self) -> None:
        """Wake the phone and swipe up so the PIN pad comes out and can be read.

        Deliberately never sends SLEEP: on this Samsung, letting the panel go
        dark drops the USB link and adb loses the device entirely (the phone then
        needs a physical power press). So this button only works from an already
        locked screen: AOD, the lock wallpaper, or the bouncer itself.
        """
        if not self.serial:
            self._log("请先连接设备")
            return
        serial = self.serial
        self.unlock_btn.configure(state="disabled")
        self._log("正在唤出解锁页面：亮屏 → 上滑 → 读取键盘…")

        def worker() -> None:
            try:
                if not self.controller.is_locked(serial):
                    self.root.after(0, lambda: self._finish_wake(None, False, "not-locked"))
                    return
                self.controller.keyevent(serial, "WAKEUP")
                time.sleep(0.9)
                pad = self.controller.keyguard_keypad(serial)
                still_locked = self.controller.is_locked(serial)
            except ADBError as exc:
                self.root.after(0, lambda: self._finish_wake(None, False, str(exc)))
                return
            self.root.after(0, lambda: self._finish_wake(pad, still_locked, ""))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_wake(self, pad, locked: bool, error: str) -> None:
        self.unlock_btn.configure(state="normal")
        if error == "not-locked":
            self._set_status("手机当前未锁屏：先按一下手机电源键，再点此按钮", error=True)
            self._log("手机未锁屏，无法直接跳到密码页（程序不会替你熄屏，熄屏会让 USB 断开）")
            return
        if error:
            self._set_status(error, error=True)
            self._log(error)
            return
        if pad:
            self.keypad_map = pad
            self.locked = True
            self.pin_buffer = ""
            self.pad_hint = ""
            self._set_status(self.PAD_HINT, error=True)
            self._draw_lock_overlay()
            self._log(f"已唤出解锁键盘（{len(pad)} 个按键）：点数字，或直接用电脑键盘输入")
            return
        self.keypad_map = {}
        self.locked = bool(locked)
        if self.locked:
            self.lock_title = "手机已锁屏"
            self.pad_hint = (
                "没有读出数字键盘\n"
                "图案锁请勾选「图案锁」再点一键解锁\n"
                "（密码框里填点序，如 14789）"
            )
            self._set_status("锁屏不是数字密码：图案锁请勾「图案锁」后一键解锁", error=True)
            self._log("未能读取数字键盘：这台手机可能用的是图案锁")
            self._log("图案锁：勾选「图案锁」，在密码框填点序（左上=1，右下=9），再点「一键解锁 + 打开钉钉」")
            self._draw_lock_overlay()
        else:
            self._set_status(self.ok_status, error=False)
            self._log("手机未设密码或已解锁，没有可用的锁屏键盘")
            self._render_frame()

    def _pad_press(self, key: str) -> None:
        """Tap one keyguard key by its real device coordinate."""
        if self.pad_busy or not self.serial or key not in self.keypad_map:
            return
        if key == "del":
            if not self.pin_buffer:
                return
            self.pin_buffer = self.pin_buffer[:-1]
        elif key != "ok":
            self.pin_buffer += key
        self._draw_lock_overlay()

        target = self.keypad_map[key]
        serial = self.serial
        self.pad_busy = True

        def worker() -> None:
            try:
                self.controller.tap(serial, target[0], target[1])
                if key == "ok":
                    self.root.after(0, self._after_pin_submit)
            except ADBError as exc:
                self.root.after(0, lambda e=exc: self._fail_input(e))
            finally:
                self.pad_busy = False
            if key.isdigit() and len(self.pin_buffer) >= 4:
                # Android usually auto-submits on the final digit, so watch for
                # a rejection without the user having to press OK.
                self._schedule_pin_check()

        threading.Thread(target=worker, daemon=True).start()

    def _schedule_pin_check(self) -> None:
        self.pin_check_seq += 1
        seq = self.pin_check_seq
        entered_len = len(self.pin_buffer)
        serial = self.serial

        def worker() -> None:
            time.sleep(2.4)
            if seq != self.pin_check_seq or not self.locked:
                return
            try:
                still_locked = self.controller.is_locked(serial)
                message = "" if not still_locked else self.controller.keyguard_message(serial)
            except ADBError:
                return
            self.root.after(0, lambda: self._apply_pin_check(seq, still_locked, message, entered_len))

        threading.Thread(target=worker, daemon=True).start()

    def _apply_pin_check(self, seq: int, still_locked: bool, message: str, entered_len: int) -> None:
        if seq != self.pin_check_seq:
            return
        if not still_locked:
            self._mark_unlocked(entered_len)
            return
        if message and ("错误" in message or "wrong" in message.lower()):
            self.pin_buffer = ""
            self._draw_lock_overlay()
            self._set_status(f"密码错误，已清空重输：{message}", error=True)
            self._log(f"密码错误：{message}")

    def _mark_unlocked(self, entered_len: int = 0) -> None:
        """Drop the pad overlay and resume the live frame."""
        self.locked = False
        self.pin_buffer = ""
        self.keypad_map = {}
        self.pad_hint = ""
        self._log(f"已解锁（输入 {entered_len} 位密码）" if entered_len else "已解锁")
        self._set_status(self.ok_status, error=False)
        self._render_frame()

    def _after_pin_submit(self) -> None:
        """Check whether the PIN was accepted and report the keyguard message."""
        serial = self.serial
        entered = self.pin_buffer

        def worker() -> None:
            time.sleep(1.6)
            try:
                still_locked = self.controller.is_locked(serial)
                message = "" if not still_locked else self.controller.keyguard_message(serial)
            except ADBError:
                return
            self.root.after(0, lambda: self._on_pin_result(still_locked, message, entered))

        threading.Thread(target=worker, daemon=True).start()

    def _on_pin_result(self, still_locked: bool, message: str, entered: str) -> None:
        if not still_locked:
            self._mark_unlocked(len(entered))
            return
        # The keyguard usually auto-submits on the last digit, so a lingering
        # lock plus a fresh warning message means the PIN was rejected.
        self.pin_buffer = ""
        self._draw_lock_overlay()
        if message and ("错误" in message or "wrong" in message.lower()):
            self._set_status(f"密码错误，已清空重输：{message}", error=True)
            self._log(f"密码错误：{message}")
        else:
            self._log(f"仍处于锁屏（提示：{message or '无'}），请确认密码位数后按「确定」")

    def _on_key(self, event: tk.Event) -> str | None:
        """Type the PIN straight from the computer keyboard."""
        if not self.locked or not self.keypad_map or not self.serial:
            return None
        if self.root.focus_get() is self.text_entry:
            return None
        keysym = event.keysym
        digits = {str(i) for i in range(10)}
        if keysym in digits:
            self._pad_press(keysym)
            return "break"
        if keysym in ("KP_1", "KP_2", "KP_3", "KP_4", "KP_5", "KP_6", "KP_7", "KP_8", "KP_9", "KP_0"):
            self._pad_press(keysym[-1])
            return "break"
        if keysym == "BackSpace":
            self._pad_press("del")
            return "break"
        if keysym in ("Return", "KP_Enter"):
            self._pad_press("ok")
            return "break"
        return None

    def _draw_link_overlay(self) -> None:
        self._draw_notice(
            "设备已断开",
            "正在自动重连…\n"
            "请检查数据线是否插好\n"
            "手机上如弹出「允许 USB 调试」请点允许",
            color="#d9534f",
        )
        if self.mini_active:
            self._mini_notice("设备已断开\n正在自动重连…")

    def _log(self, text: str) -> None:
        now = time.monotonic()
        if text == self.last_log_text and now - self.last_log_time < 3.0:
            return
        self.last_log_text = text
        self.last_log_time = now
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"[{timestamp}] {text}\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # ------------------------------------------------------------------ 无线地址记忆
    def _wifi_history(self) -> list[dict]:
        """存过的无线地址（最新在前）。只留 ip:port / 无线调试这类能重连的序列号。"""
        raw = self.settings.get("wifi_history")
        items: list[dict] = []
        seen: set[str] = set()
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            serial = str(item.get("serial") or "").strip()
            if not serial or serial in seen:
                continue
            if not ADBController.is_network_serial(serial):
                continue
            seen.add(serial)
            items.append(
                {
                    "serial": serial,
                    "model": str(item.get("model") or ""),
                    "last_seen": str(item.get("last_seen") or ""),
                }
            )
        items = items[:MAX_WIFI_HISTORY]
        self.settings["wifi_history"] = items
        return items

    def remember_wireless(self, serial: str, model: str = "") -> bool:
        """把这次连上的无线地址记到最前面；有变化返回 True（由调用方决定何时落盘）。"""
        if not serial or not ADBController.is_network_serial(serial):
            return False
        items = [item for item in self._wifi_history() if item["serial"] != serial]
        items.insert(
            0,
            {
                "serial": serial,
                "model": (model or "").strip(),
                "last_seen": f"{datetime.now():%Y-%m-%d %H:%M}",
            },
        )
        items = items[:MAX_WIFI_HISTORY]
        if items == self.settings.get("wifi_history"):
            return False
        self.settings["wifi_history"] = items
        return True

    def forget_wireless(self, serial: str) -> None:
        items = [item for item in self._wifi_history() if item["serial"] != serial]
        self.settings["wifi_history"] = items
        self._save_settings()

    @staticmethod
    def _serial_from_display(text: str) -> str:
        """从「型号 (序列号) · 未连接」里取出序列号。

        不能用 split("(")[-1]：已存设备带后缀，会把后缀一起切进来。
        """
        match = re.search(r"\(([^()]+)\)", text or "")
        return match.group(1).strip() if match else (text or "").strip()

    @staticmethod
    def _saved_display(item: dict) -> str:
        name = item.get("model") or "已存设备"
        return f"{name} ({item['serial']}) · 未连接"

    def refresh_devices(self, quiet: bool = False) -> None:
        try:
            devices = self.controller.list_devices()
            online = [d for d in devices if d.state == "device"]
            online_serials = {d.serial for d in online}
            values = [d.display_name for d in online]
            # 手机不在线时，列表里也别空着：存过的地址要能选，选中就按它重连
            saved = [item for item in self._wifi_history() if item["serial"] not in online_serials]
            values += [self._saved_display(item) for item in saved]
            self.device_combo["values"] = values
            if online:
                if self.device_var.get() not in values:
                    self.device_var.set(values[0])
                self._set_status(f"发现 {len(online)} 台可用设备")
            elif saved:
                if self.device_var.get() not in values:
                    self.device_var.set(self._saved_display(saved[0]))
                self._set_status(
                    f"手机未连接（存了 {len(saved)} 个地址，选中后点「连接」重连）"
                )
                # 启动时先替用户试一次：程序放了一整晚，谁也不想每次都手动点「连接」
                if not self._auto_reconnect_tried and not self.serial:
                    self._auto_reconnect_tried = True
                    self._log(f"手机没在线，按存过的地址自动重连一次：{saved[0]['serial']}")
                    self._reconnect_saved(saved[0]["serial"], quiet=True)
            else:
                self.device_var.set("")
                self._set_status("未发现已授权的安卓设备", error=True)
            if values or not quiet:
                self._log(
                    f"设备列表：{len(online)} 台可用"
                    + (f"，{len(saved)} 个已存地址" if saved else "")
                )
            if online and not self.serial:
                self.connect_device()
        except ADBError as exc:
            self._set_status(str(exc), error=True)
            self._log(str(exc))

    def _auto_refresh(self) -> None:
        """Keep looking for the phone so a dark screen self-heals."""
        if not self.stop_event.is_set():
            if self.serial is None:
                self.refresh_devices(quiet=True)
            self.root.after(5000, self._auto_refresh)

    def connect_device(self) -> None:
        selected = self.device_var.get()
        if not selected:
            self._set_status("请先选择设备", error=True)
            return
        serial = self._serial_from_display(selected)
        if not serial:
            self._set_status("请先选择设备", error=True)
            return
        try:
            online = {d.serial for d in self.controller.list_devices() if d.state == "device"}
        except ADBError:
            online = set()
        if serial not in online and self.controller.is_network_serial(serial):
            # 存过的地址，手机这会儿没挂在线：先 adb connect 一次再接管
            self._reconnect_saved(serial)
            return
        self.activate_serial(serial)

    def _reconnect_saved(self, serial: str, quiet: bool = False) -> None:
        if self.quick_busy:
            return
        host, _, port = serial.rpartition(":")
        self._set_status(f"正在重连 {serial}…")

        def work() -> None:
            try:
                self.controller.connect_tcp(host, int(port))
            except (ADBError, ValueError) as exc:
                message = f"重连 {serial} 失败：{exc}"
                self.root.after(0, lambda m=message: self._saved_failed(serial, m, quiet))
                return
            self.root.after(0, lambda: self.activate_serial(serial))

        threading.Thread(target=work, daemon=True).start()

    def _saved_failed(self, serial: str, message: str, quiet: bool = False) -> None:
        if quiet:
            # 程序刚起来时的自动尝试：手机可能只是关着，别拿红字吓人
            self._log(f"自动重连没成功（{serial}），可以在下拉框里选中它再点「连接」")
            self._set_status("手机未连接，可从下拉框选已存地址重连")
            return
        self._set_status(message, error=True)
        self._log(message)
        if self.controller.is_network_serial(serial):
            self._log("手机 IP 可能变了：在手机上重看「无线调试」页，或用数据线连一次重新开启无线")

    def activate_serial(self, serial: str) -> bool:
        """把某个序列号设为当前设备，USB / 无线走同一条路径。"""
        try:
            self.device_info = self.controller.connect(serial)
            self.phone_size = self.controller.screen_size(serial)
            previous = self.serial
            self.serial = serial
            # 定时任务无人值守：记住这台设备的序列号，掉线后能自己找回来；
            # 无线的再单独记一份地址，列表里随时能选回来重连。
            changed = self.settings.get("last_device") != serial
            self.settings["last_device"] = serial
            changed = self.remember_wireless(serial, self.device_info.model) or changed
            if changed:
                self._save_settings()
            self.connect_btn.configure(state="disabled")
            self.disconnect_btn.configure(state="normal")
            self.locked = False
            self.link_down = False
            self._update_info()
            wireless = self.controller.is_network_serial(serial)
            label = "无线" if wireless else "USB"
            self._set_status(f"已连接（{label}）：{self.device_info.model or serial}")
            self._log(f"连接成功（{label}）：{serial}")
            self.ok_status = f"已连接（{label}）：{self.device_info.model or serial}"
            if wireless:
                self._log("无线模式下手机不会因插线保持常亮，超时会自动锁屏，可用一键解锁")
            elif self.controller.keep_awake_while_plugged(serial):
                self._log("已开启「插 USB 时保持唤醒」，手机不会自动锁屏")
            if previous != serial and self.capture_thread:
                # 换了通道（USB ↔ 无线）就让采集线程用新序列号重开
                self.capture_thread.interrupt()
            self._clear_inject_denied()
            self._probe_input_injection(serial)
            return True
        except ADBError as exc:
            self.serial = None
            self._set_status(str(exc), error=True)
            self._log(str(exc))
            message = str(exc)
            if "unauthorized" in message or "未找到设备" in message or "未就绪" in message:
                self.link_down = True
                self._draw_link_overlay()
            return False

    def _probe_input_injection(self, serial: str) -> None:
        """连上就试探一次能否模拟点击，不行立刻说清楚原因。

        小米/红米没开「USB 调试（安全设置）」时，点击会抛 SecurityException
        堆栈，用户看到的只是一屏 Java 报错。这里提前探测，直接给出要改哪个
        设置，省得他一个个功能试过去。
        """
        def worker() -> None:
            try:
                hint = self.controller.probe_input(serial)
            except ADBError:
                return
            if not hint or self.stop_event.is_set():
                return
            self.root.after(0, lambda h=hint: self._report_inject_denied(h))

        threading.Thread(target=worker, daemon=True).start()

    def _report_inject_denied(self, hint: str) -> None:
        self.inject_denied = True
        # 单行短句：详细步骤在日志里，这里只做「一眼看到」的提醒。
        # 占两行会把右侧面板底部的 FPS 挤出窗口（实测被裁）。
        stale = "重启手机" in hint  # 开关已开、只差重启的情况
        short = (
            "⚠ 开关已开，需重启手机才生效"
            if stale
            else "⚠ 需开「USB 调试（安全设置）」"
        )
        self.inject_hint_var.set(short)
        if self.inject_hint is not None and not self.inject_hint.winfo_ismapped():
            self.inject_hint.pack(fill="x", pady=(6, 0))
        self._set_status(
            "这台手机禁止 adb 模拟点击：开关已打开，重启手机后即可生效"
            if stale
            else "这台手机禁止 adb 模拟点击：请打开「USB 调试（安全设置）」",
            error=True,
        )
        self._log("检测到模拟点击被拒绝（小米/红米的安全限制）：")
        for line in hint.splitlines():
            self._log("  " + line)

    def _clear_inject_denied(self) -> None:
        if not self.inject_denied:
            return
        self.inject_denied = False
        self.inject_hint_var.set("")
        if self.inject_hint is not None and self.inject_hint.winfo_ismapped():
            self.inject_hint.pack_forget()

    def _update_info(self) -> None:
        if not self.serial:
            self.info_var.set("未连接")
            return
        label = self.controller.serial_label(self.serial)
        serial = self.serial
        if "_adb-tls-connect" in serial.lower():
            serial = "无线调试配对（mDNS）"
        self.info_var.set(
            f"型号：{self.device_info.model or '未知'}\n"
            f"序列号：{serial}\n"
            f"连接：{label}\n"
            f"分辨率：{self.phone_size[0]} x {self.phone_size[1]}"
        )

    def _toggle_lowres(self) -> None:
        if not self.serial:
            self.lowres_var.set(False)
            self._set_status("请先连接设备", error=True)
            return
        target = (720, 1520) if self.lowres_var.get() else None
        try:
            self.controller.set_capture_resolution(self.serial, target)
            time.sleep(0.5)
            self.phone_size = self.controller.screen_size(self.serial)
            self._update_info()
            if target:
                self._log("已切到 720x1520 低画质，画面更流畅；取消勾选或退出程序会自动恢复")
            else:
                self._log("已恢复原始分辨率")
        except ADBError as exc:
            self.lowres_var.set(False)
            self._set_status(str(exc), error=True)
            self._log(str(exc))

    def disconnect_device(self) -> None:
        if self.serial and self.lowres_var.get():
            try:
                self.controller.set_capture_resolution(self.serial, None)
                self.lowres_var.set(False)
            except ADBError:
                pass
        if self.serial and self.controller.is_network_serial(self.serial):
            try:
                self.controller.stop_wireless(self.serial)
                self._log("已断开无线通道（adbd 仍在 TCP 模式，插数据线即回 USB）")
            except ADBError:
                pass
        self.serial = None
        if self.capture_thread:
            self.capture_thread.interrupt()
        self.phone_image = None
        self.frame_size = (0, 0)
        self.connect_btn.configure(state="normal")
        self.disconnect_btn.configure(state="disabled")
        self.info_var.set("未连接")
        self._set_status("已断开")
        self._log("已断开设备")
        self._reset_canvas()
        self._render_frame()

    def open_wireless_dialog(self) -> None:
        WirelessDialog(self)

    def _send_key(self, key: str) -> None:
        if not self.serial:
            self._set_status("请先连接设备", error=True)
            return
        try:
            self.controller.keyevent(self.serial, key)
            self._log(f"发送按键：{key}")
            if key == "SLEEP":
                self._log("已发送息屏：画面区会切到「手机已息屏」，不会弹密码键盘，要解锁请点「一键解锁 + 打开钉钉」")
                self._log("注意：熄屏后 USB 可能断开，ADB 会看不到设备，需按手机电源键恢复")
        except ADBError as exc:
            self._fail_input(exc)

    def _send_text(self) -> None:
        if not self.serial:
            self._set_status("请先连接设备", error=True)
            return
        text = self.text_var.get()
        try:
            self.controller.input_text(self.serial, text)
            self._log(f"发送文本：{text}")
            self.text_var.set("")
        except ADBError as exc:
            self._fail_input(exc)

    def save_screenshot(self) -> None:
        if not self.serial:
            self._set_status("请先连接设备", error=True)
            return
        default = Path.cwd() / "screenshots" / f"phone_{self.controller.timestamp()}.png"
        selected = filedialog.asksaveasfilename(
            title="保存手机截图",
            defaultextension=".png",
            initialfile=default.name,
            initialdir=str(default.parent),
            filetypes=[("PNG 图片", "*.png")],
        )
        if not selected:
            return
        try:
            path = self.controller.save_screenshot(self.serial, selected)
            self._set_status(f"截图已保存：{path}")
            self._log(f"截图已保存：{path}")
        except ADBError as exc:
            self._set_status(str(exc), error=True)
            self._log(str(exc))

    def install_apk(self) -> None:
        if not self.serial:
            self._set_status("请先连接设备", error=True)
            return
        selected = filedialog.askopenfilename(title="选择 APK", filetypes=[("Android 安装包", "*.apk")])
        if not selected:
            return
        self._set_status("正在安装 APK...")
        self._log(f"开始安装：{selected}")
        try:
            self.controller.install_apk(self.serial, selected)
            self._set_status("APK 安装完成")
            self._log("APK 安装完成")
        except ADBError as exc:
            self._set_status(str(exc), error=True)
            self._log(str(exc))

    def _poll_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()
                if event == "stream_error":
                    self._log(payload)
                elif event == "stream_fallback":
                    self.stream_var.set(False)
                    self.lowres_check.configure(state="normal")
                    self._set_status(payload, error=True)
                    self._log(payload)
                elif event == "timing":
                    average, worst, channel = payload
                    # Quiet unless a frame fell back to a slow channel.
                    if channel != "file" or average > 3.0:
                        self._log(
                            f"抓帧均值 {average*1000:.0f}ms / 最慢 {worst*1000:.0f}ms / 通道 {channel}"
                        )
                elif event == "link":
                    down = bool(payload)
                    if down != self.link_down:
                        self.link_down = down
                        if down:
                            self._set_status(self.LINK_HINT, error=True)
                            self._log("设备已断开，正在自动重连…")
                            self._draw_link_overlay()
                        else:
                            self._log("设备已重新连接，画面恢复")
                            self.locked = False
                            self._set_status(self.ok_status, error=False)
                            try:
                                self.controller.keep_awake_while_plugged(self.serial)
                            except ADBError:
                                pass
                            self._render_frame()
                elif event == "locked":
                    if self.quick_busy:
                        # 一键流程自己会驱动解锁并统一收尾，别在这里抢着重绘
                        self.locked = bool(payload)
                        continue
                    is_locked = bool(payload)
                    if is_locked != self.locked:
                        self.locked = is_locked
                        if is_locked:
                            self._enter_locked_state()
                        else:
                            self.locked = False
                            self.pin_buffer = ""
                            self.keypad_map = {}
                            self.pad_hint = ""
                            self._log("已解锁，画面恢复")
                            self._set_status(self.ok_status, error=False)
                            self._render_frame()
                elif event == "hotkey":
                    if payload == "boss":
                        self.toggle_boss()
                    elif payload == "mini":
                        self.toggle_mini()
                    elif payload == "stop":
                        self._on_emergency_stop()
                    elif payload == "brain":
                        self.open_brain()
                elif event == "hotkeys_ready":
                    if isinstance(payload, dict):
                        self._hotkey_labels.update(
                            {k: v for k, v in payload.items() if isinstance(v, str) and v}
                        )
                    self.hotkey_var.set(self._hotkey_hint_text())
                    self._log(
                        f"全局热键就绪：{self._hotkey_labels.get('boss', '--')} 隐身 · "
                        f"{self._hotkey_labels.get('mini', '--')} 迷你 · "
                        f"{self._hotkey_labels.get('stop', '--')} 代驾接管 · "
                        f"{self._hotkey_labels.get('brain', '--')} 副脑"
                    )
                elif event == "hotkey_error":
                    what = {
                        "boss": "老板键", "mini": "迷你悬浮窗", "stop": "代驾接管键", "brain": "副脑呼出键",
                    }.get(payload, str(payload))
                    self._log(f"{what}的热键都被别的软件占用了；界面上的按钮仍可用")
                elif event == "sprite_notifs":
                    if self.notif_sprite is not None and isinstance(payload, list):
                        self.notif_sprite.handle_items(payload)
                elif event == "portal_result":
                    message, ok = payload
                    self._set_status(message, error=not ok)
                    self._log(message)
                    try:
                        if ok:
                            import winsound
                            winsound.MessageBeep()
                    except Exception:
                        pass
                elif event == "tray":
                    if payload == "show":
                        self.show_main_window()
                    elif payload == "menu":
                        self._show_tray_menu()
                    elif payload == "mini":
                        self._enter_mini_from_tray()
                    elif payload == "quit":
                        self._on_close()
                elif event == "tray_ready":
                    self._log("托盘图标已就绪：左键或右键菜单「显示主窗口」恢复，右键可退出")
                elif event == "tray_error":
                    self._log(str(payload))
                elif event == "error":
                    self._set_status(payload, error=True)
                    self._log(payload)
        except queue.Empty:
            pass
        except Exception as exc:
            self._log(f"事件处理异常：{exc}")
        try:
            self.root.after(40, self._poll_events)
        except tk.TclError:
            pass

    def _render_frame(self) -> None:
        if self.link_down:
            self._draw_link_overlay()
            return
        if self.locked:
            self._draw_lock_overlay()
            return
        if self.phone_image is None:
            self._reset_canvas()
            width = max(self.canvas.winfo_width(), 1)
            height = max(self.canvas.winfo_height(), 1)
            hint = "正在连接手机…" if self.serial else "请选择设备后点击【连接】"
            self.canvas.create_text(
                width // 2,
                height // 2,
                text=hint,
                fill="#888888",
                font=("Microsoft YaHei UI", 12),
            )
            return
        width = max(self.canvas.winfo_width(), 1)
        height = max(self.canvas.winfo_height(), 1)
        img_w, img_h = self.phone_image.size
        scale = min(width / img_w, height / img_h)
        display_w = max(1, int(img_w * scale))
        display_h = max(1, int(img_h * scale))
        offset_x = (width - display_w) // 2
        offset_y = (height - display_h) // 2
        self.display_scale = scale
        self.image_offset = (offset_x, offset_y)

        resized = self.phone_image.resize((display_w, display_h), Image.Resampling.BILINEAR)
        if self._last_layout != (width, height, img_w, img_h):
            self._last_layout = (width, height, img_w, img_h)
            self._log(
                f"画面 {img_w}x{img_h} → 显示 {display_w}x{display_h}"
                f"（画布 {width}x{height}，缩放 {scale:.2f}，偏移 {offset_x},{offset_y}）"
            )
        if self._backdrop is None or self._backdrop.size != (width, height):
            self._backdrop = Image.new("RGB", (width, height), "#111111")
            self._image_item = None
        self._backdrop.paste(resized, (offset_x, offset_y))
        self.photo_image = ImageTk.PhotoImage(self._backdrop)
        # Reconfiguring one item beats delete+create at 30 fps: no flicker and
        # far less work in the Tcl interpreter.
        if self._image_item is None:
            self.canvas.delete("all")
            self._image_item = self.canvas.create_image(0, 0, anchor="nw", image=self.photo_image)
        else:
            self.canvas.itemconfigure(self._image_item, image=self.photo_image)

    def _reset_canvas(self) -> None:
        self.canvas.delete("all")
        self._image_item = None
        self._backdrop = None

    def _canvas_to_phone(self, x: int, y: int) -> tuple[int, int]:
        if not self.phone_image:
            return 0, 0
        offset_x, offset_y = self.image_offset
        local_x = x - offset_x
        local_y = y - offset_y
        # The picture may be a downscaled video frame, but input must address
        # the panel's own coordinate space.
        ref_w, ref_h = self.frame_size if self.frame_size[0] else self.phone_image.size
        ratio_x = self.phone_size[0] / ref_w if self.phone_size[0] else 1.0
        ratio_y = self.phone_size[1] / ref_h if self.phone_size[1] else 1.0
        phone_x = int(local_x / max(self.display_scale, 0.0001) * ratio_x)
        phone_y = int(local_y / max(self.display_scale, 0.0001) * ratio_y)
        limit_x = self.phone_size[0] - 1 if self.phone_size[0] else phone_x
        limit_y = self.phone_size[1] - 1 if self.phone_size[1] else phone_y
        phone_x = max(0, min(limit_x, phone_x))
        phone_y = max(0, min(limit_y, phone_y))
        return phone_x, phone_y

    def _inside_image(self, x: int, y: int) -> bool:
        """Reject clicks on the letterbox around the phone picture."""
        if not self.phone_image:
            return False
        offset_x, offset_y = self.image_offset
        width = self.phone_image.width * self.display_scale
        height = self.phone_image.height * self.display_scale
        return offset_x <= x <= offset_x + width and offset_y <= y <= offset_y + height

    def _on_press(self, event: tk.Event) -> None:
        if not self.serial:
            return
        if self.locked and self.keypad_map:
            key = self._keypad_hit(event.x, event.y)
            if key:
                self._pad_press(key)
            return
        if not self._inside_image(event.x, event.y):
            return
        self.press_xy = (event.x, event.y)

    def _on_release(self, event: tk.Event) -> None:
        if not self.serial or not self.press_xy:
            return
        start = self.press_xy
        self.press_xy = None
        x1, y1 = self._canvas_to_phone(*start)
        x2, y2 = self._canvas_to_phone(event.x, event.y)
        distance = math.hypot(event.x - start[0], event.y - start[1])
        try:
            if distance < 6:
                self.controller.tap(self.serial, x1, y1)
                self._log(f"点击：{x1}, {y1}")
            else:
                duration = max(180, min(1200, int(distance * 3)))
                self.controller.swipe(self.serial, x1, y1, x2, y2, duration)
                self._log(f"滑动：{x1}, {y1} -> {x2}, {y2}")
        except ADBError as exc:
            self._fail_input(exc)

    def _fail_input(self, exc: ADBError) -> None:
        """输入类命令失败的统一处理。

        注入被拒时 stderr 是一段 Java 堆栈，塞进日志和状态栏只会让人更困惑，
        所以换成一条能照着做的指引，并在右侧固定一块红字提示。
        """
        message = str(exc)
        if self.controller.is_inject_denied(message):
            self._report_inject_denied(message)
            return
        self._set_status(message, error=True)
        self._log(message)

    def _on_long_press(self, event: tk.Event) -> None:
        if not self.serial:
            return
        if not self._inside_image(event.x, event.y):
            return
        x, y = self._canvas_to_phone(event.x, event.y)
        try:
            self.controller.swipe(self.serial, x, y, x, y, 800)
            self._log(f"长按：{x}, {y}")
        except ADBError as exc:
            self._fail_input(exc)

    def _on_close(self) -> None:
        try:
            if self.brain_window is not None and self.brain_window.winfo_exists():
                self.brain_window.shutdown()
        except Exception:
            pass
        try:
            if self.autopilot_dlg is not None and self.autopilot_dlg.winfo_exists():
                self.autopilot_dlg.emergency_stop("退出程序")
        except Exception:
            pass
        try:
            if self.notif_sprite is not None:
                self.notif_sprite.shutdown()
        except Exception:
            pass
        self.stop_event.set()
        if self.hotkey_thread is not None:
            self.hotkey_thread.stop()
        if self.mini_win is not None:
            try:
                self.mini_win.destroy()
            except tk.TclError:
                pass
            self.mini_win = None
        self._save_settings()
        if self.capture_thread:
            self.capture_thread.interrupt()
            self.capture_thread.join(timeout=2.0)
        # Never leave the phone stuck at an overridden resolution.
        if self.serial and self.lowres_var.get():
            try:
                self.controller.set_capture_resolution(self.serial, None)
            except ADBError:
                pass
        self.root.destroy()


def main() -> None:
    root = TkinterDnD.Tk() if TkinterDnD is not None else tk.Tk()
    PhoneMirrorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
