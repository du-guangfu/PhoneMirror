"""Grab the PhoneMirror window with PrintWindow (works when occluded)."""
import ctypes
import sys
from ctypes import wintypes

from PIL import Image

u = ctypes.windll.user32
g = ctypes.windll.gdi32

output = sys.argv[1] if len(sys.argv) > 1 else "运行效果.png"
# 第二个参数可指定窗口标题，方便截弹窗（默认主窗口）
title = sys.argv[2] if len(sys.argv) > 2 else "PhoneMirror - 安卓手机控制端"
hwnd = u.FindWindowW(None, title)
if not hwnd:
    raise SystemExit(f"window not found: {title}")

rect = wintypes.RECT()
u.GetClientRect(hwnd, ctypes.byref(rect))
width, height = rect.right - rect.left, rect.bottom - rect.top

hwnd_dc = u.GetDC(hwnd)
mem_dc = g.CreateCompatibleDC(hwnd_dc)
bmp = g.CreateCompatibleBitmap(hwnd_dc, width, height)
g.SelectObject(mem_dc, bmp)
u.PrintWindow(hwnd, mem_dc, 2)  # PW_RENDERFULLCONTENT

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]

bi = BITMAPINFOHEADER()
bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
bi.biWidth = width
bi.biHeight = -height
bi.biPlanes = 1
bi.biBitCount = 32
bi.biCompression = 0

buffer = ctypes.create_string_buffer(width * height * 4)
g.GetDIBits(mem_dc, bmp, 0, height, buffer, ctypes.byref(bi), 0)

image = Image.frombuffer("RGBA", (width, height), buffer, "raw", "BGRA", 0, 1)
image.convert("RGB").save(output)
g.DeleteObject(bmp)
g.DeleteDC(mem_dc)
u.ReleaseDC(hwnd, hwnd_dc)
print("saved", width, height)
