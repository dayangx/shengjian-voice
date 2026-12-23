"""Windows audio acquisition without a live microphone."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch, Mock

if sys.platform != 'win32':
    raise unittest.SkipTest("Windows only")

import numpy as np

from voice_input import audio
from voice_input.app import Controller, same_wording


class CaptureTests(unittest.TestCase):
    def test_resample(self):
        for rate in (44100, 48000, 16000, 8000):
            samples = np.sin(np.arange(rate) * (2 * np.pi * 440 / rate)).astype('float32')
            actual = audio.mono16k(samples, rate)
            self.assertEqual(actual.dtype, np.float32)
            self.assertEqual(len(actual), 16000)
            self.assertAlmostEqual(float(np.std(actual)), 2**-0.5, delta=.02)

    def test_cap_and_discard(self):
        c = audio.Capture()
        block = np.ones((512, 1), dtype=np.float32)
        c.frames = audio.MAX_SECONDS * c.rate - 3
        with self.assertRaises(audio.sd.CallbackStop):
            c._receive(block, len(block), None, SimpleNamespace(input_overflow=True))
        self.assertTrue(c.full.is_set() and c.overflow)
        self.assertEqual(len(c.stop()), 3)
        self.assertFalse(c.chunks)
        c.chunks.append(block[:, 0])
        self.assertEqual(len(c.stop(discard=True)), 0)
        self.assertFalse(c.chunks)

    def test_failed_stream_closes(self):
        c = audio.Capture()
        with (patch.object(audio.sd, 'query_devices', return_value={'default_samplerate': 48000}),
              patch.object(audio.sd, 'InputStream') as ctor):
            ctor.return_value.start.side_effect = RuntimeError("device offline")
            with self.assertRaises(RuntimeError):
                c.start(1)
            self.assertIsNone(c.stream)
            ctor.return_value.close.assert_called_once()

    def test_no_automatic_word_changes(self):
        self.assertTrue(same_wording("我先说一下", "我，先说一下。"))
        self.assertFalse(same_wording("今天不改", "今天改"))
        self.assertFalse(same_wording("明天 5%", "明天 15%"))

    def test_delivery_cannot_follow_cancellation_or_superseding_request(self):
        c = Mock(serial=7, state="delivering", alive=True, collab=False, polishing=False,
                 source="第一段。第二段。", draft="第一段。\n第二段。")
        c.keys.cancel_pending = False
        c.keys.pressed.return_value = False
        c.window.winId.return_value = 123
        with (patch("voice_input.app.DictationTarget") as target,
              patch("voice_input.app._keys_up", return_value=True)):
            target.return_value.insert.return_value = True
            Controller.deliver(c, 6)
            c.state = "idle"
            Controller.deliver(c, 7)
            target.assert_not_called()
            c.state = "delivering"
            Controller.deliver(c, 7)
            target.assert_called_once_with(owner_hwnd=123)
            target.return_value.insert.assert_called_once_with("第一段。第二段。")
            self.assertEqual(c.draft, "第一段。\n第二段。")
        c.target.insert.assert_not_called()
        c.keys.set_cancel.assert_called_once_with(False)

    def test_f8_plain_preview_keeps_paragraphs_even_when_source_is_one_line(self):
        c = Mock(serial=1, state="delivering", alive=True, collab=True, polishing=False,
                 source="帮我分成两段。", draft="一。\n\n二。", rich_text="")
        c.result.table_rows = ()
        c.keys.cancel_pending = False
        c.keys.pressed.return_value = False
        c.target.insert.return_value = True
        with patch("voice_input.app.DictationTarget") as plain:
            Controller.deliver(c, 1)
            plain.assert_not_called()
        c.target.insert.assert_called_once_with("一。\n\n二。")

    def test_waited_delivery_cancelled_or_keys_still_held_never_pastes(self):
        c = Mock(serial=7, state="delivering", alive=True, collab=False, polishing=False, draft="等候期间")
        c.keys.cancel_pending = False
        c.keys.pressed.return_value = True
        with (patch("voice_input.app.DictationTarget") as target,
              patch("voice_input.app.QTimer.singleShot") as timer):
            Controller.deliver(c, 7, deadline=float("inf"))
            timer.assert_called_once()
            c.keys.set_cancel.assert_not_called()
            c.save_recording.assert_not_called()
            c.keys.cancel_pending = True
            Controller.deliver(c, 7, deadline=0)
            c.cancel.assert_called_once()
            c.keys.cancel_pending = False
            Controller.deliver(c, 7, deadline=0)
            c.offer_copy.assert_called_once_with("按键尚未松开")
            target.assert_not_called()

    def test_copied_only_and_partial_send_have_distinct_status(self):
        for attempted in (True, False):
            c = Mock(serial=3, state="delivering", alive=True, collab=False, polishing=False, draft="文字")
            c.keys.cancel_pending = False
            c.keys.pressed.return_value = False
            c.window.winId.return_value = 123
            with (patch("voice_input.app.DictationTarget") as target,
                  patch("voice_input.app._keys_up", return_value=True)):
                t = target.return_value
                t.insert.return_value = False
                t.reason, t.clipboard_written, t.paste_attempted = "剪贴板已变化", True, attempted
                Controller.deliver(c, 3)
                t.insert.assert_called_once()
                if attempted:
                    c.log_dictation.assert_called_once_with("failed", "write_unknown")
                    self.assertEqual(c.notice.call_args.args[0], "粘贴未确认")
                else:
                    c.log_dictation.assert_called_once_with("copied", "clipboard")
                    c.offer_copy.assert_called_once_with("剪贴板已变化，未粘贴")

    def test_never_paste_dropped_words_or_missing_audio(self):
        for missing, draft in ((False, "可以开。"), (True, "不可以开。")):
            c = Mock(serial=1, state="working", alive=True, bad_audio=missing, auto_stop=False,
                     collab=False, polishing=False)
            c.keys.cancel_pending = False
            c.window.auto.isChecked.return_value = True
            c.target.auto_allowed = True
            Controller.finish(c, 1, "不可以开。", draft, "规则整理")
            c.ready_draft.assert_called_once()
            c.target.insert.assert_not_called()
            c.deliver.assert_not_called()

    def test_escape_already_received_before_worker_result_or_delivery(self):
        for state in ("working", "delivering"):
            c = Mock(serial=9, state=state, alive=True, bad_audio=False)
            c.keys.cancel_pending = True
            samples = np.ones(50, dtype=np.float32)
            if state == "working":
                Controller.finish(c, 9, "文字", "文字", "原样转写", samples)
            else:
                Controller.deliver(c, 9, samples, "原样转写")
            c.cancel.assert_called_once()
            c.target.insert.assert_not_called()
            c.save_recording.assert_not_called()

    def test_cache_only_successful_current_enabled_audio(self):
        c = Mock(serial=3, alive=True, bad_audio=False, cache_enabled=True,
                 source="识别原文", draft="成稿")
        samples = np.ones(50, dtype=np.float32)
        for disabled in (dict(cache_enabled=False), dict(bad_audio=True), dict(alive=False),
                         dict(serial=4), dict(source=" ")):
            with patch.multiple(c, **disabled):
                Controller.save_recording(c, 3, samples, "AI 断句")
        Controller.save_recording(c, 3, None, "AI 断句")
        c.storage.submit.assert_not_called()
        Controller.save_recording(c, 3, samples, "AI 断句")
        c.storage.submit.assert_called_once_with(
            c.cache_task, 3, "save", samples, "识别原文", "成稿", "AI 断句")

    def test_no_stale_result_when_device_missing(self):
        c = Mock(serial=2, pending=True)
        c.window.devices.currentData.return_value = None
        Controller.start(c)
        self.assertFalse(c.pending)
        c.window.devices.currentData.return_value = 42
        c.window.winId.return_value = 123
        c.pending = True
        with (patch("voice_input.app.DictationTarget") as target, patch("voice_input.app.Capture") as capture):
            capture.return_value.start.side_effect = ValueError("unavailable")
            Controller.start(c)
            target.assert_not_called()
        self.assertFalse(c.pending)

    def test_disconnected_device_no_delivery(self):
        class Lost:
            @property
            def active(self):
                raise RuntimeError("offline")

        c = Mock(state='recording', target=None, auto_stop=False)
        c.capture.full.is_set.return_value = False
        c.capture.stream = Lost()
        c.recording_active.side_effect = lambda: Controller.recording_active(c)
        c.started = __import__('time').monotonic()
        Controller.tick(c)
        Controller.stop_capture(c)
        self.assertEqual(c.interrupted.call_count, 2)
        c.worker.submit.assert_not_called()
