"""Windows tray app. Use python -m voice_input."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
from dataclasses import replace
import os
from pathlib import Path
import sys
from threading import Event
import time

from PySide6.QtCore import QMimeData, QTimer, QSettings, Signal, QObject, Qt
from PySide6.QtGui import QIcon
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QSystemTrayIcon, QMenu, QMessageBox, QDialog, QVBoxLayout

from .audio import Capture, inputs, mono16k, MAX_SECONDS
from .audio_cache import AudioCache
from .assist import generate, Preview, OutputError
from .diagnostics import Trace, cleanup as clean_traces, target_code
from .document_voice import Request, undo_requested
from .document_job import DocumentJob
from . import rich_document, tables
from .assist_target import AssistTarget
from .assist_preview import AssistPreview
from .hotkeys import Hotkeys
from .plan_api import PlanError
from .plan_settings import PlanSettings
from .plan_text import F8_TIMEOUT, fallback_message, PlanWriter, correct, safe_dictation
from .polish import POLISH_TIMEOUT, polish_text, safe_to_paste
from .rewrite import (Writer, automatic_safe as same_wording, basic_cleanup,
                      dictation_paste_text, _aligned_punctuation)
from .speech import SpeechEngine
from .win_target import DictationTarget, _keys_up
from .widgets import Banner, Window, STYLE, logo, button, label, row

MODELS = Path(os.environ.get("DAYANGVOICE_MODELS", r"D:\DayangVoice\models"))


class Controller(QObject):
    progress = Signal(int, str)
    done = Signal(int, str, str, str, object, str, str)
    assisted = Signal(int, object, str, bool)
    native_done = Signal(int, object)
    cache_result = Signal(int, str, bool)
    previewed = Signal(int, str)
    ready = Signal(bool)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.window = w = Window()
        self.banner = Banner()
        self.settings = QSettings(str(Path(os.environ["LOCALAPPDATA"]) / "DayangVoice" /
                                      "options.ini"), QSettings.IniFormat)
        self.tray = QSystemTrayIcon(QIcon(logo()), self)
        self.tray.setToolTip("声笺 v0.7.0 · 语音输入")
        self.menu = QMenu(w)
        self.menu.addAction("打开声笺", w.open_panel)
        self.menu.addAction("开始或结束录音", self.toggle)
        self.menu.addAction("取消本次", self.cancel)
        self.menu.addSeparator()
        self.menu.addAction("退出声笺", app.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(self.activate)
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray.show()
        else:
            w.can_hide = False
            w.hide_btn.hide()
        self.keys = Hotkeys(app, self.toggle, None, self.cancel)
        self.speech = self.writer = self.capture = self.target = None
        self.state = "loading"
        self.collab = False
        self.polishing = False
        self.job = self.last_change = self.end_request = None
        self.trace = None
        self.preview_note = ""
        self.review = AssistPreview()
        self.review.apply_requested.connect(self.apply_review)
        self.review.reselect_requested.connect(self.reselect_review)
        self.review.copy_requested.connect(self.copy_review)
        self.review.dismiss_requested.connect(self.dismiss_review)
        self.selection = self.spoken = ""
        self.result = None
        self.draft_rows = ()
        self.rich_text = ""
        self.checking = None
        self.apply_allowed = False
        self.serial = 0
        self.source = self.draft = ""
        self.previous = None
        self.suggestion = ""
        self.pending = False
        self.stage_started = None
        self.alive = True
        self.shutdown = Event()
        self.language = ThreadPoolExecutor(max_workers=1, thread_name_prefix="writer")
        self.plan = PlanSettings(w, self.language)
        self.remote = False
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech")
        # All mutations use one queue so that clearing also covers any just-finished
        # recording. Cache failures must not block the microphone or a paste.
        self.audio_cache = AudioCache()
        self.storage = ThreadPoolExecutor(max_workers=1, thread_name_prefix="audio-cache")
        self.clearing = False
        self.cache_result.connect(self.cache_finished)
        self.cache_timer = QTimer(self)
        self.cache_timer.timeout.connect(self.prune_cache)
        self.cache_timer.start(5 * 60 * 1000)
        self.prune_cache()
        self.warming = None
        self.last_used = time.monotonic()
        self.hotkey_label = self.keys.record_key or "点击左侧按钮"
        w.auto.setChecked(self.settings.value("auto", True, bool))
        w.smart.setChecked(self.settings.value("smart", True, bool))
        w.cache.setChecked(self.settings.value("cache", True, bool))
        idx = w.assist_key.findData(self.settings.value("assist_key", "F8"))
        w.assist_key.setCurrentIndex(max(0, idx))
        # Never steal a custom F7 binding from an earlier installation.
        key = self.settings.value("polish_key", "F7")
        if key == w.assist_key.currentData():
            key = ""
        w.polish_key.setCurrentIndex(w.polish_key.findData(key))
        w.native.setChecked(self.settings.value("native", True, bool))
        w.native.toggled.connect(self.save)
        self.configure_assist()
        self.configure_polish()
        w.assist_key.currentIndexChanged.connect(self.configure_assist)
        w.polish_key.currentIndexChanged.connect(self.configure_polish)
        self.describe_mode()
        self.load_devices()
        w.devices.currentIndexChanged.connect(self.save)
        w.auto.toggled.connect(self.save)
        w.smart.toggled.connect(self.save)
        w.cache.toggled.connect(self.save)
        w.purge.clicked.connect(self.purge_cache)
        w.hero.record.clicked.connect(self.toggle)
        w.exit_btn.clicked.connect(app.quit)
        w.copy.clicked.connect(self.copy)
        w.clear.clicked.connect(self.clear)
        w.polish.clicked.connect(self.polish)
        w.draft.clicked.connect(lambda: self.tab(False))
        w.source.clicked.connect(lambda: self.tab(True))
        w.editor.textChanged.connect(self.edited)
        self.banner.action.connect(self.banner_action)
        self.progress.connect(self.stage)
        self.done.connect(self.finish)
        self.assisted.connect(self.show_review)
        self.native_done.connect(self.finish_native)
        self.previewed.connect(self.show_preview)
        self.ready.connect(self.loaded)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.tick)
        self.timer.start(70)
        self.set_controls()
        self.worker.submit(self.load_speech)
        self.app.aboutToQuit.connect(self.close)

    def configure_assist(self, index=None):
        key, ok = self.bind_mode(False, index)
        self.window.assist_info.setText(
            ("再按执行 · 可撤回" if self.window.native.isChecked() else "再按预览 · 确认粘贴") if ok and key else
            "协作快捷键已关闭" if not key else f"{key} 未就绪，请换一个键")

    def configure_polish(self, index=None):
        key, ok = self.bind_mode(True, index)
        self.window.polish_info.setText(
            "整理为一段，保留原意和语气" if ok and key else
            "润色快捷键已关闭" if not key else f"{key} 未就绪，请换一个键")

    def bind_mode(self, polish, index):
        w = self.window
        combo, other = (w.polish_key, w.assist_key) if polish else (w.assist_key, w.polish_key)
        name = "polish_key" if polish else "assist_key"
        key = combo.currentData() or ""
        if key and key == other.currentData():
            key = getattr(self.keys, name)
            combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(key))
            combo.blockSignals(False)
        ok = (self.keys.set_polish(key, self.toggle_polish) if polish
              else self.keys.set_assist(key, self.toggle_assist))
        for i in range(other.count()):
            other.model().item(i).setEnabled(not key or other.itemData(i) != key)
        if index is not None:
            self.settings.setValue(name, key)
            self.settings.sync()
        return key, ok

    def save(self):
        self.settings.setValue("native", self.window.native.isChecked())
        if self.sender() == self.window.native:
            self.configure_assist()
        self.settings.setValue("smart", self.window.smart.isChecked())
        self.settings.setValue("auto", self.window.auto.isChecked())
        self.settings.setValue("cache", self.window.cache.isChecked())
        if self.window.devices.currentData() is not None:
            self.settings.setValue("mic", self.window.devices.currentText())
        self.settings.sync()
        if self.state == "idle":
            self.describe_mode()

    def prune_cache(self):
        if self.alive:
            self.storage.submit(self.cache_task, self.serial, "prune")

    def cache_task(self, serial, action, *args):
        try:
            if action == "save":
                self.audio_cache.save(*args)
            elif action == "clear":
                self.audio_cache.clear()
                if clean_traces(clear=True) is None:
                    raise OSError
            else:
                self.audio_cache.prune()
                clean_traces()
        except Exception:
            ok = False
        else:
            ok = True
        if self.alive:
            self.cache_result.emit(serial, action, ok)

    def cache_finished(self, serial, action, ok):
        if not self.alive:
            return
        w = self.window
        if action == "clear":
            self.clearing = False
            self.set_controls()
            w.info.setText("已清除本机缓存" if ok else "清除未完成，请重试")
        elif action == "save" and serial == self.serial and self.state == "idle":
            if not self.clearing and not w.info.text().startswith("已编辑"):
                w.info.setText(w.info.text() + ("  ·  已缓存" if ok else "  ·  缓存失败"))
        elif action == "prune" and not ok:
            w.note.setText("过期缓存清理失败，请检查本机目录或重试清除缓存。")

    def purge_cache(self):
        if self.state not in ("idle", "failed") or self.clearing:
            return
        self.clearing = True
        self.set_controls()
        answer = QMessageBox.question(
            self.window, "清除本机缓存", "删除已缓存的录音、识别原文、成稿和流程诊断记录？\n"
            "窗口里的文字会保留。此操作无法撤销。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            self.window.info.setText("正在清除缓存")
            self.storage.submit(self.cache_task, self.serial, "clear")
        else:
            self.clearing = False
            self.set_controls()

    def save_recording(self, serial, samples, mode):
        if (samples is not None and self.alive and self.serial == serial
                and not self.bad_audio and self.cache_enabled and self.source.strip()):
            self.storage.submit(self.cache_task, serial, "save", samples,
                                self.source, self.draft, mode)

    def describe_mode(self):
        w = self.window
        auto = w.auto.isChecked() and bool(self.keys.record_key)
        end = "再按一次结束并粘贴" if auto else "再按一次生成成稿"
        self.instructions = (f"{self.hotkey_label} 开始　·　{end}" if self.keys.record_key
                             else "右 Alt 未就绪，点击左侧按钮录音后复制")
        self.tip = ("听写和润色会粘贴到成稿时的光标处，替换选中文字和剪贴板内容。"
                    if auto else "结束后成稿留在声笺。点「复制文字」后回到文档粘贴。")
        w.note.setText(self.tip)
        w.hero.key.setText(self.instructions)

    def load_devices(self):
        combo = self.window.devices
        combo.blockSignals(True)
        combo.clear()
        try:
            for device, label in inputs():
                combo.addItem(label, device)
        except Exception:
            pass
        if not combo.count():
            combo.addItem("未检测到麦克风，点击录音重试", None)
        combo.setCurrentIndex(max(0, combo.findText(self.settings.value("mic", ""))))
        combo.blockSignals(False)

    def activate(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self.state not in ("recording", "working", "delivering"):
                self.banner.hide()
            self.window.open_panel()

    def load_speech(self):
        try:
            self.speech = SpeechEngine(MODELS / "speech")
        except Exception:
            self.speech = None
        self.ready.emit(self.speech is not None)

    def loaded(self, ok):
        self.state = "idle" if ok else "failed"
        if ok:
            self.window.hero.status.setText("随时开口")
        else:
            self.window.hero.status.setText("语音模型未就绪")
            self.window.hero.key.setText("检查 D 盘模型文件后，点击左侧按钮重试")
        self.set_controls()

    def set_controls(self):
        w = self.window
        idle = self.state == "idle" and not self.clearing
        recording = self.state == "recording"
        w.hero.record.recording = w.hero.recording = recording
        w.hero.record.setEnabled(idle or recording or self.state == "failed")
        w.hero.record.update()
        w.hero.update()
        w.plan_btn.setEnabled(self.state in ("idle", "failed") and not self.clearing)
        for item in (w.smart, w.auto, w.devices, w.assist_key, w.polish_key, w.native):
            item.setEnabled(idle)
        for item in (w.cache, w.purge):
            item.setEnabled(self.state in ("idle", "failed") and not self.clearing)
        w.editor.setReadOnly(not idle or w.source.isChecked())
        w.source.setEnabled(idle and bool(self.source))
        w.draft.setEnabled(idle)
        w.copy.setEnabled(idle and bool(w.editor.toPlainText().strip()))
        w.clear.setEnabled(idle and bool(self.source or self.draft))
        w.polish.setText("返回成稿" if self.previous is not None else "GPT 校对稿" if self.suggestion else "精简成文")
        w.polish.setToolTip("查看校对前的成稿" if self.previous is not None else
                            "查看未自动粘贴的 ChatGPT 措辞建议" if self.suggestion else
                            "使用本机 AI 精简成稿。仅供核对，不会自动插入。")
        w.polish.setEnabled(idle and not w.source.isChecked()
                            and (self.previous is not None or bool(self.draft.strip())))
        self.tray.setIcon(QIcon(logo(active=recording)))

    def banner_action(self):
        if self.state == "retry":
            self.retry_f8()
            return
        if self.state == "locating" and self.end_request:
            request, self.end_request = self.end_request, None
            self.begin_native(replace(request, spoken="在文末，" + request.spoken))
            return
        if self.state == "idle" and self.banner.link.text() == "撤回" and self.last_change:
            self.serial += 1
            self.collab = True
            self.spoken = "撤回"
            self.trace = Trace()
            self.preview_note = ""
            try:
                self.target = AssistTarget(owner_hwnd=int(self.window.winId()), direct=True)
            except OSError:
                self.reset()
                self.notice("没有撤回", "请回原文档按 F8 说「撤回刚才的修改」。")
                return
            self.state = "working"
            self.set_controls()
            self.keys.set_cancel(True)
            self.stage(self.serial, "正在核对撤回位置")
            self.await_undo(self.serial, time.monotonic() + 1)
            return
        if self.state == "idle" and self.banner.link.text() == "复制成稿":
            if self.draft.strip():
                self.copy_text(self.draft)
                if self.app.clipboard().ownsClipboard():
                    self.notice("仅复制到剪贴板", "尚未粘贴，请在目标位置按 Ctrl + V。", 3600)
                else:
                    self.offer_copy("复制未确认")
            return
        if self.state in ("recording", "working", "delivering"):
            self.cancel()
        else:
            self.banner.hide()
            self.window.open_panel()

    def edited(self):
        w = self.window
        if not w.source.isChecked():
            self.suggestion = ""
            self.draft_rows = ()
            self.rich_text = ""
            self.draft = w.editor.toPlainText()
            self.pending = bool(self.draft.strip())
            w.info.setText(f"已编辑  ·  {len(self.draft)} 字")
            self.set_controls()

    def tab(self, source):
        w = self.window
        w.draft.setChecked(not source)
        w.source.setChecked(source)
        w.editor.blockSignals(True)
        w.editor.setPlainText(self.source if source else self.draft)
        w.editor.blockSignals(False)
        self.set_controls()

    def clear(self):
        self.suggestion = ""
        self.draft_rows = ()
        self.rich_text = ""
        self.previous = None
        self.source = self.draft = ""
        self.pending = False
        self.tab(False)
        self.window.info.setText("音频留在本机")
        self.window.note.setText(self.tip)
        self.banner.hide()

    def polish(self):
        if self.state != "idle":
            return
        if self.draft_rows:
            self.notice("表格已生成", "可直接复制表格，或在成稿中编辑 Markdown 源码。")
            return
        if self.previous is not None:
            self.draft, self.pending = self.previous
            self.previous = None
            self.tab(False)
            self.window.info.setText(f"已撤回  ·  {len(self.draft)} 字")
            self.window.note.setText(self.tip)
            return
        if self.suggestion:
            self.previous = self.draft, self.pending
            self.draft, self.pending = self.suggestion, True
            self.tab(False)
            self.window.info.setText("ChatGPT 校对建议 · 未写入")
            self.window.note.setText("此稿含措辞变化，请核对原文。查看不会修改已粘贴的内容。")
            return
        if len(self.draft) > 1100:
            self.notice("文字过长", "精简成文单次最多支持 1100 字。")
            return
        self.serial += 1
        self.state = "working"
        self.set_controls()
        self.keys.set_cancel(True)
        self.window.hero.key.setText("只生成预览，不会自动写入")
        self.stage(self.serial, "正在精简成文")
        if self.warming is None or self.warming.done():
            self.warming = self.language.submit(self.warm)
        self.worker.submit(self.create_preview, self.serial, self.draft, self.warming)

    def create_preview(self, serial, text, warming):
        result = ""
        try:
            model = warming.result(timeout=18)
            if serial == self.serial:
                result = self.language.submit(model.preview, text).result()
        except Exception:
            pass
        self.previewed.emit(serial, result)

    def show_preview(self, serial, text):
        if serial != self.serial or self.state != "working" or not self.alive:
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        self.reset()
        self.banner.hide()
        if not text or text == self.draft:
            self.window.note.setText("没有得到可用的精简结果，已保留原稿。")
            return
        self.previous = self.draft, self.pending
        self.draft = text
        self.pending = True
        self.tab(False)
        self.window.info.setText(f"精简稿  ·  {len(text)} 字")
        self.window.note.setText("请核对数字、否定和语气。确认后点「复制文字」再粘贴。")

    def copy_text(self, text):
        if self.draft_rows and text == tables.markdown(self.draft_rows):
            data = QMimeData()
            data.setHtml(tables.html_table(self.draft_rows))
            data.setText(tables.tsv(self.draft_rows))
            self.app.clipboard().setMimeData(data)
        elif self.rich_text and text == self.rich_text:
            data = QMimeData()
            data.setHtml(rich_document.render(text))
            data.setText(text)
            self.app.clipboard().setMimeData(data)
        else:
            self.app.clipboard().setText(text)

    def copy(self):
        text = self.window.editor.toPlainText()
        if text.strip():
            self.copy_text(text)
            self.window.info.setText("仅复制到剪贴板，尚未粘贴" if self.app.clipboard().ownsClipboard()
                                     else "复制未确认，请重试")

    def notice(self, title, message, delay=5000):
        self.window.note.setText(message)
        self.banner.notify(title, message, timeout=delay)

    def toggle_assist(self):
        self.toggle(True)

    def toggle_polish(self):
        self.toggle(polish=True)

    def toggle(self, assist=False, *, polish=False):
        # Qt buttons and QAction can emit a checked=False argument.
        if self.clearing or self.plan.task or self.plan.dialog.isVisible():
            return
        if self.state in ("locating", "retry"):
            self.reset()
        if self.state == "review":
            self.dismiss_review()
        if self.state == "recording":
            if ((self.collab, self.polishing) == (assist, polish)
                    or self.sender() == self.window.hero.record):
                self.stop_capture()
        elif self.state == "idle":
            self.start(assist, polish=polish)
        elif self.state == "failed":
            self.state = "loading"
            self.set_controls()
            self.worker.submit(self.load_speech)
        elif self.state == "loading":
            self.notice("正在准备本地模型", "请稍等，准备好后再开始说话。", 1800)

    def warm(self):
        if self.writer is None or not self.writer.available:
            if self.writer is not None:
                self.writer.close()
            self.writer = Writer(MODELS / "writer", stop_event=self.shutdown)
        return self.writer

    def start(self, assist=False, *, polish=False):
        self.serial += 1
        self.pending = False
        w = self.window
        if w.devices.currentData() is None:
            self.load_devices()
        if w.devices.currentData() is None:
            self.notice("未检测到麦克风", "请接入麦克风后重新打开声笺。")
            return
        self.collab = assist
        self.polishing = polish
        self.trace = None
        self.preview_note = ""
        self.direct = assist and w.native.isChecked()
        self.smart = self.collab or self.polishing or w.smart.isChecked()
        self.remote = self.smart and self.plan.account.profile.uses(assist)
        # F8 selections and generated replies must never enter the speech cache.
        self.cache_enabled = w.cache.isChecked() and not self.collab
        # Only F8 binds a document or selection to the first tap. Dictation
        # chooses the foreground app at the moment it actually sends Ctrl+V.
        if self.collab:
            try:
                self.target = AssistTarget(owner_hwnd=int(w.winId()), direct=self.direct)
            except OSError:
                self.target = None
        self.capture = Capture()
        try:
            self.capture.start(w.devices.currentData())
        except Exception:
            self.reset()
            self.notice("无法打开麦克风", "请检查 Windows 录音权限，或在声笺切换麦克风。")
            return
        self.state = "recording"
        self.last_used = self.started = time.monotonic()
        self.auto_stop = False
        self.set_controls()
        self.can_escape = self.keys.set_cancel(True)
        if self.remote or (self.polishing and self.plan.account.profile.wants(False)):
            self.warming = None
        elif self.smart and (self.warming is None or self.warming.done()):
            self.warming = self.language.submit(self.warm)
        label = self.keys.assist_key if self.collab else self.keys.polish_key if self.polishing else self.hotkey_label
        self.window.hero.key.setText(label + " 结束　·　最长 3 分钟")
        self.window.note.setText("成功后，录音、原文与成稿将在本机加密缓存 3 天。"
                                 if self.cache_enabled else "本次音频仅在内存中处理，不留录音缓存。")
        self.banner.notify("正在聆听", self.recording_tip(), "取消", recording=True)
        self.show_meter()

    def recording_tip(self):
        if self.polishing:
            engine = ("ChatGPT 订阅" if self.remote else "订阅待恢复"
                      if self.plan.account.profile.wants(False) else "本机润色")
            return f"{self.keys.polish_key} 结束 · {engine}" + (" · Esc 取消" if self.can_escape else "")
        if self.remote:
            key = self.keys.assist_key if self.collab else self.hotkey_label
            return key + " 结束 · ChatGPT 订阅" + (" · Esc 取消" if self.can_escape else "")
        if self.collab:
            return self.keys.assist_key + (" 执行 · 不缓存" if self.direct else " 预览 · 不缓存") + (" · Esc 取消" if self.can_escape else "")
        return (self.hotkey_label + " 结束" + (" · Esc 取消" if self.can_escape else "")
                + (" · 缓存 3 天" if self.cache_enabled else " · 不缓存"))

    def show_meter(self):
        t = int(time.monotonic() - self.started)
        title = ("文档协作" if self.collab else "口述润色" if self.polishing else "正在聆听") + f"　{t // 60:02d}:{t % 60:02d}"
        self.window.hero.status.setText(title)
        frame = self.capture.waveform()
        self.window.hero.feed(frame)
        self.banner.feed(frame, title)

    def tick(self):
        if self.checking is not None:
            self.finish_reselect()
        if self.target is not None:
            self.target.poll()
            if self.state == "review" and self.apply_allowed and not self.valid_review():
                self.apply_allowed = False
                self.review.block_apply(self.target.reason, self.can_reselect())
        if self.state == "recording":
            self.show_meter()
            if self.capture.full.is_set() or time.monotonic() - self.started >= MAX_SECONDS:
                self.auto_stop = True
                self.stop_capture()
            elif not self.recording_active():
                self.interrupted()
        elif self.state == "working" and self.stage_started is not None:
            self.banner.elapsed.setText(f"{time.monotonic() - self.stage_started:.1f} 秒")
        if self.state == "idle" and self.writer and time.monotonic() - self.last_used > 300:
            writer, self.writer = self.writer, None
            self.language.submit(writer.close)

    def recording_active(self):
        try:
            return self.capture.stream.active
        except Exception:
            return False

    def interrupted(self):
        self.cancel()
        self.notice("录音中断", "设备可能已断开，请检查麦克风后再试。")

    def stop_capture(self):
        self.auto_stop = self.auto_stop or self.capture.full.is_set()
        if not self.auto_stop and not self.recording_active():
            self.interrupted()
            return
        self.state = "working"
        self.set_controls()
        self.window.hero.key.setText("本机转写　·　请稍候")
        self.stage(self.serial, "正在转写")
        try:
            audio = self.capture.stop()
        except Exception:
            self.reset()
            self.notice("录音中断", "未生成文字，请检查麦克风。")
            return
        self.bad_audio = self.capture.overflow or self.auto_stop
        self.worker.submit(self.process, self.serial, audio, self.capture.rate,
                           self.smart and not self.collab, self.bad_audio, self.polishing)

    def stage(self, serial, text):
        if self.serial != serial or self.state != "working":
            return
        if self.stage_started is None:
            self.stage_started = time.monotonic()
            self.banner.elapsed.setText("0.0 秒")
        self.window.hero.status.setText(text)
        if self.job is not None and self.job.sent:
            self.keys.set_cancel(False)
            self.banner.notify(text, "正在提交本次操作，请稍候。", "", working=True)
            return
        if self.polishing and self.remote and "ChatGPT" in text:
            end = "成稿后粘贴" if self.window.auto.isChecked() else "只留稿"
            hint = f"最多 {POLISH_TIMEOUT} 秒 · {end} · 可取消"
        elif self.collab and self.remote and "ChatGPT" in text:
            hint = f"订阅生成最多 {F8_TIMEOUT} 秒 · 可取消"
        elif self.job is not None or (self.collab and self.direct):
            hint = "仅本页 · 提交前可取消"
        elif self.collab:
            hint = "本机处理，确认前不写入"
        elif self.window.auto.isChecked():
            hint = "成稿后按一段粘贴到当前输入位置"
        else:
            hint = "只生成成稿，完成后可复制"
        self.banner.notify(text, hint, "取消", working=True)

    def cancelled(self, serial):
        return not self.alive or serial != self.serial or self.keys.cancel_pending

    def local_writer(self):
        # Always called on the language queue, after any queued warmup.
        return self.warming.result() if self.warming is not None else self.warm()

    def dictation(self, serial, raw):
        cancelled = lambda: self.cancelled(serial)
        if cancelled():
            return raw, "原样转写", "", ""
        fallback = ""
        if self.remote:
            self.progress.emit(serial, "ChatGPT 正在校对")
            try:
                text = correct(self.plan.account, raw, cancelled)
                if safe_dictation(raw, text):
                    return text, "ChatGPT 校对", "", ""
                base = basic_cleanup(raw) or raw
                draft = _aligned_punctuation(base, text) or base
                return draft, "规则整理", "校对改动较大", text
            except PlanError as exc:
                fallback = fallback_message(exc.code)
            except Exception:
                fallback = fallback_message("unavailable")
        elif self.plan.account.profile.wants(False):
            fallback = fallback_message(self.plan.account.profile.paused)
        if cancelled():
            return raw, "原样转写", "", ""
        self.progress.emit(serial, "改用本机整理" if fallback else "正在整理断句")
        try:
            writer = self.local_writer()
            draft = writer.rewrite(raw)
            return draft, "AI 断句" if writer.used_ai else "规则整理", fallback, ""
        except Exception:
            return basic_cleanup(raw) or raw, "规则整理", fallback, ""

    def spoken_polish(self, serial, raw):
        cancelled = lambda: self.cancelled(serial)
        if cancelled():
            raise PlanError("cancelled")
        account = self.plan.account
        if not self.remote and account.profile.wants(False):
            raise PlanError(account.profile.paused or "model")
        mode = "ChatGPT 润色" if self.remote else "本机润色"
        self.progress.emit(serial, "ChatGPT 正在润色" if self.remote else "正在本机润色")
        text = polish_text(raw, account=account if self.remote else None,
                           local_writer=self.local_writer, cancel=cancelled)
        if not text or not text.strip():
            raise PlanError("incomplete")
        return text, mode, "", ""

    def process(self, serial, audio, rate, smart, bad_audio, polish=False):
        raw = ""
        if self.serial != serial:
            return
        try:
            samples = mono16k(audio, rate)
            raw = self.speech.transcribe(samples)
            if not raw.strip():
                self.done.emit(serial, "", "", "未听清，请靠近麦克风再说一次。", None, "", "")
                return
            mode = "原样转写"
            draft = raw
            fallback = suggestion = ""
            if smart and not bad_audio and not self.cancelled(serial):
                transform = self.spoken_polish if polish else self.dictation
                draft, mode, fallback, suggestion = self.language.submit(transform, serial, raw).result()
            if self.serial == serial and self.alive:
                self.done.emit(serial, raw, draft or raw, mode,
                               samples if self.cache_enabled and not bad_audio else None, fallback, suggestion)
        except PlanError as exc:
            message = fallback_message(exc.code)
            if polish and not self.remote and not self.plan.account.profile.wants(False):
                message = {"length": "口述过长，请分段录制", "incomplete": "本机润色结果不完整"}.get(
                    exc.code, "本机润色暂不可用")
            self.done.emit(serial, raw, raw, "原样转写", None, message, "")
        except Exception:
            self.done.emit(serial, raw, raw, "原样转写" if raw else "转写失败，请重试或重新启动声笺。", None, "", "")

    def finish(self, serial, raw, draft, mode, samples=None, fallback="", suggestion=""):
        if self.serial != serial or self.state != "working" or not self.alive:
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        if not raw:
            self.reset()
            self.notice("本次没有生成文字", mode)
            return
        if self.collab and not self.bad_audio:
            self.spoken = raw
            self.trace = Trace()
            self.trace.event("capture", size=len(raw))
            self.route_f8(serial, time.monotonic() + .8)
            return
        self.previous, self.suggestion = None, suggestion
        self.draft_rows = ()
        self.rich_text = ""
        self.source, self.draft, self.pending = raw, draft, True
        self.tab(False)
        self.window.info.setText(f"{fallback} · 本机整理" if fallback and not self.polishing
                                 else f"{mode}  ·  {len(draft)} 字")
        if not self.collab and self.cache_enabled:
            self.trace = Trace(dictation=True, polish=self.polishing)
        if self.bad_audio:
            self.log_dictation("draft", "audio")
            self.pending = False
            self.ready_draft("录音达到上限" if self.auto_stop else "录音可能有缺失",
                             "请先查看成稿，确认内容完整后再复制。")
        elif self.polishing and mode not in ("ChatGPT 润色", "本机润色"):
            # A failed transform must never fall through to verbatim dictation.
            self.log_dictation("draft", "unavailable")
            self.ready_draft("润色未完成", (fallback or "未能生成润色稿") + "。已保留原文，未粘贴。")
            return
        elif self.polishing and not safe_to_paste(raw, draft):
            self.log_dictation("draft", "wording")
            self.ready_draft("润色稿待核对", "请核对原意和数字，已留稿，未粘贴。")
        elif not self.window.auto.isChecked():
            self.log_dictation("draft", "disabled")
            self.ready_draft("成稿已就绪", "已关闭自动粘贴，点「查看」可复制文字。")
        elif not self.polishing and not (safe_dictation(raw, draft) if mode == "ChatGPT 校对" else same_wording(raw, draft)):
            self.log_dictation("draft", "wording")
            self.ready_draft("措辞有变化，已留稿", "请先对照原文，确认后再复制。")
        else:
            self.state = "delivering"
            self.banner.notify("正在准备粘贴", "即将粘贴到当前输入位置", "", working=True)
            self.window.hero.status.setText("正在准备粘贴")
            deadline = time.monotonic() + .8
            QTimer.singleShot(0, lambda: self.deliver(serial, samples, mode, fallback, deadline))
            return
        self.save_recording(serial, samples, mode)

    def route_f8(self, serial, deadline):
        if serial != self.serial or not self.alive or self.state != "working" or self.job:
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        target = self.target
        if target:
            target.poll()
            if getattr(target, "pending_check", False) and time.monotonic() < deadline:
                self.stage(serial, "正在核对原光标")
                QTimer.singleShot(50, lambda: self.route_f8(serial, deadline))
                return
        self.selection = target.selected if target else ""
        self.apply_allowed = bool(target and target.verified and target.selected == self.selection)
        if self.direct:
            url = getattr(target, "native_url", None)
            if url and self.apply_allowed:
                self.begin_native(Request(url, target.native_anchor, self.selection,
                                          self.spoken, self.last_change))
                return
            code = target_code(target)
            if undo_requested(self.spoken):
                self.trace.event("failed", code=code)
                self.ready_draft("未撤回", "请回到原飞书文档正文再说一次。")
                return
            reason = {"address": "未确认文档地址", "pending": "原光标核对超时"}.get(code)
            reason = reason or (target.reason if target else "") or "未确认原位置"
            self.preview_note = reason.split("，请复制")[0].rstrip("。") + "，已转预览。"
            # The original native target never touches the clipboard. Only
            # prepare it here, after choosing a manually confirmed preview.
            self.apply_allowed = bool(target and target.arm_preview() and self.apply_allowed)
            self.direct = False
        else:
            code = "disabled"
        # Only create a preview BEFORE a native request. Never auto-paste
        # after an uncertain write, and never replace the captured target.
        self.trace.event("preview", code=code)
        self.stage(serial, "ChatGPT 正在生成预览" if self.remote and
                   (not self.selection or self.apply_allowed) else "正在理解要求，准备预览")
        self.language.submit(self.create_review, serial, self.spoken, self.selection, self.trace)

    def offer_retry(self, message):
        self.state = "retry"
        self.stage_started = None
        title = "ChatGPT 超时" if "超时" in message else "ChatGPT 未完成"
        self.window.hero.status.setText(title)
        self.window.hero.key.setText("20 秒内可重试原口述" + ("，按 Esc 取消" if self.can_escape else ""))
        self.window.note.setText(message + " 可重试，未改用本机模型。")
        self.banner.notify(title, "口述已保留，重试会再次使用订阅额度。", "重试 GPT")
        serial = self.serial
        def expire():
            if self.alive and self.serial == serial and self.state == "retry":
                self.reset()
                self.banner.hide()
                self.window.note.setText(message + " 口述已保留。")
        QTimer.singleShot(20000, expire)

    def retry_f8(self):
        # Reuse only the original, still-watched target. Never re-record or
        # retry a write whose dispatch may already have occurred.
        if self.state != "retry" or (self.job and self.job.sent):
            return
        if self.keys.cancel_pending or not self.plan.account.profile.uses(True):
            self.cancel()
            return
        self.serial += 1
        self.trace = Trace()
        self.trace.event("capture", size=len(self.spoken))
        self.state = "working"
        if self.job:
            self.begin_native(self.job.request)
        else:
            self.trace.event("preview")
            self.stage(self.serial, "ChatGPT 正在重新生成预览")
            self.language.submit(self.create_review, self.serial, self.spoken, self.selection, self.trace)

    def await_undo(self, serial, deadline):
        if self.cancelled(serial) or self.state != "working":
            return
        self.target.poll()
        if self.target.pending_check and time.monotonic() < deadline:
            QTimer.singleShot(50, lambda: self.await_undo(serial, deadline))
            return
        url = self.target.native_url
        if not url:
            self.ready_draft("未撤回", "请回原文档按 F8 说「撤回刚才的修改」。")
            return
        self.begin_native(Request(url, None, "", "撤回", self.last_change))

    def begin_native(self, request):
        self.state = "working"
        serial, target = self.serial, self.target
        def check():
            return (not self.cancelled(serial) and target.verify_native(request.url)
                    and not self.cancelled(serial))
        job = self.job = DocumentJob(request, check, lambda text: self.progress.emit(serial, text), self.trace)
        self.stage(serial, "正在读取飞书正文")
        def writer():
            if self.remote:
                return PlanWriter(self.plan.account, lambda: job.stopped or self.cancelled(serial)), "ChatGPT"
            if self.plan.account.profile.wants(True):
                raise ValueError("订阅暂不可用，请在设置中恢复或明确切换本机。")
            return self.local_writer(), "本机"
        def run():
            outcome = job.run(writer)
            if self.alive and serial == self.serial:
                self.native_done.emit(serial, outcome)
        self.language.submit(run)

    def finish_native(self, serial, outcome):
        if self.serial != serial or not self.alive or self.job is None:
            return
        if outcome.end_option:
            self.end_request = self.job.request
            self.job = None
            self.state = "locating"
            self.window.hero.status.setText("请选择写入位置")
            self.window.note.setText(outcome.error + " Esc 取消。")
            self.banner.notify("光标位置不明确", "只追加到当前文档末尾？Esc 取消", "写到文末")
            return
        if outcome.answer:
            self.job = None
            self.show_review(serial, Preview("answer", outcome.text, False, origin=outcome.origin), "")
            return
        if outcome.undone:
            self.last_change = None
            self.pending = False
            self.reset()
            self.window.info.setText("上次飞书操作已撤回")
            self.notice("已撤回", "仅撤回上一次协作，已核对原文档。")
            return
        self.source, self.draft = self.spoken, outcome.text or self.spoken
        self.draft_rows, self.rich_text = (), ""
        self.suggestion, self.previous = "", None
        self.pending = not outcome.change
        self.tab(False)
        if outcome.retryable and not self.job.sent:
            self.window.info.setText("已保留口述 · " + self.trace.id)
            self.offer_retry(outcome.error)
            return
        self.reset()
        if not outcome.change:
            self.window.info.setText("直写留稿 · " + (outcome.origin or "飞书") + " · " + self.trace.id)
            self.notice("协作未完成", outcome.error, 11000)
            return
        self.last_change = outcome.change
        action = "修改" if outcome.change.previous else "插入"
        title = f"已{action} {len(outcome.change.written)} 个内容块 · {outcome.origin}"
        detail = outcome.warning or "已核对原文档，可说「撤回刚才的修改」。"
        self.window.info.setText(title)
        self.window.note.setText(detail)
        self.banner.notify(title, detail, "撤回", 12000)

    def compose(self, serial, spoken, selected, trace=None):
        cancelled = lambda: self.cancelled(serial)
        target = self.target
        def moved():
            return bool(selected) and not (self.apply_allowed and target and target.verified
                                           and target.selected == selected)
        if cancelled():
            return None
        if self.remote:
            if moved():
                raise ValueError("选区无法复核，未发送选中文字。")
            writer = PlanWriter(self.plan.account, lambda: cancelled() or moved())
            try:
                result = generate(writer, spoken, selected, trace=trace)
                return replace(result, origin="ChatGPT 订阅")
            except PlanError:
                if moved():
                    raise ValueError("选区无法复核，已停止生成。") from None
                raise
        if self.plan.account.profile.wants(True):
            raise PlanError(self.plan.account.profile.paused or "denied")
        result = generate(self.local_writer(), spoken, selected, trace=trace)
        return replace(result, origin="本机")

    def create_review(self, serial, spoken, selected, trace):
        result = None
        retryable = False
        error = "协作模型暂不可用，请稍后再试。"
        try:
            if self.cancelled(serial):
                return
            result = self.compose(serial, spoken, selected, trace)
            if result is not None:
                trace.event("done" if result.kind == "answer" else "ready",
                            mode=result.kind, size=len(result.text))
        except PlanError as exc:
            trace.event("failed", source="cloud", code=exc.code)
            error = fallback_message(exc.code) + "，未写入。"
            retryable = self.remote and exc.code in ("timeout", "network", "unavailable", "incomplete")
        except ValueError as exc:
            trace.event("failed", code=exc.code if isinstance(exc, OutputError) else "invalid")
            error = str(exc)[:100]
        except Exception:
            trace.event("failed", code="unexpected")
        if self.alive and serial == self.serial:
            self.assisted.emit(serial, result, error, retryable)

    def valid_review(self):
        if not self.result or not self.target or not self.apply_allowed:
            return False
        expected = "replace" if self.selection else "insert"
        return (self.result.kind == expected and self.target.verified
                and self.target.selected == self.selection)

    def can_reselect(self):
        return bool(self.result and self.result.kind == "insert" and not self.selection
                    and self.target and getattr(self.target, "can_reselect", False))

    def reselect_review(self):
        """Explicitly confirm a new insertion at the current cursor, never a replacement."""
        if (self.state != "review" or self.checking is not None or self.apply_allowed
                or not self.can_reselect() or self.keys.cancel_pending):
            return
        try:
            self.checking = self.target.at_current_cursor()
        except OSError:
            self.review.block_apply("无法重新确认原位置", self.can_reselect())
            return
        self.check_deadline = time.monotonic() + 1
        self.review.reselect_btn.setEnabled(False)
        self.review.source_toggle.setEnabled(False)
        self.review.status.setText("正在检查正文和选区…")

    def finish_reselect(self):
        fresh = self.checking
        fresh.poll()
        if fresh.pending_check and time.monotonic() < self.check_deadline:
            return
        self.checking = None
        self.review.source_toggle.setEnabled(True)
        if not (self.state == "review" and self.can_reselect() and fresh.verified
                and not fresh.selected and not self.keys.cancel_pending):
            reason = "核对正文超时" if fresh.pending_check else fresh.reason
            fresh.close()
            self.review.block_apply(reason, self.can_reselect())
            return
        self.target = fresh
        self.apply_allowed = True
        if fresh.selection_unknown:
            self.review.confirm_empty_cursor()
        else:
            self.apply_review()

    def show_review(self, serial, result, error, retryable=False):
        if serial != self.serial or not self.alive or not self.collab or self.state != "working":
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        self.source, self.previous, self.suggestion = self.spoken, None, ""
        self.draft_rows = result.table_rows if result else ()
        self.rich_text = result.text if result and result.rich else ""
        self.draft = result.text if result else self.spoken
        self.pending = True
        self.tab(False)
        if result is None:
            self.window.info.setText("已保留口述 · " + self.trace.id)
            if retryable:
                self.offer_retry(self.preview_note + error)
                return
            self.ready_draft("预览未生成", self.preview_note + error)
            return
        if self.preview_note:
            result = replace(result, warning=self.preview_note + result.warning)
        self.state = "review"
        self.result = result
        self.stage_started = None
        self.apply_allowed = self.valid_review()
        reason = "" if self.apply_allowed else (
            (self.target.reason if self.target else "") or "无法确认原位置，可复制结果")
        kind = ("回答" if result.kind == "answer" else "表格" if self.draft_rows else
                "排版文档" if result.rich else "Markdown 草稿" if result.markdown else "纯文本草稿")
        self.window.info.setText(f"{kind} · {result.origin}")
        self.window.hero.status.setText("请查看预览")
        self.window.hero.key.setText("确认后才写入，回答仅供查看")
        self.window.note.setText(result.warning or "口述和协作结果未加入听写缓存。")
        self.banner.hide()
        self.set_controls()
        self.review.present(result.kind, self.spoken, self.selection, result.text,
                            result.markdown, self.apply_allowed, reason, result.warning,
                            getattr(self.target, "selection_unknown", False), self.draft_rows, result.origin,
                            rich=result.rich, reselect=self.can_reselect())

    def apply_review(self):
        if self.state != "review" or not self.apply_allowed:
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        self.target.poll()
        if not self.valid_review():
            self.apply_allowed = False
            self.review.block_apply(self.target.reason, self.can_reselect())
            return
        self.rich_text = self.result.text if self.review.formatted else ""
        self.trace.event("paste", mode=self.result.kind)
        self.review.hide()
        self.state = "delivering"
        self.apply_allowed = False
        serial = self.serial
        QTimer.singleShot(0, lambda: self.deliver(serial))

    def copy_review(self):
        if self.state == "review" and not self.keys.cancel_pending:
            self.rich_text = self.result.text if self.review.formatted else ""
            self.copy_text(self.result.text)
            self.dismiss_review()
            self.notice("已复制协作结果", "请回到目标位置粘贴。", 3000)

    def dismiss_review(self):
        if self.state == "review":
            self.reset()
            self.window.note.setText("协作结果留在窗口中，尚未写入。")

    def ready_draft(self, title, detail):
        self.reset()
        self.notice(title, detail, 12000)

    def offer_copy(self, reason):
        self.reset()
        self.window.note.setText(reason + "。已保留成稿，可复制到需要的位置。")
        self.banner.notify(reason, "已留稿，可复制后在目标位置粘贴。", "复制成稿", 12000)

    def log_dictation(self, stage, code=""):
        if not self.collab and self.trace:
            self.trace.event(stage, code=code)

    def deliver(self, serial, samples=None, mode="", fallback="", deadline=None):
        if self.serial != serial or self.state != "delivering" or not self.alive:
            return
        if self.keys.cancel_pending:
            self.cancel()
            return
        # Give Alt+Tab, modifiers and mouse clicks a moment to finish. There is
        # no retry once we have touched the clipboard or injected a key.
        held = self.keys.pressed() or (not self.collab and not _keys_up())
        if held and not self.collab and deadline is not None and time.monotonic() < deadline:
            QTimer.singleShot(35, lambda: self.deliver(serial, samples, mode, fallback, deadline))
            return
        placed = False
        # This short final commit is synchronous. Do not offer cancellation
        # once clipboard ownership is about to change.
        self.keys.set_cancel(False)
        self.save_recording(serial, samples, mode)
        if held:
            self.log_dictation("draft", "keys")
            self.offer_copy("按键尚未松开")
            return
        dictation = not self.collab
        target = DictationTarget(owner_hwnd=int(self.window.winId())) if dictation else self.target
        try:
            if dictation:
                # Only format the outgoing copy. Keep the editor, cache, F8 and
                # manual copying independent of the receiving app's list layout.
                outgoing = dictation_paste_text(self.source, self.draft)
                placed = target.insert(outgoing)
            elif self.result and self.result.table_rows:
                rows = self.result.table_rows
                if self.result.kind != "insert" or self.selection or self.draft != tables.markdown(rows):
                    self.offer_copy("表格或选区已变化")
                    return
                placed = target.insert(tables.tsv(rows), html=tables.cf_html(rows))
            elif self.result and self.rich_text:
                if (self.result.kind != "insert" or self.selection or not self.result.rich
                        or self.draft != self.rich_text or self.draft != self.result.text):
                    self.offer_copy("文档或选区已变化")
                    return
                placed = target.insert(self.draft, html=rich_document.cf_html(self.draft))
            else:
                placed = target.insert(self.draft)
        except OSError:
            pass
        if self.collab and self.trace:
            self.trace.event("done" if placed else "failed",
                             code="" if placed else "write_unknown" if target.clipboard_written else "target")
        elif not self.collab:
            if placed:
                self.log_dictation("paste")
            elif target.paste_attempted:
                self.log_dictation("failed", "write_unknown")
            else:
                self.log_dictation("copied" if target.clipboard_written else "draft",
                                   "clipboard" if "剪贴板" in target.reason else "target")
        if placed:
            polished = self.polishing
            self.reset()
            self.pending = False
            if polished:
                self.notice("润色稿已发出 Ctrl + V", "请核对当前输入位置，可在主窗口对照原文。", 3800)
            elif self.suggestion and fallback:
                self.notice("已请求粘贴原意稿", "措辞变化较大，可在主窗口查看「GPT 校对稿」。", 5000)
            elif fallback:
                self.notice("本机整理 · 已请求粘贴", fallback + "。请核对正文。", 5000)
            elif not target.paste_sent:
                self.notice("已插入原位置", "可在声笺中查看成稿和原文。", 3000)
            elif dictation and outgoing != self.draft:
                self.notice("已发出 Ctrl + V", "按一段粘贴，分段稿可在主窗口复制。", 3600)
            elif dictation:
                self.notice("已发出 Ctrl + V", "若没看到文字，可在输入框按 Ctrl + V。", 3200)
            else:
                self.notice("已请求整段粘贴", "请核对正文，成稿已放入剪贴板。", 3200)
        elif not self.collab and target.clipboard_written and not target.paste_attempted:
            self.offer_copy(target.reason + "，未粘贴")
        elif target.clipboard_written:
            self.reset()
            self.notice("粘贴未确认", "已用过剪贴板，请先核对正文再复制。", 10000)
        else:
            self.offer_copy(target.reason)

    def reset(self):
        self.job = self.end_request = None
        self.review.hide()
        if self.checking is not None:
            self.checking.close()
            self.checking = None
            self.review.source_toggle.setEnabled(True)
        self.result = None
        self.selection = self.spoken = ""
        self.apply_allowed = self.collab = False
        self.polishing = False
        if self.target is not None:
            self.target.close()
            self.target = None
        self.capture = None
        self.stage_started = None
        self.state = "idle"
        self.last_used = time.monotonic()
        self.window.hero.status.setText("随时开口")
        self.window.hero.key.setText(self.instructions)
        self.set_controls()
        self.keys.set_cancel(False)

    def cancel(self):
        if self.job and not self.job.cancel():
            return  # already submitted; wait for the readback
        if self.state not in ("recording", "working", "delivering", "review", "locating", "retry"):
            return
        if self.collab and self.trace:
            self.trace.event("cancelled")
        self.serial += 1
        try:
            if self.capture and self.capture.stream:
                self.capture.stop(discard=True)
        except Exception:
            pass
        finally:
            self.reset()
            self.notice("本次已取消", "未写入文字。", 1600)

    def close(self):
        if not self.alive:
            return
        if self.job:
            self.job.cancel()
        self.alive = False
        self.shutdown.set()
        if self.checking is not None:
            self.checking.close()
            self.checking = None
        self.plan.close()
        if self.warming:
            self.warming.cancel()
        self.serial += 1
        self.timer.stop()
        self.cache_timer.stop()
        self.storage.shutdown(wait=False)
        self.keys.close()
        self.tray.hide()
        self.banner.hide()
        self.review.hide()
        if self.target:
            self.target.close()
        if self.capture and self.capture.stream:
            try:
                self.capture.stop(discard=True)
            except Exception:
                pass  # The device may have disappeared.
        self.worker.shutdown(wait=False, cancel_futures=True)
        self.language.submit(lambda: self.writer and self.writer.close())
        self.language.shutdown(wait=False)


LEGACY_SERVERS = {"DayangVoice.Desktop.v6.4": "v0.6.4",
                  "DayangVoice.Desktop.v6.3": "v0.6.3",
                  "DayangVoice.Desktop.v6.2": "v0.6.2",
                  "DayangVoice.Desktop.v6.1": "v0.6.1",
                  "DayangVoice.Desktop.v6": "v0.6.0",
                  "DayangVoice.Desktop.v5.1": "v0.5.1",
                  "DayangVoice.Desktop.v5": "v0.5.0",
                  "DayangVoice.Desktop.v4.2": "v0.4.2",
                  "DayangVoice.Desktop.v4.1": "v0.4.1", "DayangVoice.Desktop.v4": "v0.4.0",
                  "DayangVoice.Desktop.v3.1": "v0.3.1", "DayangVoice.Desktop.v3": "v0.3.0",
                  "DayangVoice.Desktop.v2": "v0.2.0"}
SERVER = "DayangVoice.Desktop.v7"


def running(name):
    """Probe our application's local pipe without asking it to raise its window."""
    wait = ctypes.WinDLL("kernel32", use_last_error=True).WaitNamedPipeW
    wait.argtypes = (ctypes.c_wchar_p, ctypes.c_uint32)
    wait.restype = ctypes.c_int
    if wait("\\\\.\\pipe\\" + name, 1):
        return True
    return ctypes.get_last_error() != 2  # A busy pipe still has a listener.


def raise_peer(name):
    peer = QLocalSocket()
    peer.connectToServer(name)
    if not peer.waitForConnected(400):
        return False
    peer.disconnectFromServer()
    return True


class UpgradeNotice(QDialog):
    """The older app owns right Alt and might hold an unsaved draft."""

    def __init__(self, legacy):
        super().__init__()
        self.legacy = legacy
        self.setWindowTitle("声笺 v0.7.0 · 等待切换")
        self.setObjectName("home")
        box = QVBoxLayout(self)
        box.setContentsMargins(24, 22, 24, 22)
        box.setSpacing(14)
        box.addWidget(label(f"请先退出声笺 {LEGACY_SERVERS[legacy]}", 20, bold=True))
        box.addWidget(label("旧版仍在响应右 Alt。请保存需要的成稿，点旧窗口右下角的「退出」。\n"
                            "旧版退出后，新版会自动启动。请按主窗口显示的快捷键使用。"))
        later = button("稍后再开", "link")
        later.clicked.connect(self.reject)
        show_old = button("打开旧版窗口", "solid")
        show_old.clicked.connect(lambda: raise_peer(self.legacy))
        box.addLayout(row(None, later, show_old))
        self.poller = QTimer(self)
        self.poller.timeout.connect(self.check)
        self.poller.start(750)

    def check(self):
        if not running(self.legacy):
            self.poller.stop()
            self.accept()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("声笺")
    app.setWindowIcon(QIcon(logo()))
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    app.setStyleSheet(STYLE)
    if raise_peer(SERVER):
        return 0
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.UserAccessOption)
    if not server.listen(SERVER):
        QMessageBox.warning(None, "声笺", "已有实例或启动失败，请检查系统托盘。")
        return 1
    def reopen():
        while server.hasPendingConnections():
            server.nextPendingConnection().deleteLater()
        if notice is not None:
            notice.showNormal()
            notice.raise_()
            notice.activateWindow()
        elif controller is not None:
            controller.window.open_panel()

    controller = notice = None
    server.newConnection.connect(reopen)
    while legacy := next((name for name in LEGACY_SERVERS if running(name)), None):
        notice = UpgradeNotice(legacy)
        if not notice.exec():
            return 0
        notice = None
    controller = Controller(app)
    if "--tray" not in sys.argv or not controller.window.can_hide:
        controller.window.show()
    if "--connect" in sys.argv:
        QTimer.singleShot(0, controller.plan.open)
    return app.exec()
