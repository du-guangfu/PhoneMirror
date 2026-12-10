"""Send a synthetic left click at client coords of the PhoneMirror window."""
import ctypes
import sys
import time

u = ctypes.windll.user32
hwnd = u.FindWindowW(None, "PhoneMirror - 安卓手机控制端")
if not hwnd:
    raise SystemExit("window not found")

x, y = (int(sys.argv[1]), int(sys.argv[2])) if len(sys.argv) > 2 else (958, 553)
lparam = (y << 16) | x

u.PostMessageW(hwnd, 0x0200, 0, lparam)  # WM_MOUSEMOVE
time.sleep(0.12)
u.PostMessageW(hwnd, 0x0201, 1, lparam)  # WM_LBUTTONDOWN
time.sleep(0.08)
u.PostMessageW(hwnd, 0x0202, 0, lparam)  # WM_LBUTTONUP
print(f"clicked client({x},{y}) on hwnd {hwnd}")
