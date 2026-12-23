"""合成事件全部写入测试专用临时目录。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from voice_input import diagnostics


class TraceTests(unittest.TestCase):
    def setUp(self):
        self.local = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.local)))
        self.directory = self.local / "DayangVoice" / "diagnostics"
        self.now = datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc)
        self.clock = self.enterContext(patch.object(diagnostics, "datetime"))
        self.clock.now.return_value = self.now
        self.path = self.directory / "f8-2026-12-31.jsonl"

    def rows(self):
        return [json.loads(line) for line in self.path.read_text(encoding="utf8").splitlines()]

    def test_correlation_and_monotonic_duration(self):
        with patch.object(diagnostics.time, "monotonic_ns", side_effect=[0, 100, 120_000_000]):
            trace = diagnostics.Trace()
            self.assertRegex(trace.id, r"^[a-f0-9]{10}$")
            self.assertIsNone(trace.event("capture"))
            trace.event("received", mode="insert", source="cloud", size=123)
        other = diagnostics.Trace()
        other.event("failed", code="write_unknown")
        first, second, third = self.rows()
        self.assertEqual(first, dict(time=self.now.isoformat(timespec="milliseconds"),
                                     id=trace.id, stage="capture", elapsed_ms=0))
        self.assertEqual(second, dict(first, elapsed_ms=120, stage="received",
                                      mode="insert", source="cloud", size=123))
        self.assertNotEqual(other.id, trace.id)
        self.assertEqual((third["id"], third["code"]), (other.id, "write_unknown"))

    def test_dictation_is_separate_restricted_and_cleared_with_f8(self):
        trace = diagnostics.Trace(dictation=True)
        trace.event("capture", size=123)
        self.assertFalse(self.directory.exists())
        trace.event("paste", mode="insert", source="cloud", code="private note", size=123)
        trace.event("draft", code="keys")
        trace.event("copied", code="clipboard")
        trace.event("failed", code="write_unknown")
        alt = self.directory / "alt-2026-12-31.jsonl"
        rows = [json.loads(line) for line in alt.read_text().splitlines()]
        self.assertEqual(set(rows[0]), {"id", "stage", "time", "elapsed_ms"})
        self.assertEqual([r.get("code") for r in rows], [None, "keys", "clipboard", "write_unknown"])
        self.assertFalse(self.path.exists())
        diagnostics.Trace().event("open")
        self.clock.now.return_value = self.now + timedelta(days=3)
        self.assertEqual(diagnostics.cleanup(), 2)
        trace.event("draft", code="disabled")
        self.assertEqual(diagnostics.cleanup(clear=True), 1)

    def test_polish_has_separate_minimal_trace(self):
        trace = diagnostics.Trace(polish=True)
        trace.event("capture", size=900)
        trace.event("draft", code="unavailable", size=123, source="cloud")
        trace.event("paste", code="private", mode="insert")
        rows = [json.loads(line) for line in (self.directory / "polish-2026-12-31.jsonl").read_text().splitlines()]
        self.assertEqual([r.get("code") for r in rows], ["unavailable", None])
        self.assertEqual(set(rows[0]), {"id", "stage", "time", "elapsed_ms", "code"})
        self.assertEqual(set(rows[1]), set(rows[0]) - {"code"})
        self.clock.now.return_value = self.now + timedelta(days=3)
        self.assertEqual(diagnostics.cleanup(), 1)

    def test_no_free_text_or_implicit_conversions(self):
        trace = diagnostics.Trace()
        secret = "synthetic-title\nhttps://example.invalid/token"
        trace.event(secret)
        trace.event(["preview"])
        self.assertFalse(self.directory.exists())
        for value in (secret, "unlisted_ascii_code", [], {}, True, None, -1, 3.4, 10**50):
            self.assertIsNone(trace.event("failed", mode=value, source=value, code=value, size=value))
        rows = self.rows()
        self.assertEqual(len(rows), 9)
        for row in rows:
            self.assertEqual(set(row), {"time", "id", "stage", "elapsed_ms"})
            self.assertEqual((row["id"], row["stage"]), (trace.id, "failed"))
        self.assertNotIn("synthetic", self.path.read_text())

    def test_concurrent_writers_preserve_allowed_codes(self):
        codes = ["limit", "unavailable", "expired", "denied", "model", "unsupported", "timeout",
                 "network", "refused", "incomplete", "length", "cancelled", "storage", "browser",
                 "empty", "invalid", "too_long", "format", "position", "target", "request",
                 "write_unknown", "document", "unexpected"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda code: diagnostics.Trace().event("failed", code=code), codes))
        self.assertCountEqual([row["code"] for row in self.rows()], codes)

    def test_rollover_prune_and_clear_only_own_daily_files(self):
        self.assertEqual(diagnostics.cleanup(), 0)
        self.assertFalse(self.directory.exists())
        trace = diagnostics.Trace()
        for days in (3, 2, 1, 0):
            self.clock.now.return_value = self.now - timedelta(days=days)
            trace.event("open")
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()),
                         [f"f8-2026-12-{day}.jsonl" for day in (29, 30, 31)])
        for name in ("other.jsonl", "f8-2025-02-29.jsonl"):
            (self.directory / name).write_bytes(b"keep")
        (self.directory / "f8-2025-02-28.jsonl").mkdir()
        outside = self.local / "outside"
        outside.write_bytes(b"keep")
        (self.directory / "f8-2025-02-27.jsonl").hardlink_to(outside)
        self.clock.now.return_value = self.now + timedelta(days=1)
        self.assertEqual(diagnostics.cleanup(), 1)
        self.assertEqual(diagnostics.cleanup(clear=True), 2)
        self.assertEqual(len(list(self.directory.iterdir())), 4)
        self.assertEqual(outside.read_bytes(), b"keep")

    def test_no_fallback_or_errors_on_bad_directory_or_file(self):
        trace = diagnostics.Trace()
        for env in (dict(LOCALAPPDATA=""), dict(LOCALAPPDATA=".."), dict(OneDrive=str(self.local))):
            with patch.dict(os.environ, **env):
                self.assertIsNone(trace.event("capture"))
                self.assertIsNone(diagnostics.cleanup(clear=True))
        self.assertFalse(self.directory.exists())
        with patch.object(Path, "open", side_effect=PermissionError):
            self.assertIsNone(trace.event("done"))
        outside = self.local / "outside"
        outside.write_bytes(b"keep")
        self.path.hardlink_to(outside)
        trace.event("capture")
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual(diagnostics.cleanup(clear=True), 0)

    def test_changed_file_is_not_appended_to(self):
        trace = diagnostics.Trace()
        trace.event("open")
        outside = self.local / "outside"
        outside.write_bytes(b"keep")
        with patch.object(Path, "open", side_effect=outside.open):
            trace.event("verify")
        self.assertEqual(outside.read_bytes(), b"keep")
        self.assertEqual(len(self.rows()), 1)

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_junction_rejected_for_write_and_clear(self):
        import _winapi

        other = self.local / "other"
        other.mkdir()
        marker = other / self.path.name
        marker.write_bytes(b"keep")
        self.directory.parent.mkdir()
        _winapi.CreateJunction(str(other), str(self.directory))
        try:
            diagnostics.Trace().event("done")
            self.assertIsNone(diagnostics.cleanup(clear=True))
            self.assertEqual(marker.read_bytes(), b"keep")
        finally:
            self.directory.rmdir()
