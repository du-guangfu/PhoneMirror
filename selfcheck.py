"""命令行自检：不开界面，跑一遍「唤醒 → 解锁 → 打开钉钉」。

用法：
    python selfcheck.py 0000            数字密码
    python selfcheck.py 14789 --pattern 图案锁（填点序，左上=1，右下=9）
返回码 0 = 全链路通，2 = 解锁失败，3 = 钉钉没到前台，4 = ADB 错误。
"""
import sys
import time

from adb_controller import ADBController, ADBError

PKG = "com.alibaba.android.rimet"
ACT = "com.alibaba.android.rimet.biz.LaunchHomeActivity"
ARGS = [a for a in sys.argv[1:] if not a.startswith("--")]
PIN = ARGS[0] if ARGS else "0000"
PATTERN = "--pattern" in sys.argv


def main() -> int:
    c = ADBController()
    devices = [d for d in c.list_devices() if d.state == "device"]
    if not devices:
        print("没有在线设备")
        return 1
    serial = devices[0].serial
    started = time.monotonic()

    def mark(text: str) -> None:
        print(f"[{time.monotonic() - started:5.2f}s] {text}", flush=True)

    mark(f"设备 {serial}")
    mark(f"screen_on={c.is_screen_on(serial)} locked={c.is_locked(serial)}")

    if not c.is_screen_on(serial):
        mark("唤醒屏幕")
        c.keyevent(serial, "WAKEUP")
        time.sleep(0.8)

    if c.is_locked(serial):
        if PATTERN:
            ok, detail = c.unlock_with_pattern(serial, PIN)
        else:
            ok, detail = c.unlock_with_pin(serial, PIN)
        mark(f"解锁结果：{ok} / {detail}")
        if not ok:
            return 2
    else:
        mark("未锁屏，跳过解锁")

    time.sleep(0.5)
    focused = c.launch_app(serial, PKG, ACT)
    mark(f"前台组件：{focused or '未知'}")
    if not focused.startswith(PKG + "/"):
        print("失败：钉钉不在前台")
        return 3
    print(f"成功：全流程 {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ADBError as exc:
        print(f"ADB 错误：{exc}")
        raise SystemExit(4)
