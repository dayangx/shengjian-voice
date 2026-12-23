"""本地中文识别。识别时只在内存里处理音频，不联网或写入录音。"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterator
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    import numpy as np


SAMPLE_RATE = 16_000
# 连读时只复听切点附近。第一次各取 3 秒，缺字时另取较短的窗口交叉核对。
_CONTEXT = 3 * SAMPLE_RATE
_STOPS = str.maketrans("", "", "，。、；")
_NUMBERS = re.compile(r"[\d零〇一二三四五六七八九十百千万亿两]+")

MODEL_SHA256 = {
    "model.int8.onnx": "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "tokens.txt": "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    "silero_vad.onnx": "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
}


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def check_model(model_dir: Path) -> None:
    """避免把丢失、损坏或版本不匹配的文件传入原生识别库。"""
    for name, expected in MODEL_SHA256.items():
        path = model_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"缺少语音模型文件 {path}，请运行 tools/fetch_speech.py")
        if sha256(path) != expected:
            raise ValueError(f"语音模型文件 {path} 校验失败，请重新运行 tools/fetch_speech.py")


def _chunks(samples: np.ndarray) -> Iterator[np.ndarray]:
    """超长口述优先在第 14 至 23 秒最安静的 80 毫秒中间切段。"""
    frame = SAMPLE_RATE * 80 // 1000
    start = SAMPLE_RATE * 14
    end = start + (SAMPLE_RATE * 9 // frame) * frame
    while samples.size > 24 * SAMPLE_RATE:
        frames = samples[start:end].reshape(-1, frame)
        power = (frames * frames).mean(axis=1)
        cut = start + int(power.argmin()) * frame + frame // 2
        yield samples[:cut]
        samples = samples[cut:]
    if samples.size:
        yield samples


class _Transcript(NamedTuple):
    text: str
    tokens: tuple[str, ...]
    times: tuple[float, ...]  # 相对于整条录音的秒数


def _anchor_char(token: str) -> bool:
    return len(token) == 1 and "\u4e00" <= token <= "\u9fff" and not token.isnumeric()


def _anchors(part: _Transcript, cut: float):
    """仅使用能映射回原始字符串、时间单调的相邻词元，避免误切英文和数字。"""
    words, times = part.tokens, part.times
    if (len(words) != len(times) or "".join(words) != part.text
            or any(not math.isfinite(t) for t in times)
            or any(a > b for a, b in zip(times, times[1:]))):
        return
    offset = 0
    for i, (a, b) in enumerate(zip(words, words[1:])):
        offset += len(a)
        if (abs(times[i] - cut) <= .65 and abs(times[i + 1] - cut) <= .65
                and _anchor_char(a) and _anchor_char(b)):
            yield (a, b), times[i], times[i + 1], offset


def _seam(left: _Transcript, right: _Transcript, cut: float) -> tuple[int, int] | None:
    """两段需在相近时刻听到相同的相邻字。重复的短语不作为对齐依据。"""
    first = list(_anchors(left, cut))
    second = list(_anchors(right, cut))
    choices = []
    for pair, start, end, offset in first:
        if sum(key == pair for key, *_ in first) != 1:
            continue
        matches = [t for t in second if t[0] == pair]
        if len(matches) == 1:
            _, start2, end2, offset2 = matches[0]
            drift = max(abs(start - start2), abs(end - end2))
            if drift <= .15:
                distance = abs((start + end + start2 + end2) / 4 - cut)
                choices.append((distance + drift, offset, offset2))
    if not choices:
        return None
    _, a, b = min(choices)
    return a, b


class _Repair(NamedTuple):
    left_end: int
    insert: str
    right_start: int
    adds_words: bool


def _repair(left: _Transcript, right: _Transcript, bridge: _Transcript,
            cut: float) -> _Repair | None:
    """只允许修正断句或补回少量漏字，不替换、删除或重排已识别的内容。"""
    a = _seam(left, bridge, cut - .8)
    b = _seam(bridge, right, cut + .8)
    if a is None or b is None or a[1] >= b[0]:
        return None
    old = left.text[a[0]:] + right.text[:b[1]]
    new = bridge.text[a[1]:b[0]]
    if old == new:
        return None
    # 句号可能是长段解码器强制添加的。保留可能改变否定语义的停顿。
    before, after = old.translate(_STOPS), new.translate(_STOPS)
    if any(ch in old + new for ch in "不没否别未勿无禁非莫"):
        return None
    if _NUMBERS.findall(old) != _NUMBERS.findall(new):
        return None
    if before != after:
        # 只补一个连续缺口。不要从两个不同的时间、金额或英文名拼造第三个结果。
        n = len(after) - len(before)
        if not 1 <= n <= 2:
            return None
        if not any(before == after[:i] + after[i+n:]
                   and all(_anchor_char(c) for c in after[i:i+n])
                   for i in range(len(before) + 1)):
            return None
    return _Repair(a[0], new, b[1], before != after)


class SpeechEngine:
    """复用一份 SenseVoice 和语音检测模型，串行处理多次口述。"""

    def __init__(self, model_dir: Path):
        model_dir = Path(model_dir)
        check_model(model_dir)
        import sherpa_onnx

        self._lock = Lock()
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model_dir / "model.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            language="zh",
            use_itn=True,
            num_threads=4,
        )
        config = sherpa_onnx.VadModelConfig()
        config.silero_vad.model = str(model_dir / "silero_vad.onnx")
        config.silero_vad.threshold = 0.35
        config.silero_vad.min_speech_duration = 0.10
        self._window = config.silero_vad.window_size
        self._vad = sherpa_onnx.VoiceActivityDetector(config, buffer_size_in_seconds=30)

    def _detect(self, samples: np.ndarray) -> bool:
        self._vad.reset()
        for i in range(0, samples.size, self._window):
            self._vad.accept_waveform(samples[i : i + self._window])
            if self._vad.is_speech_detected():
                return True
        self._vad.flush()
        return not self._vad.empty()

    def _has_speech(self, samples: np.ndarray) -> bool:
        import numpy as np

        if self._detect(samples):
            return True
        # 说完即停的短词可能落在不满一窗的尾部。只对一秒内未检出的
        # 音频错开半窗再检测一次。补齐检测帧，解码始终使用原始音频。
        if samples.size > SAMPLE_RATE or samples.size < self._window:
            return False
        offset = self._window // 2
        tail = (-samples.size - offset) % self._window
        return self._detect(np.pad(samples, (offset, tail)))

    def _decode(self, audio: np.ndarray, start: int, end: int) -> _Transcript:
        import numpy as np

        chunk = audio[start:end]
        peak = float(np.abs(chunk).max())
        if 0 < peak < 0.1:
            chunk = chunk * (0.1 / peak)
        stream = self._recognizer.create_stream()
        stream.accept_waveform(SAMPLE_RATE, chunk)
        self._recognizer.decode_stream(stream)
        result = stream.result
        times = tuple(start / SAMPLE_RATE + t for t in (getattr(result, "timestamps", None) or ()))
        return _Transcript(result.text, tuple(getattr(result, "tokens", None) or ()), times)

    def _boundary(self, audio: np.ndarray, left: _Transcript, right: _Transcript,
                  cut: int) -> _Repair | None:
        import numpy as np

        # 切点已有约 200 ms 的静音时，保留原来的断句。
        radius = SAMPLE_RATE // 10
        around = audio[cut - radius:cut + radius]
        if np.mean(around * around) < 1e-6:
            return None

        def listen(radius: int) -> _Repair | None:
            try:
                bridge = self._decode(audio, max(0, cut - radius), min(audio.size, cut + radius))
            except (RuntimeError, ValueError, OSError):
                # 复听失败不应丢失首轮已识别的文字。
                return None
            return _repair(left, right, bridge, cut / SAMPLE_RATE)

        candidate = listen(_CONTEXT)
        # 两种不同长度的局部音频都听到缺字，才补到原文。
        if candidate and candidate.adds_words and listen(_CONTEXT * 3 // 4) != candidate:
            return None
        return candidate

    def transcribe(self, samples: np.ndarray) -> str:
        """输入 16 kHz 单声道、归一化的 float32 数组，未检测到语音时返回空串。"""
        import numpy as np

        audio = np.asarray(samples, dtype=np.float32)
        if audio.ndim != 1 or not np.isfinite(audio).all():
            raise ValueError("需要一维、数值有效的单声道音频")
        audio = np.ascontiguousarray(audio)
        parts = []
        previous = None
        end = begin = 0
        with self._lock:
            for chunk in _chunks(audio):
                start, end = end, end + chunk.size
                peak = float(np.abs(chunk).max())
                if 0.0001 <= peak < 0.1:
                    chunk = chunk * (0.1 / peak)
                current = None
                if peak >= 0.0001 and self._has_speech(chunk):
                    result = self._decode(audio, start, end)
                    if any(c.isalnum() for c in result.text):
                        current = result
                if previous is not None:
                    seam = self._boundary(audio, previous, current, start) if current else None
                    if seam and seam.left_end >= begin:
                        parts.extend((previous.text[begin:seam.left_end], seam.insert))
                        begin = seam.right_start
                    else:
                        parts.append(previous.text[begin:].strip())
                        begin = 0
                previous = current
        if previous is not None:
            parts.append(previous.text[begin:])
        return "".join(parts).strip()
