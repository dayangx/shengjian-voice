"""判断一条口述的最终结果能否写入原插入点。这里不执行输入或发送。"""

from dataclasses import dataclass
from enum import StrEnum
from threading import Lock


class Decision(StrEnum):
    INSERT = "insert"
    DRAFT = "draft"
    DISCARD = "discard"


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    """当前输入目标。未知字段留空，标识只需在本次口述期间稳定且唯一。

    revision 是变化序号。焦点、光标、选区、可写性或内容一旦变化就要递增，
    即使随后恢复原状。无法持续观察时应传 None。
    """

    window_id: str | None = None
    document_id: str | None = None  # 文档或会话的标识
    control_id: str | None = None
    selection_start: int | None = None
    selection_end: int | None = None
    revision: int | None = None
    writable: bool | None = None

    def is_insertion_point(self) -> bool:
        """只有确定可写、定位完整且没有选中文字时，才允许尝试插入。"""
        identifiers = (self.window_id, self.document_id, self.control_id)
        numbers = (self.selection_start, self.selection_end, self.revision)
        return (
            self.writable is True
            and all(isinstance(item, str) and item.strip() for item in identifiers)
            and all(type(item) is int and item >= 0 for item in numbers)
            and self.selection_start == self.selection_end
        )


class InsertionGuard:
    """每次只跟踪最新一次口述。仅在内存中保存令牌和起始快照。"""

    def __init__(self) -> None:
        self._pending: tuple[object, TargetSnapshot | None] | None = None
        self._lock = Lock()

    def start(self, snapshot: TargetSnapshot | None) -> object:
        """返回本次口述的令牌，旧令牌立即失效。"""
        token = object()
        with self._lock:
            self._pending = (token, snapshot)
        return token

    def cancel(self, token: object) -> None:
        """只取消匹配的口述，避免迟到的取消事件影响下一次口述。"""
        with self._lock:
            if self._pending is not None and self._pending[0] is token:
                self._pending = None

    def finish(
        self, token: object, current: TargetSnapshot | None, text: str | None
    ) -> Decision:
        """只接收最终结果。调用方依据返回值处理文本，重复回调一律丢弃。"""
        with self._lock:
            if self._pending is None or self._pending[0] is not token:
                return Decision.DISCARD
            _, initial = self._pending
            self._pending = None  # 先消费令牌，草稿和空结果也不能重新触发插入。

            if not text or not text.strip():
                return Decision.DISCARD
            if (
                initial is not None
                and current is not None
                and initial.is_insertion_point()
                and current.is_insertion_point()
                and initial == current
            ):
                return Decision.INSERT
            return Decision.DRAFT
