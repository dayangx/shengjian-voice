"""Synthetic PCM only. No input device, window or global hook."""
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

if sys.platform != "win32":
    raise unittest.SkipTest("Windows only")

import numpy as np

from voice_input import audio
from voice_input.widgets import _WaveClock


class WaveClockTests(unittest.TestCase):
    def test_irregular_delivery_keeps_audio_speed_between_updates(self):
        clock = _WaveClock()
        # 40 ms level windows arrive in groups of one to three with GUI jitter.
        latest = 2
        clock.supply(latest, 0., first=True)
        initial = latest - clock.offset
        for i in range(1, 301):
            now = i / 60
            if i % 9 in (4, 0):
                end = 2 + round(now * audio.LEVELS_PER_SECOND)
                clock.supply(end - latest, now)
                latest = end
            self.assertTrue(clock.tick(now))
            self.assertAlmostEqual(latest - clock.offset, initial + now * audio.LEVELS_PER_SECOND)
        self.assertAlmostEqual(latest - clock.offset - initial, audio.HISTORY)

    def test_exhausted_input_stops_and_restarts_without_extrapolation(self):
        clock = _WaveClock()
        clock.supply(2, 0., first=True)
        self.assertTrue(clock.tick(.016))
        self.assertFalse(clock.tick(.4))
        self.assertEqual(clock.offset, 0.)
        clock.supply(1, 2.)
        self.assertAlmostEqual(clock.offset, 1.)
        self.assertTrue(clock.tick(2.016))
        self.assertAlmostEqual(clock.offset, .6)
        self.assertFalse(clock.tick(2.05))
        self.assertEqual(clock.offset, 0.)

    def test_large_delivery_does_not_replay_old_motion(self):
        clock = _WaveClock()
        clock.supply(2, 0., first=True)
        clock.supply(100, .02)
        self.assertLess(clock.offset, .3 * audio.LEVELS_PER_SECOND)
        self.assertFalse(clock.tick(.4))


class WaveformTests(unittest.TestCase):
    def setUp(self):
        # Send exact sample counts without relying on OS scheduling or sleeping.
        clock = patch.object(audio, "time")
        self.clock = clock.start().monotonic
        self.addCleanup(clock.stop)
        self.clock.return_value = 10.
        self.capture = audio.Capture()
        self.size = self.capture.rate // audio.LEVELS_PER_SECOND

    def send(self, data, overflow=False, underflow=False):
        block = np.asarray(data, np.float32).reshape(-1, 1)
        status = SimpleNamespace(input_overflow=overflow, input_underflow=underflow)
        self.capture._receive(block, len(block), None, status)

    def test_sample_windows_ignore_callback_size_and_gui_poll_frequency(self):
        for rate in (16000, 44100, 48000):
            with self.subTest(rate=rate):
                self.capture = audio.Capture()
                self.capture.rate = rate
                count = rate // 25
                pcm = np.zeros(count * 3, dtype=np.float32)
                pcm[13] = -.8
                pcm[count * 2:] = .125
                for i in range(0, len(pcm), 377):
                    self.send(pcm[i:i+377])
                    self.capture.waveform()
                snapshot = self.capture.waveform()
                self.assertEqual(snapshot.position, 3)
                first, pause, last = snapshot.levels
                self.assertAlmostEqual(first.peak, .8)
                self.assertAlmostEqual(first.rms, .8 / count**.5)
                self.assertEqual(pause, audio.Level(0., 0.))
                self.assertEqual(last, audio.Level(.125, .125))
                self.assertEqual(snapshot, self.capture.waveform())
                np.testing.assert_array_equal(self.capture.stop(), pcm)

    def test_partial_window_is_previewed_once_and_callback_reuse_is_safe(self):
        block = np.full(self.size // 2, .25, np.float32)
        with patch.object(audio.Level, "measure") as measure:
            self.send(block)
            measure.assert_not_called()
        block.fill(0)
        preview = self.capture.waveform()
        self.send(block)
        complete = self.capture.waveform()
        self.assertEqual(preview.levels, (audio.Level(.25, .25),))
        self.assertEqual(complete.position, preview.position)
        self.assertAlmostEqual(complete.levels[0].rms, .25 / 2**.5)
        self.assertEqual(complete.levels[0].peak, .25)

    def test_distinct_waiting_silent_quiet_and_stalled_inputs(self):
        self.assertEqual(self.capture.waveform(), audio.Waveform())
        self.send(np.zeros(self.capture.rate))
        silent = self.capture.waveform()
        self.assertEqual(silent.state, "silent")
        self.assertTrue(all(x.rms == x.peak == 0 for x in silent.levels))
        self.send(np.full(self.capture.rate, .001))
        quiet = self.capture.waveform()
        self.assertEqual(quiet.state, "quiet")
        self.clock.return_value += .2
        self.assertEqual(quiet, self.capture.waveform())
        self.clock.return_value += .4
        stalled = self.capture.waveform()
        self.assertEqual(stalled.state, "stalled")
        self.assertFalse(stalled.levels)
        self.send(np.full(self.size, .1))
        resumed = self.capture.waveform()
        self.assertEqual(resumed.state, "live")
        self.assertEqual(len(resumed.levels), 1)

    def test_clipping_is_visible_even_when_last_chunk_is_quiet(self):
        self.send([-1.])
        self.send(np.zeros(self.size * 3 - 1))
        snapshot = self.capture.waveform()
        self.assertEqual(snapshot.state, "clipping")
        self.assertEqual(snapshot.levels[0].peak, 1.)
        self.assertEqual(snapshot.levels[-1].peak, 0.)
        self.send(np.full(self.capture.rate, .1))
        self.assertEqual(self.capture.waveform().state, "live")

    def test_capture_errors_mark_gaps_and_do_not_bridge_partial_windows(self):
        self.send([.125])
        self.send(np.full(self.size, .25), overflow=True)
        self.send(np.zeros(self.size), underflow=True)
        snapshot = self.capture.waveform()
        self.assertTrue(self.capture.overflow)
        self.assertEqual(snapshot.state, "dropped")
        self.assertEqual(snapshot.levels, (audio.Level(.125, .125), None,
                                           audio.Level(.25, .25), None))
        self.capture.stop(discard=True)
        self.assertEqual(self.capture.waveform(), audio.Waveform())

    def test_only_last_five_seconds_survive_a_slow_consumer(self):
        pcm = np.arange(150, dtype=np.float32) / 256
        self.send(np.repeat(pcm, self.size))
        snapshot = self.capture.waveform()
        self.assertEqual(snapshot.position, 150)
        self.assertEqual(len(snapshot.levels), 125)
        np.testing.assert_array_equal([v.peak for v in snapshot.levels], pcm[-125:])

    def test_single_producer_and_gui_reader_preserve_window_order(self):
        def produce():
            for i in range(1200):
                self.send(np.full(self.size // 4, (i // 4) / 512))

        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(produce)
            for _ in range(100):
                if future.done():
                    break
                self.capture.waveform()
            future.result()
        snapshot = self.capture.waveform()
        self.assertEqual(snapshot.position, 300)
        np.testing.assert_array_equal([v.peak for v in snapshot.levels],
                                      np.arange(175, 300) / 512)
