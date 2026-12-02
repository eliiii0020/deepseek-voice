"""语音识别（支持阿里云百炼 Qwen3-ASR / DeepSeek ASR）+ DeepSeek 文本润色与提词客户端."""

from __future__ import annotations

import base64
import io
import json
import re
import time
import urllib.parse
import wave
from concurrent.futures import ThreadPoolExecutor
from typing import Sequence, Tuple

import requests

ASR_ENDPOINT = "https://api.deepseek.com/v1/tools/asr"
CHAT_ENDPOINT = "https://api.deepseek.com/chat/completions"
DEFAULT_MODEL = "deepseek-flash"
FALLBACK_MODEL = "deepseek-chat"
MAX_CHUNK_SECONDS = 110.0

BAILIAN_DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
BAILIAN_DEFAULT_MODEL = "qwen3-asr-flash"
BAILIAN_MAX_CHUNK_SECONDS = 150.0
BAILIAN_MAX_CHUNK_BYTES = 6_500_000
BAILIAN_MAX_HOTWORDS = 50
BAILIAN_MAX_HOTWORDS_CHARS = 260


class DeepSeekError(RuntimeError):
    """面向用户的清晰中文错误."""


def _parse_api_error(resp: requests.Response, stage: str, provider: str = "DeepSeek") -> str:
    code = resp.status_code
    detail = ""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                detail = err.get("message") or ""
            elif isinstance(err, str):
                detail = err
            elif "message" in data:
                detail = str(data["message"])
    except Exception:
        detail = (resp.text or "")[:160].strip()

    if code == 401:
        return f"{stage}失败：{provider} API Key 无效或未填写"
    if code == 402:
        return f"{stage}失败：{provider} 账户余额不足"
    if code == 403:
        return f"{stage}失败：{provider} 无权限或账户欠费（{detail or '403'}）"
    if code == 413:
        return f"{stage}失败：录音文件过大"
    if code == 429:
        return f"{stage}失败：请求过于频繁，请稍后再试"
    if code in (503, 504):
        return f"{stage}失败：{provider} 服务暂时繁忙（{code}）"
    suffix = f"（{detail}）" if detail else ""
    return f"{stage}失败：HTTP {code}{suffix}"


def _split_wav_chunks(
    wav_bytes: bytes,
    max_seconds: float = MAX_CHUNK_SECONDS,
    max_bytes: int | None = None,
) -> list[bytes]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        nframes = wf.getnframes()
        duration = nframes / float(framerate) if framerate > 0 else 0.0

        effective_seconds = max_seconds
        if max_bytes is not None and framerate > 0 and nchannels > 0 and sampwidth > 0:
            bytes_per_sec = framerate * nchannels * sampwidth
            effective_seconds = min(effective_seconds, max(10.0, (max_bytes - 44) / float(bytes_per_sec)))

        if duration <= effective_seconds and (max_bytes is None or len(wav_bytes) <= max_bytes):
            return [wav_bytes]

        frames_per_chunk = int(effective_seconds * framerate)
        chunks: list[bytes] = []
        while True:
            raw = wf.readframes(frames_per_chunk)
            if not raw:
                break
            buf = io.BytesIO()
            with wave.open(buf, "wb") as out:
                out.setnchannels(nchannels)
                out.setsampwidth(sampwidth)
                out.setframerate(framerate)
                out.writeframes(raw)
            chunks.append(buf.getvalue())
        return chunks


def _resolve_bailian_chat_endpoint(base_url: str = "") -> str:
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        raw = BAILIAN_DEFAULT_BASE_URL
    parsed = urllib.parse.urlparse(raw)
    if parsed.path in ("", "/"):
        return f"{raw}/compatible-mode/v1/chat/completions"
    if raw.endswith("/chat/completions"):
        return raw
    if raw.endswith("/compatible-mode"):
        return f"{raw}/v1/chat/completions"
    return f"{raw}/chat/completions"


def _extract_message_text(content) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
            elif item is not None:
                s = str(item).strip()
                if s:
                    parts.append(s)
        return " ".join(parts).strip()
    return str(content or "").strip()


def _transcribe_single_chunk(api_key: str, wav_bytes: bytes, timeout: float = 30.0) -> str:
    headers = {"Authorization": f"Bearer {api_key.strip()}"}
    files = {"file": ("speech.wav", wav_bytes, "audio/wav")}
    try:
        resp = requests.post(ASR_ENDPOINT, headers=headers, files=files, timeout=timeout)
    except requests.Timeout as exc:
        raise DeepSeekError("语音识别超时，请检查网络") from exc
    except requests.RequestException as exc:
        raise DeepSeekError(f"语音识别网络错误：{exc}") from exc

    if resp.status_code != 200:
        raise DeepSeekError(_parse_api_error(resp, "语音识别"))

    try:
        data = resp.json()
    except ValueError as exc:
        raise DeepSeekError("语音识别返回格式异常") from exc
    return str(data.get("text") or "").strip()


def _format_bailian_hotwords(glossary_terms: Sequence[str]) -> str:
    """将词表整理为适合百炼 ASR 上下文长度的热词串（整词截断、去重清洗）."""
    clean_terms: list[str] = []
    seen: set[str] = set()
    for term in glossary_terms:
        w = re.sub(r"[\r\n\t]+", " ", str(term or "")).strip()
        if not w:
            continue
        key = w.lower()
        if key in seen:
            continue
        seen.add(key)
        clean_terms.append(w)
        if len(clean_terms) >= BAILIAN_MAX_HOTWORDS:
            break

    if not clean_terms:
        return ""

    parts: list[str] = []
    total = 0
    for w in clean_terms:
        add_len = len(w) + (1 if parts else 0)
        if total + add_len > BAILIAN_MAX_HOTWORDS_CHARS:
            break
        parts.append(w)
        total += add_len
    return "、".join(parts)


def _build_bailian_payload(
    data_uri: str,
    *,
    model: str = BAILIAN_DEFAULT_MODEL,
    glossary_terms: Sequence[str] = (),
    include_glossary: bool = True,
) -> dict:
    messages: list[dict] = []
    if include_glossary:
        hotwords_text = _format_bailian_hotwords(glossary_terms)
        if hotwords_text:
            # 百炼 qwen3-asr-flash OpenAI 兼容接口要求 system.content 为多模态数组
            messages.append(
                {
                    "role": "system",
                    "content": [{"type": "text", "text": hotwords_text}],
                }
            )

    messages.append(
        {
            "role": "user",
            "content": [{"type": "input_audio", "input_audio": {"data": data_uri}}],
        }
    )

    return {
        "model": (model or BAILIAN_DEFAULT_MODEL).strip() or BAILIAN_DEFAULT_MODEL,
        "messages": messages,
        "stream": False,
        "asr_options": {"enable_itn": True},
    }


def _transcribe_bailian_chunk(
    api_key: str,
    wav_bytes: bytes,
    glossary_terms: Sequence[str] = (),
    base_url: str = "",
    model: str = BAILIAN_DEFAULT_MODEL,
    timeout: float = 45.0,
) -> str:
    endpoint = _resolve_bailian_chat_endpoint(base_url)
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }
    data_uri = f"data:audio/wav;base64,{base64.b64encode(wav_bytes).decode('ascii')}"
    payload = _build_bailian_payload(
        data_uri,
        model=model,
        glossary_terms=glossary_terms,
        include_glossary=True,
    )
    has_system = len(payload["messages"]) > 1

    try:
        resp = requests.post(endpoint, headers=headers, json=payload, timeout=timeout)
        # 若带热词上下文触发 400（接口变动或词表内容不兼容），自动降级为纯音频识别，由 DeepSeek 润色词表兜底
        if resp.status_code == 400 and has_system:
            fallback_payload = _build_bailian_payload(
                data_uri,
                model=model,
                include_glossary=False,
            )
            resp = requests.post(endpoint, headers=headers, json=fallback_payload, timeout=timeout)
    except requests.Timeout as exc:
        raise DeepSeekError("百炼语音识别超时，请检查网络") from exc
    except requests.RequestException as exc:
        raise DeepSeekError(f"百炼语音识别网络错误：{exc}") from exc

    if resp.status_code != 200:
        raise DeepSeekError(_parse_api_error(resp, "百炼语音识别", provider="阿里云百炼"))

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise DeepSeekError("百炼语音识别返回格式异常") from exc
    return _extract_message_text(content)


def transcribe_wav(
    api_key: str,
    wav_bytes: bytes,
    *,
    provider: str = "deepseek",
    glossary_terms: Sequence[str] = (),
    base_url: str = "",
    model: str = "",
) -> str:
    key = api_key.strip()
    if provider == "bailian":
        if not key:
            raise DeepSeekError("请先填写阿里云百炼 API Key")
        chunks = _split_wav_chunks(
            wav_bytes,
            max_seconds=BAILIAN_MAX_CHUNK_SECONDS,
            max_bytes=BAILIAN_MAX_CHUNK_BYTES,
        )
        target_model = (model or BAILIAN_DEFAULT_MODEL).strip() or BAILIAN_DEFAULT_MODEL
        if len(chunks) == 1:
            return _transcribe_bailian_chunk(
                key,
                chunks[0],
                glossary_terms=glossary_terms,
                base_url=base_url,
                model=target_model,
            )
        with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
            futures = [
                pool.submit(
                    _transcribe_bailian_chunk,
                    key,
                    chunk,
                    glossary_terms,
                    base_url,
                    target_model,
                )
                for chunk in chunks
            ]
            parts = [f.result() for f in futures]
        return "\n".join(p for p in parts if p).strip()

    if not key:
        raise DeepSeekError("请先填写 DeepSeek API Key")

    chunks = _split_wav_chunks(wav_bytes)
    if len(chunks) == 1:
        return _transcribe_single_chunk(key, chunks[0])

    with ThreadPoolExecutor(max_workers=min(4, len(chunks))) as pool:
        futures = [pool.submit(_transcribe_single_chunk, key, chunk) for chunk in chunks]
        parts = [f.result() for f in futures]
    return "\n".join(p for p in parts if p).strip()


def test_bailian_asr_key(
    api_key: str,
    base_url: str = "",
    model: str = BAILIAN_DEFAULT_MODEL,
    glossary_terms: Sequence[str] = (),
) -> Tuple[bool, str]:
    key = api_key.strip()
    if not key:
        return False, "请先粘贴百炼 API Key"

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 6400)
    data_uri = f"data:audio/wav;base64,{base64.b64encode(buf.getvalue()).decode('ascii')}"

    endpoint = _resolve_bailian_chat_endpoint(base_url)
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    probe_terms = tuple(glossary_terms) if glossary_terms else ("测试",)
    payload = _build_bailian_payload(
        data_uri,
        model=model,
        glossary_terms=probe_terms,
        include_glossary=True,
    )

    t0 = time.perf_counter()
    try:
        resp = requests.post(endpoint, headers=headers, json=payload, timeout=15.0)
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            return True, f"百炼已连通 · {ms} ms"
        return False, _parse_api_error(resp, "百炼验证", provider="阿里云百炼")
    except requests.Timeout:
        return False, "百炼连接超时"
    except requests.RequestException as exc:
        return False, f"百炼网络错误：{exc}"


def _strip_wrapper_tags(text: str) -> str:
    cleaned = text.strip()
    for tag in ("transcript", "text", "result", "output", "selected_text"):
        open_tag = f"<{tag}>"
        close_tag = f"</{tag}>"
        if cleaned.startswith(open_tag) and cleaned.endswith(close_tag):
            cleaned = cleaned[len(open_tag) : -len(close_tag)].strip()
    return cleaned


def _chat_request(
    api_key: str,
    messages: list[dict[str, str]],
    max_tokens: int = 2048,
    temperature: float = 0.2,
    timeout: float = 30.0,
) -> requests.Response:
    headers = {
        "Authorization": f"Bearer {api_key.strip()}",
        "Content-Type": "application/json",
    }

    def _call(target_model: str) -> requests.Response:
        payload = {
            "model": target_model,
            "thinking": {"type": "disabled"},
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": messages,
        }
        return requests.post(CHAT_ENDPOINT, headers=headers, json=payload, timeout=timeout)

    resp = _call(DEFAULT_MODEL)
    if resp.status_code in (400, 404):
        resp = _call(FALLBACK_MODEL)
    return resp


def polish_text(
    api_key: str,
    raw_text: str,
    system_prompt: str,
    glossary_terms: Sequence[str] = (),
    timeout: float = 30.0,
) -> str:
    """润色转写文本；词表放在 user 消息中以保持 system 前缀缓存 100% 命中."""
    key = api_key.strip()
    if not key:
        raise DeepSeekError("请先填写 DeepSeek API Key")
    if not raw_text.strip():
        return ""

    clean_terms = [t.strip() for t in glossary_terms if t and t.strip()]
    if clean_terms:
        joined = "、".join(clean_terms[:150])
        user_payload = f"<glossary>{joined}</glossary>\n<transcript>\n{raw_text.strip()}\n</transcript>"
    else:
        user_payload = f"<transcript>\n{raw_text.strip()}\n</transcript>"

    try:
        resp = _chat_request(
            key,
            messages=[
                {"role": "system", "content": system_prompt.strip()},
                {"role": "user", "content": user_payload},
            ],
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise DeepSeekError("文本润色超时，请检查网络") from exc
    except requests.RequestException as exc:
        raise DeepSeekError(f"文本润色网络错误：{exc}") from exc

    if resp.status_code != 200:
        raise DeepSeekError(_parse_api_error(resp, "文本润色"))

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise DeepSeekError("文本润色返回格式异常") from exc
    return _strip_wrapper_tags(str(content or ""))


def organize_text(
    api_key: str,
    selected_text: str,
    system_prompt: str,
    glossary_terms: Sequence[str] = (),
    timeout: float = 45.0,
) -> str:
    """对鼠标选中的已有文本进行深度逻辑梳理与规范化分段输出."""
    key = api_key.strip()
    if not key:
        raise DeepSeekError("请先填写 DeepSeek API Key")
    if not selected_text.strip():
        return ""

    clean_terms = [t.strip() for t in glossary_terms if t and t.strip()]
    if clean_terms:
        joined = "、".join(clean_terms[:150])
        user_payload = f"<glossary>{joined}</glossary>\n<text>\n{selected_text.strip()}\n</text>"
    else:
        user_payload = f"<text>\n{selected_text.strip()}\n</text>"

    try:
        resp = _chat_request(
            key,
            messages=[
                {"role": "system", "content": system_prompt.strip()},
                {"role": "user", "content": user_payload},
            ],
            max_tokens=4096,
            temperature=0.2,
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise DeepSeekError("文本整理超时，请检查网络") from exc
    except requests.RequestException as exc:
        raise DeepSeekError(f"文本整理网络错误：{exc}") from exc

    if resp.status_code != 200:
        raise DeepSeekError(_parse_api_error(resp, "文本整理"))

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise DeepSeekError("文本整理返回格式异常") from exc
    return _strip_wrapper_tags(str(content or ""))


def execute_voice_command(
    api_key: str,
    instruction_text: str,
    selected_text: str,
    system_prompt: str,
    glossary_terms: Sequence[str] = (),
    timeout: float = 45.0,
) -> str:
    """根据按住热键说出的口头指令，改写选中文本或直接生成内容."""
    key = api_key.strip()
    if not key:
        raise DeepSeekError("请先填写 DeepSeek API Key")
    if not instruction_text.strip():
        return ""

    blocks: list[str] = []
    clean_terms = [t.strip() for t in glossary_terms if t and t.strip()]
    if clean_terms:
        blocks.append(f"<glossary>{'、'.join(clean_terms[:150])}</glossary>")
    if selected_text and selected_text.strip():
        blocks.append(f"<selected_text>\n{selected_text.strip()}\n</selected_text>")
    blocks.append(f"<instruction>\n{instruction_text.strip()}\n</instruction>")
    user_payload = "\n".join(blocks)

    try:
        resp = _chat_request(
            key,
            messages=[
                {"role": "system", "content": system_prompt.strip()},
                {"role": "user", "content": user_payload},
            ],
            max_tokens=4096,
            temperature=0.3,
            timeout=timeout,
        )
    except requests.Timeout as exc:
        raise DeepSeekError("指令执行超时，请检查网络") from exc
    except requests.RequestException as exc:
        raise DeepSeekError(f"指令执行网络错误：{exc}") from exc

    if resp.status_code != 200:
        raise DeepSeekError(_parse_api_error(resp, "指令执行"))

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise DeepSeekError("指令执行返回格式异常") from exc
    return _strip_wrapper_tags(str(content or ""))


TERM_EXTRACT_PROMPT = """你是语音输入法的“个人词表学习器”。
比较 <before>（语音识别刚粘贴的文本）与 <after>（用户手动修改后的文本），判断用户是否把某个同音错字/谐音词修正为了专有名词。

规则：
1. 只提取真正的【人名、品牌/产品名、项目名、游戏/行业黑话、中英专有缩写】（例如把“深度求索”或“地普西克”改成“DeepSeek”，提取 "DeepSeek"；把“吉特哈布”改成“GitHub”，提取 "GitHub"）。
2. 忽略普通日常词汇改写、语气调整、删减句子或标点变化。如果不确定是不是专有词，宁缺毋滥，返回 []。
3. 单个词长度不超过 16 个字符，不要已在 <existing> 中的词。
4. 只输出严格的 JSON 字符串数组，例如 ["DeepSeek"] 或 []，绝不输出任何其他文字。"""


def extract_corrected_terms(
    api_key: str,
    before_text: str,
    after_text: str,
    existing_terms: Sequence[str] = (),
) -> list[str]:
    """从用户的改字前后对比中静默提炼新专有词."""
    key = api_key.strip()
    if not key or not before_text.strip() or not after_text.strip():
        return []
    if before_text.strip() == after_text.strip():
        return []

    existing_set = {t.strip().lower() for t in existing_terms if t.strip()}
    user_msg = (
        f"<existing>{', '.join(existing_terms[:100])}</existing>\n"
        f"<before>{before_text.strip()}</before>\n"
        f"<after>{after_text.strip()}</after>"
    )
    try:
        resp = _chat_request(
            key,
            messages=[
                {"role": "system", "content": TERM_EXTRACT_PROMPT},
                {"role": "user", "content": user_msg},
            ],
            max_tokens=96,
            temperature=0.0,
            timeout=12.0,
        )
        if resp.status_code != 200:
            return []
        content = str(resp.json()["choices"][0]["message"]["content"] or "").strip()
        match = re.search(r"\[.*\]", content, re.DOTALL)
        if not match:
            return []
        arr = json.loads(match.group(0))
        if not isinstance(arr, list):
            return []
        result: list[str] = []
        for item in arr:
            if isinstance(item, str):
                w = item.strip()
                if 1 < len(w) <= 16 and w.lower() not in existing_set:
                    existing_set.add(w.lower())
                    result.append(w)
        return result[:3]
    except Exception:
        return []


def test_api_key(api_key: str) -> Tuple[bool, str]:
    key = api_key.strip()
    if not key:
        return False, "请先粘贴 DeepSeek API Key"

    t0 = time.perf_counter()
    try:
        resp = _chat_request(
            key,
            messages=[{"role": "user", "content": "回复OK"}],
            max_tokens=8,
            temperature=0.0,
            timeout=15.0,
        )
        ms = int((time.perf_counter() - t0) * 1000)
        if resp.status_code == 200:
            return True, f"已连通 · {ms} ms"
        return False, _parse_api_error(resp, "验证")
    except requests.Timeout:
        return False, "连接超时"
    except requests.RequestException as exc:
        return False, f"网络错误：{exc}"
