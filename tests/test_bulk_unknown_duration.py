"""时长未知不等于短视频；组合规则仍可独立命中体积条件。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.models import BulkCleanupRule, SettingsUpdate
from shizhen.service import ShizhenService


class UnknownDurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        source = root / "source"
        source.mkdir()
        for name in ("unknown", "short", "long"):
            (source / f"{name}.mp4").write_bytes(b"video")
        self.service = ShizhenService(root)
        self.addCleanup(self.service.close)
        self.service._schedule_media_probe_if_needed = lambda video: None
        self.service.update_settings(SettingsUpdate(
            source_dir=str(source), archive_dir=str(root / "archive"), auto_generate_previews=False,
        ))
        self.service.scan_source_dir()
        self.videos = {v.path.stem: v for v in self.service.index.videos}
        self.videos["short"].duration_seconds = 10
        self.videos["long"].duration_seconds = 120
        patcher = mock.patch.object(self.service.probe, "ffprobe_media", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_failed_probe_is_not_selected_or_deleted(self) -> None:
        rule = BulkCleanupRule(enable_duration=True, max_duration_seconds=60)
        preview = self.service.preview_bulk_cleanup(rule, 1, 20)
        self.assertEqual([item.name for item in preview.items], ["short.mp4"])
        self.assertEqual(preview.selected_candidates, 1)
        result = self.service.execute_bulk_cleanup(rule, [], wait=True)
        self.assertEqual(result.deleted_count, 1)
        self.assertTrue(self.videos["unknown"].path.is_file())
        self.assertTrue(self.videos["long"].path.is_file())
        self.assertFalse(self.videos["short"].path.exists())

    def test_unknown_duration_with_size_and_or_rules(self) -> None:
        for mode, expected in (("all", {"short.mp4"}), ("any", {"unknown.mp4", "short.mp4", "long.mp4"})):
            with self.subTest(mode=mode):
                rule = BulkCleanupRule(
                    enable_size=True, max_size_bytes=10,
                    enable_duration=True, max_duration_seconds=60, match_mode=mode,
                )
                preview = self.service.preview_bulk_cleanup(rule, 1, 20)
                self.assertEqual({item.name for item in preview.items}, expected)
                for item in preview.items:
                    if item.name == "unknown.mp4":
                        self.assertTrue(item.matched_size)
                        self.assertFalse(item.matched_duration)

    def test_invalid_durations_never_match(self) -> None:
        rule = BulkCleanupRule(enable_duration=True, max_duration_seconds=60)
        for duration in (-1, float("nan"), float("inf"), float("-inf")):
            with self.subTest(duration=duration):
                self.videos["unknown"].duration_seconds = duration
                self.service.bulk.reset_selection()
                preview = self.service.preview_bulk_cleanup(rule, 1, 20)
                self.assertEqual([item.name for item in preview.items], ["short.mp4"])
