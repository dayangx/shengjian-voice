"""Microphone buffer and live input levels."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from queue import Empty, SimpleQueue
from threading import Event
import time

import numpy as np
import sounddevice as sd


MAX_SECONDS = 180
LEVELS_PER_SECOND = 25
HISTORY_SECONDS = 5
HISTORY = HISTORY_SECONDS * LEVELS_PER_SECOND
CLIP_PEAK = .995
STALE_SECONDS = .5


@dataclass(frozen=True, slots=True)
class Level:
    peak: float
    rms: float

    @classmethod
    def measure(cls, samples):
        return cls(float(np.max(np.abs(samples))),
                   math.sqrt(float(np.dot(samples, samples)) / len(samples)))


@dataclass(frozen=True, slots=True)
class Waveform:
    # An explicit discontinuity has no measurable amplitude.
    levels: tuple[Level | None, ...] = ()
    position: int = 0
    state: str = "waiting"


class _Meter:
    """Only the GUI consumes blocks and computes levels. Never poll a last peak."""

    def __init__(self):
        self.pending = SimpleQueue()
        self.last = time.monotonic()
        self.tail = np.empty(0, np.float32)
        self.levels = deque(maxlen=HISTORY)
        self.position = 0

    def _consume(self, block, received, lost, rate):
        if received - self.last > STALE_SECONDS + len(block) / rate:
            # Do not splice old sound into a new timeline after a stall.
            self.levels.clear()
            self.tail = self.tail[:0]
        self.last = received
        if lost:
            if len(self.tail):
                self.levels.append(Level.measure(self.tail))
                self.position += 1
                self.tail = self.tail[:0]
            self.levels.append(None)
            self.position += 1
        if not len(block):
            return
        samples = np.concatenate((self.tail, block)) if len(self.tail) else block
        size = max(1, round(rate / LEVELS_PER_SECOND))
        end = len(samples) // size * size
        for start in range(max(0, end - HISTORY * size), end, size):
            self.levels.append(Level.measure(samples[start:start + size]))
        self.position += end // size
        self.tail = samples[end:]

    def snapshot(self, rate):
        while True:
            try:
                block, received, lost = self.pending.get_nowait()
            except Empty:
                break
            self._consume(block, received, lost, rate)

        if time.monotonic() - self.last >= STALE_SECONDS:
            self.levels.clear()
            self.tail = self.tail[:0]
            return Waveform((), self.position, "stalled")
        levels = tuple(self.levels)
        position = self.position
        if len(self.tail):
            # Preview the unfinished 40 ms window without committing it twice.
            levels = (*levels, Level.measure(self.tail))[-HISTORY:]
            position += 1
        recent = levels[-LEVELS_PER_SECOND:]
        if not recent:
            return Waveform()
        if None in levels:
            state = "dropped"
        elif max(v.peak for v in recent) >= CLIP_PEAK:
            state = "clipping"
        elif len(recent) == LEVELS_PER_SECOND and max(v.rms for v in recent) < .0025:
            state = "silent" if max(v.peak for v in recent) < .0001 else "quiet"
        else:
            state = "live"
        return Waveform(levels, position, state)


def inputs():
    """优先 WASAPI。用名称和后端保存偏好，避免重启时设备编号变化。"""
    backends = sd.query_hostapis()
    api = next((i for i, a in enumerate(backends)
                if a["name"] == "Windows WASAPI" and a["default_input_device"] >= 0),
               sd.query_devices(kind="input")["hostapi"])
    devices = [(i, d["name"]) for i, d in enumerate(sd.query_devices())
               if d["hostapi"] == api and d["max_input_channels"] > 0]
    devices.sort(key=lambda d: d[0] != backends[api]["default_input_device"])
    return devices


def mono16k(data: np.ndarray, rate: int) -> np.ndarray:
    data = np.asarray(data, dtype=np.float32).reshape(-1)
    if rate == 16000 or not len(data):
        return data
    # 整数倍抽取前先去除高频。非整数倍采用同一低通滤波后线性插值。
    if rate > 16000:
        pos = np.arange(-48, 49)
        h = np.sinc(pos * 14400 / rate) * np.hamming(len(pos))
        data = np.convolve(data, (h / h.sum()).astype(np.float32), mode="same")
        if not rate % 16000:
            return data[::rate // 16000].copy()
    return np.interp(np.arange(0, len(data), rate / 16000),
                     np.arange(len(data)), data).astype(np.float32)


class Capture:
    def __init__(self):
        self.stream = None
        self.rate = 16000
        self.frames = 0
        self.chunks = []
        self.full = Event()
        self._meter = _Meter()
        self.overflow = False

    def _receive(self, data, frames, timing, status):
        underflow = getattr(status, "input_underflow", False)
        lost = status.input_overflow or underflow
        if lost:
            self.overflow = True
        remaining = MAX_SECONDS * self.rate - self.frames
        part = data[:remaining, 0].copy()
        if len(part):
            self.chunks.append(part)
            self.frames += len(part)
            # Share the existing immutable chunk. No analysis or Qt calls here.
            self._meter.pending.put((part[:0] if underflow else part, time.monotonic(), lost))
        if frames >= remaining:
            self.full.set()
            raise sd.CallbackStop

    def waveform(self) -> Waveform:
        return self._meter.snapshot(self.rate)

    def start(self, device):
        if self.stream is not None:
            raise RuntimeError("recording")
        self.rate = int(sd.query_devices(device, "input")["default_samplerate"])
        try:
            self.stream = sd.InputStream(device=device, samplerate=self.rate,
                                         channels=1, dtype="float32", latency="low",
                                         callback=self._receive)
            self.frames = 0
            self.full.clear()
            self.overflow = False
            self._meter = _Meter()
            self.stream.start()
        except Exception:
            self.stop(discard=True)
            raise

    def stop(self, discard=False):
        stream, self.stream = self.stream, None
        try:
            if stream is not None:
                try:
                    stream.abort()
                finally:
                    stream.close()
            return (np.concatenate(self.chunks) if self.chunks and not discard
                    else np.empty(0, dtype=np.float32))
        finally:
            self.chunks.clear()
            self._meter = _Meter()
