import tempfile
import threading
import unittest
import wave
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from tools import fetch_speech
from voice_input.speech import (
    SAMPLE_RATE, SpeechEngine, _chunks, _repair, _seam, _Transcript, sha256,
)

if find_spec("numpy"):
    import numpy as np
else:
    np = None


class ModelFileTests(unittest.TestCase):
    def test_missing_or_corrupt_model_never_reaches_decoder(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with self.assertRaises(FileNotFoundError):
                SpeechEngine(path)
            (path / "model.int8.onnx").write_bytes(b"partial")
            with self.assertRaises(ValueError):
                SpeechEngine(path)

    @patch.object(fetch_speech, "_download")
    def test_check_is_offline_and_does_not_create_directory(self, download):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "missing"
            with self.assertRaises(ValueError):
                fetch_speech.install(path, check_only=True)
            self.assertFalse(path.exists())
            download.assert_not_called()

    def test_failed_download_never_overwrites_installed_files(self):
        def corrupt_download(name, path):
            path.write_bytes(b"incomplete")

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "tokens.txt").write_bytes(b"original")
            with patch.object(fetch_speech, "_download", corrupt_download):
                with self.assertRaisesRegex(ValueError, "校验失败"):
                    fetch_speech.install(path)
            self.assertEqual(list(path.iterdir()), [path / "tokens.txt"])
            self.assertEqual((path / "tokens.txt").read_bytes(), b"original")


class BoundaryTests(unittest.TestCase):
    @staticmethod
    def sample(text, start=19.0, step=.2):
        return _Transcript(text, tuple(text), tuple(start + step*i for i in range(len(text))))

    def pair(self, end="。", start=""):
        # 左右各有一对在同一时刻发音的汉字，中间的内容待核对。
        left = self.sample("会议" + end)
        right = self.sample(start + "明天", 20.6 - len(start) * .2)

        def bridge(middle):
            return _Transcript("会议" + middle + "明天", tuple("会议" + middle + "明天"),
                               (19., 19.2) + tuple(19.4 + i*.1 for i in range(len(middle)))
                               + (20.6, 20.8))
        return left, right, bridge

    def test_restores_only_a_local_gap(self):
        left, right, bridge = self.pair("改到。", "4")
        patch = _repair(left, right, bridge("改到4点，"), 20.)
        self.assertTrue(patch.adds_words)
        self.assertEqual(left.text[:patch.left_end] + patch.insert + right.text[patch.right_start:],
                         "会议改到4点，明天")

    def test_already_spoken_words_and_numbers_cannot_be_replaced(self):
        for before, after in (
            ("发给小李", "发给小王"), ("走走", "走"), ("不要，发", "不要发"),
            ("要发", "不要发"), ("1。23", "123"), ("3点", "4点"),
            ("要等", "要等两天"), ("A", "AI"), ("执行", "执行这项任务"),
        ):
            with self.subTest(before=before):
                left, right, bridge = self.pair(before)
                self.assertIsNone(_repair(left, right, bridge(after), 20.))

    def test_ambiguous_or_inconsistent_alignment_falls_back(self):
        valid = self.sample("会议", 19.9)
        for a, b in (
            (valid, valid._replace(times=())),
            (valid, valid._replace(times=(20., 19.))),
            (valid, valid._replace(times=(float("nan"), 20.))),
            (valid, valid._replace(text="会意")),
            (valid, self.sample("会议", 20.3)),
            (self.sample("不不不", 19.8, .12), self.sample("不不不", 19.92, .12)),
            (self.sample("1234", 19.6), self.sample("5239", 19.6)),
            (self.sample("code", 19.6), self.sample("code", 19.6)),
        ):
            with self.subTest(a=a, b=b):
                self.assertIsNone(_seam(a, b, 20.))

    @unittest.skipIf(np is None, "需要 numpy")
    def test_repairs_need_agreement_and_do_not_propagate_to_later_boundaries(self):
        engine = object.__new__(SpeechEngine)
        engine._lock = threading.Lock()
        left, right, bridge = self.pair("改到。", "4")
        fixed = bridge("改到4点，")
        third = self.sample("别删了。", 41.)
        audio = np.full(60 * SAMPLE_RATE, .2, np.float32)
        for check, expected in (
            (fixed, "会议改到4点，明天别删了。"),
            (bridge("改到4次，"), "会议改到。4明天别删了。"),
            (RuntimeError("模型异常"), "会议改到。4明天别删了。"),
        ):
            with self.subTest(expected=expected), \
                 patch("voice_input.speech._chunks", return_value=np.split(audio, 3)), \
                 patch.object(engine, "_has_speech", return_value=True), \
                 patch.object(engine, "_decode", side_effect=[
                     left, right, fixed, check, third, RuntimeError("第二个切点无法确认")
                 ]):
                self.assertEqual(engine.transcribe(audio), expected)


@unittest.skipIf(np is None, "需要 numpy")
class ChunkTests(unittest.TestCase):
    def test_long_dictation_preserves_samples_and_splits_on_pause(self):
        audio = np.ones(61 * SAMPLE_RATE, dtype=np.float32)
        audio[18 * SAMPLE_RATE : 19 * SAMPLE_RATE] = 0
        pieces = list(_chunks(audio))
        self.assertTrue(18 < pieces[0].size / SAMPLE_RATE < 19)
        self.assertTrue(all(0 < part.size <= 24 * SAMPLE_RATE for part in pieces))
        np.testing.assert_array_equal(np.concatenate(pieces), audio)


# 只读指定的 Huihui 合成样本，不自动查找或读取用户录音。
SAMPLE = Path(r"D:\DayangVoice\qa\speech-test.wav")
SAMPLE_SHA256 = "fbb94c01d37fd3bc6d492d4e720256528e6e213b7a37dc3e676cba2aa5624f89"


@unittest.skipUnless(
    np is not None and find_spec("sherpa_onnx") and fetch_speech.DEFAULT_DIR.is_dir(),
    "本机未安装识别运行库或模型",
)
class LocalRecognitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = SpeechEngine(fetch_speech.DEFAULT_DIR)

    def test_invalid_samples(self):
        for data in [np.array([np.nan]), np.array([np.inf]), np.zeros((1024, 2))]:
            with self.assertRaises(ValueError):
                self.engine.transcribe(data)

    def test_no_speech(self):
        rng = np.random.default_rng(7)
        for data in [np.empty(0), np.zeros(16000), rng.normal(0, 0.03, 32000)]:
            self.assertEqual(self.engine.transcribe(data.astype(np.float32)), "")

    def test_short_noises_do_not_trigger_dictation(self):
        rng = np.random.default_rng(2026)
        for n in (512, 1600, 2400, 3200, 4096, 4320, 6300):
            click = np.zeros(n, dtype=np.float32)
            click[-25] = 1.0
            for noise in (click, rng.normal(0, .02, n).astype(np.float32)):
                with self.subTest(frames=n):
                    self.assertFalse(self.engine._has_speech(noise))
                    self.assertEqual(self.engine.transcribe(noise), "")

    def test_short_words_at_recording_boundary(self):
        # 从同一段已校验的合成语音取词，模拟说完立即松手，尾部没有静音。
        if not SAMPLE.is_file() or sha256(SAMPLE) != SAMPLE_SHA256:
            self.skipTest("没有本机 Huihui 合成的中文测试音")
        with wave.open(str(SAMPLE), "rb") as file:
            audio = np.frombuffer(file.readframes(file.getnframes()), "<i2")
        audio = audio.astype(np.float32) / 32768
        for start, word in ((37360, "输入"), (94480, "3点")):
            short = audio[start:start + 4320]
            with self.subTest(word=word):
                self.assertIn(word, self.engine.transcribe(short))
                self.assertEqual(self.engine.transcribe(np.zeros_like(short)), "")

    def test_continuous_speech_keeps_timing_and_all_repetitions(self):
        if not SAMPLE.is_file() or sha256(SAMPLE) != SAMPLE_SHA256:
            self.skipTest("没有本机 Huihui 合成的中文测试音")
        with wave.open(str(SAMPLE), "rb") as file:
            audio = np.frombuffer(file.readframes(file.getnframes()), "<i2")
        phrase = audio[79040:123360].astype(np.float32) / 32768
        # 切点落在「4」与「点」之间，基线第八遍只留下「4」。
        continuous = np.concatenate((np.zeros(80, np.float32), np.tile(phrase, 9)))
        text = self.engine.transcribe(continuous)
        self.assertEqual("".join(c for c in text if c.isalnum()), "明天下午3点的会议改到4点" * 9)

    def test_short_quiet_and_long_synthetic_speech(self):
        if not SAMPLE.is_file() or sha256(SAMPLE) != SAMPLE_SHA256:
            self.skipTest("没有本机 Huihui 合成的中文测试音")
        with wave.open(str(SAMPLE), "rb") as file:
            self.assertEqual(file.getparams()[:3], (1, 2, SAMPLE_RATE))
            audio = np.frombuffer(file.readframes(file.getnframes()), "<i2")
        audio = audio.astype(np.float32) / 32768
        self.assertIn("你好", self.engine.transcribe(audio[:10_000]))
        self.assertIn("语音输入测试", self.engine.transcribe(audio * 0.01))
        output = self.engine.transcribe(np.tile(audio, 5))
        self.assertEqual(output.count("明天下午3点"), 5)
        self.assertEqual(output.count("改到4点"), 5)
