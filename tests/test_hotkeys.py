"""合成键盘事件。替换全部 user32 调用，不注册钩子、不读取或注入桌面输入。"""
import ctypes as ct
import sys
import threading
import unittest
from unittest.mock import Mock, call, patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows 专用")

from PySide6.QtCore import QCoreApplication
from voice_input import hotkeys as h


class HotkeyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def setUp(self):
        self.api = self.enterContext(patch.object(h, "user"))
        self.api.SetWindowsHookExW.return_value = 81
        self.api.CallNextHookEx.return_value = 0
        self.api.GetAsyncKeyState.return_value = 0
        self.api.SendInput.return_value = 3
        self.toggle, self.insert, self.cancel = Mock(), Mock(), Mock()
        self.keys = h.Hotkeys(self.app, self.toggle, self.insert, self.cancel)
        self.addCleanup(self.keys.close)
        self.callback = self.api.SetWindowsHookExW.call_args.args[1]

    def key(self, message, vk=h.VK_RMENU, flags=0):
        event = h._KeyEvent(vk, 0, flags)
        return self.callback(0, message, ct.addressof(event))

    def tap(self):
        self.key(h.WM_SYSKEYDOWN)
        return self.key(h.WM_SYSKEYUP)

    def hotkey(self, ident, key="", modifiers=0):
        msg = h.w.MSG(message=h.WM_HOTKEY, wParam=ident,
                      lParam=(h.ASSIST_KEYS.get(key, 0) << 16) | modifiers)
        return self.keys.nativeEventFilter(b"windows_dispatcher_MSG", ct.addressof(msg))

    def test_right_alt_once_per_release_no_repeat_or_orphan_up(self):
        self.assertEqual((self.keys.record_key, self.keys.insert_key), ("右 Alt", ""))
        self.key(h.WM_SYSKEYUP)
        for _ in range(5):
            self.assertEqual(self.key(h.WM_SYSKEYDOWN), 0)
        self.app.processEvents()
        self.toggle.assert_not_called()
        self.assertEqual(self.key(h.WM_SYSKEYUP), 1)
        self.key(h.WM_SYSKEYUP)
        self.toggle.assert_not_called()
        self.app.processEvents()
        self.toggle.assert_called_once_with()
        self.tap()
        self.app.processEvents()
        self.assertEqual(self.toggle.call_count, 2)
        self.insert.assert_not_called()
        self.api.RegisterHotKey.assert_not_called()

    def test_dispatch_on_qt_thread_even_from_background_callback(self):
        seen = []
        self.toggle.side_effect = lambda: seen.append(threading.get_ident())
        thread = threading.Thread(target=self.tap)
        thread.start()
        thread.join()
        self.assertEqual(seen, [])
        self.app.processEvents()
        self.assertEqual(seen, [threading.get_ident()])

    def test_left_alt_injected_keys_and_unhandled_messages_pass_through(self):
        for vk, flags in ((0xA4, 0), (h.VK_MENU, 0), (h.VK_RMENU, h.LLKHF_INJECTED)):
            self.assertEqual(self.key(h.WM_KEYDOWN, vk, flags), 0)
            self.assertEqual(self.key(h.WM_KEYUP, vk, flags), 0)
        self.assertEqual(self.callback(-1, h.WM_KEYDOWN, 0), 0)
        self.app.processEvents()
        self.toggle.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.api.GetAsyncKeyState.assert_not_called()

    def test_alt_tab_and_chords_cannot_rearm_on_repeat(self):
        for vk in (9, 0xA4, 0x11, 0x10, 0x5B, 32, ord("J"), ord("A")):
            with self.subTest(vk=vk):
                self.assertEqual(self.key(h.WM_SYSKEYDOWN), 0)
                self.assertEqual(self.key(h.WM_SYSKEYDOWN, vk), 0)
                self.assertEqual(self.key(h.WM_SYSKEYUP, vk), 0)
                self.assertEqual(self.key(h.WM_SYSKEYDOWN), 0)
                self.assertEqual(self.key(h.WM_SYSKEYUP), 0)
        self.app.processEvents()
        self.api.SendInput.assert_not_called()
        self.toggle.assert_not_called()
        self.tap()
        self.app.processEvents()
        self.toggle.assert_called_once_with()

    def test_altgr_ctrl_and_other_preheld_keys_pass_through(self):
        for vk in (0xA2, 0x11, 0xA4, 0x10, 0x5C, ord("F"), h.VK_RMENU):
            with self.subTest(vk=vk):
                self.api.GetAsyncKeyState.side_effect = lambda key: -32768 if key == vk else 0
                self.assertEqual(self.tap(), 0)
        self.app.processEvents()
        self.api.SendInput.assert_not_called()
        self.toggle.assert_not_called()

    def test_altgr_pair_precedes_async_ctrl_state(self):
        for flags in (0, h.LLKHF_INJECTED):
            self.key(h.WM_KEYDOWN, 0xA2, flags)
            self.key(h.WM_KEYDOWN)
            self.assertEqual(self.key(h.WM_KEYUP), 0)
            self.key(h.WM_KEYUP, 0xA2, flags)
        self.app.processEvents()
        self.toggle.assert_not_called()
        self.api.SendInput.assert_not_called()
        self.tap()
        self.app.processEvents()
        self.toggle.assert_called_once_with()

    def test_menu_mask_includes_extended_alt_release_and_ignores_its_echo(self):
        self.assertEqual(self.tap(), 1)
        count, events, size = self.api.SendInput.call_args.args
        self.assertEqual((count, size), (3, 40 if ct.sizeof(ct.c_void_p) == 8 else 28))
        self.assertEqual([(e.kind, e.key.vk, e.key.flags) for e in events],
                         [(1, 0xE8, 0), (1, 0xE8, 2), (1, h.VK_RMENU, 3)])
        self.assertEqual(self.key(h.WM_SYSKEYUP, h.VK_RMENU, h.LLKHF_INJECTED), 0)
        self.app.processEvents()
        self.toggle.assert_called_once_with()

    def test_failed_or_partial_mask_never_swallows_physical_release(self):
        for count in (0, 1, 2):
            with self.subTest(count=count):
                self.api.SendInput.return_value = count
                self.assertEqual(self.tap(), 0)
        self.app.processEvents()
        self.assertEqual(self.toggle.call_count, 3)

    def test_only_esc_registered_and_only_during_cancellable_work(self):
        self.assertFalse(self.hotkey(h.CANCEL)[0])
        self.assertTrue(self.keys.set_cancel(True))
        self.assertTrue(self.keys.set_cancel(True))
        self.api.RegisterHotKey.assert_called_once_with(None, h.CANCEL, h.MOD_NOREPEAT, 27)
        for old in (0x6B11, 0x6B12):
            self.assertFalse(self.hotkey(old)[0])
        self.assertTrue(self.hotkey(h.CANCEL)[0])
        self.app.processEvents()
        self.cancel.assert_called_once_with()
        self.toggle.assert_not_called()
        self.insert.assert_not_called()
        self.assertFalse(self.keys.set_cancel(False))
        self.assertFalse(self.hotkey(h.CANCEL)[0])
        self.api.UnregisterHotKey.assert_called_once_with(None, h.CANCEL)

    def test_collaboration_is_explicit_configurable_and_never_an_insert_key(self):
        assist = Mock()
        self.assertTrue(self.keys.set_assist("F8", assist))
        self.api.RegisterHotKey.assert_called_once_with(None, h.ASSIST, h.MOD_NOREPEAT, 0x77)
        msg = h.w.MSG(message=h.WM_HOTKEY, wParam=h.ASSIST, lParam=0x77 << 16)
        send = lambda: self.keys.nativeEventFilter(b"windows_dispatcher_MSG", ct.addressof(msg))
        self.assertTrue(send()[0])
        self.app.processEvents()
        assist.assert_called_once()
        self.assertTrue(self.keys.set_assist("F9", assist))
        send()  # stale F8
        self.app.processEvents()
        assist.assert_called_once()
        self.assertTrue(self.keys.set_assist("", None))
        self.assertFalse(send()[0])
        self.api.RegisterHotKey.return_value = 0
        self.assertFalse(self.keys.set_assist("F8", assist))
        self.assertFalse(self.keys.assist_key)
        self.insert.assert_not_called()
        self.toggle.assert_not_called()

    def test_esc_marked_immediately_and_not_forwarded_to_next_recording(self):
        self.keys.set_cancel(True)
        self.assertTrue(self.hotkey(h.CANCEL)[0])
        self.assertTrue(self.keys.cancel_pending)
        self.keys.set_cancel(False)
        self.keys.set_cancel(True)
        self.assertFalse(self.keys.cancel_pending)
        self.app.processEvents()
        self.cancel.assert_not_called()
        self.hotkey(h.CANCEL)
        self.hotkey(h.CANCEL)
        self.app.processEvents()
        self.cancel.assert_called_once_with()

    def test_polish_and_assist_dispatch_independently_and_once_per_queued_tap(self):
        polish, assist = Mock(), Mock()
        self.assertTrue(self.keys.set_assist("F8", assist))
        self.assertTrue(self.keys.set_polish("F7", polish))
        self.assertEqual(self.api.RegisterHotKey.call_args_list, [
            call(None, h.ASSIST, h.MOD_NOREPEAT, 0x77),
            call(None, h.POLISH, h.MOD_NOREPEAT, 0x76),
        ])
        self.hotkey(h.ASSIST, "F7")
        self.hotkey(h.POLISH, "F8")
        self.hotkey(h.POLISH, "F7", modifiers=2)
        self.app.processEvents()
        polish.assert_not_called()
        assist.assert_not_called()
        for _ in range(2):
            self.assertTrue(self.hotkey(h.POLISH, "F7")[0])
        polish.assert_not_called()
        self.app.processEvents()
        polish.assert_called_once_with()
        assist.assert_not_called()
        self.hotkey(h.POLISH, "F7")
        self.hotkey(h.ASSIST, "F8")
        self.app.processEvents()
        self.assertEqual(polish.call_count, 2)
        assist.assert_called_once_with()
        self.toggle.assert_not_called()
        self.insert.assert_not_called()

    def test_key_collision_preserves_both_and_os_conflict_affects_only_changed_key(self):
        polish, assist = Mock(), Mock()
        self.assertTrue(self.keys.set_polish("F7", polish))
        self.assertTrue(self.keys.set_assist("F8", assist))
        self.assertFalse(self.keys.set_polish("F8", polish))
        self.assertFalse(self.keys.set_assist("F7", assist))
        self.assertFalse(self.keys.set_polish("Esc", polish))
        self.assertEqual((self.keys.polish_key, self.keys.assist_key), ("F7", "F8"))
        self.api.UnregisterHotKey.assert_not_called()
        self.assertEqual(self.api.RegisterHotKey.call_count, 2)
        self.api.RegisterHotKey.return_value = 0
        self.assertFalse(self.keys.set_polish("F10", polish))
        self.assertEqual((self.keys.polish_key, self.keys.assist_key), ("", "F8"))
        self.api.UnregisterHotKey.assert_called_once_with(None, h.POLISH)
        self.assertFalse(self.hotkey(h.POLISH, "F7")[0])
        self.hotkey(h.ASSIST, "F8")
        self.app.processEvents()
        assist.assert_called_once_with()
        polish.assert_not_called()

    def test_polish_rebind_ignores_old_queue_even_if_callback_is_unchanged(self):
        polish = Mock()
        self.keys.set_polish("F7", polish)
        self.hotkey(h.POLISH, "F7")
        self.assertTrue(self.keys.set_polish("F9", polish))
        self.hotkey(h.POLISH, "F7")
        self.app.processEvents()
        polish.assert_not_called()
        self.hotkey(h.POLISH, "F9")
        self.app.processEvents()
        polish.assert_called_once_with()
        self.hotkey(h.POLISH, "F9")
        self.assertTrue(self.keys.set_polish("", None))
        self.app.processEvents()
        polish.assert_called_once_with()
        self.assertFalse(self.hotkey(h.POLISH, "F9")[0])
        self.tap()
        self.app.processEvents()
        self.toggle.assert_called_once_with()

    def test_esc_supersedes_pending_function_key_and_close_releases_all_bindings(self):
        polish, assist = Mock(), Mock()
        self.keys.set_polish("F10", polish)
        self.keys.set_assist("F8", assist)
        self.keys.set_cancel(True)
        self.hotkey(h.POLISH, "F10")
        self.hotkey(h.CANCEL)
        self.hotkey(h.ASSIST, "F8")
        self.app.processEvents()
        self.cancel.assert_called_once_with()
        polish.assert_not_called()
        assist.assert_not_called()
        self.hotkey(h.POLISH, "F10")
        self.hotkey(h.ASSIST, "F8")
        self.keys.close()
        self.keys.close()
        self.app.processEvents()
        polish.assert_not_called()
        assist.assert_not_called()
        self.assertCountEqual(self.api.UnregisterHotKey.call_args_list, [
            call(None, h.POLISH), call(None, h.ASSIST), call(None, h.CANCEL)
        ])
        self.assertFalse(self.keys.set_polish("F7", polish))
        self.assertEqual((self.keys.polish_key, self.keys.assist_key), ("", ""))

    def test_pressed_checks_modifiers_without_the_retired_insert_key(self):
        self.api.GetAsyncKeyState.side_effect = lambda key: -32768 if key == ord("J") else 0
        self.assertFalse(self.keys.pressed())
        self.api.GetAsyncKeyState.side_effect = lambda key: -32768 if key == h.VK_MENU else 0
        self.assertTrue(self.keys.pressed())

    def test_closed_disarms_queued_work_and_releases_hook_once(self):
        self.keys.set_cancel(True)
        self.tap()
        self.hotkey(h.CANCEL)
        self.keys.close()
        self.keys.close()
        self.app.processEvents()
        self.toggle.assert_not_called()
        self.cancel.assert_not_called()
        self.api.UnhookWindowsHookEx.assert_called_once_with(81)
        self.api.UnregisterHotKey.assert_called_once_with(None, h.CANCEL)

    def test_unavailable_hook_or_esc_has_no_alternate_binding(self):
        self.keys.close()
        self.api.SetWindowsHookExW.return_value = None
        self.api.RegisterHotKey.return_value = 0
        keys = h.Hotkeys(self.app, self.toggle, self.insert, self.cancel)
        self.addCleanup(keys.close)
        self.assertEqual(keys.record_key, "")
        self.assertFalse(keys.set_cancel(True))
        self.api.RegisterHotKey.assert_called_once_with(None, h.CANCEL, h.MOD_NOREPEAT, 27)
