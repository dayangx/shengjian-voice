"""右 Alt 的 Win32 和 UIA 边界全部替换，不访问真实窗口和剪贴板。"""

import ctypes as c
from dataclasses import replace
import os
import sys
import unittest
from unittest.mock import patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows 专用")

from voice_input import win_target as win


class DictationTests(unittest.TestCase):
    def setUp(self):
        def mock(name, **kwargs):
            return self.enterContext(patch.object(win, name, **kwargs))

        self.api = mock("_u")
        self.memory = mock("_kernel")
        self.watch = mock("_EditorWatch")
        self.host = mock("_document_host")
        self.password = mock("_focused_password", return_value=False)
        self.message = mock("_message", return_value=0)
        self.focus = win._Focus(3, 4, os.getpid() + 1, 10, "canvas", None)
        self.current = mock("_focus", return_value=self.focus)
        self.owner = 5
        self.target = win.DictationTarget(owner_hwnd=self.owner)

        def thread(hwnd, pid):
            c.cast(pid, c.POINTER(win.D)).contents.value = os.getpid() if hwnd == self.owner else 0
            return 1

        def allocate(flags, size):
            self.buffer = c.create_string_buffer(size)
            return 6

        self.api.GetWindowThreadProcessId.side_effect = thread
        self.api.GetWindowLongW.return_value = 4
        self.api.GetAsyncKeyState.return_value = 0
        self.api.GetClipboardSequenceNumber.return_value = 0
        self.api.GetClipboardOwner.return_value = self.owner
        self.api.IsClipboardFormatAvailable.return_value = 1
        self.api.SendInput.return_value = 4
        self.memory.GlobalAlloc.side_effect = allocate
        self.memory.GlobalLock.side_effect = lambda _: c.addressof(self.buffer)
        self.memory.GlobalUnlock.return_value = 0

    def test_only_uses_foreground_at_delivery_no_page_or_caret_or_clipboard_baseline(self):
        for window in (15, 16, 17):
            self.current.return_value = replace(self.focus, window=window, kind="chrome_renderwidgethosthwnd")
            self.target.poll()
            self.assertTrue(self.target.auto_allowed)
        self.assertFalse(self.api.mock_calls)
        self.current.assert_not_called()
        self.password.assert_not_called()
        text = "中文😀" * 2500 + "\n下一行\r\n最后一行"
        self.assertTrue(self.target.insert(text))
        self.assertTrue(self.target.clipboard_written and self.target.paste_attempted and self.target.paste_sent)
        self.assertFalse(self.target.insert("重复"))
        self.assertFalse(self.target.auto_allowed)
        self.host.assert_not_called()
        self.watch.assert_not_called()
        self.message.assert_not_called()
        self.api.SetWinEventHook.assert_not_called()
        self.api.GetClipboardData.assert_not_called()
        self.api.SetClipboardData.assert_called_once_with(13, 6)
        self.assertEqual(self.buffer.raw.decode("utf-16-le"), "中文😀" * 2500 + "\r\n下一行\r\n最后一行\0")
        self.api.SendInput.assert_called_once()
        self.assertEqual([(x.key.vk, x.key.flags) for x in self.api.SendInput.call_args.args[1]],
                         [(17, 0), (86, 0), (86, 2), (17, 2)])

    def test_native_edit_normal_paste_even_without_caret_no_selection_query(self):
        self.current.return_value = replace(self.focus, kind="edit")
        self.assertTrue(self.target.insert("按正常粘贴替换选中内容"))
        self.password.assert_not_called()
        self.message.assert_called_once_with(self.focus.control, 0xD2)
        self.api.SendInput.assert_called_once()

    def test_retries_only_opening_clipboard(self):
        self.api.OpenClipboard.side_effect = [0, 0, 1]
        self.assertTrue(self.target.insert("一份"))
        self.assertEqual(self.api.OpenClipboard.call_count, 3)
        self.api.EmptyClipboard.assert_called_once()
        self.api.SetClipboardData.assert_called_once()
        self.api.CloseClipboard.assert_called_once()
        self.api.SendInput.assert_called_once()
        self.memory.GlobalFree.assert_not_called()

    def test_busy_clipboard_does_not_erase_or_send(self):
        self.api.OpenClipboard.return_value = 0
        self.assertFalse(self.target.insert("留稿"))
        self.assertFalse(self.target.insert("不能补发"))
        self.assertEqual(self.target.reason, "剪贴板正忙")
        self.memory.GlobalFree.assert_called_once_with(6)
        self.api.EmptyClipboard.assert_not_called()
        self.api.CloseClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_refuses_password_readonly_desktop_and_own_window(self):
        self.api.GetDesktopWindow.return_value = 14
        self.api.GetShellWindow.return_value = 15
        for focus in (replace(self.focus, pid=os.getpid()), replace(self.focus, window=self.owner),
                      replace(self.focus, window=14), replace(self.focus, window=15),
                      replace(self.focus, kind="workerw")):
            self.current.return_value = focus
            self.assertFalse(win.DictationTarget(self.owner).insert("禁止粘贴"))
        self.current.return_value = self.focus
        self.password.return_value = True
        self.assertFalse(self.target.insert("密码框"))
        self.password.return_value = False
        self.current.return_value = replace(self.focus, kind="richedit50w")
        for style, password_char in ((0x20, 0), (0x800, 0), (4, 42)):
            self.api.GetWindowLongW.return_value = style
            self.message.return_value = password_char
            self.assertFalse(win.DictationTarget(self.owner).insert("受保护"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_desktop_child_and_stale_owner_are_not_targets(self):
        self.assertFalse(win.DictationTarget(999).insert("无效的窗口句柄"))
        self.current.return_value = replace(self.focus, kind="syslistview32")
        self.api.GetClassNameW.side_effect = lambda _, name, size: setattr(name, "value", "WorkerW")
        self.assertFalse(self.target.insert("桌面图标"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_failed_write_closes_and_frees_once_without_send(self):
        self.api.SetClipboardData.return_value = 0
        self.assertFalse(self.target.insert("失败"))
        self.assertFalse(self.target.clipboard_written or self.target.paste_attempted)
        self.api.CloseClipboard.assert_called_once()
        self.memory.GlobalFree.assert_called_once_with(6)
        self.api.SendInput.assert_not_called()

    def test_cancelled_and_invalid_text_have_no_side_effects(self):
        self.target.close()
        self.assertFalse(self.target.insert("取消"))
        for text in ("", "\t　 ", "前\0后", "\ud800", "\x1b"):
            target = win.DictationTarget(self.owner)
            self.assertFalse(target.insert(text))
            self.assertFalse(target.insert("迟到"))
        self.current.assert_not_called()
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_change_while_opening_clipboard_never_empties_it(self):
        self.current.side_effect = [self.focus, replace(self.focus, window=42)]
        self.assertFalse(self.target.insert("粘贴期间跨窗口"))
        self.api.EmptyClipboard.assert_not_called()
        self.api.CloseClipboard.assert_called_once()
        self.api.SendInput.assert_not_called()

    def test_races_after_copy_never_send(self):
        for case in ("focus", "key", "owner", "sequence", "format"):
            with self.subTest(case=case):
                target = win.DictationTarget(self.owner)

                def change():
                    if case == "focus":
                        self.current.return_value = replace(self.focus, control=42)
                    if case == "key":
                        self.api.GetAsyncKeyState.return_value = 0x8000
                    if case == "owner":
                        self.api.GetClipboardOwner.return_value = 99
                    if case == "sequence":
                        self.api.GetClipboardSequenceNumber.side_effect = [123, 124]
                    if case == "format":
                        self.api.IsClipboardFormatAvailable.return_value = 0
                    return 1

                self.api.CloseClipboard.side_effect = change
                self.current.return_value = self.focus
                self.api.GetAsyncKeyState.return_value = 0
                self.api.GetClipboardOwner.return_value = self.owner
                self.api.GetClipboardSequenceNumber.side_effect = None
                self.assertFalse(target.insert("发送前重新核对"))
                self.assertTrue(target.clipboard_written)
                self.assertFalse(target.paste_attempted)
                self.api.SendInput.assert_not_called()

    def test_partial_or_failed_input_never_repeats_v(self):
        for count in (0, 1, 2, 3):
            self.api.SendInput.reset_mock()
            self.api.SendInput.return_value = count
            target = win.DictationTarget(self.owner)
            self.assertFalse(target.insert("部分发送"))
            self.assertTrue(target.paste_attempted)
            self.assertFalse(target.paste_sent)
            self.assertFalse(target.insert("迟到"))
            calls = self.api.SendInput.call_args_list
            self.assertEqual(len(calls), 2 if count else 1)
            if count:
                self.assertTrue(all(k.key.flags == 2 for k in calls[-1].args[1]))


class PasswordTests(unittest.TestCase):
    def test_only_reads_password_flag_and_tolerates_unavailable_uia(self):
        with patch.object(win, "_automation", return_value="uia") as start, patch.object(
            win, "_uia_ptr", return_value="focus"
        ) as ptr, patch.object(win, "_uia_int", return_value=1) as integer:
            self.assertTrue(win._focused_password())
            self.assertEqual(ptr.call_args.args[1:], ("uia", 8))
            integer.assert_called_once_with("focus", 35)
            start.side_effect = OSError
            self.assertFalse(win._focused_password())
