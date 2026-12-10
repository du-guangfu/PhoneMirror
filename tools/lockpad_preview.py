"""Render the lock-screen PIN pad with real device coordinates, then grab it.

Used only to document the UI: it does not touch the phone, it just paints the
overlay PhoneMirror draws while FLAG_SECURE blocks screencap.
"""
import ctypes
import subprocess
import sys
import time
import tkinter as tk
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from main import PhoneMirrorApp  # noqa: E402

root = tk.Tk()
app = PhoneMirrorApp(root)
app.stop_event.set()
if app.capture_thread:
    app.capture_thread.join(timeout=2)

app.serial = "ABCDEFG123456"
app.locked = True
app.pin_buffer = "0417"
app.keypad_map = {
    "1": (365, 1241), "2": (720, 1241), "3": (1075, 1241),
    "4": (365, 1541), "5": (720, 1541), "6": (1075, 1541),
    "7": (365, 1841), "8": (720, 1841), "9": (1075, 1841),
    "del": (365, 2141), "0": (720, 2141), "ok": (1075, 2141),
}
app._set_status(app.LOCK_HINT, error=True)
app._log("手机已锁屏：画面被系统屏蔽，正在读取锁屏键盘用于盲打解锁")
app._log("已读取锁屏键盘 12 个按键，可直接在电脑上输密码")
app._draw_lock_overlay()

root.update()
time.sleep(1.0)
root.update()

subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "win_shot.py"),
     "锁屏键盘效果.png"],
    check=True,
)
root.destroy()
print("done")
