"""跨平台输入框改错静默观察器（粘贴后 15 秒内检测用户是否手工改了同音专有词）."""

from __future__ import annotations

import difflib
import platform
import re
import subprocess
import threading
import time
from typing import Callable, Optional, Sequence

from deepseek_client import extract_corrected_terms

IS_MAC = platform.system() == "Darwin"


def parse_glossary_text(raw: str) -> list[str]:
    """将词表文本（支持换行、中文逗号、英文逗号、顿号分隔）解析为去重词条列表."""
    parts = re.split(r"[\n,，、;；]+", raw or "")
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        w = p.strip()
        if w and w.lower() not in seen:
            seen.add(w.lower())
            out.append(w)
    return out


def format_glossary_text(terms: Sequence[str]) -> str:
    return "，".join(t.strip() for t in terms if t and t.strip())


def _read_focused_text_win() -> Optional[tuple[str, str]]:
    try:
        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            el = auto.GetFocusedControl()
            if el is None:
                return None
            try:
                if el.IsPassword:
                    return None
            except Exception:
                pass

            sig = f"{el.NativeWindowHandle}:{el.ControlType}:{el.AutomationId}"
            # 优先尝试 ValuePattern
            try:
                vp = el.GetValuePattern()
                if vp is not None:
                    val = vp.Value
                    if isinstance(val, str) and val.strip():
                        return (sig, val[:4000])
            except Exception:
                pass
            # 退回 TextPattern（富文本框 / 现代编辑器 / 聊天框）
            try:
                tp = el.GetTextPattern()
                if tp is not None and tp.DocumentRange is not None:
                    txt = tp.DocumentRange.GetText(4000)
                    if isinstance(txt, str) and txt.strip():
                        return (sig, txt)
            except Exception:
                pass
    except Exception:
        pass
    return None


def _read_focused_text_mac() -> Optional[tuple[str, str]]:
    """优先走原生 Accessibility API（复用辅助功能权限，不弹 System Events 自动化弹窗且零卡顿）."""
    try:
        import ApplicationServices as AS
        from AppKit import NSWorkspace

        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        proc_name = str(front.localizedName() or "mac") if front is not None else "mac"
        pid = int(front.processIdentifier()) if front is not None else 0

        focused = None
        system = AS.AXUIElementCreateSystemWide()
        err, el = AS.AXUIElementCopyAttributeValue(system, AS.kAXFocusedUIElementAttribute, None)
        if err == 0 and el is not None:
            focused = el
        elif pid > 0:
            app_el = AS.AXUIElementCreateApplication(pid)
            err2, el2 = AS.AXUIElementCopyAttributeValue(app_el, AS.kAXFocusedUIElementAttribute, None)
            if err2 == 0 and el2 is not None:
                focused = el2

        if focused is None:
            return None

        err_sr, subrole = AS.AXUIElementCopyAttributeValue(focused, AS.kAXSubroleAttribute, None)
        if err_sr == 0 and str(subrole or "") == "AXSecureTextField":
            return None

        err_v, val = AS.AXUIElementCopyAttributeValue(focused, AS.kAXValueAttribute, None)
        if err_v == 0 and isinstance(val, str) and val.strip():
            return (f"{proc_name}:{pid}", val[:4000])
        return None
    except ImportError:
        pass
    except Exception:
        return None

    # 仅在未安装 PyObjC 时退回 AppleScript
    script = (
        'tell application "System Events"\n'
        "  set fp to first application process whose frontmost is true\n"
        "  set pName to name of fp\n"
        "  set fe to value of attribute \"AXFocusedUIElement\" of fp\n"
        "  set subRole to \"\"\n"
        "  try\n"
        "    set subRole to value of attribute \"AXSubrole\" of fe\n"
        "  end try\n"
        "  if subRole is \"AXSecureTextField\" then return \"\"\n"
        "  set v to value of attribute \"AXValue\" of fe\n"
        "  if v is missing value then return \"\"\n"
        "  return pName & \"::\" & (v as text)\n"
        "end tell"
    )
    try:
        res = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=1.2,
            check=False,
        )
        out = (res.stdout or "").strip()
        if "::" in out:
            proc_name, val = out.split("::", 1)
            if val.strip():
                return (proc_name, val[:4000])
    except Exception:
        pass
    return None


def read_focused_text() -> Optional[tuple[str, str]]:
    return _read_focused_text_mac() if IS_MAC else _read_focused_text_win()


def _extract_edited_region(full_text: str, pasted: str, prefix_anchor: str, suffix_anchor: str) -> Optional[str]:
    """从整段输入框文本中切出与刚粘贴内容对应的局部片段."""
    pasted = pasted.strip()
    full_text = full_text.strip()
    if not full_text or not pasted:
        return None
    if pasted in full_text:
        return pasted  # 完全未改

    # 若记录了粘贴时前后的锚点，优先按前后锚点定位修改后的中间段
    start_idx = 0
    end_idx = len(full_text)
    if prefix_anchor:
        pos = full_text.find(prefix_anchor)
        if pos >= 0:
            start_idx = pos + len(prefix_anchor)
    if suffix_anchor:
        rpos = full_text.rfind(suffix_anchor, start_idx)
        if rpos >= 0:
            end_idx = rpos

    candidate = full_text[start_idx:end_idx].strip()
    if not candidate:
        # 兜底取末尾相近长度窗口
        win_len = min(len(full_text), max(len(pasted) + 24, int(len(pasted) * 1.6)))
        candidate = full_text[-win_len:].strip()

    if abs(len(candidate) - len(pasted)) > max(18, len(pasted)):
        return None

    ratio = difflib.SequenceMatcher(None, pasted, candidate).ratio()
    if 0.45 <= ratio < 0.999:
        return candidate
    return None


class AutoVocabWatcher:
    """每次自动粘贴后启动一个 15 秒静默观察会话，捕捉用户随手改错的专有词."""

    def __init__(self) -> None:
        self._session_id = 0
        self._lock = threading.Lock()

    def start_watch(
        self,
        api_key: str,
        pasted_text: str,
        get_existing_terms: Callable[[], Sequence[str]],
        on_learned: Callable[[list[str]], None],
    ) -> None:
        clean_pasted = (pasted_text or "").strip()
        if len(clean_pasted) < 2 or not api_key.strip():
            return

        with self._lock:
            self._session_id += 1
            my_id = self._session_id

        def worker() -> None:
            time.sleep(0.85)
            with self._lock:
                if my_id != self._session_id:
                    return

            snap0 = read_focused_text()
            if snap0 is None:
                return
            sig0, text0 = snap0

            # 计算粘贴文本在输入框中的前后上下文锚点，便于精准截取用户改字区间
            prefix_anchor = ""
            suffix_anchor = ""
            idx = text0.rfind(clean_pasted)
            if idx >= 0:
                prefix_anchor = text0[max(0, idx - 12) : idx]
                end_p = idx + len(clean_pasted)
                suffix_anchor = text0[end_p : min(len(text0), end_p + 12)]

            last_modified_region: Optional[str] = None

            # 在接下来约 14 秒内采样观察（即便用户改完立刻回车发送清空了输入框，也保留发送前最后一帧修改）
            for _ in range(7):
                time.sleep(2.0)
                with self._lock:
                    if my_id != self._session_id:
                        return
                snap = read_focused_text()
                if snap is None:
                    break
                sig, cur_text = snap
                if sig != sig0:
                    break
                region = _extract_edited_region(cur_text, clean_pasted, prefix_anchor, suffix_anchor)
                if region and region != clean_pasted:
                    last_modified_region = region

            with self._lock:
                if my_id != self._session_id:
                    return

            if not last_modified_region:
                return

            new_terms = extract_corrected_terms(
                api_key=api_key,
                before_text=clean_pasted,
                after_text=last_modified_region,
                existing_terms=get_existing_terms(),
            )
            if new_terms:
                on_learned(new_terms)

        threading.Thread(target=worker, daemon=True).start()
