"""F8 的飞书选区。读取选中文字和首次定位所需的少量邻文，不模拟复制。

替换须核对网页身份、可写性、两个范围端点与原文。所有 UIA 引用仅在观察
线程持有。仅在最初核对成功后保留原生写入需要的文档地址和定位依据。
"""
from __future__ import annotations

import ctypes as c
import time
from contextlib import ExitStack
from dataclasses import dataclass
from uuid import UUID

from . import win_target as win

MAX_SELECTION = 1000  # UTF-16 代码单元
_NEARBY = 150
_TEXT_PATTERN = UUID("32eba289-3583-42c9-9c59-3b6d9a1e9b6a").bytes_le
_DOCUMENT = 50030
win._bind(win._auto, "SysStringLen", c.c_uint, win.P)
win._bind(win._auto, "VariantClear", win.w.LONG, win.P)


class _Variant(c.Structure):
    _fields_ = [("vt", win.w.WORD), ("reserved", win.w.WORD * 3), ("data", win.P * 2)]


def _writable(stack, element, selected):
    # 文档的 Value 是地址，只读状态与正文无关。优先看当前范围的只读属性。
    read_only = None
    if win._uia_int(element, 21) != _DOCUMENT:
        value = win._value_pattern(stack, element, optional=True)
        if value:
            read_only = bool(win._uia_int(value, 5))
    if selected is None:
        return not read_only  # 仅限用户确认的插入，明确只读时仍禁止。
    attr = _Variant()
    try:
        if win._com(selected, 9, win.I(40015), c.pointer(attr)) >= 0:  # IsReadOnly
            if attr.vt != 11:  # 属性混合或不可用
                return False
            return not c.c_short.from_buffer(attr, 8).value and not read_only
        return read_only is False
    finally:
        win._auto.VariantClear(c.byref(attr))


def _range_text(selected):
    # GetText 接受显式上限，额外一格用于拒绝超长选区，不能拿截断内容覆盖原文。
    value = win.P()
    try:
        win._require(win._com(selected, 12, win.I(MAX_SELECTION + 1), c.pointer(value)) >= 0)
        units = win._auto.SysStringLen(value)
        if units > MAX_SELECTION:
            raise win._UnsafeTarget("选区过长，请缩短到 1000 字以内")
        win._require(value and units)
        try:
            text = c.wstring_at(value, units)
            text.encode("utf-16-le")  # 拒绝被截断的代理对，复核时也必须中止写入。
        except UnicodeError:
            raise win._UnsafeTarget("无法核对选区字符") from None
        if not text.strip() or any(ch in text for ch in ("\0", "\ufffc")):
            raise win._UnsafeTarget("请只选中需要处理的文字")
        return text
    finally:
        win._auto.SysFreeString(value)


def _range(stack, element):
    pattern = win._uia_ptr(stack, element, 14, win.I(10014), c.c_char_p(_TEXT_PATTERN), optional=True)
    if not pattern:
        return None
    ranges = win._uia_ptr(stack, pattern, 5)
    count = win._uia_int(ranges, 3)
    if count == 0:
        return None
    if count != 1:
        raise win._UnsafeTarget("请只选择一段连续文字")
    try:
        return win._uia_ptr(stack, ranges, 4, win.I(0)), pattern
    except OSError:
        raise win._UnsafeTarget("无法核对飞书原选区") from None


def _selection(stack, element, document):
    # 有些 Chromium 版本仅在 Document 上实现 TextPattern。无论来自哪一层，
    # 都要先确认范围属于此刻的焦点，不能借用其他段落遗留的选区。
    try:
        selected = _range(stack, element)
    except win._UnsafeTarget:
        raise
    except OSError:
        selected = None
    if selected is not None:
        return *selected, None
    if document is not None and element is not document:
        selected = _range(stack, document)
        if selected is not None:
            return *selected, element
    return None, None, None


def _nearby(stack, span, bounds, side):
    # Clone a range on each side. Moving a clone never calls Select/ScrollIntoView
    # and never changes the user's selection. side=0 is before, side=1 after.
    chunk = win._uia_ptr(stack, span, 3)  # Clone
    edge, fixed = win.I(side), win.I(1 - side)
    direction = 1 if side else -1
    relative = win._uia_int(span, 5, edge, bounds, edge) * direction
    win._require(relative <= 0)
    win._require(win._com(chunk, 15, fixed, span, edge) >= 0)  # MoveEndpointByRange
    moved = win._uia_int(chunk, 14, edge, win.I(0), win.I(direction * _NEARBY))  # Character
    win._require(0 <= moved * direction <= _NEARBY)
    win._require(moved or relative == 0)  # A stuck endpoint cannot establish a document edge.
    if win._uia_int(chunk, 5, edge, bounds, edge) * direction > 0:
        win._require(win._com(chunk, 15, edge, bounds, edge) >= 0)
    win._require(win._uia_int(chunk, 5, fixed, span, edge) == 0)
    # Some providers silently promote Character to a larger unit. Never use
    # a prefix truncated away from the caret. Allow two UTF-16 units per char.
    value = win.P()
    try:
        win._require(win._com(chunk, 12, win.I(_NEARBY * 2 + 1), c.pointer(value)) >= 0)
        units = win._auto.SysStringLen(value)
        win._require(units <= _NEARBY * 2 and (not units or value))
        text = c.wstring_at(value, units) if units else ""
        text.encode("utf-16-le")
        win._require("\0" not in text)
        return text[:_NEARBY] if side else text[-_NEARBY:]
    finally:
        win._auto.SysFreeString(value)


def _context(span, pattern, child):
    try:
        with ExitStack() as stack:
            # If the selection came from the page, clamp both ends to the
            # editor's RangeFromChild so they cannot reach menus or comments.
            bounds = (win._uia_ptr(stack, pattern, 4, child) if child is not None
                      else win._uia_ptr(stack, pattern, 7))  # get_DocumentRange
            return _nearby(stack, span, bounds, 0), _nearby(stack, span, bounds, 1)
    except (OSError, UnicodeError):
        # Keep the verified selection usable even on providers without range moves.
        return None


def _belongs(stack, automation, selected, element, pid):
    owner = win._uia_ptr(stack, selected, 11)  # TextRange.GetEnclosingElement
    walker = None
    for _ in range(40):
        if win._uia_int(owner, 20) != pid or win._uia_int(owner, 35):
            break
        if win._uia_int(automation, 3, element, owner):  # CompareElements
            return
        if win._uia_int(owner, 21) == _DOCUMENT:
            break
        classes = win._uia_string(owner, 30).lower()
        if any(word in classes for word in ("comment", "reply", "search", "chat-input", "omnibox")):
            break
        if walker is None:
            walker = win._uia_ptr(stack, automation, 16)
        owner = win._uia_ptr(stack, walker, 3, owner)
    raise win._UnsafeTarget("选区不属于当前飞书正文")


@dataclass(repr=False)
class _Point:
    page: win._EditorPoint
    span: win.P | None
    nonempty: bool = False
    original: str = ""

    def matches(self, automation, other):
        # 先核对身份和位置，再读取同一范围的文字。异地出现相同文字也不能放行。
        if not self.page.matches(automation, other.page):
            raise win._UnsafeTarget("飞书页面或输入框已变化")
        if self.span is None or other.span is None:
            if self.span is not other.span:
                raise win._UnsafeTarget("原选区或插入点已变化")
            return True
        if (self.nonempty != other.nonempty or any(
                win._uia_int(self.span, 5, win.I(end), other.span, win.I(end)) != 0
                for end in (0, 1))):
            raise win._UnsafeTarget("原选区或插入点已变化")
        if self.nonempty and self.original != _range_text(other.span):
            raise win._UnsafeTarget("原选中文字已变化")
        return True


class _SelectionWatch(win._EditorWatch):
    def __init__(self, focus, desktop, *, insertion_only=False, address_hash=None):
        self.selected = ""
        self.selection_unknown = True
        self.native_url = None
        self.nearby = None
        self.insertion_only = insertion_only
        self.address_hash = address_hash
        self.located = False
        self.saw_selection = False
        self._began = time.monotonic()
        super().__init__(focus, desktop)

    def _check_focus(self, focus):
        if self.failed:
            raise win._UnsafeTarget("选区检查已结束")
        win._checked_focus(focus)
        if not self._started.is_set() and time.monotonic() - self._began >= .75:
            raise win._UnsafeTarget("读取选区超时")

    def _probe(self, stack, automation, focus):
        try:
            self._check_focus(focus)
            def remember_page(element):
                # A missing keyboard focus flag never authorizes insertion. Only
                # retain the original document hash for a later, explicit click.
                if not self._started.is_set() and not self.insertion_only:
                    page = win._editor_page(stack, automation, element, self._desktop, focus.pid)
                    self._check_focus(focus)
                    self.address_hash = page.address_hash
                    self.located = page.address_hash is not None

            element = win._focused_editor(stack, automation, focus, self._desktop,
                                          on_unsettled=remember_page)
            if element is None:
                # Missing selection ranges are fine. A different editor that only
                # appears after recording must never become the original target.
                raise win._UnsafeTarget("未确认飞书输入框，请复制结果")
            capture = not self._started.is_set() and not self.insertion_only
            page = win._editor_page(stack, automation, element, self._desktop, focus.pid,
                                    native=capture)
            if self.address_hash is not None and page.address_hash != self.address_hash:
                raise win._UnsafeTarget("飞书文档已切换，请回到原文档")
            span, pattern, child = _selection(stack, element, page.document)
            point = _Point(page, span)
            if span is not None:
                if self._started.is_set() and self.selection_unknown:
                    raise win._UnsafeTarget("飞书选区信息已变化")
                _belongs(stack, automation, span, element, focus.pid)
                distance = win._uia_int(span, 5, win.I(0), span, win.I(1))
                win._require(distance <= 0)
                point.nonempty = distance < 0
                if point.nonempty:
                    self.saw_selection = True
                    if self.insertion_only:
                        raise win._UnsafeTarget("请先取消选区，避免覆盖文字")
                if point.nonempty and page.address_hash is None:
                    raise win._UnsafeTarget("未确认飞书文档地址")
            self._check_focus(focus)
            if not self._started.is_set():
                self.selection_unknown = span is None
                if point.nonempty:
                    text = _range_text(span)
                    self._check_focus(focus)
                    self.selected = point.original = text
            if not _writable(stack, element, span):
                raise win._UnsafeTarget("未确认选区可写，结果可复制")
            if page.native_url:
                if span is not None:
                    self.nearby = _context(span, pattern, child)
                self._check_focus(focus)
                if hash(win._uia_string(win._value_pattern(stack, page.document), 4)) != page.address_hash:
                    raise win._UnsafeTarget("飞书文档已切换，请回到原文档")
                self.native_url = page.native_url
            if not self._started.is_set():
                self.address_hash = page.address_hash
                self.located = page.address_hash is not None
            return point
        except win._UnsafeTarget:
            raise
        except (OSError, UnicodeError):
            raise win._UnsafeTarget("无法核对飞书原选区") from None


class AssistTarget(win.CaptureTarget):
    """F8 开始时捕获。失焦仍保留首次选区供预览，但禁止复用文档定位信息。"""

    def __init__(self, owner_hwnd=None, *, original=None, direct: bool = False):
        self._original = original
        super().__init__(owner_hwnd, watch_clipboard=not direct)

    def _native_state(self, focus):
        # 只对飞书文档读取选区。其余原生编辑框可用右 Alt，F8 只留预览。
        if focus.kind == "edit" or focus.kind.startswith(("richedit", "windowsforms10.edit.")):
            raise win._UnsafeTarget("当前焦点不在飞书正文")
        return None

    def _watch_document(self, host):
        original = self._original
        if original is None:
            return _SelectionWatch(self._focus, desktop=host == "desktop")
        if (not original.can_reselect or not self._focus.same_control(original._focus)
                or original._web._desktop != (host == "desktop")):
            raise win._UnsafeTarget("请回到原飞书文档的正文")
        return _SelectionWatch(self._focus, desktop=host == "desktop", insertion_only=True,
                               address_hash=original._web.address_hash)

    @property
    def native_url(self) -> str | None:
        """最初确认的文档地址。仅有文档地址并不能确定插入位置。"""
        return self._web.native_url if self.verified else None

    @property
    def native_anchor(self) -> tuple[str, str, str] | None:
        """首次定位的原文档和两侧邻文。保留空行，不含选中文字。"""
        url = self.native_url
        if not url or self._web.nearby is None:
            return None
        return url, *self._web.nearby

    def verify_native(self, url: str) -> bool:
        """提交前复核最初的文档、焦点和选区。等待 UIA 观察线程，宜在后台调用。"""
        return bool(url and self.native_url == url and self._web.check() and self.native_url == url)

    def arm_preview(self) -> bool:
        """原生地址不可用时，在原观察对象上启用预览粘贴。不能重置已有基线。"""
        if self._sequence is not None or not self.verified or self.native_url:
            return False
        self.poll()
        if not self.verified:
            return False
        try:
            self._capture_clipboard_sequence()
        except win._UnsafeTarget as error:
            self._reason = str(error)
            self.close()
            return False
        if not self._web.check():
            self.close()
            return False
        self.poll()
        return self.verified

    @property
    def can_reselect(self):
        return (self._original is None and not self._used and self._web is not None
                and self._web.located and not self._web.saw_selection and not self.selected)

    def at_current_cursor(self):
        """Only after the user's separate click; never reuse a replacement selection."""
        if not self.can_reselect:
            raise win._UnsafeTarget("请检查原选区")
        self.close()
        return AssistTarget(self._owner, original=self)

    @property
    def pending_check(self):
        return not self._invalid and self._web is not None and not (
            self._web.ready or self._web.failed)

    def _on_event(self, hook, event, hwnd, obj, child, thread, when):
        super()._on_event(hook, event, hwnd, obj, child, thread, when)
        if not self._invalid and hwnd in (self._focus.control, self._focus.window) and (
            event == 0x8014 or (event == 0x800B and obj == -8)
        ):
            # 只在插入时容忍光标自身重报。正文选区变化、替换时的移动仍永久阻断。
            if obj == -8 and self._web is not None and self._web.ready and not self.selected:
                return
            self._invalid = True
            self._reason = "原选区已变化" if event == 0x8014 else "原光标位置已变化"
        if self._invalid and self._web is not None:
            self._web.close()

    @property
    def selected(self) -> str:
        return self._web.selected if self._web is not None else ""

    @property
    def selection_unknown(self) -> bool:
        """飞书未提供选区。调用者须提示用户确认没有选中文字后再粘贴。"""
        return self._web is not None and self._web.selection_unknown

    @property
    def verified(self) -> bool:
        return self._web is not None and self.auto_allowed

    def _allows_insert(self, html: bytes | None) -> bool:
        # 表格仅用于确认后的创作，改写选区仍只接受纯文本。
        return self.verified and (html is None or not self.selected)
