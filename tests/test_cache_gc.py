"""扫描后的缓存 GC：保留集合、命名校验、字幕隔离、part 残片与场景穷举。"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.internals.cache_gc import CacheGarbageCollector, GcResult, is_video_id
from shizhen.internals.cache_paths import CachePaths
from shizhen.internals.videos import stable_id
from shizhen.models import AppSettings, ManifestEntry, SettingsUpdate, VideoEntry
from shizhen.service import ShizhenService

ORPHAN_ID = "0f1e2d3c4b5a6978"
OTHER_ORPHAN_ID = "8877665544332211"

_LOGGER = logging.getLogger("shizhen.cache_gc.test")


class CacheGcUnitTests(unittest.TestCase):
    """直接测收集器：只认 id 命名的缓存，其余一律不碰。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.cache_root = self.source / ".shizhen"
        self.source.mkdir()
        for sub in ("previews", "subtitles", "playback"):
            (self.cache_root / sub).mkdir(parents=True)
        self.settings = AppSettings(source_dir=str(self.source))
        self.gc = CacheGarbageCollector(
            cache_paths=CachePaths(lambda: self.settings),
            log=lambda *args, **kwargs: None,
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _make_preview(self, video_id: str, name: str = "001.jpg") -> Path:
        directory = self.cache_root / "previews" / video_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / name
        target.write_bytes(b"jpeg-bytes")
        return target

    def _make_subtitle(self, video_id: str) -> Path:
        directory = self.cache_root / "subtitles" / video_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / "original.srt"
        target.write_text("1\n", encoding="utf-8")
        return target

    def _make_playback(self, video_id: str) -> Path:
        target = self.cache_root / "playback" / f"{video_id}.mp4"
        target.write_bytes(b"playback")
        return target

    def test_orphan_preview_playback_removed(self) -> None:
        preview = self._make_preview(ORPHAN_ID)
        playback = self._make_playback(ORPHAN_ID)
        result = self.gc.collect(set())
        self.assertEqual((result.removed_previews, result.removed_playback), (1, 1))
        self.assertFalse(preview.exists())
        self.assertFalse(playback.exists())
        self.assertGreater(result.freed_bytes, 0)

    def test_kept_ids_survive(self) -> None:
        preview = self._make_preview(ORPHAN_ID)
        playback = self._make_playback(ORPHAN_ID)
        subtitle = self._make_subtitle(ORPHAN_ID)
        result = self.gc.collect({ORPHAN_ID})
        self.assertEqual(result.removed_total, 0)
        self.assertTrue(preview.is_file())
        self.assertTrue(playback.is_file())
        self.assertTrue(subtitle.is_file())

    def test_non_id_names_are_never_touched(self) -> None:
        manual_dir = self.cache_root / "previews" / "my_manual_notes"
        manual_dir.mkdir()
        (manual_dir / "readme.txt").write_text("keep me", encoding="utf-8")
        short_hex = self.cache_root / "previews" / "abc123"
        short_hex.mkdir()
        upper = self.cache_root / "previews" / ORPHAN_ID.upper()
        upper.mkdir()
        stray_file = self.cache_root / "playback" / "notes.txt"
        stray_file.write_text("keep", encoding="utf-8")
        live = self.cache_root / "playback" / f"{ORPHAN_ID}.live.mp4"
        live.write_bytes(b"live")

        self.gc.collect(set())
        self.assertTrue(manual_dir.is_dir())
        self.assertTrue(short_hex.is_dir())
        self.assertTrue(upper.is_dir())
        self.assertTrue(stray_file.is_file())
        self.assertTrue(live.is_file(), "非 <id>.mp4 命名的文件不动")

    def test_root_files_and_unknown_dirs_survive(self) -> None:
        for name in ("manifest.json", "session.json", "_trash", "debug-exports", "notes.txt"):
            target = self.cache_root / name
            if name.startswith("_"):
                target.mkdir()
            else:
                target.write_text("x", encoding="utf-8")
        self._make_preview(ORPHAN_ID)
        self.gc.collect(set())
        for name in ("manifest.json", "session.json", "_trash", "debug-exports", "notes.txt"):
            self.assertTrue((self.cache_root / name).exists(), f"{name} 不该被 GC 碰")

    def test_orphan_subtitles_are_quarantined(self) -> None:
        subtitle = self._make_subtitle(ORPHAN_ID)
        result = self.gc.collect(set())
        self.assertEqual(result.quarantined_subtitles, 1)
        self.assertFalse(subtitle.exists())
        stamp = time.strftime("%Y-%m-%d")
        quarantined = self.cache_root / "_gc" / stamp / "subtitles" / ORPHAN_ID / "original.srt"
        self.assertTrue(quarantined.is_file(), "字幕是贵重产物：隔离而不是删除")

    def test_quarantine_same_id_twice_keeps_newest(self) -> None:
        """同一 id 当天被隔离两次（隔离后缓存又被重建）：留新弃旧，且只动隔离区。"""
        stamp = time.strftime("%Y-%m-%d")
        old_copy = self.cache_root / "_gc" / stamp / "subtitles" / ORPHAN_ID
        old_copy.mkdir(parents=True)
        (old_copy / "original.srt").write_text("stale", encoding="utf-8")
        fresh = self._make_subtitle(ORPHAN_ID)
        fresh.write_text("fresh", encoding="utf-8")

        result = self.gc.collect(set())
        self.assertEqual(result.quarantined_subtitles, 1)
        self.assertFalse(fresh.exists())
        kept = old_copy / "original.srt"
        self.assertEqual(kept.read_text(encoding="utf-8"), "fresh", "隔离区留最新一份")

    def test_quarantine_purged_after_seven_days_only(self) -> None:
        old = self.cache_root / "_gc" / "2020-01-01" / "subtitles" / ORPHAN_ID
        old.mkdir(parents=True)
        (old / "original.srt").write_text("old", encoding="utf-8")
        stamp = time.strftime("%Y-%m-%d")
        fresh = self.cache_root / "_gc" / stamp / "subtitles" / OTHER_ORPHAN_ID
        fresh.mkdir(parents=True)
        (fresh / "original.srt").write_text("fresh", encoding="utf-8")
        not_a_date = self.cache_root / "_gc" / "manual"
        not_a_date.mkdir(parents=True)

        result = self.gc.collect(set())
        self.assertEqual(result.purged_quarantine, 1)
        self.assertFalse(old.exists())
        self.assertTrue((fresh / "original.srt").is_file())
        self.assertTrue(not_a_date.is_dir(), "非日期命名的隔离目录不动")

    def test_stale_part_files_removed_fresh_kept(self) -> None:
        stale = self.cache_root / "previews" / f"{ORPHAN_ID}.1234.deadbeef.part"
        stale.write_bytes(b"half")
        old_time = time.time() - 3 * 24 * 3600
        os.utime(stale, (old_time, old_time))
        fresh = self.cache_root / "subtitles" / f"{ORPHAN_ID}.srt.part"
        fresh.write_bytes(b"writing-now")

        result = self.gc.collect({ORPHAN_ID} if False else set())
        self.assertEqual(result.removed_parts, 1)
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.is_file(), "24h 内的 part 可能正在写，不能删")

    def test_trash_parts_are_not_walked(self) -> None:
        trash_part = self.cache_root / "_trash" / "_assets" / ORPHAN_ID / "previews.part"
        trash_part.parent.mkdir(parents=True)
        trash_part.write_bytes(b"parked")
        old_time = time.time() - 10 * 24 * 3600
        os.utime(trash_part, (old_time, old_time))
        self.gc.collect(set())
        self.assertTrue(trash_part.is_file(), "回收站自己的清理归回收站，GC 不越界")

    def test_live_segments_go_with_preview_dir(self) -> None:
        preview_dir = self.cache_root / "previews" / ORPHAN_ID
        preview_dir.mkdir(parents=True)
        live = preview_dir / "001.live.v2.mp4"
        live.write_bytes(b"live-segment")
        self.gc.collect(set())
        self.assertFalse(preview_dir.exists())

    def test_is_video_id_matches_stable_id_output(self) -> None:
        video = self.source / "a.mp4"
        video.write_bytes(b"fake")
        self.assertTrue(is_video_id(stable_id(video, size=4, rel="a.mp4")))
        self.assertFalse(is_video_id("0f1e2d3c4b5a697"))  # 15 位
        self.assertFalse(is_video_id("0F1E2D3C4B5A6978"))  # 大写


class ScanGcIntegrationTests(unittest.TestCase):
    """扫描触发的 GC：保留集合与「不能清」的前提逐个验。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        for name in ("a.mp4", "b.mp4"):
            (self.source / name).write_bytes(b"fake-video")
        self.service = ShizhenService(self.root)
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.source), archive_dir=str(self.archive))
        )
        self.cache_root = self.source / ".shizhen"
        self._services = [self.service]

    def tearDown(self) -> None:
        # 测试里 chmod 000 过的目录要在删临时目录前恢复权限
        for root, dirs, _files in os.walk(self.root):
            for name in dirs:
                try:
                    os.chmod(os.path.join(root, name), 0o755)
                except OSError:
                    continue
        for service in self._services:
            service.close()
        self.tmpdir.cleanup()

    # ---- helpers ----

    def _video_id(self, name: str) -> str:
        path = self.source / name
        return stable_id(path, size=path.stat().st_size, rel=name)

    def _orphan_preview(self, video_id: str) -> Path:
        directory = self.cache_root / "previews" / video_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "001.jpg").write_bytes(b"jpeg")
        return directory

    def _orphan_subtitle(self, video_id: str) -> Path:
        directory = self.cache_root / "subtitles" / video_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "original.srt").write_text("1\n", encoding="utf-8")
        return directory

    # ---- 场景 ----

    def test_scan_keeps_listed_cache_and_cleans_orphans(self) -> None:
        listed = self._video_id("a.mp4")
        listed_preview = self._orphan_preview(listed)
        listed_subtitle = self._orphan_subtitle(listed)
        orphan_preview = self._orphan_preview(ORPHAN_ID)
        orphan_subtitle = self._orphan_subtitle(OTHER_ORPHAN_ID)
        playback = self.cache_root / "playback" / f"{ORPHAN_ID}.mp4"
        playback.parent.mkdir(parents=True, exist_ok=True)
        playback.write_bytes(b"pb")

        self.service.scan_source_dir()

        self.assertTrue(listed_preview.is_dir(), "列表内条目的截图保留")
        self.assertTrue(listed_subtitle.is_dir(), "列表内条目的字幕保留")
        self.assertFalse(orphan_preview.exists())
        self.assertFalse(playback.exists())
        self.assertFalse(orphan_subtitle.exists())
        stamp = time.strftime("%Y-%m-%d")
        self.assertTrue(
            (self.cache_root / "_gc" / stamp / "subtitles" / OTHER_ORPHAN_ID / "original.srt").is_file()
        )
        self.assertTrue(
            any("cache gc:" in event for event in self.service.get_dashboard_state().recent_events),
            "GC 摘要进最近事件",
        )

    def test_scan_cleans_when_source_becomes_empty(self) -> None:
        orphan = self._orphan_preview(ORPHAN_ID)
        (self.source / "a.mp4").unlink()
        (self.source / "b.mp4").unlink()

        self.service.scan_source_dir()

        self.assertEqual(len(self.service.index.videos), 0)
        self.assertFalse(orphan.exists(), "候选为 0 也允许清理（目录存在且可读）")

    def test_scan_skips_gc_when_directory_unreadable(self) -> None:
        orphan = self._orphan_preview(ORPHAN_ID)
        unreadable = self.source / "secret"
        unreadable.mkdir()
        (unreadable / "hidden.mp4").write_bytes(b"fake")
        os.chmod(unreadable, 0o000)

        self.service.scan_source_dir()

        self.assertTrue(orphan.exists(), "遍历有读取错误时不得 GC")
        self.assertTrue(
            any("unreadable" in event for event in self.service.get_dashboard_state().recent_events)
        )

    def test_gc_skipped_when_source_dir_missing(self) -> None:
        orphan = self._orphan_preview(ORPHAN_ID)
        commit = mock.Mock(source_dir=self.source, walk_errors=0)
        self.service.update_settings(SettingsUpdate(source_dir=str(self.source)))
        with mock.patch.object(self.service, "settings", self.service.settings.model_copy(update={"source_dir": str(self.source / "gone")})):
            self.service._run_scan_gc(commit)
        self.assertTrue(orphan.exists())

    def test_inflight_and_archived_ids_are_kept(self) -> None:
        self.service.scan_source_dir()
        inflight_preview = self._orphan_preview(ORPHAN_ID)
        archived_preview = self._orphan_preview(OTHER_ORPHAN_ID)
        # 不在列表里、但 manifest 标了 archived（原地整理过）的 id 也要保留
        with self.service._lock:
            self.service.ledger.entries[OTHER_ORPHAN_ID] = ManifestEntry(
                video_path=str(self.source / "moved.mp4"), archived=True
            )
        commit = mock.Mock(source_dir=self.source, walk_errors=0)
        with mock.patch.object(self.service.queue, "active_ids", return_value={ORPHAN_ID}):
            self.service._run_scan_gc(commit)
        self.assertTrue(inflight_preview.is_dir(), "正在生成截图的 id 保留")
        self.assertTrue(archived_preview.is_dir(), "manifest 已归档标记的 id 保留")

    def test_inflight_operation_ids_are_kept(self) -> None:
        self.service.scan_source_dir()
        preview = self._orphan_preview(ORPHAN_ID)
        # 模拟：文件已搬走（不在新列表里）、缓存还在 park 中，日志里是 running、
        # 撤销栈还没写——这一窗口的 id 只能靠操作日志保住
        moving = VideoEntry(video_id=ORPHAN_ID, path=self.source / "moved.mp4", size_bytes=1, duration_seconds=0.0)
        self.service.journal.start("inflight-op", "archive", moving, self.service.settings.archive_dir)
        commit = mock.Mock(source_dir=self.source, walk_errors=0)
        self.service._run_scan_gc(commit)
        self.assertTrue(preview.is_dir(), "在途操作的缓存不能当垃圾清掉")

    def test_trash_index_ids_are_kept(self) -> None:
        self.service.scan_source_dir()
        video_id = self.service.index.current().video_id
        self.service.delete_current()
        # 删除后缓存被 park 走；人为放回一个缓存目录模拟「park 还没完成」
        recreated = self._orphan_preview(video_id)
        commit = mock.Mock(source_dir=self.source, walk_errors=0)
        self.service._run_scan_gc(commit)
        self.assertTrue(recreated.is_dir(), "回收站索引里的 id 保留（撤销还要用）")
        self.assertTrue((self.service.trash.assets_dir(video_id)).is_dir(), "已 park 的资产不当作孤儿")

    def test_gc_failure_does_not_break_scan(self) -> None:
        with mock.patch.object(self.service.gc, "collect", side_effect=RuntimeError("boom")):
            self.service.scan_source_dir()
        self.assertEqual(len(self.service.index.videos), 2)
        self.assertTrue(
            any("cache gc failed" in event for event in self.service.get_dashboard_state().recent_events)
        )

    def test_orphan_assets_pruned_non_id_dirs_kept(self) -> None:
        self.service.scan_source_dir()
        assets_root = self.service.trash.assets_root()
        orphan = assets_root / ORPHAN_ID
        orphan.mkdir(parents=True)
        manual = assets_root / "manual_notes"
        manual.mkdir(parents=True)
        self.service.scan_source_dir()
        self.assertFalse(orphan.exists())
        self.assertTrue(manual.is_dir(), "非 id 命名的目录不碰")

    # ---- 对抗性用例：证明 GC 动不到视频文件 ----

    def test_gc_never_touches_videos_in_source_dir(self) -> None:
        """源目录里的视频（哪怕名字长得像缓存 id）一律不动。"""
        tricky = self.source / "0f1e2d3c4b5a6978.mp4"
        tricky.write_bytes(b"real-video")
        nested = self.source / "sub"
        nested.mkdir()
        (nested / "8877665544332211.ts").write_bytes(b"real-video")
        self.service.scan_source_dir()
        self.assertTrue(tricky.is_file())
        self.assertTrue((nested / "8877665544332211.ts").is_file())
        self.assertEqual(len(self.service.index.videos), 4, "这两个也算进列表")

    def test_gc_keeps_videos_in_shizhen_trash_even_without_index(self) -> None:
        """回收站落在 源/.shizhen/_trash 时（未配归档目录的默认布局），
        即使索引记录丢了，GC 也不得碰到里面的视频文件。"""
        service = ShizhenService(self.root)
        self._services.append(service)
        service.update_settings(SettingsUpdate(source_dir=str(self.source), archive_dir=""))
        service.scan_source_dir()
        service.delete_current()
        trashed = list((self.cache_root / "_trash").rglob("*.mp4"))
        self.assertTrue(trashed, "删除应把视频放进 .shizhen/_trash")
        # 人为抹掉索引与撤销栈：最坏情况下 GC 仍然不能删视频
        (self.cache_root / "_trash" / "restore-index.tsv").write_text("", encoding="utf-8")
        (self.cache_root / "_trash" / "actions.json").write_text("[]", encoding="utf-8")
        service.scan_source_dir()
        for path in trashed:
            self.assertTrue(path.is_file(), f"回收站里的视频不能被 GC 删掉: {path}")

    def test_gc_remove_refuses_paths_outside_cache_root(self) -> None:
        outside = self.root / "important.mp4"
        outside.write_bytes(b"keep me")
        result = GcResult()
        self.assertFalse(self.service.gc._remove(outside, self.cache_root, result), "缓存根之外一律拒绝")
        self.assertTrue(outside.is_file())
        # 前缀相似的邻居目录也不能被当成缓存根（/x/cache 与 /x/cache-evil）
        evil = self.root / "cache-evil"
        evil.mkdir()
        (evil / "0f1e2d3c4b5a6978").mkdir()
        self.assertFalse(self.service.gc._remove(evil / "0f1e2d3c4b5a6978", self.cache_root, result))
        self.assertTrue((evil / "0f1e2d3c4b5a6978").is_dir())

    def test_gc_result_summary_shapes(self) -> None:
        result = GcResult(skipped_reason="x")
        self.assertIn("skipped", result.summary())
        self.assertEqual(result.removed_total, 0)


if __name__ == "__main__":
    unittest.main()
