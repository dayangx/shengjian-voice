"""仅用模拟快照验证插入决策，不连接任何客户端。"""

import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from voice_input.target import Decision, InsertionGuard, TargetSnapshot


class InsertionGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.guard = InsertionGuard()
        self.target = TargetSnapshot(
            window_id="w1",
            document_id="chat1",
            control_id="input1",
            selection_start=0,
            selection_end=0,
            revision=0,
            writable=True,
        )

    def test_same_insertion_point_accepts_only_one_result(self) -> None:
        token = self.guard.start(self.target)
        result = self.guard.finish(token, replace(self.target), "你好")
        self.assertEqual(result, Decision.INSERT)
        self.assertEqual(self.guard.finish(token, self.target, "你好"), Decision.DISCARD)

    def test_target_changes_keep_a_draft(self) -> None:
        for change in (
            {"window_id": "w2"},
            {"document_id": "chat2"},
            {"control_id": "input2"},
            {"selection_start": 3, "selection_end": 3},
            {"selection_end": 3},
            {"writable": False},
            {"revision": 2},  # 例如光标移走又移回，两个快照中的坐标相同。
        ):
            with self.subTest(change=change):
                token = self.guard.start(self.target)
                current = replace(self.target, **change)
                result = self.guard.finish(token, current, "你好")
                retry = self.guard.finish(token, self.target, "你好")
                self.assertEqual(result, Decision.DRAFT)
                self.assertEqual(retry, Decision.DISCARD)

    def test_matching_but_unsafe_snapshots_still_keep_a_draft(self) -> None:
        for change in (
            {"window_id": None},
            {"document_id": " "},
            {"control_id": ""},
            {"selection_start": None, "selection_end": None},
            {"selection_start": -1, "selection_end": -1},
            {"selection_start": 2, "selection_end": 5},
            {"revision": None},
            {"revision": -1},
            {"writable": None},
            {"writable": False},
        ):
            with self.subTest(change=change):
                target = replace(self.target, **change)
                token = self.guard.start(target)
                self.assertEqual(self.guard.finish(token, target, "你好"), Decision.DRAFT)

    def test_missing_snapshot_at_either_end_keeps_a_draft(self) -> None:
        for start, end in ((None, self.target), (self.target, None), (None, None)):
            with self.subTest(start=start, end=end):
                token = self.guard.start(start)
                self.assertEqual(self.guard.finish(token, end, "你好"), Decision.DRAFT)

    def test_empty_final_result_consumes_token(self) -> None:
        for text in (None, "", " \n\t　"):
            with self.subTest(text=text):
                token = self.guard.start(self.target)
                self.assertEqual(self.guard.finish(token, None, text), Decision.DISCARD)
                retry = self.guard.finish(token, self.target, "你好")
                self.assertEqual(retry, Decision.DISCARD)

    def test_cancelled_request_discards_late_result(self) -> None:
        token = self.guard.start(self.target)
        self.guard.cancel(token)
        self.assertEqual(self.guard.finish(token, self.target, "你好"), Decision.DISCARD)

    def test_old_result_and_cancel_leave_latest_request_intact(self) -> None:
        old = self.guard.start(self.target)
        latest = self.guard.start(self.target)
        self.guard.cancel(old)
        self.assertEqual(self.guard.finish(old, self.target, "旧"), Decision.DISCARD)
        self.assertEqual(self.guard.finish(latest, self.target, "新"), Decision.INSERT)

    def test_concurrent_callbacks_allow_only_one_insert(self) -> None:
        token = self.guard.start(self.target)
        ready = Barrier(8, timeout=5)

        def callback() -> Decision:
            ready.wait()
            return self.guard.finish(token, self.target, "你好")

        with ThreadPoolExecutor(max_workers=8) as pool:
            callbacks = [pool.submit(callback) for _ in range(8)]
            results = [job.result() for job in callbacks]
        self.assertEqual(results.count(Decision.INSERT), 1)
        self.assertEqual(results.count(Decision.DISCARD), 7)
