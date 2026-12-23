"""只在独立临时目录中使用合成波形。禁止调用真实模型和扬声器。"""
from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import wave

if sys.platform != "win32":
    raise unittest.SkipTest("Windows DPAPI only")

import _winapi
import numpy as np

from tools import replay_cache
from voice_input import audio_cache


class CacheTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.local = Path(folder.name)
        self.directory = self.local / "DayangVoice" / "audio-cache"
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=folder.name))
        self.cache = audio_cache.AudioCache()
        self.samples = np.sin(np.arange(3200) * 0.14).astype(np.float32)[::2]
        self.raw = "synthetic-raw-口述"
        self.draft = "synthetic-draft-口述。\n第二行。"

    def save(self, mode="规则整理"):
        return self.cache.save(self.samples, self.raw, self.draft, mode)

    def test_roundtrip_real_dpapi_and_no_cleartext(self):
        self.assertEqual(self.cache.recent(), [])
        self.assertFalse(self.directory.exists())
        key = self.save()
        [entry] = self.directory.iterdir()
        content = entry.read_bytes()
        self.assertNotIn(key, entry.name)
        for value in (key.encode(), b"synthetic-raw", b"synthetic-draft",
                      self.samples.tobytes()[:128], audio_cache.VERSION.encode()):
            self.assertNotIn(value, content)
        [info] = self.cache.recent()
        self.assertEqual((info.id, info.mode, info.version, info.frames),
                         (key, "规则整理", audio_cache.VERSION, self.samples.size))
        actual = self.cache.load(key)
        self.assertEqual((actual.raw, actual.draft), (self.raw, self.draft))
        self.assertEqual(actual.samples.dtype, np.float32)
        self.assertEqual(actual.samples.tobytes(), self.samples.tobytes())
        self.assertNotIn(self.raw, repr(actual))
        self.assertEqual(self.cache.load().info, info)
        self.assertEqual(self.cache.clear(), 1)
        self.assertEqual(self.cache.clear(), 0)

    def test_absolute_expiry_and_cleanup_on_read(self):
        key = self.save()
        info = self.cache.load(key).info
        expiry = info.created_ns + 72 * 3600 * 10**9
        path = self.directory / info.filename
        os.utime(path, ns=(expiry, expiry))  # 改写磁盘时间不能延长有效期。
        with patch.object(time, "time_ns", return_value=expiry - 10**9):
            self.assertEqual(self.cache.load().info, info)
        with patch.object(time, "time_ns", return_value=expiry):
            with self.assertRaises(FileNotFoundError):
                self.cache.load(key)
            self.assertFalse(path.exists())

    def test_listing_and_cleanup_only_decrypt_summaries(self):
        key = self.save()
        with patch.object(audio_cache, "_dpapi", wraps=audio_cache._dpapi) as crypt:
            self.assertEqual(self.cache.prune(), 0)
            self.assertEqual([s.id for s in self.cache.recent()], [key])
            self.assertEqual(crypt.call_count, 2)
            for call in crypt.call_args_list:
                self.assertTrue(call.kwargs["decrypt"])
                self.assertNotIn("entropy", call.kwargs)
                self.assertLess(len(call.args[0]), self.samples.nbytes)

    def test_bytes_and_count_limits_prefer_newer_samples(self):
        key = self.save()
        info = self.cache.load(key).info
        length = (self.directory / info.filename).stat().st_size
        with patch.object(audio_cache, "MAX_BYTES", length + 8):
            newer = self.save()
            self.assertEqual([s.id for s in self.cache.recent()], [newer])
        with patch.object(audio_cache, "MAX_ENTRIES", 1):
            newest = self.save()
            self.assertEqual([s.id for s in self.cache.recent()], [newest])
        with patch.object(audio_cache, "MAX_BYTES", 10):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(self.cache.load().info.id, newest)

    def test_empty_invalid_or_overlong_inputs_are_rejected(self):
        for samples in (np.full(5, np.nan, np.float32), np.ones(3), self.samples[:, None],
                        self.samples[:0], np.zeros(180 * 16000 + 1, np.float32)):
            with self.assertRaises(OSError):
                self.cache.save(samples, self.raw, self.draft, "规则整理")
        with self.assertRaises(OSError):
            self.cache.save(self.samples, "  ", self.draft, "规则整理")
        self.assertFalse(self.directory.exists())

    def test_encryption_or_rename_failure_never_falls_back(self):
        with patch.object(audio_cache, "_dpapi", side_effect=OSError):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(list(self.directory.iterdir()), [])
        with patch.object(Path, "rename", side_effect=PermissionError):
            with self.assertRaises(OSError):
                self.save()
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_ciphertext_from_another_record_cannot_be_substituted(self):
        first = self.save()
        second = self.save()
        a = self.directory / self.cache.load(first).info.filename
        b = self.directory / self.cache.load(second).info.filename
        x, y = a.read_bytes(), b.read_bytes()
        a.write_bytes(x[:4 + int.from_bytes(x[:4], "little")] + y[4 + int.from_bytes(y[:4], "little"):])
        with self.assertRaises(OSError):
            self.cache.load(first)
        self.assertEqual(self.cache.load(second).raw, self.raw)
        a.write_bytes(b"broken")
        self.assertEqual([s.id for s in self.cache.recent()], [second])
        old = time.time() - 73 * 3600
        os.utime(a, (old, old))
        self.assertEqual(self.cache.prune(), 1)

    def test_only_owned_regular_files_are_removed(self):
        self.save()
        other = self.local / "outside"
        other.write_bytes(b"keep")
        hardlink = self.directory / ("voice-" + "1" * 32 + ".dv1")
        hardlink.hardlink_to(other)
        nested = self.directory / ("voice-" + "2" * 32 + ".dv1")
        nested.mkdir()
        unrelated = self.directory / "voice-something.dv1"
        unrelated.write_bytes(b"keep")
        part = self.directory / ("voice-" + "3" * 32 + ".part")
        part.write_bytes(b"interrupted")
        old = time.time() - 73 * 3600
        os.utime(part, (old, old))
        self.assertEqual(self.cache.prune(), 1)
        self.assertFalse(part.exists())
        self.assertEqual(self.cache.clear(), 1)
        self.assertEqual(set(self.directory.iterdir()), {hardlink, nested, unrelated})
        self.assertEqual(other.read_bytes(), b"keep")

    def test_file_symlink_is_never_opened_or_removed(self):
        self.directory.mkdir(parents=True)
        other = self.local / "other"
        other.write_bytes(b"keep")
        link = self.directory / ("voice-" + "5" * 32 + ".dv1")
        try:
            link.symlink_to(other)
        except OSError as exc:
            if exc.winerror == 1314:
                self.skipTest("Windows 当前用户无创建符号链接的权限")
            raise
        with patch.object(audio_cache, "_read") as read:
            self.assertEqual(self.cache.recent(), [])
            self.assertEqual(self.cache.clear(), 0)
            read.assert_not_called()
        self.assertTrue(link.is_symlink())
        self.assertEqual(other.read_bytes(), b"keep")

    def test_junction_at_cache_or_ancestor_is_refused(self):
        other = self.local / "other"
        other.mkdir()
        marker = other / ("voice-" + "4" * 32 + ".dv1")
        marker.write_bytes(b"keep")
        for link in (self.directory.parent, self.directory):
            with self.subTest(link=link.name):
                link.parent.mkdir(exist_ok=True)
                _winapi.CreateJunction(str(other), str(link))
                try:
                    for action in (self.save, self.cache.clear, self.cache.prune, self.cache.recent):
                        with self.assertRaises(OSError):
                            action()
                    self.assertEqual(marker.read_bytes(), b"keep")
                    self.assertEqual(list(other.iterdir()), [marker])
                finally:
                    link.rmdir()

    def test_synced_or_relative_local_directory_is_refused(self):
        for env in (dict(OneDrive=str(self.local)), dict(LOCALAPPDATA="..")):
            with patch.dict(os.environ, **env), self.assertRaises(OSError):
                self.save()

    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            result = replay_cache.main(args)
        return result, output.getvalue()

    @patch.object(replay_cache, "polish_text")
    @patch.object(replay_cache, "Writer")
    @patch.object(replay_cache, "SpeechEngine")
    def test_polish_replay_never_uses_subscription(self, engine, writer, polish):
        key = self.save("ChatGPT 润色")
        engine.return_value.transcribe.return_value = self.raw
        polish.return_value = "synthetic-new"
        code, output = self.run_cli("--id", key)
        self.assertEqual(code, 0)
        self.assertIn("本机润色", output)
        self.assertIsNone(polish.call_args.kwargs["account"])
        writer.return_value.rewrite.assert_not_called()
        writer.return_value.close.assert_called_once()
        polish.side_effect = RuntimeError(self.raw)
        self.assertIn("本机润色失败", self.run_cli("--id", key)[1])

    @patch("winsound.PlaySound")
    @patch.object(replay_cache, "Writer")
    @patch.object(replay_cache, "SpeechEngine")
    def test_cli_controls_for_replay_and_private_output(self, engine, writer, sound):
        key = self.save("AI 断句")
        engine.return_value.transcribe.return_value = self.raw
        writer.return_value.rewrite.return_value = "synthetic-new"
        code, output = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn(key, output)
        self.assertNotIn("synthetic", output)
        engine.assert_not_called()
        code, output = self.run_cli("--id", key)
        self.assertEqual(code, 0)
        self.assertIn("原文  一致", output)
        self.assertIn("成稿  有变化", output)
        self.assertNotIn("synthetic", output)
        sound.assert_not_called()
        writer.return_value.close.assert_called_once()
        code, output = self.run_cli("--latest", "--show-text", "--play")
        self.assertEqual(code, 0)
        for item in (self.raw, "synthetic-draft", "synthetic-new"):
            self.assertIn(item, output)
        sound.assert_called_once()
        with wave.open(io.BytesIO(sound.call_args.args[0])) as audio:
            self.assertEqual(audio.getparams()[:4], (1, 2, 16000, self.samples.size))
        restored = engine.return_value.transcribe.call_args.args[0]
        self.assertEqual(restored.tobytes(), self.samples.tobytes())
        self.assertEqual(len(list(self.directory.iterdir())), 1)

    @patch.object(replay_cache, "Writer")
    @patch.object(replay_cache, "SpeechEngine")
    def test_raw_mode_and_failed_recognition_do_not_disclose_text(self, engine, writer):
        self.save("原样转写")
        engine.return_value.transcribe.return_value = self.raw
        self.assertEqual(self.run_cli("--latest")[0], 0)
        writer.assert_not_called()
        engine.return_value.transcribe.side_effect = RuntimeError(self.raw)
        code, output = self.run_cli("--latest")
        self.assertNotEqual(code, 0)
        self.assertNotIn(self.raw, output)
        self.assertNotEqual(self.run_cli("--id", "../invalid")[0], 0)
