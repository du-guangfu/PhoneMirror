# PhoneMirror · 电脑控制安卓手机

在电脑上看到并操作安卓手机。USB 或同一 Wi-Fi 都能连，支持鼠标点按、键盘输入、锁屏解锁，以及定时自动执行。

![运行效果](assets/运行效果.png)

## 特性

| 功能 | 说明 |
| --- | --- |
| 实时投屏 | H.264 视频流，约 25–35 fps，画面有变化才出帧，静止时不占带宽 |
| 鼠标操作 | 左键点击、按住拖动（滑动/解锁）、右键长按 |
| 快捷按键 | Home / 返回 / 任务 / 回车 / 音量 / 亮屏 / 息屏 |
| 文本输入 | 电脑打字直接送到手机输入框 |
| 锁屏解锁 | 支持 PIN 与图案（九宫格点序），电脑端盲输入，密码不出本机 |
| 无线连接 | 同一 Wi-Fi 下免数据线，实测帧率与 USB 相当；连过的 `IP:端口` 会被记住，掉线后从下拉框选回来就能重连 |
| 定时任务 | 到点自动唤醒 → 解锁 → 打开指定应用，支持多个时间点，也可设「08:20~08:30 之间随机挑一分钟」 |
| 截图 / 装 APK | 一键保存当前画面、安装本地 apk |

## 环境要求

- Windows 10 / 11
- Python 3.10+，**必须带 tkinter**（官方安装包默认包含）
- Android 手机，开启「开发者选项 → USB 调试」
- Android platform-tools（adb）

## 安装

```bat
git clone https://github.com/<你的用户名>/PhoneMirror.git
cd PhoneMirror
pip install -r requirements.txt
```

把 platform-tools 解压到 `tools/platform-tools/`，让 `tools/platform-tools/adb.exe` 存在；
或者把 adb 加进系统 PATH（代码会先找本地目录，找不到再走 PATH）。

手机插线 → 弹窗点「允许 USB 调试」→ 确认能识别：

```bat
tools\platform-tools\adb.exe devices
```

看到 `xxxxx    device` 才算通（`unauthorized` 表示手机上还没点允许）。

## 运行

```bat
python main.py
```

或者双击 `start.bat`（会优先使用 `%LOCALAPPDATA%\Programs\Python\Python312`，
不存在则回退到系统 `python`）。

程序启动后会自动刷新设备并连接第一台手机，左侧直接出画面。

详细操作见 [docs/使用手册.md](docs/使用手册.md)。

## 常见问题

**点了没反应 / 报 INJECT_EVENTS 权限错误**
小米、红米（MIUI / HyperOS）默认禁止 adb 模拟点击。到「开发者选项」打开
**「USB 调试（安全设置）」**，然后**重启手机**——这个开关只在开机时读一次，
开完不重启不生效。

**提示找不到 tkinter**
用了不带 tkinter 的 Python（比如某些精简版）。换官方安装包，或改用其他解释器。

**无线连接连上但画面卡住**
无线下每个 adb 调用约 0.9 秒，属于正常现象；掉线后对 `ip:端口` 重新 `adb connect`，
不要用 `adb reconnect`（它只管 USB）。

更多问题见使用手册第八节。

## 使用边界

这个工具只能用在**你自己拥有、且已获授权**的设备上。它是设备管理工具，不提供任何绕过第三方平台规则的能力。

明确不支持也不接受用于：考勤代打、虚拟定位、群控多开、批量养号、抓取他人平台数据、破解软件、抢购秒杀、刷单刷量。

代码里的「一键解锁 + 打开应用」默认拉起钉钉，可以在 `settings.json` 里改成任意应用：

```json
{
  "target_package": "com.tencent.mm",
  "target_activity": "com.tencent.mm/.ui.LauncherUI"
}
```

包名查法：`adb shell cmd package resolve-activity --brief <包名>`。

## 安全说明

- 锁屏密码用 Windows DPAPI 加密后存 `settings.json`，密钥绑定当前用户，拷到别的机器解不开
- 全程本地运行，没有网络请求、没有遥测、没有数据回传
- `settings.json` 与 `keypad_cache.json` 已在 `.gitignore` 中排除

## 许可

[MIT](LICENSE)

## 联系

邮箱：**1326698215@qq.com**

问题、建议、定制需求都可以发邮件。
