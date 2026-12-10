"""Real mouse click at client coords of the PhoneMirror window (SendInput path)."""
import ctypes
import sys
import time
from ctypes import wintypes

u = ctypes.windll.user32
hwnd = u.FindWindowW(None, "PhoneMirror - 安卓手机控制端")
if not hwnd:
    raise SystemExit("window not found")

x, y = (int(sys.argv[1]), int(sys.argv[2])) if len(sys.argv) > 2 else (958, 553)

pt = wintypes.POINT(x, y)
u.ShowWindow(hwnd, 9)  # SW_RESTORE
u.SetForegroundWindow(hwnd)
u.ClientToScreen(hwnd, ctypes.byref(pt))
time.sleep(0.5)
u.SetCursorPos(pt.x, pt.y)
time.sleep(0.2)
# First click may only raise the window, so click twice.
for _ in range(2):
    u.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
    time.sleep(0.06)
    u.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
    time.sleep(0.35)
print(f"clicked screen({pt.x},{pt.y}) = client({x},{y})")
