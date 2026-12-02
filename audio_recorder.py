"""跨平台轻量麦克风录音器（16-bit PCM WAV，无需 numpy，支持 Windows / macOS）."""

from __future__ import annotations

import array
import io
import math
import threading
import wave
from typing import Callable, Optional

import sounddevice as sd

PREFERRED_SAMPLE_RATES = (16000, 48000, 44100, 24000)
MIN_DURATION_SEC = 0.35
# 保守静音门限：过滤纯静音/闭麦/极微弱底噪，避免误触时触发 ASR 热词幻觉
MIN_PEAK_AMP = 120       # 16-bit PCM 满幅 32768 的 ~0.37%（约 -49 dBFS）
MIN_PEAK_RMS = 0.0025    # 任意 50ms 片段的 RMS 门限（约 -52 dBFS）


def _has_audible_signal(chunks: list[bytes]) -> bool:
    peak_amp = 0
    peak_rms = 0.0
    for raw in chunks:
        if len(raw) < 2:
            continue
        samples = array.array("h")
        samples.frombytes(raw[: (len(raw) // 2) * 2])
        if not samples:
            continue
        chunk_peak = max(abs(min(samples)), abs(max(samples)))
        if chunk_peak > peak_amp:
            peak_amp = chunk_peak
        sq = sum(s * s for s in samples) / len(samples)
        rms = math.sqrt(sq) / 32768.0
        if rms > peak_rms:
            peak_rms = rms
        if peak_amp >= MIN_PEAK_AMP and peak_rms >= MIN_PEAK_RMS:
            return True
    return False


class AudioRecorder:
    def __init__(self, on_level: Optional[Callable[[float], None]] = None) -> None:
        self._on_level = on_level
        self._lock = threading.Lock()
        self._stream: Optional[sd.RawInputStream] = None
        self._chunks: list[bytes] = []
        self._samplerate: int = 16000
        self._recording = False
        self.last_stop_reason: str = ""

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    def start(self) -> None:
        with self._lock:
            if self._recording:
                return
            self._chunks = []

            last_err: Optional[Exception] = None
            stream: Optional[sd.RawInputStream] = None
            chosen_rate = 16000

            for attempt in range(2):
                for rate in PREFERRED_SAMPLE_RATES:
                    try:
                        stream = sd.RawInputStream(
                            samplerate=rate,
                            channels=1,
                            dtype="int16",
                            blocksize=int(rate * 0.05),
                            callback=self._callback,
                        )
                        stream.start()
                        chosen_rate = rate
                        break
                    except Exception as exc:
                        last_err = exc
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                pass
                            stream = None
                if stream is not None:
                    break
                # 首次失败时刷新 PortAudio 设备列表（兼容 macOS 蓝牙耳机/麦克风热插拔切换）
                if attempt == 0:
                    try:
                        sd._terminate()
                        sd._initialize()
                    except Exception:
                        break

            if stream is None:
                raise RuntimeError(f"无法打开麦克风：{last_err}")

            self._samplerate = chosen_rate
            self._stream = stream
            self._recording = True
            self.last_stop_reason = ""

    def _callback(self, indata, frames: int, time_info, status) -> None:  # noqa: ANN001
        raw = bytes(indata)
        self._chunks.append(raw)
        if self._on_level is not None and raw:
            samples = array.array("h")
            samples.frombytes(raw)
            if samples:
                sq = sum(s * s for s in samples) / len(samples)
                rms = math.sqrt(sq) / 32768.0
                # 放大到便于视觉反馈的 0..1 区间
                level = min(1.0, rms * 6.0)
                try:
                    self._on_level(level)
                except Exception:
                    pass

    def stop(self) -> tuple[Optional[bytes], float]:
        """停止录音并返回 (wav_bytes, duration_sec)；过短返回 (None, duration)."""
        with self._lock:
            if not self._recording:
                return None, 0.0
            self._recording = False
            stream = self._stream
            self._stream = None
            chunks = self._chunks
            self._chunks = []
            rate = self._samplerate

        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

        pcm = b"".join(chunks)
        n_frames = len(pcm) // 2
        duration = n_frames / float(rate) if rate > 0 else 0.0
        if duration < MIN_DURATION_SEC:
            self.last_stop_reason = "too_short"
            return None, duration
        if not _has_audible_signal(chunks):
            self.last_stop_reason = "silent"
            return None, duration

        self.last_stop_reason = ""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(pcm)
        return buf.getvalue(), duration
