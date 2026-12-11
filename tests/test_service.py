from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import BulkCleanupRule, ProviderConfig, SettingsUpdate
from shizhen.service import ShizhenService


def create_sample_video(target: Path, duration: int = 6) -> None:
    import subprocess

    completed = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=640x360:rate=1",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=1000:duration={duration}",
            "-shortest",
            "-t",
            str(duration),
            str(target),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(completed.stderr)


class ShizhenServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.tmpdir.name)
        self.source_dir = self.project_root / "source"
        self.archive_dir = self.project_root / "archive"
        self.source_dir.mkdir()
        self.archive_dir.mkdir()
        create_sample_video(self.source_dir / "alpha.mp4")
        create_sample_video(self.source_dir / "beta.mp4")
        nested = self.source_dir / "nested"
        nested.mkdir()
        create_sample_video(nested / "nested.mp4")

        self.service = ShizhenService(self.project_root)
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.source_dir),
                archive_dir=str(self.archive_dir),
                screenshot_count=4,
                auto_generate_previews=True,
                auto_generate_subtitles=False,
                auto_translate_subtitles=False,
                subtitle_generator=ProviderConfig(mode="stub"),
                subtitle_translator=ProviderConfig(mode="stub"),
            )
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_scan_includes_subdirectories_by_default(self) -> None:
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        names = {video.path.name for video in self.service.index.videos}
        self.assertEqual(names, {"alpha.mp4", "beta.mp4", "nested.mp4"})

    def test_scan_can_exclude_subdirectories(self) -> None:
        self.service.update_settings(SettingsUpdate(include_subdirs=False))
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 2)
        names = {video.path.name for video in self.service.index.videos}
        self.assertEqual(names, {"alpha.mp4", "beta.mp4"})

    def test_in_place_archive_marks_and_skips_rescan(self) -> None:
        # 原地归档 = 归档目录与源目录相同（不再有独立开关）
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source_dir)))
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        current = state.current_video
        self.assertTrue(current.source_path.endswith("alpha.mp4"))
        path = Path(current.source_path)
        self.service.archive_current()
        self.assertTrue(path.exists())
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3, "会话列表总数不因处理减少")
        self.assertEqual(state.pending_videos, 2)
        # 再扫：已整理条目进列表但状态 done，审查流（pending/当前条）看不到
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 2)
        done = [v for v in self.service.index.videos if v.status == "done"]
        self.assertEqual([v.path.name for v in done], ["alpha.mp4"])
        self.assertNotEqual(state.current_video.name, "alpha.mp4")

    def test_in_place_archive_undo_restores_to_list(self) -> None:
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source_dir)))
        self.service.scan_source_dir()
        current = self.service.get_dashboard_state().current_video
        path = Path(current.source_path)
        self.service.archive_current()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 2)
        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"))
        self.assertTrue(path.exists())
        state = self.service.get_dashboard_state()
        self.assertEqual(state.pending_videos, 3)
        self.assertEqual(state.current_video.name, "alpha.mp4")

    def test_pick_folder_reports_video_stats(self) -> None:
        listing = self.service.pick_folder(str(self.source_dir))
        self.assertEqual(listing["path"], str(self.source_dir))
        self.assertEqual(listing["video_count"], 3)
        self.assertGreater(listing["video_size_bytes"], 0)
        self.assertEqual(listing["subdir_count"], 1)
        self.assertTrue(listing["is_current_source"])
        names = {item["name"] for item in listing["videos"]}
        self.assertIn("alpha.mp4", names)
        self.assertIn("nested.mp4", names)
        nested = next(item for item in listing["videos"] if item["name"] == "nested.mp4")
        self.assertEqual(nested["rel_path"], "nested/nested.mp4")

    def test_ts_extension_supported(self) -> None:
        create_sample_video(self.source_dir / "ts_sample.ts")
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 4)

    def test_generate_previews_and_subtitles(self) -> None:
        current = self.service.get_dashboard_state().current_video
        self.service.generate_previews_for_video(current.video_id)
        self.service.generate_original_subtitle_for_video(current.video_id)

        updated = self.service.get_dashboard_state().current_video
        self.assertEqual(len(updated.preview_urls), 4)
        self.assertTrue(updated.has_original_subtitle)
        self.assertFalse(updated.has_translated_subtitle)
        self.assertIn("Stub subtitle", updated.subtitle_preview)

    def test_dashboard_state_does_not_expose_legacy_preload_status(self) -> None:
        state = self.service.get_dashboard_state()
        self.assertFalse(hasattr(state, "preload"))

    def test_list_video_views_returns_full_window_without_wraparound(self) -> None:
        create_sample_video(self.source_dir / "gamma.mp4")
        create_sample_video(self.source_dir / "delta.mp4")
        self.service.scan_source_dir()

        alpha = self.service.get_dashboard_state().current_video
        self.service.generate_previews_for_video(alpha.video_id)

        window = self.service.list_video_views(start_index=0, count=3)
        self.assertEqual([item.name for item in window], ["alpha.mp4", "beta.mp4", "delta.mp4"])
        self.assertEqual(len(window[0].preview_urls), 4)
        self.assertEqual(window[0].index, 1)
        self.assertEqual(window[0].total, 5)
        self.assertEqual(window[1].preview_urls, [])

        tail = self.service.list_video_views(start_index=3, count=5)
        self.assertEqual([item.name for item in tail], ["gamma.mp4", "nested.mp4"])
        self.assertEqual(tail[0].index, 4)

    def test_batch_queue_only_generates_previews(self) -> None:
        self.service.enqueue_missing_jobs()
        self.assertTrue(self.service.wait_for_idle(timeout=20))

        for video in self.service.index.videos:
            entry = self.service.ledger.entry_for(video)
            self.assertTrue(self.service.previews.files_for(video.video_id))
            self.assertIsNone(entry.original_subtitle)

    def test_archive_advances_to_next_video(self) -> None:
        videos = list(self.service.index.videos)
        self.assertGreaterEqual(len(videos), 2)
        self.service.index.cursor = 0
        before_name = videos[0].path.name
        self.service.archive_current()
        after = self.service.get_dashboard_state().current_video
        self.assertIsNotNone(after)
        self.assertEqual(after.name, videos[1].path.name)
        self.assertNotEqual(after.name, before_name)

    def test_archive_moves_video_and_promotes_subtitles(self) -> None:
        current = self.service.get_dashboard_state().current_video
        self.service.generate_original_subtitle_for_video(current.video_id)
        self.service.generate_previews_for_video(current.video_id)

        self.service.archive_current()

        self.assertFalse((self.source_dir / "alpha.mp4").exists())
        self.assertTrue((self.archive_dir / "alpha.mp4").exists())
        self.assertTrue((self.archive_dir / "alpha.srt").exists())
        cache_root = self.source_dir / ".shizhen"
        # 截图已 park 到回收站 _assets，不在源缓存里
        self.assertFalse((cache_root / "previews" / current.video_id).exists())
        self.assertTrue((self.archive_dir / "_trash" / "_assets" / current.video_id / "previews").is_dir())

    def test_delete_sends_to_recycle_bin_and_parks_previews(self) -> None:
        current = self.service.get_dashboard_state().current_video
        self.service.generate_previews_for_video(current.video_id)
        preview_dir = self.source_dir / ".shizhen" / "previews" / current.video_id
        self.assertTrue(preview_dir.exists())
        original_path = Path(current.source_path)

        self.service.delete_current()

        # 视频本体已离开源目录，并出现在回收站里
        self.assertFalse(original_path.exists())
        trashed = list((self.archive_dir / "_trash").rglob(original_path.name))
        self.assertEqual(len(trashed), 1)
        # 恢复索引已记录
        self.assertTrue((self.archive_dir / "_trash" / "restore-index.tsv").exists())

        # 截图 park 到 _assets，撤销后可还原
        self.assertFalse(preview_dir.exists())
        self.assertTrue((self.archive_dir / "_trash" / "_assets" / current.video_id / "previews").is_dir())
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 3, "会话列表总数不因处理减少")
        self.assertEqual(state.pending_videos, 2)

    def test_start_and_stop_queue(self) -> None:
        original_run_preview = self.service.queue.run_preview_generation

        def slow_preview(video):
            time.sleep(0.2)
            original_run_preview(video)

        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=slow_preview):
            self.service.enqueue_missing_jobs()
            time.sleep(0.05)
            self.service.request_stop()
            self.assertTrue(self.service.wait_for_idle(timeout=10))

        queue_state = self.service.get_dashboard_state().queue.state
        self.assertIn(queue_state, {"stopped", "idle"})

    def test_queue_detail_updates_while_running(self) -> None:
        self.service.update_settings(SettingsUpdate(auto_generate_subtitles=False))
        entered = threading.Event()
        release = threading.Event()

        def slow_preview(video):
            self.service.queue.set_active_video(video)
            self.service.queue.set_stage("preview", "test progress", step_index=1, step_total=4)
            entered.set()
            self.assertTrue(release.wait(timeout=5))

        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=slow_preview):
            self.service.enqueue_missing_jobs()
            try:
                self.assertTrue(entered.wait(timeout=5))
                deadline = time.monotonic() + 5
                queue = self.service.get_dashboard_state().queue
                # entered 可以来自第二个 worker；第一个 worker 的 pending
                # 占位不代表 preview 阶段已开始，必须等首项自己的阶段推进。
                while time.monotonic() < deadline and (len(queue.active_workers) < 2 or queue.current_stage != "preview"):
                    time.sleep(0.05)
                    queue = self.service.get_dashboard_state().queue
                self.assertEqual(queue.current_video_name, "alpha.mp4")
                self.assertEqual(queue.current_stage, "preview")
                self.assertEqual(queue.current_detail, "test progress")
                self.assertEqual(queue.stage_step_index, 1)
                self.assertEqual(queue.stage_step_total, 4)
                self.assertGreaterEqual(len(queue.active_workers), 1)
            finally:
                release.set()
            self.assertTrue(self.service.wait_for_idle(timeout=10))

    def test_queue_does_not_turn_idle_while_other_worker_is_still_running(self) -> None:
        self.service.update_settings(SettingsUpdate(auto_generate_subtitles=False))
        gate = threading.Barrier(2)
        slow_release = threading.Event()
        fast_done = threading.Event()

        def controlled_preview(video):
            gate.wait(timeout=5)
            if video.path.name == "alpha.mp4":
                self.assertTrue(slow_release.wait(timeout=5))
            else:
                fast_done.set()

        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=controlled_preview):
            self.service.enqueue_missing_jobs()
            self.assertTrue(fast_done.wait(timeout=5))
            queue = self.service.get_dashboard_state().queue
            self.assertEqual(queue.state, "running")
            slow_release.set()
            self.assertTrue(self.service.wait_for_idle(timeout=10))

    def test_queue_processes_all_videos_in_large_batch(self) -> None:
        for index in range(3, 7):
            create_sample_video(self.source_dir / f"extra_{index}.mp4")
        self.service.scan_source_dir()
        self.service.enqueue_missing_jobs()
        self.assertTrue(self.service.wait_for_idle(timeout=30))
        state = self.service.get_dashboard_state()
        self.assertEqual(state.queue.processed_videos, 7)
        for video in self.service.index.videos:
            entry = self.service.ledger.entry_for(video)
            self.assertTrue(self.service.previews.files_for(video.video_id))
            self.assertIsNone(entry.original_subtitle)

    def test_runtime_log_file_created(self) -> None:
        log_path = self.project_root / ".runtime" / "logs" / "shizhen.log"
        self.assertTrue(log_path.exists())

    def test_empty_subtitle_is_still_exposed_as_existing(self) -> None:
        current = self.service.get_dashboard_state().current_video
        video = self.service.index.find(current.video_id)
        subtitle_path = self.source_dir / ".shizhen" / "subtitles" / current.video_id / "original.srt"
        subtitle_path.parent.mkdir(parents=True, exist_ok=True)
        subtitle_path.write_text("", encoding="utf-8")
        entry = self.service.ledger.entry_for(video)
        entry.original_subtitle = str(subtitle_path)
        self.service.ledger.save()

        updated = self.service.get_dashboard_state().current_video
        self.assertTrue(updated.has_original_subtitle)
        self.assertEqual(updated.subtitle_preview, "")
        self.assertGreater(updated.subtitle_version, 0)

    def test_delete_video_moves_to_trash_parks_cache_and_removes_video(self) -> None:
        current = self.service.get_dashboard_state().current_video
        video = self.service.index.find(current.video_id)
        self.service.generate_previews_for_video(current.video_id)
        preview_dir = self.source_dir / ".shizhen" / "previews" / current.video_id

        self.service.delete_video_entry(video)

        self.assertFalse(video.path.exists())
        trashed = list((self.archive_dir / "_trash").rglob(video.path.name))
        self.assertTrue(trashed, "video should be moved into the trash directory")
        self.assertFalse(preview_dir.exists())
        self.assertTrue((self.archive_dir / "_trash" / "_assets" / current.video_id / "previews").is_dir())
        entry = self.service.index.find(current.video_id)
        self.assertIsNotNone(entry, "条目保留在会话列表中")
        self.assertEqual(entry.status, "deleted")

    def test_bulk_cleanup_requires_at_least_one_enabled_condition(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "at least one cleanup condition must be enabled"):
            self.service.preview_bulk_cleanup(
                BulkCleanupRule(
                    enable_size=False,
                    max_size_bytes=None,
                    enable_duration=False,
                    max_duration_seconds=None,
                    match_mode="any",
                ),
                page=1,
                page_size=20,
            )

    def test_bulk_cleanup_preview_matches_size_only(self) -> None:
        preview = self.service.preview_bulk_cleanup(
            BulkCleanupRule(
                enable_size=True,
                max_size_bytes=10_000_000,
                enable_duration=False,
                max_duration_seconds=None,
                match_mode="any",
            ),
            page=1,
            page_size=20,
        )
        self.assertEqual(preview.total_candidates, 3)
        self.assertTrue(all(item.matched_size for item in preview.items))
        self.assertTrue(all(not item.matched_duration for item in preview.items))

    def test_bulk_cleanup_preview_defaults_all_candidates_to_selected(self) -> None:
        preview = self.service.preview_bulk_cleanup(
            BulkCleanupRule(
                enable_size=True,
                max_size_bytes=10_000_000,
                enable_duration=False,
                max_duration_seconds=None,
                match_mode="any",
            ),
            page=1,
            page_size=1,
        )
        self.assertEqual(preview.total_candidates, 3)
        self.assertEqual(preview.selected_candidates, 3)
        self.assertEqual(preview.total_pages, 3)
        self.assertEqual(len(preview.items), 1)
        self.assertTrue(preview.items[0].selected)

    def test_bulk_cleanup_selection_persists_across_pages(self) -> None:
        rule = BulkCleanupRule(
            enable_size=True,
            max_size_bytes=10_000_000,
            enable_duration=False,
            max_duration_seconds=None,
            match_mode="any",
        )
        preview_page_1 = self.service.preview_bulk_cleanup(rule, page=1, page_size=1)
        first_id = preview_page_1.items[0].video_id

        updated_page_2 = self.service.update_bulk_cleanup_selection(
            rule,
            selected_video_ids=[],
            page=2,
            page_size=1,
        )

        self.assertEqual(updated_page_2.selected_candidates, 2)
        back_to_page_1 = self.service.update_bulk_cleanup_selection(
            rule,
            selected_video_ids=[updated_page_2.items[0].video_id],
            page=1,
            page_size=1,
        )
        self.assertFalse(next(item for item in back_to_page_1.items if item.video_id == first_id).selected)

    def test_bulk_cleanup_can_select_all_and_clear_all_candidates(self) -> None:
        rule = BulkCleanupRule(
            enable_size=True,
            max_size_bytes=10_000_000,
            enable_duration=False,
            max_duration_seconds=None,
            match_mode="any",
        )
        preview = self.service.preview_bulk_cleanup(rule, page=1, page_size=1)
        self.assertEqual(preview.selected_candidates, 3)

        cleared = self.service.clear_all_bulk_cleanup_selection(rule, page=1, page_size=1)
        self.assertEqual(cleared.selected_candidates, 0)
        self.assertFalse(cleared.items[0].selected)

        selected = self.service.select_all_bulk_cleanup_selection(rule, page=2, page_size=1)
        self.assertEqual(selected.selected_candidates, 3)
        self.assertTrue(selected.items[0].selected)

    def test_execute_bulk_cleanup_deletes_selected_videos(self) -> None:
        rule = BulkCleanupRule(
            enable_size=True,
            max_size_bytes=10_000_000,
            enable_duration=False,
            max_duration_seconds=None,
            match_mode="any",
        )
        preview = self.service.preview_bulk_cleanup(rule, page=1, page_size=20)
        selected_ids = [preview.items[0].video_id]

        result = self.service.execute_bulk_cleanup(rule, selected_ids, wait=True)

        self.assertEqual(result.requested_count, 1)
        self.assertEqual(result.deleted_count, 1)
        self.assertEqual(result.failed_count, 0)
        self.assertTrue(list((self.archive_dir / "_trash").rglob("*.mp4")))

    def test_execute_bulk_cleanup_skips_busy_video_and_reports_failure(self) -> None:
        rule = BulkCleanupRule(
            enable_size=True,
            max_size_bytes=10_000_000,
            enable_duration=False,
            max_duration_seconds=None,
            match_mode="any",
        )
        preview = self.service.preview_bulk_cleanup(rule, page=1, page_size=20)
        busy_id = preview.items[0].video_id
        video = self.service.index.find(busy_id)
        video.is_busy = True

        result = self.service.execute_bulk_cleanup(rule, [busy_id], wait=True)

        self.assertEqual(result.deleted_count, 0)
        self.assertEqual(result.failed_count, 1)
        self.assertEqual(result.failed_items, [busy_id])
        self.assertTrue(video.path.exists())

    def test_execute_bulk_cleanup_updates_progress_state(self) -> None:
        rule = BulkCleanupRule(
            enable_size=True,
            max_size_bytes=10_000_000,
            enable_duration=False,
            max_duration_seconds=None,
            match_mode="any",
        )
        preview = self.service.preview_bulk_cleanup(rule, page=1, page_size=20)
        selected_ids = [item.video_id for item in preview.items]
        seen_progress = []

        original_delete = self.service.delete_video_entry

        def tracked_delete(video):
            progress = self.service.get_dashboard_state().bulk_cleanup_progress
            seen_progress.append((progress.processed_count, progress.total_count, progress.current_video_name))
            return original_delete(video)

        with mock.patch.object(self.service, "delete_video_entry", side_effect=tracked_delete):
            result = self.service.execute_bulk_cleanup(rule, selected_ids, wait=True)

        self.assertEqual(result.deleted_count, 3)
        self.assertGreaterEqual(len(seen_progress), 3)
        self.assertEqual(seen_progress[0][0], 0)
        self.assertEqual(seen_progress[0][1], 3)
        self.assertTrue(seen_progress[0][2])
        final_progress = self.service.get_dashboard_state().bulk_cleanup_progress
        self.assertFalse(final_progress.active)
        self.assertEqual(final_progress.processed_count, 3)
        self.assertEqual(final_progress.total_count, 3)
        self.assertEqual(len(list((self.archive_dir / "_trash").rglob("*.mp4"))), 3)

    # ---------------- 回收站 ----------------

    def _trash_two_videos(self) -> None:
        """删除两个视频，便于回收站测试。"""
        state = self.service.get_dashboard_state()
        first = self.service.index.find(state.current_video.video_id)
        self.service.delete_video_entry(first)
        state = self.service.get_dashboard_state()
        second = self.service.index.find(state.current_video.video_id)
        self.service.delete_video_entry(second)

    def test_trash_summary_reports_totals_and_dates(self) -> None:
        self._trash_two_videos()
        summary = self.service.get_trash_summary()
        self.assertEqual(summary["total_files"], 2)
        self.assertGreater(summary["total_bytes"], 0)
        self.assertEqual(len(summary["dates"]), 1)
        self.assertEqual(summary["dates"][0]["file_count"], 2)

    def test_trash_date_detail_lists_entries_with_original_paths(self) -> None:
        self._trash_two_videos()
        date = self.service.get_trash_summary()["dates"][0]["date"]
        detail = self.service.get_trash_date(date)
        self.assertEqual(detail["total_files"], 2)
        self.assertTrue(all(entry["original_path"] for entry in detail["entries"]))
        self.assertTrue(all(entry["restorable"] for entry in detail["entries"]))

    def test_restore_trash_moves_file_back_to_original_location(self) -> None:
        self._trash_two_videos()
        date = self.service.get_trash_summary()["dates"][0]["date"]
        detail = self.service.get_trash_date(date)
        name = detail["entries"][0]["name"]
        original = detail["entries"][0]["original_path"]

        result = self.service.restore_trash(date, [name])

        self.assertEqual(result["restored_files"], 1)
        self.assertEqual(result["failed_files"], 0)
        self.assertTrue(Path(original).exists())
        self.assertEqual(self.service.get_trash_summary()["total_files"], 1)
        self.assertIn(name, [v.path.name for v in self.service.index.videos])

    def test_purge_trash_specific_date_removes_only_that_date(self) -> None:
        self._trash_two_videos()
        date = self.service.get_trash_summary()["dates"][0]["date"]

        result = self.service.purge_trash(date)

        self.assertEqual(result["removed_files"], 2)
        self.assertEqual(self.service.get_trash_summary()["total_files"], 0)
        self.assertFalse((self.archive_dir / "_trash" / date).exists())

    def test_purge_trash_all_clears_everything_and_rewrites_index(self) -> None:
        self._trash_two_videos()
        result = self.service.purge_trash("all")
        self.assertEqual(result["removed_files"], 2)
        self.assertEqual(self.service.get_trash_summary()["total_files"], 0)
        index_path = self.archive_dir / "_trash" / "restore-index.tsv"
        self.assertFalse(index_path.exists() and index_path.read_text(encoding="utf-8").strip())

    def test_purge_expired_trash_keeps_recent_files(self) -> None:
        self._trash_two_videos()
        removed = self.service.purge_expired_trash()
        self.assertEqual(removed, 0)
        self.assertEqual(self.service.get_trash_summary()["total_files"], 2)

    def test_restore_trash_avoids_overwriting_existing_file(self) -> None:
        self._trash_two_videos()
        date = self.service.get_trash_summary()["dates"][0]["date"]
        detail = self.service.get_trash_date(date)
        name = detail["entries"][0]["name"]
        original = Path(detail["entries"][0]["original_path"])
        original.write_bytes(b"occupied")

        result = self.service.restore_trash(date, [name])

        self.assertEqual(result["restored_files"], 1)
        restored_to = result["items"][0]["restored_to"]
        self.assertNotEqual(restored_to, str(original))
        self.assertEqual(original.read_bytes(), b"occupied")
        self.assertTrue(Path(restored_to).exists())

    def test_undo_last_action_reinserts_deleted_videos(self) -> None:
        first = self.service.index.videos[0]
        self.service.delete_current()
        self.service.delete_current()  # 游标自愈到下一个待审查，删掉第二个
        state = self.service.get_dashboard_state()
        # 会话列表保留已处理条目（状态 deleted），待审查减少
        self.assertEqual(state.total_videos, 3)
        self.assertEqual(state.pending_videos, 1)
        self.assertEqual(
            sum(1 for v in self.service.index.videos if v.status == "deleted"), 2
        )

        result = self.service.undo_last_action()

        # 应恢复「最后删除」的那个，而不是第一个
        self.assertTrue(result["restored"])
        self.assertEqual(result["action"], "delete")
        current = self.service.get_dashboard_state().current_video
        self.assertIsNotNone(current)
        self.assertEqual(current.name, result["name"])
        restored_entry = next(v for v in self.service.index.videos if v.path.name == result["name"])
        self.assertEqual(restored_entry.status, "pending")

        # 连续撤销：下一次应回到更早删除的那个
        result2 = self.service.undo_last_action()
        self.assertTrue(result2["restored"])
        self.assertEqual(result2["name"], first.path.name)
        self.assertEqual(self.service.get_dashboard_state().pending_videos, 3)
        self.assertIn(first.path.name, [v.path.name for v in self.service.index.videos])

    def test_undo_archive_restores_video_and_previews(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        preview_dir = self.source_dir / ".shizhen" / "previews" / video.video_id
        name = video.path.name
        self.service.archive_current()
        self.assertFalse((self.source_dir / name).exists())
        self.assertTrue((self.archive_dir / name).exists())
        self.assertFalse(preview_dir.exists())

        result = self.service.undo_last_action()

        self.assertTrue(result["restored"])
        self.assertEqual(result["action"], "archive")
        self.assertEqual(result["name"], name)
        self.assertTrue((self.source_dir / name).exists())
        self.assertFalse((self.archive_dir / name).exists())
        self.assertTrue(preview_dir.exists())
        view = self.service.get_dashboard_state().current_video
        self.assertIsNotNone(view)
        self.assertEqual(view.name, name)
        self.assertTrue(view.has_previews)

    def test_undo_keeps_previews_available(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        preview_dir = self.source_dir / ".shizhen" / "previews" / video.video_id
        self.assertTrue(preview_dir.exists())
        name = video.path.name
        self.service.delete_current()

        result = self.service.undo_last_action()

        self.assertTrue(result["restored"])
        self.assertEqual(result["name"], name)
        self.assertTrue(preview_dir.exists())
        view = self.service.get_dashboard_state().current_video
        self.assertIsNotNone(view)
        self.assertEqual(view.name, name)
        self.assertTrue(view.has_previews)
        self.assertGreater(len(view.preview_urls), 0)

    def test_purge_all_clears_parked_archive_assets(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        self.service.archive_current()
        assets = self.archive_dir / "_trash" / "_assets" / video.video_id
        self.assertTrue(assets.is_dir())
        self.service.purge_trash("all")
        self.assertFalse(assets.exists())

    def test_playback_file_remuxes_and_caches(self) -> None:
        video = self.service.index.videos[0]
        path = self.service.playback_file(video.video_id)
        self.assertTrue(path.is_file())
        self.assertTrue(path.name.endswith(".mp4"))
        self.assertGreater(path.stat().st_size, 0)
        # 第二次应复用缓存
        path2 = self.service.playback_file(video.video_id)
        self.assertEqual(path, path2)

    def test_ensure_live_preview_generates_and_caches(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        shot = self.service.previews.files_for(video.video_id)[0]
        first = self.service.ensure_live_preview(video.video_id, shot.name)
        self.assertTrue(first.ready, first.error)
        # 返回 live-media（截图名），避免 previews/*.live.v2.mp4 被 preview_file 二次套 stem
        self.assertIn("/live-media/", first.url)
        self.assertTrue(first.url.endswith(f"{shot.name}?seconds=2&width=480&crf=28"))
        live_path = self.service.live_path(video.video_id, shot.name)
        self.assertTrue(live_path.is_file())
        self.assertGreater(live_path.stat().st_size, 0)
        # 第二次直接复用缓存
        second = self.service.ensure_live_preview(video.video_id, shot.name)
        self.assertTrue(second.ready)
        self.assertEqual(first.url, second.url)

    def test_ensure_live_preview_disabled(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        shot = self.service.previews.files_for(video.video_id)[0]
        self.service.update_settings(SettingsUpdate(live_preview=False))
        result = self.service.ensure_live_preview(video.video_id, shot.name)
        self.assertFalse(result.ready)
        self.assertFalse(self.service.live_path(video.video_id, shot.name).exists())

    def test_live_preview_not_listed_in_preview_urls(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        shot = self.service.previews.files_for(video.video_id)[0]
        live = self.service.ensure_live_preview(video.video_id, shot.name)
        self.assertTrue(live.ready)
        view = self.service.views.build(video, 0, 1)
        self.assertEqual(len(view.preview_urls), 4)
        self.assertTrue(all(url.endswith((".jpg", ".jpeg", ".png", ".webp")) for url in view.preview_urls))

    def test_archive_deletes_live_preview_not_trashed(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        shot = self.service.previews.files_for(video.video_id)[0]
        live = self.service.ensure_live_preview(video.video_id, shot.name)
        self.assertTrue(live.ready)
        live_path = self.service.live_path(video.video_id, shot.name)
        self.assertTrue(live_path.exists())
        self.service.archive_current()
        assets = self.archive_dir / "_trash" / "_assets" / video.video_id / "previews"
        if assets.is_dir():
            self.assertEqual(list(assets.glob("*.live*.mp4")), [])
        self.assertFalse(live_path.exists())

    def test_delete_parks_previews_without_live_files(self) -> None:
        video = self.service.index.videos[0]
        self.service.generate_previews_for_video(video.video_id)
        shot = self.service.previews.files_for(video.video_id)[0]
        self.assertTrue(self.service.ensure_live_preview(video.video_id, shot.name).ready)
        self.service.delete_current()
        assets = self.archive_dir / "_trash" / "_assets" / video.video_id / "previews"
        self.assertTrue(assets.is_dir())
        self.assertEqual(list(assets.glob("*.live*.mp4")), [])
