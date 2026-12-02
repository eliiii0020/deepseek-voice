# macOS 端架构与维护说明（Win / Mac 双端协作约定）

本文档用于向 **Windows 端或其他协作环境** 清晰交代本仓库中 macOS 端的独立设计、已踩过的系统深坑与修改红线，确保双端并行迭代互不破坏。

---

## 一、双端文件分工（改哪边、不动哪边）

| 文件 | 归属 | 说明 |
|---|---|---|
| `app.py` | 共用入口 | 极薄平台分发器：macOS 自动加载 `app_mac.py`，Windows 自动加载 `app_win.py`。所有快捷方式与脚本统一调用 `app.py`。 |
| `app_win.py` | **仅 Windows** | Windows 专属极简无边框深色 UI。改 Windows 界面只动此文件。 |
| `app_mac.py` | **仅 macOS** | macOS 原生偏好设置风格 UI（无缝融合系统标题栏 + 顶部 4 图标工具栏 + Apple HIG 深浅自适应分组表单 + 实时权限检测与热键自愈）。改 Mac 界面只动此文件。 |
| `启动_Windows.bat` | **仅 Windows** | Windows 无黑框启动脚本。 |
| `启动_Mac.command` | **仅 macOS** | macOS 虚拟环境准备 + 原生 `DeepSeek Voice.app` 构建与启动脚本。 |
| `hotkey_paste.py` | **双端共用** | 全局热键状态机与自动复制/粘贴；平台差异严格用 `IS_MAC` 隔离。 |
| `vocab_learner.py` | **双端共用** | 粘贴后 15 秒静默改字学词；Win 用 `uiautomation`，Mac 用原生 `ApplicationServices` AXUIElement。 |
| `audio_recorder.py` | **双端共用** | 16-bit PCM 录音器（含蓝牙麦热插拔 PortAudio 自动重置容错）。 |
| `deepseek_client.py` | **双端共用** | 阿里云百炼 `qwen3-asr-flash` / DeepSeek ASR + DeepSeek 润色/整理/指令接口，纯跨平台。 |

> **协作红线**：
> - 两端共用配置文件 `~/.deepseek_voice/config.json`，新增配置项时**必须给 `load_config()` 提供向后兼容默认值**，并在 `app_win.py` 与 `app_mac.py` 同步支持。
> - 修改 `hotkey_paste.py` / `vocab_learner.py` / `audio_recorder.py` 时，严禁删改对方的 `IS_MAC` / `not IS_MAC` 分支。

---

## 二、macOS 端关键工程实现（已验证避坑清单）

以下均为在 Apple Silicon / macOS 26 实测踩坑后落地的方案，**后续改动请勿回退**：

1. **进程内直载 `libpython` 启动器（严禁改回 `execv(python3)`）**
   - `启动_Mac.command` 会编译一个原生 Mach-O 可执行文件 `/Applications/DeepSeek Voice.app/Contents/MacOS/launcher`，通过 `dlopen(libpython3.12.dylib)` + `Py_BytesMain` **在进程内直接运行 Python**。
   - **原因**：如果用 `#!/bin/bash` 或 `execv(python3)`，运行进程的签名会瞬间变成外部未绑定 `Info.plist` 的 `python3`，导致用户明明在系统设置里开了「辅助功能」和「麦克风」，macOS TCC 依然永远判定未授权。
2. **安装位置在 `/Applications/DeepSeek Voice.app`（不占桌面）**
   - `启动_Mac.command` 默认安装到 `/Applications/DeepSeek Voice.app`（无写权限时退回 `~/Applications/`），按 macOS HIG 比例生成带透明留白的 `1024px @2x` `AppIcon.icns`，建议固定在底部程序坞（Dock）。
   - `app_mac.py` 已接入 `ApplicationActivate` 事件监听，隐藏或最小化窗口后，单击底部程序坞图标即可直接弹回主界面。
   - 登录自启（`~/Library/LaunchAgents/com.eli.deepseekvoice.plist`）优先指向 `.app/Contents/MacOS/launcher --minimized`，保证自启与手动启动共享同一 TCC 权限身份。
3. **日常改代码不要重新签名 `.app`**
   - Python 代码位于仓库目录，修改 `*.py` 后只需重启应用即可生效；**不要随意删除重编或重新 `codesign` `.app`**，否则 ad-hoc 签名哈希变化会导致 macOS 隐私授权失效。
   - 若因重装/重签出现“系统设置里开关明明开着但软件提示未授权”的幽灵状态，执行以下两行清理旧残留后重新点软件内「去授权」即可：
     ```bash
     tccutil reset Accessibility com.eli.deepseekvoice
     tccutil reset Microphone com.eli.deepseekvoice
     ```
4. **权限实时巡检与热键自动复活**
   - `app_mac.py` 每 `1.5s` 轮询 `AXIsProcessTrusted()` 与 `AVCaptureDevice` 麦克风状态；未授权时顶部给出轻量预警条，用户打开开关后自动调用 `hotkeys.restart()` 拉活全局热键，**无需重启软件**。
5. **macOS 底层三大稳定性修复**
   - **避免后台线程 `SIGTRAP` 闪退**：`hotkey_paste.py` 在 macOS 上使用线程安全的 `Quartz.CGEventCreateKeyboardEvent` 直接发送硬件键码 `Cmd+C` (`0x08`) / `Cmd+V` (`0x09`)，避免后台线程调用 `pynput.keyboard.Controller()` 触发 Carbon `TSMGetInputSourceProperty` 主线程断言崩溃，同时不受中文输入法或残留 `Option` 键干扰。
   - **热键映射与防卡键**：补全 `MAC_VK_MAP`（解决 `Option+键` 或中文标点变形导致热键失效），并在每次按键前用 `CGEventSourceFlagsState` 自动清理密码框/锁屏残留修饰键。
   - **自动记词不卡死**：`vocab_learner.py` 在 macOS 上优先直接调用原生 `ApplicationServices` (`AXUIElement`) 读取焦点文本框，复用辅助功能权限，彻底避开 `osascript` 调用 `System Events` 弹窗阻塞与超时。
   - **悬浮胶囊跨全屏常显**：`StatusCapsule` 开启 `WA_MacAlwaysShowToolWindow` + `setHidesOnDeactivate_(False)` + `NSStatusWindowLevel` + `CanJoinAllSpaces | FullScreenAuxiliary`，切到任何应用或全屏窗口时均可见且不抢焦点。

---

## 三、macOS UI 设计规范（给后续改 Mac 界面参考）

- **遵循 macOS 原生系统设置 / Maccy 极简风格**：中性灰黑/浅灰系统色（自动跟随 macOS 深色/浅色外观）、原生标题栏与顶部 4 图标工具栏无缝融合（`通用 · 接口 · 提示词 · 词表`）、Apple Grouped Inset 圆角分组列表、`1px` 细分隔线、原生 `NSSegmentedControl` 风格分段器与 Apple 开关。
- **信息高度精简**：文案对齐原仓库，不堆砌多余说明、大按钮或网页风卡片。
- **原生快捷键**：`⌘1–4` 切页、`⌘,` 打开接口设置、`⌘W` 隐藏到菜单栏、`⌘Q` 退出。
- **MacBook 快捷键建议**：MacBook 默认 `F1–F12` 为功能/亮度键，推荐在「通用 → 对话快捷键」中设为 **`右 Option`（`alt_r`）** 或开启系统「将 F1、F2 等键用作标准功能键」。
