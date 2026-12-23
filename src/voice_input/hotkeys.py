"""Windows 右 Alt 单击听写，润色与协作独立选键。Esc 仅在需要取消时注册。"""
import ctypes as ct
from ctypes import wintypes as w
from threading import Event

from PySide6.QtCore import QAbstractNativeEventFilter, QThread, QTimer


class _KeyEvent(ct.Structure):
    _fields_ = [("vk", w.DWORD), ("scan", w.DWORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", w.WPARAM)]


class _Keyboard(ct.Structure):
    _fields_ = [("vk", w.WORD), ("scan", w.WORD), ("flags", w.DWORD),
                ("time", w.DWORD), ("extra", w.WPARAM)]


class _Input(ct.Structure):
    # INPUT 联合体须按较大的 MOUSEINPUT 分配。
    _fields_ = [("kind", w.DWORD), ("key", _Keyboard), ("padding", ct.c_byte * 8)]


_HookProc = ct.WINFUNCTYPE(w.LPARAM, ct.c_int, w.WPARAM, w.LPARAM)
kernel = ct.WinDLL("kernel32", use_last_error=True)
kernel.GetModuleHandleW.argtypes = [w.LPCWSTR]
kernel.GetModuleHandleW.restype = w.HMODULE
user = ct.WinDLL("user32", use_last_error=True)
user.SetWindowsHookExW.argtypes = [ct.c_int, _HookProc, w.HINSTANCE, w.DWORD]
user.SetWindowsHookExW.restype = w.HHOOK
user.CallNextHookEx.argtypes = [w.HHOOK, ct.c_int, w.WPARAM, w.LPARAM]
user.CallNextHookEx.restype = w.LPARAM
user.UnhookWindowsHookEx.argtypes = [w.HHOOK]
user.SendInput.argtypes = [w.UINT, ct.POINTER(_Input), ct.c_int]
user.SendInput.restype = w.UINT
user.RegisterHotKey.argtypes = [w.HWND, ct.c_int, w.UINT, w.UINT]
user.UnregisterHotKey.argtypes = [w.HWND, ct.c_int]
user.GetAsyncKeyState.argtypes = [ct.c_int]
user.GetAsyncKeyState.restype = w.SHORT

WH_KEYBOARD_LL = 13
VK_MENU, VK_RMENU = 0x12, 0xA5
LLKHF_EXTENDED, LLKHF_INJECTED = 0x01, 0x10
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
WM_HOTKEY, CANCEL, MOD_NOREPEAT = 0x0312, 0x6B13, 0x4000
ASSIST, POLISH = 0x6B14, 0x6B15
ASSIST_KEYS = {f"F{n}": 0x6F + n for n in (7, 8, 9, 10)}


def _held(keys):
    return any(user.GetAsyncKeyState(key) & 0x8000 for key in keys)


def _release_without_menu():
    # 单击 Alt 会激活某些窗口的菜单。仅在已确定独按后，用未分配的
    # VK_E8 隔开按下和释放。整批成功才替换原始抬键，绝不单吞 Alt-up。
    mask, up, extended = 0xE8, 0x02, 0x01
    events = (_Input * 3)(_Input(1, _Keyboard(mask)),
                          _Input(1, _Keyboard(mask, 0, up)),
                          _Input(1, _Keyboard(VK_RMENU, 0x38, extended | up)))
    sent = user.SendInput(3, events, ct.sizeof(_Input))
    if sent == 1:
        user.SendInput(1, ct.pointer(events[1]), ct.sizeof(_Input))
    return sent == 3


class _RightAltHook(QThread):
    """独立消息循环，只以布尔值跟踪右 Alt、组合键和 AltGr 前导状态。"""

    def __init__(self, tap):
        super().__init__()
        self.tap = tap
        self.ready = Event()
        self.handle = None
        self.down = self.alone = self.ctrl_lead = False

    def install(self):
        self.start()
        return self.ready.wait(2) and bool(self.handle)

    def run(self):
        callback = _HookProc(self._event)  # 整个消息循环期间保持引用。
        self.handle = user.SetWindowsHookExW(WH_KEYBOARD_LL, callback,
                                             kernel.GetModuleHandleW(None), 0)
        self.ready.set()
        if self.handle:
            try:
                self.exec()
            finally:
                user.UnhookWindowsHookEx(self.handle)
                self.handle = None

    def close(self):
        self.quit()
        self.wait()

    def _event(self, code, message, address):
        if code == 0 and message in (WM_KEYDOWN, WM_SYSKEYDOWN, WM_KEYUP, WM_SYSKEYUP):
            event = _KeyEvent.from_address(address)
            pressed = message in (WM_KEYDOWN, WM_SYSKEYDOWN)
            # 部分布局将 AltGr 拆成连续的 Ctrl 和右 Alt，异步状态可能还未更新。
            after_ctrl = self.ctrl_lead
            self.ctrl_lead = pressed and event.vk in (0x11, 0xA2, 0xA3)
            right = event.vk == VK_RMENU or (
                event.vk == VK_MENU and event.flags & LLKHF_EXTENDED)
            if not right or event.flags & LLKHF_INJECTED:
                self.alone = False
            elif pressed:
                if not self.down:
                    self.down = True
                    # 钩子先于本次按键状态更新。仅此刻检查是否已有按键，
                    # 包括先按的普通键及启动前已按下的右 Alt。
                    self.alone = not after_ctrl and not _held(range(1, 255))
            else:
                tapped = self.down and self.alone
                self.down = self.alone = False
                if tapped:
                    masked = _release_without_menu()
                    self.tap()
                    if masked:
                        return 1
        return user.CallNextHookEx(None, code, message, address)


class Hotkeys(QAbstractNativeEventFilter):
    def __init__(self, app, toggle, insert, cancel):
        super().__init__()
        self.app, self.toggle, self.cancel = app, toggle, cancel
        self.closed = self.cancellable = False
        self._cancel_request = None
        self._bindings = {}
        self._pending = {}
        self.insert_key = ""  # 保留原构造参数，不再注册插入快捷键。
        self.hook = _RightAltHook(self._queue_toggle)
        self.record_key = "右 Alt" if self.hook.install() else ""
        if not self.record_key:
            self.hook.close()
        app.installNativeEventFilter(self)

    def _queue_toggle(self):
        QTimer.singleShot(0, self.app, lambda: self.toggle() if not self.closed else None)

    @property
    def assist_key(self):
        return self._bindings[ASSIST][0] if ASSIST in self._bindings else ""

    @property
    def polish_key(self):
        return self._bindings[POLISH][0] if POLISH in self._bindings else ""

    def set_assist(self, key, callback):
        return self._bind_key(ASSIST, key, callback)

    def set_polish(self, key, callback):
        return self._bind_key(POLISH, key, callback)

    def _bind_key(self, ident, key, callback):
        # 选择另一个模式正在用的键时，两个现有绑定都保留。
        if key and (self.closed or key not in ASSIST_KEYS or not callable(callback)
                    or any(other != ident and value[0] == key for other, value in self._bindings.items())):
            return False
        old = self._bindings.get(ident)
        self._pending.pop(ident, None)
        if old and old[0] != key:
            user.UnregisterHotKey(None, ident)
            del self._bindings[ident]
        if not key:
            return True
        if ident not in self._bindings and not user.RegisterHotKey(None, ident, MOD_NOREPEAT, ASSIST_KEYS[key]):
            return False
        self._bindings[ident] = (key, callback)
        return True

    def _dispatch_key(self, ident, binding):
        # 同一个回调可能换绑后再使用，按本次注册的对象识别迟到事件。
        if self._pending.get(ident) is binding:
            del self._pending[ident]
            if not self.closed and not self.cancel_pending:
                binding[1]()

    def set_cancel(self, active):
        if active and not self.closed and not self.cancellable:
            self.cancellable = bool(user.RegisterHotKey(None, CANCEL, MOD_NOREPEAT, 27))
        elif not active and self.cancellable:
            user.UnregisterHotKey(None, CANCEL)
            self.cancellable = False
        if not active:
            self._cancel_request = None
        return self.cancellable

    @property
    def cancel_pending(self):
        return self._cancel_request is not None

    def _dispatch_cancel(self, request):
        if self._cancel_request is request and self.cancellable:
            self._cancel_request = None
            self.cancel()

    def pressed(self):
        return _held((0x10, 0x11, VK_MENU, 0x5B, 0x5C))

    def nativeEventFilter(self, eventType, message):
        if not self.closed and bytes(eventType).startswith(b"windows"):
            m = w.MSG.from_address(int(message))
            if m.message == WM_HOTKEY and m.wParam in self._bindings:
                ident = m.wParam
                binding = self._bindings[ident]
                if (not self.cancel_pending and ident not in self._pending
                        and not m.lParam & 0xF and (m.lParam >> 16) & 0xffff == ASSIST_KEYS[binding[0]]):
                    self._pending[ident] = binding
                    QTimer.singleShot(0, self.app, lambda: self._dispatch_key(ident, binding))
                return True, 0
            if self.cancellable and m.message == WM_HOTKEY and m.wParam == CANCEL:
                # Mark synchronously. A queued ASR completion could otherwise win
                # the race and cache or paste a recording after Esc was received.
                if not self.cancel_pending:
                    self._cancel_request = request = object()
                    QTimer.singleShot(0, lambda: self._dispatch_cancel(request))
                return True, 0
        return False, 0

    def close(self):
        if not self.closed:
            self.closed = True
            self.set_assist("", None)
            self.set_polish("", None)
            self.set_cancel(False)
            self.hook.close()
            self.app.removeNativeEventFilter(self)
