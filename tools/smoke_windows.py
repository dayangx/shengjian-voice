"""Exercise the real Qt controller and AI with synthetic PCM only.
Never opens an input stream, samples the desktop, or inserts into another app.
Run from the project root with PYTHONPATH=src.
"""
import argparse
import ctypes
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4
import wave

import numpy as np
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication
from voice_input import app as ui
from voice_input.hotkeys import CANCEL


class FakeInput:
    active = False

    def __init__(self, **kw):
        self.cb = kw["callback"]
        self.rate = int(kw["samplerate"])

    def start(self):
        self.active = True
        assert self.rate == 48000
        samples = np.repeat(test_audio, 3).reshape(-1, 1)
        for i in range(0, len(samples), 480):
            part = samples[i:i+480]
            self.cb(part, len(part), None, SimpleNamespace(input_overflow=False))

    def abort(self):
        self.active = False

    def close(self):
        self.active = False


class FakeTarget:
    written = []
    reason = "光标或文档已变化"
    paste_sent = clipboard_written = paste_attempted = False
    auto_allowed = True

    def __init__(self, owner_hwnd, *, direct=False):
        assert owner_hwnd
        self.direct = direct

    def arm_preview(self):
        assert self.direct
        self.direct = False
        return self.verified

    def poll(self):
        pass

    def insert(self, text, *, html=None):
        assert self.auto_allowed
        self.written.append(text)
        self.html = html
        self.paste_sent = self.clipboard_written = True
        return True

    def close(self):
        pass


def wait_for(test, seconds=25):
    deadline = time.monotonic() + seconds
    while not test():
        app.processEvents()
        assert time.monotonic() < deadline, f"timeout waiting for state, now {c.state}"
        time.sleep(.01)
    app.processEvents()


def hotkey(cancel=False):
    # Tap callback / local Esc message only, never inject keystrokes.
    if cancel:
        assert c.keys.cancellable
        assert ctypes.windll.user32.PostThreadMessageW(
            ctypes.windll.kernel32.GetCurrentThreadId(), 0x312, CANCEL, 0)
    else:
        hook.call_args.args[0]()
    for _ in range(6):
        app.processEvents()
        time.sleep(.01)


def shot(widget, name):
    pic = widget.grab()
    assert pic.save(str(out / (name + ".png")))


def check_handover():
    # A private test pipe, never connected to a running user instance.
    server = ui.QLocalServer()
    name = "DayangVoice.Test." + uuid4().hex
    assert not ui.running(name) and server.listen(name) and ui.running(name)
    with patch.object(ui, "LEGACY_SERVERS", {name: "v0.3.0"}):
        dialog = ui.UpgradeNotice(name)
        dialog.setAttribute(ui.Qt.WA_DontShowOnScreen)
        dialog.show()
        app.processEvents()
        dialog.check()
        assert dialog.isVisible()
        shot(dialog, "upgrade")
        server.close()
        dialog.check()
        assert dialog.result() == ui.QDialog.DialogCode.Accepted


def check_assist():
    """Drive actual F8 event dispatch and preview, with no global keyboard or clipboard."""
    from voice_input.hotkeys import ASSIST, ASSIST_KEYS
    from voice_input.assist import Preview
    def press():
        assert ctypes.windll.user32.PostThreadMessageW(
            ctypes.windll.kernel32.GetCurrentThreadId(), 0x312, ASSIST, ASSIST_KEYS["F8"] << 16)
    def begin():
        press()
        wait_for(lambda: c.state == "recording")
        assert c.collab and not c.cache_enabled
        target = c.target
        press()
        wait_for(lambda: c.state == "review")
        return target

    class Document(FakeTarget):
        selected, verified, written = "新用户先开放 5%，老用户不变。", True, []
        reason = "原选区已变化"

    w, panel = c.window, c.review
    panel.setAttribute(ui.Qt.WA_DontShowOnScreen)
    assert c.keys.assist_key == "F8"
    w.assist_key.setCurrentIndex(w.assist_key.findData("F9"))
    assert c.keys.assist_key == "F9"
    w.assist_key.setCurrentIndex(w.assist_key.findData("F8"))
    result = Preview("replace", "- 新用户先开放 5%\n- 老用户不变", True)
    with (patch.object(ui, "AssistTarget", Document),
          patch.object(c.speech, "transcribe", return_value="整理成 Markdown 验收清单。"),
          patch.object(ui, "generate", return_value=result) as model):
        target = begin()
        assert model.call_args.args[2] == target.selected and not Document.written
        assert panel.isVisible() and panel.apply_btn.isEnabled() and c.apply_allowed
        shot(panel, "review-replace")
        panel.apply_btn.click()
        panel.apply_btn.click()
        wait_for(lambda: c.state == "idle")
        assert Document.written == [result.text] and not c.pending
        target = begin()
        target.selected = "不同原文"
        panel.apply_btn.click()
        assert not panel.apply_btn.isEnabled()
        panel.dismiss_btn.click()
        target = begin()
        target.verified = False
        c.tick()
        assert not panel.apply_btn.isEnabled()
        panel.dismiss_btn.click()
        model.return_value = Preview("answer", "只对新用户开放。", False)
        begin()
        assert panel.apply_btn.isHidden()
        c.apply_review()
        assert not c.apply_allowed
        hotkey(cancel=True)
        assert c.state == "idle" and not panel.isVisible()
        Document.selected = ""
        Document.selection_unknown = True
        model.return_value = Preview("insert", "## 试用计划\n\n- 新用户先开放试用\n- 复盘后再决定是否扩大范围",
                                     True, "请核对时间和未确定的条件。")
        begin()
        assert panel.apply_btn.isEnabled() and len(Document.written) == 1
        assert panel.warning.isVisible() and "请核对" in panel.warning.text()
        assert "覆盖" in panel.status.text() and panel.apply_btn.text() == "确认粘贴"
        assert panel.result_view.toPlainText() == model.return_value.text
        shot(panel, "review-warning")
        panel.apply_btn.click()
        wait_for(lambda: c.state == "idle")
        assert Document.written[-1] == model.return_value.text
        Document.verified = False
        begin()
        assert not panel.apply_btn.isEnabled()
        with patch.object(ui.QApplication, "clipboard") as clipboard:
            panel.copy_btn.click()
            clipboard.return_value.setText.assert_called_once_with(model.return_value.text)
        assert len(Document.written) == 2 and not c.audio_cache.recent()
        model.side_effect = ValueError("没有读到选区，请重新选择。")
        press()
        wait_for(lambda: c.state == "recording")
        press()
        wait_for(lambda: c.state == "idle")
        assert "Markdown" in c.draft and c.pending
        assert len(Document.written) == 2
    # Real local generation with a synthetic transcript, through the actual
    # controller and preview. Keep both clipboard and external apps isolated.
    Document.verified = True
    Document.selection_unknown = False
    with (patch.object(ui, "AssistTarget", Document),
          patch.object(c.speech, "transcribe", return_value=(
              "帮我写个项目的 README。项目叫小溪，是个离线笔记工具。打开程序就能记笔记。"))):
        begin()
        assert panel.apply_btn.isEnabled() and len(Document.written) == 2
        draft = panel.result_view.toPlainText()
        assert "笔记" in draft and "#" in draft and panel.document_view.isVisible()
        assert "笔记" in panel.document_view.toPlainText() and panel.formatted
        shot(panel, "review-readme")
        panel.apply_btn.click()
        panel.apply_btn.click()
        wait_for(lambda: c.state == "idle")
        assert Document.written[2:] == [draft] and not c.audio_cache.recent()
    with (patch.object(ui, "AssistTarget", Document),
          patch.object(c.speech, "transcribe", return_value=(
              "请给我插入一个表格，分析两项工作的安排。列名是项目、负责人和时间。培训由小明负责，时间待定。验收由小王负责，周三。"))):
        target = begin()
        assert panel.table_view.isVisible() and panel.apply_btn.isEnabled()
        assert panel.format_label.text() == "表格" and len(Document.written) == 3
        assert panel.table_view.rowCount() == 2 and panel.table_view.columnCount() == 3
        shot(panel, "review-table")
        panel.apply_btn.click()
        panel.apply_btn.click()
        wait_for(lambda: c.state == "idle")
        assert len(Document.written) == 4 and not c.audio_cache.recent()
        assert "培训\t小明\t待定" in Document.written[-1] and "周三" in Document.written[-1]
        assert b"<table" in target.html and "小明".encode() in target.html
        with patch.object(ui.QApplication, "clipboard") as clipboard:
            c.copy()
            data = clipboard.return_value.setMimeData.call_args.args[0]
            assert "<table" in data.html() and data.text() == Document.written[-1]
            c.window.editor.setPlainText("手动修改")
            c.copy()
            clipboard.return_value.setText.assert_called_once_with("手动修改")
    print("PASSED F8/preview/confirm once/selection changed/answer/Esc/insert/copy/failure/no-cache/warning/local README/table")


def check_native():
    """Run the actual Qt F8 path through a fixture document, including the undo button."""
    from voice_input import feishu as fs
    from voice_input.hotkeys import ASSIST, ASSIST_KEYS
    from unittest.mock import Mock

    url = "https://my.feishu.cn/wiki/Fixture00000000001"
    key = "Doc00000000001"
    head = f'<title id="{key}">试用</title><p id="First000001">本周内测。</p>'
    end = '<p id="Last0000001"></p>'
    initial = fs.Session(url, "fixture", fs.Document(key, 1, fs.parse(head+end)))
    addition = '<p id="Added000001">开始试用。</p>'
    applied = fs.Session(url, "fixture", fs.Document(key, 2, fs.parse(head+addition+end)))
    history = fs.Change(key, 2, 2, applied.doc._snapshot()[2:3], "")

    class Doc(FakeTarget):
        selected, verified, native_url, pending_check = "", True, url, False
        native_anchor = (url, "本周内测。", "")

        def verify_native(self, expected):
            assert self.direct
            return self.verified and self.native_url == expected

        def insert(self, *args, **kwargs):
            raise AssertionError("Native operations must never paste")

    def press():
        assert ctypes.windll.user32.PostThreadMessageW(
            ctypes.windll.kernel32.GetCurrentThreadId(), 0x312, ASSIST, ASSIST_KEYS["F8"] << 16)

    def speak():
        press()
        wait_for(lambda: c.state == "recording")
        press()

    def apply(edit, check):
        assert edit == fs.Edit(2, "<p>开始试用。</p>") and check()
        return history

    def undo(change, check):
        assert change == history and check()

    assert c.window.native.isChecked()
    writer = Mock(cloud=False)
    writer._generate.return_value = "开始试用。"
    with (patch.object(ui, "AssistTarget", Doc), patch.object(c, "local_writer", return_value=writer),
          patch.object(c.speech, "transcribe", return_value="帮我插入一段文字。") as spoken,
          patch.object(fs, "_cli", side_effect=AssertionError("no CLI in window tests")),
          patch.object(fs.Session, "open", return_value=initial) as opened,
          patch.object(fs.Session, "write", side_effect=apply) as write,
          patch.object(fs.Session, "undo", side_effect=undo) as reverse,
          patch.object(ui.QApplication, "clipboard") as clipboard):
        speak()
        wait_for(lambda: c.last_change is not None)
        assert not c.review.isVisible() and c.state == "idle" and c.banner.link.text() == "撤回"
        shot(c.banner, "native-written")
        write.assert_called_once()
        opened.return_value = applied
        c.banner.link.click()
        wait_for(lambda: c.state == "idle")
        assert not c.last_change
        reverse.assert_called_once()
        writer._generate.assert_called_once()
        opened.return_value = initial
        Doc.native_anchor = None
        speak()
        wait_for(lambda: c.state == "locating")
        shot(c.banner, "native-location")
        assert c.banner.link.text() == "写到文末"
        hotkey(cancel=True)
        assert c.state == "idle" and not c.end_request
        spoken.return_value = "为什么要试用？"
        speak()
        wait_for(lambda: c.state == "review")
        assert c.review.apply_btn.isHidden()
        c.dismiss_review()
        write.assert_called_once()
        # A comparison plus advice stays a document on both routes.
        spoken.return_value = "比较几种犬的学习特点。然后你写一下，建议我养哪些犬种的指南吧。"
        writer._generate.return_value = ("以下是给新手的选犬指南：\n\n|犬种|特点|\n|---|---|\n"
                                         "|边牧|喜欢学习|\n\n先考虑能投入多少时间陪伴和训练。")
        def guide(edit, check):
            assert edit.index == 2 and not edit.replace and check()
            assert [e.tag for e in fs.parse(edit.xml)] == ["p", "table", "p"]
            return history

        Doc.native_anchor = (url, "本周内测。", "")
        write.side_effect = guide
        Doc.pending_check, Doc.verified = True, False
        speak()
        wait_for(lambda: c.window.hero.status.text() == "正在核对原光标")
        Doc.pending_check, Doc.verified = False, True
        wait_for(lambda: c.state == "idle")
        assert write.call_count == 2 and c.last_change and not c.review.isVisible()
        Doc.native_url = None
        speak()
        wait_for(lambda: c.state == "review")
        assert c.result.kind == "insert" and c.result.rich and "已转预览" in c.review.warning.text()
        assert c.review.apply_btn.isEnabled() and "陪伴" in c.result.text
        c.dismiss_review()
        writer._generate.return_value = "以下是整理后的草稿。"
        speak()
        wait_for(lambda: c.state == "idle")
        assert "文档地址" in c.window.note.text() and "开场白" in c.window.note.text()
        assert c.trace.id in c.window.info.text() and c.draft == spoken.return_value
        import json
        events = [json.loads(line) for path in (Path(os.environ["LOCALAPPDATA"]) / "DayangVoice" /
                                                 "diagnostics").glob("*.jsonl")
                  for line in path.read_text().splitlines()]
        steps = [(e["stage"], e.get("code")) for e in events if e["id"] == c.trace.id]
        assert ("preview", "address") in steps and ("failed", "preamble") in steps
        assert "犬" not in str(events) and "my.feishu" not in str(events)
        assert write.call_count == 2
        Doc.native_url = url
        Doc.native_anchor = (url, "本周内测。", "")
        spoken.return_value = "帮我插入一段文字。"
        write.side_effect = apply
        with (patch.object(c.plan.account, "profile") as profile,
              patch.object(c.plan.account, "complete") as gpt):
            profile.uses.return_value = True
            gpt.side_effect = [ui.PlanError("timeout"), "开始试用。", ui.PlanError("timeout")]
            speak()
            wait_for(lambda: c.state == "retry")
            assert gpt.call_count == 1 and write.call_count == 2
            assert gpt.call_args.kwargs["timeout"] == 90 and not c.job.sent
            original = c.target
            c.banner.link.click()
            assert c.target is original
            wait_for(lambda: c.state == "idle")
            assert write.call_count == 3 and gpt.call_count == 2
            speak()
            wait_for(lambda: c.state == "retry")
            c.target.verified = False
            c.banner.link.click()
            wait_for(lambda: c.state == "idle")
            assert write.call_count == 3 and gpt.call_count == 3 and not c.review.isVisible()
            assert "光标或页面" in c.window.note.text()
        clipboard.assert_not_called()
    c.window.native.setChecked(False)
    print("PASSED F8 native/undo/missing cursor/cancel/questions/no clipboard/late target/guide/fallback/trace")


def check_polish(w, transcript, complete):
    """Exercise all three real Qt callbacks with private Windows messages."""
    from voice_input.hotkeys import ASSIST, ASSIST_KEYS, POLISH

    def press(key="F7"):
        assert ctypes.windll.user32.PostThreadMessageW(
            ctypes.windll.kernel32.GetCurrentThreadId(), 0x312,
            ASSIST if key == "F8" else POLISH, ASSIST_KEYS[key] << 16)

    def begin():
        press()
        wait_for(lambda: c.state == "recording")
        assert c.polishing and not c.collab and c.remote and c.target is None
        assert "F7" in c.recording_tip()

    def stop():
        press()
        wait_for(lambda: c.state == "idle")
        assert not c.polishing and not c.review.isVisible()

    assert (c.keys.polish_key, c.keys.assist_key) == ("F7", "F8")
    assert not w.polish_key.model().item(w.polish_key.findData("F8")).isEnabled()
    w.polish_key.setCurrentIndex(w.polish_key.findData("F9"))
    assert c.settings.value("polish_key") == c.keys.polish_key == "F9"
    assert w.assist_key.model().item(w.assist_key.findData("F7")).isEnabled()
    w.polish_key.setCurrentIndex(w.polish_key.findData("F7"))
    w.smart.setChecked(False)
    old = len(FakeTarget.written)
    transcript.return_value = "嗯，读书会原来有12个座位，增加到36个之后，大家就都能坐下了吗？"
    complete.return_value = "把读书会的座位从12个增加到36个，\n大家就都能坐下了吗？"
    expected = complete.return_value.replace("\n", "")
    with (patch.object(ui, "AssistTarget", side_effect=AssertionError) as read,
          patch.object(c, "local_writer", side_effect=AssertionError) as local):
        begin()
        press("F8")
        hotkey()
        assert c.state == "recording" and c.polishing
        shot(c.banner, "f7-recording")
        stop()
        assert FakeTarget.written[old:] == [expected] and c.draft == expected
        assert complete.call_args.args[3] == transcript.return_value
        assert complete.call_args.kwargs["timeout"] == ui.POLISH_TIMEOUT
        assert "ChatGPT 润色" in w.info.text()
        shot(w, "f7-complete")
        begin()
        hotkey(cancel=True)
        wait_for(lambda: c.state == "idle")
        assert complete.call_count == 1
        complete.side_effect = ui.PlanError("timeout")
        begin()
        stop()
        assert c.draft == transcript.return_value and "超时" in c.banner.sub.text()
        complete.side_effect = None
        complete.return_value = expected.replace("36", "35")
        begin()
        stop()
        assert c.draft == complete.return_value and "核对" in c.banner.sub.text()
        w.auto.setChecked(False)
        complete.return_value = expected
        begin()
        stop()
        assert c.draft == expected and "关闭" in c.banner.sub.text()
        assert FakeTarget.written[old:] == [expected] and complete.call_count == 4
        read.assert_not_called()
        local.assert_not_called()
        assert not c.audio_cache.recent()
        w.cache.setChecked(True)
        w.auto.setChecked(True)
        begin()
        stop()
        wait_for(lambda: "已缓存" in w.info.text())
        sample = c.audio_cache.load()
        assert sample.raw == transcript.return_value and sample.draft == expected
        assert sample.info.mode == "ChatGPT 润色" and FakeTarget.written[old:] == [expected, expected]
        logs = Path(os.environ["LOCALAPPDATA"]) / "DayangVoice" / "diagnostics"
        assert '"stage":"paste"' in next(logs.glob("polish-*.jsonl")).read_text()
        with patch.object(ui.QMessageBox, "question", return_value=ui.QMessageBox.Yes):
            w.purge.click()
        wait_for(lambda: not c.clearing)
        assert not c.audio_cache.recent() and not list(logs.glob("polish-*.jsonl"))
        w.cache.setChecked(False)
    w.smart.setChecked(True)
    w.auto.setChecked(True)
    complete.reset_mock()
    print("PASSED F7 single paragraph / key separation / cancel / timeout / changed numbers / opt-out")


def check_plan():
    """The only account in this process is synthetic. No network or real inputs."""
    from voice_input import account
    from voice_input.hotkeys import ASSIST, ASSIST_KEYS

    class Document(FakeTarget):
        selected, verified, written = "", True, []

    w, settings, preview = c.window, c.plan.dialog, c.review
    settings.setAttribute(ui.Qt.WA_DontShowOnScreen)
    user = account.auth.Session("synthetic", "user", "test@example.invalid", "fixture",
                                time.time()+3600, scope="chatgpt.tokens.use.direct")
    catalog = [("mock-one", "测试模型 A"), ("mock-two", "测试模型 B")]
    with (patch.object(account.auth, "sign_in", return_value=user),
          patch.object(account.auth, "revoke", return_value=True) as revoked,
          patch.object(account.api, "list_models", return_value=catalog),
          patch.object(account.api, "generate") as complete,
          patch.object(c.plan, "welcome") as welcome,
          patch.object(c.speech, "transcribe") as transcript,
          patch.object(ui, "AssistTarget", Document)):
        w.plan_btn.click()
        wait_for(settings.isVisible)
        assert settings.connect_btn.isVisible()
        shot(settings, "plan-start")
        settings.connect_btn.click()
        wait_for(lambda: not c.plan.task)
        welcome.assert_called_once()
        assert settings.model.currentData() == "mock-one"
        settings.model.setCurrentIndex(1)
        settings.assist.click()
        assert not account.load().assist and account.load().dictation
        settings.assist.click()
        assert account.load().model == "mock-two"
        shot(settings, "plan-on")
        hotkey()
        assert c.state == "idle"
        settings.reject()
        complete.assert_not_called()
        w.cache.setChecked(False)
        w.smart.setChecked(True)
        w.auto.setChecked(True)
        check_polish(w, transcript, complete)
        old = len(FakeTarget.written)
        transcript.return_value = "这次报告里面有一个错别自。"
        complete.return_value = "这次报告里面有一个错别字。"
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle")
        assert FakeTarget.written[old:] == [complete.return_value]
        assert "ChatGPT" in w.info.text() and complete.call_args.args[1] == "mock-two"
        assert complete.call_args.args[3] == transcript.return_value
        assert not c.audio_cache.recent()
        # Raw transcription is never sent, even with a connected account.
        w.smart.setChecked(False)
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle")
        assert complete.call_count == 1 and FakeTarget.written[-1] == transcript.return_value
        w.smart.setChecked(True)
        transcript.return_value = "我准备买一本书。"
        complete.return_value = "我准备卖一本书。"
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle")
        assert FakeTarget.written[-1] == transcript.return_value and w.polish.text() == "GPT 校对稿"
        w.polish.click()
        assert c.draft == complete.return_value and w.polish.text() == "返回成稿"
        w.polish.click()
        assert c.draft == transcript.return_value and len(FakeTarget.written) == old + 3
        def press():
            assert ctypes.windll.user32.PostThreadMessageW(
                ctypes.windll.kernel32.GetCurrentThreadId(), 0x312, ASSIST, ASSIST_KEYS["F8"] << 16)
        transcript.return_value = "给我插入一个表格，分析两种通勤方式。"
        complete.return_value = "|方式|特点|\n|---|---|\n|步行|适合短途|\n|公交|覆盖较广|"
        press()
        wait_for(lambda: c.state == "recording")
        target = c.target
        press()
        wait_for(lambda: c.state == "review")
        assert "ChatGPT" in preview.title.text() and not Document.written
        assert preview.table_view.isVisible() and preview.apply_btn.isEnabled()
        shot(preview, "plan-table")
        preview.apply_btn.click()
        preview.apply_btn.click()
        wait_for(lambda: c.state == "idle")
        assert len(Document.written) == 1 and b"<table" in target.html

        transcript.return_value = "写一份右 Alt 和 F8 的试用计划，先写正文，再列出两个要点、一张安排表，最后加一个提示块。"
        complete.return_value = ("# 语音输入试用计划\n\n本轮检查从口述到写入的完整过程。\n\n"
                                 "## 本次重点\n\n- 观察**断句**是否符合原意\n- 检查确认前后正文的变化\n\n"
                                 "| 试用场景 | 操作 | 预期结果 |\n| --- | --- | --- |\n"
                                 "| 普通听写 | 右 Alt | 按原意粘贴一次 |\n| 文档创作 | F8 | 确认后写入 |\n\n"
                                 "> [!NOTE] 请在空白行试写，避免覆盖已有内容。")
        Document.verified = False
        Document.can_reselect = True
        Document.reason = "飞书正文未返回键盘焦点"
        for step in ("cancel", "reject", "unknown", "reselect", "source"):
            press()
            wait_for(lambda: c.state == "recording")
            original = c.target
            press()
            wait_for(lambda: c.state == "review")
            count = len(Document.written)
            assert preview.document_view.isVisible() and preview.formatted
            assert "试用场景" in preview.document_view.toPlainText()
            assert "💡" in preview.document_view.toPlainText()
            if step == "source":
                shot(preview, "mixed-document")
                preview.source_toggle.click()
                assert preview.result_view.isVisible() and not preview.formatted
                preview.apply_btn.click()
                wait_for(lambda: c.state == "idle")
                assert Document.written[-1] == complete.return_value and original.html is None
                continue
            assert preview.reselect_btn.isVisible() and preview.apply_btn.isHidden()
            fresh = Document(1)
            fresh.verified = step != "reject"
            fresh.selection_unknown = step == "unknown"
            fresh.pending_check = step == "cancel"
            original.at_current_cursor = lambda: fresh
            if step == "reselect":
                shot(preview, "reselect")
            requests = complete.call_count
            preview.reselect_btn.click()
            preview.reselect_btn.click()
            if step == "cancel":
                c.cancel()
                c.tick()
                assert c.checking is None and len(Document.written) == count
            elif step == "reject":
                wait_for(lambda: c.checking is None)
                assert preview.isVisible() and preview.reselect_btn.isEnabled()
                assert len(Document.written) == count
                preview.dismiss_btn.click()
            elif step == "unknown":
                wait_for(lambda: c.checking is None)
                assert preview.apply_btn.isVisible() and "覆盖" in preview.status.text()
                assert len(Document.written) == count
                preview.dismiss_btn.click()
            else:
                wait_for(lambda: c.state == "idle")
                assert len(Document.written) == count + 1 and complete.call_count == requests
                assert all(tag in fresh.html for tag in (b"<table", b"<li>", b"<blockquote>", b"<h1>"))
                assert Document.written[-1] == complete.return_value
                Document.verified = True
                with patch.object(ui.QApplication, "clipboard") as clipboard:
                    c.copy()
                    mime = clipboard.return_value.setMimeData.call_args.args[0]
                    assert mime.html().encode() in fresh.html and mime.text() == complete.return_value
        print("PASSED mixed document/grid/list/note/explicit cursor recheck/abort/source/copy")
        old = len(Document.written)
        requests = complete.call_count
        original = transcript.call_count
        complete.side_effect = account.api.PlanError("timeout")
        transcript.return_value = "请写一段欢迎辞。"
        with patch.object(c, "local_writer", side_effect=AssertionError("F8 must keep GPT")):
            press()
            wait_for(lambda: c.state == "recording")
            press()
            wait_for(lambda: c.state == "retry")
            assert complete.call_count == requests + 1 and c.draft == transcript.return_value
            assert complete.call_args.kwargs["timeout"] == 90 and c.banner.link.text() == "重试 GPT"
            assert len(Document.written) == old
            shot(c.banner, "retry-gpt")
            complete.side_effect = None
            complete.return_value = "欢迎大家参加茶会。"
            c.banner.link.click()
            wait_for(lambda: c.state == "review")
            assert complete.call_count == requests + 2 and transcript.call_count == original + 1
            assert c.draft == complete.return_value and len(Document.written) == old
            preview.dismiss_btn.click()
        print("PASSED preview timeout/retained speech/explicit retry/no local substitution")
        requests = complete.call_count
        # A quota failure stops later cloud requests for both modes across restarts.
        complete.side_effect = account.api.PlanError("limit")
        transcript.return_value = "今天去散步。"
        for _ in range(2):
            hotkey()
            hotkey()
            wait_for(lambda: c.state == "idle")
            assert FakeTarget.written[-1] == "今天去散步。"
        assert complete.call_count == requests + 1 and account.load().paused == "limit"
        w.plan_btn.click()
        wait_for(settings.isVisible)
        assert settings.retry_btn.text() == "恢复使用"
        shot(settings, "plan-limit")
        settings.retry_btn.click()
        wait_for(lambda: not c.plan.task)
        welcome.assert_called_once()
        assert account.load().uses(True)
        settings.disconnect_btn.click()
        wait_for(lambda: not c.plan.task)
        revoked.assert_called_once()
        assert not account.load().signed_in
        settings.reject()
    print("PASSED simulated ChatGPT sign-in/model/toggles/direct/opt-out/table/limit/offline/retry/disconnect")


def check():
    w = c.window
    w.setAttribute(ui.Qt.WA_DontShowOnScreen)
    c.banner.setAttribute(ui.Qt.WA_DontShowOnScreen)
    w.show()
    wait_for(lambda: c.state == "idle")
    assert c.keys.record_key == "右 Alt" and not c.keys.insert_key
    assert w.cache.isChecked() and w.purge.isEnabled()
    shot(w, "home")
    hotkey()
    assert c.state == "recording"
    assert not w.cache.isEnabled() and not w.purge.isEnabled()
    shot(c.banner, "banner")
    shot(w, "recording")
    hotkey(cancel=True)
    assert not c.draft and c.state == "idle" and not FakeTarget.written
    assert not c.audio_cache.recent()
    hotkey()
    assert c.state == "recording" and c.banner.isVisible()
    hotkey()
    if c.state == "working":
        assert c.banner.bar.isVisible()
        shot(c.banner, "working")
    wait_for(lambda: c.state == "idle")
    assert c.source and c.draft and not c.pending and FakeTarget.written == [c.draft]
    assert c.banner.title.text() == "已发出 Ctrl + V"
    logs = Path(os.environ["LOCALAPPDATA"]) / "DayangVoice" / "diagnostics"
    log = next(logs.glob("alt-*.jsonl"))
    first_record = log.read_text()
    assert '"stage":"paste"' in first_record
    wait_for(lambda: "已缓存" in w.info.text())
    assert len(c.audio_cache.recent()) == 1
    saved = c.audio_cache.load()
    assert (saved.raw, saved.draft) == (c.source, c.draft)
    assert len(saved.samples) == len(test_audio)
    w.cache.setChecked(False)
    assert not c.banner.bar.isVisible()
    assert c.writer and c.writer.available
    print("source", c.source, "draft", c.draft, flush=True)
    assert "3点" in c.source and "4点" in c.source
    assert "4点" in c.draft and "3点" in c.draft
    shot(w, "done")
    shot(c.banner, "complete")
    w.source.click()
    assert w.editor.isReadOnly() and w.editor.toPlainText() == c.source
    w.draft.click()
    assert not w.editor.isReadOnly()
    c.finish(c.serial, c.source, c.draft, "重复结果")
    c.deliver(c.serial)
    assert len(FakeTarget.written) == 1
    w.clear.click()
    assert not w.editor.toPlainText() and not c.source and not c.draft
    w.smart.setChecked(False)
    # Simulate a switch while speaking and Alt+Tab held until after recognition.
    # No app/URL/selection is watched or bound when recording starts.
    with (patch.object(ui, "AssistTarget", side_effect=AssertionError("F8 only")),
          patch.object(ui, "DictationTarget", wraps=FakeTarget) as destination,
          patch.object(ui, "_keys_up", return_value=False) as released):
        hotkey()
        assert c.target is None
        hotkey()
        wait_for(lambda: c.state == "delivering" and released.called)
        destination.assert_not_called()
        released.return_value = True
        wait_for(lambda: c.state == "idle")
        destination.assert_called_once()
        assert len(FakeTarget.written) == 2 and FakeTarget.written.pop() == c.source
        assert c.banner.title.text() == "已发出 Ctrl + V" and not c.pending
        assert log.read_text() == first_record  # cache disabled
    with patch.object(FakeTarget, "insert", return_value=False):
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle")
    assert c.source == c.draft and c.pending and len(FakeTarget.written) == 1
    assert c.banner.link.text() == "复制成稿"
    shot(c.banner, "retained")
    with patch.object(c.app, "clipboard") as clipboard:
        clipboard.return_value.ownsClipboard.return_value = False
        c.banner.link.click()
        assert c.banner.title.text() == "复制未确认"
        clipboard.return_value.setText.reset_mock()
        clipboard.return_value.ownsClipboard.return_value = True
        c.banner.link.click()
        clipboard.return_value.setText.assert_called_once_with(c.draft)
        assert c.banner.title.text() == "仅复制到剪贴板"
    w.auto.setChecked(False)
    hotkey()
    assert c.target is None
    hotkey()
    wait_for(lambda: c.state == "idle")
    assert c.pending and len(FakeTarget.written) == 1
    w.auto.setChecked(True)
    w.clear.click()
    sample = "我觉得这个功能我们第一期先不要做得那么复杂，就是先做一个最基础的版本，然后呢，第一期先不要让用户选择，我们给他一个默认的就行了，后面再去考虑这个事情。"
    w.editor.setPlainText(sample)
    w.polish.click()
    wait_for(lambda: c.state == "idle")
    print("preview", c.draft, flush=True)
    assert c.previous and c.draft != sample and len(FakeTarget.written) == 1
    shot(w, "preview")
    w.polish.click()
    assert not c.previous and w.editor.toPlainText() == sample
    with patch.object(c.speech, "transcribe", return_value="首先核对。\n" + "下一段。" * 300):
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle")
        assert len(FakeTarget.written) == 2 and FakeTarget.written[-1] == c.source
    assert len(c.audio_cache.recent()) == 1
    w.cache.setChecked(True)
    with patch.object(ui.QMessageBox, "question", return_value=ui.QMessageBox.No):
        w.purge.click()
    assert not c.clearing and len(c.audio_cache.recent()) == 1
    with patch.object(ui.QMessageBox, "question", return_value=ui.QMessageBox.Yes):
        w.purge.click()
    wait_for(lambda: not c.clearing)
    assert not c.audio_cache.recent() and w.editor.toPlainText() == c.draft
    assert not log.exists()
    with patch.object(c.audio_cache, "save", side_effect=OSError("disk")):
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle" and "缓存失败" in w.info.text())
        assert len(FakeTarget.written) == 3 and FakeTarget.written[-1] == c.draft
    assert not c.audio_cache.recent()
    # One spoken paragraph, several hard breaks added by the writer. Only
    # automatic delivery is inline. Manual copying and cached draft keep them.
    raw = "请保留当前的编号。下一次讨论安排在周四。还需要准备哪些材料？"
    formatted = "请保留当前的编号。\n下一次讨论安排在周四。\n\n还需要准备哪些材料？"
    w.smart.setChecked(True)
    with (patch.object(c.speech, "transcribe", return_value=raw),
          patch.object(c, "dictation", return_value=(formatted, "规则整理", "", "")),
          patch.object(c.app, "clipboard") as clip):
        old_count = len(FakeTarget.written)
        hotkey()
        hotkey()
        wait_for(lambda: c.state == "idle" and "已缓存" in w.info.text())
        assert FakeTarget.written[old_count:] == [raw]
        assert c.audio_cache.load().draft == w.editor.toPlainText() == c.draft == formatted
        assert "分段稿" in c.banner.sub.text()
        shot(c.banner, "one-paragraph")
        w.copy.click()
        clip.return_value.setText.assert_called_once_with(formatted)
        assert FakeTarget.written[old_count:] == [raw]
    with patch.object(ui.QMessageBox, "question", return_value=ui.QMessageBox.Yes):
        w.purge.click()
    wait_for(lambda: not c.clearing)
    assert not c.audio_cache.recent()
    print("PASSED right Alt inline once / layout in editor, cache and manual copy", flush=True)
    print("PASSED handover/recording wave/cache on/off/clear/cancel/storage failure", flush=True)
    print("PASSED cancel/toggle/AI/review/auto once/late focus/key release/clipboard feedback/disabled/direct/preview/undo/multiline", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--qa-dir", type=Path, default=Path(r"D:\DayangVoice\qa"))
    out = parser.parse_args().qa_dir
    with wave.open(str(out / "speech-test.wav"), "rb") as f:
        assert (f.getnchannels(), f.getsampwidth(), f.getframerate()) == (1, 2, 16000)
        test_audio = np.frombuffer(f.readframes(f.getnframes()), dtype="<i2").astype(np.float32) / 32768
    app = QApplication([])
    app.setStyle("Fusion")
    app.setStyleSheet(ui.STYLE)
    app.setQuitOnLastWindowClosed(False)
    check_handover()
    with (TemporaryDirectory() as local, patch.dict(os.environ, LOCALAPPDATA=local),
          patch.object(ui, "DictationTarget", FakeTarget),
          patch.object(ui, "_keys_up", return_value=True),
          patch("voice_input.hotkeys._RightAltHook") as hook,
          patch("voice_input.hotkeys.user") as api,
          patch.object(ui.QSystemTrayIcon, "show"),
          patch.object(ui, "inputs", lambda: [(0, "麦克风 · 合成语音测试")]),
          patch.object(ui, "QSettings", side_effect=lambda *a: QSettings(str(Path(local) / "test.ini"), QSettings.IniFormat)),
          patch("voice_input.audio.sd.InputStream", FakeInput),
          patch("voice_input.audio.sd.query_devices", return_value={"default_samplerate": 48000})):
        hook.return_value.install.return_value = True
        api.RegisterHotKey.return_value = True
        api.GetAsyncKeyState.return_value = 0
        c = ui.Controller(app)
        c.window.smart.setChecked(True)
        c.window.auto.setChecked(True)
        try:
            check()
            check_native()
            check_assist()
            check_plan()
        finally:
            c.close()
            c.storage.shutdown(wait=True)
