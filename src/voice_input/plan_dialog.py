"""ChatGPT 账号、订阅用量与文字处理偏好。登录和持久化由主控负责。"""
from PySide6.QtCore import QSignalBlocker, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QIcon, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QFrame, QLabel,
                               QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget)

from .widgets import SEA, Microphones, button, label, row


USAGE_URL = "https://chatgpt.com/settings/usage"
_STYLE = """
QDialog, QWidget#planBody { background:#F5F6F1; }
QFrame#summary { background:qlineargradient(x1:0,y1:0,x2:1,y2:1,stop:0 #123832,stop:1 #17594A);
                 border-radius:16px; }
QFrame#rule { background:#E2EAE4; }
QPushButton#login { color:white; background:black; font-size:14px; padding:10px; border-radius:20px; }
QPushButton#login:hover { background:#282828; }
QPushButton:focus, QCheckBox:focus, QComboBox:focus { border:1px solid #37A68B; }
QCheckBox { font-size:14px; font-weight:600; }
QCheckBox:disabled { color:#405D54; }
QScrollBar:vertical { background:transparent; width:9px; }
QScrollBar::handle:vertical { background:#A1BEB4; border-radius:4px; min-height:22px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background:transparent; }
"""


def _text(text, color="#49675E"):
    item = label(text, 13, color)
    item.setWordWrap(True)
    item.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    return item


def _card(name, layout):
    frame = QFrame()
    frame.setObjectName(name)
    body = QVBoxLayout(frame)
    body.setContentsMargins(16, 13, 16, 13)
    body.setSpacing(6)
    layout.addWidget(frame)
    return body


class _Account(QLabel):
    """Keep the domain visible, even for a long unbroken account name."""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.setStyleSheet("color:#D6F1E3;")

    def show_email(self, email):
        self.setAccessibleName(email)
        self.setText(self.fontMetrics().elidedText(email, Qt.ElideMiddle, self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.show_email(self.accessibleName())


class _Models(Microphones):
    def wheelEvent(self, event):
        # Scrolling a small settings window must not change the selected model.
        event.ignore()


class PlanDialog(QDialog):
    connect_requested = Signal()
    cancel_requested = Signal()
    disconnect_requested = Signal()
    retry_requested = Signal()
    preferences_changed = Signal(bool, bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("声笺 · ChatGPT 设置")
        self.setStyleSheet(_STYLE)
        area = self.screen().availableGeometry()
        self.resize(min(478, area.width() - 24), min(450, area.height() - 54))
        self.setMinimumSize(300, 220)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setWidgetResizable(True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self.scroll)
        body = QWidget()
        body.setObjectName("planBody")
        layout = QVBoxLayout(body)
        layout.setContentsMargins(16, 16, 16, 0)
        layout.setSpacing(12)
        self.scroll.setWidget(body)

        summary = _card("summary", layout)
        self.state = label("", 13, SEA, True)
        summary.addLayout(row(label("ChatGPT", 21, "#FFFFFF", True), None, self.state))
        self.account = _Account()
        summary.addWidget(self.account)
        self.intro = _text("用你的 ChatGPT 订阅整理口述、回答问题或改写选区。", "#D6F1E3")
        summary.addWidget(self.intro)
        summary.addWidget(_text("音频留在本机。订阅请求失败时，听写可用本机整理，润色和协作保留口述。", "#D6F1E3"))

        self.message = _text("", "#874522")
        layout.addWidget(self.message)
        form = _card("paper", layout)
        form.setSpacing(8)
        self.scope = _text("")
        form.addWidget(self.scope)
        self.dictation = QCheckBox("听写校对与口述润色")
        self.assist = QCheckBox("文档协作  ·  默认 F8")
        for check, description in (
            (self.dictation, "只发送本次转写文字。右 Alt 需开启「自然断句」，润色键（默认 F7）独立生效。"),
            (self.assist, "发送口述与选区。飞书直写还发送前后文和指定的参考片段。"),
        ):
            form.addSpacing(3)
            check.setAccessibleDescription(description)
            check.clicked.connect(self._preferences)
            form.addWidget(check)
            form.addWidget(_text(description))
        rule = QFrame()
        rule.setObjectName("rule")
        rule.setFixedHeight(1)
        form.addWidget(rule)
        self.model = _Models()
        self.model.setAccessibleName("ChatGPT 模型")
        self.model.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.model.setMinimumWidth(66)
        self.model.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.model.currentIndexChanged.connect(self._preferences)
        self.retry_btn = button("刷新模型", "link")
        self.retry_btn.clicked.connect(self.retry_requested)
        form.addLayout(row(label("模型", bold=True), self.model, self.retry_btn))

        self.usage_btn = button("管理用量", "plan")
        self.usage_btn.setToolTip(USAGE_URL)
        self.usage_btn.clicked.connect(self._usage)
        billing = row(self.usage_btn)
        billing.insertWidget(0, _text("使用 ChatGPT 订阅额度或账号已开启的点数。"), 1)
        layout.addLayout(billing)
        layout.addStretch()

        # Authentication and cancellation stay reachable when the content scrolls.
        actions = QVBoxLayout()
        actions.setContentsMargins(16, 12, 16, 14)
        actions.setSpacing(8)
        outer.addLayout(actions)
        self.connect_btn = button("Continue with ChatGPT", "login")
        mark = QPixmap()
        mark.loadFromData(_CHATGPT_LOGO, "SVG")
        self.connect_btn.setIcon(QIcon(mark))
        self.connect_btn.setIconSize(QSize(21, 21))
        self.connect_btn.setToolTip("在系统浏览器中登录并授权")
        self.connect_btn.clicked.connect(self.connect_requested)
        actions.addWidget(self.connect_btn)
        self.cancel_btn = button("取消")
        self.cancel_btn.clicked.connect(self._cancel)
        actions.addWidget(self.cancel_btn)
        self.disconnect_btn = button("断开并删除本机授权", "link")
        self.disconnect_btn.clicked.connect(self.disconnect_requested)
        actions.addWidget(self.disconnect_btn)
        for item in self.findChildren(QPushButton):
            item.setAutoDefault(False)
        self.render(email="", enabled=False, models=[], model="", dictation=True, assist=True,
                    busy=False, message="")

    def render(self, *, email: str, enabled: bool, models: list[tuple[str, str]], model: str,
               dictation: bool, assist: bool, busy: bool, message: str, limited: bool = False):
        signed_in = bool(email)
        authorized = signed_in and enabled
        self._busy = busy
        self.account.show_email(email)
        self.intro.setVisible(not signed_in)
        self.account.setVisible(signed_in)
        if not signed_in:
            state = "未连接"
        elif not authorized:
            state = "订阅未授权"
        elif limited:
            state = "已达用量上限"
        elif not (dictation or assist):
            state = "已连接 · 仅本机"
        elif not model or model not in dict(models):
            state = "等待选择模型"
        else:
            state = "正在使用订阅"
        self.state.setText(state)
        if not message and busy:
            message = "正在处理，请稍候…"
        elif not message and limited:
            message = "已暂停使用 ChatGPT。请先管理用量，额度恢复后再重试。"
        elif not message and signed_in and not authorized:
            message = "请在浏览器中重新授权使用 ChatGPT 订阅。"
        if message and self.message.text() != message:
            self.scroll.verticalScrollBar().setValue(0)
        self.message.setText(message)
        self.message.setVisible(bool(message))
        self.scope.setText("选择使用 ChatGPT 的功能，设置立即生效。" if authorized else
                           "首次授权后默认开启以下两项，可分别关闭。")
        self.dictation.setChecked(dictation)
        self.assist.setChecked(assist)
        self.dictation.setEnabled(authorized and not busy)
        self.assist.setEnabled(authorized and not busy)
        self.retry_btn.setVisible(authorized)
        with QSignalBlocker(self.model):
            self.model.clear()
            if authorized:
                for slug, title in models:
                    self.model.addItem(title or slug, slug)
            hint = "选择可用模型" if models else "暂无可用模型"
            self.model.setPlaceholderText(hint if authorized else "授权后可选")
            self.model.setCurrentIndex(self.model.findData(model))
        self.model.setEnabled(authorized and not busy and bool(models))
        self.retry_btn.setText("恢复使用" if limited else "刷新模型")
        self.retry_btn.setEnabled(authorized and not busy)
        self.usage_btn.setStyleSheet("background:#146C57; color:white;" if limited else "")
        self.connect_btn.setEnabled(not authorized and not busy)
        self.connect_btn.setVisible(self.connect_btn.isEnabled())
        self.cancel_btn.setVisible(busy)
        self.cancel_btn.setEnabled(busy)
        self.disconnect_btn.setEnabled(signed_in and not busy)
        self.disconnect_btn.setVisible(self.disconnect_btn.isEnabled())

    def _preferences(self):
        if self.dictation.isEnabled() and not self._busy:
            self.preferences_changed.emit(self.dictation.isChecked(), self.assist.isChecked(),
                                          self.model.currentData() or "")

    def _usage(self):
        if not QDesktopServices.openUrl(QUrl(USAGE_URL)):
            self.message.setText("无法打开浏览器，请访问 " + USAGE_URL)
            self.message.show()
            self.scroll.verticalScrollBar().setValue(0)

    def _cancel(self):
        if self._busy:
            self._busy = False
            self.cancel_btn.setEnabled(False)
            self.cancel_requested.emit()

    def done(self, result):
        self._cancel()
        super().done(result)


# OpenAI sign-in mark, bundled for offline display.
# https://developers.openai.com/assets/siwc/chatgpt-logo-white.svg
_CHATGPT_LOGO = b"""<svg width="42" height="42" viewBox="0 0 21 21" fill="none" xmlns="http://www.w3.org/2000/svg">
<path d="M11.8102 19.1625C11.2327 19.1625 10.6841 19.0528 10.1643 18.8334C9.64459 18.6139
9.18259 18.3078 8.77834 17.9151C8.33944 18.0653 7.88322 18.1404 7.40967 18.1404C6.63582 18.1404
5.91972 17.9498 5.26137 17.5686C4.60302 17.1875 4.07172 16.6677 3.66747 16.0094C3.27477 15.351
3.07842 14.6176 3.07842 13.8091C3.07842 13.4742 3.12462 13.1103 3.21702 12.7176C2.75502 12.2903
2.39697 11.7994 2.14287 11.245C1.88877 10.679 1.76172 10.09 1.76172 9.47785C1.76172 8.85415
1.89454 8.25355 2.16019 7.67605C2.42584 7.09855 2.79544 6.6019 3.26899 6.1861C3.75409 5.75875
4.31427 5.46422 4.94952 5.30252C5.07657 4.64417 5.34222 4.05512 5.74647 3.53537C6.16227 3.00407
6.67047 2.58827 7.27107 2.28797C7.87167 1.98767 8.51269 1.83752 9.19414 1.83752C9.77164 1.83752
10.3203 1.94725 10.84 2.1667C11.3598 2.38615 11.8218 2.69222 12.226 3.08492C12.6649 2.93477
13.1211 2.8597 13.5947 2.8597C14.3685 2.8597 15.0846 3.05027 15.743 3.43142C16.4013 3.81257
16.9269 4.33232 17.3196 4.99067C17.7238 5.64902 17.9259 6.38245 17.9259 7.19095C17.9259 7.5259
17.8797 7.88973 17.7873 8.28242C18.2493 8.70977 18.6074 9.20643 18.8615 9.77238C19.1156 10.3268
19.2426 10.91 19.2426 11.5222C19.2426 12.1459 19.1098 12.7465 18.8442 13.324C18.5785 13.9015
18.2031 14.4039 17.718 14.8313C17.2445 15.2471 16.6901 15.5358 16.0548 15.6975C15.9278 16.3559
15.6564 16.9449 15.2406 17.4647C14.8363 17.996 14.3339 18.4118 13.7333 18.7121C13.1327 19.0124
12.4917 19.1625 11.8102 19.1625ZM7.53094 16.9969C8.10844 16.9969 8.61087 16.8756 9.03822
16.6331L12.2953 14.762C12.4108 14.6811 12.4686 14.5714 12.4686 14.4328V12.9429L8.27592
15.351C8.02182 15.5012 7.76772 15.5012 7.51362 15.351L4.23919 13.4626C4.23919 13.4973 4.23342
13.5377 4.22187 13.5839C4.22187 13.6301 4.22187 13.6994 4.22187 13.7918C4.22187 14.3808 4.36047
14.9237 4.63767 15.4203C4.92642 15.9054 5.32489 16.2866 5.83309 16.5638C6.34129 16.8525 6.90724
16.9969 7.53094 16.9969ZM7.70419 14.1729C7.77349 14.2076 7.83702 14.2249 7.89477
14.2249C7.95252 14.2249 8.01027 14.2076 8.06802 14.1729L9.36739 13.4279L5.19207 11.0024C4.93797
10.8523 4.81092 10.6271 4.81092 10.3268V6.56725C4.23342 6.82135 3.77142 7.21405 3.42492
7.74535C3.07842 8.2651 2.90517 8.8426 2.90517 9.47785C2.90517 10.0438 3.04954 10.5866 3.33829
11.1064C3.62704 11.6261 4.00242 12.0189 4.46442 12.2845L7.70419 14.1729ZM11.8102
18.0191C12.4224 18.0191 12.9768 17.8805 13.4734 17.6033C13.9701 17.3261 14.3628 16.9449 14.6515
16.4598C14.9403 15.9747 15.0846 15.4319 15.0846 14.8313V11.0891C15.0846 10.9505 15.0269 10.8465
14.9114 10.7772L13.5947 10.0149V14.8486C13.5947 15.1489 13.4676 15.3741 13.2135 15.5243L9.93912
17.4127C10.5051 17.817 11.1288 18.0191 11.8102 18.0191ZM12.4686 11.6781V9.32192L10.5108
8.21312L8.53579 9.32192V11.6781L10.5108 12.7869L12.4686 11.6781ZM7.40967 6.15145C7.40967
5.85115 7.53672 5.62592 7.79082 5.47577L11.0652 3.58735C10.4993 3.1831 9.87559 2.98097 9.19414
2.98097C8.58199 2.98097 8.02759 3.11957 7.53094 3.39677C7.03429 3.67397 6.64159 4.05512 6.35284
4.54022C6.07564 5.02532 5.93704 5.56817 5.93704 6.16878V9.89365C5.93704 10.0323 5.99479 10.142
6.11029 10.2228L7.40967 10.9851V6.15145ZM16.2108 14.4328C16.7883 14.1787 17.2445 13.786 17.5794
13.2547C17.9259 12.7234 18.0992 12.1459 18.0992 11.5222C18.0992 10.9562 17.9548 10.4134 17.6661
9.89365C17.3773 9.3739 17.0019 8.9812 16.5399 8.71555L13.3002 6.84445C13.2309 6.79825 13.1673
6.78092 13.1096 6.79248C13.0518 6.79248 12.9941 6.8098 12.9363 6.84445L11.637 7.5721L15.8296
10.0149C15.9567 10.0842 16.0491 10.1766 16.1068 10.2921C16.1761 10.3961 16.2108 10.5231 16.2108
10.6733V14.4328ZM12.7284 5.6317C12.9825 5.47 13.2366 5.47 13.4907 5.6317L16.7825
7.55477C16.7825 7.47393 16.7825 7.36997 16.7825 7.24292C16.7825 6.68852 16.6439 6.163 16.3667
5.66635C16.101 5.15815 15.7141 4.7539 15.2059 4.4536C14.7093 4.1533 14.1318 4.00315 13.4734
4.00315C12.8959 4.00315 12.3935 4.12442 11.9661 4.36697L8.70904 6.23808C8.59354 6.31892 8.53579
6.42865 8.53579 6.56725V8.0572L12.7284 5.6317Z" fill="white"/>
</svg>"""
