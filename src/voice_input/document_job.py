"""One cancellable document request. The commit boundary is separate from generation."""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Callable

from . import assist
from .document_voice import Request, prepare
from .feishu import Session, Change, DocumentError
from .plan_api import PlanError
from .plan_text import fallback_message


@dataclass(frozen=True, repr=False)
class Outcome:
    text: str = ""
    origin: str = ""
    change: Change | None = None
    answer: bool = False
    undone: bool = False
    error: str = ""
    end_option: bool = False
    warning: str = ""
    retryable: bool = False


class DocumentJob:
    def __init__(self, request: Request, check: Callable, progress: Callable, trace=None):
        self.request, self.check, self.progress = request, check, progress
        self.trace = trace
        self._lock = Lock()
        self.sent = self.stopped = False

    def _event(self, stage, **fields):
        if self.trace:
            self.trace.event(stage, **fields)

    def cancel(self):
        with self._lock:
            if self.sent:
                return False
            self.stopped = True
            return True

    def dispatch(self):
        if self.stopped or not self.check():
            return False
        with self._lock:
            if self.stopped or self.sent:
                return False
            self.sent = True
        self._event("dispatch")
        self.progress("正在写入并核对飞书")
        return True

    def run(self, writer_factory):
        text = origin = ""
        code = "target"
        retryable = False
        try:
            if self.stopped or not self.check():
                raise DocumentError("光标或页面已变化，已停止。")
            self._event("open")
            code = "document"
            session = Session.open(self.request.url)
            code = "request"
            plan = prepare(self.request, session)
            self._event("plan", mode=plan.mode)
            if plan.mode == "undo":
                session.undo(self.request.last, self.dispatch)
                self._event("done", mode=plan.mode)
                return Outcome(undone=True)
            code = "target"
            if self.stopped or not self.check():
                raise DocumentError("输入位置已变化，未发送文档片段。")
            code = "unavailable"
            writer, origin = writer_factory()
            self._event("generate", mode=plan.mode, source="cloud" if getattr(writer, "cloud", False) else "local")
            self.progress(origin + " 正在整理")
            text = plan.generate(writer, self.trace)
            self._event("validate", mode=plan.mode)
            code = "format"
            edit = plan.edit(text)
            if edit is None:
                self._event("done", mode=plan.mode)
                return Outcome(text, origin, answer=True)
            warning = assist._check_facts(self.request.spoken, plan.subject, text)
            if plan.mode == "replace" and warning:
                raise DocumentError(warning + "已保留改写稿，未替换原文。")
            self.progress("正在核对原文档")
            code = "document"
            change = session.write(edit, self.dispatch)
            self._event("done", mode=plan.mode)
            return Outcome(text, origin, change, warning=warning)
        except PlanError as exc:
            code = exc.code
            retryable = code in ("timeout", "network", "unavailable", "incomplete")
            reason = fallback_message(exc.code) + "，未写入。"
        except assist.OutputError as exc:
            code, reason = exc.code, str(exc)
        except ValueError as exc:
            reason = str(exc) if isinstance(exc, DocumentError) or type(exc) is ValueError else ""
            if not self.request.selected and not text and reason.startswith(("没有唯一对应的段落", "未读到光标")):
                self._event("plan", code="position")
                return Outcome(error=reason, end_option=True)
        except Exception:
            code = "unexpected"
            reason = ""
        if self.sent:
            code = "write_unknown"
            reason = "提交结果未确认，请先检查原文档，未自动重发。"
        self._event("failed", code=code)
        return Outcome(text, origin, error=reason or "本次协作未完成，口述已留在声笺。",
                       retryable=retryable and not self.sent
                       and origin == "ChatGPT" and not text and not self.stopped)
