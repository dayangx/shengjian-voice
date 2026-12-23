"""短期复测样本。每条独立加密，失败时禁止回退到明文。"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time

import numpy as np

from .speech import SAMPLE_RATE


VERSION = "0.7.0"
KEEP_HOURS = 72
MAX_BYTES = 256 * 1024 * 1024
MAX_ENTRIES = 256
_MAX_FRAMES = SAMPLE_RATE * 180
_MAX_RECORD = _MAX_FRAMES * 4 + 128 * 1024
_NAME = re.compile(r"voice-[0-9a-f]{32}\.(?:dv1|part)")
_MODES = ("原样转写", "AI 断句", "规则整理", "ChatGPT 校对", "ChatGPT 润色", "本机润色")


@dataclass(frozen=True)
class SampleInfo:
    id: str
    created_ns: int
    version: str
    mode: str
    frames: int

    @property
    def filename(self) -> str:
        # 列表中的样本编号也只存于加密记录。文件名不含日期、文本或原编号。
        return "voice-" + sha256(self.id.encode()).hexdigest()[:32] + ".dv1"


@dataclass(repr=False)
class Recording:
    info: SampleInfo
    samples: np.ndarray
    raw: str
    draft: str


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    @classmethod
    def wrap(cls, data: bytes):
        return cls(len(data), ctypes.cast(ctypes.c_char_p(data), ctypes.c_void_p))


if os.name == "nt":
    # 枚举时每条记录都需要解密摘要，复用系统库及其函数签名。
    _crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.GetDriveTypeW.argtypes = (wintypes.LPCWSTR,)
    _kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel.LocalFree.argtypes = (ctypes.c_void_p,)
    _kernel.LocalFree.restype = ctypes.c_void_p
    for _fn in (_crypt.CryptProtectData, _crypt.CryptUnprotectData):
        _fn.argtypes = (ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob))
        _fn.restype = wintypes.BOOL


def _dpapi(data: bytes, *, decrypt=False, entropy=b"") -> bytes:
    """Windows 当前用户 DPAPI，禁止交互，不启用 LOCAL_MACHINE。"""
    fn = _crypt.CryptUnprotectData if decrypt else _crypt.CryptProtectData
    result = _Blob()
    extra = _Blob.wrap(entropy) if entropy else None
    # CRYPTPROTECT_UI_FORBIDDEN
    if not fn(_Blob.wrap(data), None, extra, None, None, 1, result):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        if decrypt:
            ctypes.memset(result.data, 0, result.size)
        _kernel.LocalFree(result.data)


@contextmanager
def _directory(create=False, *, account=False):
    """固定到本机专用目录。逐层拒绝重解析点，持有不共享删除的目录句柄。"""
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if (os.name != "nt" or not local.is_absolute() or ".." in local.parts
            or not re.fullmatch(r"[A-Za-z]:", local.drive)
            or any(local.is_relative_to(os.environ[key]) for key in
                   ("OneDrive", "OneDriveConsumer", "OneDriveCommercial") if os.environ.get(key))):
        raise OSError("复测目录不可用")
    if _kernel.GetDriveTypeW(local.anchor) != 3:  # DRIVE_FIXED
        raise OSError("复测目录必须在本地磁盘")
    app = local / "DayangVoice"
    directory = app / ("plan-account" if account else "audio-cache")
    with ExitStack() as handles:
        for path in [*reversed(directory.parents), directory]:
            if path == Path(local.anchor):
                continue
            if create and path in (app, directory):
                try:
                    path.mkdir()
                except FileExistsError:
                    pass  # 不通过 is_dir 跟随尚未检查的链接。
            # OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS
            handle = _kernel.CreateFileW(str(path), 0, 3, None, 3, 0x02200000, None)
            if handle == wintypes.HANDLE(-1).value:
                error = ctypes.get_last_error()
                if not create and error in (2, 3):
                    yield None
                    return
                raise ctypes.WinError(error)
            handles.callback(_kernel.CloseHandle, handle)
            status = path.lstat()
            if (not stat.S_ISDIR(status.st_mode)
                    or status.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise OSError("复测目录不能使用链接或目录联接")
        yield directory


def _regular(path: Path):
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    if (stat.S_ISREG(status.st_mode) and status.st_nlink == 1
            and not status.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return status
    return None


def _read(path, status, *, full=False):
    # 加密摘要和加密正文共用一个文件。摘要密文作为正文的 DPAPI 附加熵，
    # 避免错配。枚举和定时清理无需解密音频或任何识别文字。
    with path.open("rb") as stream:
        if not os.path.samestat(status, os.fstat(stream.fileno())):
            raise OSError("样本文件已变更")
        length = int.from_bytes(stream.read(4), "little")
        if not 0 < length <= 4096:
            raise OSError("样本格式异常")
        header = stream.read(length)
        try:
            info = SampleInfo(**json.loads(_dpapi(header, decrypt=True)))
            if (not re.fullmatch(r"[0-9a-f]{16}", info.id) or info.filename != path.name
                    or not re.fullmatch(r"\d+\.\d+\.\d+", info.version) or info.mode not in _MODES
                    or type(info.created_ns) is not int or type(info.frames) is not int
                    or not 0 < info.frames <= _MAX_FRAMES):
                raise ValueError
            if not full:
                return info
            body = _dpapi(stream.read(_MAX_RECORD), decrypt=True, entropy=header)
            text, _, audio = body.partition(b"\n")
            raw, draft = json.loads(text)
            samples = np.frombuffer(audio, dtype="<f4")
            if (not isinstance(raw, str) or not isinstance(draft, str)
                    or samples.size != info.frames or not np.isfinite(samples).all()):
                raise ValueError
            return Recording(info, samples.copy(), raw, draft)
        except (TypeError, ValueError, RecursionError):
            raise OSError("样本格式异常") from None


def _scan(directory, *, clear=False, reserve=0):
    if directory is None:
        return [], 0
    cutoff = time.time_ns() - KEEP_HOURS * 3600 * 10**9
    entries = []
    removed = 0
    error = None
    for path in directory.iterdir():
        if not _NAME.fullmatch(path.name):
            continue
        try:
            status = _regular(path)
        except OSError as exc:
            error = exc
            continue
        if not status:
            continue
        created = min(status.st_mtime_ns, getattr(status, "st_birthtime_ns", status.st_ctime_ns))
        info = None
        if not clear and created > cutoff and path.suffix == ".dv1" and status.st_size <= _MAX_RECORD:
            try:
                info = _read(path, status)
                created = min(info.created_ns, created)
            except OSError:
                # 密钥不可用或条目损坏时仍按磁盘时间到期，并计入总容量。
                pass
        entries.append((created, path, status, info))
    available = MAX_BYTES - reserve
    slots = MAX_ENTRIES - (1 if reserve else 0)
    kept = []
    for created, path, status, info in sorted(entries, reverse=True):
        if not clear and created > cutoff and available >= status.st_size and slots > 0:
            available -= status.st_size
            slots -= 1
            if info:
                kept.append(info)
            continue
        try:
            current = _regular(path)
            if current and os.path.samestat(status, current):
                path.unlink()
                removed += 1
        except OSError as exc:
            error = exc  # 单条被占用仍继续清理其他条目。
    if error:
        raise error
    return kept, removed


class AudioCache:
    """调用方在同一后台队列串行执行保存和清理。所有存储失败抛出 OSError。"""

    def save(self, samples: np.ndarray, raw: str, draft: str, mode: str) -> str:
        if (not isinstance(samples, np.ndarray) or samples.dtype != np.float32
                or samples.ndim != 1 or not 0 < samples.size <= _MAX_FRAMES
                or not np.isfinite(samples).all() or mode not in _MODES
                or not isinstance(raw, str) or not isinstance(draft, str)
                or not raw.strip() or not draft.strip()):
            raise OSError("无有效复测样本")
        with _directory(create=True) as directory:
            info = SampleInfo(secrets.token_hex(8), time.time_ns(), VERSION, mode, samples.size)
            header = _dpapi(json.dumps(asdict(info)).encode())
            text = json.dumps([raw, draft]).encode()
            body = _dpapi(text + b"\n" + samples.tobytes(), entropy=header)
            size = 4 + len(header) + len(body)
            if size > min(MAX_BYTES, _MAX_RECORD):
                raise OSError("复测样本过大")
            _scan(directory, reserve=size)
            target = directory / info.filename
            pending = target.with_suffix(".part")
            # xb 和 Windows rename 均拒绝覆盖已有文件。临时文件中也只有密文。
            stream = pending.open("xb")
            try:
                with stream:
                    stream.write(len(header).to_bytes(4, "little"))
                    stream.write(header)
                    stream.write(body)
                    stream.flush()
                    os.fsync(stream.fileno())
                pending.rename(target)
            except BaseException:
                pending.unlink(missing_ok=True)
                raise
            return info.id

    def prune(self) -> int:
        with _directory() as directory:
            return _scan(directory)[1]

    def clear(self) -> int:
        with _directory() as directory:
            return _scan(directory, clear=True)[1]

    def recent(self) -> list[SampleInfo]:
        with _directory() as directory:
            return _scan(directory)[0]

    def load(self, sample_id: str | None = None) -> Recording:
        with _directory() as directory:
            for info in _scan(directory)[0]:
                if sample_id is None or info.id == sample_id:
                    path = directory / info.filename
                    status = _regular(path)
                    if status and status.st_size <= _MAX_RECORD:
                        return _read(path, status, full=True)
                    break
        raise FileNotFoundError("没有找到有效的复测样本")
