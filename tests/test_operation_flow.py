from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class OperationFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.source = root / "source"
        self.archive = root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            (self.source / name).write_bytes(name.encode())
        self.service = ShizhenService(root)
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.source),
                archive_dir=str(self.archive),
                auto_generate_previews=False,
            )
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_operation_targets_id_not_server_cursor_and_is_idempotent(self) -> None:
        ids = {video.path.name: video.video_id for video in self.service.index.videos}
        self.service.delete_current(ids["b.mp4"], "op-b")
        self.assertTrue((self.source / "a.mp4").exists())
        self.assertFalse((self.source / "b.mp4").exists())
        self.assertEqual(self.service.get_operation("op-b").status, "completed")
        self.service.delete_current(ids["b.mp4"], "op-b")
        self.assertEqual(len(list((self.archive / "_trash").rglob("b*.mp4"))), 1)

    def test_failed_operation_is_reinserted_and_same_id_can_retry(self) -> None:
        video = self.service.index._by_id[next(iter(self.service.index._by_id))]
        with patch.object(self.service.trash, "move_to_trash", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                self.service.delete_current(video.video_id, "op-retry")
        self.assertEqual(self.service.get_operation("op-retry").status, "failed")
        self.assertEqual(self.service.get_dashboard_state().total_videos, 3)
        self.service.delete_current(video.video_id, "op-retry")
        self.assertEqual(self.service.get_operation("op-retry").status, "completed")

    def test_operation_journal_survives_service_restart(self) -> None:
        video = self.service.index.videos[0]
        root = self.service.project_root
        self.service.delete_current(video.video_id, "op-persist")
        self.service.close()
        restarted = ShizhenService(root)
        try:
            self.assertEqual(restarted.get_operation("op-persist").status, "completed")
            self.assertEqual(json.loads((root / ".runtime" / "operations.json").read_text())["version"], 1)
        finally:
            restarted.close()

    def test_restart_reconciles_move_that_finished_before_crash(self) -> None:
        video = self.service.index.videos[0]
        root = self.service.project_root
        source_path = video.path
        target_path = self.archive / source_path.name
        source_path.replace(target_path)
        journal = {
            "version": 1,
            "operations": {
                "op-crash": {
                    "operation_id": "op-crash",
                    "action": "archive",
                    "video_id": video.video_id,
                    "status": "running",
                    "source_path": str(source_path),
                    "target_path": str(target_path),
                    "attempts": 1,
                    "created_at": 1.0,
                    "updated_at": 2.0,
                }
            },
        }
        operations_path = root / ".runtime" / "operations.json"
        operations_path.write_text(json.dumps(journal), encoding="utf-8")
        self.service.close()
        restarted = ShizhenService(root)
        try:
            record = restarted.get_operation("op-crash")
            self.assertIsNotNone(record)
            self.assertEqual(record.status, "completed")
            self.assertEqual(record.target_path, str(target_path))
            self.assertIsNone(record.error)
        finally:
            restarted.close()

    def test_duplicate_running_operation_is_rejected_before_video_lookup(self) -> None:
        video = self.service.index.videos[0]
        entered = threading.Event()
        release = threading.Event()
        original_move = self.service.trash.move_to_trash

        def blocked_move(path: Path, video_id: str | None = None) -> Path:
            entered.set()
            self.assertTrue(release.wait(timeout=5))
            return original_move(path, video_id)

        with patch.object(self.service.trash, "move_to_trash", side_effect=blocked_move):
            worker = threading.Thread(
                target=lambda: self.service.delete_current(video.video_id, "op-concurrent"),
                daemon=True,
            )
            worker.start()
            self.assertTrue(entered.wait(timeout=5))
            with self.assertRaisesRegex(RuntimeError, "operation already in progress"):
                self.service.delete_current(video.video_id, "op-concurrent")
            with self.assertRaisesRegex(RuntimeError, "video operation already in progress"):
                self.service.delete_current(video.video_id, "op-other")
            release.set()
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        self.assertEqual(self.service.get_operation("op-concurrent").status, "completed")

    def test_archive_without_destination_does_not_leave_running_operation(self) -> None:
        self.service.update_settings(SettingsUpdate(archive_dir=""))
        video = self.service.index.videos[0]
        with self.assertRaisesRegex(RuntimeError, "archive directory is not configured"):
            self.service.archive_current(video.video_id, "op-no-archive-dir")
        self.assertIsNone(self.service.get_operation("op-no-archive-dir"))

    def test_in_place_archive_failure_is_retryable(self) -> None:
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.service.scan_source_dir()
        video = self.service.index.videos[0]
        original_save = self.service.ledger.save
        with patch.object(self.service.ledger, "save", side_effect=OSError("manifest offline")):
            with self.assertRaisesRegex(OSError, "manifest offline"):
                self.service.archive_current(video.video_id, "op-in-place")
        self.assertEqual(self.service.get_operation("op-in-place").status, "failed")
        self.assertIn(video.video_id, self.service.index._by_id)
        with patch.object(self.service.ledger, "save", side_effect=original_save):
            self.service.archive_current(video.video_id, "op-in-place")
        self.assertEqual(self.service.get_operation("op-in-place").status, "completed")


if __name__ == "__main__":
    unittest.main()
