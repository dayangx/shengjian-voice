"""Synthetic dictation and F8 inputs, never consult a Windows account."""
import unittest
from unittest.mock import Mock

from voice_input.app import Controller
from voice_input.plan_api import PlanError
from voice_input.plan_text import safe_dictation


class PlanTextTests(unittest.TestCase):
    def setUp(self):
        c = self.c = Mock(remote=True, apply_allowed=True, serial=1, alive=True)
        c.cancelled.return_value = False
        c.target.verified = True
        c.target.selected = ""
        self.invoke = c.plan.account.complete
        self.writer = c.local_writer.return_value
        self.writer.available = True
        self.writer.used_ai = True
        self.writer.cloud = False
        self.writer.rewrite.return_value = "日程不变。"

    def test_light_edit_vs_meaning_change(self):
        for raw, draft in (
            ("嗯，今天写一份文档。", "今天写一份文档。"),
            ("能帮我记一下吗。", "能帮我记一下吗？"),
            ("请在非书文档里确认。", "请在飞书文档里确认。"),
            ("我想想，然后呢，其实还没定。", "我想想，其实还没定。"),
        ):
            self.assertTrue(safe_dictation(raw, draft))
        for raw, draft in (
            ("请明天上午买股票。", "请明天上午卖股票。"),
            ("合同由李明签字。", "合同由李铭签字。"),
            ("不能撤销。", "能撤销。"), ("还没定。", "已确定。"),
            ("先给5%用户试用。", "先给50%用户试用。"),
            ("给小林发，不要发给小陈。", "给小陈发，不要发给小林。"),
            ("帮我查资料。", "以下是资料。"), ("下周开会。", "明天开会。"),
            ("原话是「非书文档」。", "原话是「飞书文档」。"),
        ):
            self.assertFalse(safe_dictation(raw, draft))
            self.invoke.return_value = draft
            direct, mode, _, suggestion = Controller.dictation(self.c, 1, raw)
            self.assertNotEqual(mode, "ChatGPT 校对")
            self.assertNotEqual(direct, draft)
            self.assertEqual(suggestion, draft)

    def test_no_audio_cache_or_prior_history_sent(self):
        self.invoke.return_value = "日程不变。"
        self.c.source = "旧稿"
        self.c.selection = "无关信息"
        self.assertEqual(Controller.dictation(self.c, 1, "日程不变。")[:2], ("日程不变。", "ChatGPT 校对"))
        kw = self.invoke.call_args.kwargs
        self.assertEqual(set(kw), {"assist", "instructions", "text", "timeout", "cancel"})
        self.assertFalse(kw["assist"])
        self.assertEqual(kw["text"], "日程不变。")
        self.assertNotIn("旧稿", kw["instructions"])
        self.writer.rewrite.assert_not_called()

    def test_dictation_can_fallback_but_f8_respects_the_selected_model(self):
        self.invoke.side_effect = PlanError("network")
        self.assertIn("网络", Controller.dictation(self.c, 1, "日程不变。")[2])
        self.writer.rewrite.assert_called_once()
        self.invoke.side_effect = PlanError("limit")
        with self.assertRaisesRegex(PlanError, "limit"):
            Controller.compose(self.c, 1, "帮我写个通知，周五茶会。", "")
        self.writer._generate.assert_not_called()
        self.assertEqual(self.invoke.call_count, 2)

    def test_timeout_or_invalid_reply_does_not_switch_to_local_or_repeat(self):
        with self.assertRaisesRegex(PlanError, "timeout"):
            self.invoke.side_effect = PlanError("timeout")
            Controller.compose(self.c, 1, "写一份对照表和新手指南。", "")
        self.assertEqual(self.invoke.call_args.kwargs["timeout"], 90)
        self.invoke.assert_called_once()
        self.invoke.side_effect = None
        self.invoke.return_value = ""
        with self.assertRaises(ValueError):
            Controller.compose(self.c, 1, "写一段介绍。", "")
        self.c.remote = False
        self.c.plan.account.profile.wants.return_value = True
        self.c.plan.account.profile.paused = "expired"
        with self.assertRaisesRegex(PlanError, "expired"):
            Controller.compose(self.c, 1, "写一段介绍。", "")
        self.c.local_writer.assert_not_called()
        self.c.plan.account.profile.wants.return_value = False
        self.writer._generate.return_value = "这是一次展览。"
        self.assertEqual(Controller.compose(self.c, 1, "写一段介绍。", "").origin, "本机")
        self.assertEqual(self.invoke.call_count, 2)

    def test_only_current_verified_selection_can_be_shared(self):
        self.c.target.selected = "这段文字只保留数字 3。"
        self.invoke.return_value = "保留 3。"
        r = Controller.compose(self.c, 1, "精简这段话。", self.c.target.selected)
        self.assertEqual(r.kind, "replace")
        self.assertIn(self.c.target.selected, self.invoke.call_args.kwargs["text"])
        self.c.target.verified = False
        self.assertTrue(self.invoke.call_args.kwargs["cancel"]())
        self.writer._generate.return_value = "保留 3。"
        with self.assertRaisesRegex(ValueError, "选区无法复核"):
            Controller.compose(self.c, 1, "精简这段话。", self.c.target.selected)
        self.c.local_writer.assert_not_called()
        self.invoke.assert_called_once()

    def test_answer_and_table_use_same_preview_guards(self):
        self.invoke.return_value = "可以在工具栏找到。"
        r = Controller.compose(self.c, 1, "怎么插入表格？", "")
        self.assertEqual(r.kind, "answer")
        self.invoke.return_value = "|项目|日期|\n|---|---|\n|验收|周四|"
        r = Controller.compose(self.c, 1, "插入一个表格，分析验收计划。", "")
        self.assertEqual(r.table_rows[1], ("验收", "周四"))
        self.assertEqual(r.origin, "ChatGPT 订阅")
        self.assertNotIn("本机生成", r.warning)
        self.assertEqual(self.invoke.call_count, 2)

    def test_unsafe_inputs_and_cancellation(self):
        with self.assertRaises(ValueError):
            Controller.compose(self.c, 1, "请总结原文。", "")
        self.invoke.assert_not_called()
        self.c.cancelled.return_value = True
        Controller.dictation(self.c, 1, "已取消的语音")
        self.invoke.assert_not_called()
        self.c.local_writer.assert_not_called()
