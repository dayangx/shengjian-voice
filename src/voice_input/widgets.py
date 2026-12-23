"""声笺的工作台、录音波形与无焦点提示。"""
import math
import time

from PySide6.QtCore import Qt, QRectF, QPointF, QTimer, Signal
from PySide6.QtGui import (QPainter, QColor, QPainterPath, QPen, QIcon,
                           QPixmap, QLinearGradient, QCursor)
from PySide6.QtWidgets import (QApplication, QWidget, QPushButton, QHBoxLayout,
                               QVBoxLayout, QLabel, QTextEdit, QFrame, QComboBox,
                               QCheckBox, QSizePolicy, QProgressBar, QScrollArea)

from .audio import CLIP_PEAK, HISTORY, HISTORY_SECONDS, LEVELS_PER_SECOND, Waveform

INK = "#153B35"
SEA = "#ABF1CD"
APRICOT = "#FFB28E"
INPUT_STATES = {
    "waiting": "等待音频",
    "live": f"最近 {HISTORY_SECONDS} 秒",
    "silent": "未检测到声音",
    "quiet": "声音很轻",
    "clipping": "音量过高",
    "dropped": "录音有缺帧",
    "stalled": "未收到音频",
}

STYLE = """
QWidget {color:#193A34; font: 13px 'Microsoft YaHei UI';}
QWidget#home {background:#F5F6F1;}
QLabel {background:transparent;}
QPushButton {background:#E4EAE4; border:0; padding:8px 16px; border-radius:9px;
             font-weight:600;}
QPushButton:hover {background:#D6E4DB;}
QPushButton:disabled {color:#8D9996; background:#E6EAE6;}
QPushButton#solid {background:#146C57; color:white;}
QPushButton#solid:hover {background:#09503F;}
QPushButton#solid:disabled {background:#DCE4DE;color:#81918C;}
QPushButton#link {background:transparent; padding:6px 9px; font-weight:normal; color:#4A6B61;}
QPushButton#link:hover {background:#DDE9E0;}
QPushButton#link:disabled {color:#ADB6AD;}
QPushButton#plan {background:#DDF0E6; color:#0B614C; padding:6px 11px;}
QPushButton#plan:hover {background:#C9E9DA;}
QPushButton#plan:disabled {background:#E6EAE6; color:#81918C;}
QPushButton#tab {padding:6px 13px; border-radius:8px; background:transparent; color:#6D7D76;}
QPushButton#tab:checked {background:#DCF1E7; color:#085C48;}
QFrame#paper {background:white; border:1px solid #DFE5DE; border-radius:17px;}
QTextEdit {border:0; font-size:16px; background:white; color:#1A3330; selection-background-color:#B5EDD3;selection-color:#173B35;}
QComboBox {background:#FFFFFF; border:1px solid #DDE5DC; border-radius:8px; min-height:25px; padding:3px 8px;}
QComboBox:disabled {color:#889891;}
QComboBox::drop-down {width:25px;border:0;}
QComboBox QAbstractItemView {background:white; color:#16352D; selection-background-color:#E2F5EB; selection-color:#16352D;}
QCheckBox {spacing:6px;}
QCheckBox::indicator {width:17px;height:17px;}
QMenu {background:#FFFFFF; border:1px solid #DEE5DD; padding:5px;}
QMenu::item {padding:7px 13px;}
QMenu::item:selected {background:#E1F5ED;}
QToolTip {color:white; background:#16362E; padding:4px; border:0;}
"""


def label(text, size=13, color=INK, bold=False):
    w = QLabel(text)
    w.setTextFormat(Qt.PlainText)
    w.setStyleSheet(f"color:{color};font-size:{size}px;font-weight:{600 if bold else 400};")
    return w


def button(text, name=''):
    w = QPushButton(text)
    w.setObjectName(name)
    w.setCursor(Qt.PointingHandCursor)
    return w


def row(*controls, spacing=8):
    box = QHBoxLayout()
    box.setSpacing(spacing)
    for w in controls:
        if w is None:
            box.addStretch()
        else:
            box.addWidget(w)
    return box


def logo(side=128, active=False):
    img = QPixmap(side, side)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    p.scale(side / 64, side / 64)
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#C64026" if active else INK))
    p.drawRoundedRect(QRectF(0, 0, 64, 64), 18, 18)
    for i, h in enumerate([12, 26, 39, 23, 11]):
        p.setBrush(QColor("white" if active else "#FFE1A1" if i == 3 else SEA))
        p.drawRoundedRect(QRectF(11 + i * 9, 32 - h/2, 5.5, h), 2.75, 2.75)
    p.end()
    return img


class RecordButton(QPushButton):
    def __init__(self):
        super().__init__()
        self.setFixedSize(66, 66)
        self.setCursor(Qt.PointingHandCursor)
        self.recording = False
        self.setAccessibleName("开始或停止录音")

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        color = "#FFD7C6" if self.recording else "#D3FFDC" if self.underMouse() else SEA
        p.setBrush(QColor(color if self.isEnabled() else "#6C948A"))
        p.drawEllipse(QRectF(1, 1, 64, 64))
        p.setBrush(QColor(INK))
        if self.recording:
            p.drawRoundedRect(QRectF(23, 23, 20, 20), 4, 4)
        else:
            p.drawRoundedRect(QRectF(27, 16, 12, 22), 6, 6)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(INK), 2.6, Qt.SolidLine, Qt.RoundCap))
            path = QPainterPath(QPointF(22, 31))
            path.cubicTo(22, 47, 44, 47, 44, 31)
            p.drawPath(path)
            p.drawLine(33, 43, 33, 49)
            p.drawLine(28, 49, 38, 49)
        p.end()


class Microphones(QComboBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(QPen(QColor("#50796B"), 1.5, Qt.SolidLine, Qt.RoundCap))
        x, y = self.width() - 16, self.height() / 2
        p.drawLine(QPointF(x-4, y-2), QPointF(x, y+2))
        p.drawLine(QPointF(x, y+2), QPointF(x+4, y-2))
        p.end()


def show_input_state(text, snapshot):
    message = INPUT_STATES[snapshot.state]
    if text.text() != message:
        color = "#BFDAD1" if snapshot.state in ("live", "waiting") else "#FFD3A6"
        text.setStyleSheet(f"color:{color};font-size:12px;")
        text.setText(message)


class _WaveClock:
    """Play captured columns at their sample rate, independent of GUI polling."""

    def __init__(self):
        self.offset = 0.
        self.last = None

    def supply(self, advance, now, *, first=False):
        # Absorb 70 ms poll jitter without restarting the scroll at each poll.
        # Drop excess lag after a blocked UI instead of fast-forwarding sound.
        if first:
            self.offset = .12 * LEVELS_PER_SECOND
        else:
            self.offset = min(.28 * LEVELS_PER_SECOND, self.offset + advance)
        if self.last is None:
            self.last = now

    def tick(self, now):
        elapsed = now - self.last
        self.offset = max(0., self.offset - elapsed * LEVELS_PER_SECOND)
        self.last = now if self.offset else None
        return bool(self.offset)


class WaveStrip(QWidget):
    """A scrolling view of captured windows, shared by the panel and overlay."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(39)
        self.setAccessibleName(f"麦克风音量，最近 {HISTORY_SECONDS} 秒")
        self.slide = QTimer(self)
        self.slide.setTimerType(Qt.PreciseTimer)
        self.slide.setInterval(16)
        self.slide.timeout.connect(self.update)
        self.reset()

    @property
    def offset(self):
        return self.clock.offset

    def reset(self):
        self.slide.stop()
        self.clock = _WaveClock()
        self.snapshot = Waveform()
        self.update()

    def hideEvent(self, event):
        self.slide.stop()
        self.clock = _WaveClock()
        super().hideEvent(event)

    def feed(self, snapshot):
        # Only the horizontal coordinate moves. New levels are measured from
        # PCM, never synthesized while waiting for the next callback.
        advance = snapshot.position - self.snapshot.position
        first = not self.snapshot.levels or advance < 0
        self.snapshot = snapshot
        if not snapshot.levels or not self.isVisible():
            self.slide.stop()
            self.clock = _WaveClock()
        elif first or advance:
            self.clock.supply(advance, time.perf_counter(), first=first)
            if not self.slide.isActive():
                self.slide.start()
        if not self.slide.isActive():
            self.update()

    @staticmethod
    def _height(value, height, width):
        # Fixed dB scale. A gain change stays visible and room noise stays low.
        db = 20 * math.log10(max(.001, value))
        return width + (height - width) * min(1., max(0., (db + 58) / 58))

    def paintEvent(self, event):
        # Use the actual paint time and the high-resolution Windows clock.
        # On Python 3.11 monotonic() can quantize a 16 ms frame into 0 or 32 ms.
        if self.slide.isActive() and not self.clock.tick(time.perf_counter()):
            self.slide.stop()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        center = self.height() / 2
        step = self.width() / HISTORY
        width = min(3.8, .62 * step)
        radius = width / 2
        ink = QLinearGradient(0, 0, self.width(), 0)
        ink.setColorAt(0., QColor("#0072B4A3"))
        ink.setColorAt(.07, QColor("#72B4A3"))
        ink.setColorAt(.64, QColor("#99F2C8"))
        ink.setColorAt(1., QColor("#E3FFE1"))
        levels = self.snapshot.levels
        empty = HISTORY - len(levels)
        p.setBrush(QColor("#48776C"))
        for i in range(empty):
            p.drawEllipse(QPointF((i + .5 + self.offset) * step, center), 1., 1.)
        for i, level in enumerate(levels, empty):
            x = (i + .5 + self.offset) * step - radius
            if level is None:
                p.setBrush(QColor("#FFD3A6"))
                for dy in (-4, 4):
                    p.drawEllipse(QPointF(x + radius, center + dy), radius, radius)
                continue
            if level.peak >= CLIP_PEAK:
                p.setBrush(QColor(APRICOT))
                p.drawRoundedRect(QRectF(x, 0, width, self.height()), radius, radius)
                continue
            p.setBrush(ink)
            peak = self._height(level.peak, self.height(), width)
            body = self._height(level.rms, self.height(), width)
            if peak > body + .5:
                p.setOpacity(.38)
                p.drawRoundedRect(QRectF(x, center - peak/2, width, peak), radius, radius)
                p.setOpacity(1.)
            p.drawRoundedRect(QRectF(x, center - body/2, width, body), radius, radius)
        p.end()


class Hero(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(137)
        self.record = RecordButton()
        self.status = label("正在准备", 22, "#FAFFF9", True)
        self.key = label("", 12, "#BFDAD1")
        self.signal = label("", 12, "#BFDAD1")
        self.wave = WaveStrip()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(23, 12, 23, 12)
        outer.setSpacing(6)
        controls = row(self.record, spacing=16)
        stack = QVBoxLayout()
        stack.setSpacing(5)
        stack.addStretch()
        stack.addLayout(row(self.status, None, self.signal))
        stack.addWidget(self.key)
        stack.addStretch()
        controls.addLayout(stack, 1)
        outer.addLayout(controls, 1)
        outer.addWidget(self.wave)
        self.recording = False

    @property
    def recording(self):
        return not self.wave.isHidden()

    @recording.setter
    def recording(self, active):
        self.signal.setVisible(active)
        self.wave.setVisible(active)
        if not active:
            self.wave.reset()
            self.signal.clear()
        self.update()

    def feed(self, snapshot):
        self.wave.feed(snapshot)
        show_input_state(self.signal, snapshot)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        bg = QLinearGradient(0, 0, self.width(), self.height())
        bg.setColorAt(0, QColor("#123832"))
        bg.setColorAt(1, QColor("#17594A"))
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()), 19, 19)
        if not self.recording:
            # A still ornament, visually distinct from live audio.
            shape = QPainterPath()
            shape.addRoundedRect(QRectF(self.rect()), 19, 19)
            p.setClipPath(shape)
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(QColor(171, 241, 205, 36), 1.2))
            for radius in (49., 77., 105., 133.):
                p.drawEllipse(QPointF(self.width() + 6, 0), radius, radius)
        p.end()


class Window(QWidget):
    def __init__(self):
        super().__init__()
        self.setObjectName("home")
        self.setWindowTitle("声笺 · 语音输入 v0.7.0")
        self.setWindowIcon(QIcon(logo()))
        # Screen geometry is already in Qt logical pixels. Leave room for
        # Windows' title bar and keep the footer reachable at large scaling.
        available = self.screen().availableGeometry().height() - 40
        compact = available < 688
        self.resize(488, min(744, available))
        self.setMinimumSize(466, min(616, available) if compact else 688)
        content = self
        if available < 616:
            scroll = QScrollArea()
            scroll.setFrameShape(QFrame.NoFrame)
            scroll.setWidgetResizable(True)
            content = QWidget()
            content.setObjectName("home")
            content.setFixedHeight(616)
            scroll.setWidget(content)
            viewport = QVBoxLayout(self)
            viewport.setContentsMargins(0, 0, 0, 0)
            viewport.addWidget(scroll)
        outer = QVBoxLayout(content)
        outer.setContentsMargins(23, 10 if compact else 19, 23, 10 if compact else 18)
        outer.setSpacing(7 if compact else 13)
        mark = QLabel()
        mark.setPixmap(logo().scaled(64, 64, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        mark.setFixedSize(32, 32)
        mark.setScaledContents(True)
        self.hide_btn = button("收至托盘", "link")
        self.hide_btn.clicked.connect(self.hide)
        self.plan_btn = button("连接 ChatGPT", "plan")
        self.plan_btn.setToolTip("设置 ChatGPT 听写、润色、文档协作与模型。音频始终留在本机。")
        outer.addLayout(row(mark, label("声笺", 21, INK, True), label("v0.7.0", 12, "#697D74"),
                            None, self.plan_btn, self.hide_btn))
        self.hero = Hero()
        outer.addWidget(self.hero)
        self.devices = Microphones()
        self.devices.setMinimumWidth(100)
        self.devices.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.devices.setToolTip("切换麦克风。拔插设备后请重新打开应用。")
        self.smart = QCheckBox("自然断句")
        self.smart.setChecked(True)
        self.smart.setToolTip("按语意断句。若已授权并启用 ChatGPT 听写，会将本次转写文字发给 OpenAI。"
                              "\n关闭后使用原样转写。")
        outer.addLayout(row(self.devices, self.smart, spacing=16))
        paper = QFrame()
        paper.setObjectName("paper")
        box = QVBoxLayout(paper)
        box.setContentsMargins(13, 8 if compact else 12, 13, 8 if compact else 12)
        self.draft = button("成稿", "tab")
        self.source = button("原文", "tab")
        for item in (self.draft, self.source):
            item.setCheckable(True)
        self.draft.setChecked(True)
        self.clear = button("清空", 'link')
        self.polish = button("精简成文", "link")
        self.polish.setToolTip("使用本机 AI 改写当前成稿。仅供核对，不会自动插入。")
        box.addLayout(row(self.draft, self.source, None, self.polish, self.clear, spacing=3))
        self.editor = QTextEdit()
        self.editor.setAcceptRichText(False)
        self.editor.setPlaceholderText("说完后，可以在这里对照口述原文和成稿。")
        self.editor.setMinimumHeight(65)
        self.editor.setTabChangesFocus(True)
        self.editor.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        box.addWidget(self.editor, 1)
        self.info = label("音频留在本机", 12, "#667D73")
        self.copy = button("复制文字", "solid")
        box.addLayout(row(self.info, None, self.copy))
        outer.addWidget(paper, 1)
        self.note = label("", 12, "#47655B")
        self.note.setWordWrap(True)
        self.note.setMinimumHeight(36)
        outer.addWidget(self.note)
        self.auto = QCheckBox("听写和润色自动粘贴")
        self.auto.setToolTip("成稿后向当前输入位置发送一次 Ctrl+V，会替换选中文字和剪贴板内容。\n关闭后，听写和润色都只留稿。文档协作独立设置。")
        self.copy.setToolTip("复制当前显示的文字，保留分段。可能受 Windows 剪贴板历史和同步设置影响。")
        self.auto.setChecked(True)
        self.exit_btn = button("退出", "link")
        self.cache = QCheckBox("本机缓存 3 天")
        self.purge = button("清除缓存", "link")
        cache_info = label("听写和润色在本机加密缓存。文档协作只记流程，不存录音或正文。",
                           12, "#526D64")
        cache_info.setWordWrap(True)
        self.cache.setToolTip(cache_info.text() + "\n过期后在运行中或下次启动时清理，容量满时提前清理。"
                              "\n取消勾选只停止新缓存。")
        self.cache.setAccessibleDescription(self.cache.toolTip())
        self.purge.setToolTip("清除本机听写、润色缓存和流程诊断")
        self.polish_key = Microphones()
        self.polish_key.setAccessibleName("口述润色快捷键")
        self.polish_key.setToolTip("只润色这次说的话，不读页面或选区。按同一个键开始和结束。\n沿用 ChatGPT 听写与润色设置，关闭订阅时使用本机模型。")
        for key in ("F7", "F9", "F10", "F8", ""):
            self.polish_key.addItem(key or "关闭", key)
        self.polish_key.setFixedWidth(83)
        self.polish_info = label("", 12, "#47655B")
        self.polish_info.setWordWrap(True)
        self.assist_key = Microphones()
        self.assist_key.setAccessibleName("语音协作快捷键")
        self.assist_key.setToolTip("在个人飞书正文直接写入，提问只看回答。关闭原生写入后，改用预览确认粘贴。"
                                   "\n若已授权并启用 ChatGPT 协作，会发送口述、选区和相关段落给 OpenAI。")
        for key in ("F8", "F9", "F10", "F7", ""):
            self.assist_key.addItem(key or "关闭", key)
        self.assist_key.setFixedWidth(83)
        self.assist_info = label("按一次开始，再按一次执行", 12, "#47655B")
        self.assist_info.setWordWrap(True)
        footer = QVBoxLayout()
        footer.setSpacing(2)
        alt = label("右 Alt", 13, INK, True)
        alt.setAlignment(Qt.AlignCenter)
        alt.setFixedWidth(83)
        footer.addLayout(row(label("忠实听写", 13, INK, True), alt,
                             label("保留原话，整理断句", 12, "#47655B"), None, spacing=12))
        polish = row(label("口述润色", 13, INK, True), self.polish_key, spacing=12)
        polish.addWidget(self.polish_info, 1)
        footer.addLayout(polish)
        assist = row(label("文档协作", 13, INK, True), self.assist_key, spacing=12)
        assist.addWidget(self.assist_info, 1)
        self.native = QCheckBox("飞书直写")
        self.native.setToolTip("仅写当前本人文档。协作可读取前后文，授权 GPT 时会发送关联片段。\n关闭后恢复预览粘贴。听写与润色独立使用剪贴板。")
        assist.addWidget(self.native)
        footer.addLayout(assist)
        footer.addLayout(row(self.auto, None, self.exit_btn))
        footer.addLayout(row(self.cache, None, self.purge))
        footer.addWidget(cache_info)
        outer.addLayout(footer)
        self.can_hide = True

    def closeEvent(self, event):
        if self.can_hide:
            event.ignore()
            self.hide()
        else:
            QApplication.quit()

    def open_panel(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()


class Banner(QWidget):
    """Short status and a single explicit action. Never takes keyboard focus."""
    action = Signal()

    def __init__(self):
        super().__init__(None, Qt.Tool | Qt.WindowStaysOnTopHint | Qt.FramelessWindowHint |
                         Qt.WindowDoesNotAcceptFocus)
        self.setAttribute(Qt.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowTitle("声笺浮窗")
        self.setFixedSize(432, 82)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(17, 10, 15, 10)
        outer.setSpacing(6)
        header = QHBoxLayout()
        self.indicator = label("●", 19, SEA)
        header.addWidget(self.indicator)
        box = QVBoxLayout()
        box.setContentsMargins(4, 0, 8, 0)
        box.setSpacing(1)
        self.title = label("", 15, "#FFFFFF", True)
        self.sub = label("", 12, "#C3DED3")
        self.elapsed = label("", 12, SEA)
        self.signal = label("", 12, "#BFDAD1")
        box.addLayout(row(self.title, None, self.signal, self.elapsed))
        box.addWidget(self.sub)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(4)
        self.bar.setStyleSheet("QProgressBar {border:0; border-radius:2px; background:#346259;}"
                               "QProgressBar::chunk {background:#9CF2C8; border-radius:2px;}")
        box.addWidget(self.bar)
        header.addLayout(box, 1)
        self.link = button("查看")
        self.link.setFocusPolicy(Qt.NoFocus)
        self.link.clicked.connect(self.action)
        header.addWidget(self.link)
        outer.addLayout(header, 1)
        self.wave = WaveStrip()
        outer.addWidget(self.wave)
        self.wave.hide()
        self.signal.hide()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.hide)

    def feed(self, snapshot, title):
        if not self.wave.isHidden():
            self.title.setText(title)
            self.wave.feed(snapshot)
            show_input_state(self.signal, snapshot)

    def notify(self, title, sub, action="查看", timeout=0, *, working=False, recording=False):
        self.timer.stop()
        old_height = self.height()
        self.setFixedHeight(109 if recording else 82)
        self.wave.reset()
        self.wave.setVisible(recording)
        self.signal.setVisible(recording)
        self.signal.clear()
        self.indicator.setStyleSheet(f"color:{APRICOT if recording else SEA};font-size:19px;")
        self.bar.setVisible(working)
        self.elapsed.setVisible(working)
        self.link.setVisible(bool(action))
        self.link.setText(action)
        self.title.setText(self.title.fontMetrics().elidedText(title, Qt.ElideRight, 298))
        self.sub.setText(self.sub.fontMetrics().elidedText(sub, Qt.ElideRight, 295))
        if recording or not self.isVisible():
            screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
            rect = screen.availableGeometry()
            self.move(rect.center().x()-self.width()//2, rect.bottom()-self.height()-44)
            self.show()
        elif old_height != self.height():
            self.move(self.x(), self.y() + old_height - self.height())
        if timeout:
            self.timer.start(timeout)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setBrush(QColor(INK))
        p.setPen(QPen(QColor("#397261"), 1.4))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 17, 17)
        p.end()
