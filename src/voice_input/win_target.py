"""Windows 单次回填。创建、轮询、插入和关闭均由同一消息循环线程调用。

右 Alt 听写在成稿时对当前前台请求一次纯文本粘贴。F8 由 AssistTarget 单独跟踪
原飞书位置，预览确认粘贴表格或文档时附带 HTML。系统接受按键不代表目标已处理，
部分投递或写入后的核验超时均不得自动重试。
"""

import ctypes as c
import ntpath
import os
import queue
import re
import threading
import time
import unicodedata
from contextlib import ExitStack
from ctypes import wintypes as w
from dataclasses import dataclass, field
from uuid import UUID

from .target import Decision, InsertionGuard, TargetSnapshot


_u = c.WinDLL("user32", use_last_error=True)
_ole = c.WinDLL("ole32", use_last_error=True)
_auto = c.WinDLL("oleaut32", use_last_error=True)
_kernel = c.WinDLL("kernel32", use_last_error=True)
P, D, I = c.c_void_p, w.DWORD, c.c_int


def _bind(dll, name, result, *args):
    function = getattr(dll, name)
    function.restype, function.argtypes = result, args


class _GuiInfo(c.Structure):
    _fields_ = [
        ("size", D), ("flags", D), ("active", P), ("focus", P), ("capture", P),
        ("menu", P), ("move", P), ("caret", P), ("rect", w.RECT),
    ]


_EventProc = c.WINFUNCTYPE(None, P, D, P, w.LONG, w.LONG, D, D)
_bind(_u, "GetForegroundWindow", P)
_bind(_u, "GetDesktopWindow", P)
_bind(_u, "GetShellWindow", P)
_bind(_u, "GetGUIThreadInfo", I, D, P)
_bind(_u, "GetWindowThreadProcessId", D, P, P)
_bind(_u, "GetClassNameW", I, P, w.LPWSTR, I)
_bind(_u, "GetWindowLongW", w.LONG, P, I)
_bind(_u, "IsChild", I, P, P)
_bind(_u, "IsWindowVisible", I, P)
_bind(_u, "IsWindowEnabled", I, P)
_bind(_u, "IsWindowUnicode", I, P)
_bind(_u, "GetAsyncKeyState", w.SHORT, I)
_bind(_u, "SendMessageTimeoutW", w.LPARAM, P, D, w.WPARAM, w.LPARAM, D, D, P)
_bind(_u, "SetWinEventHook", P, D, D, P, _EventProc, D, D, D)
_bind(_u, "UnhookWinEvent", I, P)
_bind(_u, "PeekMessageW", I, P, P, D, D, D)
_bind(_u, "OpenClipboard", I, P)
_bind(_u, "CloseClipboard", I)
_bind(_u, "EmptyClipboard", I)
_bind(_u, "RegisterClipboardFormatW", w.UINT, w.LPCWSTR)
_bind(_u, "SetClipboardData", P, D, P)
_bind(_u, "GetClipboardSequenceNumber", D)
_bind(_u, "GetClipboardOwner", P)
_bind(_u, "IsClipboardFormatAvailable", I, w.UINT)
_bind(_kernel, "OpenProcess", P, D, I, D)
_bind(_kernel, "CloseHandle", I, P)
_bind(_kernel, "QueryFullProcessImageNameW", I, P, D, w.LPWSTR, P)
_bind(_kernel, "GlobalAlloc", P, D, c.c_size_t)
_bind(_kernel, "GlobalFree", P, P)
_bind(_kernel, "GlobalLock", P, P)
_bind(_kernel, "GlobalUnlock", I, P)


def _require(success):
    if not success:
        raise OSError("目标或系统资源不可用")
    return success


class _UnsafeTarget(OSError):
    """明确的拒绝信号。不能当作缺少可选的编辑器信息。"""


def _message(hwnd, message, first=0, second=0):
    result = w.WPARAM()
    # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT
    _require(_u.SendMessageTimeoutW(hwnd, message, first, second, 0x23, 100, c.byref(result)))
    return result.value


@dataclass(frozen=True)
class _Focus:
    window: int
    control: int
    pid: int
    thread: int
    kind: str
    caret: int | None

    def same_control(self, other):
        # Chromium 的系统 caret 可能不存在或随光标闪烁重建。粘贴跟随焦点控件。
        return (self.window, self.control, self.pid, self.thread, self.kind) == (
            other.window, other.control, other.pid, other.thread, other.kind)


def _focus() -> _Focus:
    window = _require(_u.GetForegroundWindow())
    info = _GuiInfo(c.sizeof(_GuiInfo))
    _require(_u.GetGUIThreadInfo(0, c.byref(info)))
    hwnd = _require(info.focus)
    _require(info.active == window and not info.capture and not info.flags & 0x1E)
    _require(hwnd == window or _u.IsChild(window, hwnd))
    _require(_u.IsWindowEnabled(hwnd) and _u.IsWindowVisible(hwnd))
    pid = D()
    _require(_u.GetWindowThreadProcessId(window, c.byref(pid)))
    _require(pid.value != os.getpid())
    thread = _require(_u.GetWindowThreadProcessId(hwnd, c.byref(pid)))
    _require(pid.value != os.getpid())
    kind = c.create_unicode_buffer(256)
    _require(_u.GetClassNameW(hwnd, kind, len(kind)))
    return _Focus(window, hwnd, pid.value, thread, kind.value.lower(), info.caret)


def _checked_focus(original, *, native=False):
    try:
        current = _focus()
    except OSError:
        raise _UnsafeTarget("无法获取当前输入焦点") from None
    if original.window != current.window:
        raise _UnsafeTarget("前台窗口已切换")
    if not original.same_control(current):
        raise _UnsafeTarget("焦点控件已切换")
    if native and original.caret != current.caret:
        raise _UnsafeTarget("输入光标已变化")
    return current


@dataclass(frozen=True)
class _Edit:
    style: int
    position: int
    length: int
    limit: int


def _edit_state(focus: _Focus) -> _Edit | None:
    if not (focus.kind == "edit" or focus.kind.startswith(("richedit", "windowsforms10.edit."))):
        return None
    hwnd = focus.control
    style = _require(_u.GetWindowLongW(hwnd, -16))  # GWL_STYLE
    # 密码、只读、仅数字、强制大小写或转换字符集均不写。
    _require(not style & (0x20 | 0x800 | 0x2000 | 0x18 | 0x400))
    _require(_u.IsWindowUnicode(hwnd) and not _message(hwnd, 0xD2))  # EM_GETPASSWORDCHAR
    length = _message(hwnd, 0x0E)  # WM_GETTEXTLENGTH
    limit = _message(hwnd, 0xD5)  # EM_GETLIMITTEXT
    start, end = D(0xFFFFFFFF), D(0xFFFFFFFF)
    _message(hwnd, 0xB0, c.addressof(start), c.addressof(end))  # EM_GETSEL
    _require(start.value == end.value <= length < limit)
    return _Edit(style, start.value, length, limit)


def _snapshot(focus: _Focus, edit: _Edit | None) -> TargetSnapshot | None:
    if edit is None or focus.kind != "edit" or focus.caret != focus.control:
        return None
    return TargetSnapshot(
        window_id=str(focus.window),
        document_id=f"{focus.pid}/{focus.thread}/{focus.control}",
        control_id=str(focus.control),
        selection_start=edit.position,
        selection_end=edit.position,
        revision=0,  # 发生任何变化即作废整个实例，不再生成新快照。
        writable=True,
    )


def _process_name(pid):
    handle = _require(_kernel.OpenProcess(0x1000, False, pid))  # QUERY_LIMITED_INFORMATION
    try:
        path = c.create_unicode_buffer(32768)
        size = D(len(path))
        _require(_kernel.QueryFullProcessImageNameW(handle, 0, path, c.byref(size)))
        return ntpath.basename(path.value).lower()
    finally:
        _kernel.CloseHandle(handle)


def _document_host(focus):
    pid = D()
    _require(_u.GetWindowThreadProcessId(focus.window, c.byref(pid)))
    host = _process_name(pid.value)
    if host in ("feishu.exe", "lark.exe"):
        if pid.value == focus.pid or _process_name(focus.pid) in (
            host, "msedgewebview2.exe", "larkwebview.exe", "feishuwebview.exe"
        ):
            return "desktop"
    if host in ("chrome.exe", "msedge.exe") and pid.value == focus.pid:
        return "browser"
    return None


def _keys_up():
    # 回车、Shift、Ctrl、Alt、Win、Tab、鼠标主次键，避免与仍按住的组合键混合。
    return not any(_u.GetAsyncKeyState(vk) & 0x8000
                   for vk in (13, 16, 17, 18, 91, 92, 9, 1, 2, ord("V"), 0xA5))


class _ClipboardPaste:
    """只共享剪贴板格式和一次 Ctrl+V 的投递，不共享定位策略。"""

    def _write_clipboard(self, encoded: bytes, html: bytes | None):
        formats = []
        if html is not None:
            self._reason = "无法注册富文本格式"
            # 优先提供 HTML，原有 CF_HTML 字节偏移不含尾部 NUL。
            formats.append((_require(_u.RegisterClipboardFormatW("HTML Format")), html + b"\0"))
        formats.append((13, encoded + b"\0\0"))  # CF_UNICODETEXT
        self._reason = "无法写入剪贴板" if html is None else "无法将富文本写入剪贴板"
        # 先准备好所有格式，分配或填充失败不影响原剪贴板。
        pending = {}
        try:
            for fmt, data in formats:
                memory = _require(_kernel.GlobalAlloc(2, len(data)))  # GMEM_MOVEABLE
                pending[fmt] = memory
                address = _require(_kernel.GlobalLock(memory))
                try:
                    c.memmove(address, data, len(data))
                finally:
                    c.set_last_error(0)
                    _require(not _kernel.GlobalUnlock(memory) and not c.get_last_error())
            self._open_clipboard()
            try:
                self._before_write()
                _require(_u.EmptyClipboard())
                for fmt, _ in formats:
                    _require(_u.SetClipboardData(fmt, pending[fmt]))
                    del pending[fmt]  # 每个句柄成功写入后立即移交 Windows。
                    self.clipboard_written = True
            finally:
                _require(_u.CloseClipboard())
        finally:
            for memory in pending.values():
                _kernel.GlobalFree(memory)

    def _send_ctrl_v(self):
        keys = (_Input * 4)(*(
            _Input(1, _Keyboard(vk, 0, flags))
            for vk, flags in ((17, 0), (86, 0), (86, 2), (17, 2))
        ))
        self._reason = "粘贴请求未确认"
        self.paste_attempted = True
        sent = _u.SendInput(len(keys), keys, c.sizeof(_Input))
        if 0 < sent < len(keys):
            # 只释放已按下且未抬起的键，不补发 V 的按下事件。
            release = keys[2:] if sent == 2 else keys[3:]
            _u.SendInput(len(release), (_Input * len(release))(*release), c.sizeof(_Input))
        self.paste_sent = sent == len(keys)
        return self.paste_sent


class DictationTarget(_ClipboardPaste):
    """右 Alt 仅在交付时看前台。允许录音、转写期间切换应用和选区。"""

    def __init__(self, owner_hwnd: int):
        self._owner = owner_hwnd
        self._reason = "未找到前台窗口"
        self._closed = False
        self.clipboard_written = self.paste_attempted = self.paste_sent = False

    @property
    def auto_allowed(self):
        return not self._closed and bool(self._owner)

    @property
    def reason(self):
        return self._reason

    def poll(self):
        pass  # 听写不跟踪窗口、页面、光标和剪贴板。

    def close(self):
        self._closed = True

    def _open_clipboard(self):
        # 其他应用可能正在读取剪贴板。只在取得所有权前短暂重试。
        for delay in (0, .008, .016, .032, .048):
            if delay:
                time.sleep(delay)
            if _u.OpenClipboard(self._owner):
                return
        raise _UnsafeTarget("剪贴板正忙")

    def _before_write(self):
        # 只比较本次粘贴动作内的两次焦点，防止在争用剪贴板时误发到另一应用。
        if not _keys_up():
            raise _UnsafeTarget("按键尚未松开")
        try:
            _checked_focus(self._focus)
        except _UnsafeTarget:
            raise _UnsafeTarget("粘贴时焦点发生变化") from None

    def _current_focus(self):
        focus = _focus()
        _require(focus.pid != os.getpid() and focus.window not in (
            self._owner, _u.GetDesktopWindow(), _u.GetShellWindow()
        ))
        # 桌面图标列表可以挂在独立 WorkerW 窗口下，焦点控件本身只是普通列表。
        shell = ("progman", "workerw", "shell_traywnd", "shell_secondarytraywnd")
        top = c.create_unicode_buffer(256)
        _u.GetClassNameW(focus.window, top, len(top))
        _require(focus.kind not in shell and top.value.lower() not in shell)
        if focus.kind == "edit" or focus.kind.startswith(("richedit", "windowsforms10.edit.")):
            style = _u.GetWindowLongW(focus.control, -16)
            if style & (0x20 | 0x800) or _message(focus.control, 0xD2):  # ES_PASSWORD / READONLY
                raise _UnsafeTarget("密码框或只读控件")
        elif _focused_password():
            raise _UnsafeTarget("当前焦点是密码框")
        return focus

    def insert(self, text: str) -> bool:
        if not self.auto_allowed:
            return False
        self._closed = True
        try:
            self._reason = "无法粘贴这段文字"
            if not text or not text.strip() or any(
                ch not in "\r\n\t" and unicodedata.category(ch) == "Cc" for ch in text
            ):
                return False
            encoded = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n").encode("utf-16-le")
            self._reason = "未找到可用的前台窗口"
            pid = D()
            _require(_u.GetWindowThreadProcessId(self._owner, c.byref(pid)) and pid.value == os.getpid())
            self._focus = self._current_focus()
            self._write_clipboard(encoded, None)
            # 不依赖录音开始时的序号。系统返回零时仍必须核对新所有者和格式。
            sequence = _u.GetClipboardSequenceNumber()
            self._before_write()
            self._reason = "剪贴板已变化"
            _require(_u.GetClipboardOwner() == self._owner and _u.IsClipboardFormatAvailable(13)
                     and _u.GetClipboardSequenceNumber() == sequence)
            return self._send_ctrl_v()
        except _UnsafeTarget as error:
            self._reason = str(error)
        except (OSError, UnicodeError):
            pass
        return False


class CaptureTarget(_ClipboardPaste):
    """一次录音的原始输入位置。创建后每约 100 ms 调用 poll。"""

    def __init__(self, owner_hwnd: int | None = None, *, watch_clipboard: bool = True):
        self._guard = InsertionGuard()
        self._hooks = []
        self._owner = owner_hwnd
        self._sequence = None  # 没有有效的剪贴板基线时，文档只允许定位，不能粘贴。
        self._web = None
        self._focus_child = None
        self._reason = "未确认输入位置"
        self.clipboard_written = False
        self.paste_sent = False
        self._invalid = False
        self._used = False
        self._last = time.monotonic()
        self._callback = _EventProc(self._on_event)
        initial = None
        try:
            self._focus = _focus()
            # 只订阅桌面前台切换和目标进程的对象事件。回调只改标志，不读取内容。
            for lo, hi, pid in ((3, 3, 0), (0x8001, 0x8014, self._focus.pid)):
                hook = _u.SetWinEventHook(lo, hi, None, self._callback, pid, 0, 0)
                self._hooks.append(_require(hook))
            self._edit = self._native_state(self._focus)
            initial = _snapshot(self._focus, self._edit)
            self._current = initial
            if initial is None:
                self._reason = "未识别为飞书文档"
                _require(not self._edit and (not watch_clipboard or self._owner))
                host = _require(_document_host(self._focus))
                if watch_clipboard:
                    self._capture_clipboard_sequence()
                self._reason = "未确认飞书页面" if host == "browser" else "未确认飞书窗口"
                self._web = self._watch_document(host)
            _checked_focus(self._focus, native=self._web is None)
        except _UnsafeTarget as error:
            self._reason = str(error)
            self._invalid = True
        except (OSError, RuntimeError):
            self._invalid = True
        self._token = self._guard.start(initial)
        if self._invalid:
            self.close()

    def _native_state(self, focus):
        return _edit_state(focus)

    def _capture_clipboard_sequence(self):
        try:
            self._sequence = _require(self._owner and _u.GetClipboardSequenceNumber())
        except OSError:
            raise _UnsafeTarget("无法确认剪贴板") from None

    def _watch_document(self, host):
        return _EditorWatch(self._focus, desktop=host == "desktop")

    @property
    def auto_allowed(self) -> bool:
        return not self._invalid and not self._used and (
            self._web is None or self._web.ready
        )

    @property
    def reason(self) -> str:
        if self._web is not None and self._web.reason:
            return self._web.reason
        return self._reason

    def _on_event(self, hook, event, hwnd, obj, child, thread, when):
        if self._invalid:
            return
        if event in (3, 0x8005):  # 前台或焦点变化，切回也不可恢复。
            if self._web is not None:
                # 飞书新建段落时会重复报告原窗口、原控件。实际 HWND 仍由 poll 复核。
                if event == 3 and hwnd == self._focus.window and obj in (0, -4) and child == 0:
                    return
                if event == 0x8005 and obj == -8:
                    return  # OBJID_CARET 不是输入焦点切换。
                if event == 0x8005 and hwnd == self._focus.control:
                    if obj in (0, -4) and child == 0:
                        return  # 窗口或客户区自身。
                    # Chromium 的虚拟子节点共用 HWND。记录节点变化，避免在两次
                    # 轮询之间切走又切回。非零节点还必须能复核 UIA 焦点元素。
                    if obj == -4:
                        if self._focus_child not in (None, child):
                            self._reason = "飞书正文焦点节点已切换"
                        else:
                            self._focus_child = child
                            if not self._web.ready or self._web.has_identity:
                                return
                            self._reason = "无法核对飞书正文焦点"
                        self._invalid = True
                        return
            self._reason = "前台窗口已切换" if event == 3 else "焦点控件已切换"
            self._invalid = True
        elif hwnd in (self._focus.control, self._focus.window):
            # Chromium 复用同一个 HWND 报告其他网页节点和闪烁光标的隐藏。
            if (event in (0x8001, 0x8003) and (self._web is None or obj == child == 0)) or (
                self._focus.kind == "edit" and (obj == -8 or event in (
                    0x8006, 0x8007, 0x8008, 0x8009, 0x800A, 0x800B, 0x800C, 0x800E, 0x8014
                ))
            ):
                self._reason = "输入位置已变化"
                self._invalid = True
            elif self._web is not None and event == 0x800C and obj == 0 and hwnd == self._focus.window:
                self._reason = "窗口标题已变化"
                self._invalid = True

    def poll(self) -> None:
        if self._invalid:
            if self._web is not None:
                self._web.close()
            return
        try:
            now = time.monotonic()
            if now - self._last >= 0.75:
                raise _UnsafeTarget("输入位置检查超时")
            self._last = now
            focus = _checked_focus(self._focus, native=self._web is None)
            edit = self._native_state(focus)
            _require(edit == self._edit)
            if self._web is not None:
                _require(not self._web.failed)
                if self._sequence is not None and _u.GetClipboardSequenceNumber() != self._sequence:
                    self._reason = "剪贴板已变化"
                    self._invalid = True
            # 让排队的跨进程事件回调执行，不移走宿主的窗口消息。
            _u.PeekMessageW(c.byref(w.MSG()), None, 0, 0, 0)
            _checked_focus(self._focus, native=self._web is None)
            if self._focus_child is not None and self._web.ready and not self._web.has_identity:
                raise _UnsafeTarget("无法核对飞书正文焦点")
            self._current = _snapshot(focus, edit)
        except _UnsafeTarget as error:
            self._reason = str(error)
            self._invalid = True
        except OSError:
            self._reason = "输入位置已变化"
            self._invalid = True
        if self._invalid and self._web is not None:
            self._web.close()

    def _ready(self):
        self.poll()
        if not self._invalid and not _keys_up():
            self._reason = "按键尚未松开"
            return False
        return not self._invalid

    def _allows_insert(self, html: bytes | None) -> bool:
        return html is None  # 原生 Edit 仅允许纯文本。

    def insert(self, text: str, *, html: bytes | None = None) -> bool:
        if self._used or self._invalid:
            return False
        if (self._web is not None and self._sequence is None) or not self._allows_insert(html):
            self.close()
            return False
        self._used = True
        try:
            if html is not None and (not isinstance(html, bytes) or not html or b"\0" in html):
                self._reason = "粘贴格式无效"
                return False
            if not text or not text.strip() or "\0" in text or not self._ready():
                return False
            if any(ch not in "\r\n\t" and unicodedata.category(ch) == "Cc" for ch in text):
                return False
            text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
            encoded = text.encode("utf-16-le")
            if self._web is not None:
                return self._paste(encoded, html=html)
            units = len(encoded) // 2
            focus, edit = self._focus, self._edit
            if edit and (edit.length + units > edit.limit or ("\n" in text and not edit.style & 4)):
                return False
            decision = self._guard.finish(self._token, self._current, text)
            if decision != Decision.INSERT or edit is None:
                return False
            buffer = c.create_unicode_buffer(text)
            if not self._ready():
                return False
            # EM_REPLACESEL 支持撤销，始终发给原控件，绝不发送回车键。
            _message(focus.control, 0xC2, 1, c.addressof(buffer))
            return _message(focus.control, 0x0E) == edit.length + units
        except _UnsafeTarget as error:
            self._reason = str(error)
            return False
        except (OSError, UnicodeError):
            return False
        finally:
            self.close()

    def _open_clipboard(self):
        _require(_u.OpenClipboard(self._owner))

    def _before_write(self):
        _checked_focus(self._focus)
        _require(_keys_up() and not self._invalid)
        if _u.GetClipboardSequenceNumber() != self._sequence:
            raise _UnsafeTarget("剪贴板已变化")

    def _paste(self, encoded: bytes, *, html: bytes | None = None):
        pid = D()
        _require(_u.GetWindowThreadProcessId(self._owner, c.byref(pid)) and pid.value == os.getpid())
        _message(self._focus.control, 0)  # WM_NULL，先排除无响应的窗口
        _require(self._web.check() and self._ready())
        self._write_clipboard(encoded, html)
        sequence = _require(_u.GetClipboardSequenceNumber())
        _require(sequence != self._sequence)
        self._sequence = sequence
        _require(self._web.check() and self._ready())
        self._reason = "剪贴板已变化"
        _require(_u.GetClipboardOwner() == self._owner and _u.GetClipboardSequenceNumber() == sequence)
        return self._send_ctrl_v()

    def close(self) -> None:
        self._invalid = True
        self._guard.cancel(self._token)
        if self._web is not None:
            self._web.close()
        while self._hooks:
            _u.UnhookWinEvent(self._hooks.pop())


# UIA 仅排除明确不宜粘贴的目标并验证浏览器页面。不定位或比较两个时刻的光标。
# 不获取编辑框的 Value、名称或选区正文。COM 槽位按 Windows SDK UIAutomationClient.h。
_bind(_ole, "CoInitializeEx", w.LONG, P, D)
_bind(_ole, "CoUninitialize", None)
_bind(_ole, "CoCreateInstance", w.LONG, P, P, D, P, P)
_bind(_auto, "SysFreeString", None, P)
_uia_lock = threading.Lock()


def _com(obj, slot, *args):
    address = c.cast(obj, c.POINTER(c.POINTER(P))).contents[slot]
    method = c.WINFUNCTYPE(w.LONG, P, *(type(arg) for arg in args))(address)
    return method(obj, *args)


def _uia_int(obj, slot, *args):
    value = I()
    _require(_com(obj, slot, *args, c.pointer(value)) >= 0)
    return value.value


def _uia_ptr(stack, obj, slot, *args, optional=False):
    result = P()
    hr = _com(obj, slot, *args, c.pointer(result))
    if optional and (hr == w.LONG(0x80040204).value or (hr >= 0 and not result)):
        return None
    _require(hr >= 0 and result)
    stack.callback(_com, result, 2)  # IUnknown::Release
    return result


def _automation(stack):
    _require(_ole.CoInitializeEx(None, 0) >= 0)
    stack.callback(_ole.CoUninitialize)
    automation = P()
    _require(_ole.CoCreateInstance(
        UUID("ff48dba4-60ef-4201-aa87-54103eef594e").bytes_le, None, 1,
        UUID("30cbe57d-d9d0-452a-ab13-7ac5ac4825ee").bytes_le, c.byref(automation)
    ) >= 0)
    stack.callback(_com, automation, 2)
    return automation


_password_lock = threading.Lock()


def _focused_password():
    """仅询问当前焦点的 IsPassword。虚拟编辑器可以不支持 UIA。"""
    if not _password_lock.acquire(blocking=False):
        return False
    protected = threading.Event()

    def check():
        try:
            with ExitStack() as stack:
                element = _uia_ptr(stack, _automation(stack), 8)
                if _uia_int(element, 35):
                    protected.set()
        except OSError:
            pass
        finally:
            _password_lock.release()

    # COM 不在 Qt 线程上运行。无响应的提供方最多占用一个只读检查线程。
    worker = threading.Thread(target=check, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        _password_lock.release()
        return False
    worker.join(.15)
    return protected.is_set()


def _uia_string(obj, slot):
    value = P()
    _require(_com(obj, slot, c.pointer(value)) >= 0)
    try:
        return c.wstring_at(value) if value else ""
    finally:
        _auto.SysFreeString(value)


def _value_pattern(stack, element, *, optional=False):
    return _uia_ptr(stack, element, 14, I(10002),
                    c.c_char_p(UUID("a94cd8b1-0844-4cd6-9d2d-640537ab39e9").bytes_le),
                    optional=optional)


def _check_selection(stack, element):
    # 只看当前焦点自身明确报告的选区，不用页面其他段落的光标推测落点。
    pattern = _uia_ptr(stack, element, 14, I(10014),
                       c.c_char_p(UUID("32eba289-3583-42c9-9c59-3b6d9a1e9b6a").bytes_le),
                       optional=True)
    if not pattern:
        return
    ranges = _uia_ptr(stack, pattern, 5)  # TextPattern.GetSelection
    count = _uia_int(ranges, 3)
    if count == 0:
        return
    if count > 1:
        raise _UnsafeTarget("请先取消选区")
    selected = _uia_ptr(stack, ranges, 4, I(0))
    if _uia_int(selected, 5, I(0), selected, I(1)) != 0:  # CompareEndpoints
        raise _UnsafeTarget("请先取消选区")


_DOC_URL = re.compile(
    r"https://(?:[a-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com)/"
    r"(?:docx|docs|wiki)/[a-z0-9]+/?(?:[?#].*)?", re.ASCII | re.IGNORECASE,
)
_NATIVE_URL = re.compile(
    r"(?i:https://((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+feishu\.cn))"
    r"/(docx|wiki)/([a-zA-Z0-9]+)/?(?:[?#].*)?", re.ASCII,
)


def _native_url(url):
    # 只从已核对的 UIA Document 取原生接口可用的地址。保留 token 大小写，
    # 不保存分享参数、定位片段或转发地址。右 Alt 听写不调用这里。
    match = _NATIVE_URL.fullmatch(url)
    return f"https://{match[1].lower()}/{match[2]}/{match[3]}" if match else None


@dataclass(frozen=True)
class _EditorPoint:
    document: P | None
    address_hash: int | None
    element: P | None = None
    native_url: str | None = field(default=None, repr=False, compare=False)

    def matches(self, automation, other):
        def same(left, right):
            if left is None or right is None:
                return left is right
            return bool(_uia_int(automation, 3, left, right))  # CompareElements

        if self.address_hash != other.address_hash or not same(self.document, other.document):
            return False
        if not same(self.element, other.element):
            raise _UnsafeTarget("飞书输入框已切换")
        return True


def _editor_document(stack, automation, element):
    # 浏览器须从当前焦点找到最近的 Document，避免把地址栏或内嵌网页当成飞书。
    parent, walker = element, None
    for _ in range(40):
        if _uia_int(parent, 21) == 50030:
            return parent
        try:
            classes = _uia_string(parent, 30).lower()
        except OSError:
            classes = ""
        if any(word in classes for word in ("comment", "reply", "search", "chat-input", "omnibox")):
            raise _UnsafeTarget("当前在搜索、评论或其他输入框")
        if walker is None:
            walker = _uia_ptr(stack, automation, 16)  # RawViewWalker
        parent = _uia_ptr(stack, walker, 3, parent)
    raise OSError("未发现文档页面")


class _FocusPending(_UnsafeTarget):
    """Chromium can briefly report an unfocused or hidden virtual editor."""


def _verify_editor_focus(element, focus):
    if _uia_int(element, 20) != focus.pid:
        raise _UnsafeTarget("飞书编辑区与窗口进程不一致")
    if not _uia_int(element, 26):
        raise _FocusPending("飞书正文未返回键盘焦点")
    if _uia_int(element, 38):
        raise _FocusPending("飞书报告编辑区不可见")


def _focused_editor(stack, automation, focus, desktop=False, *, on_unsettled=None):
    try:
        element = _uia_ptr(stack, automation, 8)  # GetFocusedElement
    except _UnsafeTarget:
        raise
    except OSError:
        if desktop:
            return None
        raise
    # Never adopt a different element, window or process while waiting. Selection
    # and document identity are still checked independently after this step.
    delays = (0, .04, .08) if on_unsettled else (0,)
    for index, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
            _checked_focus(focus)
            again = _uia_ptr(stack, automation, 8)
            if not _uia_int(automation, 3, element, again):
                raise _UnsafeTarget("飞书输入框已切换")
            element = again
        if _uia_int(element, 35) or not _uia_int(element, 28):  # IsPassword / IsEnabled
            raise _UnsafeTarget("输入框受保护或已停用")
        if _uia_int(element, 21) in (50000, 50002, 50003, 50005, 50009, 50011, 50012, 50019):
            raise _UnsafeTarget("当前焦点不在编辑区域")
        try:
            _verify_editor_focus(element, focus)
            break
        except _FocusPending:
            if index == len(delays) - 1:
                if on_unsettled:
                    on_unsettled(element)
                raise
    return element


def _editor_page(stack, automation, element, desktop, pid, *, native=False):
    document = None
    try:
        document = _editor_document(stack, automation, element)
        try:
            document_pid = _uia_int(document, 20)
        except OSError:
            raise _UnsafeTarget("无法核对飞书文档进程") from None
        if document_pid != pid:
            raise _UnsafeTarget("飞书文档进程已变化")
        url = _uia_string(_value_pattern(stack, document), 4)
    except _UnsafeTarget:
        raise
    except OSError:
        if not desktop:
            raise
        url = ""
    if _DOC_URL.fullmatch(url):
        return _EditorPoint(document, hash(url), element, _native_url(url) if native else None)
    if desktop and not url.strip():
        # 客户端可以不提供地址，仍须核对能取得的页面和焦点身份。
        return _EditorPoint(document, None, element)
    raise _UnsafeTarget("当前不是飞书文档页面")


def _editor_point(stack, automation, focus, desktop=False):
    element = _focused_editor(stack, automation, focus, desktop)
    if element is None:
        return None
    # Document 的 Value 是页面地址（通常只读），不能用它判断正文是否可编辑。
    if _uia_int(element, 21) != 50030:
        try:
            value = _value_pattern(stack, element, optional=True)
            read_only = value and _uia_int(value, 5)
        except OSError:
            read_only = False
        if read_only:
            raise _UnsafeTarget("输入框为只读")
    try:
        _check_selection(stack, element)
    except _UnsafeTarget:
        raise
    except OSError:
        pass  # 无 TextPattern、无选区信息或读不到范围，不阻止普通粘贴。
    return _editor_page(stack, automation, element, desktop, focus.pid)


class _EditorWatch:
    """浏览器必须核对文档身份。已识别的飞书客户端可缺少辅助功能元数据。"""

    def __init__(self, focus, desktop=False):
        self._desktop = desktop
        self._requests = queue.Queue()
        self.reason = ""
        self.has_identity = False
        self._closed = threading.Event()
        self._started = threading.Event()
        threading.Thread(target=self._run, args=(focus,), daemon=True).start()

    @property
    def ready(self):
        return self._started.is_set() and not self.failed

    @property
    def failed(self):
        return self._closed.is_set()

    def _probe(self, stack, automation, focus):
        return _editor_point(stack, automation, focus, self._desktop)

    def _start_automation(self, stack):
        # 初始化失败不等同于编辑器没有选区。只在观察线程内重试一次，
        # 每次失败都先释放 COM 资源，迟到的结果不得授权粘贴。
        deadline = time.monotonic() + 0.30
        for attempt in range(2):
            try:
                with ExitStack() as trial:
                    automation = _automation(trial)
                    if self.failed or time.monotonic() >= deadline:
                        raise _UnsafeTarget("飞书窗口检查启动超时")
                    stack.enter_context(trial.pop_all())
                    return automation
            except _UnsafeTarget:
                raise
            except OSError:
                if attempt or time.monotonic() + .04 >= deadline or self._closed.wait(.04):
                    raise _UnsafeTarget("无法启动飞书窗口检查") from None

    def _run(self, focus):
        if not _uia_lock.acquire(timeout=0.25):
            self.reason = "上一次窗口检查尚未结束"
            self.close()
            return
        request = None
        try:
            with ExitStack() as stack:
                automation = self._start_automation(stack)
                first = self._probe(stack, automation, focus)
                self.has_identity = first is not None
                self._started.set()
                while not self.failed:
                    try:
                        request = self._requests.get(timeout=0.25)
                    except queue.Empty:
                        request = None
                    if self.failed:
                        return
                    with ExitStack() as check:
                        current = self._probe(check, automation, focus)
                        if first is None and current is not None:
                            # Some clients expose the document only after UIA activates.
                            # Keep this first identity alive on the same COM thread.
                            first = current
                            stack.enter_context(check.pop_all())
                            self.has_identity = True
                        elif first is not None and current is None:
                            raise _UnsafeTarget("无法复核原页面")
                        elif first is not None and not first.matches(automation, current):
                            raise _UnsafeTarget("飞书页面已切换")
                    if request:
                        request.set()
        except _UnsafeTarget as error:
            if not self.failed:
                self.reason = str(error)
            self.close()
        except OSError:
            self.reason = "无法复核飞书页面" if self._started.is_set() else "无法核对飞书输入位置"
        finally:
            # 观察线程异常退出时，不能让唤醒的请求误用上次成功的检查。
            self.close()
            if request:
                request.set()
            _uia_lock.release()

    def check(self):
        if self.failed:
            return False
        done = threading.Event()
        self._requests.put(done)
        if not done.wait(0.35):
            self.reason = "飞书窗口检查超时"
            self.close()
            return False
        return self.ready

    def close(self):
        if not self.failed:
            self._closed.set()
            self._requests.put(None)


class _Keyboard(c.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", D), ("time", D), ("extra", P)]


class _Input(c.Structure):
    # INPUT 联合体按最大的 MOUSEINPUT 对齐，比 KEYBDINPUT 多 8 字节。
    _fields_ = [("kind", D), ("key", _Keyboard), ("padding", c.c_byte * 8)]


_bind(_u, "SendInput", D, D, P, I)
