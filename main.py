from __future__ import annotations

import base64
import ctypes
import json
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
}

MAX_WIFI_HISTORY = 8

SCHEDULE_MODES: list[tuple[str, str]] = [
    ("workday", "工作日（周一至周五）"),
    ("everyday", "每天"),
    ("once", "只跑一次"),
]

MODE_SHORT = {"workday": "工作日", "everyday": "每天", "once": "一次"}

PICK_FMT = "%Y-%m-%d %H:%M"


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

    def resume_now(self) -> None:
        """一键流程解锁成功后调用：立刻跳出锁屏轮询、重开视频流。"""
        self._resume.set()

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
                if self.stop_event.is_set():
                    reason[0] = "stopped"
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
            width=18,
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

        self._build_ui()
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
            return day.weekday() < 5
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
        for offset in range(0, 8):
            day = now + timedelta(days=offset)
            if not self._entry_allows_day(entry, day):
                continue
            start, end = self._entry_window(entry, day)
            if entry.get("rand"):
                # 只要窗口还没过完，今天这一趟就还可能在等（电脑刚从睡眠醒来也算）
                if now <= end:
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

    def _schedule_summary(self, cfg: dict | None = None) -> str:
        cfg = cfg or self._schedule_cfg()
        entries = cfg.get("entries") or []
        if not entries:
            return "未设置时间"
        nearest = self._next_schedule_run(cfg)
        if nearest is None:
            return "已跑完"
        if len(entries) == 1:
            entry = entries[0]
            when = f"{int(entry['hour']):02d}:{int(entry['minute']):02d}"
            if entry.get("rand"):
                when += f"~{int(entry['end_hour']):02d}:{int(entry['end_minute']):02d}"
            return f"{MODE_SHORT.get(entry.get('mode'), '')} {when}{' 随机' if entry.get('rand') else ''}"
        return f"{len(entries)} 个时间·最近 {nearest:%H:%M}"

    def _refresh_schedule_btn(self) -> None:
        btn = getattr(self, "schedule_btn", None)
        if btn is None:
            return
        cfg = self._schedule_cfg()
        if not cfg.get("enabled"):
            btn.configure(text="定时自动执行…")
            return
        btn.configure(text=f"定时：{self._schedule_summary(cfg)}")

    def open_schedule_dialog(self) -> None:
        ScheduleDialog(self)

    def _schedule_tick(self) -> None:
        try:
            self._check_schedule()
        except Exception as exc:  # 定时器不能把界面带崩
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
                elif event == "error":
                    self._set_status(payload, error=True)
                    self._log(payload)
        except queue.Empty:
            pass
        self.root.after(40, self._poll_events)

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
        self.stop_event.set()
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
    root = tk.Tk()
    PhoneMirrorApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
