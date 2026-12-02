"""跨平台自定义快捷键录制、智能混合触发、系统底层吞键拦截（防漏打字符）与自动粘贴."""

from __future__ import annotations

import platform
import queue
import threading
import time
from typing import Callable, Optional

from pynput import keyboard

IS_MAC = platform.system() == "Darwin"
COMMAND_HOLD_THRESHOLD_SEC = 0.40
DOUBLE_TAP_WINDOW_SEC = 0.42

# Win32 键盘消息常量
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
LLKHF_INJECTED = 0x00000010

LEGACY_MAP = {
    "alt_grave": "alt+grave",
    "alt_space": "alt+space",
}

MOD_ORDER = ("ctrl", "alt", "shift", "cmd", "win")

SINGLE_MOD_TOKENS = frozenset(
    {"ctrl", "ctrl_r", "alt", "alt_r", "shift", "shift_r", "cmd", "cmd_r", "win"}
)

DISPLAY_NAMES = {
    "ctrl": "Ctrl",
    "ctrl_r": "右 Ctrl",
    "alt": "Option" if IS_MAC else "Alt",
    "alt_r": "右 Option" if IS_MAC else "右 Alt",
    "shift": "Shift",
    "shift_r": "右 Shift",
    "cmd": "Cmd",
    "cmd_r": "右 Cmd",
    "win": "Win",
    "space": "Space",
    "caps_lock": "CapsLock",
    "tab": "Tab",
    "grave": "`",
    "enter": "Enter",
    "backspace": "Backspace",
}

WIN_VK_MAP: dict[int, tuple[str, str, bool]] = {
    0xA2: ("ctrl", "ctrl", True),     # VK_LCONTROL
    0xA3: ("ctrl_r", "ctrl", True),   # VK_RCONTROL
    0x11: ("ctrl", "ctrl", True),     # VK_CONTROL
    0xA4: ("alt", "alt", True),       # VK_LMENU
    0xA5: ("alt_r", "alt", True),     # VK_RMENU
    0x12: ("alt", "alt", True),       # VK_MENU
    0xA0: ("shift", "shift", True),   # VK_LSHIFT
    0xA1: ("shift_r", "shift", True), # VK_RSHIFT
    0x10: ("shift", "shift", True),   # VK_SHIFT
    0x5B: ("win", "win", True),       # VK_LWIN
    0x5C: ("win", "win", True),       # VK_RWIN
    0x1B: ("esc", "esc", False),
    0x20: ("space", "space", False),
    0x14: ("caps_lock", "caps_lock", False),
    0x09: ("tab", "tab", False),
    0x0D: ("enter", "enter", False),
    0x08: ("backspace", "backspace", False),
    186: (";", ";", False),
    187: ("=", "=", False),
    188: (",", ",", False),
    189: ("-", "-", False),
    190: (".", ".", False),
    191: ("/", "/", False),
    192: ("grave", "grave", False),
    219: ("[", "[", False),
    220: ("\\", "\\", False),
    221: ("]", "]", False),
    222: ("'", "'", False),
}

# macOS Carbon 硬件虚拟键码映射（避免 Option 组合键或中文输入法下 key.char 变形导致热键失效）
MAC_VK_MAP: dict[int, tuple[str, str, bool]] = {
    0: ("a", "a", False),
    1: ("s", "s", False),
    2: ("d", "d", False),
    3: ("f", "f", False),
    4: ("h", "h", False),
    5: ("g", "g", False),
    6: ("z", "z", False),
    7: ("x", "x", False),
    8: ("c", "c", False),
    9: ("v", "v", False),
    11: ("b", "b", False),
    12: ("q", "q", False),
    13: ("w", "w", False),
    14: ("e", "e", False),
    15: ("r", "r", False),
    16: ("y", "y", False),
    17: ("t", "t", False),
    18: ("1", "1", False),
    19: ("2", "2", False),
    20: ("3", "3", False),
    21: ("4", "4", False),
    22: ("6", "6", False),
    23: ("5", "5", False),
    24: ("=", "=", False),
    25: ("9", "9", False),
    26: ("7", "7", False),
    27: ("-", "-", False),
    28: ("8", "8", False),
    29: ("0", "0", False),
    30: ("]", "]", False),
    31: ("o", "o", False),
    32: ("u", "u", False),
    33: ("[", "[", False),
    34: ("i", "i", False),
    35: ("p", "p", False),
    36: ("enter", "enter", False),
    37: ("l", "l", False),
    38: ("j", "j", False),
    39: ("'", "'", False),
    40: ("k", "k", False),
    41: (";", ";", False),
    42: ("\\", "\\", False),
    43: (",", ",", False),
    44: ("/", "/", False),
    45: ("n", "n", False),
    46: ("m", "m", False),
    47: (".", ".", False),
    48: ("tab", "tab", False),
    49: ("space", "space", False),
    50: ("grave", "grave", False),
    51: ("backspace", "backspace", False),
    53: ("esc", "esc", False),
    57: ("caps_lock", "caps_lock", False),
    122: ("f1", "f1", False),
    120: ("f2", "f2", False),
    99: ("f3", "f3", False),
    118: ("f4", "f4", False),
    96: ("f5", "f5", False),
    97: ("f6", "f6", False),
    98: ("f7", "f7", False),
    100: ("f8", "f8", False),
    101: ("f9", "f9", False),
    109: ("f10", "f10", False),
    103: ("f11", "f11", False),
    111: ("f12", "f12", False),
    105: ("f13", "f13", False),
    107: ("f14", "f14", False),
    113: ("f15", "f15", False),
    106: ("f16", "f16", False),
    64: ("f17", "f17", False),
    79: ("f18", "f18", False),
    80: ("f19", "f19", False),
    90: ("f20", "f20", False),
}


def normalize_hotkey_spec(spec: str) -> str:
    s = (spec or "f2").strip().lower()
    return LEGACY_MAP.get(s, s) or "f2"


def format_hotkey_label(spec: str) -> str:
    spec = normalize_hotkey_spec(spec)
    parts = [p for p in spec.split("+") if p]
    labels: list[str] = []
    for p in parts:
        if p in DISPLAY_NAMES:
            labels.append(DISPLAY_NAMES[p])
        elif p.startswith("f") and p[1:].isdigit():
            labels.append(p.upper())
        elif len(p) == 1:
            labels.append(p.upper())
        else:
            labels.append(p.capitalize())
    return " + ".join(labels) if labels else "F2"


def _identify_win_vk(vk: int) -> Optional[tuple[str, str, bool]]:
    if vk in WIN_VK_MAP:
        return WIN_VK_MAP[vk]
    if 0x70 <= vk <= 0x87:  # F1..F24
        fn = f"f{vk - 0x70 + 1}"
        return (fn, fn, False)
    if 65 <= vk <= 90:
        c = chr(vk).lower()
        return (c, c, False)
    if 48 <= vk <= 57:
        c = chr(vk)
        return (c, c, False)
    return None


def _identify_key(key: object) -> Optional[tuple[str, str, bool]]:
    """跨平台识别 pynput Key 对象（macOS & 单元测试使用）."""
    if key in (keyboard.Key.ctrl, keyboard.Key.ctrl_l):
        return ("ctrl", "ctrl", True)
    if key == keyboard.Key.ctrl_r:
        return ("ctrl_r", "ctrl", True)
    if key in (keyboard.Key.alt, keyboard.Key.alt_l):
        return ("alt", "alt", True)
    if key in (keyboard.Key.alt_r, getattr(keyboard.Key, "alt_gr", None)):
        return ("alt_r", "alt", True)
    if key in (keyboard.Key.shift, keyboard.Key.shift_l):
        return ("shift", "shift", True)
    if key == keyboard.Key.shift_r:
        return ("shift_r", "shift", True)
    if key in (keyboard.Key.cmd, getattr(keyboard.Key, "cmd_l", None)):
        tok = "cmd" if IS_MAC else "win"
        return (tok, tok, True)
    if key == getattr(keyboard.Key, "cmd_r", None):
        tok = "cmd_r" if IS_MAC else "win"
        base = "cmd" if IS_MAC else "win"
        return (tok, base, True)

    if key == keyboard.Key.esc:
        return ("esc", "esc", False)
    if key == keyboard.Key.space:
        return ("space", "space", False)
    if key == keyboard.Key.caps_lock:
        return ("caps_lock", "caps_lock", False)
    if key == keyboard.Key.tab:
        return ("tab", "tab", False)
    if key == keyboard.Key.enter:
        return ("enter", "enter", False)
    if key == keyboard.Key.backspace:
        return ("backspace", "backspace", False)

    name = getattr(key, "name", "") or ""
    if name.startswith("f") and name[1:].isdigit():
        return (name.lower(), name.lower(), False)

    if isinstance(key, keyboard.KeyCode):
        vk = getattr(key, "vk", None)
        ch = getattr(key, "char", None)
        if ch in ("`", "~", "·") or (not IS_MAC and vk == 192) or (IS_MAC and vk == 50):
            return ("grave", "grave", False)
        if vk is not None:
            res = MAC_VK_MAP.get(vk) if IS_MAC else _identify_win_vk(vk)
            if res is not None:
                return res
        if ch and len(ch) == 1 and ch.isprintable():
            c = ch.lower()
            return (c, c, False)
    return None


class GlobalHotkeyManager:
    """智能混合热键 + 底层吞键拦截（命中触发键或录音按 Esc 时绝不往输入框漏字符）."""

    def __init__(
        self,
        on_start: Callable[[], None],
        on_stop: Callable[[], None],
        on_cancel: Callable[[], None],
        on_captured: Callable[[str], None],
        on_capture_cancel: Callable[[], None],
        on_double_tap: Optional[Callable[[], None]] = None,
        on_command_stop: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_start = on_start
        self._on_stop = on_stop
        self._on_cancel = on_cancel
        self._on_captured = on_captured
        self._on_capture_cancel = on_capture_cancel
        self._on_double_tap = on_double_tap
        self._on_command_stop = on_command_stop

        self._spec = "f2"
        self._req_mods: set[str] = set()
        self._req_main: str = "f2"
        self._single_exact_mod: Optional[str] = None

        self._listener: Optional[keyboard.Listener] = None
        self._held_exact_mods: set[str] = set()
        self._held_base_mods: set[str] = set()

        self._combo_down = False
        self._suppressing_main_tok: Optional[str] = None
        self._recording_active = False
        self._starting_session = False
        self._handsfree_locked = False
        self._press_ts = 0.0
        self._stop_triggered_on_press = False

        self._capturing = False
        self._capture_candidate_mod: Optional[str] = None
        self._capture_saw_other_key = False

        # 异步派发队列：保证底层系统钩子回调 <1ms 返回，绝不阻塞系统键盘输入
        self._action_queue: queue.SimpleQueue[Optional[Callable[[], None]]] = queue.SimpleQueue()
        self._worker_thread: Optional[threading.Thread] = None

        self.configure("f2")

    def configure(self, spec: str) -> None:
        spec = normalize_hotkey_spec(spec)
        self._spec = spec
        self._combo_down = False
        self._suppressing_main_tok = None
        self._starting_session = False
        self._handsfree_locked = False
        self._stop_triggered_on_press = False

        parts = [p for p in spec.split("+") if p]
        if len(parts) == 1 and parts[0] in SINGLE_MOD_TOKENS:
            self._single_exact_mod = parts[0]
            self._req_mods = set()
            self._req_main = ""
        else:
            self._single_exact_mod = None
            self._req_mods = {p for p in parts[:-1]}
            self._req_main = parts[-1] if parts else "f2"

    @property
    def is_combo_held(self) -> bool:
        return self._combo_down and not self._handsfree_locked

    @property
    def is_listener_alive(self) -> bool:
        """返回底层键盘监听线程是否真实存活（macOS 未授辅助功能时线程会立即退出）."""
        if self._listener is None:
            return False
        if not self._listener.is_alive():
            return False
        if IS_MAC:
            # pynput 在未授权时可能短暂存活但 tap=None，同步检查 IS_TRUSTED
            if getattr(self._listener, "IS_TRUSTED", True) is False:
                return False
        return True

    def restart(self) -> None:
        """重新拉起底层监听线程（用于 macOS 授权辅助功能后无需重启软件自动恢复）."""
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None
        if self._worker_thread is None or not self._worker_thread.is_alive():
            self._worker_thread = threading.Thread(target=self._dispatch_loop, daemon=True)
            self._worker_thread.start()
        if IS_MAC:
            self._listener = keyboard.Listener(
                on_press=self._handle_press,
                on_release=self._handle_release,
                darwin_intercept=self._darwin_intercept,
            )
        else:
            self._listener = keyboard.Listener(
                win32_event_filter=self._win32_event_filter,
            )
        self._listener.daemon = True
        self._listener.start()

    def notify_recording_state(self, active: bool) -> None:
        self._recording_active = active
        self._starting_session = False
        if not active:
            self._handsfree_locked = False
            self._stop_triggered_on_press = False

    def begin_capture(self) -> None:
        self._capturing = True
        self._capture_candidate_mod = None
        self._capture_saw_other_key = False
        self._combo_down = False

    def cancel_capture(self) -> None:
        self._capturing = False
        self._capture_candidate_mod = None
        self._capture_saw_other_key = False

    def start(self) -> None:
        if self._listener is not None:
            return
        self._worker_thread = threading.Thread(target=self._dispatch_loop, daemon=True)
        self._worker_thread.start()

        if IS_MAC:
            self._listener = keyboard.Listener(
                on_press=self._handle_press,
                on_release=self._handle_release,
                darwin_intercept=self._darwin_intercept,
            )
        else:
            # Windows 直接在底层 win32_event_filter 统一处理并按需吞键
            self._listener = keyboard.Listener(
                win32_event_filter=self._win32_event_filter,
            )
        self._listener.daemon = True
        self._listener.start()

    def stop(self) -> None:
        self._action_queue.put(None)
        if self._listener is not None:
            try:
                self._listener.stop()
            except Exception:
                pass
            self._listener = None

    def _dispatch_loop(self) -> None:
        while True:
            fn = self._action_queue.get()
            if fn is None:
                break
            try:
                fn()
            except Exception:
                pass

    def _emit(self, fn: Callable[[], None]) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._action_queue.put_nowait(fn)
        else:
            fn()

    # ── 核心状态机：返回 True 表示该按键事件应被系统底层直接吞掉（不漏进输入框） ──
    def _process_token_press(self, exact_tok: str, base_tok: str, is_mod: bool) -> bool:
        if is_mod:
            self._held_exact_mods.add(exact_tok)
            self._held_base_mods.add(base_tok)

        # 1. 录制快捷键模式：吞掉非修饰键和 Esc，防止录入时往别处乱打字
        if self._capturing:
            if exact_tok == "esc":
                self._capturing = False
                self._emit(self._on_capture_cancel)
                return True
            if is_mod:
                if self._capture_candidate_mod is None and len(self._held_exact_mods) == 1:
                    self._capture_candidate_mod = exact_tok
                else:
                    self._capture_saw_other_key = True
                return False

            self._capture_saw_other_key = True
            ordered_mods = [m for m in MOD_ORDER if m in self._held_base_mods]
            new_spec = "+".join([*ordered_mods, exact_tok]) if ordered_mods else exact_tok
            self._capturing = False
            self.configure(new_spec)
            self._emit(lambda s=new_spec: self._on_captured(s))
            return True

        # 2. 录音中按 Esc：吞掉 Esc 并立即取消录音
        if exact_tok == "esc" and (self._recording_active or self._starting_session):
            self._recording_active = False
            self._starting_session = False
            self._handsfree_locked = False
            self._combo_down = False
            self._stop_triggered_on_press = False
            self._emit(self._on_cancel)
            return True

        # 3. 匹配主快捷键
        matched = False
        if self._single_exact_mod is not None:
            if is_mod and exact_tok == self._single_exact_mod and len(self._held_exact_mods) == 1:
                matched = True
        else:
            if not is_mod and exact_tok == self._req_main and self._req_mods == self._held_base_mods:
                matched = True

        if not matched:
            return False

        # 若按住期间系统自动连发重复 keydown，继续吞掉主键避免漏字
        if self._combo_down:
            return not is_mod

        self._combo_down = True
        if not is_mod:
            self._suppressing_main_tok = exact_tok

        session_active = self._recording_active or self._starting_session
        if session_active and self._handsfree_locked:
            elapsed = time.perf_counter() - self._press_ts
            self._handsfree_locked = False
            self._starting_session = False
            self._stop_triggered_on_press = True
            if self._on_double_tap is not None and elapsed <= DOUBLE_TAP_WINDOW_SEC:
                self._recording_active = False
                self._emit(self._on_double_tap)
            else:
                self._emit(self._on_stop)
        elif not session_active:
            self._press_ts = time.perf_counter()
            self._starting_session = True
            self._stop_triggered_on_press = False
            self._handsfree_locked = False
            self._emit(self._on_start)

        # 非修饰键（如 `、F2、Space）一律底层吞掉，绝不打进文本框！修饰键本身不出字，放行以防卡键
        return not is_mod

    def _process_token_release(self, exact_tok: str, base_tok: str, is_mod: bool) -> bool:
        if is_mod:
            self._held_exact_mods.discard(exact_tok)
            still_same_base = any(
                (m == base_tok or m.startswith(base_tok + "_")) for m in self._held_exact_mods
            )
            if not still_same_base:
                self._held_base_mods.discard(base_tok)

        if self._capturing and is_mod:
            if (
                self._capture_candidate_mod == exact_tok
                and not self._capture_saw_other_key
                and not self._held_exact_mods
            ):
                self._capturing = False
                self.configure(exact_tok)
                self._emit(lambda s=exact_tok: self._on_captured(s))
            return False

        should_suppress_up = (not is_mod) and (exact_tok == self._suppressing_main_tok)
        if should_suppress_up:
            self._suppressing_main_tok = None

        if not self._combo_down:
            return should_suppress_up

        released_trigger = False
        if self._single_exact_mod is not None:
            if exact_tok == self._single_exact_mod:
                released_trigger = True
        else:
            if exact_tok == self._req_main or base_tok in self._req_mods:
                released_trigger = True

        if not released_trigger:
            return should_suppress_up

        self._combo_down = False
        if self._stop_triggered_on_press:
            self._stop_triggered_on_press = False
            return should_suppress_up

        if self._recording_active or self._starting_session:
            held_sec = time.perf_counter() - self._press_ts
            if (
                not self._handsfree_locked
                and self._on_command_stop is not None
                and held_sec >= COMMAND_HOLD_THRESHOLD_SEC
            ):
                self._handsfree_locked = False
                self._starting_session = False
                self._recording_active = False
                self._emit(self._on_command_stop)
            else:
                self._handsfree_locked = True

        return should_suppress_up

    # ── Windows 底层 WH_KEYBOARD_LL 过滤器（精准吞键） ──
    def _win32_event_filter(self, msg: int, data) -> bool:  # noqa: ANN001
        # 放行代码模拟粘贴（Ctrl+V）注入的按键事件
        if getattr(data, "flags", 0) & LLKHF_INJECTED:
            return True

        info = _identify_win_vk(int(data.vkCode))
        if info is None:
            return True

        exact_tok, base_tok, is_mod = info
        suppress = False
        if msg in (WM_KEYDOWN, WM_SYSKEYDOWN):
            suppress = self._process_token_press(exact_tok, base_tok, is_mod)
        elif msg in (WM_KEYUP, WM_SYSKEYUP):
            suppress = self._process_token_release(exact_tok, base_tok, is_mod)

        if suppress and self._listener is not None:
            self._listener.suppress_event()
        return True

    # ── macOS / 单元测试兼容回调 ──
    def _sync_mac_modifiers(self, incoming_base: str, is_mod: bool) -> None:
        """与 macOS 硬件修饰键实时状态对齐，自动清理因密码框/锁屏/切窗漏掉的残留修饰键."""
        if not IS_MAC or not self._held_base_mods:
            return
        try:
            import Quartz

            flags = Quartz.CGEventSourceFlagsState(Quartz.kCGEventSourceStateCombinedSessionState)
            flag_map = (
                ("ctrl", Quartz.kCGEventFlagMaskControl),
                ("alt", Quartz.kCGEventFlagMaskAlternate),
                ("shift", Quartz.kCGEventFlagMaskShift),
                ("cmd", Quartz.kCGEventFlagMaskCommand),
            )
            for base, mask in flag_map:
                if is_mod and base == incoming_base:
                    continue
                if base in self._held_base_mods and not (flags & mask):
                    self._held_base_mods.discard(base)
                    self._held_exact_mods = {
                        m for m in self._held_exact_mods if m != base and not m.startswith(base + "_")
                    }
        except Exception:
            pass

    def _darwin_intercept(self, event_type, event):  # noqa: ANN001
        if getattr(self, "_suppress_next_darwin", False):
            self._suppress_next_darwin = False
            return None
        return event

    def _handle_press(self, key: object, *args: object) -> None:
        if args and bool(args[0]):
            self._suppress_next_darwin = False
            return
        info = _identify_key(key)
        if info is None:
            self._suppress_next_darwin = False
            return
        self._sync_mac_modifiers(info[1], info[2])
        self._suppress_next_darwin = self._process_token_press(*info)

    def _handle_release(self, key: object, *args: object) -> None:
        if args and bool(args[0]):
            self._suppress_next_darwin = False
            return
        info = _identify_key(key)
        if info is None:
            self._suppress_next_darwin = False
            return
        self._suppress_next_darwin = self._process_token_release(*info)


def is_terminal_window_active() -> bool:
    """检测当前活动窗口是否为命令行终端（避免无选区探测时发送 Ctrl+C 触发中断）."""
    if IS_MAC:
        return False
    try:
        import ctypes

        u32 = ctypes.windll.user32
        hwnd = u32.GetForegroundWindow()
        if not hwnd:
            return False
        buf = ctypes.create_unicode_buffer(128)
        u32.GetClassNameW(hwnd, buf, 128)
        cls_name = (buf.value or "").strip()
        return cls_name in {
            "CASCADIA_HOSTING_WINDOW_CLASS",
            "ConsoleWindowClass",
            "mintty",
            "PuTTY",
            "VirtualConsoleClass",
        }
    except Exception:
        return False


def _mac_post_cmd_vk(vk: int, delay: float) -> bool:
    """macOS 使用 Quartz 硬件键码直发 Cmd+C/Cmd+V，线程安全且不受中文输入法或残留 Option 键干扰."""
    try:
        import Quartz

        time.sleep(delay)
        src = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        ev_down = Quartz.CGEventCreateKeyboardEvent(src, vk, True)
        ev_up = Quartz.CGEventCreateKeyboardEvent(src, vk, False)
        if ev_down is None or ev_up is None:
            return False
        Quartz.CGEventSetFlags(ev_down, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventSetFlags(ev_up, Quartz.kCGEventFlagMaskCommand)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        time.sleep(0.015)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        return True
    except Exception:
        return False


def simulate_copy() -> None:
    """向当前活动窗口发送复制快捷键（Win: Ctrl+C / Mac: Cmd+C）."""
    if IS_MAC and _mac_post_cmd_vk(0x08, 0.06):
        return

    ctrl = keyboard.Controller()
    modifier = keyboard.Key.cmd if IS_MAC else keyboard.Key.ctrl

    for k in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.shift):
        try:
            ctrl.release(k)
        except Exception:
            pass

    time.sleep(0.06)
    with ctrl.pressed(modifier):
        ctrl.press("c")
        ctrl.release("c")


def simulate_paste() -> None:
    """向当前活动窗口光标处发送粘贴快捷键（Win: Ctrl+V / Mac: Cmd+V）."""
    if IS_MAC and _mac_post_cmd_vk(0x09, 0.08):
        return

    ctrl = keyboard.Controller()
    modifier = keyboard.Key.cmd if IS_MAC else keyboard.Key.ctrl

    for k in (keyboard.Key.alt, keyboard.Key.alt_l, keyboard.Key.alt_r, keyboard.Key.shift):
        try:
            ctrl.release(k)
        except Exception:
            pass

    time.sleep(0.08)
    with ctrl.pressed(modifier):
        ctrl.press("v")
        ctrl.release("v")
