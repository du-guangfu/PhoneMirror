# -*- coding: utf-8 -*-
"""PhoneMind · 副脑：让 PhoneMirror 从「一堆工具按钮」变成会看、会说、会动手的副脑。

组成：
  - parse_intent / BrainEngine：自然语言 → 意图 → 调 ADB / 本机能力；
    后台循环负责「盯梢」（OCR 盯屏幕关键词）与「通知警觉」（验证码自动进剪贴板并播报）。
  - BrainWindow：全息指挥中心 HUD（动态“核心”、场景感知、对话记录、指令条、快捷胶囊）。
  - Speaker：Windows SAPI 中文语音播报（pywin32，可选；缺库/缺语音自动静默）。
  - 安全闸：点击「发送/支付/删除/确认…」等高危按钮前必须人工确认（回复“确认”或点按钮）。
"""
from __future__ import annotations

import math
import queue
import re
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import tkinter as tk

from PIL import Image, ImageTk

import lab_features as lf

try:
    from adb_controller import ADBError
except Exception:  # pragma: no cover - 仅供脱离 ADB 的纯逻辑测试
    class ADBError(Exception):
        pass

try:
    import vision_tools
except Exception:  # pragma: no cover
    vision_tools = None

_OCR_LOCK = threading.Lock()

# 常用 App：优先用 lab_features 里那份，再补几个副脑常用的
_APPS: dict[str, str] = dict(lf.APP_PACKAGES)
_APPS.update(
    {
        "高德": "com.autonavi.minimap",
        "高德地图": "com.autonavi.minimap",
        "地图": "com.autonavi.minimap",
        "微博": "com.sina.weibo",
        "快手": "com.smile.gifmaker",
        "WPS": "cn.wps.moffice_eng",
        "word": "cn.wps.moffice_eng",
        "文件管理": "com.sec.android.app.myfiles",
        "我的文件": "com.sec.android.app.myfiles",
        "录音机": "com.sec.android.app.voicenote",
        "便签": "com.samsung.android.app.notes",
        "天气": "com.sec.android.daemonapp",
        "应用商店": "com.sec.android.app.samsungapps",
        "三星应用商店": "com.sec.android.app.samsungapps",
    }
)
_APPS_LC = {k.lower(): v for k, v in _APPS.items()}

_CONFIRM_WORDS = {"确认", "确定", "执行", "好的", "好", "可以", "继续", "是", "对", "yes", "y", "ok"}
_CANCEL_WORDS = {"取消", "算了", "不用了", "没事了", "不要了", "不", "no", "n", "别"}
_QUOTE_RE = re.compile(r"[『「\"'“]([^』」\"'”]{1,20})[』」\"'”]")


# ---------------------------------------------------------------- 语言理解
def _normalize(text: str) -> str:
    s = (text or "").strip().replace("\u3000", " ")
    return re.sub(r"^[\s,，。]+|[\s,，。!！?？~～]+$", "", s)


def _core(text: str) -> str:
    s = _normalize(text)
    for _ in range(2):
        s2 = re.sub(r"^(?:请|麻烦|能不能|可不可以|可以|帮我|给我|替我|你)+", "", s).strip()
        if s2 == s:
            break
        s = s2
    return s


def _extract_keyword(text: str) -> str:
    text = (text or "").strip()
    quoted = _QUOTE_RE.findall(text)
    if quoted:
        return quoted[0].strip()[:16]
    s = text
    s = re.sub(r"^(?:屏幕|手机|页面|界面)(?:上|里)?(?:的)?", "", s)
    s = re.sub(r"^(?:如果|要是|当|一旦|看到|出现|显示|有)+(?:屏幕|手机|页面|界面)?(?:上|里)?(?:的)?", "", s)
    s = re.split(r"(?:出现|显示|如果|要是|一旦|就|的时候|时|提醒|叫|告诉|通知|马上|立刻)", s)[0]
    s = s.strip(" ，,。.、：:的「」『』\"'“”")
    s = re.sub(r"^(?:的|字样|文字|这几个字|那个词)", "", s).strip("的 ")
    return s[:16]


_LOOKUP_TRAIL = r"(?:一下吧|一下|吧|呗|看看|看一下|用一下|用用|应用|软件|app|页面|界面)"


def _lookup_app(name: str) -> str:
    name = re.sub(_LOOKUP_TRAIL + "$", "", name.strip(), flags=re.I).strip("“”\"'「」『』 ")
    return _APPS.get(name) or _APPS_LC.get(name.lower()) or ""


def parse_intent(raw: str) -> tuple[str, str]:
    """把一句中文拆成 (意图, 参数)。纯函数，便于测试。"""
    raw = _normalize(raw)
    core = _core(raw)
    low = core.lower()
    raw_low = raw.lower()

    if raw in {"你好", "您好", "嗨", "哈喽", "hello", "hi", "在吗", "在不在", "在么", "早上好", "上午好", "下午好", "晚上好", "早", "你早"} or re.fullmatch(r"[你您]?在吗[？?]?", raw_low):
        return "greet", ""
    if raw in _CONFIRM_WORDS or (core in _CONFIRM_WORDS and not re.search(r"[你您]", raw)):
        return "confirm", ""
    if raw in _CANCEL_WORDS or (core in _CANCEL_WORDS and not re.search(r"[你您]", raw)):
        return "cancel", ""
    if not core:
        return "help", ""
    # 身份/帮助要在「你/请/帮我」被剥掉之前判断，否则「你是谁」会变成「是谁」
    if (
        low in {"帮助", "help", "你能做什么", "你会什么", "你会做什么", "你会干什么", "你会干啥", "怎么用", "你是谁", "自我介绍", "功能", "功能列表"}
        or re.search(r"(你是谁|你叫什么|你能做什么|你能干嘛|你能干啥|你会(?:做|干)?(?:什么|啥)|你有哪些功能|(?:有啥|有什么|有哪些)功能|有啥用|怎么用你|自我介绍|使用说明)", raw)
        or re.search(r"(你能做什么|你会(?:做|干)?(?:什么|啥)|怎么用)", core)
    ):
        return "help", ""

    if re.search(r"(别盯了|不用盯了|停止盯|取消盯|结束盯|不盯了|别看了)", core):
        return "watch_stop", ""

    m = re.match(r"^(?:盯着|盯住|盯一下|盯|留意|监控|关注)(.*)$", core)
    if m:
        rest = m.group(1).strip()
        return ("watch", _extract_keyword(rest)) if rest else ("watch", "")
    if re.search(r"(提醒我|叫我|告诉我|通知我|喊我)", core) and re.search(r"(出现|看到|显示|变成)", core):
        return "watch", _extract_keyword(raw)

    # 亮屏 / 解锁：
    # 「点 亮屏幕」「点亮屏幕」「帮我解锁」都要认出来，不能落到「点文字」或「听不懂」
    if re.fullmatch(r"(?:帮我|请)?(?:把)?(?:屏幕)?(?:亮屏|亮屏幕|点亮|点亮屏幕|唤醒|唤醒屏幕|开屏幕|亮一下|亮一下屏幕|打开屏幕|弄亮|弄亮屏幕)", core) or re.search(
        r"(亮屏|点亮屏幕|唤醒屏幕|把屏幕点亮|屏幕点亮|屏幕亮起来|开一下屏幕)", core
    ):
        return "wake", ""
    if re.fullmatch(r"(?:帮我|请)?(?:把手机)?(?:解锁|解开锁|开锁|解个锁|解开屏幕锁|解除锁屏|解锁一下|解锁屏幕)", core) or (
        re.search(r"(解锁|解开锁|开锁)", core) and not re.search(r"(打开|启动|微信|钉钉|抖音|应用)", core)
    ):
        return "unlock", ""

    # 「点 / 点击 / 按」开头的先按点击解析，避免「点 电池」「点 通知」被后面的关键词抢走
    m = re.match(r"^(?:点击|点一下|点(?!开)|按一下|按|戳一下|戳)(.+)$", core)
    if m:
        target = re.sub(r"(?:那个按钮|按钮|那个|一下|吧|的位置|位置)$", "", m.group(1).strip(), flags=re.I)
        target = target.strip("“”\"'「」『』 ")
        if target:
            return "tap", target

    if re.search(r"(验证码|校验码|动态码)", core) and not re.search(r"(盯着|出现|提醒我)", core):
        return "code", ""

    if re.search(r"(复制|拷贝).*(屏幕|画面|当前页)|(屏幕|画面|当前页).*(复制|拷贝)", core):
        return "copy_screen", ""
    m = re.match(r"^复制[\s：:]*(.+)$", core)
    if m:
        return "clipboard", m.group(1).strip()
    m = re.match(r"^把(.+?)(?:复制|拷|放)(?:到|进)?(?:电脑)?剪贴板$", core)
    if m:
        return "clipboard", m.group(1).strip("“”\"'「」 ")

    if re.search(r"(通知|谁找我|谁给我发(?:消息|信息)|有什么消息|未读消息|新消息)", core) and not re.search(
        r"(打开|启动|进入|关掉|关闭)", core
    ):
        return "notifications", ""
    if re.search(r"(电量|电池|还有多少电)", core):
        return "battery", ""
    if re.search(r"(现在几点|几点了|什么时间了?)", core):
        return "time", ""
    if re.search(
        r"(屏幕上?(?:是|有)?(?:什么|啥)|看看手机|看看屏幕|看(?:一下)?屏幕|看看现在|现在(?:是)?什么(?:页面|界面|应用|app)|读(?:一下|读)?屏|念一下屏幕|手机(?:现在)?显示(?:什么|啥))",
        core,
        re.I,
    ):
        return "scene", ""

    if core in {"隐身", "老板键", "隐藏", "藏起来", "躲起来", "隐藏窗口", "快隐身", "消失"} or re.search(
        r"(隐身|藏起来|隐藏窗口)", core
    ):
        return "boss_hide", ""
    if core in {"出来", "现身", "显示窗口", "恢复", "恢复窗口", "显示主窗口", "打开主窗口", "我回来了"}:
        return "boss_show", ""
    if re.search(r"(迷你|小窗)", core) and not re.search(r"(打开|启动)", core):
        return "mini", ""

    # 「帮我把微信打开」「去微信」也能认
    m = re.match(r"^把(.+?)(?:打开|启动|点开|开一下|弄出来)[：:\s]*$", core)
    if m:
        name = m.group(1).strip("“”\"'「」『』 ")
        if _lookup_app(name):
            return "open", name
    if core in _APPS or low in _APPS_LC:
        return "open", core
    m = re.match(r"^(?:打开|启动|开一下|开|进入|跳到|跳转到|切到|切换到|点开|去)(.+)$", core)
    if m:
        name = m.group(1).strip()
        for _ in range(2):
            name = re.sub(_LOOKUP_TRAIL + "$", "", name, flags=re.I).strip()
        name = name.strip("“”\"'「」『』 ")
        if name and _lookup_app(name):
            return "open", name
        if name and re.fullmatch(r"[A-Za-z0-9_.]+", name) and "." in name:
            return "open", name
        return "open_unknown", name

    if core in {"返回", "后退", "返回上一页", "返回一下", "回去", "back"}:
        return "back", ""
    if core in {"回桌面", "回到桌面", "主屏", "主桌面", "桌面", "主界面", "home"}:
        return "home", ""
    if re.search(r"(截屏|截图|截个屏|截一下屏)", core) and not re.search(r"(打开|看)", core):
        return "screenshot", ""
    if core in {"上滑", "向上滑", "往上滑"}:
        return "swipe", "上"
    if core in {"下滑", "向下滑", "往下滑"}:
        return "swipe", "下"
    if core in {"左滑", "向左滑"}:
        return "swipe", "左"
    if core in {"右滑", "向右滑"}:
        return "swipe", "右"

    m = re.match(r"^(?:输入|打字|打一段|键入|填|填入)[：:\s]*(.+)$", core)
    if m and m.group(1).strip():
        return "type", m.group(1).strip()
    m = re.match(r"^把(.+?)(?:输入|打|发|传|送)(?:到|进|给)?手机(?:上|里|的输入框)?$", core)
    if m and m.group(1).strip():
        return "type", m.group(1).strip()
    m = re.match(r"^(?:发给手机|发到手机|传到手机|打到手机|往手机(?:上|里)?(?:输入|打|发)?)[\s：:]*(.+)$", core)
    if m and m.group(1).strip():
        return "type", m.group(1).strip()

    return "unknown", core


def _risky_target(target: str) -> bool:
    return any(word in target for word in lf.RISKY_WORDS)


def _clean_for_speech(text: str) -> str:
    text = re.sub(r"[‍♂♀️✅⚠️⏰✦◈◎◉◈▸→←↑↓]", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    return text[:150]


def _fmt_lines(lines: list[str], limit: int = 5, width: int = 30) -> str:
    shown = []
    for index, line in enumerate(lines[:limit], 1):
        line = re.sub(r"\s+", " ", line).strip()
        if len(line) > width:
            line = line[: width - 1] + "…"
        shown.append(f"{index}) {line}")
    return "；".join(shown)


# ---------------------------------------------------------------- 语音播报
class Speaker:
    """后台线程调用 Windows SAPI 中文语音；没有 pywin32 / 语音包时自动静默。"""

    def __init__(self, enabled: bool = True):
        self.enabled = bool(enabled)
        self.q: queue.Queue = queue.Queue()
        self._voice = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _init_voice(self):
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        voice = win32com.client.Dispatch("SAPI.SpVoice")
        try:
            voices = voice.GetVoices()
            for index in range(voices.Count):
                item = voices.Item(index)
                desc = item.GetDescription()
                if "Huihui" in desc or "Chinese" in desc:
                    voice.Voice = item
                    break
        except Exception:
            pass
        try:
            voice.Rate = 1
        except Exception:
            pass
        self._voice = voice

    def _run(self):
        while True:
            text = self.q.get()
            if text is None:
                break
            if not self.enabled:
                continue
            try:
                if self._voice is None:
                    self._init_voice()
                clean = _clean_for_speech(text)
                if clean:
                    # SVSFlagsAsync(1) | SVSFPurgeBeforeSpeak(2)：只念最新一句，不排队
                    self._voice.Speak(clean, 1 | 2)
            except Exception:
                self._voice = None

    def say(self, text: str) -> None:
        if not self.enabled or not text:
            return
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self.q.put(text)

    def stop(self) -> None:
        self.enabled = False
        self.q.put(None)


# ---------------------------------------------------------------- 副脑引擎
class BrainEngine:
    """会看、会动手的副脑。所有对外可见的东西都通过 `self.out` 队列抛给界面主线程。"""

    def __init__(self, app, background: bool = True):
        self.app = app
        self.out: queue.Queue = queue.Queue()
        self._cmd_q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self.pending: dict | None = None
        self.watches: list[dict] = []
        self.last_scene: dict = {"app": "", "lines": [], "text": ""}
        self.current_app = ""
        settings = getattr(app, "settings", {}) or {}
        self.awake = bool(settings.get("brain_awake", True))
        self.window_visible = True
        self._seen_notifs: set[tuple] = set()
        self._seeded = False
        self._last_notif = 0.0
        self._last_sense = 0.0
        self._threads: list[threading.Thread] = []
        if background:
            for target in (self._command_loop, self._bg_loop):
                thread = threading.Thread(target=target, daemon=True)
                thread.start()
                self._threads.append(thread)

    # ---------------- 对外
    def emit(self, *item) -> None:
        self.out.put(item)

    def submit(self, text: str) -> None:
        text = _normalize(text)
        if not text:
            return
        self.emit("user", text)
        self.emit("state", "think")
        if self._threads:
            self._cmd_q.put(text)
        else:
            self.execute(text)

    def stop(self) -> None:
        self._stop.set()
        self._cmd_q.put(None)

    def set_visible(self, visible: bool) -> None:
        self.window_visible = visible
        self.emit("status", self.status())

    def status(self) -> dict:
        return {
            "app": "锁屏" if getattr(self.app, "locked", False) else (self.current_app or "等待感知"),
            "ocr_lines": len(self.last_scene.get("lines", [])),
            "watches": [w["keyword"] for w in self.watches],
            "pending": bool(self.pending),
        }

    def _serial(self) -> str:
        return str(getattr(self.app, "serial", "") or "")

    def _emit_reply(self, text: str, speak: bool = True) -> str:
        self.emit("assistant", text, speak)
        return text

    # ---------------- 后台线程
    def _command_loop(self) -> None:
        while not self._stop.is_set():
            text = self._cmd_q.get()
            if text is None or self._stop.is_set():
                break
            try:
                self.execute(text)
            except Exception as exc:
                self._emit_reply(f"刚才这一步出错了：{exc}", True)

    def _bg_loop(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            if self.watches:
                try:
                    self._watch_tick()
                except Exception:
                    pass
            self._stop.wait(0.3)
            if self._stop.is_set():
                break
            now = time.time()
            if now - self._last_notif >= 4.0:
                self._last_notif = now
                try:
                    self._notify_tick()
                except Exception:
                    pass
            if self.window_visible and now - self._last_sense >= 6.0:
                self._last_sense = now
                try:
                    self._sense_tick()
                except Exception:
                    pass

    def _sense_tick(self) -> None:
        serial = self._serial()
        if not serial or getattr(self.app, "link_down", False):
            return
        if getattr(self.app, "locked", False):
            self.emit("status", self.status())
            return
        try:
            focused = self.app.controller.foreground_component(serial)
        except Exception:
            return
        pkg = focused.split("/")[0] if focused else ""
        if pkg:
            self.current_app = lf.friendly_app(pkg)
        self.emit("status", self.status())

    def _notify_tick(self) -> None:
        serial = self._serial()
        if not serial or getattr(self.app, "link_down", False):
            return
        try:
            dump = self.app.controller.notification_dump(serial)
        except Exception:
            return
        items = lf.parse_notifications(dump)
        keys = [(it["pkg"], it["title"], it["text"]) for it in items]
        if not self._seeded:
            self._seen_notifs.update(keys)
            self._seeded = True
            return
        for item, key in zip(items, keys):
            if key in self._seen_notifs:
                continue
            self._seen_notifs.add(key)
            code = lf.extract_code(f"{item['title']} {item['text']}")
            if code:
                self.emit("clipboard", code)
                self.emit("alert", f"收到验证码 {code}，已放进电脑剪贴板。")
            else:
                self.emit("notify", item["app"], item["title"], item["text"])

    def _ocr(self, image) -> tuple[str, str]:
        if vision_tools is None:
            return "", "OCR 未安装"
        with _OCR_LOCK:
            return vision_tools.ocr_text(image)

    def _grab_frame(self):
        serial = self._serial()
        if getattr(self.app, "locked", False):
            # 可能刚自动解锁、界面状态还没刷新：直接向手机要一帧更准
            if serial:
                try:
                    return self.app.controller.screenshot(serial)
                except Exception:
                    return None
            return None
        image = getattr(self.app, "phone_image", None)
        if image is not None:
            return image
        if serial:
            try:
                return self.app.controller.screenshot(serial)
            except Exception:
                return None
        return None

    def _watch_tick(self) -> None:
        if getattr(self.app, "locked", False) or getattr(self.app, "link_down", False):
            return
        image = self._grab_frame()
        if image is None:
            return
        text, err = self._ocr(image)
        if err:
            return
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines != self.last_scene.get("lines"):
            self.last_scene["lines"] = lines
            self.last_scene["text"] = text
            self.emit("status", self.status())
        flat = re.sub(r"\s+", "", text)
        for watch in list(self.watches):
            keyword = re.sub(r"\s+", "", watch["keyword"])
            if not keyword:
                continue
            pos = flat.find(keyword)
            if pos < 0:
                continue
            snippet = flat[max(0, pos - 10) : pos + len(keyword) + 14]
            self.watches.remove(watch)
            self.emit("status", self.status())
            self.emit("alert", f"盯到了！屏幕上出现了「{watch['keyword']}」：{snippet}")

    # ---------------- 执行
    def execute(self, text: str) -> str:
        self.emit("state", "think")
        core = _core(text)
        intent, arg = parse_intent(text)

        if intent == "confirm":
            if not self.pending:
                return self._emit_reply("现在没有等我确认的事。", False)
            pending, self.pending = self.pending, None
            self.emit("confirm", None)
            return self._emit_reply(self._do(pending["intent"], pending["arg"], core))
        if intent == "cancel":
            had = bool(self.pending) or bool(self.watches)
            self.pending = None
            self.emit("confirm", None)
            self.watches.clear()
            self.emit("status", self.status())
            return self._emit_reply("好，取消了。" if had else "现在没有需要取消的事。", False)

        if intent == "tap" and _risky_target(arg):
            self.pending = {"intent": "tap", "arg": arg}
            self.emit("confirm", {"label": arg})
            return self._emit_reply(
                f"这一步会点「{arg}」——属于高危操作。确认执行吗？回复「确认」我就点，或者点上面的「确认执行」；不要就说「取消」。",
                True,
            )
        return self._emit_reply(self._do(intent, arg, core))

    def _do(self, intent: str, arg: str, core: str) -> str:
        if intent == "help":
            return (
                "我是 PhoneMind 副脑。可以这样使唤我：\n"
                "· 看屏幕 / 屏幕上有什么\n· 打开微信、打开设置\n· 点 发送（高危按钮会先问你确认）\n"
                "· 输入 我晚点到\n· 返回 / 回桌面 / 截屏 / 上滑\n"
                "· 亮屏 / 解锁（手机锁着时我会先用你保存的密码/图案自己解）\n"
                "· 盯着「确认」，出现提醒我（说「别盯了」停止）\n"
                "· 验证码是多少 / 有什么通知 / 把屏幕上的字复制下来\n"
                "· 隐身 / 出来 / 迷你"
            )
        if intent == "greet":
            return "我在。直接说要做的事就行，比如「看屏幕」「打开微信」「盯着『确认』」；说「帮助」看全部口令。"
        if intent == "wake":
            return self._cmd_wake()
        if intent == "unlock":
            return self._cmd_unlock()
        if intent in {"open", "tap", "type", "back", "home", "swipe", "screenshot", "scene", "copy_screen", "code"}:
            if self._serial() and getattr(self.app, "locked", False):
                ready, detail = self._ensure_ready()
                if not ready:
                    return f"手机还锁着，我试着解锁没成功：{detail}。先回主界面点「一键解锁 + 打开钉钉」，或检查一下保存的密码/图案。"
        if intent == "open":
            return self._cmd_open(arg)
        if intent == "open_unknown":
            names = "、".join(sorted(_APPS.keys())[:18])
            return f"我还不认识「{arg or '这个'}」这个应用。常用的有：{names}……也可以直接说包名。"
        if intent == "tap":
            return self._cmd_tap(arg)
        if intent == "type":
            return self._cmd_type(arg)
        if intent in ("back", "home", "swipe", "screenshot"):
            return self._cmd_simple(intent, arg)
        if intent == "scene":
            return self._cmd_scene()
        if intent == "code":
            return self._cmd_code()
        if intent == "copy_screen":
            return self._cmd_copy_screen()
        if intent == "clipboard":
            self.emit("clipboard", arg)
            return f"已复制到电脑剪贴板：{arg[:24]}{'…' if len(arg) > 24 else ''}"
        if intent == "notifications":
            return self._cmd_notifications()
        if intent == "battery":
            return self._cmd_battery()
        if intent == "time":
            return f"现在是 {datetime.now():%H:%M}。"
        if intent == "watch":
            return self._cmd_watch(arg)
        if intent == "watch_stop":
            if self.watches:
                self.watches.clear()
                self.emit("status", self.status())
                return "好，不盯了。"
            return "现在没在盯什么。"
        if intent == "boss_hide":
            if getattr(self.app, "boss_hidden", False):
                return "已经隐身了。"
            self.emit("call", self._do_boss_hide)
            return "已隐身：窗口收起，取流暂停。叫我「出来」就恢复。"
        if intent == "boss_show":
            self.emit("call", self._do_boss_show)
            return "窗口已恢复。"
        if intent == "mini":
            self.emit("call", self._do_mini)
            return "已缩成迷你小窗，拖标题条可以移动，画面里还能直接点。"
        return (
            f"我还听不懂「{core}」。可以试试：看屏幕 / 打开微信 / 点 发送 / 输入 你好 / "
            "盯着「确认」/ 验证码是多少。说「帮助」看全部。"
        )

    # ---------------- 各意图实现
    def _need_serial(self) -> str:
        serial = self._serial()
        if not serial:
            raise RuntimeError("手机还没连上，先在主界面点「连接」，或者喊我「出来」。")
        return serial

    @staticmethod
    def _friendly_pkg(focused: str) -> str:
        pkg = (focused or "").split("/")[0]
        if not pkg:
            return "未知页面"
        if "dream" in pkg:
            return "屏保画面"
        if pkg == "com.android.systemui":
            return "锁屏/系统界面"
        return lf.friendly_app(pkg)

    def _pin_and_pattern(self) -> tuple[str, bool]:
        app = self.app
        pin = ""
        pv = getattr(app, "pin_var", None)
        try:
            pin = str(pv.get()).strip() if pv is not None else ""
        except Exception:
            pin = ""
        if not pin:
            pin = str((getattr(app, "settings", {}) or {}).get("pin") or "")
        pattern = False
        patv = getattr(app, "pattern_var", None)
        try:
            pattern = bool(patv.get()) if patv is not None else bool((getattr(app, "settings", {}) or {}).get("pattern"))
        except Exception:
            pattern = False
        return pin, pattern

    def _ensure_ready(self) -> tuple[bool, str]:
        """亮屏 + 解锁（用主界面保存的密码/图案）。成功返回 (True, '')。"""
        serial = self._serial()
        if not serial:
            return False, "手机还没连上"
        controller = self.app.controller
        try:
            # 先唤醒：AOD/息屏下直接解锁读不到键盘
            try:
                controller.keyevent(serial, "WAKEUP")
                time.sleep(0.35)
            except Exception:
                pass
            pin, pattern = self._pin_and_pattern()
            if pattern and hasattr(controller, "unlock_with_pattern"):
                ok, detail = controller.unlock_with_pattern(serial, pin)
            elif hasattr(controller, "unlock_with_pin"):
                ok, detail = controller.unlock_with_pin(serial, pin)
            else:
                return True, ""
            if ok:
                # 让主界面把「锁屏状态/取流」也同步恢复（经 UI 线程）
                resume = getattr(self.app, "_resume_frames", None)
                if callable(resume):
                    self.emit("call", resume)
                time.sleep(0.25)
                return True, ""
            return False, detail
        except Exception as exc:
            return False, str(exc)

    def _wake_unlock(self) -> tuple[bool, str]:
        """遇到屏保/锁屏导致 open 没生效时的二次尝试：唤醒 → 轻点一下退屏保 → 解锁。"""
        serial = self._serial()
        controller = self.app.controller
        try:
            controller.keyevent(serial, "WAKEUP")
            time.sleep(0.35)
            try:
                focused = controller.foreground_component(serial)
            except Exception:
                focused = ""
            if "dream" in (focused or "").split("/")[0] or "systemui" in (focused or "").split("/")[0]:
                try:
                    width, height = controller.screen_size(serial)
                    controller.tap(serial, width // 2, height // 2)
                    time.sleep(0.45)
                except Exception:
                    pass
        except Exception:
            pass
        return self._ensure_ready()

    def _cmd_wake(self) -> str:
        serial = self._need_serial()
        self.app.controller.keyevent(serial, "WAKEUP")
        return "屏幕已点亮。"

    def _cmd_unlock(self) -> str:
        self._need_serial()
        ok, detail = self._ensure_ready()
        if ok:
            return "已解锁，屏幕已亮。"
        return f"解锁没成功：{detail}。先确认主界面里保存的密码/图案和手机一致。"

    def _cmd_open(self, name: str) -> str:
        serial = self._need_serial()
        controller = self.app.controller
        pkg = _lookup_app(name) or name
        focused = controller.launch_app(serial, pkg)
        if focused.startswith(pkg + "/"):
            self.current_app = lf.friendly_app(pkg)
            self.emit("status", self.status())
            return f"已打开「{name}」。"
        # 没起来：多半是屏保/锁屏/弹窗挡住了。自动唤醒+解锁再试一次
        ready, detail = self._wake_unlock()
        if ready:
            focused = controller.launch_app(serial, pkg)
            if focused.startswith(pkg + "/"):
                self.current_app = lf.friendly_app(pkg)
                self.emit("status", self.status())
                return f"已打开「{name}」（刚才手机在锁屏/屏保，我先解开了）。"
        front = self._friendly_pkg(focused)
        if not ready:
            return f"没打开「{name}」：手机现在停在「{front}」，而且解锁没成功（{detail}）。可以说「亮屏」或回主界面点「一键解锁 + 打开钉钉」。"
        return f"尝试打开「{name}」，但手机还停在「{front}」（可能被锁屏/弹窗挡住了）。"

    def _find_node(self, serial: str, target: str) -> dict | None:
        dump_cmd = "uiautomator dump /data/local/tmp/pm_brain.xml >/dev/null 2>&1; cat /data/local/tmp/pm_brain.xml"
        try:
            dump = self.app.controller.shell(serial, dump_cmd, timeout=25)
        except ADBError:
            return None
        except Exception:
            return None
        if not dump or "<" not in dump:
            return None
        return lf.find_ui_node_in_dump(dump, target)

    def _cmd_tap(self, target: str) -> str:
        serial = self._need_serial()
        controller = self.app.controller
        node = self._find_node(serial, target)
        if not node:
            # 读不到界面：可能屏幕锁着/在屏保/刚切换页面。自动亮屏解锁后再试一次
            ready, _detail = self._wake_unlock()
            if ready:
                time.sleep(0.6)
                node = self._find_node(serial, target)
        if not node:
            front = ""
            try:
                front = self._friendly_pkg(controller.foreground_component(serial))
            except Exception:
                front = ""
            where = f"（现在停在「{front}」）" if front else ""
            return f"屏幕上没找到「{target}」{where}。可以说「看屏幕」让我念一下现在有什么。"
        controller.tap(serial, node["x"], node["y"])
        point = getattr(self.app, "_agent_point", None)
        if callable(point):
            self.emit("call", lambda: point(node["x"], node["y"]))
        return f"已点「{target}」。"

    def _cmd_type(self, text: str) -> str:
        serial = self._need_serial()
        self.app.controller.type_text(serial, text)
        preview = text if len(text) <= 20 else text[:20] + "…"
        return f"已输入到手机当前输入框：{preview}"

    def _cmd_simple(self, intent: str, arg: str) -> str:
        serial = self._need_serial()
        if intent == "back":
            self.app.controller.keyevent(serial, "BACK")
            return "已返回。"
        if intent == "home":
            self.app.controller.keyevent(serial, "HOME")
            return "已回桌面。"
        if intent == "swipe":
            width, height = getattr(self.app, "phone_size", (0, 0)) or (0, 0)
            if not (width and height):
                width, height = self.app.controller.screen_size(serial)
            cx, cy = width // 2, height // 2
            dx, dy = width // 4, height // 4
            if arg == "上":
                self.app.controller.swipe(serial, cx, cy + dy, cx, cy - dy, 320)
            elif arg == "下":
                self.app.controller.swipe(serial, cx, cy - dy, cx, cy + dy, 320)
            elif arg == "左":
                self.app.controller.swipe(serial, cx + dx, cy, cx - dx, cy, 320)
            else:
                self.app.controller.swipe(serial, cx - dx, cy, cx + dx, cy, 320)
            return f"已{arg}滑。"
        # screenshot
        desktop = Path.home() / "Desktop"
        base = desktop if desktop.exists() else Path.home()
        folder = base / "PhoneMirror截帧"
        folder.mkdir(parents=True, exist_ok=True)
        out = folder / f"副脑截屏_{datetime.now():%Y%m%d_%H%M%S}.png"
        self.app.controller.save_screenshot(serial, out)
        return f"截屏已保存：{out.name}（桌面 PhoneMirror截帧）"

    def _refresh_scene(self) -> dict:
        serial = self._serial()
        app_name = self.current_app
        if serial and not getattr(self.app, "link_down", False):
            try:
                focused = self.app.controller.foreground_component(serial)
                if focused:
                    app_name = self._friendly_pkg(focused)
                    self.current_app = app_name
            except Exception:
                pass
        image = self._grab_frame()
        text = ""
        if image is not None:
            text, err = self._ocr(image)
            if err:
                text = ""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        self.last_scene = {"app": app_name or "未知", "lines": lines, "text": text}
        self.emit("status", self.status())
        return self.last_scene

    def _cmd_scene(self) -> str:
        scene = self._refresh_scene()
        lines = scene["lines"]
        if lines:
            return f"现在是「{scene['app']}」。屏幕上能看到：{_fmt_lines(lines)}"
        if getattr(self.app, "locked", False):
            return "手机现在是锁屏状态，画面被系统屏蔽了，读不到内容。说「解锁」我先用保存的密码/图案解开，再看屏幕。"
        return f"现在是「{scene['app']}」，但屏幕上没识别到文字（可能还在加载，或者是视频/图片画面）。"

    def _find_code(self) -> tuple[str, str]:
        """返回 (验证码, 来源)。先查通知，再查屏幕。"""
        serial = self._serial()
        if serial and not getattr(self.app, "link_down", False):
            try:
                items = lf.parse_notifications(self.app.controller.notification_dump(serial))
                for item in items:
                    code = lf.extract_code(f"{item['title']} {item['text']}")
                    if code:
                        return code, f"来自{item['app']}通知"
            except Exception:
                pass
        image = self._grab_frame()
        if image is not None:
            text, err = self._ocr(image)
            if not err:
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                self.last_scene = {"app": self.current_app or self.last_scene.get("app", ""), "lines": lines, "text": text}
                code = lf.extract_code(text)
                if code:
                    return code, "来自当前屏幕"
        return "", ""

    def _cmd_code(self) -> str:
        code, source = self._find_code()
        if code:
            self.emit("clipboard", code)
            return f"找到验证码 {code}（{source}），已经放进电脑剪贴板，直接 Ctrl+V。"
        return "没找到验证码：通知和当前屏幕里都没有带「验证码/校验码」的数字。"

    def _cmd_copy_screen(self) -> str:
        image = self._grab_frame()
        if image is None:
            return "现在拿不到手机画面（没连接或锁屏）。"
        text, err = self._ocr(image)
        if err:
            return f"识别失败：{err}"
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if not lines:
            return "屏幕上没识别到文字。"
        joined = "\n".join(lines)
        self.last_scene["lines"] = lines
        self.last_scene["text"] = joined
        self.emit("status", self.status())
        self.emit("clipboard", joined)
        return f"已把屏幕上的 {len(lines)} 行文字复制到电脑剪贴板，直接 Ctrl+V。"

    def _cmd_notifications(self) -> str:
        serial = self._need_serial()
        items = lf.parse_notifications(self.app.controller.notification_dump(serial))
        if not items:
            return "现在没有通知。"
        parts = []
        for index, item in enumerate(items[:5], 1):
            body = f"{item['title']}：{item['text']}" if item["text"] else item["title"]
            if len(body) > 34:
                body = body[:33] + "…"
            parts.append(f"{index}) {item['app']} · {body}")
        more = f"（还有 {len(items) - 5} 条）" if len(items) > 5 else ""
        return f"有 {len(items)} 条通知：{'；'.join(parts)}{more}"

    def _cmd_battery(self) -> str:
        serial = self._need_serial()
        output = self.app.controller.shell(serial, "dumpsys battery | grep -E 'level|status|AC powered'", timeout=10)
        level_match = re.search(r"level:\s*(\d+)", output)
        level = level_match.group(1) if level_match else "?"
        charging = bool(re.search(r"status:\s*2|AC powered:\s*true", output))
        return f"手机电量 {level}%，{'正在充电' if charging else '没在充电'}。"

    def _cmd_watch(self, keyword: str) -> str:
        keyword = (keyword or "").strip()
        if not keyword:
            return "要盯什么词？比如：盯着「确认」，出现就喊我。"
        self._need_serial()
        if any(w["keyword"] == keyword for w in self.watches):
            return f"已经在盯着「{keyword}」了。"
        self.watches.append({"keyword": keyword, "since": time.time()})
        self.emit("status", self.status())
        return f"好，我盯着屏幕上的「{keyword}」，出现就立刻喊你。想停就说「别盯了」。"

    # ---------------- 主线程回调（经界面 poll 执行）
    def _do_boss_hide(self) -> None:
        if not getattr(self.app, "boss_hidden", False):
            self.app.toggle_boss()

    def _do_boss_show(self) -> None:
        self.app.show_main_window()

    def _do_mini(self) -> None:
        enter = getattr(self.app, "_enter_mini_from_tray", None)
        if callable(enter):
            enter()


# ---------------------------------------------------------------- 全息指挥中心
class BrainWindow(tk.Toplevel):
    BG = "#04070f"
    PANEL = "#0a1322"
    LINE = "#12233d"
    CYAN = "#67e8f9"
    VIOLET = "#a78bfa"
    GREEN = "#5eead4"
    AMBER = "#fbbf24"
    DIM = "#64748b"
    TEXT = "#dbeafe"
    STATE_COLORS = {"idle": "#22d3ee", "watch": "#38bdf8", "think": "#a78bfa", "speak": "#5eead4", "alert": "#fbbf24"}

    def __init__(self, app, engine: BrainEngine):
        super().__init__(app.root)
        self.app = app
        self.engine = engine
        self.title("PhoneMind · 副脑指挥中心")
        self.configure(bg=self.BG)
        self.geometry("900x640")
        self.minsize(760, 560)
        self.attributes("-topmost", True)
        self.protocol("WM_DELETE_WINDOW", self.hide)

        settings = getattr(app, "settings", {}) or {}
        self.voice_var = tk.BooleanVar(value=bool(settings.get("brain_voice", True)))
        self.awake_var = tk.BooleanVar(value=bool(settings.get("brain_awake", True)))
        self.speaker = Speaker(bool(self.voice_var.get()))

        self._override = ""
        self._override_until = 0.0
        self._tick_t = 0.0
        self._poll_id = None
        self._anim_id = None

        self._build()
        self._log("sys", "副脑已上线。按 Ctrl+Alt+J 可随时呼出；说「帮助」看我能做什么。")
        self._log("sys", "试试：看屏幕 / 打开微信 / 盯着「确认」出现提醒我 / 验证码是多少 / 隐身。")
        self._poll()
        self._animate()

    # ---------------- 界面
    def _build(self) -> None:
        # 顶栏
        head = tk.Frame(self, bg=self.BG, padx=16, pady=10)
        head.pack(fill="x")
        tk.Label(head, text="◈ PHONEMIND", bg=self.BG, fg=self.CYAN, font=("Consolas", 16, "bold")).pack(side="left")
        tk.Label(
            head, text="  副脑 · 会看 · 会说 · 会动手", bg=self.BG, fg=self.DIM, font=("Microsoft YaHei UI", 10)
        ).pack(side="left")
        for text, var, cmd in (
            ("警觉", self.awake_var, self._toggle_awake),
            ("语音", self.voice_var, self._toggle_voice),
        ):
            tk.Checkbutton(
                head, text=text, variable=var, command=cmd, bg=self.BG, fg=self.CYAN, selectcolor="#0b1626",
                activebackground=self.BG, activeforeground=self.CYAN, highlightthickness=0, bd=0,
                font=("Microsoft YaHei UI", 9),
            ).pack(side="right", padx=(10, 0))

        body = tk.Frame(self, bg=self.BG)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        # 左：核心 + 感知
        side = tk.Frame(body, bg=self.BG, width=250)
        side.pack(side="left", fill="y", padx=(0, 12))
        side.pack_propagate(False)
        self.orb = tk.Canvas(side, width=250, height=270, bg=self.BG, highlightthickness=0)
        self.orb.pack()
        tk.Label(side, text="— 实时感知 —", bg=self.BG, fg="#33507a", font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(4, 2))
        self.app_var = tk.StringVar(value="◎ 场景 · 等待感知")
        self.ocr_var = tk.StringVar(value="◉ 识别 · — 行")
        self.watch_var = tk.StringVar(value="◈ 盯梢 · 无")
        for var in (self.app_var, self.ocr_var, self.watch_var):
            tk.Label(side, textvariable=var, bg=self.BG, fg="#7dd3fc", font=("Microsoft YaHei UI", 9), anchor="w").pack(
                fill="x", pady=1
            )
        tk.Label(
            side, text="Ctrl+Alt+J 呼出\n高危操作会先问你", bg=self.BG, fg="#33507a",
            font=("Microsoft YaHei UI", 8), justify="left", anchor="w",
        ).pack(side="bottom", fill="x", pady=(6, 2))

        # 右：对话 + 确认条 + 输入
        right = tk.Frame(body, bg=self.BG)
        right.pack(side="left", fill="both", expand=True)

        log_frame = tk.Frame(right, bg=self.LINE, highlightbackground=self.LINE, highlightthickness=1)
        self.log = tk.Text(
            log_frame, bg=self.PANEL, fg=self.TEXT, insertbackground=self.CYAN, relief="flat", wrap="word",
            font=("Microsoft YaHei UI", 10), padx=12, pady=10, state="disabled", spacing1=2, spacing3=4,
            height=8, width=40,
        )
        self.log.pack(fill="both", expand=True)
        self.log.tag_configure("you", foreground="#93c5fd")
        self.log.tag_configure("me", foreground=self.CYAN)
        self.log.tag_configure("sys", foreground="#64748b")
        self.log.tag_configure("alert", foreground=self.AMBER)

        # 高危确认条（默认隐藏）
        self.confirm_bar = tk.Frame(right, bg="#1a1206", highlightbackground=self.AMBER, highlightthickness=1)
        self.confirm_label = tk.Label(
            self.confirm_bar, text="", bg="#1a1206", fg=self.AMBER, font=("Microsoft YaHei UI", 9, "bold")
        )
        self.confirm_label.pack(side="left", padx=10, pady=6)
        self._dark_btn(self.confirm_bar, "取消", self._on_cancel, bg="#3f2d10").pack(side="right", padx=(4, 8), pady=4)
        self._dark_btn(self.confirm_bar, "确认执行 ⏎", lambda: self.engine.submit("确认"), bg="#b45309").pack(
            side="right", padx=4, pady=4
        )

        # 快捷胶囊
        chips = tk.Frame(right, bg=self.BG)
        chips.pack(side="bottom", fill="x", pady=(8, 4))
        for label, cmd in (
            ("看屏幕", "看屏幕"),
            ("验证码", "验证码是多少"),
            ("通知", "有什么通知"),
            ("返回", "返回"),
            ("回桌面", "回桌面"),
            ("隐身", "隐身"),
            ("盯住…", "盯着 "),
        ):
            self._dark_btn(chips, label, lambda c=cmd: self._chip(c), bg="#0b1626", fg="#7dd3fc", pad=8).pack(
                side="left", padx=(0, 6)
            )

        # 输入条
        entry_row = tk.Frame(right, bg="#0b1626", highlightbackground=self.LINE, highlightthickness=1)
        entry_row.pack(side="bottom", fill="x", pady=(2, 0))
        entry_row.pack_configure(before=chips)  # 输入条贴最底，胶囊在它上方
        tk.Label(entry_row, text="›", bg="#0b1626", fg=self.CYAN, font=("Consolas", 14, "bold")).pack(side="left", padx=(10, 2))
        self.entry = tk.Entry(
            entry_row, bg="#0b1626", fg="#e2e8f0", insertbackground=self.CYAN, relief="flat",
            font=("Microsoft YaHei UI", 11),
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=9)
        self.entry.bind("<Return>", lambda _e: self._send())
        self.entry.bind("<Escape>", lambda _e: self.hide())
        self._dark_btn(entry_row, "发送 ⏎", self._send, bg="#0e7490", fg="#ecfeff", pad=14).pack(side="right", padx=4, pady=4)
        # 最后再铺对话区：它吃剩余空间，不会把胶囊/输入条挤出窗口
        log_frame.pack(fill="both", expand=True)

    @staticmethod
    def _dark_btn(parent, text, command, bg="#0b1626", fg="#7dd3fc", pad=8):
        return tk.Button(
            parent, text=text, command=command, bg=bg, fg=fg, activebackground="#155e75", activeforeground="#ffffff",
            relief="flat", bd=0, padx=pad, pady=4, font=("Microsoft YaHei UI", 9), cursor="hand2", highlightthickness=0,
        )

    def _toggle_voice(self) -> None:
        value = bool(self.voice_var.get())
        self.speaker.enabled = value
        self.app.settings["brain_voice"] = value
        try:
            self.app._save_settings()
        except Exception:
            pass

    def _toggle_awake(self) -> None:
        value = bool(self.awake_var.get())
        self.engine.awake = value
        self.app.settings["brain_awake"] = value
        try:
            self.app._save_settings()
        except Exception:
            pass
        self._log("sys", "警觉已开启：新验证码会自动播报并进剪贴板。" if value else "警觉已关闭：只回答你主动问的。")

    def _chip(self, cmd: str) -> None:
        if cmd.endswith(" ") and cmd.strip() == "盯着":
            self.entry.delete(0, "end")
            self.entry.insert(0, "盯着 ")
            self.entry.focus_set()
            return
        self.engine.submit(cmd)

    def _send(self) -> None:
        text = self.entry.get().strip()
        if not text:
            return
        self.entry.delete(0, "end")
        self.engine.submit(text)

    def _on_cancel(self) -> None:
        self.engine.submit("取消")

    def _log(self, role: str, text: str) -> None:
        prefix = {"you": "你  ", "me": "副脑  ", "sys": "·  ", "alert": "⚠  "}.get(role, "·  ")
        tag = role if role in ("you", "me", "sys", "alert") else "sys"
        self.log.configure(state="normal")
        self.log.insert("end", prefix + text + "\n", tag)
        self.log.see("end")
        self.log.configure(state="disabled")

    # ---------------- 事件循环（主线程）
    def _poll(self) -> None:
        try:
            while True:
                self._handle(self.engine.out.get_nowait())
        except queue.Empty:
            pass
        except tk.TclError:
            return
        try:
            self._poll_id = self.after(70, self._poll)
        except tk.TclError:
            pass

    def _handle(self, item) -> None:
        kind = item[0]
        if kind == "user":
            self._log("you", item[1])
            self._set_state("think", 3.0)
        elif kind == "assistant":
            _, text, spoken = item
            self._log("me", text)
            if spoken:
                self._speak(text)
                self._set_state("speak", 0.8 + min(4.0, len(text) * 0.16))
            else:
                self._set_state("idle", 0.1)
        elif kind == "alert":
            text = item[1]
            self._log("alert", text)
            if self.awake_var.get():
                self._speak(text)
            self._set_state("alert", 3.2)
        elif kind == "notify":
            _, app_name, title, text = item
            body = f"{title}：{text}" if text else title
            if len(body) > 70:
                body = body[:69] + "…"
            self._log("sys", f"{app_name} · {body}")
            if self._current_state() == "idle":
                self._set_state("alert", 0.9)
        elif kind == "status":
            self._on_status(item[1])
        elif kind == "confirm":
            payload = item[1]
            if payload:
                label = payload.get("label") or ""
                self.confirm_label.configure(text=f"⚠ 高危操作：将点击「{label}」")
                if not self.confirm_bar.winfo_manager():
                    self.confirm_bar.pack(side="bottom", fill="x", pady=(8, 0))
            else:
                if self.confirm_bar.winfo_manager():
                    self.confirm_bar.pack_forget()
        elif kind == "clipboard":
            try:
                self.clipboard_clear()
                self.clipboard_append(str(item[1]))
                self.update_idletasks()
            except tk.TclError:
                pass
        elif kind == "call":
            try:
                item[1]()
            except Exception:
                pass
        elif kind == "state":
            self._set_state(str(item[1]), 2.0)

    def _on_status(self, data: dict) -> None:
        self.app_var.set(f"◎ 场景 · {data.get('app') or '等待感知'}")
        self.ocr_var.set(f"◉ 识别 · {data.get('ocr_lines', 0)} 行")
        watches = data.get("watches") or []
        self.watch_var.set("◈ 盯梢 · " + ("、".join(watches) if watches else "无"))

    def _speak(self, text: str) -> None:
        if self.voice_var.get():
            self.speaker.say(text)

    def _set_state(self, name: str, hold: float) -> None:
        self._override = name
        self._override_until = time.time() + hold

    def _current_state(self) -> str:
        if self._override and time.time() < self._override_until:
            return self._override
        return "watch" if self.engine.watches else "idle"

    # ---------------- 核心动画
    def _animate(self) -> None:
        try:
            canvas = self.orb
            canvas.delete("all")
            width = canvas.winfo_width() or 250
            height = canvas.winfo_height() or 270
            cx, cy = width / 2, height / 2 - 4
            t = self._tick_t
            self._tick_t += 0.06
            state = self._current_state()
            color = self.STATE_COLORS.get(state, self.CYAN)
            fast = state in ("think", "speak", "alert")

            # 外圈旋转弧
            for k, (radius, span, speed, line_w) in enumerate(((98, 120, 55 if not fast else 110, 2), (86, 64, -85 if not fast else -170, 2), (106, 26, 120 if not fast else 200, 1))):
                start = (t * speed + k * 83) % 360
                canvas.create_arc(cx - radius, cy - radius, cx + radius, cy + radius, start=start, extent=span, style="arc", outline=color, width=line_w)

            # 外围刻度
            for i in range(24):
                ang = math.radians(i * 15 + t * 14)
                xx = cx + math.cos(ang) * 114
                yy = cy + math.sin(ang) * 114
                canvas.create_oval(xx - 1, yy - 1, xx + 1, yy + 1, fill="#1e3a5f", outline="")

            # 脉动环
            pulse = 0.5 + 0.5 * math.sin(t * (5.0 if fast else 2.2))
            canvas.create_oval(cx - 66, cy - 66, cx + 66, cy + 66, outline="#0e3b52", width=1)
            canvas.create_oval(cx - (54 + pulse * 7), cy - (54 + pulse * 7), cx + (54 + pulse * 7), cy + (54 + pulse * 7), outline=color, width=2)
            canvas.create_oval(cx - 42, cy - 42, cx + 42, cy + 42, outline="#155e75", width=1)

            # 核心光球
            core = 16 + pulse * 6
            canvas.create_oval(cx - core - 8, cy - core - 8, cx + core + 8, cy + core + 8, fill=color, outline="", stipple="gray25")
            canvas.create_oval(cx - core, cy - core, cx + core, cy + core, fill=color, outline="")
            canvas.create_oval(cx - 7, cy - 7, cx + 7, cy + 7, fill="#f0fdff", outline="")

            # 轨道粒子
            for i in range(3):
                ang = t * (1.5 + i * 0.45) + i * 2.094
                radius = 74 + i * 8
                xx = cx + math.cos(ang) * radius
                yy = cy + math.sin(ang) * radius
                canvas.create_oval(xx - 2.5, yy - 2.5, xx + 2.5, yy + 2.5, fill=color, outline="")

            self._anim_id = self.after(50, self._animate)
        except tk.TclError:
            pass

    # ---------------- 显示 / 隐藏 / 关闭
    def show_window(self) -> None:
        try:
            self.deiconify()
            self.lift()
            self.attributes("-topmost", True)
            self.focus_force()
            self.entry.focus_set()
            self.engine.set_visible(True)
        except tk.TclError:
            pass

    def hide(self) -> None:
        try:
            self.withdraw()
            self.engine.set_visible(False)
        except tk.TclError:
            pass

    def shutdown(self) -> None:
        try:
            self.engine.stop()
            self.speaker.stop()
            for aid in (self._poll_id, self._anim_id):
                if aid:
                    try:
                        self.after_cancel(aid)
                    except tk.TclError:
                        pass
            self.destroy()
        except tk.TclError:
            pass
