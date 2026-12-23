"""本地流程诊断。听写和润色只记投递状态、原因码、时间和随机编号。"""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import secrets
import stat
from threading import Lock
import time


_STAGES = {"capture", "open", "plan", "generate", "received", "validate", "dispatch",
           "verify", "done", "failed", "cancelled", "preview", "ready", "paste"}
_FIELDS = {
    "mode": {"answer", "insert", "table", "undo", "replace"},
    "source": {"cloud", "local"},
    "code": {"limit", "unavailable", "expired", "denied", "model", "unsupported",
             "timeout", "network", "refused", "incomplete", "length", "cancelled",
             "storage", "browser", "empty", "invalid", "too_long", "format",
             "position", "target", "request", "write_unknown", "document", "unexpected",
             "disabled", "address", "pending", "focus", "selection", "clipboard", "title",
             "readonly", "changed", "preamble", "echo", "fence"},
}
_LOCK = Lock()
_ALT_STAGES = {"draft", "copied", "paste", "failed"}
_ALT_CODES = {"audio", "disabled", "wording", "keys", "clipboard", "target", "write_unknown", "unavailable"}


def _linked(status):
    return getattr(status, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _directory(create=False):
    root = Path(os.environ.get("LOCALAPPDATA", ""))
    if (not root.is_absolute() or ".." in root.parts or
            any(root.is_relative_to(os.environ[key]) for key in
                ("OneDrive", "OneDriveConsumer", "OneDriveCommercial") if os.environ.get(key))):
        raise OSError
    if os.name == "nt":
        from ctypes import windll
        if len(root.drive) != 2 or windll.kernel32.GetDriveTypeW(root.anchor) != 3:
            raise OSError
    app = root / "DayangVoice"
    directory = app / "diagnostics"
    for path in (*reversed(directory.parents), directory):
        try:
            status = path.lstat()
        except FileNotFoundError:
            if not create or path not in (app, directory):
                raise
            try:
                path.mkdir()
            except FileExistsError:
                # A simultaneous first audio-cache write can create the parent.
                pass
            status = path.lstat()
        if not stat.S_ISDIR(status.st_mode) or _linked(status):
            raise OSError
    return directory


def _regular(path):
    status = path.lstat()
    if stat.S_ISREG(status.st_mode) and status.st_nlink == 1 and not _linked(status):
        return status
    return None


def _prune(directory, today, clear):
    removed = 0
    failed = False
    for path in directory.iterdir():
        prefix, _, day_string = path.stem.partition("-")
        if prefix not in ("f8", "alt", "polish") or not path.match(f"{prefix}-????-??-??.jsonl"):
            continue
        try:
            day = date.fromisoformat(day_string)
        except ValueError:
            continue
        if path.name != f"{prefix}-{day}.jsonl" or (not clear and (today - day).days < 3):
            continue
        try:
            if _regular(path):
                path.unlink()
                removed += 1
        except OSError:
            failed = True
    return None if failed else removed


def cleanup(*, clear: bool = False) -> int | None:
    """保留最近三个 UTC 自然日。返回删除文件数，存储不可用时返回 None。"""
    try:
        with _LOCK:
            return _prune(_directory(), datetime.now(timezone.utc).date(), clear)
    except FileNotFoundError:
        return 0
    except OSError:
        return None


@dataclass(frozen=True)
class Trace:
    dictation: bool = field(default=False, kw_only=True)
    polish: bool = field(default=False, kw_only=True)
    id: str = field(init=False, default_factory=lambda: secrets.token_hex(5))
    _start: int = field(init=False, default_factory=lambda: time.monotonic_ns())

    def event(self, stage: str, *, mode="", source="", code="", size=0) -> None:
        limited = self.dictation or self.polish
        if type(stage) is not str or stage not in (_ALT_STAGES if limited else _STAGES):
            return
        try:
            with _LOCK:
                now = datetime.now(timezone.utc)
                record = {"time": now.isoformat(timespec="milliseconds"), "id": self.id,
                          "stage": stage, "elapsed_ms": (time.monotonic_ns() - self._start) // 10**6}
                if limited:
                    if type(code) is str and code in _ALT_CODES:
                        record["code"] = code
                else:
                    for key, value in (("mode", mode), ("source", source), ("code", code)):
                        if type(value) is str and value in _FIELDS[key]:
                            record[key] = value
                    if type(size) is int and 0 < size <= 8 * 1024 * 1024:
                        record["size"] = size
                directory = _directory(create=True)
                prefix = "polish" if self.polish else "alt" if self.dictation else "f8"
                path = directory / f"{prefix}-{now.date()}.jsonl"
                try:
                    status = _regular(path)
                except FileNotFoundError:
                    _prune(directory, now.date(), False)
                    status = None
                    stream = path.open("xb")
                else:
                    if not status:
                        return
                    stream = path.open("ab")
                with stream:
                    opened = os.fstat(stream.fileno())
                    if opened.st_nlink != 1 or (status and not os.path.samestat(status, opened)):
                        return
                    stream.write((json.dumps(record, separators=(",", ":")) + "\n").encode())
        except Exception:
            # 诊断故障不能影响协作，也不回退到其他目录或输出异常详情。
            pass


def target_code(target):
    """Classify the first fallback without writing system messages or page titles."""
    if target is None:
        return "target"
    if target.verified and not getattr(target, "native_url", None):
        return "address"
    if getattr(target, "pending_check", False):
        return "pending"
    reason = target.reason or ""
    for word, code in (("超时", "timeout"), ("剪贴板", "clipboard"), ("标题", "title"),
                       ("光标", "position"), ("选区", "selection"), ("可写", "readonly"),
                       ("焦点", "focus"), ("窗口", "focus"), ("切换", "changed"),
                       ("文档", "address"), ("页面", "address")):
        if word in reason:
            return code
    return "target"
