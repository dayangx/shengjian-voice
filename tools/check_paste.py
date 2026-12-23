"""Exercise right Alt delivery in offscreen Qt editors, never the user's desktop.

Use the production Unicode buffer and key sequence. Replace the OS clipboard,
foreground and injected keys with private Qt equivalents in this process.
"""
import ctypes
import os
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtGui import QTextListFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTextEdit

from voice_input import win_target as win
from voice_input.rewrite import dictation_paste_text


def numbered_editor(prefix):
    editor = QTextEdit()
    cursor = editor.textCursor()
    cursor.createList(QTextListFormat.Style.ListDecimal)
    for item in ("第一项", "第二项"):
        cursor.insertText(item)
        cursor.insertBlock()
    cursor.insertText(prefix)
    editor.setTextCursor(cursor)
    editor.document().setTextWidth(220)
    editor.document().clearUndoRedoStacks()
    return editor


def check_items(editor, third):
    doc = editor.document()
    items = doc.firstBlock().textList()
    assert items and doc.blockCount() == items.count() == 3
    assert [items.itemText(items.item(i)) for i in range(3)] == ["1.", "2.", "3."]
    assert [items.item(i).text() for i in range(3)] == ["第一项", "第二项", third]


def check():
    app = QApplication(["paste-test", "-platform", "offscreen"])
    if app.platformName() != "offscreen":
        raise RuntimeError("Offscreen clipboard required")
    clipboard = app.clipboard()
    first = QPlainTextEdit("最初窗口")
    second = QPlainTextEdit("保留这段。替换这里")
    current = first
    owner = 3

    def focus():
        handle = id(current)
        return win._Focus(handle, handle, os.getpid() + 1, 1, "qt", None)

    def set_owner(hwnd, pointer):
        assert hwnd == owner
        ctypes.cast(pointer, ctypes.POINTER(win.D)).contents.value = os.getpid()
        return 1

    def copy(fmt, memory):
        assert fmt == 13
        ptr = win._kernel.GlobalLock(memory)
        assert ptr
        try:
            clipboard.setText(ctypes.wstring_at(ptr))
        finally:
            win._kernel.GlobalUnlock(memory)
        # SetClipboardData would normally transfer ownership to Windows.
        assert not win._kernel.GlobalFree(memory)
        return memory

    def send(count, keys, size):
        assert count == 4 and size == ctypes.sizeof(win._Input)
        assert [(key.kind, key.key.vk, key.key.flags) for key in keys] == [
            (1, 17, 0), (1, 86, 0), (1, 86, 2), (1, 17, 2)]
        QTest.keyClick(current, Qt.Key_V, Qt.ControlModifier)
        return count

    with (patch.object(win, "_u") as system, patch.object(win, "_focus", side_effect=focus),
          patch.object(win, "_focused_password", return_value=False)):
        system.GetWindowThreadProcessId.side_effect = set_owner
        system.GetAsyncKeyState.return_value = 0
        system.OpenClipboard.side_effect = [0, 1]
        system.SetClipboardData.side_effect = copy
        system.GetClipboardSequenceNumber.return_value = 0
        system.GetClipboardOwner.return_value = owner
        system.SendInput.side_effect = send
        target = win.DictationTarget(owner)
        current = second
        cursor = second.textCursor()
        cursor.setPosition(5)
        cursor.movePosition(cursor.MoveOperation.End, cursor.MoveMode.KeepAnchor)
        second.setTextCursor(cursor)
        text = "中文😀\n下一行"
        assert target.insert(text), target.reason
        assert first.toPlainText() == "最初窗口"
        assert second.toPlainText() == "保留这段。" + text
        assert not target.insert("重复")
        system.SendInput.assert_called_once()
        QTest.keyClick(second, Qt.Key_Z, Qt.ControlModifier)
        assert second.toPlainText() == "保留这段。替换这里"

        # A long sentence should wrap visually without creating any list siblings.
        first_part = "这次读书会有 12 位新成员，活动安排在周末。" * 6
        middle = "请先确认 3 个小组的 Zoom 链接，并留出 15 分钟交流。" * 5
        last = "讨论结束后，大家一起整理笔记和问题。😀"
        source = first_part + middle + last
        draft = first_part + "\n" + middle + "\n\n" + last
        system.OpenClipboard.side_effect = None
        system.OpenClipboard.return_value = 1
        for prefix in ("", "会议安排。"):
            current = numbered_editor(prefix)
            check_items(current, prefix)
            system.SendInput.reset_mock()
            target = win.DictationTarget(owner)
            assert target.insert(dictation_paste_text(source, draft)), target.reason
            system.SendInput.assert_called_once()
            check_items(current, prefix + source)
            current.document().size()  # Force layout of the offscreen document.
            assert current.document().lastBlock().layout().lineCount() > 1
            QTest.keyClick(current, Qt.Key_Z, Qt.ControlModifier)
            check_items(current, prefix)
    print("PASS offscreen Qt: switch, selection, Unicode, newlines, paste once, undo")
    print("PASS offscreen Qt: numbered third item, empty and prefixed, visual wrap, undo")


if __name__ == "__main__":
    check()
