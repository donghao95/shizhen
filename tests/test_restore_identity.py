"""重名恢复必须保持文件、列表、缓存及重启快照的身份一致。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.internals.videos import stable_id
from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class RestoreIdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.original = self.source / "a.mp4"
        self.original.write_bytes(b"original video")
        self.service = self.new_service()
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.root / "archive"), auto_generate_previews=False,
        ))
        self.service.scan_source_dir()

    def new_service(self) -> ShizhenService:
        service = ShizhenService(self.root)
        service._schedule_media_probe_if_needed = lambda video: None
        return service

    def tearDown(self) -> None:
        self.service.close()
        self.tmp.cleanup()

    def exercise_restore(self, mode: str, *, rescan: bool = False) -> None:
        service = self.service
        old_id = service.index.current().video_id
        preview = service.cache_paths.preview_dir(old_id)
        preview.mkdir(parents=True)
        (preview / "shot_01.jpg").write_bytes(b"original screenshot")
        subtitle = service.cache_paths.subtitle_dir(old_id)
        subtitle.mkdir(parents=True)
        (subtitle / "original.srt").write_text("original subtitle")
        service.ledger.entries[old_id].original_subtitle = str(subtitle / "original.srt")
        service.ledger.save()
        if mode == "archive":
            service.archive_current(old_id, "archive-original")
        else:
            service.delete_current(old_id, "delete-original")
        self.original.write_bytes(b"new unrelated video")
        if rescan:
            service.scan_source_dir()
        if mode == "trash":
            date = next(iter(service.trash.load_index()))
            result = service.restore_trash(date)
            self.assertEqual(result["restored_files"], 1)
            target = Path(result["items"][0]["restored_to"])
        else:
            result = service.undo_last_action()
            self.assertTrue(result["restored"])
            target = Path(result["restored_to"])
        restored = service.index.current()
        self.assertEqual(target.name, "a (1).mp4")
        self.assertEqual(restored.path, target)
        self.assertEqual(restored.size_bytes, len(b"original video"))
        self.assertEqual(restored.video_id, stable_id(target, source_dir=str(self.source)))
        self.assertNotEqual(restored.video_id, old_id)
        self.assertEqual(len(service.index.videos), 2 if rescan else 1)
        restored_id = restored.video_id
        self.assertEqual(
            (service.cache_paths.preview_dir(restored_id) / "shot_01.jpg").read_bytes(),
            b"original screenshot",
        )
        view = service.get_dashboard_state().current_video
        self.assertIn(restored_id, view.preview_urls[0])
        self.assertEqual(view.subtitle_preview, "original subtitle")
        self.assertFalse(service.cache_paths.preview_dir(old_id).exists())
        service.close()
        self.service = self.new_service()
        service = self.service
        self.assertEqual(service.index.current().path, target)
        self.assertEqual(service.index.current().video_id, restored_id)
        self.assertEqual(service.get_dashboard_state().current_video.subtitle_preview, "original subtitle")
        # 再删一次，必须只搬走恢复文件，原位置的新视频保持不变。
        service.delete_current(restored_id, "delete-restored")
        self.assertFalse(target.exists())
        self.assertEqual(self.original.read_bytes(), b"new unrelated video")

    def test_delete_undo_collision(self) -> None:
        self.exercise_restore("delete")

    def test_archive_undo_collision(self) -> None:
        self.exercise_restore("archive")

    def test_trash_restore_collision(self) -> None:
        self.exercise_restore("trash")

    def test_rescan_before_restore_keeps_new_file_in_list(self) -> None:
        self.exercise_restore("trash", rescan=True)
