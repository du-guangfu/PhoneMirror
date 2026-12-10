"""Send Ctrl+U to the PhoneMirror window (keyboard shortcut trigger)."""
import ctypes
import time

u = ctypes.windll.user32
hwnd = u.FindWindowW(None, "PhoneMirror - 安卓手机控制端")
if not hwnd:
    raise SystemExit("window not found")

u.ShowWindow(hwnd, 9)
u.SetForegroundWindow(hwnd)
time.sleep(0.6)

VK_CONTROL, VK_U, KEYUP = 0x11, 0x55, 0x0002
u.keybd_event(VK_CONTROL, 0, 0, 0)
time.sleep(0.08)
u.keybd_event(VK_U, 0, 0, 0)
time.sleep(0.08)
u.keybd_event(VK_U, 0, KEYUP, 0)
time.sleep(0.08)
u.keybd_event(VK_CONTROL, 0, KEYUP, 0)
print("sent Ctrl+U")
