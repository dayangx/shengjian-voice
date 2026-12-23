"""Run real, local inference as well by setting DAYANG_TEST_WRITER to its folder."""

from http.client import HTTPConnection
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import Mock, patch

from tools.review import cases, review
from voice_input.rewrite import Writer, automatic_safe, basic_cleanup, dictation_paste_text


# Synthetic monologue with an abrupt change of subject and no sentence breaks.
_TRIP = (
    "明天我们准备去山里露营，车票已经买好了，帐篷还放在朋友那里，晚上我过去拿一下，顺便确认他能不能一起来，"
    "天气预报说有小雨，我们多带两件雨衣，如果雨一直不停，我们就去附近的博物馆，不要把行程排得太满，"
    "另外我想聊聊上次拍的那组照片，我觉得日落的那几张很好看，准备洗出来送给爸妈，"
    "他们还不知道这件事，先不要告诉他们。"
)

_NEWSLETTER = (
    "嗯，我我想整理一份社团的简报。有哪些材料呢？啊我想用社员的绘画啊呃诗歌啊、照片啊、游记啊等等，"
    "把它们整理成一份，啊整整理成一份小报。接下来呢去主要任务是在今年6月份之前选好稿件。"
    "整体来说我还没有定下印刷的日期呃嗯。"
)

_EXHIBIT = (
    "这次展览想吸引大家众的注意力。比如说比如说等了3天5天，"
    "同学们带来了被被被。修复被修复的这些这个这个老照片。"
    "后来我发现已他们已经做好了相框。如果。灯光还没调好。我们就先不开放。"
)


class DictationPasteTests(unittest.TestCase):
    def test_long_local_draft_keeps_every_sentence_in_one_item(self):
        raw = _TRIP * 3
        draft = basic_cleanup(raw)
        self.assertIn("\n", draft)
        self.assertEqual(dictation_paste_text(raw, draft), draft.replace("\n", ""))

    def test_no_extra_item_or_line_break_from_paragraph_separators(self):
        source = "先准备 12 份。其次，36 份也未必够。仍有疑问吗？"
        for separator in ("\r\n", "\n\n", "\r", "\u2028", "\u2029", "\x85", "\n \t\n"):
            draft = separator + source.replace("。", "。" + separator) + separator
            self.assertEqual(dictation_paste_text(source, draft), source)

    def test_word_boundaries_and_original_spacing(self):
        raw = "听 New York。支持 10 20 这两个值。All done. Next?"
        draft = "听 New\nYork。\n支持 10\r\n20 这两个值。\nAll done.\n\nNext?"
        self.assertEqual(dictation_paste_text(raw, draft), raw)
        self.assertEqual(dictation_paste_text("无换行", " a  b！  "), " a  b！  ")

    def test_preserve_source_with_its_own_layout(self):
        for text in ("上行。\n下行。", "A\r\nB", "标题\u2028说明"):
            self.assertEqual(dictation_paste_text(text, text), text)

    def test_accented_words_do_not_join_or_add_spaces_between_chinese_words(self):
        source = "café numéro。保持原意。"
        self.assertEqual(dictation_paste_text(source, "café\nnuméro。\n保持\n原意。"), source)


class BasicCleanupTests(unittest.TestCase):
    def test_spoken_restarts_across_recognizer_stops(self):
        expected = ("这次展览想吸引大家的注意力。比如说，等了3天、5天，"
                    "同学们带来了被修复的这些老照片。"
                    "后来我发现他们已经做好了相框。如果灯光还没调好，我们就先不开放。")
        self.assertEqual(basic_cleanup(_EXHIBIT), expected)
        self.assertEqual(basic_cleanup(expected), expected)
        self.assertTrue(automatic_safe(_EXHIBIT, expected))
        for word, changed in (("3天、5天", "3到5天"), ("5天", "6天"), ("还没", "已经"),
                              ("不开放", "开放"), ("如果", "因为"), ("大家", "观众")):
            self.assertFalse(automatic_safe(_EXHIBIT, expected.replace(word, changed)))

    def test_fragment_and_connection_repairs(self):
        for source, expected in (
            ("要把把把把。画挂上去。然后呢。我们就可以回家了。", "要把画挂上去。然后呢，我们就可以回家了。"),
            ("过了七年八年，桥还在。", "过了七年、八年，桥还在。"),
            ("等了15分钟20分钟30分钟。", "等了15分钟、20分钟、30分钟。"),
            ("老师读了一。遍课文。但是。我们没听清。", "老师读了一遍课文。但是我们没听清。"),
            ("原来已自己已经学会了。", "原来自己已经学会了。"),
            ("虽然天很冷。大家还是准时到了。", "虽然天很冷，大家还是准时到了。"),
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), expected)
                self.assertTrue(automatic_safe(source, expected))

    def test_ambiguous_starts_repetitions_and_incomplete_endings_are_preserved(self):
        for source in (
            "他被被子盖住了。把把手拧紧。", "一天一天地练，一年一年地等。", "别影响大家众筹的积极性。",
            "大家众说纷纭。", "旧照片被修复。被修复的还有一张海报。", "这里有这些这个月送来的老照片。",
            "这件事不只被一人被一人提过。", "比如说话声音太小就听不清。", "请读出数字一。", "我只说了一。",
            "我已经自己检查过，自己已经签字。", "如果没有。就业机会就少了。", "然后呢？还有呢？",
            "活动原话是“被被被。修复被修复的画”，这几个字都要保留。", "他说「吸引大家众的注意」。",
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), source)
        self.assertFalse(automatic_safe("我只说了一。", "我只说了一句。"))
        self.assertFalse(automatic_safe("我只说了一。", "我只说了。"))
        self.assertFalse(automatic_safe("这幅画被重新上色的部分。", "这幅画被上色的部分。"))

    def test_confirmed_combat_stats_only(self):
        for source, expected in (
            ("这个战士在对战里主要还是围绕着工资啊、护甲呀等等的属性去设计。",
             "这个战士在对战里主要还是围绕着攻击和护甲等等的属性去设计。"),
            ("战士围绕着公字和护甲。", "战士围绕着攻击和护甲。"),
            ("卡牌的主要属性是公鸡与护甲。", "卡牌的主要属性是攻击与护甲。"),
            ("战斗机制包括工资、护甲。", "战斗机制包括攻击、护甲。"),
            ("这里的战士不该太灵巧。他整体应该还是围绕着工资啊、护甲呀等属性。",
             "这里的战士不该太灵巧。他整体应该还是围绕着攻击和护甲等属性。"),
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), expected)
                self.assertTrue(automatic_safe(source, expected))
                self.assertFalse(automatic_safe(source, expected.replace("护甲", "防御")))
                self.assertFalse(automatic_safe(source, expected.replace("攻击", "高攻击")))
        for source in (
            "战士的工资和护甲补贴。", "提高员工工资和护甲预算。", "战士职业的工资要提高。",
            "战士待遇围绕着工资和护甲。", "战士不喜欢公鸡和护甲。", "战士围绕工资和护甲补贴讨论。",
            "卡牌包含宠物，主要围绕公鸡和护甲。", "战士的核心属性是公鸡护甲。",
            "战士休假了。现在围绕工资和护甲讨论。", "这次围绕工资和护甲做设计。",
            "战士的薪水调整。他整体应该还是围绕着工资和护甲讨论。",
            "战士技能。换个话题。他整体应该还是围绕着工资和护甲。",
            "战士围绕工资和生命。", "战士的属性不是工资和护甲。",
            "她说“战士的属性是工资和护甲。”", "战士围绕着「公字和护甲」。",
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), source)
                changed = source.replace("工资", "攻击").replace("公字", "攻击").replace("公鸡", "攻击")
                self.assertFalse(automatic_safe(source, changed))

    def test_cluster_and_demonstrative_boundaries(self):
        self.assertEqual(basic_cleanup("嗯，啊，嗯，那我们继续吧。"), "那我们继续吧。")
        self.assertEqual(basic_cleanup("这个这个项目还要继续。"), "这个项目还要继续。")
        phrase = "不要改这个，这个是我的地址。"
        self.assertEqual(basic_cleanup(phrase), phrase)
        self.assertFalse(automatic_safe(phrase, "不要改这个是我的地址。"))

    def test_long_disfluent_dictation_without_model(self):
        result = basic_cleanup(_NEWSLETTER)
        self.assertEqual(result, "我想整理一份社团的简报。有哪些材料呢？我想用社员的绘画、诗歌、照片、游记等等，"
                         "把它们整理成一份小报。\n接下来呢，主要任务是在今年6月份之前选好稿件。"
                         "整体来说，我还没有定下印刷的日期。")
        self.assertTrue(automatic_safe(_NEWSLETTER, result))
        self.assertEqual(basic_cleanup(result), result)
        for altered in (result.replace("6月", "7月"), result.replace("没有", "已经"),
                        result.replace("照片、", ""), result.replace("主要任务", "首要任务")):
            self.assertFalse(automatic_safe(_NEWSLETTER, altered))

    def test_clear_restarts_lists_and_filled_pauses(self):
        for source, expected in (
            ("OK这是第一次。然后呢去核心目标是在下周完成。", "OK，这是第一次。然后呢，核心目标是在下周完成。"),
            ("然后呢去核心区办事。", "然后呢，去核心区办事。"),
            ("嗯，我觉得啊我觉得这些材料啊呃应该够了。", "我觉得这些材料应该够了。"),
            ("把它做成一个啊做做成一个小模型。", "把它做成一个小模型。"),
            ("可以写成一篇，呃，写成一篇短文。", "可以写成一篇短文。"),
            ("计划编编成一本书。", "计划编成一本书。"),
            ("比如红色啊黄色啊蓝色啊等等。", "比如红色、黄色、蓝色等等。"),
            ("带上帽子啊、毛巾啊、水壶啊，明天出发呃嗯。", "带上帽子、毛巾、水壶，明天出发。"),
            ("名字叫 Blue Bird对呃嗯。", "名字叫 Blue Bird。对。"),
            ("明天还要核对呃嗯。", "明天还要核对。"),
            ("一共是5对呃嗯。", "一共是5对。"),
            ("不，呃，要等下一班。", "不，要等下一班。"),
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), expected)
                self.assertTrue(automatic_safe(source, expected))

    def test_separates_long_introductions_and_actions_after_lists(self):
        source = ("关于下周的活动呢，我准备这样安排，就是我先在教室收齐同学们带来的旧报纸、"
                  "彩带、塑料瓶之类的材料再把它们分成三组。")
        expected = source.replace("安排，", "安排。").replace("材料再", "材料，再")
        self.assertEqual(basic_cleanup(source), expected)
        self.assertTrue(automatic_safe(source, expected))
        self.assertEqual(basic_cleanup("我收集了几种树叶、花瓣、果实等等的东西去把它们做成标本。"),
                         "我收集了几种树叶、花瓣、果实等等的东西，去把它们做成标本。")
        for text in (
            "我这么想，我就这么做。", "书本、铅笔、纸张等材料还没买齐。",
            "关于冬季活动呢，如果你也打算这样做，我准备先和几位志愿者确认他们是否有足够的时间来参加这次活动。",
        ):
            self.assertEqual(basic_cleanup(text), text)

    def test_answers_exclamations_and_terms_are_not_fillers(self):
        for source in (
            "嗯。", "嗯嗯。", "嗯，好的。", "嗯，我同意。", "嗯，我在。", "嗯，是。", "嗯，我不同意。",
            "你会来吗？嗯，我明天就到。", "啊！", "啊，太美了！", "啊哈，我知道了！", "好啊，来吧！",
            "啊这是怎么回事！", "就是就是！",
            "Blue Bird对。", "Blue Bird对别人有帮助。", "版本号 V3 对吗？",
            "快跑啊，快跑啊！", "他叫嗯哼，她叫啊青。", "呃逆就是打嗝。", "一个呃字也不能删。",
            "这件事特别特别重要。", "这个问题要一个一个解决。", "我想我想错了。", "这不是不对。",
            "把第一段写成一篇，第二段写成两篇。", "我们没有做成一个，做成了两个。",
            "他说“嗯，我我觉得这个这个很重要。”", "原话是「然后呢去核心目标是」和『啊呃』。",
            '她写了"然后呢呃我我"这几个字。', "书名是《苹果啊、香蕉啊》。",
        ):
            with self.subTest(source=source):
                self.assertEqual(basic_cleanup(source), source)

    def test_auto_insertion_rejects_ambiguous_deletions_even_after_cleanup(self):
        for source, altered in (
            ("嗯，我同意。", "我同意。"), ("啊，太好了！", "太好了！"), ("他叫嗯哼。", "他叫哼。"),
            ("然后呢去上海。", "然后呢，上海。"), ("然后呢去核心区开会。", "然后呢，核心区开会。"),
            ("啊我想说这特别特别重要。", "我想说这特别重要。"),
            ("嗯，周三开会，不对，周四。", "周四开会。"), ("不，呃，要发。", "不要发。"),
            ("呃，我我还没决定。", "我已经决定。"), ("他说“嗯，我想去。”", "他说“我想去。”"),
            ("他说“好，啊。”", "他说“好啊。”"), ("我觉得我觉得先别动。", "我觉得先不动。"),
        ):
            with self.subTest(source=source):
                self.assertFalse(automatic_safe(source, altered))

    def test_new_topic_and_classifier_pause(self):
        source = ("我想介绍一下工作室最近做的几个东西。第一个是一本呃很薄的小册子，"
                  "我们试了好几种纸，最后才选好。然后第二件是一本画册，我们还没决定"
                  "什么时候印刷，不过已经准备好了封面。")
        result = basic_cleanup(source)
        self.assertIn("一本很薄的小册子", result)
        self.assertIn("。\n然后第二件", result)
        self.assertTrue(automatic_safe(source, result))
        self.assertEqual(basic_cleanup("这是一个呃逆的例子。"), "这是一个呃逆的例子。")

    def test_repairs_fragments_without_losing_emphasis(self):
        source = ("然后呢呃几位同学走进自己的。教室。老师讲得比较的。慢，"
                  "我们真的是非常非常认真。她住在学校里。三年多了。")
        self.assertEqual(basic_cleanup(source),
                         "然后呢，几位同学走进自己的教室。老师讲得比较的慢，"
                         "我们真的是非常非常认真。她住在学校里三年多了。")
        for quote in ("然后呢？", "其实呃逆是打嗝。", "就是嗯哼这两个字。", "很特别。下周见！",
                      "这是我的。你拿另一本。", "你在吗？我没听见。", "不，要等人。"):
            self.assertEqual(basic_cleanup(quote), quote)

    def test_fallback_splits_at_clauses_and_topic_changes(self):
        result = basic_cleanup(_TRIP)
        self.assertIn("。\n另外", result)
        self.assertGreaterEqual(result.count("。"), 3)
        self.assertIn("如果雨一直不停，我们", result)
        self.assertTrue(automatic_safe(_TRIP, result))
        items = "一，二，三，四，五，六，七，八。"
        self.assertEqual(basic_cleanup(items), items)

    def test_reconnects_related_clauses(self):
        self.assertEqual(basic_cleanup("虽然外面下雨了。但是我们还是出发了。如果到得早。那就等一下。"),
                         "虽然外面下雨了，但是我们还是出发了。如果到得早，那就等一下。")
        self.assertEqual(basic_cleanup("即使他住在山里。五年多了。依然认不全这些植物。"),
                         "即使他住在山里五年多了，依然认不全这些植物。")
        self.assertEqual(basic_cleanup("如果没有。人就散了。你能来吗？"), "如果没有。人就散了。你能来吗？")

    def test_automatic_insertion_allows_only_hesitations_and_safe_punctuation(self):
        self.assertTrue(automatic_safe("嗯，我已经到。那里了，呃明天见。", "我已经到那里了。\n明天见。"))
        self.assertTrue(automatic_safe("然后呢呃我们去上课。", "然后呢，我们去上课。"))
        for source, draft in (
            ("周三，不对，周四。", "周四。"), ("先别动。", "先不动。"), ("还没定。", "待定。"),
            ("请等一下。", "请等下。"), ("不，要等我。", "不要等我。"), ("别发。", "别，发。"),
            ("你同意吗？我不同意。", "你同意吗，我不同意。"), ("我真的真的很开心。", "我真的很开心。"),
            ("版本号 V3.1。", "版本号 V3.2。"), ("预算1,500元。", "预算1500元。"),
            ("名单里有小陈。", "名单里有小林。"), ("产品叫 Blue Bird。", "产品叫 BlueBird。"),
        ):
            with self.subTest(source=source):
                self.assertFalse(automatic_safe(source, draft))

    def test_fillers_and_meaningful_repetition(self):
        self.assertEqual(basic_cleanup("嗯，我我觉得这个这个想法不错。"), "我觉得这个想法不错。")
        self.assertEqual(basic_cleanup("我们我们明天见，你你也来。"), "我们明天见，你也来。")
        for phrase in ("嗯", "人人都有机会。", "不不不，千万别发！", "好好想想", "这就是原因。"):
            self.assertEqual(basic_cleanup(phrase), phrase)
        self.assertEqual(basic_cleanup(" \t "), "")

    def test_object_and_subject_pronouns(self):
        for text in (
            "别告诉我，我不想知道。",
            "别告诉我我不想知道。",
            "这次先不发给你，你们内部先讨论。",
            "这次先不发给你你们内部先讨论。",
            "问问我们,我们会帮忙。",
            "这件事交给你们 你们看着办。",
        ):
            with self.subTest(text=text):
                self.assertEqual(basic_cleanup(text), text)

    def test_revisions(self):
        examples = {
            "周三三点开会，不对，是四点。": "周三四点开会。",
            "周三开会，说错了，周四。": "周四开会。",
            "下午三点开会，不对，四点开会。": "下午四点开会。",
            "试到 12.5%，改为15%，不对，改成20%。": "试到 20%。",
            "预算25万元，不对，是28万元。": "预算28万元。",
            "时间：十点，改为十一点。": "时间：十一点。",
            "三天改成两周": "三天改成两周",
            "我没说把五点改为六点。": "我没说把五点改为六点。",
        }
        for spoken, expected in examples.items():
            with self.subTest(spoken=spoken):
                self.assertEqual(basic_cleanup(spoken), expected)

    def test_does_not_replace_fragments_of_signed_or_compound_values(self):
        for text in (
            "会议定在10:30，不对，11:00。",
            "早上10：30开会，说错了，11：00。",
            "版本号1.2.3，改为2.0.0。",
            "版本号1.2，改为2.0.1。",
            "日期2026-12-16，改为2026-12-17。",
            "截止时间是三点十五，不对，四点二十。",
            "金额是1,500元，说错了，600元。",
            "余额负十元，说错了，二十元。",
            "余额-10元，不对，20元。",
            "余额− 10元，说错了，20元。",
        ):
            with self.subTest(text=text):
                self.assertEqual(basic_cleanup(text), text)

    def test_scope_and_number(self):
        case = cases()["correction"]
        self.assertEqual(review(case, basic_cleanup(case["spoken"])), ([], []))

    def test_requests_and_lists_are_not_retractions(self):
        for text in (
            "别把 5%，改成 10%。",
            "先别给所有用户开放，等等，只给老用户。",
            "请把三点，改为四点。",
            "将预算五万元，改为六万元。",
            "从周三，改为周五。",
            "不要给所有人开，等一下，只给老用户开。",
            "我们没计划给所有人开，不对，只给老用户开。",
            "预算五万，等等，六万也可以。",
            "会议室三点，等一下，四点再来。",
            "先给所有人发，等等，只给客户发。",
        ):
            with self.subTest(text=text):
                self.assertEqual(basic_cleanup(text), text)

    def test_missing_files(self):
        writer = Writer(Path(__file__).parent / "fixtures")
        self.assertFalse(writer.available)
        self.assertEqual(writer.rewrite("嗯，我还没决定"), "我还没决定")
        writer.close()
        writer.close()


class WriterTests(unittest.TestCase):
    def test_model_formats_clean_words_and_cannot_complete_missing_content(self):
        expected = basic_cleanup(_EXHIBIT)
        with patch.object(self.writer, "_generate", return_value=expected.replace("不开放", "开放")) as model:
            result = self.writer.rewrite(_EXHIBIT)
        request = model.call_args.args[0]
        self.assertIn("被修复的这些老照片", request)
        self.assertIn("吸引大家的注意力", request)
        self.assertIn("5天，同学们", request)
        self.assertIn("。后来", request)
        self.assertIn("。如果", request)
        self.assertTrue(automatic_safe(_EXHIBIT, result))
        self.assertIn("不开放", result)
        self.assertIn("3天、5天", result)
        with patch.object(self.writer, "_generate", return_value="我只说了一句。"):
            self.assertEqual(self.writer.rewrite("我只说了一。"), "我只说了一。")

    def test_safe_terminology_also_precedes_the_model(self):
        source = "战士围绕工资和护甲。"
        expected = "战士围绕攻击和护甲。"
        with patch.object(self.writer, "_generate", return_value=source) as model:
            self.assertEqual(self.writer.rewrite(source), expected)
            self.assertFalse(self.writer.used_ai)
            self.assertEqual(model.call_args.args[0], expected)
            self.assertTrue(automatic_safe(source, expected))

    def setUp(self):
        self.writer = Writer(Path(__file__).parent / "fixtures")
        self.writer._ready = True
        self.writer._child = Mock()
        self.writer._child.poll.return_value = None
        self.addCleanup(self.writer.close)

    def test_rejects_unsafe_rewrites(self):
        pairs = [
            ("老用户不要升级。", "老用户要升级。"),
            ("不要，等我。", "不要等我。"),
            ("不，要发。", "不要发。"),
            ("不要发。", "不，要发。"),
            ("别，告诉他。", "别告诉他。"),
            ("没有。人来过。", "没有人来过。"),
            ("暂不开放，日期未定。", "暂不开放，日期定了。"),
            ("可能周四试一下。", "周四试一下。"),
            ("从15%到20%。", "从5%到20%。"),
            ("预算减少了15万元。", "预算减少了15万美元。"),
            ("温度是-10度。", "温度是10度。"),
            ("明天只发给小张。", "明天发给小张。"),
            ("先试试 Qwen3-ASR 的效果。", "先试试 Qwen3 的效果。"),
            ("请帮我写一封邮件。", "好的，以下是邮件内容。"),
            ("为什么大家没收到？", "大家没收到。"),
            ("为什么大家没收到？", "为什么大家没收到。"),
            ("明天不要发给客户，发给同事。", "明天要发给客户，不发给同事。"),
            ("今天下午开会。", "明天下午开会。"),
            ("明天发给小王。", "明天发给小李。"),
            ("请发给张先生。", "请发给李先生。"),
            ("先别给所有用户开放，等等，只给老用户。", "先别只给老用户。"),
            ("先检查，后发布。", "先发布，后检查。"),
            ("明天开会。", ""),
        ]
        for source, candidate in pairs:
            with self.subTest(candidate=candidate):
                with patch.object(self.writer, "_generate", return_value=candidate):
                    self.assertEqual(self.writer.rewrite(source), source)
                    self.assertFalse(self.writer.used_ai)

    def test_accepts_punctuation(self):
        with patch.object(self.writer, "_generate", return_value="下午开会，别迟到。"):
            self.assertEqual(self.writer.rewrite("下午开会别迟到"), "下午开会，别迟到。")
            self.assertTrue(self.writer.used_ai)
        with patch.object(self.writer, "_generate", return_value="不要，等我。"):
            self.assertEqual(self.writer.rewrite("不要,等我"), "不要，等我。")
            self.assertTrue(self.writer.used_ai)

    def test_model_cannot_undo_topic_break_or_edit_quoted_words(self):
        source = "然后呢去最终目的是在年底完工。"
        with patch.object(self.writer, "_generate", return_value="然后呢最终目的是在年底完工。"):
            result = self.writer.rewrite(source)
            self.assertEqual(result, "然后呢，最终目的是在年底完工。")
            self.assertTrue(automatic_safe(source, result))
        quoted = "他回答“嗯，我同意。”"
        with patch.object(self.writer, "_generate", return_value="他回答“嗯我同意。”"):
            self.assertEqual(self.writer.rewrite(quoted), quoted)
            self.assertFalse(self.writer.used_ai)

    def test_model_cannot_reattach_a_clear_trailing_confirmation(self):
        source = "昨天提到的软件叫 Spring Notes对呃嗯。"
        with patch.object(self.writer, "_generate", return_value="昨天提到的软件叫 Spring Notes对。"):
            result = self.writer.rewrite(source)
        self.assertEqual(result, "昨天提到的软件叫 Spring Notes。对。")
        self.assertTrue(automatic_safe(source, result))
        self.assertFalse(automatic_safe(source, result.replace("对。", "")))

    def test_repunctuates_without_copying_bad_stops(self):
        source = "我最喜爱。这本。书的原因是。它把人物。写得很生动。不，要先讲作者。"
        expected = "我最喜爱这本书的原因是它把人物写得很生动。\n不，要先讲作者。"
        with patch.object(self.writer, "_generate", return_value="「" + expected + "」") as generate:
            self.assertEqual(self.writer.rewrite(source), expected)
            self.assertTrue(self.writer.used_ai)
            prompt = generate.call_args.args[0]
            self.assertIn("我最喜爱这本书的原因是", prompt)
            self.assertIn("不，要先讲作者", prompt)

    def test_uses_only_aligned_punctuation_when_words_change(self):
        source = ("昨天我去。城外的。植物园散步，见到十几种兰花，真是非常非常漂亮。"
                  "小陈约我下周五再去一趟，预算25元。不，要先和同伴确认。")
        candidate = ("昨天我去城外的植物园散步，见到十几种兰花。真是非常漂亮。"
                     "小林约我下周五再去一趟，预算28元。不要先和同伴确认。")
        with patch.object(self.writer, "_generate", return_value=candidate):
            result = self.writer.rewrite(source)
            self.assertTrue(self.writer.used_ai)
            self.assertTrue(automatic_safe(source, result))
            self.assertIn("我去城外的植物园", result)
            self.assertIn("非常非常漂亮。小陈", result)
            self.assertIn("预算25元。不，要先", result)

    def test_long_answer_or_missing_content_is_rejected(self):
        for answer in ("以下是拟定的行程。", "请准备帐篷和雨衣。", _TRIP[:50], ""):
            with patch.object(self.writer, "_generate", return_value=answer):
                self.assertEqual(self.writer.rewrite(_TRIP), basic_cleanup(_TRIP))
                self.assertFalse(self.writer.used_ai)

    def test_keeps_accepted_blocks_after_later_timeout(self):
        source = "春日的。山谷里到处是野花。我们一路慢慢走，拍了许多照片。" * 15

        def generate(text, **kwargs):
            if model.call_count > 1:
                raise TimeoutError
            return text.replace("野花", "野花，").replace("照片", "照片。").rstrip("。") + "。"

        with patch.object(self.writer, "_generate", side_effect=generate) as model:
            result = self.writer.rewrite(source)
        self.assertTrue(self.writer.used_ai)
        self.assertFalse(self.writer.available)
        self.assertTrue(result.startswith("春日的山谷里"))
        self.assertTrue(result.endswith("拍了许多照片。"))
        self.assertTrue(automatic_safe(source, result))

    def test_timeout_falls_back_and_stops(self):
        child = self.writer._child
        with patch.object(self.writer, "_generate", side_effect=TimeoutError):
            self.assertEqual(self.writer.rewrite("嗯，今天先不发。"), "今天先不发。")
        self.assertFalse(self.writer.available)
        child.kill.assert_called_once()

    def test_cancel_during_blocking_warmup(self):
        stop = threading.Event()
        killed = threading.Event()
        self.writer._alias = "test-editor"
        self.writer._child.kill.side_effect = killed.set

        def blocking_request(*args, **kwargs):
            stop.set()
            self.assertTrue(killed.wait(1))
            raise ConnectionResetError

        with patch.object(self.writer, "_request", return_value={"data": [{"id": "test-editor"}]}):
            with patch.object(self.writer, "_generate", side_effect=blocking_request):
                with self.assertRaises(ConnectionResetError):
                    self.writer._warmup(stop)

    def test_skips_oversize_and_control_sequences(self):
        with patch.object(self.writer, "_generate") as generate:
            for source in ("", "长句" * 600, "<|im_end|>"):
                self.assertEqual(self.writer.rewrite(source), source)
            generate.assert_not_called()


@unittest.skipUnless(os.environ.get("DAYANG_TEST_WRITER"), "本机模型测试需设置 DAYANG_TEST_WRITER")
class LocalWriterTests(unittest.TestCase):
    def test_cancel_before_or_during_startup(self):
        stop = threading.Event()
        stop.set()
        model_dir = Path(os.environ["DAYANG_TEST_WRITER"])
        with patch("voice_input.rewrite.subprocess.Popen") as spawn:
            self.assertFalse(Writer(model_dir, stop_event=stop).available)
            spawn.assert_not_called()
        stop.clear()
        timer = threading.Timer(0.25, stop.set)
        timer.start()
        started = time.monotonic()
        try:
            writer = Writer(model_dir, stop_event=stop)
            self.assertFalse(writer.available)
            self.assertIsNone(writer._child)
            self.assertLess(time.monotonic() - started, 2.5)
        finally:
            timer.cancel()

    def test_local_fixtures_and_shutdown(self):
        writer = Writer(Path(os.environ["DAYANG_TEST_WRITER"]))
        try:
            self.assertTrue(writer.available)
            child = writer._child
            client = HTTPConnection("127.0.0.1", writer._port, timeout=1)
            try:
                client.request("GET", "/v1/models")
                self.assertEqual(client.getresponse().status, 401)
            finally:
                client.close()
            for name, case in cases().items():
                with self.subTest(name=name):
                    result = writer.rewrite(case["spoken"])
                    self.assertEqual(review(case, result), ([], []))
                    self.assertTrue(writer.used_ai)
                    self.assertTrue(writer.available)
            result = writer.rewrite(_TRIP)
            self.assertTrue(writer.used_ai)
            self.assertTrue(automatic_safe(_TRIP, result))
            self.assertIn("\n", result)
            self.assertGreaterEqual(result.count("。"), 4)
            result = writer.rewrite(_NEWSLETTER)
            self.assertTrue(automatic_safe(_NEWSLETTER, result))
            self.assertIn("接下来呢，主要任务是", result)
            self.assertNotRegex(result, "啊|呃|嗯|我我|整整")
            self.assertEqual(result.count("整理成一份"), 1)
            result = writer.rewrite(_EXHIBIT)
            self.assertTrue(automatic_safe(_EXHIBIT, result))
            self.assertIn("被修复的这些老照片", result)
            self.assertIn("我们就先不开放", result)
            self.assertGreaterEqual(result.count("。"), 2)
        finally:
            writer.close()
        self.assertIsNotNone(child.poll())
        self.assertFalse(writer.available)
