"""扫描遍历必须跳过「应用自有」目录：回收站与嵌在源目录里的归档目录。

回归 F1（2026-09-18 走查发现）：原地归档（archive_dir == source_dir）时回收站是
`<源目录>/_trash`，而 SKIP_DIR_NAMES 只有 `.trash`（点号）——扫描于是走进回收站，
把已删除的视频当新视频扫回待审查队列。修法是按**解析后的路径**跳过，不靠目录名，
这样用户自己叫 `_trash` 的素材目录仍然照常扫描。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.internals.scanner import dir_video_stats, iter_video_candidates, skipped_walk_roots
from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class ScanSkipRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        for name in ("a.mp4", "b.mp4"):
            (self.source / name).write_bytes(b"video-" + name.encode())
        self.service = ShizhenService(self.root)
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.source),
                archive_dir=str(self.archive),
                include_subdirs=True,
                auto_generate_previews=False,
            )
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def _names(self) -> list[str]:
        return sorted(v.path.name for v in self.service.index.videos)

    def _go_in_place(self) -> Path:
        """切到原地归档模式，返回回收站根目录（此时它落在源目录里）。"""
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.service.scan_source_dir()
        return self.service.trash.root()

    def test_in_place_rescan_does_not_revive_deleted_video(self) -> None:
        """原地归档模式：删除后重扫，回收站里的文件不得被当成新视频收进列表。"""
        trash_root = self._go_in_place()
        self.assertTrue(
            trash_root.resolve().is_relative_to(self.source.resolve()),
            "前提：原地归档模式下回收站确实落在源目录内",
        )

        name = self.service.get_dashboard_state().current_video.name
        self.service.delete_current()
        self.assertTrue(list(trash_root.rglob(name)), "前提：文件确实进了回收站")

        self.service.scan_source_dir()

        inside_trash = [v for v in self.service.index.videos if v.path.resolve().is_relative_to(trash_root.resolve())]
        self.assertEqual(inside_trash, [], "回收站里的文件不该出现在视频列表里")
        revived = [v for v in self.service.index.videos if v.status == "pending" and v.path.name == name]
        self.assertEqual(revived, [], "已删除的条目不该复活成待审查")
        self.assertTrue(list(trash_root.rglob(name)), "重扫不该动回收站里的文件")

    def test_nested_archive_dir_is_not_scanned_as_source(self) -> None:
        """归档目录嵌在源目录里（如 <源目录>/已完成）时，归档过的文件不该再进列表。"""
        nested_archive = self.source / "已完成"
        nested_archive.mkdir()
        self.service.update_settings(SettingsUpdate(archive_dir=str(nested_archive)))
        self.service.scan_source_dir()

        name = self.service.get_dashboard_state().current_video.name
        self.service.archive_current()
        self.assertTrue((nested_archive / name).exists(), "前提：文件确实归档进了嵌套目录")

        self.service.scan_source_dir()

        under_archive = [
            v for v in self.service.index.videos if v.path.resolve().is_relative_to(nested_archive.resolve())
        ]
        self.assertEqual(under_archive, [], "归档目录里的文件不该被当成源目录的视频")
        self.assertIn("b.mp4", self._names())

    def test_user_owned_trash_named_dir_is_still_scanned(self) -> None:
        """用户自己的 `_trash` 目录不是应用的回收站，必须照常扫描。

        这条钉住「按路径而不是按目录名跳过」的选择：把 `_trash` 塞进
        SKIP_DIR_NAMES 也能修好 F1，但会顺手吞掉用户的素材目录。
        """
        user_dir = self.source / "_trash"
        user_dir.mkdir()
        (user_dir / "keep.mp4").write_bytes(b"video-keep")

        self.service.scan_source_dir()

        self.assertIn("keep.mp4", self._names())

    def test_iter_video_candidates_skips_trash_root(self) -> None:
        """遍历层：给了回收站根就跳过它，其他子目录照走。"""
        trash_day = self.source / "_trash" / "2026-09-18"
        trash_day.mkdir(parents=True)
        (trash_day / "gone.mp4").write_bytes(b"video-gone")
        sub = self.source / "sub"
        sub.mkdir()
        (sub / "nested.mp4").write_bytes(b"video-nested")

        roots = skipped_walk_roots(self.source, trash_root=self.source / "_trash")
        paths = [
            p.name
            for p in iter_video_candidates(self.source, include_subdirs=True, skip_roots=roots)
        ]

        self.assertEqual(paths, ["a.mp4", "b.mp4", "nested.mp4"])

    def test_skipped_walk_roots_never_skips_the_walk_root_itself(self) -> None:
        """原地归档下归档目录 == 遍历根：跳过它等于跳过一切，必须排除。"""
        roots = skipped_walk_roots(
            self.source,
            archive_dir=self.source,
            trash_root=self.source / "_trash",
        )

        self.assertEqual(roots, ((self.source / "_trash").resolve(),))

    def test_folder_stats_ignore_trash_root(self) -> None:
        """目录选择器统计不该把回收站里的文件算成视频，也不该把它算作子目录。"""
        trash_root = self._go_in_place()
        name = self.service.get_dashboard_state().current_video.name
        self.service.delete_current()

        stats = dir_video_stats(
            self.source,
            skip_roots=skipped_walk_roots(self.source, archive_dir=self.source, trash_root=trash_root),
        )

        self.assertEqual(stats["video_count"], 1, "只剩 b.mp4，回收站里的不算")
        self.assertNotIn(name, stats["sample_video_names"])
        self.assertEqual(stats["subdir_count"], 0, "回收站与 .shizhen 一样不算用户子目录")


if __name__ == "__main__":
    unittest.main()
