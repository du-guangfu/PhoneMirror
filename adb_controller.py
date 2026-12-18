from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from PIL import Image


class ADBError(RuntimeError):
    pass


# MIUI / HyperOS（小米、红米）默认禁止 adb 注入触摸与按键：`input tap` 会抛
# SecurityException: Injecting input events requires ... INJECT_EVENTS permission。
# 打开开发者选项里的「USB 调试（安全设置）」（要登录小米账号）才放行。
INJECT_DENIED_HINT = (
    "手机拒绝了「模拟点击/按键」：这是小米/红米的系统限制。\n"
    "请到 设置 → 更多设置 → 开发者选项，打开「USB 调试（安全设置）」"
    "（需要登录小米账号，部分机型还要插 SIM 卡）。\n"
    "开关打开后必须重启手机，开机后 USB / 无线调试再授权一次。"
)

# 开关明明开着却照样被拒：MIUI / HyperOS 只在开机时读一次这个开关，
# 本次开机内再关再开、重启 adb 服务、重新授权都没用，重启才是唯一可靠解法
# （小米 11 / HyperOS 2.0.6 实测：重启前一律 SecurityException，重启后立即放行）。
INJECT_STALE_HINT = (
    "「USB 调试（安全设置）」已经是开着的，但系统还没认这个开关。\n"
    "小米/HyperOS 只在开机时读一次该开关：重启手机，开机后重新连接即可，"
    "其它设置都不用动。"
)


@dataclass(frozen=True)
class DeviceInfo:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""

    @property
    def display_name(self) -> str:
        name = self.model or self.device or self.serial
        return f"{name} ({self.serial})"


class ADBController:
    """Small ADB wrapper used by the desktop controller."""

    KEYEVENTS = {        "HOME": 3,
        "BACK": 4,
        "APP_SWITCH": 187,
        "ENTER": 66,
        "TAB": 61,
        "DEL": 67,
        "POWER": 26,
        "WAKEUP": 224,
        "SLEEP": 223,
        "VOLUME_UP": 24,
        "VOLUME_DOWN": 25,
    }

    DEVICE_PNG_PATH = "/sdcard/_phone_mirror_frame.png"
    # 按 设备+分辨率 缓存的锁屏键盘坐标，避免每次都花 2.5 秒做 uiautomator dump
    KEYPAD_CACHE = Path(__file__).resolve().parent / "keypad_cache.json"

    def __init__(self, adb_path: Optional[str] = None, timeout: float = 12.0):
        self.timeout = timeout
        # Re-entrant: composite operations (pull) call _run while holding it.
        self._lock = threading.RLock()
        # adb 序列号 → 硬件序列号，避免每次读键盘坐标都去 getprop
        self._identity: dict[str, str] = {}
        self.last_channel = "file"
        self.adb_path = adb_path or self._find_adb()
        self._check_adb()

    @staticmethod
    def _find_adb() -> str:
        local = Path(__file__).resolve().parent / "tools" / "platform-tools" / "adb.exe"
        if local.exists():
            return str(local)
        found = shutil.which("adb")
        if found:
            return found
        raise ADBError(
            "找不到 adb。请把 Android platform-tools 放到 "
            "PhoneMirror/tools/platform-tools，或把 adb 加入 PATH。"
        )

    def _check_adb(self) -> None:
        try:
            result = subprocess.run(
                [self.adb_path, "version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            raise ADBError(f"无法运行 ADB：{exc}") from exc
        if result.returncode != 0:
            raise ADBError(result.stderr.strip() or "ADB 启动失败")
        self.version = result.stdout.strip()

    def _run(
        self,
        args: list[str],
        *,
        timeout: Optional[float] = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess:
        # ADB server serialises per client; sharing one process while a capture
        # grab is in flight corrupts the stream, so every call takes the lock.
        with self._lock:
            try:
                return subprocess.run(
                    [self.adb_path, *args],
                    capture_output=True,
                    text=not binary,
                    encoding=None if binary else "utf-8",
                    errors=None if binary else "replace",
                    timeout=timeout or self.timeout,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                raise ADBError("ADB 命令超时，请检查手机连接状态") from exc
            except OSError as exc:
                raise ADBError(f"ADB 命令执行失败：{exc}") from exc

    def list_devices(self) -> list[DeviceInfo]:
        result = self._run(["devices", "-l"])
        if result.returncode != 0:
            raise ADBError(result.stderr.strip() or "读取设备列表失败")
        devices: list[DeviceInfo] = []
        for line in result.stdout.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            serial = parts[0]
            state = parts[1] if len(parts) > 1 else "unknown"
            fields = {}
            for part in parts[2:]:
                if ":" in part:
                    key, value = part.split(":", 1)
                    fields[key] = value
            devices.append(
                DeviceInfo(
                    serial=serial,
                    state=state,
                    model=fields.get("model", ""),
                    product=fields.get("product", ""),
                    device=fields.get("device", ""),
                )
            )
        return devices

    def connect(self, serial: str) -> DeviceInfo:
        devices = self.list_devices()
        for device in devices:
            if device.serial == serial:
                if device.state != "device":
                    if self.is_network_serial(serial):
                        # 无线设备掉线后不会自己回来，重连一次再看。
                        host, _, port = serial.rpartition(":")
                        try:
                            self.connect_tcp(host, int(port))
                        except ADBError as exc:
                            raise ADBError(str(exc)) from exc
                        for item in self.list_devices():
                            if item.serial == serial and item.state == "device":
                                return item
                        raise ADBError(
                            f"无线设备 {serial} 状态为 {device.state}，请确认手机和电脑在同一 Wi-Fi"
                        )
                    raise ADBError(f"设备状态为 {device.state}，请在手机上允许 USB 调试")
                return device
        raise ADBError(f"未找到设备 {serial}，请重新插拔或刷新设备列表")

    def shell(self, serial: str, command: str, timeout: Optional[float] = None) -> str:
        result = self._run(["-s", serial, "shell", command], timeout=timeout)
        if result.returncode != 0:
            detail = (result.stderr + result.stdout).strip()
            # 注入被拒时 stderr 是一段 Java 堆栈，直接抛给界面没法看懂
            if self.is_inject_denied(detail):
                raise ADBError(self.inject_denied_hint(serial))
            raise ADBError(detail or f"命令失败：{command}")
        return result.stdout.strip()

    @staticmethod
    def is_inject_denied(text: str) -> bool:
        """判断这段输出是不是「输入注入被系统拒绝」。

        小米/红米在没开「USB 调试（安全设置）」时，`input tap` 会打印
        SecurityException: Injecting input events requires the caller ...
        INJECT_EVENTS permission，退出码还可能为 0，所以只能看文本。
        """
        lowered = (text or "").lower()
        markers = (
            "inject_events",
            "injecting input events",
            "injectinputevent",
            "injecting to another",
        )
        return any(marker in lowered for marker in markers)

    def probe_input(self, serial: str) -> Optional[str]:
        """试探这台手机是否允许 adb 模拟按键，返回提示文案（可用则 None）。

        用 KEYCODE_UNKNOWN(0) 试探：它不改变任何界面状态，但照样要走一次
        InputManager.injectInputEvent，所以能准确暴露权限被拒。
        """
        try:
            result = self._run(
                ["-s", serial, "shell", "input keyevent 0"], timeout=12
            )
        except ADBError:
            return None
        output = (result.stderr or "") + (result.stdout or "")
        if self.is_inject_denied(output):
            return self.inject_denied_hint(serial)
        return None

    def inject_denied_hint(self, serial: str) -> str:
        """被拒时区分「开关没开」和「开关开了但本次开机没生效」。

        persist.security.adbinput 是 MIUI/HyperOS 存这个开关的属性：
        1 = 用户确实打开了（那就只剩重启这一条路），0/读不到 = 没开或非小米系。
        """
        try:
            flag = self._run(
                ["-s", serial, "shell", "getprop persist.security.adbinput"],
                timeout=8,
            ).stdout.strip()
        except ADBError:
            return INJECT_DENIED_HINT
        return INJECT_STALE_HINT if flag == "1" else INJECT_DENIED_HINT

    def screen_size(self, serial: str) -> tuple[int, int]:
        output = self.shell(serial, "wm size")
        # An override (set by set_capture_resolution) wins over the panel size.
        match = re.search(r"Override size:\s*(\d+)x(\d+)", output)
        if not match:
            match = re.search(r"Physical size:\s*(\d+)x(\d+)", output)
        if not match:
            match = re.search(r"(\d+)x(\d+)", output)
        if not match:
            raise ADBError(f"无法读取屏幕分辨率：{output}")
        return int(match.group(1)), int(match.group(2))

    def is_locked(self, serial: str) -> bool:
        """True when the keyguard is covering the screen.

        Android refuses `input text` while the keyguard is up, so the UI hints
        the user to unlock on the phone itself instead of pretending to type.
        Filtering on the device keeps the transfer to a single line.
        """
        output = self.shell(
            serial,
            "dumpsys window policy | grep -m1 'showing='",
            timeout=10,
        )
        return "showing=true" in output.replace(" ", "")

    KEYGUARD_KEYS = {
        "key1": "1", "key2": "2", "key3": "3", "key4": "4", "key5": "5",
        "key6": "6", "key7": "7", "key8": "8", "key9": "9", "key0": "0",
        "delete_button": "del", "key_enter_text": "ok",
    }

    def _dump_ui(self, serial: str) -> str:
        return self.shell(
            serial,
            "uiautomator dump /data/local/tmp/pm_ui.xml >/dev/null 2>&1; "
            "cat /data/local/tmp/pm_ui.xml",
            timeout=25,
        )

    @classmethod
    def _parse_keypad(cls, dump: str) -> dict[str, tuple[int, int]]:
        """Turn a uiautomator dump into {key: (x, y)} for the keyguard pad."""
        if "key1" not in dump and "keyguard_pin_view" not in dump:
            return {}
        keypad: dict[str, tuple[int, int]] = {}
        for node_id, label in cls.KEYGUARD_KEYS.items():
            match = re.search(
                r'id/' + node_id + r'"[^>]*?bounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"',
                dump,
            )
            if not match:
                continue
            left, top, right, bottom = (int(v) for v in match.groups())
            keypad[label] = ((left + right) // 2, (top + bottom) // 2)
        return keypad

    @staticmethod
    def _root_bounds(dump: str) -> Optional[tuple[int, int]]:
        match = re.search(r'bounds="\[0,0\]\[(\d+),(\d+)\]"', dump)
        return (int(match.group(1)), int(match.group(2))) if match else None

    def keyguard_keypad(self, serial: str, wake: bool = True) -> dict[str, tuple[int, int]]:
        """Return {key: (x, y)} for the keyguard PIN pad, empty if unavailable.

        screencap is blocked by FLAG_SECURE while the bouncer is up, but the
        accessibility tree is not: `uiautomator dump` still exposes the layout,
        so we can learn where each digit lives and tap it blindly. Read from
        /data/local/tmp (no storage permission needed) and cat it back.

        A cold lock screen (or AOD) shows only the clock, so swipe up first to
        bring the PIN pad out, then dump again.
        """
        dump = self._dump_ui(serial)
        if wake and "key1" not in dump:
            # A dozing screen (AOD) ignores swipes, so wake it first.
            try:
                self.keyevent(serial, "WAKEUP")
                time.sleep(0.9)
            except ADBError:
                pass
            dump = self._dump_ui(serial)
        for _ in range(2 if wake else 0):
            if "key1" in dump:
                break
            width, height = self._root_bounds(dump) or (1440, 2845)
            self.swipe(serial, width // 2, int(height * 0.82), width // 2, int(height * 0.30), 280)
            time.sleep(1.3)
            dump = self._dump_ui(serial)
        return self._parse_keypad(dump)

    def _wake_and_swipe(self, serial: str, size: tuple[int, int], times: int = 2) -> None:
        """亮屏并上滑到密码页。

        WAKEUP 是幂等的（屏幕已经亮着也不会灭），所以不去探测当前亮没亮：
        AOD 下 `mWakefulness` 会在 Awake/Dozing 之间漂，`mScreenState` 又恒为
        ON，判断反而容易误判成"已经亮着"而漏掉唤醒。

        AOD 状态下第一下上滑只会揭开时钟，第二下才露出 PIN 键盘，所以要滑两次。
        """
        self.keyevent(serial, "WAKEUP")
        time.sleep(0.65)
        width, height = size
        for _ in range(times):
            self.swipe(serial, width // 2, int(height * 0.80), width // 2, int(height * 0.30), 200)
            time.sleep(0.55)

    def ensure_keyguard_keypad(self, serial: str) -> dict[str, tuple[int, int]]:
        """Bring the PIN pad on screen with as few dumps as possible.

        keyguard_keypad() re-dumps after every wake and swipe, which costs four
        uiautomator launches (~2 s each) from AOD. Here the pad is looked for
        once, then the blind wake+swipe sequence runs and is verified by a
        single dump.
        """
        keypad = self._parse_keypad(self._dump_ui(serial))
        if keypad:
            return keypad
        size = self.screen_size(serial)
        self._wake_and_swipe(serial, size, times=2)
        return self._parse_keypad(self._dump_ui(serial))

    # ------------------------------------------------------------------
    # 图案锁：没有可点的按键，要把「手指轨迹」画出来
    # ------------------------------------------------------------------

    PATTERN_STEPS = 2  # 两个点之间插几个中间点，1 段直线最少 1 个，2 个更顺

    @staticmethod
    def _parse_pattern_bounds(dump: str) -> Optional[tuple[int, int, int, int]]:
        """图案锁视图（LockPatternView）的屏幕边界。

        uiautomator 不会把 9 个点单独暴露成节点，整个图案区是一个自定义 View，
        所以要拿到它的 bounds 再按 3×3 等分自己算点坐标。
        Samsung / MIUI 的 id 都含 "attern"（lockPatternView、miui_keyguard_pattern…）。
        """
        if not dump:
            return None
        for node in re.findall(r"<node[^>]*>", dump):
            if "attern" not in node:
                continue
            bounds = re.search(r'bounds="\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]"', node)
            if not bounds:
                continue
            left, top, right, bottom = (int(v) for v in bounds.groups())
            # 状态栏上的小图标也会命中关键字，用尺寸过滤掉
            if right - left > 300 and bottom - top > 300:
                return left, top, right, bottom
        return None

    @staticmethod
    def _dots_from_bounds(bounds: tuple[int, int, int, int]) -> dict[str, tuple[int, int]]:
        """把图案区按 3×3 等分，给出 1–9 号点（行优先，左上角是 1）的中心。"""
        left, top, right, bottom = bounds
        cell_w = (right - left) / 3
        cell_h = (bottom - top) / 3
        dots: dict[str, tuple[int, int]] = {}
        for row in range(3):
            for col in range(3):
                dots[str(row * 3 + col + 1)] = (
                    int(left + cell_w * (col + 0.5)),
                    int(top + cell_h * (row + 0.5)),
                )
        return dots

    def keyguard_pattern(self, serial: str) -> dict[str, tuple[int, int]]:
        """读出锁屏图案区的 9 个点坐标，读不到返回空。"""
        bounds = self._parse_pattern_bounds(self._dump_ui(serial))
        if bounds:
            return self._dots_from_bounds(bounds)
        size = self.screen_size(serial)
        self._wake_and_swipe(serial, size, times=2)
        bounds = self._parse_pattern_bounds(self._dump_ui(serial))
        return self._dots_from_bounds(bounds) if bounds else {}

    def unlock_with_pattern(self, serial: str, sequence: str) -> tuple[bool, str]:
        """按给定点序（如 "14789"）在图案锁上画一条连续轨迹并解锁。

        整条轨迹压进**一个 shell**里执行：`input motionevent DOWN/MOVE/UP`
        虽然每次都起一个独立进程，但实测它们共享同一次注入会话，能连成一条
        连续轨迹（用下拉通知栏验证过）。分开调用则会因为无线每次 ~0.5 秒的
        往返，把一个 6 点图案拖成 5 秒以上。
        """
        if not self.is_locked(serial):
            return True, "手机未锁屏，跳过解锁"
        seq = [ch for ch in sequence if ch in "123456789"]
        if len(seq) < 4:
            return False, "图案至少要连 4 个点（把点序填成 1-9 的数字，如 14789）"

        size = self.screen_size(serial)
        cached = self._cached_keypad(serial, size, kind="pattern")
        if cached and all(key in cached for key in seq):
            self._wake_and_swipe(serial, size, times=2)
            dots, source = cached, "缓存坐标"
        else:
            dots = self.keyguard_pattern(serial)
            if not dots:
                return False, "读不到图案锁视图：这台手机的锁屏可能不是图案锁"
            self._store_keypad(serial, size, dots, kind="pattern")
            source = "无障碍树"

        commands = [f"input motionevent DOWN {dots[seq[0]][0]} {dots[seq[0]][1]}"]
        previous = dots[seq[0]]
        for key in seq[1:]:
            target = dots[key]
            for step_index in range(1, self.PATTERN_STEPS + 1):
                x = round(previous[0] + (target[0] - previous[0]) * step_index / self.PATTERN_STEPS)
                y = round(previous[1] + (target[1] - previous[1]) * step_index / self.PATTERN_STEPS)
                commands.append(f"input motionevent MOVE {x} {y}")
            previous = target
        commands.append(f"input motionevent UP {previous[0]} {previous[1]}")
        # 每个 input 进程约 80 ms，9 点图案共 18 个进程，留足超时但别阻塞太久
        self.shell(serial, " ; ".join(commands), timeout=40)
        if self._wait_unlocked(serial, 2.8):
            return True, f"已解锁（图案 {len(seq)} 点，{source}）"
        return False, "图案没被接受（点序不对，或这台手机不是纯图案锁）"

    def device_identity(self, serial: str) -> str:
        """给一台手机一个稳定的身份键，跟连接方式无关。

        USB 的 adb 序列号（ABCDEFG123456）和无线序列号（192.168.1.100:5555）
        指向同一台机器，所以键盘坐标缓存必须按硬件序列号（ro.serialno）
        存，否则每次 USB↔Wi-Fi 切换都要白跑一次 11 秒校准。
        """
        cached = self._identity.get(serial)
        if cached:
            return cached
        identity = serial
        try:
            value = self.shell(serial, "getprop ro.serialno", timeout=8).strip()
        except ADBError:
            value = ""
        if value and value.lower() not in ("unknown", "0123456789abcdef"):
            identity = value
        self._identity[serial] = identity
        return identity

    def _cached_keypad(self, serial: str, size: tuple[int, int],
                       kind: str = "keypad") -> dict[str, tuple[int, int]]:
        suffix = "" if kind == "keypad" else f"_{kind}"
        key = f"{self.device_identity(serial)}_{size[0]}x{size[1]}{suffix}"
        try:
            data = json.loads(self.KEYPAD_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        entry = data.get(key)
        if entry is None and kind == "keypad":
            # 兼容旧格式（按 adb 序列号命名的条目）
            entry = data.get(f"{serial}_{size[0]}x{size[1]}")
        if not isinstance(entry, dict):
            return {}
        cache: dict[str, tuple[int, int]] = {}
        for key_name, point in entry.items():
            if isinstance(point, list) and len(point) == 2:
                cache[key_name] = (int(point[0]), int(point[1]))
        return cache

    def _store_keypad(self, serial: str, size: tuple[int, int],
                      keypad: dict[str, tuple[int, int]],
                      kind: str = "keypad") -> None:
        """Persist coordinates calibrated against this device so the next run
        can skip the 2.5 s uiautomator dumps entirely."""
        suffix = "" if kind == "keypad" else f"_{kind}"
        key = f"{self.device_identity(serial)}_{size[0]}x{size[1]}{suffix}"
        try:
            data = json.loads(self.KEYPAD_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data[key] = {k: list(v) for k, v in keypad.items()}
        try:
            self.KEYPAD_CACHE.write_text(
                json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError:
            pass

    def is_screen_on(self, serial: str) -> bool:
        """True when the panel is awake (AOD/Dozing counts as off)."""
        try:
            output = self.shell(serial, "dumpsys power 2>/dev/null | grep -m1 mWakefulness=", timeout=10)
        except ADBError:
            return True  # 判断不出来就不要乱动电源键
        return "Awake" in output

    def foreground_component(self, serial: str) -> str:
        """`pkg/activity` of the window holding input focus, empty if unknown."""
        output = self.shell(
            serial,
            "dumpsys window 2>/dev/null | grep -m1 mCurrentFocus",
            timeout=12,
        )
        match = re.search(r"u0\s+([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)", output)
        return f"{match.group(1)}/{match.group(2)}" if match else ""

    def unlock_with_pin(self, serial: str, pin: str) -> tuple[bool, str]:
        """Type `pin` on the keyguard pad and verify the bouncer is gone.

        Two paths: once the pad's coordinates have been calibrated on this
        device (cached by serial + resolution) a wake plus two blind swipes
        lands on the PIN page and the digits are tapped straight away, which
        skips the 4 uiautomator dumps that cost ~10 s. The first run has no
        cache and falls back to reading the accessibility tree, which is also
        what detects a pattern/pattern+PIN lock before any blind tapping.

        Never retries after a rejection: One UI locks out for 30 s after five
        wrong PINs, so a bad guess must stop the flow instead of burning tries.
        """
        if not self.is_locked(serial):
            return True, "手机未锁屏，跳过解锁"
        pin = "".join(ch for ch in pin if ch.isdigit())
        if not pin:
            return False, "没有填写解锁密码"

        size = self.screen_size(serial)
        cached = self._cached_keypad(serial, size)
        if cached and all(digit in cached for digit in pin):
            self._wake_and_swipe(serial, size, times=2)
            keypad, source = cached, "缓存坐标"
        else:
            keypad = self.ensure_keyguard_keypad(serial)
            if not keypad:
                return False, "读不到数字键盘（锁屏可能不是数字密码/图案锁）"
            self._store_keypad(serial, size, keypad)
            source = "无障碍树"

        missing = [digit for digit in pin if digit not in keypad]
        if missing:
            return False, f"锁屏键盘上没有数字 {'、'.join(missing)}"
        taps = " ; ".join(
            f"input tap {keypad[digit][0]} {keypad[digit][1]}" for digit in pin
        )
        # One shell keeps the whole PIN inside a single adb round-trip (~0.35 s),
        # fast enough that no digit is dropped by the bouncer.
        self.shell(serial, taps, timeout=20)
        if self._wait_unlocked(serial, 2.6):
            return True, f"已解锁（{len(pin)} 位密码，{source}）"
        # Long PINs are not auto-submitted when the last digit lands.
        if "ok" in keypad:
            self.tap(serial, *keypad["ok"])
            if self._wait_unlocked(serial, 2.0):
                return True, f"已解锁（{len(pin)} 位密码，{source}）"
        message = ""
        try:
            message = self.keyguard_message(serial)
        except ADBError:
            pass
        if message and ("错误" in message or "wrong" in message.lower()):
            # 缓存坐标一旦过期就会打出错密码；删掉缓存逼下次重新校准，
            # 但绝不在本次流程里自动重试，免得把失败次数耗光。
            try:
                self.KEYPAD_CACHE.unlink()
            except OSError:
                pass
            return False, f"密码被拒：{message}（已清除坐标缓存，下次重新校准）"
        return False, f"仍停在锁屏（提示：{message or '无'}），可点「唤出解锁键盘」手动输"

    def _wait_unlocked(self, serial: str, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                if not self.is_locked(serial):
                    return True
            except ADBError:
                pass
            time.sleep(0.35)
        return False

    def launch_app(self, serial: str, package: str, activity: Optional[str] = None) -> str:
        """Bring `package` to the front, returning the component that ends up focused.

        `am start -n <resolve-activity result>` keeps an existing task alive, so
        a backgrounded app is resumed instead of relaunched. monkey is the
        fallback because it reads the launcher intent from the manifest and
        survives ROMs that rename the activity.
        """
        component = ""
        if activity:
            component = activity if "/" in activity else f"{package}/{activity}"
        if component:
            try:
                self.shell(serial, f"am start -n {component}", timeout=20)
            except ADBError:
                component = ""
        time.sleep(1.0)
        focused = self.foreground_component(serial)
        if focused.startswith(package + "/"):
            return focused
        try:
            self.shell(
                serial,
                f"monkey -p {package} -c android.intent.category.LAUNCHER 1",
                timeout=25,
            )
        except ADBError:
            pass
        time.sleep(1.2)
        return self.foreground_component(serial)

    def keyguard_message(self, serial: str) -> str:
        """Text of the keyguard prompt (wrong-PIN warnings show up here)."""
        dump = self._dump_ui(serial)
        match = re.search(r'id/keyguard_message_area"[^>]*?text="([^"]*)"', dump)
        return match.group(1) if match else ""

    def set_capture_resolution(self, serial: str, size: tuple[int, int] | None) -> None:
        """Override the display size to cut screenshot size.

        A 1440x3040 photo wallpaper compresses to ~6 MB per PNG frame, which is
        why the mirror runs at a few frames per second. Dropping to 720x1520
        cuts that by roughly 4x. Always call with None to restore.
        """
        if size is None:
            self.shell(serial, "wm size reset", timeout=10)
            return
        self.shell(serial, f"wm size {size[0]}x{size[1]}", timeout=10)

    def keep_awake_while_plugged(self, serial: str) -> bool:
        """Keep the screen on while USB is attached (developer-option parity)."""
        try:
            self.shell(serial, "svc power stayon usb", timeout=8)
        except ADBError:
            return False
        try:
            output = self.shell(serial, "settings get global stay_on_while_plugged_in", timeout=8)
        except ADBError:
            return False
        return output.strip() not in ("", "0", "null")

    def device_present(self, serial: str) -> bool:
        try:
            devices = self.list_devices()
        except ADBError:
            return False
        return any(d.serial == serial and d.state == "device" for d in devices)

    def try_recover(self, serial: str) -> bool:
        """Nudge adb back after the cable or the USB authorization wobbles.

        Only `reconnect` is used: `adb usb` resets the USB session and throws
        away the authorization, which would force the user to tap Allow again.
        无线设备不适用 `reconnect`，必须重新 `adb connect ip:port`。
        """
        if self.device_present(serial):
            return True
        if self.is_network_serial(serial):
            host, _, port = serial.rpartition(":")
            for _ in range(3):
                try:
                    self.connect_tcp(host, int(port))
                except ADBError:
                    time.sleep(1.0)
                    continue
                if self.device_present(serial):
                    return True
                time.sleep(0.6)
            return False
        for command in (["reconnect"], ["reconnect", "offline"]):
            try:
                self._run(command, timeout=8)
            except ADBError:
                pass
            time.sleep(0.8)
            if self.device_present(serial):
                return True
        return False

    # ------------------------------------------------------------------
    # 无线（Wi-Fi）连接：两种方式
    #   1. 用 USB 起个头：`adb tcpip 5555` → `adb connect ip:5555`（最省事）
    #   2. Android 11+ 官方无线调试：`adb pair ip:配对端口 配对码` → `adb connect ip:端口`
    # ------------------------------------------------------------------

    @staticmethod
    def is_network_serial(serial: str) -> bool:
        """这台设备是不是通过 Wi-Fi 连的。

        两种序列号都算无线：
          · `192.168.1.100:5555`                     —— adb connect 出来的
          · `adb-d6679dae-KYytME._adb-tls-connect._tcp` —— Android 11+ 无线调试配对出来的
        后者容易被误判成 USB（它不含 IP 和端口），显示成「连接：USB」会误导。
        """
        lowered = (serial or "").lower()
        if "_adb-tls-connect" in lowered or "_adb-tls-pairing" in lowered:
            return True
        host, _, port = serial.rpartition(":")
        return bool(host) and port.isdigit() and host.count(".") == 3

    @staticmethod
    def serial_label(serial: str) -> str:
        """给界面看的连接方式文案。"""
        if "_adb-tls-connect" in (serial or "").lower():
            return "无线（无线调试配对）"
        return "无线（Wi-Fi）" if ADBController.is_network_serial(serial) else "USB"

    def device_ip(self, serial: str) -> str:
        """读出手机 Wi-Fi 的 IPv4，用来预填无线连接的地址。"""
        probes = (
            "ip -4 addr show wlan0 2>/dev/null | grep -m1 'inet '",
            "ip -4 addr show wlan1 2>/dev/null | grep -m1 'inet '",
            "ip route get 8.8.8.8 2>/dev/null | grep -o 'src [0-9.]*'",
            "getprop dhcp.wlan0.ipaddress",
        )
        for probe in probes:
            try:
                output = self.shell(serial, probe)
            except ADBError:
                continue
            # "src 192.168.1.100" 只想要后面的地址
            match = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", output.replace("src", " "))
            if match and not match.group(1).startswith("0."):
                return match.group(1)
        raise ADBError("读不到手机 Wi-Fi 的 IP，请确认手机已连上同一个 Wi-Fi")

    def connect_tcp(self, host: str, port: int = 5555) -> str:
        """`adb connect` 并确认真的连上：返回值 0 不代表连得上。"""
        target = f"{host}:{port}"
        try:
            result = self._run(["connect", target], timeout=15)
        except ADBError as exc:
            # `adb connect` 对不存在的主机会一直重试到超时，通用文案会误导人
            raise ADBError(
                f"连不上 {target}（15 秒无响应）：确认 IP 是否正确、手机是否开着无线调试"
            ) from exc
        output = (result.stdout + result.stderr).strip()
        if "connected to" not in output.lower():
            raise ADBError(f"连接 {target} 失败：{output or '无返回'}")
        # 刚 connect 完设备要过一会儿才出现在 devices 里
        for _ in range(6):
            if self.device_present(target):
                return output
            time.sleep(0.4)
        raise ADBError(f"{target} 已握手但设备未就绪（手机可能没开无线调试）")

    def disconnect_tcp(self, serial: str) -> None:
        self._run(["disconnect", serial], timeout=10)

    def start_wireless(self, serial: str, port: int = 5555) -> str:
        """用当前连接把 adbd 切到 TCP，并把无线通道连起来，返回无线序列号。

        切换瞬间 USB 会断开，所以必须先拿到 Wi-Fi IP 再发 `tcpip`。
        一旦切到 TCP，USB 口会保持在 TCP 模式直到手机重启。
        """
        ip = self.device_ip(serial)
        target = f"{ip}:{port}"
        # 必须带 -s：adb 里同时挂着 USB 和无线两个序列号时会报
        # "more than one device/emulator"
        result = self._run(["-s", serial, "tcpip", str(port)], timeout=20)
        output = (result.stdout + result.stderr).strip()
        if result.returncode != 0 and "restarting" not in output:
            raise ADBError(f"开启无线调试失败：{output or '无返回'}")
        last_error = ""
        for _ in range(3):
            time.sleep(1.0)
            try:
                self.connect_tcp(ip, port)
                return target
            except ADBError as exc:
                last_error = str(exc)
        raise ADBError(f"没能连上 {target}：{last_error}")

    def pair_wireless(self, host: str, port: int, code: str) -> str:
        """官方无线调试配对（Android 11+），配对码在手机屏幕上。"""
        result = self._run(["pair", f"{host}:{port}", code.strip()], timeout=40)
        output = (result.stdout + result.stderr).strip()
        if "successfully paired" not in output.lower():
            raise ADBError(f"配对失败：{output or '无返回（检查配对端口与 6 位配对码）'}")
        return output

    def stop_wireless(self, serial: str) -> None:
        """断开无线通道。

        不碰 `adb usb`：它会重置 USB 会话、把授权清成 unauthorized，反而要用户
        重新点「允许」。要回到 USB 模式，拔插一次数据线即可，adbd 也会跟着复位。
        """
        if self.is_network_serial(serial):
            self.disconnect_tcp(serial)

    def screenshot(self, serial: str) -> Image.Image:
        """Grab one frame through a chain of transports.

        Windows adb mangles binary stdout when it is a pipe (it translates
        0D 0A pairs), which corrupts the PNG magic. Writing stdout straight to
        a file handle skips that translation, so the fast path uses a temp file.
        If that stream still comes back short, fall back to a base64 round-trip
        and finally to writing a file on the device and pulling it, which uses
        adb's sync protocol and is the most reliable of the three.
        """
        errors: list[str] = []
        for attempt in range(2):
            try:
                image = self._decode_png(self._grab_via_file(serial))
                if image is not None:
                    self.last_channel = "file"
                    return image
                errors.append(f"文件通道第 {attempt + 1} 次数据不完整")
            except ADBError as exc:
                errors.append(f"文件通道：{exc}")
            time.sleep(0.1)

        try:
            image = self._decode_png(self._grab_via_base64(serial))
            if image is not None:
                self.last_channel = "base64"
                return image
            errors.append("编码通道数据不完整")
        except ADBError as exc:
            errors.append(f"编码通道：{exc}")

        try:
            image = self._decode_png(self._grab_via_pull(serial))
            if image is not None:
                self.last_channel = "pull"
                return image
            errors.append("拉取通道数据不完整")
        except ADBError as exc:
            errors.append(f"拉取通道：{exc}")

        raise ADBError("截图失败（已重试）：" + "；".join(errors[-3:]))

    @staticmethod
    def _decode_png(data: bytes) -> Optional[Image.Image]:
        if len(data) < 1024 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        try:
            image = Image.open(io.BytesIO(data))
            image.load()
            return image.convert("RGB")
        except Exception:
            return None

    def _grab_via_pull(self, serial: str) -> bytes:
        """Write the PNG on the device, then pull it over adb sync."""
        with self._lock:
            result = self._run(
                ["-s", serial, "shell", f"screencap -p {self.DEVICE_PNG_PATH}"],
                timeout=max(self.timeout, 20),
            )
            if result.returncode != 0:
                raise ADBError(result.stderr.strip() or "设备端截图失败")
            time.sleep(0.12)
            with tempfile.TemporaryDirectory() as folder:
                local = Path(folder) / "frame.png"
                pull = self._run(
                    ["-s", serial, "pull", self.DEVICE_PNG_PATH, str(local)],
                    timeout=max(self.timeout, 30),
                )
                if pull.returncode != 0 or not local.exists():
                    message = (pull.stderr or pull.stdout or "").strip()
                    raise ADBError(message or "拉取截图失败")
                return local.read_bytes()

    def _grab_via_file(self, serial: str) -> bytes:
        with self._lock, tempfile.TemporaryFile() as handle:
            try:
                result = subprocess.run(
                    [self.adb_path, "-s", serial, "exec-out", "screencap", "-p"],
                    stdout=handle,
                    stderr=subprocess.PIPE,
                    timeout=max(self.timeout, 20),
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except subprocess.TimeoutExpired as exc:
                raise ADBError("截图超时，请检查手机连接状态") from exc
            except OSError as exc:
                raise ADBError(f"截图失败：{exc}") from exc
            if result.returncode != 0:
                message = (result.stderr or b"").decode("utf-8", errors="replace").strip()
                raise ADBError(message or "截图失败")
            handle.seek(0)
            return handle.read()

    def _grab_via_base64(self, serial: str) -> bytes:
        """Fallback: encode on the device so only ASCII crosses the pipe."""
        result = self._run(
            ["-s", serial, "shell", "screencap -p | base64"],
            timeout=max(self.timeout, 25),
        )
        if result.returncode != 0:
            raise ADBError(result.stderr.strip() or "截图失败")
        cleaned = "".join(result.stdout.split())
        try:
            return base64.b64decode(cleaned, validate=False)
        except Exception as exc:
            raise ADBError(f"截图数据解码失败：{exc}") from exc

    def tap(self, serial: str, x: int, y: int) -> None:
        self.shell(serial, f"input tap {x} {y}", timeout=8)

    def swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        duration_ms = max(80, min(int(duration_ms), 3000))
        self.shell(
            serial,
            f"input swipe {x1} {y1} {x2} {y2} {duration_ms}",
            timeout=8,
        )

    def keyevent(self, serial: str, key: str) -> None:
        code = self.KEYEVENTS.get(key.upper())
        if code is None:
            raise ADBError(f"不支持的按键：{key}")
        self.shell(serial, f"input keyevent {code}", timeout=8)

    def input_text(self, serial: str, text: str) -> None:
        # ADB's input text is reliable for ASCII. Spaces must be encoded as %s.
        if not text:
            return
        if any(ord(ch) > 127 for ch in text):
            raise ADBError("ADB 文本输入暂不支持中文；请先在手机上粘贴中文")
        safe = text.replace("%", "%25").replace(" ", "%s")
        self.shell(serial, f"input text {safe}", timeout=8)

    ADB_IME = "com.android.adbkeyboard/.AdbIME"

    def _ensure_adb_ime(self, serial: str) -> bool:
        """中文注入要用开源 ADBKeyboard：没装就从 assets 安装并启用（不切默认输入法）。"""
        try:
            if self.ADB_IME in self.shell(serial, "ime list -s", timeout=10):
                return True
        except ADBError:
            return False
        apk = Path(__file__).resolve().parent / "assets" / "ADBKeyboard.apk"
        if not apk.exists():
            return False
        try:
            self.install_apk(serial, apk)
            self.shell(serial, f"ime enable {self.ADB_IME}", timeout=10)
            return self.ADB_IME in self.shell(serial, "ime list -s", timeout=10)
        except ADBError:
            return False

    def type_text(self, serial: str, text: str) -> None:
        """智能输入：纯 ASCII 走 input text；含中文/表情时临时切 ADBKeyboard 注入，用完切回原输入法。"""
        if not text:
            return
        if all(ord(ch) < 128 for ch in text):
            self.input_text(serial, text)
            return
        if not self._ensure_adb_ime(serial):
            raise ADBError("中文输入需要 ADBKeyboard（assets/ADBKeyboard.apk 缺失或安装失败）")
        previous = ""
        try:
            previous = self.shell(serial, "settings get secure default_input_method", timeout=8).strip()
        except ADBError:
            pass
        try:
            self.shell(serial, f"ime set {self.ADB_IME}", timeout=8)
            time.sleep(0.35)
            payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
            self.shell(serial, f"am broadcast -a ADB_INPUT_B64 --es msg {payload} >/dev/null", timeout=10)
            time.sleep(0.25)
        finally:
            if previous and previous != "null":
                try:
                    self.shell(serial, f"ime set {previous}", timeout=8)
                except ADBError:
                    pass

    def notification_dump(self, serial: str) -> str:
        """读取当前通知列表（含正文）。只在本机解析，不联网、不落盘。"""
        return self.shell(serial, "dumpsys notification --noredact", timeout=25)

    def push_file(self, serial: str, local_path: str | Path, remote_path: str) -> None:
        source = Path(local_path)
        if not source.exists():
            raise ADBError(f"文件不存在：{source}")
        result = self._run(
            ["-s", serial, "push", str(source), remote_path],
            timeout=max(self.timeout, 180),
        )
        if result.returncode != 0:
            raise ADBError((result.stderr or result.stdout or "").strip() or "推送文件失败")

    def save_screenshot(self, serial: str, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        image = self.screenshot(serial)
        image.save(target, format="PNG")
        return target

    def install_apk(self, serial: str, apk_path: str | Path) -> None:
        target = Path(apk_path)
        if not target.exists():
            raise ADBError(f"APK 不存在：{target}")
        result = self._run(["-s", serial, "install", "-r", str(target)], timeout=120)
        if result.returncode != 0:
            raise ADBError(result.stderr.strip() or result.stdout.strip() or "安装失败")

    @staticmethod
    def timestamp() -> str:
        return time.strftime("%Y%m%d_%H%M%S")
