"""会话列表（扫描快照）状态机：处理只改状态、条目不离开列表；导航只走待审查。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class SessionListStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        for name in ("a.mp4", "b.mp4", "c.mp4"):
            (self.source / name).write_bytes(b"fake-video")
        self.service = ShizhenService(self.root)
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

    def test_processing_keeps_entries_and_advances(self) -> None:
        state = self.service.get_dashboard_state()
        self.assertEqual((state.total_videos, state.pending_videos), (3, 3))
        self.assertEqual(state.current_video.name, "a.mp4")

        self.service.delete_current()
        state = self.service.get_dashboard_state()
        self.assertEqual(
            (state.total_videos, state.pending_videos, state.processed_videos), (3, 2, 1)
        )
        self.assertEqual(state.current_video.name, "b.mp4")

        self.service.archive_current()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.current_video.name, "c.mp4")
        self.assertEqual(state.processed_videos, 2)

        self.service.delete_current()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.pending_videos, 0)
        self.assertIsNone(state.current_video, "全部处理完后没有当前条")
        self.assertEqual(state.total_videos, 3, "会话列表总数始终不变")
        self.assertEqual(
            sorted(v.status for v in self.service.index.videos),
            ["archived", "deleted", "deleted"],
        )

    def test_navigation_skips_processed_entries(self) -> None:
        # 处理 a（当前条）→ 前进到 b；从 b 往回导航不应回到已处理的 a
        self.service.delete_current()
        self.assertEqual(self.service.get_dashboard_state().current_video.name, "b.mp4")

        self.service.previous_video()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.current_video.name, "b.mp4", "前面没有待审查条目时游标不动")

        self.service.next_video()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.current_video.name, "c.mp4")

    def test_undo_returns_cursor_to_restored_entry(self) -> None:
        self.service.delete_current()  # a
        self.service.next_video()  # 走到 c
        self.assertEqual(self.service.get_dashboard_state().current_video.name, "c.mp4")

        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"))
        state = self.service.get_dashboard_state()
        self.assertEqual(state.current_video.name, "a.mp4", "撤销后游标回到恢复的条目")
        self.assertEqual(state.pending_videos, 3)

    def test_queue_only_enqueues_pending(self) -> None:
        self.service.update_settings(SettingsUpdate(auto_generate_previews=True))
        marked = self.service.index.videos[0]
        self.service.index.set_status(marked.video_id, "done")

        with mock.patch.object(self.service.queue, "run_preview_generation") as run_preview:
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle(timeout=15))

        processed_ids = {call.args[0].video_id for call in run_preview.call_args_list}
        self.assertNotIn(marked.video_id, processed_ids, "已处理条目不进队列")
        self.assertEqual(len(processed_ids), 2)

    def test_scan_lists_in_place_marked_as_done(self) -> None:
        # 原地模式：归档 a（标记完成）→ 重扫后仍在列表但状态 done
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.service.scan_source_dir()
        name = self.service.get_dashboard_state().current_video.name
        self.service.archive_current()
        self.service.scan_source_dir()

        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 2)
        done = [v for v in self.service.index.videos if v.status == "done"]
        self.assertEqual([v.path.name for v in done], [name])


if __name__ == "__main__":
    unittest.main()
