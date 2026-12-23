"""F8 回填。全替身输入、选区和剪贴板，不访问桌面、麦克风或任何应用。"""
import ctypes as c
import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import call, patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows 专用")

from voice_input import assist_target as assist, win_target as win


_TSV = "名称\t数量\n苹果😀\t2"
_HTML = (
    "Version:1.0\r\nStartHTML:0000000105\r\nEndHTML:0000000261\r\n"
    "StartFragment:0000000137\r\nEndFragment:0000000229\r\n"
    "<html><body><!--StartFragment-->"
    "<table><tr><th>名称</th><th>数量</th></tr><tr><td>苹果😀</td><td>2</td></tr></table>"
    "<!--EndFragment--></body></html>"
).encode()
_FORMAT = 0xC321


class AssistTargetTests(unittest.TestCase):
    def setUp(self):
        self.api = self.enterContext(patch.object(win, "_u"))
        self.kernel = self.enterContext(patch.object(win, "_kernel"))
        self.auto = self.enterContext(patch.object(win, "_auto"))
        self.owner = 101
        self.focus = win._Focus(121, 425, 78, 90, "chrome_renderwidgethosthwnd", None)
        self.current = self.enterContext(patch.object(win, "_focus", return_value=self.focus))
        self.host = self.enterContext(patch.object(win, "_process_name", return_value="chrome.exe"))
        self.sequence = 111
        self.api.GetAsyncKeyState.return_value = 0
        self.api.GetClipboardSequenceNumber.side_effect = lambda: self.sequence
        self.api.GetClipboardOwner.return_value = self.owner
        self.api.GetWindowThreadProcessId.side_effect = self.thread
        self.api.RegisterClipboardFormatW.return_value = _FORMAT
        self.buffers = {}
        self.kernel.GlobalAlloc.side_effect = self.allocate
        self.kernel.GlobalLock.side_effect = lambda handle: c.addressof(self.buffers[handle])
        self.kernel.GlobalUnlock.return_value = 0
        self.api.SetClipboardData.side_effect = self.copy
        self.api.SendInput.return_value = 4
        self.url = "https://my.feishu.cn/wiki/Example"
        self.element, self.enclosing = "edit", "edit"
        self.text = "原始文字"
        self.span = (3, 7)
        self.missing = set()
        self.reads = []
        self.editor_text = None
        self.editor_bounds = None
        self.context_reads = []
        self.range_count = 1
        self.readonly = False
        self.password = False
        self.element_pid = self.document_pid = self.focus.pid
        self.focused = True
        self.offscreen = False
        self.classes = ""
        self.launch = self.enterContext(patch.object(win, "_automation", return_value="uia"))
        self.enterContext(patch.object(win, "_uia_ptr", side_effect=self.pointer))
        self.enterContext(patch.object(win, "_uia_int", side_effect=self.integer))
        self.enterContext(patch.object(win, "_uia_string", side_effect=self.string))
        self.enterContext(patch.object(win, "_com", side_effect=self.com))
        self.addCleanup(self.no_clipboard_read)

    def no_clipboard_read(self):
        self.api.GetClipboardData.assert_not_called()

    def thread(self, hwnd, pid):
        c.cast(pid, c.POINTER(win.D)).contents.value = os.getpid() if hwnd == self.owner else self.focus.pid
        return self.focus.thread

    def allocate(self, flags, size):
        handle = 502 + len(self.buffers)
        self.buffers[handle] = c.create_string_buffer(size)
        return handle

    def copy(self, fmt, handle):
        self.sequence += 1
        return handle

    def pointer(self, stack, obj, slot, *args, **kwargs):
        if isinstance(obj, tuple) and slot == 3:
            return list(obj)  # Clone, independent of the selected range.
        if isinstance(obj, str) and obj.startswith("pattern/") and slot in (4, 7):
            if self.editor_text is None:
                raise OSError("范围不支持扩展")
            if slot == 4:
                self.assertEqual((obj, args[0]), ("pattern/doc", "edit"))
            return self.editor_bounds or (0, len(self.editor_text))
        if slot == 14:
            if args[0].value == 10002:
                return "value/" + obj
            return None if obj in self.missing else "pattern/" + obj
        if slot == 11:
            return self.enclosing
        return {8: self.element, 16: "walker", 3: "doc", 5: "ranges", 4: self.span}[slot]

    def integer(self, obj, slot, *args):
        if obj == "uia":
            return int(args[0] == args[1])
        if obj == "ranges":
            return self.range_count
        if isinstance(obj, list) and slot == 14:
            side, unit, count = (arg.value for arg in args)
            self.assertEqual(unit, 0)
            self.assertEqual(abs(count), assist._NEARBY)
            original = obj[side]
            obj[side] = max(0, min(original + count, len(self.editor_text)))
            return obj[side] - original
        if isinstance(obj, (tuple, list)):
            self.assertEqual(slot, 5)
            return obj[args[0].value] - args[1][args[2].value]
        if obj.startswith("value/"):
            return self.readonly
        return {20: self.document_pid if obj == "doc" else self.element_pid,
                21: 50030 if obj == "doc" else 50004,
                26: self.focused, 28: 1, 35: self.password, 38: self.offscreen}[slot]

    def string(self, obj, slot):
        if slot == 30:
            return self.classes
        self.assertEqual((obj, slot), ("value/doc", 4))  # 不读控件 Value
        return self.url

    def com(self, obj, slot, *args):
        if slot == 15:
            self.assertIsInstance(obj, list)
            obj[args[0].value] = args[1][args[2].value]
            return 0
        if slot == 9:
            attr = args[1].contents
            attr.vt = 11
            c.c_short.from_buffer(attr, 8).value = -1 if self.readonly else 0
            return 0
        self.assertEqual(slot, 12)
        if isinstance(obj, list):
            self.assertEqual(args[0].value, assist._NEARBY * 2 + 1)
            self.assertLessEqual(obj[0], obj[1])
            self.context_reads.append(tuple(obj))
            text = self.editor_text[obj[0]:obj[1]]
        else:
            self.assertEqual(args[0].value, assist.MAX_SELECTION + 1)
            self.assertLess(obj[0], obj[1])
            self.reads.append(obj)
            text = self.text
        self.value = c.create_unicode_buffer(text)
        self.auto.SysStringLen.return_value = len(text.encode("utf-16-le")) // 2
        args[1].contents.value = c.addressof(self.value)
        return 0

    def stop(self, t):
        t.close()
        self.assertTrue(win._uia_lock.acquire(timeout=1))
        win._uia_lock.release()

    def capture(self, wait=True, *, direct=False):
        t = assist.AssistTarget(owner_hwnd=self.owner, direct=direct)
        return self.wait_for_target(t, wait)

    def wait_for_target(self, t, wait=True):
        self.addCleanup(self.stop, t)
        if wait and t._web is not None:
            deadline = time.monotonic() + 1
            while not (t._web.ready or t._web.failed):
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.002)
        return t

    def test_direct_capture_poll_and_commit_never_touch_clipboard_or_paste(self):
        self.editor_text, self.span = "前后", (1, 1)
        for owner in (self.owner, None):
            with self.subTest(owner=owner):
                self.sequence = 0
                t = self.wait_for_target(assist.AssistTarget(owner_hwnd=owner, direct=True))
                self.assertEqual(t.native_anchor, (self.url, "前", "后"))
                self.assertFalse(t.arm_preview())  # 已定位原生地址，不能降级为粘贴。
                for sequence in (0, 11, 12):
                    self.sequence = sequence
                    t.poll()
                    self.assertTrue(t.verify_native(self.url), t.reason)
                self.assertFalse(t.insert("禁止粘贴"))
                self.stop(t)
        self.assertFalse([name for name, _, _ in self.api.method_calls if "Clipboard" in name])
        self.api.SendInput.assert_not_called()

    def test_direct_still_checks_original_focus_page_range_and_text(self):
        for name, changed in (("element", "other"), ("url", self.url + "b"), ("span", (4, 8)),
                              ("text", "同长新文"), ("readonly", True), ("document_pid", 89)):
            with self.subTest(name=name):
                t = self.capture(direct=True)
                url = t.native_url
                self.assertEqual(t.selected, self.text)
                with patch.object(self, name, changed):
                    self.assertFalse(t.verify_native(url))
                self.assertFalse(t.arm_preview())
                self.stop(t)
        self.api.GetClipboardSequenceNumber.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_controller_zero_sequence_reaches_one_scoped_native_submission(self):
        """Drive the controller and watcher together, with fake Windows, GPT and Feishu boundaries."""
        from unittest.mock import Mock
        from voice_input import app, feishu as fs
        self.sequence = 0
        self.url = "https://my.feishu.cn/wiki/Fixture00000000001"
        self.editor_text, self.span = "前文\n后文", (3, 3)
        self.launch.return_value = "uia"
        target = self.capture(direct=True)
        self.assertTrue(target.verified, target.reason)
        c = Mock(alive=True, serial=1, target=target, direct=True, remote=True, state="working", job=None)
        c.keys.cancel_pending = False
        c.cancelled.return_value = False
        c.spoken = "帮我做一份茶叶的列表，比如产地和口感。再写一段新手推荐。"
        c.begin_native.side_effect = lambda req: app.Controller.begin_native(c, req)
        c.language.submit.side_effect = lambda fn: fn()
        c.plan.account.complete.return_value = "|茶叶|产地|口感|\n|---|---|---|\n|龙井|杭州|清爽|\n\n新手选购时可以先尝少量。"
        doc = fs.Document("Doc00000000001", 1, fs.parse("<title>茶会</title><p>前文</p><p></p><p>后文</p>"))
        def write(edit, dispatch):
            self.assertEqual(edit.index, 2)
            self.assertFalse(edit.replace)
            self.assertEqual([e.tag for e in fs.parse(edit.xml)], ["table", "p"])
            self.assertTrue(dispatch())
            return fs.Change(doc.key, 2, 2, ("fixture",), "")
        with (patch.object(fs.Session, "open", return_value=fs.Session(self.url, "fixture", doc)) as opened,
              patch.object(fs.Session, "write", side_effect=write) as submitted):
            app.Controller.route_f8(c, 1, time.monotonic() + .8)
        opened.assert_called_once_with(self.url)
        submitted.assert_called_once()
        self.assertTrue(c.native_done.emit.call_args.args[1].change)
        self.assertEqual(c.plan.account.complete.call_args.kwargs["timeout"], 90)
        c.plan.account.complete.assert_called_once()
        c.local_writer.assert_not_called()
        self.assertFalse([name for name, _, _ in self.api.method_calls if "Clipboard" in name])
        self.api.SendInput.assert_not_called()

    def test_direct_without_address_requires_explicit_preview_on_same_watch(self):
        self.host.return_value = "feishu.exe"
        self.url, self.span, self.sequence = "", (9, 9), 0
        t = self.capture(direct=True)
        watch = t._web
        self.assertTrue(t.verified)
        self.assertIsNone(t.native_url)
        self.api.GetClipboardSequenceNumber.assert_not_called()
        self.sequence = 234
        self.assertTrue(t.arm_preview(), t.reason)
        self.assertIs(t._web, watch)
        self.assertEqual(self.launch.call_count, 1)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.assertTrue(t.insert("手动确认"))
        self.assertFalse(t.insert("重复"))
        self.api.SendInput.assert_called_once()

    def test_preview_switch_rechecks_target_and_cannot_refresh_clipboard(self):
        self.host.return_value = "feishu.exe"
        self.url, self.span = "", (9, 9)
        for name, changed in (("span", (8, 8)), ("element", "other"), ("sequence", 0)):
            with self.subTest(name=name):
                t = self.capture(direct=True)
                self.assertTrue(t.verified)
                with patch.object(self, name, changed):
                    self.assertFalse(t.arm_preview())
                self.assertFalse(t.arm_preview())
                self.assertFalse(t.insert("拒绝"))
                self.stop(t)
        t = self.capture(direct=True)
        self.current.return_value = replace(self.focus, window=777)
        self.assertFalse(t.arm_preview())
        self.current.return_value = self.focus
        self.assertFalse(t.arm_preview())
        self.stop(t)
        t = self.capture(direct=True)
        self.assertTrue(t.arm_preview())
        self.sequence += 1
        self.assertFalse(t.arm_preview())
        self.assertFalse(t.insert("剪贴板已更改"))
        self.assertEqual(t.reason, "剪贴板已变化")
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_preview_switch_needs_owner_and_stable_sequence_through_check(self):
        self.host.return_value = "feishu.exe"
        self.url, self.span = "", (9, 9)
        t = self.wait_for_target(assist.AssistTarget(direct=True))
        self.assertTrue(t.verified)
        self.assertFalse(t.arm_preview())
        self.assertFalse(t.insert("缺少剪贴板窗口"))
        self.api.GetClipboardSequenceNumber.assert_not_called()
        self.stop(t)
        t = self.capture(direct=True)
        with patch.object(self.api, "GetClipboardSequenceNumber", side_effect=[111, 112]):
            self.assertFalse(t.arm_preview())
        self.assertEqual(t.reason, "剪贴板已变化")
        self.assertFalse(t.insert("切换时剪贴板变化"))
        self.stop(t)
        t = self.capture(direct=True)
        self.assertTrue(t.arm_preview())
        self.owner = 999  # 原所有者窗口已不属于本进程。
        self.assertFalse(t.insert("不可覆盖剪贴板"))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_direct_unsettled_focus_keeps_explicit_same_document_reselection(self):
        self.span = (8, 8)
        with patch.object(self, "focused", False):
            original = self.capture(direct=True)
        self.assertFalse(original.arm_preview())
        self.assertTrue(original.can_reselect)
        self.api.GetClipboardSequenceNumber.assert_not_called()
        with patch.object(self, "url", self.url + "b"):
            fresh = self.wait_for_target(original.at_current_cursor())
            self.assertFalse(fresh.verified)
            self.stop(fresh)
        fresh = self.wait_for_target(original.at_current_cursor())
        self.assertTrue(fresh.verified)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_native_anchor_keeps_blank_lines_and_drops_transient_parameters(self):
        self.url = "https://my.feishu.cn/wiki/ExAmple4/?from=foo#share-abc"
        self.editor_text = "第一节\r\n\r\n\t第二节"
        self.span = (5, 5)
        t = self.capture()
        self.assertEqual(t.native_url, "https://my.feishu.cn/wiki/ExAmple4")
        self.assertEqual(t.native_anchor, (t.native_url, "第一节\r\n", "\r\n\t第二节"))
        self.assertTrue(t.verify_native(t.native_url))
        self.assertFalse(t.verify_native(t.native_url + "other"))
        self.assertEqual(self.context_reads, [(0, 5), (5, len(self.editor_text))])
        self.assertEqual(self.span, (5, 5))
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.url = "https://my.feishu.cn/wiki/Another"
        self.assertFalse(t.verify_native("https://my.feishu.cn/wiki/ExAmple4"))
        self.assertIsNone(t.native_anchor)
        self.assertIsNone(t.native_url)

    def test_native_anchor_boundaries_and_selection_from_document_provider(self):
        self.missing = {"edit"}
        self.url = "https://my.feishu.cn/docx/PrD4#heading"
        before, after = "前" * 180, "后" * 200
        self.editor_text = before + self.text + after
        self.span = (len(before), len(before) + len(self.text))
        t = self.capture()
        self.assertEqual(t.native_anchor, ("https://my.feishu.cn/docx/PrD4", before[-150:], after[:150]))
        self.assertEqual(t.selected, self.text)
        self.assertEqual(self.context_reads, [(30, 180), (184, 334)])
        self.api.SendInput.assert_not_called()

    def test_document_context_is_clamped_to_editor_before_get_text(self):
        self.missing = {"edit"}
        self.editor_text = "菜单甲\n\n乙评论"
        self.editor_bounds = (2, 6)
        self.span = (4, 4)
        t = self.capture()
        self.assertEqual(t.native_anchor, (self.url, "甲\n", "\n乙"))
        self.assertEqual(self.context_reads, [(2, 4), (4, 6)])
        self.span = (3, 3)
        self.assertFalse(t.verify_native(self.url))
        self.assertIsNone(t.native_anchor)
        self.assertFalse(t.verify_native(None))

    def test_native_anchor_edges_preserve_emoji_and_empty_document(self):
        for before, after in (("", ""), ("", "开头😀"), ("结尾😀", "")):
            self.editor_text = before + after
            self.span = (len(before), len(before))
            t = self.capture()
            self.assertEqual(t.native_anchor, (self.url, before, after))
            self.stop(t)

    def test_unmovable_middle_range_does_not_authorize_empty_context(self):
        self.editor_text = "第一段\n第二段"
        self.span = (4, 4)
        def no_move(obj, slot, *args):
            if slot == 14:
                return 0
            return self.integer(obj, slot, *args)
        with patch.object(win, "_uia_int", side_effect=no_move):
            t = self.capture()
            self.assertTrue(t.verify_native(self.url))
            self.assertIsNone(t.native_anchor)
            self.assertFalse(self.context_reads)
            self.stop(t)

    def test_missing_or_malformed_context_is_not_an_empty_document(self):
        for size, source in ((0, "原文"), (1, None), (1, "数据\0异常")):
            self.range_count, self.editor_text = size, source
            self.span = (2, 2)
            t = self.capture()
            self.assertTrue(t.verified)
            self.assertEqual(t.native_url, self.url)
            self.assertIsNone(t.native_anchor)
            self.stop(t)

    def test_native_anchor_does_not_read_context_when_write_target_is_uncertain(self):
        self.span, self.editor_text = (1, 1), "测试"
        for name, changed in (("url", "https://a.larksuite.com/docx/A"),
                              ("url", "https://my.feishu.cn/docs/B"),
                              ("classes", "comment"), ("password", True), ("readonly", True)):
            with self.subTest(name=name), patch.object(self, name, changed):
                t = self.capture()
                self.assertIsNone(t.native_url)
                self.assertIsNone(t.native_anchor)
                self.assertFalse(self.context_reads)
                self.stop(t)

    def test_address_change_during_initial_read_invalidates_anchor(self):
        self.editor_text = "正文"
        self.span = (1, 1)
        def change_url(obj, slot, *args):
            if slot == 12:
                self.url += "b"
            return self.com(obj, slot, *args)
        with patch.object(win, "_com", side_effect=change_url):
            t = self.capture()
            self.assertFalse(t.verified)
            self.assertIsNone(t.native_url)
            self.assertIsNone(t.native_anchor)

    def test_transient_focus_failure_checks_the_same_editor(self):
        self.span = (10, 10)
        flags = iter([False, False, True])
        def flicker(obj, slot, *args):
            return next(flags, True) if slot == 26 else self.integer(obj, slot, *args)
        with patch.object(win, "_uia_int", side_effect=flicker):
            target = self.capture()
            self.assertTrue(target.verified, target.reason)
            self.api.SendInput.assert_not_called()
            self.assertTrue(target.insert("确认正文"))
        self.api.SendInput.assert_called_once()
        self.assertFalse(self.reads)

    def test_different_editor_while_focus_settles_cannot_be_adopted(self):
        self.span = (10, 10)
        def switched(obj, slot, *args):
            if slot == 26:
                self.element = "other"
                return False
            return self.integer(obj, slot, *args)
        with patch.object(win, "_uia_int", side_effect=switched):
            target = self.capture()
            self.assertFalse(target.verified)
            self.assertIn("切换", target.reason)
        self.api.OpenClipboard.assert_not_called()

    def test_fresh_click_binds_collapsed_cursor_only_and_pastes_once(self):
        self.span = (10, 10)
        with patch.object(self, "focused", False):
            original = self.capture()
        self.assertFalse(original.verified)
        self.assertTrue(original.can_reselect)
        self.span = (12, 12)
        fresh = self.wait_for_target(original.at_current_cursor())
        self.assertTrue(fresh.verified, fresh.reason)
        self.assertFalse(fresh.can_reselect)
        self.api.OpenClipboard.assert_not_called()
        self.assertTrue(fresh.insert(_TSV, html=_HTML))
        self.assertFalse(fresh.insert(_TSV, html=_HTML))
        self.api.SendInput.assert_called_once()
        self.assertFalse(self.reads)

    def test_cursor_retry_cannot_use_foreign_page_or_selected_text(self):
        self.span = (10, 10)
        original = self.capture()
        self.assertTrue(original.verified)
        self.stop(original)
        for name, value in (("url", self.url + "new"), ("span", (3, 7)),
                            ("readonly", True), ("password", True), ("classes", "comment"),
                            ("offscreen", True), ("focused", False)):
            with self.subTest(changed=name), patch.object(self, name, value):
                fresh = self.wait_for_target(original.at_current_cursor())
                self.assertFalse(fresh.verified)
                self.assertFalse(fresh.insert("错误"))
                self.stop(fresh)
        self.current.return_value = replace(self.focus, window=999)
        fresh = self.wait_for_target(original.at_current_cursor())
        self.assertFalse(fresh.verified)
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_original_selection_cannot_retarget_to_an_insertion(self):
        target = self.capture()
        self.assertTrue(target.verified)
        self.assertFalse(target.can_reselect)
        self.span = (11, 11)
        with self.assertRaises(OSError):
            target.at_current_cursor()
        self.api.OpenClipboard.assert_not_called()

    def test_focus_failure_does_not_grant_a_different_document_or_untrusted_field(self):
        self.span = (11, 11)
        with patch.object(self, "focused", False):
            original = self.capture()
        with patch.object(self, "url", self.url + "other"):
            fresh = self.wait_for_target(original.at_current_cursor())
            self.assertFalse(fresh.verified)
            self.stop(fresh)
        for k, value in (("url", "https://example.com"), ("password", True),
                         ("classes", "comment"), ("readonly", True)):
            with self.subTest(k=k), patch.object(self, k, value):
                target = self.capture()
                self.assertFalse(target.can_reselect)
                self.stop(target)
        self.assertFalse(self.reads)
        self.api.SendInput.assert_not_called()

    def test_explicit_selection_preview_then_single_confirmed_paste(self):
        t = self.capture()
        self.assertTrue(t.verified)
        self.assertFalse(t.selection_unknown)
        self.assertEqual(t.selected, self.text)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.assertTrue(t.insert("标题\n- 新内容"))
        self.assertFalse(t.insert("重复"))
        self.assertTrue(t.paste_sent and t.clipboard_written)
        self.assertFalse(t.verified)
        self.api.RegisterClipboardFormatW.assert_not_called()
        self.assertEqual(self.buffers[502].raw.decode("utf-16-le"), "标题\r\n- 新内容\0")
        self.api.SendInput.assert_called_once()
        self.assertEqual([k.key.vk for k in self.api.SendInput.call_args.args[1]], [17, 86, 86, 17])
        self.assertGreaterEqual(len(self.reads), 3)

    def test_confirmed_table_publishes_both_formats_before_one_paste(self):
        self.span = (9, 9)
        t = self.capture()
        self.assertTrue(t.verified)
        self.api.RegisterClipboardFormatW.assert_not_called()
        self.api.OpenClipboard.assert_not_called()

        def ready_to_open(owner):
            self.assertEqual(self.kernel.GlobalUnlock.call_args_list, [call(502), call(503)])
            self.assertEqual(self.buffers[502].raw, _HTML + b"\0")
            self.assertEqual(self.buffers[503].raw.decode("utf-16-le"), "名称\t数量\r\n苹果😀\t2\0")
            return True

        self.api.OpenClipboard.side_effect = ready_to_open
        self.assertTrue(t.insert(_TSV, html=_HTML), t.reason)
        self.assertTrue(t.clipboard_written and t.paste_sent)
        self.assertFalse(t.insert(_TSV, html=_HTML))
        self.api.RegisterClipboardFormatW.assert_called_once_with("HTML Format")
        self.api.OpenClipboard.assert_called_once_with(self.owner)
        self.api.EmptyClipboard.assert_called_once()
        self.assertEqual(self.api.SetClipboardData.call_args_list, [call(_FORMAT, 502), call(13, 503)])
        self.api.CloseClipboard.assert_called_once()
        self.kernel.GlobalFree.assert_not_called()
        self.api.SendInput.assert_called_once()
        self.assertEqual([(k.key.vk, k.key.flags) for k in self.api.SendInput.call_args.args[1]],
                         [(17, 0), (86, 0), (86, 2), (17, 2)])
        self.assertFalse(self.reads)

    def test_table_never_replaces_selection_or_downgrades_invalid_data(self):
        t = self.capture()
        self.assertEqual(t.selected, self.text)
        self.assertFalse(t.insert(_TSV, html=_HTML))
        self.assertFalse(t.insert(_TSV))
        self.stop(t)
        self.span = (9, 9)
        for text, html in ((_TSV, b""), (_TSV, _HTML + b"\0"), ("", _HTML), ("a\0b", _HTML)):
            with self.subTest(text=text, html=html):
                t = self.capture()
                self.assertFalse(t.insert(text, html=html))
                self.stop(t)
        self.api.RegisterClipboardFormatW.assert_not_called()
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_table_preparation_failure_keeps_original_clipboard(self):
        self.span = (9, 9)
        self.api.RegisterClipboardFormatW.return_value = 0
        t = self.capture()
        self.assertFalse(t.insert(_TSV, html=_HTML))
        self.assertFalse(t.insert(_TSV))
        self.kernel.GlobalAlloc.assert_not_called()
        self.stop(t)

        self.api.RegisterClipboardFormatW.return_value = _FORMAT
        self.kernel.GlobalAlloc.side_effect = lambda flags, size: (
            0 if self.buffers else self.allocate(flags, size)
        )
        self.assertFalse(self.capture().insert(_TSV, html=_HTML))
        self.kernel.GlobalFree.assert_called_once_with(502)
        self.api.OpenClipboard.assert_not_called()
        self.api.EmptyClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_table_write_failure_frees_only_untransferred_handles_and_never_pastes(self):
        self.span = (9, 9)
        for writes, freed in (([0], [call(502), call(503)]), ([502, 0], [call(503)])):
            with self.subTest(writes=writes):
                self.api.reset_mock()
                self.kernel.reset_mock()
                self.buffers.clear()
                self.api.SetClipboardData.side_effect = writes
                t = self.capture()
                self.assertFalse(t.insert(_TSV, html=_HTML))
                self.assertEqual(t.clipboard_written, len(writes) == 2)
                self.assertFalse(t.paste_sent)
                self.assertFalse(t.insert(_TSV))
                self.api.EmptyClipboard.assert_called_once()
                self.api.CloseClipboard.assert_called_once()
                self.assertEqual(self.api.SetClipboardData.call_count, len(writes))
                self.assertEqual(self.kernel.GlobalFree.call_args_list, freed)
                self.api.SendInput.assert_not_called()
                self.stop(t)

    def test_confirmed_unknown_range_table_never_retries_partial_ctrl_v(self):
        self.host.return_value = "feishu.exe"
        self.range_count = 0
        self.api.SendInput.return_value = 2
        t = self.capture()
        self.assertTrue(t.selection_unknown)
        self.assertFalse(t.insert(_TSV, html=_HTML))
        self.assertTrue(t.clipboard_written)
        self.assertFalse(t.paste_sent)
        self.assertFalse(t.insert(_TSV, html=_HTML))
        self.assertEqual(self.api.SendInput.call_count, 2)
        self.assertEqual([(k.key.vk, k.key.flags) for k in self.api.SendInput.call_args.args[1]],
                         [(86, 2), (17, 2)])  # 仅释放 V 和 Ctrl。
        self.assertFalse(self.reads)

    def test_table_rechecks_target_and_clipboard_before_writing_and_before_sending(self):
        for method, change in (("OpenClipboard", "focus"), ("OpenClipboard", "sequence"),
                               ("CloseClipboard", "focus"), ("CloseClipboard", "selection"),
                               ("GetClipboardOwner", "sequence")):
            with self.subTest(method=method, change=change):
                self.span = (9, 9)
                self.current.return_value = self.focus
                self.api.reset_mock()
                self.kernel.reset_mock()
                self.buffers.clear()
                t = self.capture()

                def changed(*_):
                    if change == "focus":
                        self.current.return_value = replace(self.focus, control=89)
                    elif change == "selection":
                        self.span = (9, 11)
                    else:
                        self.sequence += 1
                    return self.owner if method == "GetClipboardOwner" else True

                with patch.object(self.api, method, side_effect=changed):
                    self.assertFalse(t.insert(_TSV, html=_HTML))
                written = method != "OpenClipboard"
                self.assertEqual(t.clipboard_written, written)
                self.assertFalse(t.paste_sent)
                self.assertEqual(self.api.EmptyClipboard.call_count, int(written))
                self.assertEqual(self.api.SetClipboardData.call_count, 2 if written else 0)
                self.assertEqual(self.kernel.GlobalFree.call_args_list, [] if written else [call(502), call(503)])
                self.api.SendInput.assert_not_called()
                self.stop(t)

    def test_empty_range_without_extension_never_reads_selected_text(self):
        self.element = "doc"
        self.span = (9, 9)
        t = self.capture()
        self.assertTrue(t.verified)
        self.assertFalse(t.selection_unknown)
        self.assertEqual(t.selected, "")
        for event in (0x800B, 0x8014):
            t._callback(None, event, self.focus.control, -8, 0, 0, 0)
        self.assertTrue(t.insert("新建内容"))
        self.assertFalse(self.reads)

    def test_missing_range_allows_only_confirmed_creation_without_reading_text(self):
        for host in ("chrome.exe", "feishu.exe"):
            for condition in (dict(range_count=0), dict(missing={"edit", "doc"})):
                with self.subTest(host=host, condition=condition), patch.dict(self.__dict__, condition):
                    self.api.reset_mock()
                    self.host.return_value = host
                    t = self.capture()
                    self.assertTrue(t.verified, t.reason)
                    self.assertTrue(t.selection_unknown)
                    self.assertEqual(t.selected, "")
                    t._callback(None, 3, self.focus.window, 0, 0, 0, 0)
                    t._callback(None, 0x8005, self.focus.control, -4, 0, 0, 0)
                    for event in (0x800B, 0x8014):
                        t._callback(None, event, self.focus.control, -8, 0, 0, 0)
                    self.api.OpenClipboard.assert_not_called()
                    self.api.SendInput.assert_not_called()
                    self.assertTrue(t.insert("创作预览已确认"))
                    self.assertFalse(t.insert("重复"))
                    self.api.SendInput.assert_called_once()
                    self.stop(t)
        self.assertFalse(self.reads)

    def test_missing_range_cannot_authorize_a_late_selection_or_changed_target(self):
        self.missing = {"edit", "doc"}
        for name, value in (("missing", set()), ("readonly", True), ("password", True),
                            ("classes", "comment"), ("element", "other"), ("url", self.url + "b"),
                            ("sequence", self.sequence + 1)):
            with self.subTest(name=name):
                t = self.capture()
                self.assertTrue(t.verified, t.reason)
                with patch.object(self, name, value):
                    self.assertFalse(t.insert("拒绝"))
                self.stop(t)
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_desktop_no_uia_never_allows_creation(self):
        self.host.return_value = "feishu.exe"
        self.launch.side_effect = OSError
        t = self.capture()
        self.assertFalse(t.verified)
        self.assertFalse(t.insert("拒绝"))
        self.assertEqual(self.launch.call_count, 2)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_desktop_cannot_adopt_an_editor_that_appears_after_recording(self):
        self.host.return_value = "feishu.exe"
        with patch.object(win, "_focused_editor", return_value=None):
            target = self.capture()
        self.assertFalse(target.verified)
        self.assertFalse(target.insert(_TSV, html=_HTML))
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_desktop_unknown_range_always_checks_editor_and_document_identity(self):
        self.host.return_value = "feishu.exe"
        self.missing = {"edit", "doc"}
        for name, value in (("element_pid", 89), ("document_pid", 89), ("offscreen", True),
                            ("focused", False), ("readonly", True), ("password", True)):
            with self.subTest(name=name), patch.object(self, name, value):
                self.launch.side_effect = [OSError, "uia"]
                t = self.capture()
                self.assertFalse(t.verified)
                self.assertEqual(t.selected, "")
                self.assertFalse(t.insert("拒绝"))
                self.stop(t)
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_desktop_unavailable_address_never_authorizes_read_or_replacement(self):
        self.host.return_value = "feishu.exe"
        self.url = ""
        for count in (1, 2, 0):
            with self.subTest(count=count):
                self.api.reset_mock()
                self.range_count = count
                t = self.capture()
                self.assertEqual(t.selected, "")
                self.assertEqual(t.verified, count == 0)
                self.assertEqual(t.insert("确认创作"), count == 0)
                self.assertEqual(self.api.SendInput.call_count, int(count == 0))
                self.stop(t)
        self.assertFalse(self.reads)

    def test_known_selection_cannot_downgrade_to_unverified_insertion(self):
        self.host.return_value = "feishu.exe"
        for name, value in (("missing", {"edit", "doc"}), ("range_count", 0),
                            ("url", ""), ("element", "another"), ("readonly", True)):
            with self.subTest(name=name):
                t = self.capture()
                self.assertEqual(t.selected, self.text)
                with patch.object(self, name, value):
                    self.assertFalse(t.insert("不允许替换"))
                self.assertEqual(t.selected, self.text)
                self.assertFalse(t.selection_unknown)
                self.stop(t)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_unknown_range_never_ignores_selection_change_or_late_selection_after_copy(self):
        self.missing = {"edit", "doc"}
        t = self.capture()
        t._callback(None, 0x8014, self.focus.control, -4, 0, 0, 0)
        self.assertFalse(t.insert("拒绝选区变化"))
        self.api.OpenClipboard.assert_not_called()
        self.stop(t)

        def reveal_range(fmt, handle):
            self.missing.clear()
            return self.copy(fmt, handle)

        self.api.SetClipboardData.side_effect = reveal_range
        t = self.capture()
        self.assertFalse(t.insert("确认前出现新选区"))
        self.assertTrue(t.clipboard_written)
        self.assertFalse(t.paste_sent)
        self.assertFalse(t.insert("重复"))
        self.assertFalse(self.reads)
        self.api.SendInput.assert_not_called()

    def test_caret_blink_during_insert_does_not_block_second_check(self):
        self.missing = {"edit", "doc"}
        t = self.capture()

        def blink(*_):
            if t.clipboard_written:
                for event in (0x800B, 0x8014):
                    t._callback(None, event, self.focus.control, -8, 0, 0, 0)

        self.api.PeekMessageW.side_effect = blink
        self.assertTrue(t.insert("已确认插入"), t.reason)
        self.api.SendInput.assert_called_once()

    def test_fallback_only_to_document_selection_inside_focused_editor(self):
        self.missing = {"edit"}
        self.host.return_value = "feishu.exe"
        t = self.capture()
        self.assertTrue(t.verified)
        self.assertEqual(t.selected, self.text)
        self.stop(t)
        self.reads.clear()
        self.enclosing = "other"
        self.assertFalse(self.capture().verified)
        self.assertFalse(self.reads)

    def test_unsupported_and_multiple_selections_never_read_or_paste(self):
        for condition in (dict(password=True), dict(classes="chat-input"), dict(classes="search"),
                          dict(url="https://unrelated.example/docx/abc"), dict(url=""),
                          dict(range_count=2)):
            with self.subTest(condition=condition):
                with patch.dict(self.__dict__, condition):
                    t = self.capture()
                    self.assertFalse(t.verified)
                    self.assertEqual(t.selected, "")
                    self.assertFalse(t.insert("禁止覆盖"))
                    self.stop(t)
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_no_other_application_or_native_edit(self):
        for name in ("sample.exe", "notepad.exe", "windowsterminal.exe", "feishu.exe"):
            self.host.return_value = name
            self.current.return_value = replace(self.focus, kind="edit")
            t = self.capture()
            self.assertFalse(t.verified)
            self.assertEqual(t.selected, "")
            self.assertFalse(t.insert("不写入其他应用"))
        self.launch.assert_not_called()
        self.assertFalse(self.reads)
        self.api.OpenClipboard.assert_not_called()

    def test_oversize_or_unsafe_selection_is_not_truncated(self):
        for text in ("😀" * 501, "x" * 1001, "段落\ufffc图", "开头\0结尾", " "):
            self.text = text
            t = self.capture()
            self.assertFalse(t.verified)
            self.assertEqual(t.selected, "")
            self.assertFalse(t.insert("不允许覆盖"))
            self.stop(t)
        self.api.SendInput.assert_not_called()

    def test_readonly_can_preview_but_cannot_replace(self):
        self.readonly = True
        t = self.capture()
        self.assertFalse(t.verified)
        self.assertEqual(t.selected, self.text)
        self.assertFalse(t.insert("禁止写入"))
        self.api.SendInput.assert_not_called()

    def test_changed_text_endpoints_url_or_clipboard_rejected(self):
        for name, value in (("text", "同长新文"), ("url", self.url + "b"), ("span", (3, 8)),
                            ("span", (4, 8)), ("span", (5, 5)), ("sequence", self.sequence + 1)):
            with self.subTest(name=name):
                t = self.capture()
                self.assertTrue(t.verified)
                old = self.text
                with patch.object(self, name, value):
                    self.assertFalse(t.insert("不应替换"))
                self.assertEqual(t.selected, old)
                self.stop(t)
        self.api.OpenClipboard.assert_not_called()
        self.api.SendInput.assert_not_called()

    def test_focus_or_range_move_invalidates_even_when_returned(self):
        for event, obj in ((3, 0), (0x8005, -4), (0x8014, -4), (0x800B, -8)):
            t = self.capture()
            hwnd = 999 if event in (3, 0x8005) else self.focus.control
            t._callback(None, event, hwnd, obj, 0, 0, 0)
            t.poll()
            self.assertFalse(t.verified)
            self.assertEqual(t.selected, self.text)
            self.assertFalse(t.insert("切走后不写入"))
            self.stop(t)
        self.api.OpenClipboard.assert_not_called()

    def test_changed_selection_after_copy_never_sends_keys(self):
        def copy_then_move(fmt, handle):
            self.span = (7, 11)
            return self.copy(fmt, handle)

        self.api.SetClipboardData.side_effect = copy_then_move
        t = self.capture()
        self.assertFalse(t.insert("不发送"))
        self.assertTrue(t.clipboard_written)
        self.assertFalse(t.paste_sent)
        self.api.SendInput.assert_not_called()

    def test_unresolved_probe_or_cancellation_cannot_authorize_late_read(self):
        pending, release = threading.Event(), threading.Event()

        def pause(*args):
            pending.set()
            release.wait(2)
            return "uia"

        self.launch.side_effect = pause
        t = self.capture(wait=False)
        try:
            self.assertTrue(pending.wait(1))
            self.assertFalse(t.verified)
            self.assertFalse(t.insert("未就绪"))
        finally:
            release.set()
            self.stop(t)
        self.assertFalse(self.reads)
        self.assertFalse(t.verified)
        self.api.SendInput.assert_not_called()
