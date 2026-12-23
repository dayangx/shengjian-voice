"""Isolated F8 document transactions. No account, executable or UI is used."""
from dataclasses import replace
import json
import unittest
from unittest.mock import Mock, patch

from voice_input import feishu as fs
from voice_input.feishu_markup import to_xml


DOC = "Doc0123456789abcd"
WIKI = "Wiki0123456789abcd"
REF = "Ref0123456789abcd"
URL = "https://my.feishu.cn/wiki/" + WIKI
DIRECT = "https://my.feishu.cn/docx/"
HEAD = f'<title id="{DOC}">项目计划</title><h2 id="Heading0001">交付安排</h2>'
FIRST = '<p id="Paragraph01">先做 <b>桌面版</b>。</p>'
LAST = '<p id="Paragraph02">日期待定。</p>'
BODY = HEAD + FIRST + LAST
EDIT = fs.Edit(3, "<p>先内测。</p>")
ADDED = '<p id="NewParagraph01">先内测。</p>'


def response(content=BODY, rev=7, key=DOC):
    return dict(document_id=key, revision_id=rev, content=content)


def allow():
    return True


class ProfileTests(unittest.TestCase):
    @patch.object(fs.subprocess, "run")
    def test_unset_or_invalid_profile_never_launches_cli(self, run):
        for value in ("", " ", "--help", "../fixture", "a b", "x" * 65):
            with self.subTest(value=value), patch.object(fs, "_PROFILE", value):
                with self.assertRaisesRegex(fs.DocumentError, "SHENGJIAN_LARK_PROFILE"):
                    fs.Session.open(URL)
        run.assert_not_called()

    @patch.object(fs.subprocess, "run")
    def test_cli_explicitly_selects_personal_profile(self, run):
        run.return_value = Mock(returncode=0, stdout=b'{"ok": true, "data": {}}')
        with patch.object(fs, "_PROFILE", "fixture-user"):
            fs._cli("whoami")
        self.assertEqual(run.call_args.args[0][1:],
                         ["whoami", "--as", "user", "--profile", "fixture-user"])


class DocumentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(fs, "_PROFILE", "fixture-user"))
        self.identity = dict(identity="user", profile="fixture-user", tokenStatus="ready",
                             onBehalfOf={"openId": "owner"})
        self.node = dict(node_token=WIKI, node_type="origin", owner="owner", obj_type="docx", obj_token=DOC)
        self.meta = dict(doc_token=REF, doc_type="docx", owner_id="owner")
        self.reference = response(f'<title id="{REF}">试用方案</title><p id="Paragraph11">原型先行</p>', 2, REF)
        self.search = {"results": [{"title_highlighted": "<h>试用</h>方案", "result_meta": {"url": DIRECT + REF}}]}
        self.document = response()
        self.next = response(HEAD + FIRST + ADDED + LAST, 8)
        self.status = "success"
        self.updates = []
        cli = patch.object(fs, "_cli", side_effect=self.fake_cli)
        self.addCleanup(cli.stop)
        self.mock = cli.start()

    def fake_cli(self, *args, body=None):
        if args == ("whoami",):
            return self.identity
        if args == ("wiki", "+node-get", "--node-token", WIKI):
            return self.node
        if args[:3] == ("drive", "metas", "batch_query"):
            self.assertEqual(json.loads(args[args.index("--data") + 1]),
                             {"request_docs": [{"doc_type": "docx", "doc_token": REF}]})
            return {"metas": [self.meta]}
        if args[:2] == ("docs", "+search"):
            return self.search
        if args[:2] == ("docs", "+fetch"):
            key = args[args.index("--doc") + 1]
            self.assertIn(key, (DOC, REF))
            return {"document": self.reference if key == REF else self.document}
        if args[:2] == ("docs", "+update"):
            self.updates.append((dict(zip(args[2::2], args[3::2])), body))
            if isinstance(self.status, Exception):
                raise self.status
            self.document = self.next
        return {"result": self.status, "document": {"revision_id": self.document["revision_id"]}}
        self.fail("Unexpected CLI action")

    def test_requires_personal_user(self):
        for field, value in (("identity", "bot"), ("profile", "other"), ("tokenStatus", "expired"),
                             ("onBehalfOf", {})):
            with self.subTest(field=field), patch.dict(self.identity, {field: value}):
                with self.assertRaises(fs.DocumentError):
                    fs.Session.open(URL)
        self.assertTrue(all(call.args == ("whoami",) for call in self.mock.call_args_list))

    def test_address_must_identify_a_single_document(self):
        for address in (URL.replace("https:", "http:"), URL.replace(".cn/", ".cn.example.org/"),
                        URL.replace("my.", "user@my."), URL.replace("wiki/", "sheets/"),
                        URL + "?target=other", URL + "#anchor", URL + "/../" + REF, DIRECT + "short"):
            with self.subTest(address=address), self.assertRaises(fs.DocumentError):
                fs.Session.open(address)
        self.assertTrue(all(call.args == ("whoami",) for call in self.mock.call_args_list))

    def test_owner_kind_and_object_must_match(self):
        for field, value in (("node_token", REF), ("node_type", "shortcut"), ("obj_type", "sheet"),
                             ("owner", "other"), ("obj_token", "-1")):
            with self.subTest(field=field), patch.dict(self.node, {field: value}):
                with self.assertRaises(fs.DocumentError):
                    fs.Session.open(URL)
        self.assertEqual(fs.Session.open(DIRECT + REF).doc.key, REF)
        for field, value in (("owner_id", "other"), ("doc_token", DOC), ("doc_type", "sheet")):
            with self.subTest(field=field), patch.dict(self.meta, {field: value}):
                with self.assertRaises(fs.DocumentError):
                    fs.Session.open(DIRECT + REF)

    def test_read_rejects_partials_mismatches_and_ambiguous_blocks(self):
        for delta in ({"has_more": True}, {"revision_id": "7"}, {"document_id": REF},
                      {"content": FIRST}, {"content": BODY.replace(DOC, REF)}, {"content": BODY + FIRST},
                      {"content": HEAD + '<p id="a,b">危险</p>'}, {"content": BODY + "<p>缺少编号</p>"},
                      {"content": HEAD + "<p>"}, {"content": "<!DOCTYPE doc>" + HEAD}):
            with self.subTest(fields=list(delta)), patch.dict(self.document, delta):
                with self.assertRaises(fs.DocumentError):
                    fs.Session.open(URL)

    def test_version_must_be_a_positive_integer_not_a_latest_version_sentinel(self):
        for revision in (-1, -2, 0, True, False, 1.0, None):
            with self.subTest(revision=revision), patch.dict(self.document, revision_id=revision):
                with self.assertRaises(fs.DocumentError):
                    fs.Session.open(URL)
        self.assertFalse(self.updates)

    def test_context_exposes_titles_and_cell_boundaries_without_metadata(self):
        self.document["content"] = HEAD + FIRST + (
            '<table id="ExampleTable01"><tbody><tr><td>界面</td><td>预览</td></tr></tbody></table>') + LAST
        context = fs.Session.open(URL).doc.context(3)
        for expected in ("项目计划", "交付安排", "桌面版", "界面 | 预览", "日期待定"):
            self.assertIn(expected, context)
        self.assertLess(context.index("桌面版"), context.index("【操作位置】"))
        self.assertLess(context.index("【操作位置】"), context.index("界面"))
        for hidden in ("ExampleTable01", "Paragraph01", "<b>", DOC):
            self.assertNotIn(hidden, context)

    def test_reference_is_read_only_and_cannot_redirect_the_write(self):
        session = fs.Session.open(URL)
        self.assertEqual(session.reference("试用方案"), "试用方案\n原型先行")
        session.write(EDIT, allow)
        self.assertEqual(self.updates, [({"--doc": DOC, "--revision-id": "7", "--command": "block_insert_after",
                                          "--block-id": "Paragraph01", "--content": "-"}, EDIT.xml)])

    def test_reference_requires_exact_unique_current_title_and_owner(self):
        session = fs.Session.open(URL)
        second = {"title_highlight": "试用方案", "result_meta": {"url": URL}}
        for delta in ({"has_more": True}, {"results": []}, {"results": self.search["results"] + [second]}):
            with patch.dict(self.search, delta), self.assertRaises(fs.DocumentError):
                session.reference("试用方案")
        with self.assertRaises(fs.DocumentError):
            session.reference("试用")
        with patch.dict(self.meta, owner_id="other"), self.assertRaises(fs.DocumentError):
            session.reference("试用方案")
        with patch.dict(self.reference, content=self.reference["content"].replace("方案", "范围")):
            with self.assertRaises(fs.DocumentError):
                session.reference("试用方案")
        self.assertFalse(self.updates)

    def test_switched_account_cannot_even_search_for_previous_users_reference(self):
        session = fs.Session.open(URL)
        self.mock.reset_mock()
        with patch.dict(self.identity, onBehalfOf={"openId": "other"}):
            with self.assertRaises(fs.DocumentError):
                session.reference("试用方案")
        self.assertTrue(all(call.args == ("whoami",) for call in self.mock.call_args_list))

    def test_pin_checked_again_immediately_before_dispatch(self):
        session = fs.Session.open(URL)
        check = Mock(return_value=True)
        for source, delta in ((self.identity, dict(onBehalfOf={"openId": "other"})),
                              (self.node, dict(owner="other")), (self.node, dict(obj_token=REF)),
                              (self.document, dict(revision_id=8)), (self.document, dict(content=BODY + ADDED))):
            with patch.dict(source, delta), self.assertRaises(fs.DocumentError):
                session.write(EDIT, check)
        check.assert_not_called()
        check.return_value = False
        with self.assertRaises(fs.DocumentError):
            session.write(EDIT, check)
        check.assert_called_once_with()
        self.assertFalse(self.updates)

    def test_insert_first_block_does_not_replace_the_title(self):
        title = f'<title id="{DOC}">空白文档</title>'
        self.document = response(title)
        self.next = response(title + ADDED, 8)
        change = fs.Session.open(URL).write(fs.Edit(1, EDIT.xml), allow)
        self.assertEqual(change.index, 1)
        self.assertFalse(change.previous)
        self.assertEqual(self.updates[0][0]["--command"], "block_insert_after")
        self.assertEqual(self.updates[0][1], EDIT.xml)

    def test_table_readback_compares_cells_not_just_concatenated_text(self):
        xml = to_xml("项目 | 进度\n---|---\n语音 | 完成")
        actual = xml.replace("<table>", '<table id="ExampleTable01">')
        shifted = actual.replace("<td>语音</td><td>完成</td>", "<td>语音完</td><td>成</td>")
        self.assertNotEqual(actual, shifted)
        self.next = response(HEAD + FIRST + shifted + LAST, 8)
        with self.assertRaises(fs.DocumentError):
            fs.Session.open(URL).write(fs.Edit(3, xml), allow)
        self.assertEqual(len(self.updates), 1)

    def test_rejects_bad_coordinates_and_unsafe_replacements(self):
        session = fs.Session.open(URL)
        for edit in (fs.Edit(0, EDIT.xml), fs.Edit(5, EDIT.xml), fs.Edit(2, ""),
                     fs.Edit(2, EDIT.xml * 81), fs.Edit(1, "<h2>新标题</h2>", True),
                     fs.Edit(2, "<h1>新标题</h1>", True), fs.Edit(2, EDIT.xml * 2, True)):
            with self.subTest(index=edit.index), self.assertRaises(fs.DocumentError):
                session.write(edit, allow)
        self.document["content"] = BODY.replace("先做", '<cite type="user">某人</cite>')
        with self.assertRaises(fs.DocumentError):
            fs.Session.open(URL).write(fs.Edit(2, EDIT.xml, True), allow)
        self.assertFalse(self.updates)

    def test_no_retry_or_success_on_uncertain_delivery(self):
        for status, after in (("partial_success", self.next), ("failed", self.next),
                              (TimeoutError("sensitive"), self.next), ("success", response()),
                              ("success", response(BODY, 8)), ("success", response(HEAD + ADDED + FIRST + LAST, 8)),
                              ("success", response(HEAD + FIRST + ADDED + LAST.replace("日期", "地点"), 8)),
                              ("success", response(HEAD + FIRST + ADDED.replace("内测", "上线") + LAST, 8)),
                              ("success", dict(self.next, has_more=True))):
            self.status, self.next, self.document = status, after, response()
            self.updates.clear()
            with self.subTest(status=status), self.assertRaises(fs.DocumentError) as caught:
                fs.Session.open(URL).write(EDIT, allow)
            self.assertIn("未重发", str(caught.exception))
            self.assertNotIn("sensitive", str(caught.exception))
            self.assertEqual(len(self.updates), 1)

    def test_undo_mixed_insert_uses_only_new_top_level_ids(self):
        xml = to_xml("先内测。\n- 语音\n- 排版\n> [!NOTE] 日期待定")
        actual = ADDED + ('<ul><li id="ListItem001">语音</li><li id="ListItem002">排版</li></ul>'
                          '<callout id="Callout001"><p id="ChildBlock01">日期待定</p></callout>')
        self.next = response(HEAD + FIRST + actual + LAST, 8)
        change = fs.Session.open(URL).write(fs.Edit(3, xml), allow)
        self.next = response(BODY, 9)
        fs.Session.open(URL).undo(change, allow)
        self.assertEqual(len(self.updates), 2)
        self.assertEqual(self.updates[-1][0], {"--doc": DOC, "--revision-id": "8", "--command": "block_delete",
                                              "--block-id": "NewParagraph01,ListItem001,ListItem002,Callout001"})

    def test_replace_then_restore_uses_fresh_id_without_replaying_old_ids(self):
        self.next = response(HEAD + ADDED + LAST, 8)
        change = fs.Session.open(URL).write(fs.Edit(2, EDIT.xml, True), allow)
        self.next = response(BODY.replace("Paragraph01", "Restored001"), 9)
        fs.Session.open(URL).undo(change, allow)
        self.assertEqual([u[0]["--command"] for u in self.updates], ["block_replace", "block_replace"])
        self.assertEqual([u[0]["--block-id"] for u in self.updates], ["Paragraph01", "NewParagraph01"])
        self.assertEqual(self.updates[-1][1], "<p>先做 <b>桌面版</b>。</p>")

    def test_undo_refuses_switched_page_stale_range_cancel_and_failed_readback(self):
        change = fs.Session.open(URL).write(EDIT, allow)
        current = fs.Session.open(URL)
        for obsolete in (replace(change, key=REF), replace(change, revision=7), replace(change, index=2)):
            with self.assertRaises(fs.DocumentError):
                current.undo(obsolete, allow)
        with self.assertRaises(fs.DocumentError):
            current.undo(change, lambda: False)
        self.assertEqual(len(self.updates), 1)
        self.next = response(BODY.replace("待定", "已定"), 9)
        with self.assertRaises(fs.DocumentError):
            current.undo(change, allow)
        self.assertEqual(len(self.updates), 2)
