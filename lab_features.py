# -*- coding: utf-8 -*-
"""PhoneMirror 黑科技模块：① 指令代驾 ③ 时空停格镜 ⑤ 手机义眼 ⑥ 招魂（通知精灵）。

全部只用标准库 + Pillow（OCR/OpenCV 由 vision_tools 懒加载）。
所有窗口都是独立 Toplevel，不阻塞主界面；耗时操作丢线程 + 队列回主线程更新 UI。
"""
from __future__ import annotations

import queue
import random
import re
import threading
import time
import tkinter as tk
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from tkinter import messagebox, ttk

from PIL import Image, ImageOps, ImageTk

from adb_controller import ADBError
import vision_tools

BG = "#070d16"
PANEL = "#0b1626"
PANEL2 = "#132235"
EDGE = "#1e3a5f"
TEAL = "#5eead4"
SKY = "#67e8f9"
TXT = "#e6f1fb"
MUTED = "#8fa3b8"


def _output_dir(name: str) -> Path:
    desktop = Path.home() / "Desktop"
    base = desktop if desktop.exists() else Path.home()
    out = base / name
    out.mkdir(parents=True, exist_ok=True)
    return out


def _dark_button(parent, text, command, **kw):
    return tk.Button(
        parent, text=text, command=command, bg=PANEL2, fg=TXT,
        activebackground="#1e3550", activeforeground=TXT,
        relief="flat", bd=0, highlightthickness=0, padx=10, pady=6,
        cursor="hand2", font=("Microsoft YaHei UI", 9), **kw,
    )


# ====================================================================== ⑥ 招魂
APP_LABELS = {
    "com.tencent.mm": "微信",
    "com.alibaba.android.rimet": "钉钉",
    "com.ss.android.ugc.aweme": "抖音",
    "com.tencent.mobileqq": "QQ",
    "com.eg.android.AlipayGphone": "支付宝",
    "com.xingin.xhs": "小红书",
    "com.samsung.android.messaging": "短信",
    "com.android.mms": "短信",
    "com.samsung.android.dialer": "电话",
    "com.google.android.gm": "邮件",
    "com.taobao.taobao": "淘宝",
    "com.jingdong.app.mall": "京东",
    "com.sankuai.meituan": "美团",
}

_SKIP_PKGS = {"android", "com.android.systemui", "com.samsung.android.app.music"}

_CODE_RE = re.compile(
    r"(?:验证码|校验码|动态码|确认码|安全码|验证数字|verification\s*code|code)\D{0,14}([0-9]{4,8})",
    re.I,
)
_DIGITS_RE = re.compile(r"(?<![0-9])([0-9]{4,8})(?![0-9])")


def friendly_app(pkg: str) -> str:
    if pkg in APP_LABELS:
        return APP_LABELS[pkg]
    tail = pkg.rsplit(".", 1)[-1]
    return tail[:1].upper() + tail[1:] if tail else pkg


def extract_code(text: str) -> str:
    text = text or ""
    match = _CODE_RE.search(text)
    if match:
        return match.group(1)
    if re.search(r"验证|校验|登录|注册|动态码", text) and len(text) <= 200:
        digits = _DIGITS_RE.findall(text)
        if len(digits) == 1:
            return digits[0]
    return ""


def _unquote_value(raw: str) -> str:
    raw = raw.strip()
    match = re.match(r"^(?:String|SpannableString|SpannedString|CharSequence|Spanned)\s*\((.*)\)\s*$", raw, re.S)
    if match:
        raw = match.group(1).strip()
    if raw in ("null", ""):
        return ""
    return raw.replace("\\n", " ").strip()


def parse_notifications(dump: str) -> list[dict]:
    """解析 `dumpsys notification --noredact`：只看正在显示的通知，过滤常驻/前台服务通知。"""
    items: list[dict] = []
    block: list[str] = []

    def flush():
        if not block:
            return
        head = block[0]
        pkg_match = re.search(r"pkg=([A-Za-z0-9_.]+)", head)
        if not pkg_match:
            return
        pkg = pkg_match.group(1)
        if pkg in _SKIP_PKGS:
            return
        flags = 0
        title = text = big = sub = ""
        for line in block[1:]:
            s = line.strip()
            if s.startswith("flags=0x"):
                try:
                    flags = int(s.split("=", 1)[1], 16)
                except ValueError:
                    pass
            elif s.startswith("android.title="):
                title = title or _unquote_value(s.split("=", 1)[1])
            elif s.startswith("android.text="):
                text = text or _unquote_value(s.split("=", 1)[1])
            elif s.startswith("android.bigText="):
                big = big or _unquote_value(s.split("=", 1)[1])
            elif s.startswith("android.subText="):
                sub = sub or _unquote_value(s.split("=", 1)[1])
        if flags & 0x42:  # ONGOING(0x02) | FOREGROUND_SERVICE(0x40) 常驻通知不打扰
            return
        body = big or text
        if not title and not body:
            return
        items.append(
            {
                "pkg": pkg,
                "app": friendly_app(pkg),
                "title": title or sub or "",
                "text": body,
                "flags": flags,
            }
        )

    for line in dump.splitlines():
        if line.lstrip().startswith("NotificationRecord("):
            flush()
            block = [line]
        elif block:
            block.append(line)
    flush()
    return items


class NotificationSprite:
    """招魂：右下角一只小幽灵。手机来通知就冒气泡，验证码自动放进剪贴板。"""

    POLL_SECONDS = 4.0

    def __init__(self, app, root: tk.Tk):
        self.app = app
        self.root = root
        self.enabled = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seeded = False
        self._active_keys: set[tuple] = set()
        self.ghost: tk.Toplevel | None = None
        self.ghost_canvas: tk.Canvas | None = None
        self.bubble: tk.Toplevel | None = None
        self._bubble_after = None
        self._ghost_pos: list[int] | None = None
        self._ghost_press_xy = (0, 0)
        self._ghost_origin = (0, 0)
        self._ghost_moved = False

    # ---------------------------------------------------------------- 开关
    def toggle(self) -> None:
        if self.enabled:
            self.disable()
        else:
            self.enable()

    def enable(self) -> None:
        if self.enabled:
            return
        self.enabled = True
        self._stop.clear()
        self._seeded = False
        self._active_keys = set()
        self._create_ghost()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        self.app._log("招魂已上线：手机来新通知会冒小幽灵，验证码自动复制到剪贴板")

    def disable(self) -> None:
        if not self.enabled:
            return
        self.enabled = False
        self._stop.set()
        self._destroy_bubble()
        self._destroy_ghost()
        try:
            self.app.sprite_var.set(False)
        except Exception:
            pass
        self.app._log("招魂已下线")

    def shutdown(self) -> None:
        self.enabled = False
        self._stop.set()
        self._destroy_bubble()
        self._destroy_ghost()

    # ---------------------------------------------------------------- 轮询线程
    def _loop(self) -> None:
        while not self._stop.is_set() and self.enabled:
            serial = getattr(self.app, "serial", None)
            if serial:
                try:
                    dump = self.app.controller.notification_dump(serial)
                    items = parse_notifications(dump)
                    if not self._stop.is_set():
                        self.app.events.put(("sprite_notifs", items))
                except Exception:
                    pass
            waited = 0.0
            while waited < self.POLL_SECONDS and not self._stop.is_set():
                time.sleep(0.1)
                waited += 0.1

    # ---------------------------------------------------------------- 小幽灵
    def _create_ghost(self) -> None:
        if self.ghost is not None and self.ghost.winfo_exists():
            return
        top = tk.Toplevel(self.root)
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        trans = "#010203"
        try:
            top.configure(bg=trans)
            top.attributes("-transparentcolor", trans)
        except tk.TclError:
            top.configure(bg=PANEL)
        canvas = tk.Canvas(top, width=66, height=70, bg=trans, highlightthickness=0, cursor="hand2")
        canvas.pack()
        screen_w, screen_h = top.winfo_screenwidth(), top.winfo_screenheight()
        if self._ghost_pos is None:
            self._ghost_pos = [screen_w - 100, screen_h - 230]
        top.geometry(f"66x70+{self._ghost_pos[0]}+{self._ghost_pos[1]}")
        canvas.bind("<ButtonPress-1>", self._ghost_press)
        canvas.bind("<B1-Motion>", self._ghost_drag)
        canvas.bind("<ButtonRelease-1>", self._ghost_click)
        canvas.bind("<Button-3>", self._ghost_menu)
        self.ghost = top
        self.ghost_canvas = canvas
        self._draw_ghost(False)
        top.deiconify()

    def _draw_ghost(self, excited: bool = False) -> None:
        canvas = self.ghost_canvas
        if canvas is None:
            return
        try:
            canvas.delete("all")
            body = "#a7f3d0" if excited else "#e6f7ff"
            edge = "#34d399" if excited else "#67e8f9"
            canvas.create_oval(11, 4, 55, 46, fill=body, outline=edge, width=2)
            canvas.create_polygon(
                11, 30, 11, 58, 17, 51, 23, 58, 29, 51, 35, 58,
                41, 51, 47, 58, 55, 51, 55, 30, fill=body, outline="",
            )
            canvas.create_line(11, 26, 11, 55, fill=edge, width=2)
            canvas.create_line(55, 26, 55, 55, fill=edge, width=2)
            canvas.create_oval(22, 19, 29, 30, fill="#0b1626", outline="")
            canvas.create_oval(37, 19, 44, 30, fill="#0b1626", outline="")
            if excited:
                canvas.create_oval(28, 33, 38, 42, fill="#0b1626", outline="")
            else:
                canvas.create_oval(29, 34, 37, 40, fill="#0b1626", outline="")
                canvas.create_oval(16, 31, 22, 36, fill="#fda4af", outline="")
                canvas.create_oval(44, 31, 50, 36, fill="#fda4af", outline="")
        except tk.TclError:
            pass

    def _ghost_press(self, event: tk.Event) -> None:
        self._ghost_press_xy = (event.x_root, event.y_root)
        self._ghost_moved = False
        if self.ghost is not None:
            self._ghost_origin = (self.ghost.winfo_x(), self.ghost.winfo_y())

    def _ghost_drag(self, event: tk.Event) -> None:
        if self.ghost is None:
            return
        dx = event.x_root - self._ghost_press_xy[0]
        dy = event.y_root - self._ghost_press_xy[1]
        if abs(dx) + abs(dy) > 4:
            self._ghost_moved = True
        if self._ghost_moved:
            nx, ny = self._ghost_origin[0] + dx, self._ghost_origin[1] + dy
            self._ghost_pos = [nx, ny]
            try:
                self.ghost.geometry(f"+{nx}+{ny}")
            except tk.TclError:
                pass

    def _ghost_click(self, _event: tk.Event) -> None:
        if self._ghost_moved:
            self._ghost_moved = False
            return
        self.app.show_main_window()

    def _ghost_menu(self, event: tk.Event) -> None:
        self.app._show_tray_menu(
            entries=[
                ("显示主窗口", self.app.show_main_window),
                ("关闭通知精灵（招魂）", self.disable),
                ("退出 PhoneMirror", self.app._on_close),
            ],
            x=event.x_root,
            y=event.y_root,
        )

    def _destroy_ghost(self) -> None:
        top, self.ghost = self.ghost, None
        self.ghost_canvas = None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass

    # ---------------------------------------------------------------- 收到通知
    def handle_items(self, items: list[dict]) -> None:
        if not self.enabled:
            return
        keys = {(it["pkg"], it["title"], it["text"]) for it in items}
        fresh = [it for it in items if (it["pkg"], it["title"], it["text"]) not in self._active_keys]
        self._active_keys = keys
        if not self._seeded:
            self._seeded = True
            self.app._log(f"招魂：已同步现有 {len(items)} 条通知（只对新通知冒泡）")
            return
        if not fresh:
            return
        target = None
        copied_code = ""
        for it in fresh:
            it["code"] = extract_code(f"{it['title']} {it['text']}")
            if it["code"]:
                copied_code = it["code"]
                target = it
            elif target is None or not target.get("code"):
                target = it
        if copied_code:
            self._copy(copied_code)
            target = next(it for it in reversed(fresh) if it.get("code") == copied_code)
        self._draw_ghost(True)
        top = self.ghost
        if top is not None:
            try:
                top.after(1300, lambda: self._draw_ghost(False))
            except tk.TclError:
                pass
        self._show_bubble(target or fresh[-1], len(fresh) - 1, copied_code)
        summary = target or fresh[-1]
        self.app._log(f"招魂：{summary['app']} · {summary['title'] or '通知'}：{summary['text'][:40]}")

    def _copy(self, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except tk.TclError:
            pass

    def _show_bubble(self, item: dict, more: int = 0, copied_code: str = "") -> None:
        self._destroy_bubble()
        try:
            top = tk.Toplevel(self.root)
            top.overrideredirect(True)
            top.attributes("-topmost", True)
            top.configure(bg=SKY)
            card = tk.Frame(top, bg=PANEL)
            card.pack(fill="both", expand=True, padx=1, pady=1)
            head = tk.Frame(card, bg=PANEL)
            head.pack(fill="x", padx=12, pady=(9, 2))
            title_text = f"小灵 · {item['app']} · {item['title'] or '通知'}"
            tk.Label(
                head, text=title_text[:34], bg=PANEL, fg=SKY,
                font=("Microsoft YaHei UI", 10, "bold"), anchor="w",
            ).pack(side="left")
            if more > 0:
                tk.Label(
                    head, text=f"另有 {more} 条", bg=PANEL, fg=MUTED,
                    font=("Microsoft YaHei UI", 8), anchor="e",
                ).pack(side="right")
            body = item.get("text") or "（无正文）"
            if copied_code:
                body = f"验证码 {copied_code} 已复制\n{body}"
            label = tk.Label(
                card, text=body[:150], bg=PANEL, fg=TXT, anchor="w", justify="left",
                font=("Microsoft YaHei UI", 9), wraplength=306,
            )
            label.pack(fill="x", padx=12, pady=(0, 4))
            tip = tk.Label(
                card, text="点卡片打开主窗口 · 约 5 秒自动收起", bg=PANEL, fg="#64748b",
                anchor="w", font=("Microsoft YaHei UI", 8),
            )
            tip.pack(fill="x", padx=12, pady=(0, 8))
            for widget in (card, head, label, tip):
                widget.bind("<Button-1>", self._bubble_click)
            width, height = 330, 112
            screen_w, screen_h = top.winfo_screenwidth(), top.winfo_screenheight()
            top.geometry(f"{width}x{height}+{screen_w - width - 24}+{screen_h - height - 96}")
            top.deiconify()
            top.lift()
            self.bubble = top
            self._bubble_after = top.after(5200, self._destroy_bubble)
        except tk.TclError:
            pass

    def _bubble_click(self, _event: tk.Event) -> None:
        self._destroy_bubble()
        self.app.show_main_window()

    def _destroy_bubble(self) -> None:
        if self._bubble_after is not None:
            try:
                self.root.after_cancel(self._bubble_after)
            except Exception:
                pass
            self._bubble_after = None
        top, self.bubble = self.bubble, None
        if top is not None:
            try:
                top.destroy()
            except tk.TclError:
                pass


# ====================================================================== ③ 时空停格镜
class FreezeLensDialog(tk.Toplevel):
    """冻结当前手机画面：拖框放大、右键退一层、OCR 提取文字、存图。"""

    def __init__(self, app, image: Image.Image):
        super().__init__(app.root)
        self.app = app
        self.title("时空停格镜 · 冻结画面")
        self.configure(bg=BG)
        self.geometry("1160x860")
        self.minsize(920, 640)
        self._original = image.convert("RGB")
        self._src = self._original
        self._undo: list[Image.Image] = []
        self._map: tuple[float, int, int, int, int] | None = None
        self._photo: ImageTk.PhotoImage | None = None
        self._sel_start: tuple[int, int] | None = None
        self._sel_rect: int | None = None
        self._q: queue.Queue = queue.Queue()
        self._busy = False
        self._alive = True

        outer = tk.Frame(self, bg=BG)
        outer.pack(fill="both", expand=True, padx=10, pady=10)
        side = tk.Frame(outer, width=310, bg=PANEL)
        side.pack(side="right", fill="y", padx=(10, 0))
        side.pack_propagate(False)
        self.canvas = tk.Canvas(outer, bg="#000000", highlightthickness=1, highlightbackground=EDGE, cursor="tcross")
        self.canvas.pack(side="left", fill="both", expand=True)

        tk.Label(side, text="时空停格镜", bg=PANEL, fg=TEAL, font=("Microsoft YaHei UI", 15, "bold"), anchor="w").pack(fill="x", padx=14, pady=(14, 2))
        tk.Label(
            side,
            text="画面已冻结，手机还在后台照常运行。\n左键拖框 = 放大那一块（可连续放大）\n右键 = 退回上一层\nEsc = 关闭",
            bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 9), justify="left", anchor="w",
        ).pack(fill="x", padx=14, pady=(0, 10))

        row = tk.Frame(side, bg=PANEL)
        row.pack(fill="x", padx=14, pady=(0, 6))
        self.ocr_btn = _dark_button(row, "识别文字 OCR", self._start_ocr)
        self.ocr_btn.pack(side="left", fill="x", expand=True)
        _dark_button(row, "复制文字", self._copy_text).pack(side="left", fill="x", expand=True, padx=(6, 0))
        row2 = tk.Frame(side, bg=PANEL)
        row2.pack(fill="x", padx=14, pady=(0, 8))
        _dark_button(row2, "保存当前画面", self._save_image).pack(side="left", fill="x", expand=True)
        _dark_button(row2, "回到全图", self._reset_full).pack(side="left", fill="x", expand=True, padx=(6, 0))

        self.result = tk.Text(
            side, height=18, bg="#06101c", fg="#dbeafe", insertbackground="#ffffff",
            relief="flat", wrap="word", font=("Microsoft YaHei UI", 9), padx=8, pady=6,
        )
        self.result.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self.status = tk.Label(side, text="提示：框一块区域放大后再点「识别文字 OCR」", bg=PANEL, fg=SKY, wraplength=282, justify="left", anchor="w", font=("Microsoft YaHei UI", 9))
        self.status.pack(fill="x", padx=14, pady=(0, 6))
        tk.Label(side, text="截图只在本机处理，不会上传", bg=PANEL, fg="#64748b", anchor="w", font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=14, pady=(0, 10))

        self.canvas.bind("<Configure>", lambda _e: self._show())
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_release)
        self.canvas.bind("<Button-3>", lambda _e: self._back_one())
        self.bind("<Escape>", lambda _e: self._close())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(60, self._show)
        self.after(80, self._poll_queue)
        self.focus_force()

    # ---------------------------------------------------------------- 渲染
    def _show(self) -> None:
        if not self._alive:
            return
        try:
            cw = max(self.canvas.winfo_width(), 60)
            ch = max(self.canvas.winfo_height(), 60)
            img = self._src
            scale = min(cw / max(img.width, 1), ch / max(img.height, 1))
            dw, dh = max(1, int(img.width * scale)), max(1, int(img.height * scale))
            ox, oy = (cw - dw) // 2, (ch - dh) // 2
            view = img.resize((dw, dh), Image.Resampling.LANCZOS)
            self._map = (scale, ox, oy, dw, dh)
            self._photo = ImageTk.PhotoImage(view)
            self.canvas.delete("all")
            self.canvas.create_image(ox, oy, anchor="nw", image=self._photo)
            self._sel_rect = None
        except tk.TclError:
            pass

    def _canvas_to_src(self, x: int, y: int):
        if not self._map:
            return None
        scale, ox, oy, dw, dh = self._map
        if not (ox <= x <= ox + dw and oy <= y <= oy + dh):
            return None
        return (x - ox) / max(scale, 1e-6), (y - oy) / max(scale, 1e-6)

    # ---------------------------------------------------------------- 框选放大
    def _on_press(self, event: tk.Event) -> None:
        if not self._map:
            return
        _, ox, oy, dw, dh = self._map
        x = max(ox, min(ox + dw, event.x))
        y = max(oy, min(oy + dh, event.y))
        self._sel_start = (x, y)
        if self._sel_rect is not None:
            self.canvas.delete(self._sel_rect)
        self._sel_rect = self.canvas.create_rectangle(x, y, x, y, outline=SKY, width=2, dash=(5, 3))

    def _on_drag(self, event: tk.Event) -> None:
        if not self._sel_start or self._sel_rect is None or not self._map:
            return
        _, ox, oy, dw, dh = self._map
        x = max(ox, min(ox + dw, event.x))
        y = max(oy, min(oy + dh, event.y))
        self.canvas.coords(self._sel_rect, self._sel_start[0], self._sel_start[1], x, y)

    def _on_release(self, event: tk.Event) -> None:
        if not self._sel_start or not self._map:
            return
        _, ox, oy, dw, dh = self._map
        x = max(ox, min(ox + dw, event.x))
        y = max(oy, min(oy + dh, event.y))
        x0, y0 = self._sel_start
        self._sel_start = None
        p0 = self._canvas_to_src(min(x0, x), min(y0, y))
        p1 = self._canvas_to_src(max(x0, x), max(y0, y))
        if not p0 or not p1:
            return
        left, top = int(p0[0]), int(p0[1])
        right, bottom = int(p1[0]), int(p1[1])
        if right - left < 14 or bottom - top < 14:
            return
        crop = self._src.crop((left, top, right, bottom))
        self._undo.append(self._src)
        self._src = crop
        self._show()
        self._set_status(f"已放大 {len(self._undo)} 层，继续拖框可再放大；右键退一层，或点「识别文字 OCR」")

    def _back_one(self) -> None:
        if self._undo:
            self._src = self._undo.pop()
        else:
            self._src = self._original
        self._show()
        self._set_status("已退回上一层" if self._undo is not None else "已回到全图")

    def _reset_full(self) -> None:
        self._undo = []
        self._src = self._original
        self._show()
        self._set_status("已回到全图")

    # ---------------------------------------------------------------- OCR / 复制 / 保存
    def _set_status(self, text: str, color: str = SKY) -> None:
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def _start_ocr(self) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            self.ocr_btn.configure(state="disabled", text="识别中…")
        except tk.TclError:
            pass
        self._set_status("OCR 识别中（首次加载模型约多等 2 秒）…")
        img = self._src.copy()

        def work():
            text, err = vision_tools.ocr_text(img)
            self._q.put((text, err))

        threading.Thread(target=work, daemon=True).start()

    def _poll_queue(self) -> None:
        if not self._alive:
            return
        try:
            text, err = self._q.get_nowait()
        except queue.Empty:
            self.after(80, self._poll_queue)
            return
        self._busy = False
        try:
            self.ocr_btn.configure(state="normal", text="识别文字 OCR")
        except tk.TclError:
            pass
        if err:
            self._set_status(err, "#fca5a5")
        else:
            self.result.delete("1.0", "end")
            self.result.insert("1.0", text or "（没有识别到文字）")
            self._set_status(f"识别完成：{len(text.splitlines()) if text else 0} 行，可「复制文字」或继续框选")
        self.after(80, self._poll_queue)

    def _copy_text(self) -> None:
        text = self.result.get("1.0", "end-1c").strip()
        if not text:
            self._set_status("还没有识别结果：先点「识别文字 OCR」", "#fca5a5")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self._set_status(f"已复制 {len(text)} 个字符到剪贴板")
        except tk.TclError:
            pass

    def _save_image(self) -> None:
        try:
            out = _output_dir("PhoneMirror截帧") / f"停格_{datetime.now():%Y%m%d_%H%M%S}.png"
            self._src.save(out, "PNG")
            self._set_status(f"已保存：{out}")
            self.app._log(f"时空停格镜：已存图 {out}")
        except Exception as exc:
            self._set_status(f"保存失败：{exc}", "#fca5a5")

    def _close(self) -> None:
        self._alive = False
        try:
            self.destroy()
        except tk.TclError:
            pass


# ====================================================================== ⑤ 手机义眼
class ScannerDialog(tk.Toplevel):
    """手机义眼：手机相机对准纸张 → 抓帧 → 自动裁边增强 → OCR → 导出 PDF。"""

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("手机义眼 · 把手机当扫描仪")
        self.configure(bg=BG)
        self.geometry("1120x820")
        self.minsize(900, 640)
        self.pages: list[Image.Image] = []
        self.texts: list[str] = []
        self._photo: ImageTk.PhotoImage | None = None
        self._preview_src: Image.Image | None = None
        self._q: queue.Queue = queue.Queue()
        self._busy = False
        self._alive = True

        outer = tk.Frame(self, bg=BG)
        outer.pack(fill="both", expand=True, padx=10, pady=10)
        side = tk.Frame(outer, width=330, bg=PANEL)
        side.pack(side="right", fill="y", padx=(10, 0))
        side.pack_propagate(False)
        self.canvas = tk.Canvas(outer, bg="#000000", highlightthickness=1, highlightbackground=EDGE)
        self.canvas.pack(side="left", fill="both", expand=True)

        tk.Label(side, text="手机义眼", bg=PANEL, fg=TEAL, font=("Microsoft YaHei UI", 15, "bold"), anchor="w").pack(fill="x", padx=14, pady=(14, 2))
        tk.Label(
            side,
            text="先在手机上打开「相机」，把纸质文件/表格/收据对准镜头\n然后点下面按钮，一页一页抓下来。",
            bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 9), justify="left", anchor="w",
        ).pack(fill="x", padx=14, pady=(0, 10))

        self.scan_btn = _dark_button(side, "抓取并扫描这一页", self._scan)
        self.scan_btn.configure(bg="#0e7490", activebackground="#0891b2", font=("Microsoft YaHei UI", 10, "bold"))
        self.scan_btn.pack(fill="x", padx=14, pady=(0, 8))
        row = tk.Frame(side, bg=PANEL)
        row.pack(fill="x", padx=14, pady=(0, 6))
        _dark_button(row, "导出 PDF", self._export_pdf).pack(side="left", fill="x", expand=True)
        _dark_button(row, "复制全部文字", self._copy_all).pack(side="left", fill="x", expand=True, padx=(6, 0))
        row2 = tk.Frame(side, bg=PANEL)
        row2.pack(fill="x", padx=14, pady=(0, 8))
        _dark_button(row2, "保存本页图片", self._save_page).pack(side="left", fill="x", expand=True)
        _dark_button(row2, "清空重扫", self._clear).pack(side="left", fill="x", expand=True, padx=(6, 0))

        self.result = tk.Text(
            side, height=18, bg="#06101c", fg="#dbeafe", insertbackground="#ffffff",
            relief="flat", wrap="word", font=("Microsoft YaHei UI", 9), padx=8, pady=6,
        )
        self.result.pack(fill="both", expand=True, padx=14, pady=(0, 8))
        self.status = tk.Label(side, text="还没有扫描页面", bg=PANEL, fg=SKY, wraplength=300, justify="left", anchor="w", font=("Microsoft YaHei UI", 9))
        self.status.pack(fill="x", padx=14, pady=(0, 6))
        tk.Label(side, text="离线 OCR：图片不会上传；自动裁边依赖 OpenCV", bg=PANEL, fg="#64748b", anchor="w", font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=14, pady=(0, 10))

        self.canvas.bind("<Configure>", lambda _e: self._draw_preview())
        self.bind("<Escape>", lambda _e: self._close())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(80, self._poll_queue)
        self.focus_force()

    def _set_status(self, text: str, color: str = SKY) -> None:
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def _draw_preview(self) -> None:
        if not self._alive:
            return
        try:
            cw = max(self.canvas.winfo_width(), 60)
            ch = max(self.canvas.winfo_height(), 60)
            if self._preview_src is None:
                self.canvas.delete("all")
                self.canvas.create_text(cw // 2, ch // 2 - 12, text="手机义眼待命中", fill=SKY, font=("Microsoft YaHei UI", 16, "bold"))
                self.canvas.create_text(cw // 2, ch // 2 + 24, text="手机上打开相机对准纸张 → 点右侧「抓取并扫描这一页」", fill=MUTED, font=("Microsoft YaHei UI", 9))
                return
            img = self._preview_src
            scale = min(cw / max(img.width, 1), ch / max(img.height, 1))
            dw, dh = max(1, int(img.width * scale)), max(1, int(img.height * scale))
            ox, oy = (cw - dw) // 2, (ch - dh) // 2
            view = img.resize((dw, dh), Image.Resampling.LANCZOS)
            self._photo = ImageTk.PhotoImage(view)
            self.canvas.delete("all")
            self.canvas.create_image(ox, oy, anchor="nw", image=self._photo)
        except tk.TclError:
            pass

    def _scan(self) -> None:
        if self._busy:
            return
        serial = self.app.serial
        if not serial:
            self._set_status("请先连接手机", "#fca5a5")
            return
        snapshot = self.app.phone_image.copy() if self.app.phone_image is not None else None
        self._busy = True
        try:
            self.scan_btn.configure(state="disabled", text="扫描中：抓帧 → 裁边 → OCR…")
        except tk.TclError:
            pass
        self._set_status("正在处理：抓取画面 → 自动裁边增强 → 离线 OCR…")
        controller = self.app.controller

        def work():
            try:
                raw = snapshot if snapshot is not None else controller.screenshot(serial)
                processed = vision_tools.enhance_document(raw)
                text, err = vision_tools.ocr_text(processed)
                self._q.put((processed, text, err))
            except Exception as exc:
                self._q.put((None, "", str(exc)))

        threading.Thread(target=work, daemon=True).start()

    def _poll_queue(self) -> None:
        if not self._alive:
            return
        try:
            processed, text, err = self._q.get_nowait()
        except queue.Empty:
            self.after(80, self._poll_queue)
            return
        self._busy = False
        try:
            self.scan_btn.configure(state="normal", text="抓取并扫描这一页")
        except tk.TclError:
            pass
        if err:
            self._set_status(err, "#fca5a5")
            self.after(80, self._poll_queue)
            return
        self.pages.append(processed)
        self.texts.append(text)
        self._preview_src = processed
        self._draw_preview()
        self.result.delete("1.0", "end")
        self.result.insert("1.0", f"—— 第 {len(self.pages)} 页 ——\n{text or '（这一页没有识别到文字）'}")
        lines = len(text.splitlines()) if text else 0
        self._set_status(f"第 {len(self.pages)} 页已加入 · 识别 {lines} 行 · 可继续扫下一页，或导出 PDF")
        self.app._log(f"手机义眼：第 {len(self.pages)} 页扫描完成，识别 {lines} 行")
        self.after(80, self._poll_queue)

    def _all_text(self) -> str:
        blocks = []
        for index, text in enumerate(self.texts, 1):
            blocks.append(f"—— 第 {index} 页 ——\n{text or '（无文字）'}")
        return "\n\n".join(blocks)

    def _copy_all(self) -> None:
        text = self._all_text().strip()
        if not text:
            self._set_status("还没有可复制的文字：先扫描一页", "#fca5a5")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.update_idletasks()
            self._set_status(f"已复制全部 {len(self.pages)} 页文字到剪贴板")
        except tk.TclError:
            pass

    def _export_pdf(self) -> None:
        if not self.pages:
            self._set_status("还没有页面可导出：先扫描至少一页", "#fca5a5")
            return
        try:
            out = _output_dir("PhoneMirror扫描件") / f"扫描_{datetime.now():%Y%m%d_%H%M%S}.pdf"
            first, rest = self.pages[0], self.pages[1:]
            if rest:
                first.save(out, "PDF", save_all=True, append_images=rest, resolution=150.0)
            else:
                first.save(out, "PDF", resolution=150.0)
            text_path = out.with_suffix(".txt")
            text_path.write_text(self._all_text(), encoding="utf-8")
            self._set_status(f"已导出 PDF（{len(self.pages)} 页）：{out}")
            self.app._log(f"手机义眼：已导出 {out}（{len(self.pages)} 页）")
        except Exception as exc:
            self._set_status(f"导出失败：{exc}", "#fca5a5")

    def _save_page(self) -> None:
        if not self.pages:
            self._set_status("还没有页面可保存", "#fca5a5")
            return
        try:
            out = _output_dir("PhoneMirror扫描件") / f"扫描页{len(self.pages)}_{datetime.now():%Y%m%d_%H%M%S}.png"
            self.pages[-1].save(out, "PNG")
            self._set_status(f"已保存本页图片：{out}")
        except Exception as exc:
            self._set_status(f"保存失败：{exc}", "#fca5a5")

    def _clear(self) -> None:
        self.pages = []
        self.texts = []
        self._preview_src = None
        self.result.delete("1.0", "end")
        self._draw_preview()
        self._set_status("已清空，重新开始扫描")

    def _close(self) -> None:
        self._alive = False
        try:
            self.destroy()
        except tk.TclError:
            pass


# ====================================================================== ① 指令代驾
APP_PACKAGES = {
    "微信": "com.tencent.mm",
    "钉钉": "com.alibaba.android.rimet",
    "设置": "com.android.settings",
    "相机": "com.sec.android.app.camera",
    "相册": "com.sec.android.gallery3d",
    "图库": "com.sec.android.gallery3d",
    "计算器": "com.sec.android.app.popupcalculator",
    "日历": "com.samsung.android.calendar",
    "时钟": "com.sec.android.app.clockpackage",
    "短信": "com.samsung.android.messaging",
    "信息": "com.samsung.android.messaging",
    "电话": "com.samsung.android.dialer",
    "浏览器": "com.android.chrome",
    "chrome": "com.android.chrome",
    "chrome浏览器": "com.android.chrome",
    "抖音": "com.ss.android.ugc.aweme",
    "支付宝": "com.eg.android.AlipayGphone",
    "qq": "com.tencent.mobileqq",
    "小红书": "com.xingin.xhs",
    "b站": "tv.danmaku.bili",
    "哔哩哔哩": "tv.danmaku.bili",
    "淘宝": "com.taobao.taobao",
    "京东": "com.jingdong.app.mall",
    "美团": "com.sankuai.meituan",
}

RISKY_WORDS = (
    "发送", "删除", "支付", "付款", "转账", "确认支付", "确认", "确定", "提交",
    "购买", "下单", "结算", "解除", "注销", "清空", "退出群", "拉黑", "举报",
    "撤回", "同意并", "立即开通", "升级",
)

_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_commands(text: str) -> tuple[list[dict], list[str]]:
    """把自然指令串解析成步骤列表。支持箭头/中文分号/换行分隔。"""
    raw = re.sub(r"\s*(?:→|->|=>)\s*", "\n", text or "")
    raw = re.sub(r"[；;]", "\n", raw)
    steps: list[dict] = []
    errors: list[str] = []
    for index, line in enumerate(raw.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^(?:打开|启动|打开应用|open|launch)\s*[:：]?\s*(.+)$", s, re.I)
        if m:
            steps.append({"op": "open", "arg": m.group(1).strip(), "label": s})
            continue
        m = re.match(r"^(?:点击|点一下|点|按一下|tap)\s*[:：]?\s*(.+)$", s, re.I)
        if m:
            steps.append({"op": "tap", "arg": m.group(1).strip(), "label": s})
            continue
        m = re.match(r"^(?:输入|打字|填|type)\s*[:：]?\s*(.+)$", s, re.I)
        if m:
            steps.append({"op": "text", "arg": m.group(1).strip(), "label": s})
            continue
        m = re.match(r"^(?:等待|等|wait)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:秒|s)?$", s, re.I)
        if m:
            steps.append({"op": "wait", "arg": float(m.group(1)), "label": s})
            continue
        if re.match(r"^(?:返回|back)$", s, re.I):
            steps.append({"op": "back", "label": "返回"})
            continue
        if re.match(r"^(?:回桌面|桌面|主页|home)$", s, re.I):
            steps.append({"op": "home", "label": "回桌面"})
            continue
        if s in ("上滑", "下滑", "左滑", "右滑"):
            steps.append({"op": "swipe", "arg": s[0], "label": s})
            continue
        if re.match(r"^(?:截图|截屏|screenshot)$", s, re.I):
            steps.append({"op": "shot", "label": "截屏"})
            continue
        errors.append(f"第 {index} 行看不懂：{s}")
    return steps, errors


def _looks_risky(step: dict) -> bool:
    if step.get("op") != "tap":
        return False
    target = step.get("arg", "")
    return any(word in target for word in RISKY_WORDS)


class AutopilotDialog(tk.Toplevel):
    """AI 代驾（半自动）：把「转到哪一步」交给指令，把「发送/支付」这类高危动作留给人确认。"""

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("AI 代驾 · 指令代驾（半自动）")
        self.configure(bg=PANEL)
        self.geometry("660x600")
        self.minsize(600, 520)
        self.steps: list[dict] = []
        self.states: list[str] = []
        self.idx = 0
        self.running = False
        self.awaiting = False
        self._after_id = None

        pad = tk.Frame(self, bg=PANEL)
        pad.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(pad, text="AI 代驾 · 指令代驾", bg=PANEL, fg=TEAL, font=("Microsoft YaHei UI", 15, "bold"), anchor="w").pack(fill="x")
        tk.Label(
            pad,
            text="每行一步，或用 → 分隔。支持：打开 应用 / 点 文字 / 输入 文字 / 返回 / 回桌面 / 上滑 下滑 左滑 右滑 / 等待 秒\n"
                 "规则：点「发送 / 删除 / 支付 / 确认」这类高危步骤会停下来等你按 Enter，绝不自动发出去；Ctrl+Alt+S 随时接管。",
            bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 9), justify="left", anchor="w", wraplength=630,
        ).pack(fill="x", pady=(4, 8))

        self.input = tk.Text(
            pad, height=5, bg="#06101c", fg=TXT, insertbackground="#ffffff", relief="flat",
            font=("Microsoft YaHei UI", 10), padx=8, pady=6, wrap="word",
        )
        self.input.pack(fill="x")
        self.input.insert("1.0", "打开 设置\n点 电池")

        presets = tk.Frame(pad, bg=PANEL)
        presets.pack(fill="x", pady=(5, 8))
        tk.Label(presets, text="填入示例：", bg=PANEL, fg=MUTED, font=("Microsoft YaHei UI", 8)).pack(side="left")
        _dark_button(presets, "设置", lambda: self._preset("打开 设置\n点 电池")).pack(side="left", padx=(4, 0))
        _dark_button(presets, "微信（半自动）", lambda: self._preset(
            "打开 微信\n点 搜索\n输入 文件传输助手\n点 文件传输助手\n输入 你好，这是电脑代驾\n点 发送"
        )).pack(side="left", padx=(4, 0))
        tk.Label(presets, text="文字要按屏幕上原样写", bg=PANEL, fg="#64748b", font=("Microsoft YaHei UI", 8)).pack(side="right")

        btn_row = tk.Frame(pad, bg=PANEL)
        btn_row.pack(fill="x", pady=(0, 8))
        _dark_button(btn_row, "生成步骤", self._parse_ui).pack(side="left")
        self.start_btn = _dark_button(btn_row, "开始代驾", self._start)
        self.start_btn.configure(bg="#0e7490", activebackground="#0891b2", font=("Microsoft YaHei UI", 9, "bold"))
        self.start_btn.pack(side="left", padx=(6, 0))
        self.confirm_btn = _dark_button(btn_row, "确认执行（Enter）", self._confirm)
        self.confirm_btn.configure(state="disabled")
        self.confirm_btn.pack(side="left", padx=(6, 0))
        self.stop_btn = _dark_button(btn_row, "紧急接管（Esc）", self._emergency)
        self.stop_btn.configure(bg="#7f1d1d", activebackground="#991b1b")
        self.stop_btn.pack(side="right")

        self.listbox = tk.Listbox(
            pad, height=10, bg="#06101c", fg=TXT, selectbackground="#155e75", relief="flat",
            font=("Consolas", 10), highlightthickness=0, activestyle="none",
        )
        self.listbox.pack(fill="both", expand=True)
        self.status = tk.Label(pad, text="先在输入框写指令，再点「生成步骤」", bg=PANEL, fg=SKY, anchor="w", justify="left", wraplength=630, font=("Microsoft YaHei UI", 9))
        self.status.pack(fill="x", pady=(8, 2))
        tk.Label(pad, text="提示：代驾只负责「开对页面、点对按钮、打好字」；带风险的按钮永远由你亲手按。", bg=PANEL, fg="#64748b", font=("Microsoft YaHei UI", 8), anchor="w").pack(fill="x")

        self.bind("<Return>", self._enter_pressed)
        self.bind("<Escape>", lambda _e: self._emergency())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self._render_list()
        self.focus_force()

    # ---------------------------------------------------------------- UI
    def _preset(self, text: str) -> None:
        if self.running or self.awaiting:
            return
        self.input.delete("1.0", "end")
        self.input.insert("1.0", text)
        self._set_status("示例已填入。可自行改成你要的页面文字；点「生成步骤」或直接「开始代驾」")

    def _set_status(self, text: str, color: str = SKY) -> None:
        try:
            self.status.configure(text=text, fg=color)
        except tk.TclError:
            pass

    def _render_list(self) -> None:
        try:
            self.listbox.delete(0, "end")
            marks = {"run": "▶", "ok": "✓", "err": "✗", "wait": "⏸"}
            for index, step in enumerate(self.steps):
                mark = marks.get(self.states[index] if index < len(self.states) else "", "·")
                suffix = "   ← 需要你确认" if (self.states[index] == "wait" if index < len(self.states) else False) else ""
                self.listbox.insert("end", f" {mark}  {index + 1}. {step['label']}{suffix}")
        except tk.TclError:
            pass

    def _update_buttons(self) -> None:
        try:
            if self.running or self.awaiting:
                self.start_btn.configure(state="disabled")
            else:
                self.start_btn.configure(state="normal")
            if self.awaiting:
                self.confirm_btn.configure(state="normal")
                self.confirm_btn.focus_set()
            else:
                self.confirm_btn.configure(state="disabled")
        except tk.TclError:
            pass

    def _parse_ui(self) -> bool:
        steps, errors = parse_commands(self.input.get("1.0", "end-1c"))
        if errors:
            self._set_status("；".join(errors[:3]), "#fca5a5")
            return False
        if not steps:
            self._set_status("还没有指令：先写至少一步，比如「打开 设置」", "#fca5a5")
            return False
        self.steps = steps
        self.states = [""] * len(steps)
        self.idx = 0
        self.running = False
        self.awaiting = False
        self._render_list()
        self._set_status(f"已生成 {len(steps)} 步，点「开始代驾」执行")
        return True

    # ---------------------------------------------------------------- 流程
    def _start(self) -> None:
        if self.running or self.awaiting:
            return
        if not self.app.serial:
            self._set_status("请先连接手机", "#fca5a5")
            return
        if self.app.locked:
            self._set_status("手机正在锁屏：先用「一键解锁 + 打开钉钉」或手动解锁，再开始代驾", "#fca5a5")
            return
        if not self._parse_ui():
            return
        self.running = True
        self.idx = 0
        self._render_list()
        self._update_buttons()
        self._set_status("代驾已启动：Ctrl+Alt+S 随时接管；高危步骤会自动停下来等你确认")
        self.app._log(f"AI 代驾：开始，共 {len(self.steps)} 步")
        self.after(150, self._run_next)

    def _run_next(self) -> None:
        if not self.running:
            return
        if self.idx >= len(self.steps):
            self.running = False
            self.awaiting = False
            self._update_buttons()
            self._set_status(f"代驾完成：{len(self.steps)} 步全部执行完")
            self.app._log(f"AI 代驾：完成 {len(self.steps)} 步")
            return
        step = self.steps[self.idx]
        if _looks_risky(step) and not step.get("_confirmed"):
            self.awaiting = True
            self.states[self.idx] = "wait"
            self._render_list()
            self._update_buttons()
            self._set_status(
                f"⏸ 高危步骤 {self.idx + 1}/{len(self.steps)}：{step['label']} —— 按 Enter 或点「确认执行」才继续；Esc 取消",
                "#fbbf24",
            )
            self.app._log(f"AI 代驾：停在「{step['arg']}」前，等待人工确认")
            return
        self.awaiting = False
        step.pop("_confirmed", None)
        self.states[self.idx] = "run"
        self._render_list()
        self._update_buttons()
        self._set_status(f"执行 {self.idx + 1}/{len(self.steps)}：{step['label']}")
        self.update_idletasks()

        if step["op"] == "wait":
            self.states[self.idx] = "ok"
            self._render_list()
            self.idx += 1
            delay = int(max(0.2, min(30.0, float(step["arg"]))) * 1000)
            self._after_id = self.after(delay, self._run_next)
            return

        ok, message = self._execute(step)
        if not ok:
            self.states[self.idx] = "err"
            self.running = False
            self.awaiting = False
            self._render_list()
            self._update_buttons()
            self._set_status(f"第 {self.idx + 1} 步失败：{message}", "#fca5a5")
            self.app._log(f"AI 代驾：第 {self.idx + 1} 步失败——{message}")
            return
        self.states[self.idx] = "ok"
        self.idx += 1
        self._render_list()
        delay = 650 + random.randint(0, 650)
        self._after_id = self.after(delay, self._run_next)

    def _enter_pressed(self, _event=None) -> str:
        if self.awaiting:
            self._confirm()
            return "break"
        if not self.running and self.focus_get() is not self.input:
            self._start()
            return "break"
        return ""

    def _confirm(self) -> None:
        if not self.running or not self.awaiting or self.idx >= len(self.steps):
            return
        self.awaiting = False
        self.steps[self.idx]["_confirmed"] = True
        self._update_buttons()
        self._set_status(f"已确认第 {self.idx + 1} 步，继续…")
        self._after_id = self.after(120, self._run_next)

    def emergency_stop(self, reason: str = "紧急接管") -> bool:
        was = self.running or self.awaiting
        self.running = False
        self.awaiting = False
        if self._after_id is not None:
            try:
                self.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None
        self._update_buttons()
        if was:
            self._set_status(f"已停止（{reason}）：第 {min(self.idx + 1, max(len(self.steps), 1))} 步之前交还给你")
            self.app._log(f"AI 代驾：已停止（{reason}）")
        return was

    def _emergency(self) -> None:
        self.emergency_stop("紧急接管")

    def _close(self) -> None:
        self.emergency_stop("关闭窗口")
        try:
            self.destroy()
        except tk.TclError:
            pass

    # ---------------------------------------------------------------- 执行单步
    def _execute(self, step: dict) -> tuple[bool, str]:
        controller = self.app.controller
        serial = self.app.serial
        if not serial:
            return False, "没有连接手机"
        op = step["op"]
        arg = step.get("arg", "")
        try:
            if op == "open":
                name = str(arg).strip()
                package = APP_PACKAGES.get(name.lower()) or APP_PACKAGES.get(name)
                if not package and re.fullmatch(r"[A-Za-z0-9_.]+", name) and "." in name:
                    package = name
                if not package:
                    return False, f"不认识的应用「{name}」；可改写成包名（例如 com.android.settings）"
                focused = controller.launch_app(serial, package)
                if not focused.startswith(package + "/"):
                    return False, f"已尝试打开 {name}，但前台是 {focused or '未知页面'}（可能被弹窗挡住）"
                self.app._log(f"代驾：已打开「{name}」")
                return True, ""
            if op == "tap":
                node = self._find_ui_node(serial, str(arg))
                if not node:
                    return False, f"当前屏幕上找不到「{arg}」（确认页面已打开、文字和屏幕上一致）"
                controller.tap(serial, node["x"], node["y"])
                self.app._log(f"代驾：点击「{arg}」→ ({node['x']}, {node['y']})")
                try:
                    self.app._agent_point(node["x"], node["y"])
                except Exception:
                    pass
                return True, ""
            if op == "text":
                controller.type_text(serial, str(arg))
                self.app._log(f"代驾：已输入 {len(str(arg))} 个字")
                return True, ""
            if op == "back":
                controller.keyevent(serial, "BACK")
                return True, ""
            if op == "home":
                controller.keyevent(serial, "HOME")
                return True, ""
            if op == "swipe":
                width, height = self.app.phone_size
                if not (width and height):
                    width, height = controller.screen_size(serial)
                cx, cy = width // 2, height // 2
                dx, dy = width // 4, height // 4
                if arg == "上":
                    controller.swipe(serial, cx, cy + dy, cx, cy - dy, 320)
                elif arg == "下":
                    controller.swipe(serial, cx, cy - dy, cx, cy + dy, 320)
                elif arg == "左":
                    controller.swipe(serial, cx + dx, cy, cx - dx, cy, 320)
                else:
                    controller.swipe(serial, cx - dx, cy, cx + dx, cy, 320)
                return True, ""
            if op == "shot":
                out = _output_dir("PhoneMirror截帧") / f"代驾截屏_{datetime.now():%Y%m%d_%H%M%S}.png"
                controller.save_screenshot(serial, out)
                self.app._log(f"代驾：已截屏 {out}")
                return True, ""
            return False, "未知步骤"
        except ADBError as exc:
            return False, str(exc)
        except Exception as exc:
            return False, f"异常：{exc}"

    def _find_ui_node(self, serial: str, target: str) -> dict | None:
        try:
            dump = self.app.controller.shell(
                serial,
                "uiautomator dump /data/local/tmp/pm_ap.xml >/dev/null 2>&1; cat /data/local/tmp/pm_ap.xml",
                timeout=25,
            )
        except ADBError:
            return None
        return find_ui_node_in_dump(dump, target)


_BOUNDS_RE2 = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def find_ui_node_in_dump(dump: str, target: str, exclude: tuple[str, ...] = ()) -> dict | None:
    """在 uiautomator XML 里按文字/content-desc 找可点节点。

    优先级：文字完全相等 > 以目标开头 > 包含目标；同级取面积最小（最像按钮）。
    exclude 用来排除「考勤打卡记录」「工作台设置」这类误命中。
    """
    start = dump.find("<")
    if start < 0:
        return None
    try:
        root = ET.fromstring(dump[start:])
    except ET.ParseError:
        return None
    best = None
    best_key = (99, 10 ** 18)

    def parse_bounds(text: str):
        match = _BOUNDS_RE2.search(text or "")
        if not match:
            return None
        left, top, right, bottom = (int(v) for v in match.groups())
        if right <= left or bottom <= top:
            return None
        return left, top, right, bottom

    def walk(node, clickable_rect):
        nonlocal best, best_key
        bounds = parse_bounds(node.attrib.get("bounds", ""))
        if bounds and node.attrib.get("clickable") == "true":
            clickable_rect = bounds
        for label in ((node.attrib.get("text") or "").strip(), (node.attrib.get("content-desc") or "").strip()):
            if not label or any(ex in label for ex in exclude):
                continue
            if label == target:
                score = 0
            elif label.startswith(target):
                score = 1
            elif target in label:
                score = 2
            else:
                continue
            rect = clickable_rect or bounds
            if not rect:
                continue
            width, height = rect[2] - rect[0], rect[3] - rect[1]
            if width <= 0 or height <= 0:
                continue
            key = (score, width * height)
            if key < best_key:
                best_key = key
                best = {"x": (rect[0] + rect[2]) // 2, "y": (rect[1] + rect[3]) // 2, "bounds": rect}
        for child in list(node):
            walk(child, clickable_rect)

    walk(root, None)
    return best
