"""只操作测试进程创建的隐藏 Edit。全局输入、网页编辑器和剪贴板一律用替身。"""

import ctypes as c
import os
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows 专用")

from voice_input import win_target as win


_CHILD = r"""
import ctypes as c
from voice_input import win_target as win

win._bind(win._u, "CreateWindowExW", win.P, win.D, win.w.LPCWSTR, win.w.LPCWSTR,
          win.D, win.I, win.I, win.I, win.I, win.P, win.P, win.P, win.P)
# 不显示、不激活，不调用 SetForegroundWindow 或 SetFocus。
hwnd = win._u.CreateWindowExW(0, "Edit", "ab", 0x00800004, 0, 0, 400, 120,
                             None, None, None, None)
password = win._u.CreateWindowExW(0, "Edit", "", 0x00800020, 0, 0, 400, 30,
                                 None, None, None, None)
print(hwnd, password, flush=True)
msg = win.w.MSG()
while win._u.GetMessageW(c.byref(msg), None, 0, 0) > 0:
    win._u.TranslateMessage(c.byref(msg))
    win._u.DispatchMessageW(c.byref(msg))
"""


class HiddenEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        child = subprocess.Popen(
            [sys.executable, "-B", "-c", _CHILD],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            stdout=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        cls.addClassCleanup(child.stdout.close)
        cls.addClassCleanup(child.wait, timeout=3)
        cls.addClassCleanup(child.terminate)
        cls.hwnd, cls.password = map(int, child.stdout.readline().split())
        # A venv's python.exe can be a launcher; hook the actual Edit owner.
        owner = win.D()
        thread = win._u.GetWindowThreadProcessId(cls.hwnd, c.byref(owner))
        if not thread or not owner.value:
            raise RuntimeError("未找到测试窗口所属进程")
        cls.focus = win._Focus(cls.hwnd, cls.hwnd, owner.value, thread, "edit", cls.hwnd)

    def setUp(self):
        self.current = self.enterContext(patch.object(win, "_focus", return_value=self.focus))
        self.keys_up = self.enterContext(patch.object(win, "_keys_up", return_value=True))
        self.send = self.enterContext(patch.object(win._u, "SendInput"))
        self.open_clipboard = self.enterContext(patch.object(win._u, "OpenClipboard", return_value=0))
        self.send.side_effect = lambda count, keys, size: count
        # 将测试中的前台事件订阅也限制在专用子进程。
        hook = win._u.SetWinEventHook
        self.enterContext(patch.object(
            win._u, "SetWinEventHook",
            lambda lo, hi, dll, cb, pid, tid, flags: hook(
                lo, hi, dll, cb, self.focus.pid, tid, flags
            ),
        ))
        data = c.create_unicode_buffer("ab")
        win._message(self.hwnd, 0x0C, 0, c.addressof(data))
        win._message(self.hwnd, 0xB1, 1, 1)  # EM_SETSEL

    def capture(self):
        target = win.CaptureTarget()
        self.addCleanup(target.close)
        return target

    def read(self):
        data = c.create_unicode_buffer(256)
        win._message(self.hwnd, 0x0D, len(data), c.addressof(data))
        return data.value

    def test_native_insert_once_and_undo(self):
        target = self.capture()
        target.poll()
        self.assertTrue(target.auto_allowed)
        self.assertTrue(target.insert("中文😀\n下一行"))
        self.assertFalse(target.paste_sent)
        self.assertFalse(target.clipboard_written)
        self.open_clipboard.assert_not_called()
        self.assertFalse(target.insert("重复"))
        self.assertEqual(self.read(), "a中文😀\r\n下一行b")
        win._message(self.hwnd, 0x0304)  # WM_UNDO
        self.assertEqual(self.read(), "ab")
        self.send.assert_not_called()

    def test_selection_blocks_new_or_changed_selection(self):
        target = self.capture()
        win._message(self.hwnd, 0xB1, 0, 2)
        self.assertFalse(target.insert("覆盖"))
        self.assertFalse(self.capture().insert("覆盖"))
        self.assertEqual(self.read(), "ab")
        self.send.assert_not_called()

    def test_returning_to_same_position_still_invalid(self):
        target = self.capture()
        win._message(self.hwnd, 0xB1, 2, 2)
        target.poll()
        win._message(self.hwnd, 0xB1, 1, 1)
        self.assertFalse(target.insert("迟到"))
        self.assertEqual(self.read(), "ab")

    def test_real_change_event_between_polls(self):
        target = self.capture()
        data = c.create_unicode_buffer("cd")
        win._message(self.hwnd, 0x0C, 0, c.addressof(data))
        win._message(self.hwnd, 0xB1, 1, 1)
        self.assertEqual(win._edit_state(self.focus), target._edit)
        deadline = time.monotonic() + 0.3
        # Qt normally drains the thread message queue. A bare unittest process
        # may have a pending COM window message ahead of the accessibility event.
        msg = win.w.MSG()
        while not target._invalid and time.monotonic() < deadline:
            while win._u.PeekMessageW(c.byref(msg), None, 0, 0, 1):
                win._u.TranslateMessage(c.byref(msg))
                win._u.DispatchMessageW(c.byref(msg))
            target.poll()
            time.sleep(0.005)
        self.assertFalse(target.insert("相同长度但正文已变"))
        self.assertEqual(self.read(), "cd")

    def test_event_between_polls_invalidates_even_equal_snapshot(self):
        for event in (3, 0x8005, 0x800B, 0x800E, 0x8014):
            with self.subTest(event=event):
                target = self.capture()
                target._callback(None, event, self.hwnd, -8, 0, 0, 0)
                self.assertFalse(target.insert("变化"))

    def test_switch_window_or_process_invalidates(self):
        for field in ("window", "pid", "control", "thread", "caret"):
            with self.subTest(field=field):
                target = self.capture()
                self.current.return_value = replace(self.focus, **{field: 42})
                self.assertFalse(target.insert("变化"))
                self.current.return_value = self.focus
        self.send.assert_not_called()

    def test_cancel_empty_key_down_and_observation_gap(self):
        target = self.capture()
        target.close()
        self.assertFalse(target.insert("取消"))
        for text in ("", "  ", "a\0b", "\ud800"):
            target = self.capture()
            self.assertFalse(target.insert(text))
            self.assertFalse(target.insert("重复"))
        target = self.capture()
        target._last -= 2
        self.assertFalse(target.insert("漏观察"))
        self.keys_up.return_value = False
        self.assertFalse(self.capture().insert("按键未释放"))
        self.assertEqual(self.read(), "ab")
        self.send.assert_not_called()

    def test_password_and_readonly(self):
        win._message(self.hwnd, 0xCF, 1)  # EM_SETREADONLY
        self.addCleanup(win._message, self.hwnd, 0xCF, 0)
        for hwnd in (self.hwnd, self.password):
            with self.subTest(hwnd=hwnd):
                self.current.return_value = replace(self.focus, window=hwnd, control=hwnd, caret=hwnd)
                self.assertFalse(self.capture().insert("受保护"))
                self.assertFalse(self.capture().auto_allowed)
        self.send.assert_not_called()

    def test_no_caret_or_unknown_control_is_left_alone(self):
        for focus in (replace(self.focus, kind="canvas"), replace(self.focus, caret=None)):
            self.current.return_value = focus
            self.assertFalse(self.capture().insert("成稿"))
        self.send.assert_not_called()
        self.open_clipboard.assert_not_called()


class PasteTests(unittest.TestCase):
    def setUp(self):
        # 整个 Win32 边界用替身。只有 memmove 写入测试进程自己的缓冲区。
        self.api = self.enterContext(patch.object(win, "_u"))
        self.kernel = self.enterContext(patch.object(win, "_kernel"))
        self.focus = win._Focus(123, 456, 78, 90, "chrome_renderwidgethosthwnd", None)
        self.current = self.enterContext(patch.object(win, "_focus", return_value=self.focus))
        self.host = self.enterContext(patch.object(win, "_process_name", return_value="chrome.exe"))
        self.real_watch = win._EditorWatch
        self.watch = self.enterContext(patch.object(win, "_EditorWatch")).return_value
        self.watch.ready = True
        self.watch.failed = False
        self.watch.reason = ""
        self.watch.check.return_value = True
        self.owner = 101
        self.sequence = 55
        self.data = None

        def thread(hwnd, pid):
            c.cast(pid, c.POINTER(win.D)).contents.value = (
                os.getpid() if hwnd == self.owner else self.focus.pid
            )
            return self.focus.thread

        def put_data(fmt, handle):
            self.sequence += 1
            self.data = self.buffer.raw
            return handle

        def allocate(flags, size):
            self.buffer = c.create_string_buffer(size)
            return 502

        self.api.GetWindowThreadProcessId.side_effect = thread
        self.api.GetAsyncKeyState.return_value = 0
        self.api.GetClipboardSequenceNumber.side_effect = lambda: self.sequence
        self.api.GetClipboardOwner.return_value = self.owner
        self.api.SetClipboardData.side_effect = put_data
        self.api.SendInput.return_value = 4
        self.kernel.GlobalAlloc.side_effect = allocate
        self.kernel.GlobalLock.side_effect = lambda _: c.addressof(self.buffer)
        self.kernel.GlobalUnlock.return_value = 0

    def capture(self):
        target = win.CaptureTarget(owner_hwnd=self.owner)
        self.addCleanup(target.close)
        return target

    def test_document_hosts_and_one_complete_unicode_paste(self):
        for name in ("feishu.exe", "lark.exe", "chrome.exe", "msedge.exe"):
            with self.subTest(name=name):
                self.api.reset_mock()
                self.watch.reset_mock()
                self.host.return_value = name
                target = self.capture()
                self.assertTrue(target.auto_allowed)
                content = "中文😀" * 2026 + "\r\n第二段\n第三段\r末段"
                self.assertTrue(target.insert(content))
                self.assertTrue(target.clipboard_written)
                self.assertTrue(target.paste_sent)
                self.assertFalse(target.auto_allowed)
                self.assertFalse(target.insert("迟到的回调"))
                self.assertEqual(self.watch.check.call_count, 2)
                self.api.OpenClipboard.assert_called_once_with(self.owner)
                self.api.RegisterClipboardFormatW.assert_not_called()
                self.api.SetClipboardData.assert_called_once_with(13, 502)
                self.api.CloseClipboard.assert_called_once()
                self.api.EmptyClipboard.assert_called_once()
                self.kernel.GlobalFree.assert_not_called()
                self.assertEqual(self.data.decode("utf-16-le"),
                                 "中文😀" * 2026 + "\r\n第二段\r\n第三段\r\n末段\0")
                self.api.GetClipboardData.assert_not_called()
                self.api.SendInput.assert_called_once()
                count, keys, size = self.api.SendInput.call_args.args
                self.assertEqual((count, size), (4, 40 if c.sizeof(win.P) == 8 else 28))
                self.assertEqual([(k.kind, k.key.vk, k.key.scan, k.key.flags) for k in keys],
                                 [(1, 17, 0, 0), (1, 86, 0, 0), (1, 86, 0, 2), (1, 17, 0, 2)])

    def test_dictation_rejects_html_for_documents_and_native_edit(self):
        for native in (False, True):
            if native:
                self.current.return_value = replace(self.focus, kind="edit", caret=self.focus.control)
            edit = win._Edit(4, 1, 2, 100) if native else None
            with self.subTest(native=native), patch.object(win, "_edit_state", return_value=edit):
                target = self.capture()
                self.assertTrue(target.auto_allowed)
                self.assertFalse(target.insert("表头\t数值", html=b"<table/>"))
                self.assertFalse(target.insert("重复"))
        self.api.RegisterClipboardFormatW.assert_not_called()
        self.api.OpenClipboard.assert_not_called()
        self.api.SendMessageTimeoutW.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_no_owner_or_unrelated_program(self):
        self.assertFalse(win.CaptureTarget().insert("没有剪贴板所有者"))
        for name in ("cmd.exe", "windowsterminal.exe", "notfeishu.exe", "msedgewebview2.exe"):
            self.host.return_value = name
            self.assertFalse(self.capture().insert("危险"))
        self.api.GetClipboardSequenceNumber.assert_not_called()
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_invalid_text_and_held_keys_do_nothing(self):
        for text in ("", "　 ", "前\0后", "前\x08后", "\ud800"):
            self.assertFalse(self.capture().insert(text))
        for vk in (0xA5, 18, 16, 17, 86, 1):
            self.api.GetAsyncKeyState.side_effect = lambda key: 0x8000 if vk == key else 0
            self.assertFalse(self.capture().insert("尚未松开"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_unverified_or_changed_editor_does_not_copy(self):
        self.watch.check.return_value = False
        self.assertFalse(self.capture().insert("未通过复核"))
        self.watch.failed = True
        self.assertFalse(self.capture().insert("UIA 不可用"))
        self.watch.failed = False
        self.watch.check.return_value = True
        for event, hwnd in ((3, 999), (0x8005, 888)):
            target = self.capture()
            target._callback(None, event, hwnd, -4, 0, 0, 0)
            target._callback(None, event, self.focus.window if event == 3 else self.focus.control,
                             0, 0, 0, 0)
            self.assertFalse(target.insert("窗口或焦点移走又返回"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_blink_and_text_events_do_not_disqualify_same_paste_target(self):
        target = self.capture()
        self.current.return_value = replace(self.focus, caret=456)
        for event in (0x8003, 0x8005, 0x800B, 0x8014):
            target._callback(None, event, self.focus.control, -8, 0, 0, 0)
            target.poll()
        self.assertTrue(target.insert("整段内容"))
        self.assertFalse(target.insert("不要重发"))
        self.api.SendInput.assert_called_once()

    def test_feishu_empty_line_repeated_foreground_and_focus_still_pastes_once(self):
        self.host.return_value = "feishu.exe"
        target = self.capture()
        for _ in range(2):
            target._callback(None, 3, self.focus.window, 0, 0, 0, 0)
            target._callback(None, 0x8005, self.focus.control, -4, 0, 0, 0)
            target.poll()
        self.assertTrue(target.auto_allowed, target.reason)
        self.assertTrue(target.insert("空白行听写"))
        self.assertFalse(target.insert("重复"))
        self.api.SendInput.assert_called_once()

    def test_title_change_still_blocks_paste(self):
        target = self.capture()
        target._callback(None, 0x800C, self.focus.window, 0, 0, 0, 0)
        self.assertFalse(target.insert("文档切换"))
        self.api.SendInput.assert_not_called()

    def live_guard(self, host, text, *, fail_automation=False, before_insert=None, **options):
        # Real watch thread, CaptureTarget and clipboard transaction. Only the
        # Win32/COM boundary is simulated; do not touch the user's desktop.
        self.host.return_value = host
        fields = {20: options.get("pid", self.focus.pid), 26: options.get("focused", 1),
                  28: 1, 35: int(options.get("password", False)),
                  38: options.get("offscreen", 0), 21: options.get("kind", 50030)}

        def integer(obj, slot, *args):
            if obj == "uia":
                return int(args[0] == args[1])
            if obj == "doc":
                return {20: options.get("doc_pid", self.focus.pid), 21: 50030}[slot]
            if obj in ("value/input", "value/another"):
                return options.get("readonly", 0)
            return fields[slot]

        def string(obj, slot):
            if slot == 30:
                return options.get("classes", "")
            self.assertIn(obj, ("value/doc", "value/input") if fields[21] == 50030 else ("value/doc",))
            return options.get("url", "https://my.feishu.cn/wiki/Example")

        with patch.object(win, "_EditorWatch", self.real_watch), patch.object(
            win, "_automation", return_value="uia",
            side_effect=OSError if fail_automation else options.get("initialization")
        ), patch.object(win, "_uia_ptr", side_effect=lambda _, obj, slot, *args:
                        {8: getattr(self, "element", "input"), 16: "walker", 3: "doc"}[slot]), patch.object(
            win, "_uia_int", side_effect=integer
        ), patch.object(win, "_uia_string", side_effect=string), patch.object(
            win, "_value_pattern", side_effect=lambda _, elem, **kw: "value/" + elem
        ), patch.object(win, "_check_selection", side_effect=options.get("selection", OSError)):
            target = self.capture()
            try:
                deadline = time.monotonic() + 1
                watch = target._web
                while not (watch._started.is_set() or watch.failed):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.001)
                if before_insert:
                    before_insert(target)
                target.poll()
                return target.auto_allowed and target.insert(text)
            finally:
                target.close()
                self.assertTrue(win._uia_lock.acquire(timeout=1))
                win._uia_lock.release()

    def test_real_watch_delivers_without_caret_pattern_and_marker_classes(self):
        for host, kind in (("chrome.exe", 50030), ("msedge.exe", 50026), ("feishu.exe", 50004)):
            with self.subTest(host=host):
                self.api.reset_mock()
                self.assertTrue(self.live_guard(host, "第一段\n第二段", kind=kind))
                self.api.SendInput.assert_called_once()
                self.assertEqual(self.data.decode("utf-16-le"), "第一段\r\n第二段\0")

    def test_chromium_virtual_focus_requires_stable_element_and_child(self):
        for host in ("feishu.exe", "chrome.exe"):
            for change in ("none", "element", "child", "no_uia"):
                with self.subTest(host=host, change=change):
                    self.api.reset_mock()
                    self.element = "input"

                    def report(target):
                        for child in (-31, -32 if change == "child" else -31):
                            target._callback(None, 0x8005, self.focus.control, -4, child, 0, 0)
                        if change == "element":
                            self.element = "another"

                    self.assertEqual(self.live_guard(host, "测试", kind=50004, before_insert=report,
                                                     fail_automation=change == "no_uia"), change == "none")
                    self.assertEqual(self.api.SendInput.call_count, int(change == "none"))
                    self.assertEqual(self.api.OpenClipboard.call_count, int(change == "none"))

    def test_uia_initialization_failure_never_allows_paste(self):
        for host in ("chrome.exe", "msedge.exe", "feishu.exe"):
            self.assertFalse(self.live_guard(host, "不明页面", fail_automation=True))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_uia_recovery_still_checks_address_selection_and_readonly(self):
        for options in (dict(url="https://example.org/wiki/example"), dict(readonly=1),
                        dict(selection=win._UnsafeTarget("选区"))):
            with self.subTest(options=options):
                self.assertFalse(self.live_guard("feishu.exe", "拒绝", kind=50004,
                                                 initialization=[OSError, "uia"], **options))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.assertTrue(self.live_guard("feishu.exe", "已恢复", initialization=[OSError, "uia"]))
        self.api.SendInput.assert_called_once()

    def test_known_unsafe_targets_never_use_fallback(self):
        for host in ("feishu.exe", "chrome.exe"):
            for options in (dict(password=True), dict(readonly=1), dict(classes="comment"),
                            dict(pid=89), dict(doc_pid=89), dict(focused=0), dict(offscreen=1),
                            dict(url="https://example.org/wiki/example"), dict(classes="search"),
                            dict(selection=win._UnsafeTarget("选取的文字"))):
                with self.subTest(host=host, options=options):
                    self.assertFalse(self.live_guard(host, "保留草稿", kind=50004, **options))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_dictation_requires_nonzero_clipboard_sequence_from_capture(self):
        self.sequence = 0
        target = self.capture()
        self.assertFalse(target.auto_allowed)
        self.assertEqual(target.reason, "无法确认剪贴板")
        self.sequence = 42
        self.assertFalse(target.insert("禁止重新授权"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_clipboard_changes_before_copy(self):
        target = self.capture()
        self.sequence += 1
        self.assertFalse(target.insert("录音期间复制了别的内容"))
        self.assertEqual(target.reason, "剪贴板已变化")
        self.api.OpenClipboard.assert_not_called()

        def changed(_):
            self.sequence += 1
            return 1

        self.api.OpenClipboard.side_effect = changed
        self.assertFalse(self.capture().insert("打开剪贴板前又有更改"))
        self.api.CloseClipboard.assert_called_once()
        self.api.EmptyClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_revalidate_after_copy_and_never_restore(self):
        for change in ("owner", "sequence", "focus", "key", "range"):
            with self.subTest(change=change):
                self.api.reset_mock()
                self.api.GetClipboardOwner.return_value = self.owner
                self.api.GetAsyncKeyState.return_value = 0
                self.current.return_value = self.focus
                target = self.capture()

                def check():
                    if target.clipboard_written:
                        if change == "owner":
                            self.api.GetClipboardOwner.return_value = 77
                        elif change == "sequence":
                            self.sequence += 1
                        elif change == "focus":
                            self.current.return_value = replace(self.focus, control=89)
                        elif change == "key":
                            self.api.GetAsyncKeyState.return_value = 0x8000
                        elif change == "range":
                            return False
                    return True

                self.watch.check.side_effect = check
                self.assertFalse(target.insert("不粘贴"))
                self.assertTrue(target.clipboard_written)
                self.assertFalse(target.paste_sent)
                self.api.SendInput.assert_not_called()
                self.api.SetClipboardData.assert_called_once()
                self.api.EmptyClipboard.assert_called_once()
                self.kernel.GlobalFree.assert_not_called()

    def test_clipboard_busy_or_write_failure_no_key_no_leak(self):
        for method in ("OpenClipboard", "EmptyClipboard", "SetClipboardData", "CloseClipboard"):
            with self.subTest(method=method):
                self.kernel.reset_mock()
                self.api.reset_mock()
                with patch.object(self.api, method, return_value=0):
                    target = self.capture()
                    self.assertFalse(target.insert("写入失败"))
                    self.assertFalse(target.insert("不可重试"))
                    self.assertEqual(target.clipboard_written, method == "CloseClipboard")
                    self.assertEqual(self.kernel.GlobalFree.call_count, int(method != "CloseClipboard"))
                    self.api.SendInput.assert_not_called()

    def test_partial_submission_does_not_retry(self):
        for count in range(4):
            self.api.SendInput.reset_mock()
            self.api.SendInput.return_value = count
            target = self.capture()
            self.assertFalse(target.insert("完整段落"))
            self.assertFalse(target.paste_sent)
            self.assertTrue(target.clipboard_written)
            self.assertFalse(target.insert("再次"))
            self.assertEqual(self.api.SendInput.call_count, 2 if count else 1)
            if count:
                size, keys, _ = self.api.SendInput.call_args.args
                self.assertEqual(size, 2 if count == 2 else 1)
                self.assertEqual([(k.key.vk, k.key.flags) for k in keys],
                                 [(86, 2), (17, 2)] if count == 2 else [(17, 2)])

    def test_virtual_node_hiding_does_not_hide_browser(self):
        target = self.capture()
        target._callback(None, 0x8003, self.focus.control, -4, 123, 0, 0)
        target._callback(None, 0x8003, self.focus.control, -8, 0, 0, 0)
        self.assertTrue(target.auto_allowed)
        target._callback(None, 0x8003, self.focus.control, 0, 0, 0, 0)
        self.assertFalse(target.auto_allowed)


class FocusTests(unittest.TestCase):
    def test_optional_selection_blocks_only_known_multiple_or_nonempty_ranges(self):
        for count, distance in ((0, 0), (2, 0), (1, -4), (1, 0)):
            with self.subTest(count=count, distance=distance), patch.object(
                win, "_uia_ptr", return_value=win.P(42)
            ), patch.object(win, "_uia_int", side_effect=[count, distance]):
                if not count or distance == 0 and count == 1:
                    self.assertIsNone(win._check_selection(None, None))
                else:
                    with self.assertRaises(win._UnsafeTarget):
                        win._check_selection(None, None)

    def test_document_url_must_match_host_and_path(self):
        for url in ("https://my.feishu.cn/wiki/ABc123", "https://a.larksuite.com/docx/A?from=1",
                    "https://feishu.cn/docs/123#heading"):
            self.assertIsNotNone(win._DOC_URL.fullmatch(url))
        for url in ("https://evil.example/feishu.cn/docx/a", "https://feishu.cn@evil.test/wiki/a",
                    "http://my.feishu.cn/docx/ABC", "https://feishu.cn.evil.test/docx/ABC",
                    "https://my.feishu.cn/im/123", "https://my.feishu.cn/wiki/", "飞书文档"):
            self.assertIsNone(win._DOC_URL.fullmatch(url))

    def test_native_doc_url_uses_only_canonical_feishu_path(self):
        self.assertEqual(win._native_url("https://A-1.my.feishu.cn/wiki/ExAMPle/?share=b#block"),
                         "https://a-1.my.feishu.cn/wiki/ExAMPle")
        for url in ("https://my.feishu.cn/docs/X", "https://my.larksuite.com/docx/X",
                    "https://my.feishu.cn.evil.test/wiki/X", "https://feishu.cn@evil.test/wiki/X",
                    "https://my.feishu.cn/docx/X/more", "https://my.feishu.cn/docx/X%0a123",
                    "https://-x.feishu.cn/wiki/a", "https://my.feishu.cn/docx/X_1"):
            self.assertIsNone(win._native_url(url), url)

    def test_document_verification(self):
        focus = win._Focus(1, 2, 3, 4, "chrome_widgetwin_1", None)
        fields = {20: focus.pid, 26: 1, 28: 1, 35: 0, 38: 0, 21: 50026}
        values = {"classes": "zone-container text-editor empty", "url": "https://my.feishu.cn/wiki/a",
                  "readonly": 0}

        def integer(obj, slot, *args):
            if obj == "uia":
                return int(args[0] == args[1])
            if obj == "document":
                return {20: focus.pid, 21: 50030}[slot]
            if obj == "value/element":
                return values["readonly"]
            return fields[slot]

        def string(obj, slot):
            # 绝不能请求编辑器正文。
            return values[{("element", 30): "classes", ("value/document", 4): "url"}[obj, slot]]

        self.enterContext(patch.object(win, "_uia_int", side_effect=integer))
        self.enterContext(patch.object(win, "_uia_string", side_effect=string))
        self.enterContext(patch.object(win, "_value_pattern",
                                      side_effect=lambda _, elem, **kw: "value/" + elem))
        self.enterContext(patch.object(win, "_uia_ptr", side_effect=lambda _, obj, slot, *args:
                                      {8: "element", 16: "walker", 3: "document", 11: "element"}[slot]))
        self.enterContext(patch.object(win, "_check_selection", side_effect=OSError))
        point = win._editor_point(None, "uia", focus)
        self.assertEqual(point.document, "document")
        self.assertIsNone(point.native_url)  # 普通听写只应保留地址哈希。
        with patch.dict(values, classes=""):
            self.assertEqual(win._editor_point(None, "uia", focus), point)
        for change in ({20: 99}, {26: 0}, {28: 0}, {35: 1}, {38: 1}, {21: 50000}):
            with patch.dict(fields, change), self.assertRaises(OSError):
                win._editor_point(None, "uia", focus)
        for change in ({"classes": "search"}, {"classes": "zone-container text-editor comment"},
                       {"url": "https://unrelated.test"}, {"readonly": 1}):
            with patch.dict(values, change), self.assertRaises(OSError):
                win._editor_point(None, "uia", focus)

    def test_page_identity_and_address_still_required_for_browser(self):
        original = win._EditorPoint("document", 42)
        for answer in (0, 1):
            with patch.object(win, "_uia_int", return_value=answer):
                self.assertEqual(bool(original.matches(None, original)), bool(answer))
        self.assertFalse(original.matches(None, replace(original, address_hash=43)))

    def test_watch_fails_permanently_on_changed_page(self):
        point = Mock()
        point.matches.side_effect = [True, False]
        with patch.object(win, "_automation"), patch.object(win, "_editor_point", return_value=point):
            watch = win._EditorWatch(None)
            try:
                self.assertTrue(watch.check())
                self.assertFalse(watch.check())
                self.assertTrue(watch.failed)
                self.assertFalse(watch.check())
            finally:
                watch.close()
                self.assertTrue(win._uia_lock.acquire(timeout=1))
                win._uia_lock.release()

    def test_desktop_missing_then_seen_document_becomes_binding(self):
        # A particular client may expose its first URL a moment after capture.
        first, second = win._EditorPoint("one", 11), win._EditorPoint("two", 22)
        with patch.object(win, "_automation"), patch.object(win, "_editor_point",
                                                          side_effect=[None, first, second]):
            watch = win._EditorWatch(None, desktop=True)
            try:
                self.assertTrue(watch.check())
                self.assertFalse(watch.check())
                self.assertEqual(watch.reason, "飞书页面已切换")
            finally:
                watch.close()
                self.assertTrue(win._uia_lock.acquire(timeout=1))
                win._uia_lock.release()

    def test_pending_probe_cannot_authorize_paste(self):
        pending, release = threading.Event(), threading.Event()

        def blocked(*args):
            pending.set()
            release.wait(2)
            raise win._UnsafeTarget("选区")

        with patch.object(win, "_automation"), patch.object(win, "_editor_point", side_effect=blocked):
            watch = win._EditorWatch(None, desktop=True)
            try:
                self.assertTrue(pending.wait(1))
                self.assertFalse(watch.ready)
                self.assertFalse(watch.check())
                self.assertFalse(watch.check())
                self.assertTrue(watch.failed)
            finally:
                release.set()
                watch.close()
                self.assertTrue(win._uia_lock.acquire(timeout=1))
                win._uia_lock.release()

    def test_busy_uia_thread_is_not_a_missing_caret(self):
        with win._uia_lock:
            watch = win._EditorWatch(None, desktop=True)
            try:
                self.assertTrue(watch._closed.wait(1))
                self.assertFalse(watch.ready)
                self.assertFalse(watch.check())
            finally:
                watch.close()

    def test_own_process_blocked(self):
        with patch.object(win, "_u") as api:
            def gui(_thread, ptr):
                info = c.cast(ptr, c.POINTER(win._GuiInfo)).contents
                info.focus = info.active = 12
                return True

            def pid(_hwnd, ptr):
                c.cast(ptr, c.POINTER(win.D)).contents.value = os.getpid()
                return 3

            api.GetGUIThreadInfo.side_effect = gui
            api.GetWindowThreadProcessId.side_effect = pid
            api.GetForegroundWindow.return_value = 12
            target = win.CaptureTarget()
            self.assertFalse(target.insert("不能写给自己"))
            api.SetWinEventHook.assert_not_called()
            api.SendInput.assert_not_called()
