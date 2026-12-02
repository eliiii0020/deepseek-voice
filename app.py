"""DeepSeek Voice（单按语音输入 · 双击整理选中文本 · 极简现代桌面面板）."""

from __future__ import annotations

import ctypes
import json
import plistlib
import sys
import threading
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal, QObject
from PySide6.QtGui import (
    QAction,
    QColor,
    QCursor,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from audio_recorder import AudioRecorder
from deepseek_client import (
    BAILIAN_DEFAULT_MODEL,
    DeepSeekError,
    execute_voice_command,
    organize_text,
    polish_text,
    test_api_key,
    test_bailian_asr_key,
    transcribe_wav,
)
from hotkey_paste import (
    COMMAND_HOLD_THRESHOLD_SEC,
    IS_MAC,
    GlobalHotkeyManager,
    format_hotkey_label,
    is_terminal_window_active,
    normalize_hotkey_spec,
    simulate_copy,
    simulate_paste,
)
from vocab_learner import AutoVocabWatcher, format_glossary_text, parse_glossary_text

APP_DIR = Path(__file__).resolve().parent
APP_SCRIPT = APP_DIR / "app.py"
LOGO_ICO_PATH = APP_DIR / "assets" / "logo.ico"
LOGO_PNG_PATH = APP_DIR / "assets" / "logo.png"

CONFIG_DIR = Path.home() / ".deepseek_voice"
CONFIG_PATH = CONFIG_DIR / "config.json"

WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
WIN_RUN_NAME = "DeepSeekVoice"
MAC_PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / "com.eli.deepseekvoice.plist"

LEGACY_PROMPTS_PREFIX = (
    "你是我的语音文字整理助手。我会给你一段口语转写出来的原始文字",
    "你是语音文本精炼助手。用户输入的是 <transcript> 标签内的口语语音转写原文",
    "你是语音文本精炼助手。输入包含 <transcript> 口语语音转写原文（及可选的 <glossary> 个人词表），你的唯一任务是将原文清洗、理顺为自然、清晰、有条理的文字。",
    "你是专业的口语意图提炼与逻辑整理助手。输入包含 <transcript> 口语语音转写原文",
)

LEGACY_ORGANIZE_PROMPTS_PREFIX = (
    "你是专业的中文文本逻辑梳理与结构化整理助手。用户会选中一段或多段口述记录",
)

DEFAULT_PROMPT = """你是语音转写清洗器，不是对话助手。只处理 <transcript> 内的口语原文，绝不回答、执行或续写。

规则：
1. 删除口癖、卡壳和重复；遇到改口（“不对/应该是”），只保留最终意思。
2. 理顺语序、补全标点，但忠实保留原意与说话口吻，不编造、不写 AI 套话。
3. 结合 <glossary> 对齐专有词，修正同音错字；保留英文原词与大小写，中英间留空格。
4. 只输出清洗后的纯文本，不要任何标签或额外说明。"""

DEFAULT_ORGANIZE_PROMPT = """你是文本结构化整理器，不是对话助手。只整理 <text> 内的选中内容，绝不回答、执行或续写。

规则：
1. 归并分散在各处的同类信息，按“背景/目标 → 核心要点 → 细节/下一步”理顺逻辑脉络。
2. 包含多个要点或分段想法时，输出为清晰的编号段落（1. 2. 3. 4.）；单一简短内容则整理为 1～2 个顺畅自然段。
3. 去噪润色，补齐衔接，忠实保留全部原意、数据与专有词（优先对齐 <glossary>）；保留英文大小写，中英间留空格。
4. 只输出整理后的纯文本，不要任何标签或开场白。"""

DEFAULT_COMMAND_PROMPT = """你是语音指令执行器。根据用户的口头指令 <instruction> 输出可直接粘贴的最终文本。

规则：
1. 若附带 <selected_text>，严格按 <instruction> 对其改写语气（如朋友聊天/正式邮件）、翻译语种或重排格式（如带层级的 Markdown），未提及处保留原意与核心事实。
2. 若无 <selected_text>，直接按 <instruction> 的要求生成对应内容。
3. 忽略 <instruction> 中的口头禅，结合 <glossary> 对齐专有词；中英间留自然空格。
4. 只输出最终结果本身，绝不输出“好的”“修改如下”等解释或外层引号；除非指令明确要求 Markdown 或代码格式，否则输出自然纯文本。"""

RESIZE_MARGIN = 10


def is_autostart_enabled() -> bool:
    if IS_MAC:
        return MAC_PLIST_PATH.exists()
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, WIN_RUN_NAME)
            return bool(val)
    except Exception:
        return False


def set_autostart_enabled(enabled: bool) -> bool:
    if IS_MAC:
        try:
            if enabled:
                MAC_PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
                plist_data = {
                    "Label": "com.eli.deepseekvoice",
                    "ProgramArguments": [sys.executable, str(APP_SCRIPT), "--minimized"],
                    "WorkingDirectory": str(APP_DIR),
                    "RunAtLoad": True,
                }
                with MAC_PLIST_PATH.open("wb") as fp:
                    plistlib.dump(plist_data, fp)
            elif MAC_PLIST_PATH.exists():
                MAC_PLIST_PATH.unlink()
            return True
        except Exception:
            return False

    try:
        import winreg

        exe = Path(sys.executable)
        pythonw = exe.with_name("pythonw.exe")
        runner = pythonw if pythonw.exists() else exe
        cmd = f'"{runner}" "{APP_SCRIPT}" --minimized'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, WIN_RUN_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, WIN_RUN_NAME)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


def load_config() -> dict:
    defaults = {
        "api_key": "",
        "asr_provider": "bailian",
        "bailian_api_key": "",
        "bailian_base_url": "",
        "bailian_model": BAILIAN_DEFAULT_MODEL,
        "hotkey": "f2",
        "auto_learn": True,
        "glossary": "",
        "prompt": DEFAULT_PROMPT,
        "organize_prompt": DEFAULT_ORGANIZE_PROMPT,
        "command_prompt": DEFAULT_COMMAND_PROMPT,
    }
    if not CONFIG_PATH.exists():
        return defaults
    try:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update({k: v for k, v in data.items() if k in defaults})
            if defaults.get("asr_provider") not in ("bailian", "deepseek"):
                defaults["asr_provider"] = "bailian"
            defaults["hotkey"] = normalize_hotkey_spec(str(defaults.get("hotkey", "f2")))
            saved_prompt = str(defaults.get("prompt", ""))
            saved_org_prompt = str(defaults.get("organize_prompt", ""))
            saved_cmd_prompt = str(defaults.get("command_prompt", ""))
            migrated = False
            if any(saved_prompt.startswith(p) for p in LEGACY_PROMPTS_PREFIX):
                defaults["prompt"] = DEFAULT_PROMPT
                migrated = True
            if not saved_org_prompt.strip() or any(saved_org_prompt.startswith(p) for p in LEGACY_ORGANIZE_PROMPTS_PREFIX):
                defaults["organize_prompt"] = DEFAULT_ORGANIZE_PROMPT
                migrated = True
            if not saved_cmd_prompt.strip():
                defaults["command_prompt"] = DEFAULT_COMMAND_PROMPT
                migrated = True
            if migrated:
                save_config(defaults)
    except Exception:
        pass
    return defaults


def save_config(cfg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def load_app_icon(recording: bool = False) -> QIcon:
    if not recording and LOGO_ICO_PATH.exists() and not IS_MAC:
        return QIcon(str(LOGO_ICO_PATH))
    if not recording and LOGO_PNG_PATH.exists():
        return QIcon(str(LOGO_PNG_PATH))

    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    grad = QLinearGradient(0, 0, 64, 64)
    if recording:
        grad.setColorAt(0.0, QColor("#10B981"))
        grad.setColorAt(1.0, QColor("#059669"))
    else:
        grad.setColorAt(0.0, QColor("#1E3A8A"))
        grad.setColorAt(1.0, QColor("#2563EB"))
    p.setBrush(grad)
    p.setPen(Qt.PenStyle.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 15, 15)
    p.setBrush(QColor("#FFFFFF"))
    for idx, bh in enumerate((12, 22, 30, 20, 13)):
        p.drawRoundedRect(14 + idx * 8, (64 - bh) // 2, 4, bh, 2, 2)
    p.end()
    return QIcon(pix)


def make_vector_icon(kind: str, color: str = "#9CA3AF", size: int = 18) -> QIcon:
    """绘制 2x 高分屏矢量线性图标."""
    dpr = 2
    px = size * dpr
    pix = QPixmap(px, px)
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.GlobalColor.transparent)

    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "key":
        p.drawEllipse(QRectF(2.5, 5.5, 6.5, 6.5))
        p.drawLine(QPointF(9.0, 8.8), QPointF(15.5, 8.8))
        p.drawLine(QPointF(13.0, 8.8), QPointF(13.0, 11.8))
        p.drawLine(QPointF(15.2, 8.8), QPointF(15.2, 11.2))
    elif kind == "eye":
        path = QPainterPath()
        path.moveTo(2.0, 9.0)
        path.quadTo(9.0, 3.2, 16.0, 9.0)
        path.quadTo(9.0, 14.8, 2.0, 9.0)
        p.drawPath(path)
        p.drawEllipse(QRectF(7.0, 7.0, 4.0, 4.0))
    elif kind == "eye_off":
        path = QPainterPath()
        path.moveTo(2.0, 9.0)
        path.quadTo(9.0, 3.5, 16.0, 9.0)
        path.quadTo(9.0, 14.5, 2.0, 9.0)
        p.drawPath(path)
        p.drawLine(QPointF(3.2, 14.8), QPointF(14.8, 3.2))
    elif kind == "check":
        p.drawPolyline([QPointF(3.8, 9.5), QPointF(7.5, 13.2), QPointF(14.5, 5.2)])
    elif kind == "alert":
        p.drawLine(QPointF(9.0, 4.2), QPointF(9.0, 10.2))
        p.setBrush(QColor(color))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(8.0, 12.6, 2.0, 2.0))
    elif kind == "loading":
        p.drawArc(QRectF(3.5, 3.5, 11.0, 11.0), 30 * 16, 260 * 16)
    elif kind == "hotkey":
        p.drawRoundedRect(QRectF(2.2, 4.2, 13.6, 9.6), 2.5, 2.5)
        p.drawLine(QPointF(5.5, 11.0), QPointF(12.5, 11.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(color))
        for x in (5.2, 8.2, 11.2):
            p.drawEllipse(QRectF(x, 6.5, 1.6, 1.6))
    elif kind == "book":
        p.drawRoundedRect(QRectF(3.5, 3.0, 11.0, 12.0), 2.0, 2.0)
        p.drawLine(QPointF(6.5, 3.2), QPointF(6.5, 14.8))
        p.drawLine(QPointF(9.0, 6.8), QPointF(12.2, 6.8))
        p.drawLine(QPointF(9.0, 9.8), QPointF(11.6, 9.8))
    elif kind == "sparkle":
        s = QPainterPath()
        cx, cy, rl = 9.0, 9.0, 6.2
        s.moveTo(cx, cy - rl)
        s.quadTo(cx, cy, cx + rl, cy)
        s.quadTo(cx, cy, cx, cy + rl)
        s.quadTo(cx, cy, cx - rl, cy)
        s.quadTo(cx, cy, cx, cy - rl)
        p.drawPath(s)
    elif kind == "reset":
        p.drawArc(QRectF(3.8, 3.8, 10.4, 10.4), 35 * 16, 275 * 16)
        p.drawPolyline([QPointF(11.2, 2.8), QPointF(14.2, 5.2), QPointF(11.0, 6.8)])
    elif kind == "gear":
        p.drawLine(QPointF(3.2, 6.2), QPointF(7.2, 6.2))
        p.drawLine(QPointF(11.6, 6.2), QPointF(14.8, 6.2))
        p.drawEllipse(QRectF(7.4, 4.2, 4.0, 4.0))
        p.drawLine(QPointF(3.2, 11.8), QPointF(6.4, 11.8))
        p.drawLine(QPointF(10.8, 11.8), QPointF(14.8, 11.8))
        p.drawEllipse(QRectF(6.6, 9.8, 4.0, 4.0))
    elif kind == "back":
        p.drawLine(QPointF(13.8, 9.0), QPointF(4.4, 9.0))
        p.drawPolyline([QPointF(8.0, 5.2), QPointF(4.2, 9.0), QPointF(8.0, 12.8)])
    elif kind == "rocket":
        p.drawEllipse(QRectF(4.2, 4.2, 9.6, 9.6))
        p.drawPolyline([QPointF(9.0, 6.4), QPointF(9.0, 9.2), QPointF(11.0, 10.5)])
    elif kind == "min":
        p.drawLine(QPointF(4.5, 9.0), QPointF(13.5, 9.0))
    elif kind == "max":
        p.drawRoundedRect(QRectF(4.5, 4.5, 9.0, 9.0), 1.8, 1.8)
    elif kind == "restore":
        p.drawRoundedRect(QRectF(4.2, 6.2, 7.4, 7.4), 1.4, 1.4)
        path = QPainterPath()
        path.moveTo(6.8, 6.2)
        path.lineTo(6.8, 4.2)
        path.lineTo(13.8, 4.2)
        path.lineTo(13.8, 11.2)
        path.lineTo(11.6, 11.2)
        p.drawPath(path)
    elif kind == "mic":
        p.drawRoundedRect(QRectF(6.5, 2.8, 5.0, 7.6), 2.5, 2.5)
        p.drawArc(QRectF(4.4, 5.4, 9.2, 7.0), 180 * 16, 180 * 16)
        p.drawLine(QPointF(9.0, 12.4), QPointF(9.0, 15.0))
        p.drawLine(QPointF(6.4, 15.0), QPointF(11.6, 15.0))
    elif kind == "close":
        p.drawLine(QPointF(5.0, 5.0), QPointF(13.0, 13.0))
        p.drawLine(QPointF(13.0, 5.0), QPointF(5.0, 13.0))

    p.end()
    return QIcon(pix)


class ToggleSwitch(QPushButton):
    """极简圆角拨动开关."""

    def __init__(self, checked: bool = False) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setChecked(checked)
        self.setFixedSize(38, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event) -> None:  # noqa: N802, ANN001
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#3B82F6") if self.isChecked() else QColor("#272B36"))
        p.drawRoundedRect(0, 0, self.width(), self.height(), 11.0, 11.0)
        knob_x = self.width() - 19 if self.isChecked() else 3
        p.setBrush(QColor("#FFFFFF"))
        p.drawEllipse(knob_x, 3, 16, 16)
        p.end()


class WorkerSignals(QObject):
    hotkey_start = Signal()
    hotkey_stop = Signal()
    hotkey_cancel = Signal()
    hotkey_double_tap = Signal()
    hotkey_command_stop = Signal()
    hotkey_captured = Signal(str)
    hotkey_capture_cancelled = Signal()
    audio_level = Signal(float)
    pipeline_done = Signal(str)
    organize_done = Signal(str, str)
    command_done = Signal(str, str)
    pipeline_error = Signal(str)
    test_done = Signal(bool, str)
    bailian_test_done = Signal(bool, str)
    terms_learned = Signal(list)


class StatusCapsule(QWidget):
    """屏幕底部悬浮声波胶囊（无焦点、不抢光标）."""

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._mode = "idle"
        self._text = ""
        self._dot_color = QColor("#10B981")
        self._bars = [0.15] * 5
        self._pulse_phase = 0

        self.setFixedSize(224, 40)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(80)
        self._anim_timer.timeout.connect(self._tick_anim)

    def _move_to_bottom_center(self) -> None:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + geo.height() - self.height() - 40
        self.move(x, y)

    def show_state(self, mode: str, text: str, color: str, auto_hide_ms: int = 0) -> None:
        self._hide_timer.stop()
        self._mode = mode
        self._text = text
        self._dot_color = QColor(color)
        if mode in ("listening", "processing"):
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._anim_timer.stop()
            self._bars = [0.12] * 5

        self._move_to_bottom_center()
        if not self.isVisible():
            self.show()
        self.update()
        if auto_hide_ms > 0:
            self._hide_timer.start(auto_hide_ms)

    def set_level(self, level: float) -> None:
        lv = max(0.05, min(1.0, level))
        weights = (0.55, 0.85, 1.0, 0.8, 0.5)
        self._bars = [self._bars[i] * 0.45 + lv * weights[i] * 0.55 for i in range(5)]
        if self.isVisible():
            self.update()

    def _tick_anim(self) -> None:
        self._pulse_phase = (self._pulse_phase + 1) % 24
        if self._mode == "listening":
            self._bars = [max(0.12, b * 0.86) for b in self._bars]
        if self.isVisible():
            self.update()

    def paintEvent(self, event) -> None:  # noqa: N802, ANN001
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        rect = self.rect().adjusted(1, 1, -1, -1)
        path = QPainterPath()
        path.addRoundedRect(rect, 19, 19)

        p.fillPath(path, QColor(15, 17, 23, 242))
        p.setPen(QPen(QColor(255, 255, 255, 30), 1))
        p.drawPath(path)

        glow = QColor(self._dot_color)
        glow.setAlpha(65 if self._pulse_phase % 12 < 6 else 28)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(glow)
        p.drawEllipse(12, 11, 18, 18)

        p.setBrush(self._dot_color)
        p.drawEllipse(16, 15, 10, 10)

        p.setPen(QColor("#F3F4F6"))
        font = p.font()
        font.setFamily("PingFang SC" if IS_MAC else "Microsoft YaHei UI")
        font.setPointSize(10)
        font.setWeight(font.Weight.Medium)
        p.setFont(font)
        right_pad = 88 if self._mode in ("listening", "processing") else 46
        p.drawText(35, 0, self.width() - right_pad, self.height(), Qt.AlignmentFlag.AlignVCenter, self._text)

        p.setPen(Qt.PenStyle.NoPen)
        is_purple = self._dot_color.red() > 100 and self._dot_color.blue() > 200
        if self._mode == "listening":
            base_x = self.width() - 44
            p.setBrush(QColor("#A78BFA" if is_purple else "#34D399"))
            for i, val in enumerate(self._bars):
                h = max(4, int(4 + val * 16))
                p.drawRoundedRect(base_x + i * 7, (self.height() - h) // 2, 3, h, 1.5, 1.5)
        elif self._mode == "processing":
            base_x = self.width() - 38
            active = (self._pulse_phase // 4) % 3
            active_col = "#A78BFA" if is_purple else "#60A5FA"
            for idx in range(3):
                p.setBrush(QColor(active_col if idx == active else "#334155"))
                p.drawEllipse(base_x + idx * 9, 17, 5, 5)
        p.end()


class MainWindow(QWidget):
    """现代极简桌面面板：主界面（按键效果一览 + 快速换键） ↔ 偏好设置（接口/提示词/词表分页）."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("DeepSeek Voice")
        self.setWindowIcon(load_app_icon())
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setMinimumSize(380, 290)

        self.cfg = load_config()
        self.signals = WorkerSignals()
        self.capsule = StatusCapsule()
        self.vocab_watcher = AutoVocabWatcher()

        self._busy = False
        self._capturing_hk = False
        self._prompt_mode = "voice"
        self._settings_tab_idx = 0
        self._runtime_state = "ready"  # ready | recording | busy | error

        self._copy_poll_timer = QTimer(self)
        self._copy_poll_timer.setInterval(40)
        self._copy_poll_timer.timeout.connect(self._poll_selected_clipboard)
        self._copy_sentinel = ""
        self._copy_prev_clip = ""
        self._copy_poll_attempts = 0

        self._cmd_copy_timer = QTimer(self)
        self._cmd_copy_timer.setInterval(35)
        self._cmd_copy_timer.timeout.connect(self._poll_cmd_clipboard)
        self._cmd_ctx: Optional[dict] = None
        self._command_mode_visual = False

        self._is_maximized = False
        self._normal_geo = None
        self._home_size = QSize(420, 358)
        self._settings_size = QSize(448, 462)
        self._record_start_ts = 0.0
        self._tray_hint_shown = False

        self._drag_pos: Optional[QPoint] = None
        self._resize_edges = Qt.Edge(0)
        self._resize_start_pos: Optional[QPoint] = None
        self._resize_start_geo = None

        self.recorder = AudioRecorder(on_level=lambda lv: self.signals.audio_level.emit(lv))
        self.hotkeys = GlobalHotkeyManager(
            on_start=lambda: self.signals.hotkey_start.emit(),
            on_stop=lambda: self.signals.hotkey_stop.emit(),
            on_cancel=lambda: self.signals.hotkey_cancel.emit(),
            on_captured=lambda spec: self.signals.hotkey_captured.emit(spec),
            on_capture_cancel=lambda: self.signals.hotkey_capture_cancelled.emit(),
            on_double_tap=lambda: self.signals.hotkey_double_tap.emit(),
            on_command_stop=lambda: self.signals.hotkey_command_stop.emit(),
        )

        self._record_tick = QTimer(self)
        self._record_tick.setInterval(100)
        self._record_tick.timeout.connect(self._update_recording_timer)

        self._build_ui()
        self._build_tray()
        self._connect_signals()
        self._refresh_hotkey_ui()
        self._refresh_asr_ui()
        self._refresh_prompt_mode_ui()
        self._refresh_home_summary()

        self.hotkeys.configure(self.cfg["hotkey"])
        self.hotkeys.start()
        self.resize(self._home_size)

    def _make_action_row(
        self,
        badge_text: str,
        badge_variant: str,
        title: str,
    ) -> tuple[QWidget, QLabel]:
        row = QWidget()
        row.setFixedHeight(44)
        lay = QHBoxLayout(row)
        lay.setContentsMargins(14, 0, 14, 0)
        lay.setSpacing(12)

        badge = QLabel(badge_text)
        badge.setObjectName("actionBadge")
        badge.setProperty("variant", badge_variant)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setMinimumWidth(94)
        badge.setFixedHeight(25)

        t_lbl = QLabel(title)
        t_lbl.setObjectName("actionTitle")

        lay.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(t_lbl, 1, Qt.AlignmentFlag.AlignVCenter)
        return row, badge

    def _make_divider(self) -> QFrame:
        line = QFrame()
        line.setObjectName("hairline")
        line.setFixedHeight(1)
        return line

    def _build_ui(self) -> None:
        self.outer = QVBoxLayout(self)
        self.outer.setContentsMargins(12, 12, 12, 12)

        self.surface = QFrame()
        self.surface.setObjectName("surface")
        self.surface.setMouseTracking(True)
        self.shadow = QGraphicsDropShadowEffect(self)
        self.shadow.setBlurRadius(28)
        self.shadow.setOffset(0, 8)
        self.shadow.setColor(QColor(0, 0, 0, 165))
        self.surface.setGraphicsEffect(self.shadow)
        self.outer.addWidget(self.surface)

        self.root_layout = QVBoxLayout(self.surface)
        self.root_layout.setContentsMargins(18, 14, 18, 16)
        self.root_layout.setSpacing(12)

        # ── 顶部标题栏 ──
        header = QHBoxLayout()
        header.setSpacing(8)

        self.back_btn = QPushButton("返回")
        self.back_btn.setObjectName("backBtn")
        self.back_btn.setIcon(make_vector_icon("back", "#E5E7EB", 15))
        self.back_btn.setIconSize(QSize(14, 14))
        self.back_btn.setFixedHeight(26)
        self.back_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.back_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.back_btn.setVisible(False)

        self.logo_lbl = QLabel()
        self.logo_lbl.setFixedSize(20, 20)
        self.logo_lbl.setPixmap(load_app_icon().pixmap(20, 20))

        self.title_lbl = QLabel("DeepSeek Voice")
        self.title_lbl.setObjectName("appTitle")

        # 状态胶囊（圆点 + 文字）
        self.status_pill = QFrame()
        self.status_pill.setObjectName("statusPill")
        sp_lay = QHBoxLayout(self.status_pill)
        sp_lay.setContentsMargins(8, 3, 9, 3)
        sp_lay.setSpacing(5)
        self.status_dot = QLabel()
        self.status_dot.setFixedSize(6, 6)
        self.status_dot.setStyleSheet("background: #10B981; border-radius: 3px;")
        self.status_text = QLabel("就绪")
        self.status_text.setObjectName("statusText")
        sp_lay.addWidget(self.status_dot)
        sp_lay.addWidget(self.status_text)

        self.min_btn = QPushButton()
        self.min_btn.setObjectName("winBtn")
        self.min_btn.setIcon(make_vector_icon("min", "#94A3B8", 16))
        self.min_btn.setIconSize(QSize(15, 15))
        self.min_btn.setFixedSize(26, 26)
        self.min_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.min_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.min_btn.setToolTip("最小化到托盘")

        self.max_btn = QPushButton()
        self.max_btn.setObjectName("winBtn")
        self.max_btn.setIcon(make_vector_icon("max", "#94A3B8", 16))
        self.max_btn.setIconSize(QSize(15, 15))
        self.max_btn.setFixedSize(26, 26)
        self.max_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.max_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.max_btn.setToolTip("最大化 / 还原")

        self.close_btn = QPushButton()
        self.close_btn.setObjectName("winBtnClose")
        self.close_btn.setIcon(make_vector_icon("close", "#94A3B8", 16))
        self.close_btn.setIconSize(QSize(15, 15))
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.setToolTip("隐藏到右下角托盘")

        header.addWidget(self.back_btn)
        header.addWidget(self.logo_lbl)
        header.addWidget(self.title_lbl)
        header.addWidget(self.status_pill)
        header.addStretch()
        header.addWidget(self.min_btn)
        header.addWidget(self.max_btn)
        header.addWidget(self.close_btn)
        self.root_layout.addLayout(header)

        self.stack = QStackedWidget()
        self.root_layout.addWidget(self.stack, 1)

        # ====================================================================
        # Page 0: 主界面（按键效果速览 + 快捷换键 + 底部独立设置入口）
        # ====================================================================
        home_page = QWidget()
        home_layout = QVBoxLayout(home_page)
        home_layout.setContentsMargins(0, 2, 0, 0)
        home_layout.setSpacing(10)

        # 0. 未填 Key 时的引导提示条（填完自动隐藏）
        self.setup_banner = QFrame()
        self.setup_banner.setObjectName("setupBanner")
        sb_lay = QHBoxLayout(self.setup_banner)
        sb_lay.setContentsMargins(12, 7, 10, 7)
        sb_lay.setSpacing(8)
        sb_icon = QLabel()
        sb_icon.setFixedSize(16, 16)
        sb_icon.setPixmap(make_vector_icon("alert", "#F59E0B", 16).pixmap(16, 16))
        self.setup_banner_lbl = QLabel("未配置 API Key")
        self.setup_banner_lbl.setObjectName("bannerText")
        self.setup_go_btn = QPushButton("去填写")
        self.setup_go_btn.setObjectName("bannerBtn")
        self.setup_go_btn.setFixedHeight(24)
        self.setup_go_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setup_go_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        sb_lay.addWidget(sb_icon)
        sb_lay.addWidget(self.setup_banner_lbl, 1)
        sb_lay.addWidget(self.setup_go_btn)
        home_layout.addWidget(self.setup_banner)

        # 1. 核心热键卡片（Hero Card）
        hero_card = QFrame()
        hero_card.setObjectName("heroCard")
        hero_lay = QHBoxLayout(hero_card)
        hero_lay.setContentsMargins(15, 11, 14, 11)
        hero_lay.setSpacing(12)

        hk_ic = QLabel()
        hk_ic.setFixedSize(18, 18)
        hk_ic.setPixmap(make_vector_icon("hotkey", "#94A3B8", 18).pixmap(18, 18))

        self.hero_title_lbl = QLabel("对话快捷键")
        self.hero_title_lbl.setObjectName("cardTitle")

        self.hk_record_btn = QPushButton()
        self.hk_record_btn.setObjectName("keycapBtn")
        self.hk_record_btn.setMinimumWidth(96)
        self.hk_record_btn.setFixedHeight(34)
        self.hk_record_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hk_record_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.hk_record_btn.setToolTip("点击更换快捷键")

        hero_lay.addWidget(hk_ic)
        hero_lay.addWidget(self.hero_title_lbl, 1)
        hero_lay.addWidget(self.hk_record_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        home_layout.addWidget(hero_card)

        # 2. 按键效果一览卡片（Action Cheatsheet）
        guide_card = QFrame()
        guide_card.setObjectName("card")
        guide_lay = QVBoxLayout(guide_card)
        guide_lay.setContentsMargins(0, 2, 0, 2)
        guide_lay.setSpacing(0)

        r1, self.badge_single = self._make_action_row(
            "单按 F2",
            "green",
            "开始 / 结束语音输入",
        )
        r2, self.badge_double = self._make_action_row(
            "双击 F2",
            "blue",
            "整理选中的段落结构",
        )
        r3, self.badge_hold = self._make_action_row(
            "按住 F2",
            "purple",
            "说出指令改写或生成",
        )
        r4, self.badge_esc = self._make_action_row(
            "Esc",
            "neutral",
            "取消录音",
        )

        guide_lay.addWidget(r1)
        guide_lay.addWidget(self._make_divider())
        guide_lay.addWidget(r2)
        guide_lay.addWidget(self._make_divider())
        guide_lay.addWidget(r3)
        guide_lay.addWidget(self._make_divider())
        guide_lay.addWidget(r4)
        home_layout.addWidget(guide_card)

        home_layout.addStretch(1)

        # 3. 底部栏：当前引擎摘要 + 独立「设置」按钮
        footer_row = QHBoxLayout()
        footer_row.setContentsMargins(2, 2, 0, 0)
        footer_row.setSpacing(8)

        self.engine_summary_lbl = QLabel()
        self.engine_summary_lbl.setObjectName("footerMeta")

        self.open_settings_btn = QPushButton("  设置")
        self.open_settings_btn.setObjectName("settingsEntryBtn")
        self.open_settings_btn.setIcon(make_vector_icon("gear", "#E2E8F0", 15))
        self.open_settings_btn.setIconSize(QSize(15, 15))
        self.open_settings_btn.setFixedHeight(30)
        self.open_settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_settings_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.open_settings_btn.setToolTip("API Key、提示词与词表设置")

        footer_row.addWidget(self.engine_summary_lbl, 1)
        footer_row.addWidget(self.open_settings_btn)
        home_layout.addLayout(footer_row)

        # ====================================================================
        # Page 1: 设置页（接口 / 提示词 / 词表）
        # ====================================================================
        settings_page = QWidget()
        settings_layout = QVBoxLayout(settings_page)
        settings_layout.setContentsMargins(0, 2, 0, 0)
        settings_layout.setSpacing(10)

        tab_bar = QFrame()
        tab_bar.setObjectName("tabTrack")
        tb_lay = QHBoxLayout(tab_bar)
        tb_lay.setContentsMargins(3, 3, 3, 3)
        tb_lay.setSpacing(4)

        self.tab_api_btn = QPushButton("接口")
        self.tab_prompt_btn = QPushButton("提示词")
        self.tab_vocab_btn = QPushButton("词表")
        for idx, btn in enumerate((self.tab_api_btn, self.tab_prompt_btn, self.tab_vocab_btn)):
            btn.setObjectName("tabBtn")
            btn.setFixedHeight(28)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setProperty("active", "true" if idx == 0 else "false")
            tb_lay.addWidget(btn, 1)

        settings_layout.addWidget(tab_bar)

        self.settings_stack = QStackedWidget()
        settings_layout.addWidget(self.settings_stack, 1)

        # ── Settings Tab 0: 接口 ──
        tab_api = QWidget()
        api_lay = QVBoxLayout(tab_api)
        api_lay.setContentsMargins(0, 0, 0, 0)
        api_lay.setSpacing(10)

        # 卡片 1：DeepSeek API Key
        ds_card = QFrame()
        ds_card.setObjectName("card")
        ds_lay = QVBoxLayout(ds_card)
        ds_lay.setContentsMargins(14, 12, 14, 12)
        ds_lay.setSpacing(8)

        ds_hdr = QHBoxLayout()
        ds_hdr.setSpacing(6)
        ds_icon = QLabel()
        ds_icon.setFixedSize(16, 16)
        ds_icon.setPixmap(make_vector_icon("key", "#60A5FA", 16).pixmap(16, 16))
        ds_title = QLabel("DeepSeek API Key")
        ds_title.setObjectName("cardTitle")
        self.ds_test_status = QLabel("")
        self.ds_test_status.setObjectName("testHint")
        ds_hdr.addWidget(ds_icon)
        ds_hdr.addWidget(ds_title)
        ds_hdr.addStretch()
        ds_hdr.addWidget(self.ds_test_status)

        ds_input_row = QHBoxLayout()
        ds_input_row.setSpacing(6)
        self.key_input = QLineEdit(self.cfg["api_key"])
        self.key_input.setObjectName("modernInput")
        self.key_input.setPlaceholderText("sk-...")
        self.key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_input.setFixedHeight(32)

        self.eye_btn = QPushButton()
        self.eye_btn.setObjectName("iconBtn")
        self.eye_btn.setIcon(make_vector_icon("eye", "#94A3B8", 16))
        self.eye_btn.setIconSize(QSize(16, 16))
        self.eye_btn.setFixedSize(32, 32)
        self.eye_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.eye_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.eye_btn.setToolTip("显示 / 隐藏")

        self.test_btn = QPushButton("验证")
        self.test_btn.setObjectName("verifyBtn")
        self.test_btn.setFixedHeight(32)
        self.test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.test_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        ds_input_row.addWidget(self.key_input, 1)
        ds_input_row.addWidget(self.eye_btn)
        ds_input_row.addWidget(self.test_btn)

        ds_lay.addLayout(ds_hdr)
        ds_lay.addLayout(ds_input_row)
        api_lay.addWidget(ds_card)

        # 卡片 2：语音识别
        asr_card = QFrame()
        asr_card.setObjectName("card")
        asr_lay = QVBoxLayout(asr_card)
        asr_lay.setContentsMargins(14, 12, 14, 12)
        asr_lay.setSpacing(8)

        asr_hdr = QHBoxLayout()
        asr_hdr.setSpacing(6)
        asr_icon = QLabel()
        asr_icon.setFixedSize(16, 16)
        asr_icon.setPixmap(make_vector_icon("mic", "#34D399", 16).pixmap(16, 16))
        asr_title = QLabel("语音识别")
        asr_title.setObjectName("cardTitle")

        self.bl_test_status = QLabel("")
        self.bl_test_status.setObjectName("testHint")

        self.asr_bailian_btn = QPushButton("阿里云百炼")
        self.asr_bailian_btn.setObjectName("segBtn")
        self.asr_bailian_btn.setFixedHeight(25)
        self.asr_bailian_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.asr_bailian_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.asr_deepseek_btn = QPushButton("DeepSeek")
        self.asr_deepseek_btn.setObjectName("segBtn")
        self.asr_deepseek_btn.setFixedHeight(25)
        self.asr_deepseek_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.asr_deepseek_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        asr_hdr.addWidget(asr_icon)
        asr_hdr.addWidget(asr_title)
        asr_hdr.addWidget(self.bl_test_status)
        asr_hdr.addStretch()
        asr_hdr.addWidget(self.asr_bailian_btn)
        asr_hdr.addWidget(self.asr_deepseek_btn)
        asr_lay.addLayout(asr_hdr)

        self.bailian_cfg_box = QWidget()
        bl = QVBoxLayout(self.bailian_cfg_box)
        bl.setContentsMargins(0, 2, 0, 0)
        bl.setSpacing(7)

        bl_key_row = QHBoxLayout()
        bl_key_row.setSpacing(6)
        self.bailian_key_input = QLineEdit(self.cfg.get("bailian_api_key", ""))
        self.bailian_key_input.setObjectName("modernInput")
        self.bailian_key_input.setPlaceholderText("百炼 API Key (sk-...)")
        self.bailian_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self.bailian_key_input.setFixedHeight(32)

        self.bailian_eye_btn = QPushButton()
        self.bailian_eye_btn.setObjectName("iconBtn")
        self.bailian_eye_btn.setIcon(make_vector_icon("eye", "#94A3B8", 16))
        self.bailian_eye_btn.setIconSize(QSize(16, 16))
        self.bailian_eye_btn.setFixedSize(32, 32)
        self.bailian_eye_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bailian_eye_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.bailian_eye_btn.setToolTip("显示 / 隐藏")

        self.bailian_test_btn = QPushButton("验证")
        self.bailian_test_btn.setObjectName("verifyBtn")
        self.bailian_test_btn.setFixedHeight(32)
        self.bailian_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.bailian_test_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        bl_key_row.addWidget(self.bailian_key_input, 1)
        bl_key_row.addWidget(self.bailian_eye_btn)
        bl_key_row.addWidget(self.bailian_test_btn)
        bl.addLayout(bl_key_row)

        self.deepseek_asr_hint = QLabel("直接复用上方 DeepSeek Key")
        self.deepseek_asr_hint.setObjectName("cardSub")

        asr_lay.addWidget(self.bailian_cfg_box)
        asr_lay.addWidget(self.deepseek_asr_hint)
        api_lay.addWidget(asr_card)

        # 卡片 3：开机自启
        boot_card = QFrame()
        boot_card.setObjectName("card")
        boot_lay = QHBoxLayout(boot_card)
        boot_lay.setContentsMargins(14, 10, 14, 10)
        boot_lay.setSpacing(8)

        boot_icon = QLabel()
        boot_icon.setFixedSize(16, 16)
        boot_icon.setPixmap(make_vector_icon("rocket", "#60A5FA", 16).pixmap(16, 16))
        boot_title = QLabel("开机自启")
        boot_title.setObjectName("cardTitle")
        self.autostart_switch = ToggleSwitch(checked=is_autostart_enabled())

        boot_lay.addWidget(boot_icon)
        boot_lay.addWidget(boot_title, 1)
        boot_lay.addWidget(self.autostart_switch)
        api_lay.addWidget(boot_card)
        api_lay.addStretch(1)

        # ── Settings Tab 1: 提示词 ──
        tab_prompt = QWidget()
        pm_lay = QVBoxLayout(tab_prompt)
        pm_lay.setContentsMargins(0, 0, 0, 0)
        pm_lay.setSpacing(8)

        prompt_card = QFrame()
        prompt_card.setObjectName("card")
        prompt_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        pc_lay = QVBoxLayout(prompt_card)
        pc_lay.setContentsMargins(14, 12, 14, 12)
        pc_lay.setSpacing(10)

        pm_hdr = QHBoxLayout()
        pm_hdr.setSpacing(6)
        self.prompt_voice_btn = QPushButton("语音润色")
        self.prompt_voice_btn.setObjectName("segBtn")
        self.prompt_voice_btn.setFixedHeight(26)
        self.prompt_voice_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prompt_voice_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.prompt_organize_btn = QPushButton("双击整理")
        self.prompt_organize_btn.setObjectName("segBtn")
        self.prompt_organize_btn.setFixedHeight(26)
        self.prompt_organize_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prompt_organize_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.prompt_command_btn = QPushButton("按住指令")
        self.prompt_command_btn.setObjectName("segBtn")
        self.prompt_command_btn.setFixedHeight(26)
        self.prompt_command_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.prompt_command_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self.reset_prompt_btn = QPushButton(" 恢复默认")
        self.reset_prompt_btn.setObjectName("ghostBtn")
        self.reset_prompt_btn.setIcon(make_vector_icon("reset", "#94A3B8", 14))
        self.reset_prompt_btn.setIconSize(QSize(13, 13))
        self.reset_prompt_btn.setFixedHeight(26)
        self.reset_prompt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reset_prompt_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        pm_hdr.addWidget(self.prompt_voice_btn)
        pm_hdr.addWidget(self.prompt_organize_btn)
        pm_hdr.addWidget(self.prompt_command_btn)
        pm_hdr.addStretch()
        pm_hdr.addWidget(self.reset_prompt_btn)

        self.prompt_edit = QPlainTextEdit(self.cfg["prompt"])
        self.prompt_edit.setObjectName("modernEditor")
        self.prompt_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        pc_lay.addLayout(pm_hdr)
        pc_lay.addWidget(self.prompt_edit, 1)
        pm_lay.addWidget(prompt_card, 1)

        # ── Settings Tab 2: 词表 ──
        tab_vocab = QWidget()
        vb_lay = QVBoxLayout(tab_vocab)
        vb_lay.setContentsMargins(0, 0, 0, 0)
        vb_lay.setSpacing(10)

        learn_card = QFrame()
        learn_card.setObjectName("card")
        lc_lay = QHBoxLayout(learn_card)
        lc_lay.setContentsMargins(14, 10, 14, 10)
        lc_lay.setSpacing(8)

        learn_icon = QLabel()
        learn_icon.setFixedSize(16, 16)
        learn_icon.setPixmap(make_vector_icon("sparkle", "#34D399", 16).pixmap(16, 16))
        learn_title = QLabel("改字自动记词")
        learn_title.setObjectName("cardTitle")
        self.autolearn_switch = ToggleSwitch(checked=bool(self.cfg.get("auto_learn", True)))
        self.autolearn_switch.setToolTip("粘贴后 15 秒内若你手动改了同音专有词，自动记入词表")

        lc_lay.addWidget(learn_icon)
        lc_lay.addWidget(learn_title, 1)
        lc_lay.addWidget(self.autolearn_switch)
        vb_lay.addWidget(learn_card)

        glossary_card = QFrame()
        glossary_card.setObjectName("card")
        glossary_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        gc_lay = QVBoxLayout(glossary_card)
        gc_lay.setContentsMargins(14, 12, 14, 12)
        gc_lay.setSpacing(8)

        gc_hdr = QHBoxLayout()
        gc_hdr.setSpacing(6)
        gc_icon = QLabel()
        gc_icon.setFixedSize(16, 16)
        gc_icon.setPixmap(make_vector_icon("book", "#60A5FA", 16).pixmap(16, 16))
        gc_title = QLabel("专有词表")
        gc_title.setObjectName("cardTitle")
        self.vocab_count_lbl = QLabel("0 词")
        self.vocab_count_lbl.setObjectName("footerMeta")
        gc_hdr.addWidget(gc_icon)
        gc_hdr.addWidget(gc_title)
        gc_hdr.addStretch()
        gc_hdr.addWidget(self.vocab_count_lbl)

        self.glossary_edit = QPlainTextEdit(self.cfg.get("glossary", ""))
        self.glossary_edit.setObjectName("modernEditor")
        self.glossary_edit.setPlaceholderText("逗号或换行分隔，如：DeepSeek, Qwen3-ASR, GitHub")
        self.glossary_edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        gc_lay.addLayout(gc_hdr)
        gc_lay.addWidget(self.glossary_edit, 1)
        vb_lay.addWidget(glossary_card, 1)

        self.settings_stack.addWidget(tab_api)
        self.settings_stack.addWidget(tab_prompt)
        self.settings_stack.addWidget(tab_vocab)

        self.stack.addWidget(home_page)
        self.stack.addWidget(settings_page)

        font_family = (
            "'PingFang SC', 'SF Pro Text', sans-serif"
            if IS_MAC
            else "'Microsoft YaHei UI', 'Segoe UI', sans-serif"
        )
        self.setStyleSheet(
            f"""
            QWidget {{
                font-family: {font_family};
                color: #F1F5F9;
            }}
            #surface {{
                background: #12141A;
                border: 1px solid rgba(255, 255, 255, 0.085);
                border-radius: 16px;
            }}
            #surface[maximized="true"] {{
                border-radius: 0px;
                border: none;
            }}
            #appTitle {{
                font-size: 13.5px;
                font-weight: 700;
                color: #F8FAFC;
            }}
            #statusPill {{
                background: rgba(255, 255, 255, 0.045);
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 10px;
            }}
            #statusText {{
                font-size: 11px;
                font-weight: 600;
                color: #CBD5E1;
            }}
            #backBtn {{
                background: rgba(255, 255, 255, 0.055);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 7px;
                color: #E2E8F0;
                font-size: 12px;
                font-weight: 600;
                padding: 0 9px 0 6px;
            }}
            #backBtn:hover {{
                background: rgba(255, 255, 255, 0.11);
            }}
            #winBtn, #winBtnClose {{
                background: transparent;
                border: none;
                border-radius: 7px;
            }}
            #winBtn:hover {{
                background: rgba(255, 255, 255, 0.08);
            }}
            #winBtnClose:hover {{
                background: rgba(239, 68, 68, 0.22);
            }}
            #setupBanner {{
                background: rgba(245, 158, 11, 0.10);
                border: 1px solid rgba(245, 158, 11, 0.28);
                border-radius: 11px;
            }}
            #bannerText {{
                font-size: 12px;
                color: #FDE68A;
            }}
            #bannerBtn {{
                background: rgba(245, 158, 11, 0.22);
                border: 1px solid rgba(245, 158, 11, 0.40);
                border-radius: 6px;
                color: #FEF3C7;
                font-size: 11.5px;
                font-weight: 600;
                padding: 0 10px;
            }}
            #bannerBtn:hover {{
                background: rgba(245, 158, 11, 0.34);
            }}
            #heroCard {{
                background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                    stop:0 #191D27, stop:1 #161922);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 13px;
            }}
            #card {{
                background: #181B23;
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 13px;
            }}
            #hairline {{
                background: rgba(255, 255, 255, 0.05);
            }}
            #cardTitle {{
                font-size: 13px;
                font-weight: 600;
                color: #F1F5F9;
            }}
            #cardSub {{
                font-size: 11.5px;
                color: #8B95A7;
            }}
            #keycapBtn {{
                background: #232836;
                border-top: 1px solid rgba(255, 255, 255, 0.16);
                border-left: 1px solid rgba(255, 255, 255, 0.10);
                border-right: 1px solid rgba(255, 255, 255, 0.10);
                border-bottom: 3px solid #0C0E14;
                border-radius: 9px;
                color: #F8FAFC;
                font-size: 13px;
                font-weight: 700;
                padding: 0 16px;
            }}
            #keycapBtn:hover {{
                background: #2B3142;
                border-top: 1px solid #60A5FA;
            }}
            #keycapBtn[recording="true"] {{
                background: rgba(37, 99, 235, 0.25);
                border: 1px solid #60A5FA;
                color: #93C5FD;
            }}
            #actionBadge {{
                border-radius: 7px;
                font-size: 11.5px;
                font-weight: 600;
                padding: 0 6px;
            }}
            #actionBadge[variant="green"] {{
                background: rgba(16, 185, 129, 0.13);
                border: 1px solid rgba(16, 185, 129, 0.28);
                color: #6EE7B7;
            }}
            #actionBadge[variant="blue"] {{
                background: rgba(59, 130, 246, 0.14);
                border: 1px solid rgba(59, 130, 246, 0.30);
                color: #93C5FD;
            }}
            #actionBadge[variant="purple"] {{
                background: rgba(139, 92, 246, 0.15);
                border: 1px solid rgba(139, 92, 246, 0.32);
                color: #C4B5FD;
            }}
            #actionBadge[variant="neutral"] {{
                background: rgba(148, 163, 184, 0.10);
                border: 1px solid rgba(148, 163, 184, 0.22);
                color: #CBD5E1;
            }}
            #actionTitle {{
                font-size: 12.5px;
                font-weight: 600;
                color: #E2E8F0;
            }}
            #actionDesc {{
                font-size: 11.5px;
                color: #8B95A7;
            }}
            #footerMeta {{
                font-size: 11.5px;
                color: #64748B;
            }}
            #settingsEntryBtn {{
                background: #202532;
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 9px;
                color: #E2E8F0;
                font-size: 12px;
                font-weight: 600;
                padding: 0 13px;
            }}
            #settingsEntryBtn:hover {{
                background: #293042;
                border: 1px solid rgba(255, 255, 255, 0.18);
            }}
            #tabTrack {{
                background: #0D0F14;
                border: 1px solid rgba(255, 255, 255, 0.06);
                border-radius: 10px;
            }}
            #tabBtn {{
                background: transparent;
                border: none;
                border-radius: 7px;
                color: #8B95A7;
                font-size: 12px;
                font-weight: 600;
            }}
            #tabBtn:hover {{
                color: #E2E8F0;
            }}
            #tabBtn[active="true"] {{
                background: #212634;
                color: #F8FAFC;
            }}
            #modernInput {{
                background: #0E1016;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 8px;
                padding: 0 10px;
                color: #F1F5F9;
                font-size: 12px;
            }}
            #modernInput:focus {{
                border: 1px solid #3B82F6;
            }}
            #modernEditor {{
                background: #0E1016;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 9px;
                padding: 8px 10px;
                color: #E2E8F0;
                font-size: 12px;
                selection-background-color: #2563EB;
            }}
            #modernEditor:focus {{
                border: 1px solid #3B82F6;
            }}
            #iconBtn {{
                background: #202430;
                border: 1px solid rgba(255, 255, 255, 0.07);
                border-radius: 8px;
            }}
            #iconBtn:hover {{
                background: #2A3040;
            }}
            #verifyBtn {{
                background: #2563EB;
                border: none;
                border-radius: 8px;
                color: #FFFFFF;
                font-size: 12px;
                font-weight: 600;
                padding: 0 13px;
            }}
            #verifyBtn:hover {{
                background: #3B82F6;
            }}
            #verifyBtn:disabled {{
                background: #1E293B;
                color: #64748B;
            }}
            #verifyBtn[state="ok"] {{
                background: #059669;
            }}
            #verifyBtn[state="err"] {{
                background: #DC2626;
            }}
            #testHint {{
                font-size: 11px;
                font-weight: 600;
                color: #94A3B8;
            }}
            #segBtn {{
                background: #0E1016;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 7px;
                color: #8B95A7;
                font-size: 11.5px;
                font-weight: 600;
                padding: 0 10px;
            }}
            #segBtn:hover {{
                color: #E2E8F0;
                border: 1px solid rgba(255, 255, 255, 0.16);
            }}
            #segBtn[active="true"] {{
                background: rgba(59, 130, 246, 0.20);
                border: 1px solid #3B82F6;
                color: #93C5FD;
            }}
            #ghostBtn {{
                background: transparent;
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 7px;
                color: #94A3B8;
                font-size: 11.5px;
                padding: 0 9px;
            }}
            #ghostBtn:hover {{
                background: rgba(255, 255, 255, 0.06);
                color: #E2E8F0;
            }}
            QScrollBar:vertical {{
                background: transparent;
                width: 6px;
                margin: 4px 2px 4px 0;
            }}
            QScrollBar::handle:vertical {{
                background: rgba(255, 255, 255, 0.16);
                border-radius: 3px;
                min-height: 20px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: rgba(255, 255, 255, 0.28);
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0;
            }}
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
                background: none;
            }}
            """
        )

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(load_app_icon(), self)
        self.tray.setToolTip("DeepSeek Voice")
        menu = QMenu()
        open_act = QAction("打开主界面", self)
        open_act.triggered.connect(self._restore_window)
        settings_act = QAction("偏好设置", self)
        settings_act.triggered.connect(self._open_settings_from_tray)
        quit_act = QAction("退出", self)
        quit_act.triggered.connect(self._quit_app)
        menu.addAction(open_act)
        menu.addAction(settings_act)
        menu.addSeparator()
        menu.addAction(quit_act)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(
            lambda reason: self._restore_window()
            if reason == QSystemTrayIcon.ActivationReason.DoubleClick
            else None
        )
        self.tray.show()

    def _connect_signals(self) -> None:
        self.open_settings_btn.clicked.connect(lambda: self._open_settings(0))
        self.setup_go_btn.clicked.connect(self._jump_to_missing_key)
        self.back_btn.clicked.connect(lambda: self._switch_page(0))
        self.min_btn.clicked.connect(self._hide_to_tray)
        self.max_btn.clicked.connect(self._toggle_maximize)
        self.close_btn.clicked.connect(self._hide_to_tray)

        self.tab_api_btn.clicked.connect(lambda: self._switch_settings_tab(0))
        self.tab_prompt_btn.clicked.connect(lambda: self._switch_settings_tab(1))
        self.tab_vocab_btn.clicked.connect(lambda: self._switch_settings_tab(2))

        self.key_input.textChanged.connect(self._persist_settings)
        self.bailian_key_input.textChanged.connect(self._persist_settings)
        self.glossary_edit.textChanged.connect(self._persist_settings)
        self.prompt_edit.textChanged.connect(self._persist_settings)

        self.eye_btn.clicked.connect(self._toggle_key_visibility)
        self.test_btn.clicked.connect(self._run_key_test)
        self.bailian_eye_btn.clicked.connect(self._toggle_bailian_key_visibility)
        self.bailian_test_btn.clicked.connect(self._run_bailian_key_test)
        self.asr_bailian_btn.clicked.connect(lambda: self._set_asr_provider("bailian"))
        self.asr_deepseek_btn.clicked.connect(lambda: self._set_asr_provider("deepseek"))

        self.hk_record_btn.clicked.connect(self._toggle_hotkey_capture)
        self.autostart_switch.clicked.connect(self._on_autostart_toggled)
        self.autolearn_switch.clicked.connect(self._on_autolearn_toggled)
        self.prompt_voice_btn.clicked.connect(lambda: self._set_prompt_mode("voice"))
        self.prompt_organize_btn.clicked.connect(lambda: self._set_prompt_mode("organize"))
        self.prompt_command_btn.clicked.connect(lambda: self._set_prompt_mode("command"))
        self.reset_prompt_btn.clicked.connect(self._reset_current_prompt)

        self.signals.hotkey_start.connect(self._start_recording)
        self.signals.hotkey_stop.connect(self._stop_and_process)
        self.signals.hotkey_cancel.connect(self._cancel_recording)
        self.signals.hotkey_double_tap.connect(self._on_double_tap_organize)
        self.signals.hotkey_command_stop.connect(self._stop_and_run_command)
        self.signals.hotkey_captured.connect(self._on_hotkey_captured)
        self.signals.hotkey_capture_cancelled.connect(self._on_hotkey_capture_cancelled)
        self.signals.audio_level.connect(self.capsule.set_level)
        self.signals.pipeline_done.connect(self._on_pipeline_done)
        self.signals.organize_done.connect(self._on_organize_done)
        self.signals.command_done.connect(self._on_command_done)
        self.signals.pipeline_error.connect(self._on_pipeline_error)
        self.signals.test_done.connect(self._on_test_done)
        self.signals.bailian_test_done.connect(self._on_bailian_test_done)
        self.signals.terms_learned.connect(self._on_terms_learned)

    # ── 页面与 Tab 导航 ──
    def _open_settings(self, tab_idx: int = 0) -> None:
        self._switch_settings_tab(tab_idx)
        self._switch_page(1)

    def _open_settings_from_tray(self) -> None:
        self._restore_window()
        self._open_settings(0)

    def _jump_to_missing_key(self) -> None:
        self._open_settings(0)
        if not self.cfg.get("api_key", "").strip():
            self.key_input.setFocus()
        elif self.cfg.get("asr_provider", "bailian") == "bailian" and not self.cfg.get("bailian_api_key", "").strip():
            self.bailian_key_input.setFocus()

    def _switch_settings_tab(self, index: int) -> None:
        self._settings_tab_idx = index
        self.settings_stack.setCurrentIndex(index)
        for idx, btn in enumerate((self.tab_api_btn, self.tab_prompt_btn, self.tab_vocab_btn)):
            btn.setProperty("active", "true" if idx == index else "false")
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _switch_page(self, index: int) -> None:
        if self.stack.currentIndex() == index:
            return
        if self._capturing_hk and index != 0:
            self.hotkeys.cancel_capture()
            self._on_hotkey_capture_cancelled()

        old_center = self.geometry().center()
        if not self._is_maximized:
            if self.stack.currentIndex() == 0:
                self._home_size = self.size()
            else:
                self._settings_size = self.size()

        self.stack.setCurrentIndex(index)
        in_settings = index == 1
        self.back_btn.setVisible(in_settings)
        self.logo_lbl.setVisible(not in_settings)
        self.title_lbl.setText("设置" if in_settings else "DeepSeek Voice")
        self.status_pill.setVisible(not in_settings)

        if not self._is_maximized:
            target = self._settings_size if in_settings else self._home_size
            self.resize(target)
            new_x = old_center.x() - target.width() // 2
            new_y = max(20, self.y())
            self.move(new_x, new_y)

    def _missing_key_message(self) -> str:
        if not self.cfg.get("api_key", "").strip():
            return "未填写 DeepSeek Key"
        if self.cfg.get("asr_provider", "bailian") == "bailian" and not self.cfg.get("bailian_api_key", "").strip():
            return "未填写阿里云百炼 Key"
        return ""

    def _refresh_home_summary(self) -> None:
        missing_msg = self._missing_key_message()
        if missing_msg:
            self.setup_banner_lbl.setText(missing_msg)
            self.setup_banner.setVisible(True)
            if self._runtime_state == "ready":
                self._set_dot("#F59E0B", "待配置")
        else:
            self.setup_banner.setVisible(False)
            if self._runtime_state == "ready":
                self._set_dot("#10B981", "就绪")

        asr_name = "百炼 ASR" if self.cfg.get("asr_provider", "bailian") == "bailian" else "DeepSeek ASR"
        terms = parse_glossary_text(self.cfg.get("glossary", ""))
        self.vocab_count_lbl.setText(f"{len(terms)} 词")
        self.engine_summary_lbl.setText(f"{asr_name}  ·  词表 {len(terms)} 词")

    def _on_autostart_toggled(self, checked: bool) -> None:
        if not set_autostart_enabled(checked):
            self.autostart_switch.setChecked(not checked)
            self.capsule.show_state("error", "开机自启设置失败", "#EF4444", auto_hide_ms=1800)
        self.autostart_switch.update()

    def _on_autolearn_toggled(self, checked: bool) -> None:
        self.cfg["auto_learn"] = bool(checked)
        save_config(self.cfg)
        self.autolearn_switch.update()

    def _on_terms_learned(self, new_terms: list) -> None:
        current = parse_glossary_text(self.cfg.get("glossary", ""))
        existing_lower = {t.lower() for t in current}
        added: list[str] = []
        for w in new_terms:
            s = str(w).strip()
            if s and s.lower() not in existing_lower:
                existing_lower.add(s.lower())
                current.append(s)
                added.append(s)
        if not added:
            return
        formatted = format_glossary_text(current)
        self.cfg["glossary"] = formatted
        save_config(self.cfg)
        self.glossary_edit.blockSignals(True)
        self.glossary_edit.setPlainText(formatted)
        self.glossary_edit.blockSignals(False)
        self._refresh_home_summary()
        self.capsule.show_state("done", f"已记词：{', '.join(added)}", "#10B981", auto_hide_ms=1500)

    # ── 八方向自由缩放 + 拖拽 + 双击最大化 ──
    def _hit_test_edges(self, pos: QPoint) -> Qt.Edge:
        if self._is_maximized:
            return Qt.Edge(0)
        m = RESIZE_MARGIN + 5
        w, h = self.width(), self.height()
        edges = Qt.Edge(0)
        if pos.x() <= m:
            edges |= Qt.Edge.LeftEdge
        elif pos.x() >= w - m:
            edges |= Qt.Edge.RightEdge
        if pos.y() <= m:
            edges |= Qt.Edge.TopEdge
        elif pos.y() >= h - m:
            edges |= Qt.Edge.BottomEdge
        return edges

    def _update_cursor_for_edges(self, edges: Qt.Edge) -> None:
        if edges in (Qt.Edge.LeftEdge | Qt.Edge.TopEdge, Qt.Edge.RightEdge | Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeFDiagCursor)
        elif edges in (Qt.Edge.RightEdge | Qt.Edge.TopEdge, Qt.Edge.LeftEdge | Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeBDiagCursor)
        elif edges in (Qt.Edge.LeftEdge, Qt.Edge.RightEdge):
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif edges in (Qt.Edge.TopEdge, Qt.Edge.BottomEdge):
            self.setCursor(Qt.CursorShape.SizeVerCursor)
        else:
            self.unsetCursor()

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802, ANN001
        if event.button() == Qt.MouseButton.LeftButton and event.position().toPoint().y() <= 48:
            self._toggle_maximize()
            event.accept()

    def mousePressEvent(self, event) -> None:  # noqa: N802, ANN001
        if event.button() == Qt.MouseButton.LeftButton:
            local_pt = event.position().toPoint()
            edges = self._hit_test_edges(local_pt)
            if edges != Qt.Edge(0):
                if self.windowHandle() is not None and self.windowHandle().startSystemResize(edges):
                    event.accept()
                    return
                self._resize_edges = edges
                self._resize_start_pos = event.globalPosition().toPoint()
                self._resize_start_geo = self.geometry()
                event.accept()
                return

            if not self._is_maximized:
                self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802, ANN001
        global_pt = event.globalPosition().toPoint()
        if self._resize_edges != Qt.Edge(0) and self._resize_start_geo is not None and self._resize_start_pos is not None:
            delta = global_pt - self._resize_start_pos
            geo = self._resize_start_geo.adjusted(0, 0, 0, 0)
            min_w, min_h = self.minimumWidth(), self.minimumHeight()
            if self._resize_edges & Qt.Edge.RightEdge:
                geo.setWidth(max(min_w, self._resize_start_geo.width() + delta.x()))
            if self._resize_edges & Qt.Edge.BottomEdge:
                geo.setHeight(max(min_h, self._resize_start_geo.height() + delta.y()))
            if self._resize_edges & Qt.Edge.LeftEdge:
                new_w = max(min_w, self._resize_start_geo.width() - delta.x())
                geo.setLeft(self._resize_start_geo.right() - new_w)
            if self._resize_edges & Qt.Edge.TopEdge:
                new_h = max(min_h, self._resize_start_geo.height() - delta.y())
                geo.setTop(self._resize_start_geo.bottom() - new_h)
            self.setGeometry(geo)
            event.accept()
            return

        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(global_pt - self._drag_pos)
            event.accept()
            return

        self._update_cursor_for_edges(self._hit_test_edges(event.position().toPoint()))

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802, ANN001
        if self._resize_edges != Qt.Edge(0) and not self._is_maximized:
            if self.stack.currentIndex() == 0:
                self._home_size = self.size()
            else:
                self._settings_size = self.size()
        self._drag_pos = None
        self._resize_edges = Qt.Edge(0)
        self._resize_start_pos = None
        self._resize_start_geo = None

    def _toggle_maximize(self) -> None:
        if not self._is_maximized:
            self._normal_geo = self.geometry()
            self._is_maximized = True
            self.outer.setContentsMargins(0, 0, 0, 0)
            self.shadow.setEnabled(False)
            self.surface.setProperty("maximized", "true")
            self.surface.style().unpolish(self.surface)
            self.surface.style().polish(self.surface)
            self.max_btn.setIcon(make_vector_icon("restore", "#94A3B8", 16))
            screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
            if screen is not None:
                self.setGeometry(screen.availableGeometry())
        else:
            self._is_maximized = False
            self.outer.setContentsMargins(12, 12, 12, 12)
            self.shadow.setEnabled(True)
            self.surface.setProperty("maximized", "false")
            self.surface.style().unpolish(self.surface)
            self.surface.style().polish(self.surface)
            self.max_btn.setIcon(make_vector_icon("max", "#94A3B8", 16))
            if self._normal_geo is not None:
                self.setGeometry(self._normal_geo)

    # ── 快捷键录入与联动展示 ──
    def _toggle_hotkey_capture(self) -> None:
        if self._capturing_hk:
            self.hotkeys.cancel_capture()
            self._on_hotkey_capture_cancelled()
            return
        self._capturing_hk = True
        self.hk_record_btn.setProperty("recording", "true")
        self.hk_record_btn.style().unpolish(self.hk_record_btn)
        self.hk_record_btn.style().polish(self.hk_record_btn)
        self.hk_record_btn.setText("请按键...")
        self.hero_title_lbl.setText("按下新快捷键（Esc 取消）")
        self.hotkeys.begin_capture()

    def _on_hotkey_captured(self, new_spec: str) -> None:
        self._capturing_hk = False
        self.cfg["hotkey"] = new_spec
        save_config(self.cfg)
        self._refresh_hotkey_ui()

    def _on_hotkey_capture_cancelled(self) -> None:
        self._capturing_hk = False
        self._refresh_hotkey_ui()

    def _refresh_hotkey_ui(self) -> None:
        hk_label = format_hotkey_label(self.cfg["hotkey"])
        self.hk_record_btn.setProperty("recording", "false")
        self.hk_record_btn.style().unpolish(self.hk_record_btn)
        self.hk_record_btn.style().polish(self.hk_record_btn)
        self.hk_record_btn.setText(hk_label)
        self.hero_title_lbl.setText("对话快捷键")
        self.badge_single.setText(f"单按 {hk_label}")
        self.badge_double.setText(f"双击 {hk_label}")
        self.badge_hold.setText(f"按住 {hk_label}")

    def _persist_settings(self) -> None:
        self.cfg["api_key"] = self.key_input.text().strip()
        self.cfg["bailian_api_key"] = self.bailian_key_input.text().strip()
        self.cfg["glossary"] = self.glossary_edit.toPlainText().strip()
        if self._prompt_mode == "organize":
            self.cfg["organize_prompt"] = self.prompt_edit.toPlainText()
        elif self._prompt_mode == "command":
            self.cfg["command_prompt"] = self.prompt_edit.toPlainText()
        else:
            self.cfg["prompt"] = self.prompt_edit.toPlainText()
        save_config(self.cfg)
        self._refresh_home_summary()

    def _set_prompt_mode(self, mode: str) -> None:
        target = mode if mode in ("voice", "organize", "command") else "voice"
        if self._prompt_mode == target:
            return
        self._prompt_mode = target
        self._refresh_prompt_mode_ui()

    def _refresh_prompt_mode_ui(self) -> None:
        mode = self._prompt_mode
        self.prompt_voice_btn.setProperty("active", "true" if mode == "voice" else "false")
        self.prompt_organize_btn.setProperty("active", "true" if mode == "organize" else "false")
        self.prompt_command_btn.setProperty("active", "true" if mode == "command" else "false")
        for btn in (self.prompt_voice_btn, self.prompt_organize_btn, self.prompt_command_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        if mode == "organize":
            text = self.cfg.get("organize_prompt", DEFAULT_ORGANIZE_PROMPT)
        elif mode == "command":
            text = self.cfg.get("command_prompt", DEFAULT_COMMAND_PROMPT)
        else:
            text = self.cfg.get("prompt", DEFAULT_PROMPT)
        self.prompt_edit.blockSignals(True)
        self.prompt_edit.setPlainText(text)
        self.prompt_edit.blockSignals(False)

    def _reset_current_prompt(self) -> None:
        if self._prompt_mode == "organize":
            default_text = DEFAULT_ORGANIZE_PROMPT
        elif self._prompt_mode == "command":
            default_text = DEFAULT_COMMAND_PROMPT
        else:
            default_text = DEFAULT_PROMPT
        self.prompt_edit.setPlainText(default_text)

    def _set_asr_provider(self, provider: str) -> None:
        target = "bailian" if provider == "bailian" else "deepseek"
        if self.cfg.get("asr_provider") == target:
            return
        self.cfg["asr_provider"] = target
        save_config(self.cfg)
        self._refresh_asr_ui()
        self._refresh_home_summary()

    def _refresh_asr_ui(self) -> None:
        is_bailian = self.cfg.get("asr_provider", "bailian") == "bailian"
        self.asr_bailian_btn.setProperty("active", "true" if is_bailian else "false")
        self.asr_deepseek_btn.setProperty("active", "false" if is_bailian else "true")
        for btn in (self.asr_bailian_btn, self.asr_deepseek_btn):
            btn.style().unpolish(btn)
            btn.style().polish(btn)
        self.bailian_cfg_box.setVisible(is_bailian)
        self.deepseek_asr_hint.setVisible(not is_bailian)

    def _toggle_key_visibility(self) -> None:
        hidden = self.key_input.echoMode() == QLineEdit.EchoMode.Password
        self.key_input.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        self.eye_btn.setIcon(make_vector_icon("eye_off" if hidden else "eye", "#94A3B8", 16))

    def _toggle_bailian_key_visibility(self) -> None:
        hidden = self.bailian_key_input.echoMode() == QLineEdit.EchoMode.Password
        self.bailian_key_input.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        self.bailian_eye_btn.setIcon(make_vector_icon("eye_off" if hidden else "eye", "#94A3B8", 16))

    def _run_key_test(self) -> None:
        self._persist_settings()
        self.test_btn.setEnabled(False)
        self.test_btn.setText("验证中")
        self.test_btn.setProperty("state", "")
        self.test_btn.style().unpolish(self.test_btn)
        self.test_btn.style().polish(self.test_btn)
        self.ds_test_status.setText("正在连接...")
        self.ds_test_status.setStyleSheet("color: #94A3B8;")

        def worker() -> None:
            ok, msg = test_api_key(self.cfg["api_key"])
            self.signals.test_done.emit(ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ok: bool, msg: str) -> None:
        self.test_btn.setEnabled(True)
        self.test_btn.setText("验证")
        self.test_btn.setProperty("state", "ok" if ok else "err")
        self.test_btn.style().unpolish(self.test_btn)
        self.test_btn.style().polish(self.test_btn)
        self.ds_test_status.setText(msg)
        self.ds_test_status.setStyleSheet(f"color: {'#34D399' if ok else '#F87171'};")
        self.capsule.show_state("done" if ok else "error", msg, "#10B981" if ok else "#EF4444", auto_hide_ms=1600)

    def _run_bailian_key_test(self) -> None:
        self._persist_settings()
        self.bailian_test_btn.setEnabled(False)
        self.bailian_test_btn.setText("验证中")
        self.bailian_test_btn.setProperty("state", "")
        self.bailian_test_btn.style().unpolish(self.bailian_test_btn)
        self.bailian_test_btn.style().polish(self.bailian_test_btn)
        self.bl_test_status.setText("正在连接...")
        self.bl_test_status.setStyleSheet("color: #94A3B8;")

        key = self.cfg.get("bailian_api_key", "")
        base_url = self.cfg.get("bailian_base_url", "")
        model = self.cfg.get("bailian_model", BAILIAN_DEFAULT_MODEL)
        glossary_terms = parse_glossary_text(self.cfg.get("glossary", ""))

        def worker() -> None:
            ok, msg = test_bailian_asr_key(
                key,
                base_url=base_url,
                model=model,
                glossary_terms=glossary_terms,
            )
            self.signals.bailian_test_done.emit(ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_bailian_test_done(self, ok: bool, msg: str) -> None:
        self.bailian_test_btn.setEnabled(True)
        self.bailian_test_btn.setText("验证")
        self.bailian_test_btn.setProperty("state", "ok" if ok else "err")
        self.bailian_test_btn.style().unpolish(self.bailian_test_btn)
        self.bailian_test_btn.style().polish(self.bailian_test_btn)
        self.bl_test_status.setText(msg)
        self.bl_test_status.setStyleSheet(f"color: {'#34D399' if ok else '#F87171'};")
        self.capsule.show_state("done" if ok else "error", msg, "#10B981" if ok else "#EF4444", auto_hide_ms=1800)

    def _set_dot(self, color: str, tip: str) -> None:
        self.status_dot.setStyleSheet(f"background: {color}; border-radius: 3px;")
        self.status_text.setText(tip if len(tip) <= 10 else tip[:10])
        self.status_pill.setToolTip(tip)

    # ── 录音 / Esc取消 / 整理粘贴 / 自动学习词表 ──
    def _start_recording(self) -> None:
        if self._busy or self._capturing_hk or self.recorder.is_recording:
            self.hotkeys.notify_recording_state(self.recorder.is_recording)
            return
        if not self.cfg["api_key"].strip():
            self.hotkeys.notify_recording_state(False)
            self.capsule.show_state("error", "请先填 API Key", "#EF4444", auto_hide_ms=2200)
            self._restore_window()
            self._open_settings(0)
            self.key_input.setFocus()
            return
        if self.cfg.get("asr_provider", "bailian") == "bailian" and not self.cfg.get("bailian_api_key", "").strip():
            self.hotkeys.notify_recording_state(False)
            self.capsule.show_state("error", "请先填百炼 API Key", "#EF4444", auto_hide_ms=2200)
            self._restore_window()
            self._open_settings(0)
            self.bailian_key_input.setFocus()
            return
        try:
            self.recorder.start()
        except Exception as exc:
            self.hotkeys.notify_recording_state(False)
            self.capsule.show_state("error", str(exc), "#EF4444", auto_hide_ms=2400)
            return

        self.hotkeys.notify_recording_state(True)
        self._runtime_state = "recording"
        self._command_mode_visual = False
        self._record_start_ts = time.perf_counter()
        self._record_tick.start()
        self._set_dot("#EF4444", "录音中")
        self.tray.setIcon(load_app_icon(recording=True))
        self.capsule.show_state("listening", "00:00", "#10B981")

    def _cancel_recording(self) -> None:
        if not self.recorder.is_recording:
            return
        self._record_tick.stop()
        self.recorder.stop()
        self.hotkeys.notify_recording_state(False)
        self._command_mode_visual = False
        self._runtime_state = "ready"
        self.tray.setIcon(load_app_icon(recording=False))
        self._refresh_home_summary()
        self.capsule.show_state("error", "已取消", "#F59E0B", auto_hide_ms=800)

    def _update_recording_timer(self) -> None:
        if not self.recorder.is_recording:
            self._record_tick.stop()
            return
        elapsed = time.perf_counter() - self._record_start_ts
        if not self._command_mode_visual and self.hotkeys.is_combo_held and elapsed >= COMMAND_HOLD_THRESHOLD_SEC:
            self._command_mode_visual = True
            self._set_dot("#8B5CF6", "指令中")
        sec = int(elapsed)
        mm, ss = divmod(sec, 60)
        if self._command_mode_visual:
            self.capsule.show_state("listening", f"指令 · {mm:02d}:{ss:02d}", "#8B5CF6")
        else:
            self.capsule.show_state("listening", f"{mm:02d}:{ss:02d}", "#10B981")

    def _stop_and_process(self) -> None:
        if not self.recorder.is_recording:
            return
        self._record_tick.stop()
        wav_bytes, _duration = self.recorder.stop()
        self.hotkeys.notify_recording_state(False)
        self.tray.setIcon(load_app_icon(recording=False))

        if wav_bytes is None:
            self._runtime_state = "ready"
            self._refresh_home_summary()
            reason_msg = "未检测到声音" if self.recorder.last_stop_reason == "silent" else "太短已忽略"
            self.capsule.show_state("error", reason_msg, "#F59E0B", auto_hide_ms=1000)
            return

        self._busy = True
        self._runtime_state = "busy"
        self._set_dot("#3B82F6", "整理中")
        self.capsule.show_state("processing", "整理中", "#3B82F6")

        api_key = self.cfg["api_key"]
        asr_provider = self.cfg.get("asr_provider", "bailian")
        asr_key = self.cfg.get("bailian_api_key", "") if asr_provider == "bailian" else api_key
        bailian_base_url = self.cfg.get("bailian_base_url", "")
        bailian_model = self.cfg.get("bailian_model", BAILIAN_DEFAULT_MODEL)
        prompt = self.cfg["prompt"] or DEFAULT_PROMPT
        glossary_terms = parse_glossary_text(self.cfg.get("glossary", ""))

        def worker() -> None:
            try:
                raw_text = transcribe_wav(
                    asr_key,
                    wav_bytes,
                    provider=asr_provider,
                    glossary_terms=glossary_terms,
                    base_url=bailian_base_url,
                    model=bailian_model,
                )
                if not raw_text:
                    self.signals.pipeline_error.emit("未听清")
                    return
                polished = polish_text(api_key, raw_text, prompt, glossary_terms=glossary_terms)
                self.signals.pipeline_done.emit(polished or raw_text)
            except DeepSeekError as exc:
                self.signals.pipeline_error.emit(str(exc))
            except Exception as exc:
                self.signals.pipeline_error.emit(f"异常：{exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_pipeline_done(self, polished: str) -> None:
        self._busy = False
        self._runtime_state = "ready"
        self._refresh_home_summary()

        if self.isActiveWindow() and (self.key_input.hasFocus() or self.bailian_key_input.hasFocus()):
            QApplication.clipboard().setText(polished)
            self.capsule.show_state("done", "已复制", "#10B981", auto_hide_ms=1000)
            return

        cb = QApplication.clipboard()
        previous_text = cb.text()
        cb.setText(polished)

        threading.Thread(target=simulate_paste, daemon=True).start()
        self.capsule.show_state("done", "已输入", "#10B981", auto_hide_ms=800)

        if previous_text and previous_text != polished:
            QTimer.singleShot(
                550,
                lambda old=previous_text, cur=polished: cb.setText(old) if cb.text() == cur else None,
            )

        if self.cfg.get("auto_learn", True):
            self.vocab_watcher.start_watch(
                api_key=self.cfg["api_key"],
                pasted_text=polished,
                get_existing_terms=lambda: parse_glossary_text(self.cfg.get("glossary", "")),
                on_learned=lambda terms: self.signals.terms_learned.emit(terms),
            )

    def _on_pipeline_error(self, message: str) -> None:
        self._busy = False
        self._runtime_state = "error"
        self._set_dot("#EF4444", "异常")
        self.status_pill.setToolTip(message)
        self.capsule.show_state("error", message, "#EF4444", auto_hide_ms=2600)
        QTimer.singleShot(2600, self._restore_ready_badge)

    def _restore_ready_badge(self) -> None:
        if not self._busy and not self.recorder.is_recording:
            self._runtime_state = "ready"
            self._refresh_home_summary()

    # ── 连按两下热键：复制选中文本 → 逻辑整理 → 粘贴替换 ──
    def _on_double_tap_organize(self) -> None:
        if self.recorder.is_recording:
            self._record_tick.stop()
            self.recorder.stop()
            self.hotkeys.notify_recording_state(False)
            self.tray.setIcon(load_app_icon(recording=False))

        if self._busy or self._capturing_hk or self._copy_poll_timer.isActive():
            return

        if not self.cfg["api_key"].strip():
            self._runtime_state = "ready"
            self._refresh_home_summary()
            self.capsule.show_state("error", "请先填 API Key", "#EF4444", auto_hide_ms=2200)
            self._restore_window()
            self._open_settings(0)
            self.key_input.setFocus()
            return

        cb = QApplication.clipboard()
        self._copy_prev_clip = cb.text()
        self._copy_sentinel = f"__DSV_SEL_{time.time_ns()}__"
        self._copy_poll_attempts = 0
        cb.setText(self._copy_sentinel)

        self._runtime_state = "busy"
        self._set_dot("#3B82F6", "读取选中")
        self.capsule.show_state("processing", "读取选中...", "#3B82F6")
        threading.Thread(target=simulate_copy, daemon=True).start()
        self._copy_poll_timer.start()

    def _poll_selected_clipboard(self) -> None:
        cb = QApplication.clipboard()
        cur = cb.text()
        self._copy_poll_attempts += 1

        if cur == self._copy_sentinel:
            if self._copy_poll_attempts < 10:
                return
            self._copy_poll_timer.stop()
            cb.setText(self._copy_prev_clip)
            self._runtime_state = "ready"
            self._refresh_home_summary()
            self.capsule.show_state("error", "未选中文本", "#F59E0B", auto_hide_ms=1200)
            return

        self._copy_poll_timer.stop()
        selected_text = cur
        prev_clip = self._copy_prev_clip
        cb.setText(prev_clip)

        if not selected_text.strip():
            self._runtime_state = "ready"
            self._refresh_home_summary()
            self.capsule.show_state("error", "未选中文本", "#F59E0B", auto_hide_ms=1200)
            return

        self._busy = True
        self._runtime_state = "busy"
        self._set_dot("#3B82F6", "整理中")
        self.capsule.show_state("processing", "整理中...", "#3B82F6")

        api_key = self.cfg["api_key"]
        organize_prompt = self.cfg.get("organize_prompt") or DEFAULT_ORGANIZE_PROMPT
        glossary_terms = parse_glossary_text(self.cfg.get("glossary", ""))

        def worker() -> None:
            try:
                organized = organize_text(
                    api_key,
                    selected_text,
                    organize_prompt,
                    glossary_terms=glossary_terms,
                )
                self.signals.organize_done.emit(organized or selected_text, prev_clip)
            except DeepSeekError as exc:
                self.signals.pipeline_error.emit(str(exc))
            except Exception as exc:
                self.signals.pipeline_error.emit(f"异常：{exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _on_organize_done(self, organized: str, prev_clip: str) -> None:
        self._busy = False
        self._runtime_state = "ready"
        self._refresh_home_summary()

        cb = QApplication.clipboard()
        cb.setText(organized)

        threading.Thread(target=simulate_paste, daemon=True).start()
        self.capsule.show_state("done", "已整理", "#10B981", auto_hide_ms=900)

        if prev_clip and prev_clip != organized:
            QTimer.singleShot(
                550,
                lambda old=prev_clip, cur=organized: cb.setText(old) if cb.text() == cur else None,
            )

    # ── 按住热键松手：并行抓取选中文本 + 识别口头指令 → 改写替换或直接生成 ──
    def _stop_and_run_command(self) -> None:
        if not self.recorder.is_recording:
            return
        self._record_tick.stop()
        self._command_mode_visual = False
        wav_bytes, _duration = self.recorder.stop()
        self.hotkeys.notify_recording_state(False)
        self.tray.setIcon(load_app_icon(recording=False))

        if wav_bytes is None:
            self._runtime_state = "ready"
            self._refresh_home_summary()
            reason_msg = "未检测到声音" if self.recorder.last_stop_reason == "silent" else "太短已忽略"
            self.capsule.show_state("error", reason_msg, "#F59E0B", auto_hide_ms=1000)
            return

        self._busy = True
        self._runtime_state = "busy"
        self._set_dot("#8B5CF6", "执行指令")
        self.capsule.show_state("processing", "执行指令...", "#8B5CF6")

        cb = QApplication.clipboard()
        prev_clip = cb.text()
        ready_ev = threading.Event()
        ctx = {
            "event": ready_ev,
            "selected": "",
            "prev_clip": prev_clip,
            "sentinel": "",
            "attempts": 0,
        }
        self._cmd_ctx = ctx

        if is_terminal_window_active():
            ready_ev.set()
        else:
            sentinel = f"__DSV_CMD_{time.time_ns()}__"
            ctx["sentinel"] = sentinel
            cb.setText(sentinel)
            threading.Thread(target=simulate_copy, daemon=True).start()
            self._cmd_copy_timer.start()

        api_key = self.cfg["api_key"]
        asr_provider = self.cfg.get("asr_provider", "bailian")
        asr_key = self.cfg.get("bailian_api_key", "") if asr_provider == "bailian" else api_key
        bailian_base_url = self.cfg.get("bailian_base_url", "")
        bailian_model = self.cfg.get("bailian_model", BAILIAN_DEFAULT_MODEL)
        command_prompt = self.cfg.get("command_prompt") or DEFAULT_COMMAND_PROMPT
        glossary_terms = parse_glossary_text(self.cfg.get("glossary", ""))

        def worker() -> None:
            try:
                instruction_text = transcribe_wav(
                    asr_key,
                    wav_bytes,
                    provider=asr_provider,
                    glossary_terms=glossary_terms,
                    base_url=bailian_base_url,
                    model=bailian_model,
                )
                ready_ev.wait(timeout=1.0)
                if not instruction_text or not instruction_text.strip():
                    self.signals.pipeline_error.emit("未听清指令")
                    return
                selected_text = str(ctx.get("selected", ""))
                result_text = execute_voice_command(
                    api_key,
                    instruction_text,
                    selected_text,
                    command_prompt,
                    glossary_terms=glossary_terms,
                )
                if not result_text:
                    self.signals.pipeline_error.emit("未生成内容")
                    return
                self.signals.command_done.emit(result_text, str(ctx.get("prev_clip", "")))
            except DeepSeekError as exc:
                ready_ev.wait(timeout=0.5)
                self.signals.pipeline_error.emit(str(exc))
            except Exception as exc:
                ready_ev.wait(timeout=0.5)
                self.signals.pipeline_error.emit(f"异常：{exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _poll_cmd_clipboard(self) -> None:
        ctx = self._cmd_ctx
        if ctx is None:
            self._cmd_copy_timer.stop()
            return
        cb = QApplication.clipboard()
        cur = cb.text()
        ctx["attempts"] = int(ctx["attempts"]) + 1

        if cur == ctx["sentinel"]:
            if ctx["attempts"] < 10:
                return
            self._cmd_copy_timer.stop()
            cb.setText(ctx["prev_clip"])
            ctx["selected"] = ""
            ctx["event"].set()
            return

        self._cmd_copy_timer.stop()
        ctx["selected"] = cur
        cb.setText(ctx["prev_clip"])
        ctx["event"].set()

    def _on_command_done(self, result_text: str, prev_clip: str) -> None:
        self._busy = False
        self._runtime_state = "ready"
        self._refresh_home_summary()

        cb = QApplication.clipboard()
        cb.setText(result_text)

        threading.Thread(target=simulate_paste, daemon=True).start()
        self.capsule.show_state("done", "已完成", "#10B981", auto_hide_ms=900)

        if prev_clip and prev_clip != result_text:
            QTimer.singleShot(
                550,
                lambda old=prev_clip, cur=result_text: cb.setText(old) if cb.text() == cur else None,
            )

    def _hide_to_tray(self) -> None:
        if self._capturing_hk:
            self.hotkeys.cancel_capture()
            self._on_hotkey_capture_cancelled()
        self.hide()
        if not self._tray_hint_shown:
            self._tray_hint_shown = True
            hk_label = format_hotkey_label(self.cfg["hotkey"])
            self.tray.showMessage(
                "DeepSeek Voice",
                f"后台运行 · 单按 {hk_label} 说话 · 双击整理 · 按住下指令",
                QSystemTrayIcon.MessageIcon.Information,
                1800,
            )

    def _restore_window(self) -> None:
        self.showNormal()
        self.show()
        if not IS_MAC:
            try:
                hwnd = int(self.winId())
                swp_flags = 0x0001 | 0x0002
                ctypes.windll.user32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, swp_flags)
                ctypes.windll.user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, swp_flags)
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass
        self.raise_()
        self.activateWindow()

    def _quit_app(self) -> None:
        self.hotkeys.stop()
        self.capsule.close()
        self.tray.hide()
        QApplication.quit()

    def closeEvent(self, event) -> None:  # noqa: N802, ANN001
        event.ignore()
        self._hide_to_tray()


def _get_desktop_scoped_key() -> str:
    suffix = "default"
    if not IS_MAC:
        try:
            u32 = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            hdesk = u32.GetThreadDesktop(k32.GetCurrentThreadId())
            buf = ctypes.create_unicode_buffer(128)
            needed = ctypes.c_ulong(0)
            if u32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                suffix = "".join(ch if ch.isalnum() else "_" for ch in buf.value) or "default"
        except Exception:
            pass
    return f"eli_deepseek_voice_v2_{suffix}"


def _ensure_pythonw_streams() -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = CONFIG_DIR / "run.log"
    if sys.stdout is None or sys.stderr is None:
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
        if sys.stdout is None:
            sys.stdout = log_file
        if sys.stderr is None:
            sys.stderr = log_file


def main() -> None:
    _ensure_pythonw_streams()
    start_minimized = "--minimized" in sys.argv

    if not IS_MAC:
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("eli.deepseek.voice.1")
        except Exception:
            pass

    app = QApplication(sys.argv)

    instance_key = _get_desktop_scoped_key()
    probe = QLocalSocket()
    probe.connectToServer(instance_key)
    if probe.waitForConnected(150):
        probe.write(b"SHOW")
        probe.waitForBytesWritten(150)
        probe.disconnectFromServer()
        sys.exit(0)

    QLocalServer.removeServer(instance_key)
    ipc_server = QLocalServer()
    ipc_server.listen(instance_key)

    app.setQuitOnLastWindowClosed(False)
    app.setApplicationName("DeepSeek Voice")
    app.setWindowIcon(load_app_icon())
    win = MainWindow()

    screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
    if screen is not None:
        geo = screen.availableGeometry()
        win.move(geo.x() + (geo.width() - win.width()) // 2, geo.y() + (geo.height() - win.height()) // 2)

    def _on_ipc_conn() -> None:
        conn = ipc_server.nextPendingConnection()
        if conn is not None:
            conn.waitForReadyRead(100)
            conn.close()
        win._restore_window()

    ipc_server.newConnection.connect(_on_ipc_conn)

    if not start_minimized:
        win.show()
        win.raise_()
        win.activateWindow()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
