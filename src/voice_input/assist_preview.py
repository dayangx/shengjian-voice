"""语音协作预览。窗口只展示文本、表格和发出请求，由主控核验目标和提交。"""
from ctypes import wintypes

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QCursor, QTextOption
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QFrame, QHeaderView,
                               QHBoxLayout, QLabel, QPlainTextEdit, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget)

from . import rich_document
from .widgets import INK, SEA, button, label, logo, row


_STYLE = """
QFrame#preview { background:#FCFDF9; border:1px solid #4A796E; border-radius:17px; }
QFrame#heading { background:#153B35; border-top-left-radius:16px; border-top-right-radius:16px; }
QPushButton#close { background:transparent; color:#E0EFE8; padding:6px 9px; font-weight:400; }
QPushButton#close:hover { background:#30574E; }
QPushButton#tab { padding:5px 10px; }
QPlainTextEdit, QTextEdit#document { background:transparent; border:none; font-size:16px; color:#16382F; }
QPlainTextEdit#source { background:#EAF0EA; color:#475F59; font-size:14px; padding:5px;
                        border-radius:9px; }
QTableWidget { background:#FFFFFF; alternate-background-color:#F4F8F5; color:#16382F;
               border:1px solid #CADDD3; gridline-color:#D5E4DC; font-size:14px; }
QHeaderView::section { background:#DDF1E7; color:#124E3F; border:none; padding:6px 8px;
                       border-right:1px solid #CADDD3; border-bottom:1px solid #CADDD3;
                       font-weight:600; font-size:14px; }
QScrollBar:horizontal { background:transparent; height:9px; margin:0; }
QScrollBar::handle:horizontal { background:#A1BEB4; border-radius:4px; min-width:22px; }
QScrollBar::handle:horizontal:hover { background:#689A89; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background:transparent; }
QScrollBar:vertical { background:transparent; width:9px; margin:0; }
QScrollBar::handle:vertical { background:#A1BEB4; border-radius:4px; min-height:22px; }
QScrollBar::handle:vertical:hover { background:#689A89; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
QFrame#rule { background:#D9E6DE; }
"""


def _reader(name):
    # Never render generated HTML, load external images or linkify instructions.
    view = QPlainTextEdit()
    view.setObjectName(name)
    view.setReadOnly(True)
    view.setUndoRedoEnabled(False)
    view.setAcceptDrops(False)
    view.setTextInteractionFlags(Qt.NoTextInteraction)
    view.setContextMenuPolicy(Qt.NoContextMenu)
    view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    view.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
    return view


class _TableCell(QStyledItemDelegate):
    # Match measurement and painting even for unbroken tokens longer than a column.
    flags = Qt.TextWordWrap | Qt.TextWrapAnywhere
    pad_x, pad_y = 8, 7

    def paint(self, painter, option, index):
        painter.save()
        painter.setPen(option.palette.text().color())
        rect = option.rect.adjusted(self.pad_x, self.pad_y, -self.pad_x, -self.pad_y)
        painter.drawText(rect, self.flags, index.data())
        painter.restore()

    @classmethod
    def height(cls, metrics, width, text):
        # One pixel per grid line is outside the painted cell.
        content_width = width - 2 * cls.pad_x - 1
        rect = metrics.boundingRect(0, 0, content_width, 0, cls.flags, text)
        return rect.height() + 2 * cls.pad_y + 1


class _DocumentView(QTextEdit):
    """Display markup produced by the allow-listed renderer only."""

    def __init__(self):
        super().__init__()
        self.setObjectName("document")
        self.setAccessibleName("文档排版预览")
        self.setReadOnly(True)
        self.setAcceptDrops(False)
        self.setTextInteractionFlags(Qt.NoTextInteraction)
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.document().setDefaultStyleSheet("""
            h1 { font-size:21px; margin:0 0 9px; color:#153B35; }
            h2, h3, h4 { font-size:17px; margin:10px 0 6px; color:#12614E; }
            p { margin:4px 0 8px; }
            ul, ol { margin:0 0 8px; -qt-list-indent:1; }
            li { margin-bottom:4px; }
            table { border:1px solid #B8D5C8; border-collapse:collapse; margin:8px 0; }
            td, th { border:1px solid #B8D5C8; font-size:14px; padding:6px 10px; }
            blockquote { margin:8px 0; color:#235F50; }
        """)
        self.hide()

    def loadResource(self, kind, url):
        return None


def _table_reader():
    view = QTableWidget()
    view.setAccessibleName("表格预览")
    view.setEditTriggers(QAbstractItemView.NoEditTriggers)
    view.setSelectionMode(QAbstractItemView.NoSelection)
    view.setAcceptDrops(False)
    view.setContextMenuPolicy(Qt.NoContextMenu)
    view.setAlternatingRowColors(True)
    view.setItemDelegate(_TableCell(view))
    view.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
    view.verticalHeader().hide()
    view.verticalHeader().setMinimumSectionSize(34)
    header = view.horizontalHeader()
    header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    header.setSectionsClickable(False)
    header.setSectionResizeMode(QHeaderView.Fixed)
    view.hide()
    return view


class AssistPreview(QWidget):
    """Floating review panel that leaves keyboard focus in the target editor."""

    apply_requested = Signal()
    reselect_requested = Signal()
    copy_requested = Signal()
    dismiss_requested = Signal()

    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint |
                         Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("声笺 · 语音协作")
        self.setStyleSheet(_STYLE)

        surface = QFrame()
        surface.setObjectName("preview")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(surface)
        panel = QVBoxLayout(surface)
        panel.setContentsMargins(0, 0, 0, 0)
        panel.setSpacing(0)

        heading = QFrame()
        heading.setObjectName("heading")
        header = QHBoxLayout(heading)
        header.setContentsMargins(16, 10, 10, 10)
        header.setSpacing(10)
        mark = QLabel()
        mark.setPixmap(logo(54))
        mark.setScaledContents(True)
        mark.setFixedSize(27, 27)
        header.addWidget(mark)
        self.title = label("", 16, "#FFFFFF", True)
        header.addWidget(self.title)
        header.addStretch()
        self.format_label = label("", 12, SEA)
        header.addWidget(self.format_label)
        self.dismiss_btn = button("关闭", "close")
        self.dismiss_btn.clicked.connect(self.dismiss_requested)
        header.addWidget(self.dismiss_btn)
        panel.addWidget(heading)

        self.body = body = QVBoxLayout()
        panel.addLayout(body, 1)
        self.original_btn = button("选中原文", "tab")
        self.spoken_btn = button("口述", "tab")
        for item in (self.original_btn, self.spoken_btn):
            item.setCheckable(True)
        self.original_btn.clicked.connect(lambda: self._source(True))
        self.spoken_btn.clicked.connect(lambda: self._source(False))
        self.source_count = label("", 12, "#647D73")
        body.addLayout(row(self.original_btn, self.spoken_btn, None, self.source_count, spacing=4))
        self.source_view = _reader("source")
        body.addWidget(self.source_view)
        body.addSpacing(2)
        self.result_title = label("", 14, INK, True)
        self.result_count = label("", 12, "#647D73")
        self.source_toggle = button("查看源码", "tab")
        self.source_toggle.clicked.connect(self._toggle_format)
        self.source_toggle.hide()
        self.formatted = False
        body.addLayout(row(self.result_title, None, self.source_toggle, self.result_count))
        self.document_view = _DocumentView()
        body.addWidget(self.document_view, 1)
        self.result_view = _reader("result")
        body.addWidget(self.result_view, 1)
        self.table_view = _table_reader()
        body.addWidget(self.table_view, 1)
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        body.addWidget(rule)
        self.warning = label("", 12, "#895226", True)
        self.warning.setTextFormat(Qt.PlainText)
        self.warning.setWordWrap(True)
        body.addWidget(self.warning)
        self.status = label("", 12, "#47655B")
        self.status.setWordWrap(True)
        body.addWidget(self.status)
        self.copy_btn = button("复制")
        self.copy_btn.clicked.connect(self.copy_requested)
        self.apply_btn = button("确认插入", "solid")
        self.apply_btn.clicked.connect(self._apply)
        self.reselect_btn = button("粘贴到当前光标", "solid")
        self.reselect_btn.clicked.connect(self.reselect_requested)
        self.reselect_btn.hide()
        body.addLayout(row(None, self.copy_btn, self.apply_btn, self.reselect_btn))

        self._spoken = self._selected = ""
        self._can_apply = False
        for child in self.findChildren(QWidget):
            child.setFocusPolicy(Qt.NoFocus)

    def nativeEvent(self, event_type, message):
        # WM_MOUSEACTIVATE / MA_NOACTIVATE: accept the click, never switch apps.
        if (bytes(event_type) == b"windows_generic_MSG"
                and wintypes.MSG.from_address(int(message)).message == 0x0021):
            return True, 3
        return super().nativeEvent(event_type, message)

    def _source(self, original):
        self.original_btn.setChecked(original)
        self.spoken_btn.setChecked(not original)
        text = self._selected if original else self._spoken
        self.source_view.setAccessibleName(self.original_btn.text() if original else self.spoken_btn.text())
        self.source_view.setPlainText(text)
        self.source_count.setText(f"{len(text)} 字")
        self.source_view.verticalScrollBar().setValue(0)

    def _apply(self):
        if self._can_apply and self.isVisible():
            self._can_apply = False
            self.apply_btn.setEnabled(False)
            self.apply_requested.emit()

    def _toggle_format(self):
        if self.source_toggle.isHidden():
            return
        self._format(not self.formatted)

    def confirm_empty_cursor(self):
        self._unknown = self._can_apply = True
        self._can_reselect = False
        self.reselect_btn.hide()
        self.apply_btn.setText("确认粘贴")
        self.apply_btn.setEnabled(True)
        self.apply_btn.show()
        self.status.setText("已核对原文档。飞书未返回选区，请确认光标处没有选中文字，以免覆盖。")

    def _format(self, formatted):
        self.formatted = formatted
        self.document_view.setVisible(formatted)
        self.result_view.setVisible(not formatted)
        self.format_label.setText("排版文档" if formatted else "Markdown")
        self.copy_btn.setText("复制文档" if formatted else "复制源码")
        self.source_toggle.setText("切换到源码" if formatted else "切换到排版")
        if self._can_apply:
            self.apply_btn.setText("确认插入文档" if formatted else "确认插入源码")
            if not self._unknown:
                self.status.setText("按预览排版粘贴，提示块使用引用样式。" if formatted
                                    else "将粘贴 Markdown 源码，保留标记。")

    def block_apply(self, reason, reselect=False):
        """Keep the draft visible if a focus change made inserting unsafe."""
        if self.apply_btn.isHidden() and self.reselect_btn.isHidden():
            return
        self._can_apply = False
        self.apply_btn.setEnabled(False)
        retry = reselect and self._can_reselect
        self.apply_btn.setVisible(not retry)
        self.reselect_btn.setVisible(retry)
        self.reselect_btn.setEnabled(retry)
        message = (reason or "未确认写入位置").rstrip("。")
        self.status.setStyleSheet("color:#895226;font-size:12px;")
        if retry:
            self.status.setText(message.split("，请复制")[0] + "。点回原文档正文，取消选区后再点下方粘贴。")
            return
        self.status.setText(message + ("。" if "复制" in message else "。请复制后手动粘贴。"))

    def present(self, kind, spoken, selected, text, markdown, can_apply, reason,
                warning="", selection_unknown=False, table_rows: tuple[tuple[str, ...], ...] = (), origin="",
                *, rich=False, reselect=False):
        answer, replace = kind == "answer", kind == "replace"
        if (kind != "insert" or selected or len(table_rows) < 2 or not table_rows[0]
                or any(len(cells) != len(table_rows[0]) for cells in table_rows)):
            table_rows = ()
        self._spoken, self._selected = spoken, selected
        self._can_reselect = bool(reselect and kind == "insert" and not selected and text.strip())
        self.reselect_btn.hide()
        self._unknown = selection_unknown
        rich = bool(rich and markdown and not table_rows and not selected and kind == "insert")
        self.formatted = False
        self.source_toggle.setVisible(rich)
        self.document_view.clear()
        self.document_view.hide()
        title = "问题解答" if answer else "改写预览" if replace else "草稿预览"
        if origin == "ChatGPT 订阅":
            title += " · ChatGPT"
        elif origin and origin != "本机":
            reason_note = origin.removesuffix(" · 本机")
            title += " · 本机"
            warning = f"{reason_note}，本次由本机生成。" + warning
        elif origin:
            title += " · 本机"
        self.title.setText(title)
        self.format_label.setText("表格" if table_rows else "Markdown" if markdown else "纯文本")
        self.original_btn.setVisible(bool(selected))
        self.spoken_btn.setText("提问" if answer else "口述要求" if selected else "口述原文")
        self._source(bool(selected) and not answer)
        self.result_title.setText("回答" if answer else "建议稿" if replace else "整理结果")
        self.result_view.setAccessibleName(self.result_title.text())
        self.result_view.setVisible(not table_rows)
        self.result_view.setPlainText("" if table_rows else text)
        self.result_view.verticalScrollBar().setValue(0)
        self._clear_table()
        if table_rows:
            self.result_count.setText(f"{len(table_rows) - 1} 行数据 · {len(table_rows[0])} 列")
            self.copy_btn.setText("复制表格")
            self.apply_btn.setText("确认插入表格")
        else:
            self.result_count.setText(f"{len(text)} 字")
            self.copy_btn.setText("复制 Markdown" if markdown else "复制回答" if answer else "复制文字")
            self.apply_btn.setText("确认替换" if replace else "确认插入")
        self.copy_btn.setEnabled(bool(text.strip()))
        self.apply_btn.setVisible(not answer)
        self._can_apply = bool(can_apply and text.strip() and
                               ((replace and selected.strip()) or (kind == "insert" and not selected)))
        self.apply_btn.setEnabled(self._can_apply)
        self.warning.setText(warning if not answer or origin.endswith(" · 本机") else "")
        self.warning.setVisible(bool(self.warning.text()))
        self.status.setStyleSheet("color:#47655B;font-size:12px;")
        if answer:
            self.status.setText("回答仅供查看，不会写入文档。")
        elif not self._can_apply:
            self.block_apply(reason, self._can_reselect)
        elif kind == "insert" and selection_unknown:
            self.status.setStyleSheet("color:#895226;font-size:12px;")
            self.status.setText("飞书未返回选区。请确认光标处没有选中文字，以免覆盖。")
            self.apply_btn.setText("确认粘贴表格" if table_rows else "确认粘贴")
        elif table_rows:
            self.status.setText("确认后在原位置插入表格。")
        else:
            action = "替换选中的原文" if replace else "在原位置插入"
            fmt = "，保留 Markdown 标记" if markdown else ""
            self.status.setText(f"确认后{action}{fmt}。")
        if rich:
            self.document_view.setHtml(rich_document.render(text))
            self.document_view.verticalScrollBar().setValue(0)
            self._format(True)
        self._place(table_rows, rich)
        self.show()

    def _clear_table(self):
        self.table_view.hide()
        self.table_view.horizontalHeader().setStretchLastSection(False)
        self.table_view.setRowCount(0)
        self.table_view.setColumnCount(0)

    def _show_table(self, rows, width):
        view = self.table_view
        view.setColumnCount(len(rows[0]))
        view.setHorizontalHeaderLabels(rows[0])
        view.setRowCount(len(rows) - 1)
        view.show()
        # Reserve space for the panel insets, borders and a vertical scrollbar.
        # Let narrow screens scroll sideways instead of squeezing columns.
        available = width - 36 - view.verticalScrollBar().sizeHint().width()
        metrics = view.fontMetrics()
        header = view.horizontalHeader()
        minimum = [max(88, header.sectionSizeHint(j)) for j in range(view.columnCount())]
        extra = max(0, available - sum(minimum))
        # Give longer columns more space without letting a single outlier dominate.
        natural = [max(metrics.horizontalAdvance(s) for s in col) + 2 * _TableCell.pad_x
                   for col in zip(*rows)]
        weights = [min(180, max(20, size - base)) for size, base in zip(natural, minimum)]
        total = sum(weights)
        widths = [base + extra * weight // total for base, weight in zip(minimum, weights)]
        for j, size in enumerate(widths):
            view.setColumnWidth(j, size)
        for i, cells in enumerate(rows[1:]):
            for j, value in enumerate(cells):
                view.setItem(i, j, QTableWidgetItem(value))
            height = max(_TableCell.height(metrics, size, s) for size, s in zip(widths, cells))
            view.setRowHeight(i, height)
        header.setStretchLastSection(extra > 0)
        view.scrollToTop()
        view.horizontalScrollBar().setValue(0)
        scroll = view.horizontalScrollBar().sizeHint().height() if available < sum(minimum) else 0
        return header.height() + view.verticalHeader().length() + scroll + 8

    def _place(self, table_rows, rich=False):
        pos = QCursor.pos()
        screen = QApplication.screenAt(pos) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        compact = bool(table_rows or rich) and area.height() < 460
        margin = 4 if compact else 16
        self.body.setContentsMargins(16, 6 if compact else 12, 16, 7 if compact else 15)
        self.body.setSpacing(3 if compact else 7)
        preferred = min(720, 48 + 144 * len(table_rows[0])) if table_rows else 606 if rich else 442
        width = min(preferred, area.width() - margin * 2)
        # A compact note is enough for short dictations; long sections scroll
        # separately so the confirmation controls never leave the screen.
        maximum = min(720 if rich else 586, area.height() - margin * 2)
        source = self.source_view
        result = self.result_view
        self.ensurePolished()

        def height(view, limit):
            rect = view.fontMetrics().boundingRect(0, 0, width - 72, 4000,
                                                   Qt.TextWrapAnywhere, view.toPlainText())
            return min(limit, rect.height() + 28)

        source_height = min(max(48, height(source, 134)), maximum // 5)
        extra = max(0, self.status.heightForWidth(width - 36) - self.status.fontMetrics().height())
        if not self.warning.isHidden():
            extra += self.warning.heightForWidth(width - 36) + 7
        if table_rows:
            # Keep the header and a data row visible when the warning wraps.
            source_height = min(source_height, max(44, maximum - 213 - extra - 98))
        source.setFixedHeight(source_height)
        result_height = self._show_table(table_rows, width) if table_rows else height(result, 320)
        if rich:
            self.document_view.document().setTextWidth(max(120, width - 56))
            result_height = max(130, int(self.document_view.document().size().height()) + 52)
        total = min(maximum, 213 + source_height + max(64, result_height) + extra)
        self.resize(width, total)
        # Prefer the empty edge opposite the pointer, near the bottom.
        x = area.left() + margin if pos.x() > area.center().x() else area.right() + 1 - width - margin
        self.move(x, area.bottom() + 1 - total - margin)

    def hideEvent(self, event):
        self._can_apply = False
        self._spoken = self._selected = ""
        self.warning.clear()
        self.source_view.clear()
        self.result_view.clear()
        self.document_view.clear()
        self.formatted = False
        self._clear_table()
        super().hideEvent(event)
