"""Bind the user-initiated ChatGPT connection to the single language worker."""
import os
from threading import Event

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QMessageBox

from .account import Account, MESSAGES
from .plan_api import PlanError
from .plan_dialog import PlanDialog


def open_sign_in(url):
    if not url.startswith("https://auth.openai.com/api/accounts/authorize?"):
        return False
    os.startfile(url)
    return True


class PlanSettings(QObject):
    finished = Signal()

    def __init__(self, window, language):
        super().__init__(window)
        self.language = language
        self.account = Account()
        self.button = window.plan_btn
        self.dialog = PlanDialog(window)
        self.task = ""
        self.cancel = Event()
        self.closed = False
        self.button.clicked.connect(self.open)
        self.dialog.connect_requested.connect(lambda: self.begin("connect"))
        self.dialog.disconnect_requested.connect(lambda: self.begin("disconnect"))
        self.dialog.retry_requested.connect(lambda: self.begin("retry"))
        self.dialog.cancel_requested.connect(self.cancel_login)
        self.dialog.preferences_changed.connect(self.preferences)
        self.finished.connect(self.end)
        self.render()

    def render(self):
        p = self.account.profile
        self.button.setText("ChatGPT 设置" if p.signed_in else "连接 ChatGPT")
        email = (p.session.email or "ChatGPT 账号") if p.signed_in else ""
        busy = {"connect": "请在系统浏览器中登录并授权。等待时间最多 3 分钟。",
                "retry": "正在获取账号可用模型…", "disconnect": "正在断开连接…"}
        self.dialog.render(email=email, enabled=p.enabled and p.paused not in
                           ("expired", "denied", "invalid", "storage"),
                           models=list(p.models), model=p.model, dictation=p.dictation, assist=p.assist,
                           busy=bool(self.task), limited=p.paused == "limit",
                           message=busy.get(self.task, self.account.message))
        if self.task == "disconnect":
            self.dialog.cancel_btn.hide()

    def open(self):
        self.render()
        self.dialog.open()

    def begin(self, action):
        if self.task or self.closed:
            return
        self.task = action
        self.cancel = Event()
        self.render()
        self.language.submit(self.run, action, self.cancel)

    def run(self, action, cancel):
        try:
            self.account.manage(action, cancel, open_sign_in)
        except Exception:
            # OAuth responses, exception text and browser URLs are never UI messages.
            self.account.message = MESSAGES["storage" if action == "disconnect" else "unavailable"]
        finally:
            if not self.closed:
                self.finished.emit()

    def end(self):
        if self.closed:
            return
        self.task = ""
        self.render()
        p = self.account.profile
        if p.enabled and not p.welcomed and not p.paused and p.models and self.dialog.isVisible():
            self.welcome()
            try:
                self.account.commit(welcomed=True)
            except PlanError:
                self.render()

    def welcome(self):
        QMessageBox.information(
            self.dialog, "已连接 ChatGPT 订阅",
            "开启的功能将向 OpenAI 发送本次转写文字，语音协作还会发送选区。飞书直写可发送标题、前后文和指定的参考片段。录音留在电脑上。\n\n"
            "请求使用 ChatGPT 订阅额度。可点「管理用量」设置上限。若不希望使用额外点数，"
            "请在 ChatGPT 设置中关闭允许应用使用点数的选项。")

    def preferences(self, dictation, assist, model):
        p = self.account.profile
        if self.task or not p.enabled or (model and model not in dict(p.models)):
            return
        try:
            changes = {"paused": ""} if p.paused == "model" and model != p.model else {}
            self.account.commit(dictation=dictation, assist=assist, model=model, **changes)
            self.account.message = MESSAGES.get(self.account.profile.paused, "")
        except PlanError:
            pass
        self.render()

    def cancel_login(self):
        if self.task != "disconnect":
            self.cancel.set()

    def close(self):
        self.closed = True
        self.cancel_login()
        self.dialog.close()
