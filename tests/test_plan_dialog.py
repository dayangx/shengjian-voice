"""Offline Qt state transitions only. No browser, account, microphone or network."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")

from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication, QPushButton

from voice_input.plan_dialog import PlanDialog
from voice_input.widgets import STYLE, Window


class PlanDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise unittest.SkipTest("Requires an isolated offscreen Qt process")
        for name in ("msyh.ttc", "msyhbd.ttc"):
            font = Path(os.environ["WINDIR"]) / "Fonts" / name
            if font.exists():
                QFontDatabase.addApplicationFont(str(font))
        cls.app.setStyle("Fusion")
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.browser = self.enterContext(patch("voice_input.plan_dialog.QDesktopServices.openUrl"))
        self.window = Window()
        self.addCleanup(self.window.deleteLater)
        self.dialog = d = PlanDialog(self.window)
        self.addCleanup(d.hide)
        self.events = []
        d.connect_requested.connect(lambda: self.events.append("connect"))
        d.cancel_requested.connect(lambda: self.events.append("cancel"))
        d.retry_requested.connect(lambda: self.events.append("retry"))
        d.disconnect_requested.connect(lambda: self.events.append("disconnect"))
        d.preferences_changed.connect(lambda *prefs: self.events.append(prefs))
        d.show()
        self.app.processEvents()

    def render(self, **changes):
        data = dict(email="demo@example.com", enabled=True, models=[("one", "A"), ("two", "B")],
                    model="one", dictation=True, assist=True, busy=False, message="")
        self.dialog.render(**(data | changes))
        self.app.processEvents()

    def test_only_explicit_sign_in_requests_a_connection(self):
        d = self.dialog
        self.assertIn("ChatGPT", self.window.plan_btn.text())
        self.assertIn("v0.7.0", self.window.windowTitle())
        self.assertFalse(d.isModal())
        self.assertEqual(d.connect_btn.text(), "Continue with ChatGPT")
        self.assertFalse(d.connect_btn.icon().isNull())
        self.assertFalse(d.connect_btn.autoDefault())
        self.assertTrue(d.dictation.isChecked() and d.assist.isChecked())
        self.assertFalse(d.dictation.isEnabled() or d.assist.isEnabled())
        self.assertFalse(d.model.isEnabled())
        self.assertFalse(d.disconnect_btn.isVisible())
        self.assertEqual(self.events, [])
        d.connect_btn.click()
        self.assertEqual(self.events, ["connect"])
        self.browser.assert_not_called()

    def test_signed_in_without_authorization_never_enables_text_sharing(self):
        d = self.dialog
        self.render(enabled=False, email="<b>user</b>", message="<i>请重新授权</i>")
        self.assertEqual(d.account.textFormat(), Qt.PlainText)
        self.assertEqual(d.account.text(), "<b>user</b>")
        self.assertEqual(d.message.textFormat(), Qt.PlainText)
        self.assertEqual(d.message.text(), "<i>请重新授权</i>")
        self.assertTrue(d.connect_btn.isVisible())
        self.assertFalse(d.model.isEnabled())
        d.dictation.click()
        d.assist.click()
        d.disconnect_btn.click()
        self.assertEqual(self.events, ["disconnect"])
        self.render(email="", enabled=False)
        self.assertEqual(d.account.text(), "")
        self.assertEqual(d.model.count(), 0)

    def test_cancel_and_busy_close_each_cancel_once(self):
        d = self.dialog
        for method in (d.cancel_btn.click, d.close, d.reject):
            with self.subTest(method=method):
                d.show()
                self.render(email="", enabled=False, busy=True)
                self.assertTrue(d.cancel_btn.isVisible())
                self.assertFalse(d.connect_btn.isVisible())
                d.connect_btn.click()
                d.disconnect_btn.click()
                method()
                d.close()
                self.assertEqual(self.events, ["cancel"])
                self.events.clear()
        self.render()
        d.show()
        d.close()
        self.assertEqual(self.events, [])

    def test_render_is_silent_and_only_user_changes_emit_preferences(self):
        d = self.dialog
        self.render()
        self.render(model="two", assist=False)
        self.assertEqual(self.events, [])
        self.assertFalse(d.connect_btn.isVisible())
        self.assertEqual(d.model.currentText(), "B")
        d.dictation.click()
        d.assist.click()
        d.model.setCurrentIndex(0)
        self.assertEqual(self.events, [(False, False, "two"), (False, True, "two"),
                                       (False, True, "one")])
        self.render(dictation=False, assist=False)
        self.assertIn("仅本机", d.state.text())
        self.assertTrue(d.disconnect_btn.isVisible())
        self.assertTrue(d.dictation.isEnabled() and d.assist.isEnabled())

    def test_empty_models_and_limit_retry_do_not_start_sign_in(self):
        d = self.dialog
        self.render(models=[], model="saved")
        self.assertFalse(d.model.isEnabled())
        d.assist.click()
        d.retry_btn.click()
        self.assertEqual(self.events, [(True, False, ""), "retry"])
        self.render(limited=True)
        self.assertIn("上限", d.state.text())
        self.assertIn("恢复", d.retry_btn.text())
        self.browser.assert_not_called()
        d.usage_btn.click()
        self.assertEqual(self.browser.call_args.args[0].toString(), "https://chatgpt.com/settings/usage")
        d.retry_btn.click()
        self.assertEqual(self.events[-1], "retry")

    def test_refresh_is_cancellable_and_busy_preferences_are_locked(self):
        d = self.dialog
        self.render(busy=True)
        d.connect_btn.click()
        d.disconnect_btn.click()
        d.retry_btn.click()
        d.dictation.click()
        d.assist.click()
        self.assertFalse(d.model.isEnabled())
        self.assertEqual(self.events, [])
        d.cancel_btn.click()
        self.assertEqual(self.events, ["cancel"])
        self.render()
        d.disconnect_btn.click()
        self.assertEqual(self.events, ["cancel", "disconnect"])

    def test_usage_url_is_available_when_browser_cannot_start(self):
        self.browser.return_value = False
        self.dialog.usage_btn.click()
        self.assertTrue(self.dialog.message.isVisible())
        self.assertIn("https://chatgpt.com/settings/usage", self.dialog.message.text())

    def test_sign_in_and_cancel_stay_visible_as_content_scrolls(self):
        d = self.dialog
        d.resize(300, 260)
        for busy in (False, True):
            self.render(email="", enabled=False, busy=busy)
            action = d.cancel_btn if busy else d.connect_btn
            self.assertTrue(action.isVisible())
            self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
            bar = d.scroll.verticalScrollBar()
            self.assertEqual(bar.value(), 0)
            self.assertGreater(bar.maximum(), 0)
            before = action.mapTo(d, action.rect().bottomRight())
            self.assertTrue(d.rect().contains(before))
            bar.setValue(bar.maximum())
            self.assertEqual(action.mapTo(d, action.rect().bottomRight()), before)

    def test_buttons_are_reachable_without_horizontal_scroll_on_small_screens(self):
        d = self.dialog
        for width in (380, 320, 300):
            with self.subTest(width=width):
                d.resize(width, 310)
                self.render(email="a" * 70 + "@example.com", message="请检查账号设置。" * 6,
                            models=[("one", "Very long model name " * 6)], limited=True)
                self.app.processEvents()
                self.assertTrue(d.account.text().endswith("@example.com"))
                self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
                self.assertGreater(d.scroll.verticalScrollBar().maximum(), 0)
                for btn in d.findChildren(QPushButton):
                    if btn.isVisible():
                        if d.scroll.isAncestorOf(btn):
                            d.scroll.ensureWidgetVisible(btn, 0, 2)
                        self.assertGreaterEqual(btn.width(), btn.minimumSizeHint().width())
                        self.assertTrue(d.rect().contains(btn.mapTo(d, btn.rect().bottomRight())))
