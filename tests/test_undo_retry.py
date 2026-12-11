"""撤销前置失败应保留动作记录，排除故障后可直接重试。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.internals.fsutil import reserve_target
from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class UndoRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.path = self.source / "a.mp4"
        self.path.write_bytes(b"original video")
        self.service = ShizhenService(self.root)
        self.addCleanup(self.service.close)
        self.service._schedule_media_probe_if_needed = lambda video: None
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.archive), auto_generate_previews=False,
        ))
        self.service.scan_source_dir()
        self.service.archive_current(operation_id="archive-1")
        self.before = self.service.trash.actions.load()

    def check_retry(self, result: dict) -> None:
        self.assertFalse(result["restored"])
        self.assertTrue(result["error"])
        self.assertEqual(self.service.trash.actions.load(), self.before)
        self.assertEqual((self.archive / "a.mp4").read_bytes(), b"original video")
        self.assertFalse(self.path.exists(), "不能留下占位文件")
        self.assertTrue(self.service.undo_last_action()["restored"])
        self.assertEqual(self.path.read_bytes(), b"original video")
        self.assertEqual(self.service.trash.actions.load(), [])
        self.assertEqual(self.service.get_operation("archive-1").status, "undone")

    def test_cross_device_space_precheck_is_retryable(self) -> None:
        with (
            mock.patch("shizhen.internals.fsutil._same_device", return_value=False),
            mock.patch("shizhen.internals.fsutil.free_bytes", return_value=0),
        ):
            result = self.service.undo_last_action()
        self.check_retry(result)

    def test_permission_failure_is_retryable(self) -> None:
        with mock.patch("shizhen.internals.fsutil.move_path_safely", side_effect=PermissionError("denied")):
            result = self.service.undo_last_action()
        self.check_retry(result)

    def test_name_reservation_failure_is_retryable(self) -> None:
        with mock.patch("shizhen.internals.fsutil.reserve_target", side_effect=RuntimeError("no free name")):
            result = self.service.undo_last_action()
        self.check_retry(result)

    def test_restart_completes_same_device_move_after_undo_crash(self) -> None:
        action = self.service.trash.actions.reserve_latest("archive-1")
        self.assertIsNotNone(action)
        target = reserve_target(self.source, "a.mp4")
        self.service.trash.actions.set_undo_target(action, target)
        os.replace(self.archive / "a.mp4", target)
        self.service.close()

        restarted = ShizhenService(self.root)
        self.addCleanup(restarted.close)
        self.assertEqual(self.path.read_bytes(), b"original video")
        self.assertEqual(restarted.trash.actions.load(), [])
        self.assertEqual(restarted.get_operation("archive-1").status, "undone")
        self.assertEqual(restarted.get_dashboard_state().pending_videos, 1)
