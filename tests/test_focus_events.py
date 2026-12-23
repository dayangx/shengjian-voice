"""Real WinEvent callbacks, scoped to two hidden windows owned by this test.

No foreground change, actual user input, clipboard access or outside editor.
"""
import ctypes as c
import os
import sys
import time
import unittest
from unittest.mock import Mock, patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")

from voice_input import win_target as win
from voice_input.assist_target import AssistTarget


class WindowFocusEvents(unittest.TestCase):
    def setUp(self):
        api = win._u
        win._bind(api, "CreateWindowExW", win.P, win.D, win.w.LPCWSTR, win.w.LPCWSTR,
                  win.D, win.I, win.I, win.I, win.I, win.P, win.P, win.P, win.P)
        win._bind(api, "DestroyWindow", win.I, win.P)
        win._bind(api, "NotifyWinEvent", None, win.D, win.P, win.w.LONG, win.w.LONG)
        self.windows = []
        for _ in range(2):
            h = api.CreateWindowExW(0, "Static", "", 0x80000000, 0, 0, 20, 20,
                                    None, None, None, None)
            self.assertTrue(h)
            self.addCleanup(api.DestroyWindow, h)
            self.windows.append(h)
        h = self.windows[0]
        thread = api.GetWindowThreadProcessId(h, None)
        focus = win._Focus(h, h, os.getpid(), thread, "canvas", None)
        hook = api.SetWinEventHook
        self.enterContext(patch.object(api, "SetWinEventHook",
            lambda lo, hi, dll, cb, pid, tid, flags: hook(
                lo, hi, dll, cb, focus.pid, focus.thread, flags)))
        self.enterContext(patch.object(win, "_focus", return_value=focus))
        self.enterContext(patch.object(win, "_document_host", return_value="desktop"))
        self.enterContext(patch.object(api, "GetClipboardSequenceNumber", return_value=1))
        self.enterContext(patch.object(win, "_keys_up", return_value=True))
        self.enterContext(patch.object(api, "OpenClipboard", return_value=False))
        self.enterContext(patch.object(api, "SendInput", return_value=0))

    def run_sequence(self, cls, switch):
        received = []

        class Monitored(cls):
            def _watch_document(self, host):
                return Mock(ready=True, failed=False, has_identity=True, selected="", reason="")

            def _on_event(self, hook, event, hwnd, obj, child, thread, when):
                if event == 0x8005:
                    received.append(hwnd)
                super()._on_event(hook, event, hwnd, obj, child, thread, when)

        target = Monitored(self.windows[0])
        self.addCleanup(target.close)
        target._paste = Mock(return_value=True)
        self.assertTrue(target.auto_allowed)
        order = [self.windows[int(switch)], self.windows[0]]
        for h in order:
            win._u.NotifyWinEvent(0x8005, h, -4, 0)
        deadline = time.monotonic() + .5
        msg = win.w.MSG()
        while len(received) < 2 and time.monotonic() < deadline:
            while win._u.PeekMessageW(c.byref(msg), None, 0, 0, 1):
                win._u.TranslateMessage(c.byref(msg))
                win._u.DispatchMessageW(c.byref(msg))
            time.sleep(.002)
        self.assertEqual(received, order)
        self.assertEqual(target.insert("单次写入"), not switch)
        self.assertFalse(target.insert("重复写入"))
        self.assertEqual(target._paste.call_count, 0 if switch else 1)
        target.close()

    def test_identical_focus_notifications(self):
        for cls in (win.CaptureTarget, AssistTarget):
            with self.subTest(target=cls.__name__):
                self.run_sequence(cls, False)

    def test_switch_and_return_before_the_next_poll(self):
        for cls in (win.CaptureTarget, AssistTarget):
            with self.subTest(target=cls.__name__):
                self.run_sequence(cls, True)
