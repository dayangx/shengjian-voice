"""Isolated Qt previews. No real input, clipboard, microphone or foreground app."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QAbstractItemView, QApplication, QPushButton

from voice_input import assist_preview
from voice_input.widgets import STYLE, Window


class AssistPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, QT_QPA_PLATFORM="offscreen"):
            cls.app = QApplication.instance() or QApplication([])
        if cls.app.platformName() != "offscreen":
            raise unittest.SkipTest("This test requires an isolated offscreen Qt process")
        for name in ("msyh.ttc", "msyhbd.ttc"):
            font = Path(os.environ["WINDIR"]) / "Fonts" / name
            if font.exists():
                QFontDatabase.addApplicationFont(str(font))
        cls.app.setStyle("Fusion")
        cls.app.setStyleSheet(STYLE)

    def setUp(self):
        self.area = QRect(-1024, 16, 1024, 680)
        self.cursor = self.enterContext(patch.object(assist_preview, "QCursor"))
        self.cursor.pos.return_value = QPoint(-300, 100)
        self.enterContext(patch.object(QApplication, "screenAt", return_value=SimpleNamespace(
            availableGeometry=lambda: self.area)))
        self.p = p = assist_preview.AssistPreview()
        self.addCleanup(p.deleteLater)
        self.addCleanup(p.hide)
        self.events = []
        p.apply_requested.connect(lambda: self.events.append("apply"))
        p.dismiss_requested.connect(lambda: self.events.append("close"))
        p.copy_requested.connect(lambda: self.events.append("copy"))

    def test_activation_and_clicks_do_not_take_keyboard_focus(self):
        self.p.present("insert", "原始想法", "", "文案", False, True, "")
        self.app.processEvents()
        self.assertTrue(self.p.windowFlags() & Qt.WindowDoesNotAcceptFocus)
        self.assertTrue(self.p.testAttribute(Qt.WA_ShowWithoutActivating))
        self.assertTrue(all(item.focusPolicy() == Qt.NoFocus
                            for item in self.p.findChildren(QPushButton)))
        for view in (self.p.source_view, self.p.result_view):
            self.assertTrue(view.isReadOnly())
            self.assertEqual(view.focusPolicy(), Qt.NoFocus)
            self.assertFalse(view.acceptDrops())
        event = wintypes.MSG()
        event.message = 0x21
        self.assertEqual(self.p.nativeEvent(b"windows_generic_MSG", ctypes.addressof(event)), (True, 3))
        self.assertEqual(self.events, [])

    def test_preview_switches_source_and_applies_once_only(self):
        p = self.p
        p.present("replace", "压缩这段", "有好几件事情要做。", "有几件事要做。", False, True, "")
        self.assertEqual(p.source_view.toPlainText(), "有好几件事情要做。")
        p.spoken_btn.click()
        self.assertEqual(p.source_view.toPlainText(), "压缩这段")
        p.original_btn.click()
        self.assertEqual(p.source_view.toPlainText(), "有好几件事情要做。")
        self.assertEqual(p.result_view.toPlainText(), "有几件事要做。")
        self.assertEqual(self.events, [])
        p.apply_btn.click()
        p.apply_btn.click()
        self.assertEqual(self.events, ["apply"])
        p.hide()
        self.assertEqual(p.source_view.toPlainText(), "")
        self.assertEqual(p.result_view.toPlainText(), "")
        self.assertEqual((p._spoken, p._selected), ("", ""))

    def test_answer_and_invalid_selection_never_write(self):
        p = self.p
        for kind, selected, text in (("answer", "选区", "回答"), ("replace", "", "新文案"),
                                     ("insert", "已有选区", "文案"), ("insert", "", "  ")):
            with self.subTest(kind=kind):
                p.present(kind, "口述", selected, text, False, True, "")
                self.assertEqual(p.apply_btn.isVisible(), kind != "answer")
                self.assertFalse(p.apply_btn.isEnabled())
                p.apply_btn.click()
                self.assertEqual(self.events, [])
        p.present("answer", "为什么", "", "请查看规则。", False, False, "")
        p.copy_btn.click()
        p.dismiss_btn.click()
        self.assertEqual(self.events, ["copy", "close"])

    def test_markdown_remains_literal_and_focus_loss_degrades_to_copy(self):
        p = self.p
        text = "## 下一步\n- [ ] 保留 <b>字面文本</b> 和 **粗体符号**"
        p.present("insert", "清单", "", text, True, True, "")
        self.assertEqual(p.result_view.toPlainText(), text)
        self.assertTrue(p.apply_btn.isEnabled())
        p.block_apply("焦点已切换")
        self.assertIn("焦点已切换", p.status.text())
        self.assertFalse(p.apply_btn.isEnabled())
        p.apply_btn.click()
        p.copy_btn.click()
        self.assertEqual(self.events, ["copy"])
        p.present("insert", "新内容", "", "新的草稿", False, False, "未知位置")
        self.assertFalse(p.apply_btn.isEnabled())
        self.assertIn("未知位置", p.status.text())

    def test_long_content_scrolls_and_buttons_fit_small_screen(self):
        p = self.p
        original = "这是一个占据多行的选区。" * 80
        for width, height in ((960, 600), (700, 440), (380, 424)):
            with self.subTest(width=width):
                self.area = QRect(-width, -height, width, height)
                self.cursor.pos.return_value = QPoint(-width + 10, -60)
                p.present("replace", "改写要求", original, "## 文档\n" + "A" * 2000, True, False,
                          "无法确认原文档和选区")
                self.app.processEvents()
                self.assertTrue(self.area.contains(p.geometry()))
                self.assertGreater(p.x(), self.cursor.pos().x())
                self.assertFalse(p.grab().isNull())
                for view in (p.source_view, p.result_view):
                    scrollbar = view.verticalScrollBar()
                    self.assertGreater(scrollbar.maximum(), 0)
                    self.assertEqual(scrollbar.value(), 0)
                    scrollbar.setValue(scrollbar.maximum())
                    self.assertGreater(scrollbar.value(), 0)
                    self.assertFalse(view.horizontalScrollBar().isVisible())
                self.assertTrue(p.source_toggle.isHidden() and p.reselect_btn.isHidden())
                for btn in (p.copy_btn, p.apply_btn, p.dismiss_btn, p.spoken_btn, p.original_btn):
                    self.assertTrue(btn.isVisible())
                    self.assertGreaterEqual(btn.width(), btn.minimumSizeHint().width())
                    self.assertTrue(p.rect().contains(btn.mapTo(p, btn.rect().bottomRight())))

    def test_document_formats_are_mutually_exclusive_and_cleaned_on_hide(self):
        p = self.p
        text = "# 项目计划\n\n- 试用\n- 核对\n\n|项|日期|\n|---|---|\n|任务|待定|\n\n> [!NOTE] 暂缓发布。"
        for w, h in ((1000, 780), (380, 424)):
            self.area = QRect(0, 0, w, h)
            p.present("insert", "写计划", "", text, True, False, "焦点不稳定",
                      "请检查日期", origin="ChatGPT 订阅", rich=True, reselect=True)
            self.app.processEvents()
            self.assertTrue(self.area.contains(p.geometry()))
            self.assertIn("暂缓发布", p.document_view.toPlainText())
            self.assertTrue(p.formatted and p.document_view.isVisible() and p.result_view.isHidden())
            self.assertTrue(p.reselect_btn.isVisible() and p.apply_btn.isHidden())
            for btn in (p.copy_btn, p.reselect_btn, p.source_toggle, p.dismiss_btn, p.spoken_btn):
                self.assertTrue(btn.isVisible())
                self.assertTrue(p.rect().contains(btn.mapTo(p, btn.rect().bottomRight())))
            p.source_toggle.click()
            self.assertFalse(p.formatted)
            self.assertTrue(p.document_view.isHidden())
            self.assertEqual(p.result_view.toPlainText(), text)
            self.assertIn("源码", p.copy_btn.text())
            self.assertFalse(self.events)
            p.hide()
            self.assertFalse(p.document_view.toPlainText())
        for kind in ("replace", "answer"):
            p.present(kind, "要求", "选区", text, True, False, "无法确认", rich=True, reselect=True)
            self.assertTrue(p.reselect_btn.isHidden() and p.source_toggle.isHidden())

    def test_assist_hotkey_options(self):
        w = Window()
        self.addCleanup(w.deleteLater)
        self.assertEqual(w.assist_key.currentData(), "F8")
        self.assertEqual([w.assist_key.itemData(i) for i in range(w.assist_key.count())],
                         ["F8", "F9", "F10", "F7", ""])
        self.assertTrue(w.assist_info.wordWrap())

    def test_warning_keeps_draft_and_confirmation_and_clears_on_next_turn(self):
        p = self.p
        self.area = QRect(0, 0, 440, 440)
        warning = "请核对日期、否定和暂未确定的内容。"
        p.present("insert", "项目说明", "", "## 试用\n暂未发布", True, True, "",
                  warning, selection_unknown=True)
        self.app.processEvents()
        self.assertTrue(p.warning.isVisible())
        self.assertEqual(p.warning.text(), warning)
        self.assertIn("覆盖", p.status.text())
        self.assertTrue(self.area.contains(p.geometry()))
        self.assertGreater(p.result_view.viewport().height(), 22)
        self.assertEqual(self.events, [])
        p.apply_btn.click()
        p.apply_btn.click()
        self.assertEqual(self.events, ["apply"])
        p.hide()
        p.present("answer", "询问", "", "答复", False, False, "")
        self.assertTrue(p.warning.isHidden())
        self.assertTrue(p.apply_btn.isHidden())
        self.assertNotIn("覆盖", p.status.text())

    def test_warning_never_reenables_invalid_target(self):
        p = self.p
        p.present("insert", "想法", "", "## 结果", True, False, "文档已切换", "请核对日期。", True)
        self.assertIn("文档已切换", p.status.text())
        self.assertTrue(p.warning.isVisible())
        self.assertFalse(p.apply_btn.isEnabled())
        p.apply_btn.click()
        self.assertFalse(self.events)

    def test_table_is_a_read_only_literal_grid_and_resets_on_hide(self):
        p = self.p
        rows = (("事项", "时间", "备注"), ("核对", "周三", "<b>暂不发布</b>"),
                ("归档", "待定", "第一行\n第二行"))
        p.present("insert", "整理成表格", "", "表格文本", True, True, "", table_rows=rows)
        self.app.processEvents()
        grid = p.table_view
        self.assertTrue(grid.isVisible())
        self.assertTrue(grid.showGrid())
        self.assertTrue(p.result_view.isHidden())
        self.assertEqual(p.result_view.toPlainText(), "")
        self.assertEqual(grid.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.assertEqual(grid.selectionMode(), QAbstractItemView.NoSelection)
        self.assertFalse(grid.acceptDrops())
        for widget in (grid, grid.viewport(), grid.horizontalHeader(), grid.verticalScrollBar()):
            self.assertEqual(widget.focusPolicy(), Qt.NoFocus)
        self.assertEqual((grid.rowCount(), grid.columnCount()), (2, 3))
        self.assertEqual(tuple(grid.horizontalHeaderItem(j).text() for j in range(3)), rows[0])
        self.assertEqual(grid.item(0, 2).text(), rows[1][2])
        self.assertEqual(grid.item(1, 2).text(), rows[2][2])
        self.assertGreater(grid.rowHeight(1), grid.rowHeight(0))
        self.assertEqual(p.format_label.text(), "表格")
        self.assertEqual(p.copy_btn.text(), "复制表格")
        self.assertEqual(p.apply_btn.text(), "确认插入表格")
        self.assertEqual(self.events, [])
        p.copy_btn.click()
        p.apply_btn.click()
        p.apply_btn.click()
        self.assertEqual(self.events, ["copy", "apply"])
        p.hide()
        self.assertEqual((grid.rowCount(), grid.columnCount()), (0, 0))

    def test_table_only_for_unselected_insertion_and_resets_on_new_result(self):
        p = self.p
        rows = (("任务", "时间", "状态", "说明"), ("初稿", "周一", "待定", "待核对"))
        p.present("insert", "制表", "", "表格文本", False, True, "", table_rows=rows)
        self.assertTrue(p.table_view.isVisible())
        self.assertEqual(p.table_view.columnCount(), 4)
        for kind, selected, values in (("replace", "原文", rows), ("answer", "", rows),
                                       ("insert", "已有选区", rows), ("insert", "", ()),
                                       ("insert", "", (rows[0], ("缺列",)))):
            with self.subTest(kind=kind, selected=selected):
                p.present(kind, "口述", selected, "普通结果", False, True, "", table_rows=values)
                self.assertTrue(p.table_view.isHidden())
                self.assertEqual((p.table_view.rowCount(), p.table_view.columnCount()), (0, 0))
                self.assertTrue(p.result_view.isVisible())
                self.assertEqual(p.result_view.toPlainText(), "普通结果")
                self.assertNotIn("表格", p.copy_btn.text())
                self.assertNotIn("表格", p.apply_btn.text())
                self.assertNotIn("表格", p.status.text())

    def test_table_scrolls_on_narrow_screen_and_preserves_warnings(self):
        p = self.p
        grid = p.table_view
        rows = (("事项", "阶段", "负责人", "时间", "备注"),) + (
            ("验收", "准备", "甲", "下周五", "检查清单。" * 10),
            ("复核", "准备", "乙", "待定", "A" * 100),
        ) * 6
        warning = "请核对日期、否定和暂未确定的内容。部分信息仍需补充，请检查表格中的空白项。"
        for width, height in ((1024, 680), (380, 424), (350, 360), (1024, 680)):
            with self.subTest(width=width):
                self.area = QRect(-width, -height, width, height)
                p.present("insert", "把项目进展整理成表格。" * 12, "", "表格文本", False,
                          True, "", warning, selection_unknown=True, table_rows=rows)
                self.app.processEvents()
                self.assertFalse(p.grab().isNull())
                self.assertTrue(self.area.contains(p.geometry()))
                self.assertTrue(p.warning.isVisible())
                self.assertEqual(p.warning.text(), warning)
                self.assertIn("覆盖", p.status.text())
                self.assertEqual(p.apply_btn.text(), "确认粘贴表格")
                self.assertGreater(grid.viewport().height(), 22)
                self.assertEqual(grid.columnCount(), 5)
                for i in (0, 1):
                    self.assertGreater(grid.rowHeight(i), 2 * grid.fontMetrics().height())
                self.assertEqual(grid.horizontalScrollBar().isVisible(), width < 400)
                for scrollbar in (grid.verticalScrollBar(), grid.horizontalScrollBar()):
                    self.assertEqual(scrollbar.value(), 0)
                    if scrollbar.isVisible():
                        scrollbar.setValue(scrollbar.maximum())
                        self.assertGreater(scrollbar.value(), 0)
                self.assertTrue(grid.horizontalHeader().isVisible())
                for btn in (p.copy_btn, p.apply_btn):
                    self.assertTrue(btn.isEnabled())
                    self.assertGreaterEqual(btn.width(), btn.minimumSizeHint().width())
                    self.assertTrue(p.rect().contains(btn.mapTo(p, btn.rect().bottomRight())))
        p.block_apply("焦点已切换")
        p.apply_btn.click()
        p.copy_btn.click()
        self.assertEqual(self.events, ["copy"])
