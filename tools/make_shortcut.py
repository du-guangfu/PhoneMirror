"""在桌面上创建 PhoneMirror 的启动快捷方式（不依赖 pywin32 / WScript.Shell）。

why：PowerShell 的 `New-Object -ComObject WScript.Shell` 在本机被安全策略拦，
python312 里也没有 pywin32 / comtypes。这里直接用 ctypes 调 ole32 的
CoCreateInstance 拿 IShellLinkW + IPersistFile，纯标准库实现。

用法：
    python tools/make_shortcut.py                # 默认在桌面建「PhoneMirror 手机投屏」
    python tools/make_shortcut.py 自定义名字.lnk
"""
from __future__ import annotations

import ctypes
import os
import shutil
import sys
from ctypes import POINTER, byref, c_int, c_void_p, c_wchar_p, wintypes
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
LAUNCHER = PROJECT / "start.bat"
ICON = PROJECT / "tools" / "app.ico"
DEFAULT_NAME = "PhoneMirror 手机投屏.lnk"


def find_pythonw() -> Path | None:
    """优先找 Python312 的 pythonw.exe（GUI 版解释器，启动时不会带黑窗口）。"""
    cand = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs/Python/Python312/pythonw.exe"
    if cand.exists():
        return cand
    found = shutil.which("pythonw")
    return Path(found) if found else None


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    def __init__(self, text: str):
        super().__init__()
        chunks = text.strip("{}").split("-")
        self.Data1 = int(chunks[0], 16)
        self.Data2 = int(chunks[1], 16)
        self.Data3 = int(chunks[2], 16)
        for index, byte in enumerate(bytes.fromhex(chunks[3] + chunks[4])):
            self.Data4[index] = byte


CLSID_SHELL_LINK = "{00021401-0000-0000-C000-000000000046}"
IID_ISHELLLINK_W = "{000214F9-0000-0000-C000-000000000046}"
IID_IPERSISTFILE = "{0000010B-0000-0000-C000-000000000046}"
CLSCTX_INPROC_SERVER = 0x1
SW_SHOWMINIMIZED = 7

# IShellLinkW 的方法槽位（IUnknown 的 3 个之后依次排）
SLOT_QUERY_INTERFACE = 0
SLOT_SET_DESCRIPTION = 7
SLOT_SET_WORKING_DIR = 9
SLOT_SET_ARGUMENTS = 11
SLOT_SET_SHOW_CMD = 15
SLOT_SET_ICON_LOCATION = 17
SLOT_SET_PATH = 20
# IPersistFile：Save 在 IUnknown + 5 之后
PERSIST_SAVE = 6


def _call(interface: c_void_p, slot: int, argtypes: list, *args):
    """按 vtable 槽位调用 COM 方法（ctypes 没有现成的接口绑定）。"""
    vtable = ctypes.cast(interface, POINTER(POINTER(c_void_p))).contents
    prototype = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *argtypes)
    return prototype(vtable[slot])(interface, *args)


def desktop_dir() -> Path:
    """取真实桌面路径（可能被 OneDrive 重定向）。"""
    buf = ctypes.create_unicode_buffer(260)
    # CSIDL_DESKTOPDIRECTORY = 0x10
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)
    return Path(buf.value)


def make_shortcut(
    link: Path,
    target: Path,
    working_dir: Path,
    icon: Path | None = None,
    description: str = "",
    show_cmd: int = 1,
    arguments: str = "",
) -> Path:
    ole32 = ctypes.windll.ole32
    ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    ole32.CoCreateInstance.argtypes = [
        POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p)
    ]

    shell_link = c_void_p()
    hr = ole32.CoCreateInstance(
        byref(GUID(CLSID_SHELL_LINK)), None, CLSCTX_INPROC_SERVER,
        byref(GUID(IID_ISHELLLINK_W)), byref(shell_link),
    )
    if hr < 0:
        raise OSError(f"CoCreateInstance 失败：0x{hr & 0xFFFFFFFF:08X}")

    for slot, value in (
        (SLOT_SET_PATH, str(target)),
        (SLOT_SET_WORKING_DIR, str(working_dir)),
        (SLOT_SET_ARGUMENTS, arguments),
        (SLOT_SET_DESCRIPTION, description),
    ):
        _call(shell_link, slot, [c_wchar_p], value)
    _call(shell_link, SLOT_SET_SHOW_CMD, [c_int], show_cmd)
    if icon:
        _call(shell_link, SLOT_SET_ICON_LOCATION, [c_wchar_p, c_int], str(icon), 0)

    persist = c_void_p()
    hr = _call(
        shell_link, SLOT_QUERY_INTERFACE,
        [POINTER(GUID), POINTER(c_void_p)], byref(GUID(IID_IPERSISTFILE)), byref(persist),
    )
    if hr < 0:
        raise OSError(f"取 IPersistFile 失败：0x{hr & 0xFFFFFFFF:08X}")

    hr = _call(persist, PERSIST_SAVE, [c_wchar_p, wintypes.BOOL], str(link), True)
    if hr < 0:
        raise OSError(f"保存快捷方式失败：0x{hr & 0xFFFFFFFF:08X}")

    _call(persist, 2, [])  # Release
    _call(shell_link, 2, [])  # Release
    ole32.CoUninitialize()
    return link


def main() -> None:
    name = sys.argv[1] if len(sys.argv) > 1 else DEFAULT_NAME
    link = desktop_dir() / name
    # 有 pythonw 就直接指向它（快捷方式启动彻底没有控制台黑窗）；没有才退回 start.bat
    pyw = find_pythonw()
    if pyw is not None:
        target, arguments = pyw, 'main.py'
    else:
        target, arguments = LAUNCHER, ''
    make_shortcut(
        link,
        target=target,
        working_dir=PROJECT,
        icon=ICON if ICON.exists() else None,
        description="电脑控制安卓手机（PhoneMirror）",
        show_cmd=SW_SHOWMINIMIZED if pyw is None else 1,
        arguments=arguments,
    )
    print(f"已创建：{link}")
    print(f"  目标：{target} {arguments}".rstrip())
    print(f"  图标：{ICON if ICON.exists() else '（默认）'}")


if __name__ == "__main__":
    main()
