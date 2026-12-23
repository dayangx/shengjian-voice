"""Synthetic account flows in a disposable Windows user-data root, never live auth."""
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch

from voice_input import account
from voice_input.account import Account, Profile, auth, api


@unittest.skipUnless(os.name == "nt", "Windows DPAPI")
class AccountTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=folder))
        self.file = Path(folder) / "DayangVoice" / "plan-account" / "connection.dpapi"
        self.user = auth.Session("test-client", "subject", "nobody@example.invalid", "synthetic-session",
                                 time.time()+3600, "synthetic-refresh", "synthetic-id",
                                 "openid email offline_access resource.invoke chatgpt.tokens.use.direct")
        self.models = [("first", "测试 A"), ("second", "测试 B")]
        self.login = self.enterContext(patch.object(auth, "sign_in", return_value=self.user))
        self.refresh = self.enterContext(patch.object(auth, "refresh"))
        self.revoke = self.enterContext(patch.object(auth, "revoke", return_value=True))
        self.catalog = self.enterContext(patch.object(api, "list_models", return_value=self.models))
        self.generate = self.enterContext(patch.object(api, "generate", return_value="示例"))
        self.cancel = Event()
        self.account = Account()

    def manage(self, action="connect"):
        self.account.manage(action, self.cancel, Mock())

    def ask(self, assist=True):
        return self.account.complete(assist=assist, instructions="概括", text="测试", timeout=1,
                                     cancel=self.cancel.is_set)

    def test_default_disconnected_and_no_network(self):
        self.assertFalse(self.file.exists())
        self.assertFalse(self.account.profile.uses(True))
        with self.assertRaises(api.PlanError):
            self.ask()
        self.catalog.assert_not_called()
        self.generate.assert_not_called()
        self.login.assert_not_called()

    def test_restart_keeps_encrypted_session_switches_and_model(self):
        self.manage()
        self.assertEqual(self.account.profile.model, "first")
        self.assertTrue(self.account.profile.uses(False))
        self.account.commit(dictation=False, model="second")
        data = self.file.read_bytes()
        for value in ("synthetic", "example.invalid", "test-client"):
            self.assertNotIn(value.encode(), data)
            self.assertNotIn(value, repr(self.account.profile))
        self.account = Account()
        self.assertFalse(self.account.profile.uses(False))
        self.assertTrue(self.account.profile.uses(True))
        self.assertEqual(self.ask(), "示例")
        self.assertEqual(self.generate.call_args.args[1], "second")
        with self.assertRaises(api.PlanError):
            self.ask(False)
        self.generate.assert_called_once()

    def test_identity_only_cannot_infer(self):
        self.login.return_value = replace(self.user, scope="openid email")
        self.manage()
        self.assertTrue(self.account.profile.signed_in)
        self.assertFalse(self.account.profile.enabled)
        self.catalog.assert_not_called()
        with self.assertRaises(api.PlanError):
            self.ask()
        self.generate.assert_not_called()

    def test_refresh_rotates_and_saves_before_inference(self):
        self.manage()
        self.account.commit(session=replace(self.user, expires_at=0))
        self.refresh.return_value = replace(self.user, access_token="updated", refresh_token="rotated")
        self.ask()
        self.assertEqual(self.generate.call_args.args[0], "updated")
        self.assertEqual(account.load().session.refresh_token, "rotated")
        self.ask()
        self.refresh.assert_called_once()

    def test_cancel_and_user_opt_out_cannot_be_reversed_by_refresh(self):
        self.manage()
        self.account.commit(session=replace(self.user, expires_at=0))
        entered, release = Event(), Event()
        def refresh(session):
            entered.set()
            release.wait(3)
            return replace(self.user, refresh_token="rotated")
        self.refresh.side_effect = refresh
        errors = []
        def worker():
            try:
                self.ask()
            except api.PlanError as exc:
                errors.append(exc.code)
        thread = Thread(target=worker)
        thread.start()
        self.assertTrue(entered.wait(3))
        self.cancel.set()
        self.account.commit(assist=False)
        release.set()
        thread.join(3)
        self.assertEqual(errors, ["cancelled"])
        self.assertFalse(account.load().uses(True))
        self.assertEqual(account.load().session.refresh_token, "rotated")
        self.generate.assert_not_called()

    def test_disconnect_clears_all_tokens_even_when_offline(self):
        self.manage()
        self.revoke.return_value = False
        self.manage("disconnect")
        saved = account.load()
        self.assertEqual(saved.session, self.user.without_tokens())
        self.assertFalse(saved.signed_in)
        self.assertIn("未能确认", self.account.message)
        self.manage()
        self.assertEqual(self.login.call_args.args[1], saved.session)
        self.assertEqual(self.login.call_args.args[0], saved.host)

    def test_unavailable_and_terminal_refresh_errors_are_distinct(self):
        self.manage()
        self.account.commit(session=replace(self.user, expires_at=0))
        for code in ("network", "expired"):
            self.refresh.side_effect = auth.AuthError(code)
            with self.assertRaisesRegex(api.PlanError, code):
                self.ask()
            self.assertEqual(bool(account.load().signed_in), code == "network")
        self.generate.assert_not_called()

    def test_limit_stops_both_modes_until_explicit_retry(self):
        self.manage()
        self.generate.side_effect = api.PlanError("limit")
        with self.assertRaisesRegex(api.PlanError, "limit"):
            self.ask(False)
        self.account = Account()
        self.assertEqual(self.account.profile.paused, "limit")
        with self.assertRaisesRegex(api.PlanError, "limit"):
            self.ask()
        self.generate.assert_called_once()
        self.manage("retry")
        self.assertTrue(account.load().uses(True))

    def test_no_new_identity_and_no_untrusted_session_on_disk(self):
        self.manage()
        self.login.return_value = replace(self.user, sub="unrelated")
        self.manage()
        self.assertEqual(account.load().session.sub, self.user.sub)
        self.assertFalse(account.load().uses(True))
        self.file.write_bytes(b"invalid")
        self.assertEqual(Account().profile.paused, "storage")
        self.generate.assert_not_called()

    def test_cancelled_login_and_unavailable_model_do_not_send_text(self):
        self.login.side_effect = auth.AuthError("cancelled")
        self.manage()
        self.assertFalse(account.load().signed_in)
        self.login.side_effect = None
        self.catalog.return_value = []
        self.manage()
        self.assertEqual(account.load().paused, "model")
        self.generate.assert_not_called()
