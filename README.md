# DeepSeek Voice

**极简跨平台 AI 语音输入与选中文本指令助手（Windows / macOS）**

零本地大模型、不占内存、后台托盘常驻。把 **语音输入**、**段落逻辑整理** 与 **语音指令改写/生成** 收束到同一颗全局快捷键（默认 `F2`），在任意聊天框、编辑器、浏览器中即按即用。

<p align="center">
  <img src="assets/preview-home.png" alt="DeepSeek Voice 主界面" width="46%" />
  &nbsp;&nbsp;
  <img src="assets/preview-prompts.png" alt="DeepSeek Voice 提示词设置" width="46%" />
</p>

---

## 核心功能：一颗键的三种手势

| 手势（以默认 `F2` 为例） | 效果 | 典型场景 |
|---|---|---|
| **单按 `F2`** | 开始录音，再按一下结束并自动粘贴 | 日常语音打字，自动去口癖、改口纠偏、补全标点 |
| **双击 `F2`** | 自动复制选中文本 → 逻辑分段整理 → 原地粘贴替换 | 分段说了一大堆零散内容，全选后一键理成 `1. 2. 3.` 清晰脉络 |
| **按住 `F2`** | 满 `0.4s` 进入紫色指令态，说出要求松手即执行 | 选中文字后说「改得像朋友聊天」「翻译成英文」「排成 Markdown 层级」；未选中文字时直接按要求生成内容 |
| **`Esc`** | 立即取消当前录音或指令 | 随时放弃，不产生任何输入 |

### 其他细节
- **语音识别双引擎**：默认使用阿里云百炼 `qwen3-asr-flash`（支持直传个人热词表提升专词准度），也可在设置中随时切换为 DeepSeek ASR。
- **改字自动记词表**：粘贴后 15 秒内如果你手工修正了同音专有错词，自动静默提炼并记入专属词表，越用越准。
- **零剪贴板污染**：复制与粘贴完成后自动还原你原有的剪贴板内容。
- **隐私安全**：所有 API Key 与词表仅保存在本机 `~/.deepseek_voice/config.json`，不会写入项目目录。

---

## 快速开始

### 环境要求
- Python `3.10+`
- 一个 [DeepSeek API Key](https://platform.deepseek.com/)（用于文本清洗、整理与指令执行）
- （可选，推荐）一个 [阿里云百炼 API Key](https://bailian.console.aliyun.com/)（用于高精度中文/中英混排语音识别）

### Windows 使用
1. 克隆或下载本项目：
   ```bash
   git clone https://github.com/eliiii0020/deepseek-voice.git
   cd deepseek-voice
   ```
2. 安装依赖：
   ```bash
   pip install -r requirements.txt
   ```
3. 双击 `启动_Windows.bat` 即可无黑框启动（可在设置中开启「开机自启」）。

### macOS 使用
1. 克隆或下载本项目：
   ```bash
   git clone https://github.com/eliiii0020/deepseek-voice.git
   cd deepseek-voice
   chmod +x 启动_Mac.command
   ```
2. 双击 `启动_Mac.command`：首次会自动创建独立虚拟环境、安装依赖，并在桌面生成带图标的 **`DeepSeek Voice.app`**。
3. 在 macOS **系统设置 → 隐私与安全性** 中允许 **麦克风** 和 **辅助功能** 权限（用于全局快捷键监听与自动 `Cmd+C` / `Cmd+V`）。

---

## 首次配置
1. 打开软件主界面，点击右下角 **设置 → 接口**。
2. 填入 **DeepSeek API Key** 与 **阿里云百炼 API Key**（若只用 DeepSeek，可将语音识别切到 `DeepSeek`），点击 **验证** 确认连通。
3. 回到主界面点击键帽即可随时更换你习惯的全局快捷键，右上角关闭按钮会最小化到系统托盘常驻。

---

## License

[MIT](LICENSE)
