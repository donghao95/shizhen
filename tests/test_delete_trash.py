"""Delete/trash paths without ffmpeg (regression for mixin-split missing-self bugs)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import SettingsUpdate
from shizhen.service import VIDEO_EXTENSIONS, QueueStopRequested, ShizhenService


class DeleteTrashPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        (self.source / "a.mp4").write_bytes(b"video-a")
        (self.source / "b.mp4").write_bytes(b"video-b")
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

    def _seed_video_cache(self, video_id: str) -> tuple[Path, Path]:
        """给视频造缓存：字幕 + 一张截图，并写进 manifest。返回 (srt, preview_dir)。"""
        cache = self.source / ".shizhen"
        sub_dir = cache / "subtitles" / video_id
        sub_dir.mkdir(parents=True, exist_ok=True)
        srt = sub_dir / "original.srt"
        srt.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n", encoding="utf-8")
        preview_dir = cache / "previews" / video_id
        preview_dir.mkdir(parents=True, exist_ok=True)
        (preview_dir / "shot_01.jpg").write_bytes(b"img")
        entry = self.service.ledger.entries[video_id]
        entry.original_subtitle = str(srt)
        self.service.ledger.save()
        return srt, preview_dir

    def test_in_place_archive_promotes_subtitle_and_parks_assets(self) -> None:
        """原地归档的缓存处理与普通归档一致：字幕挪到视频旁、截图 park 进回收站。"""
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.service.scan_source_dir()
        current = self.service.get_dashboard_state().current_video
        srt, preview_dir = self._seed_video_cache(current.video_id)

        self.service.archive_current()

        promoted = self.source / f"{Path(current.name).stem}.srt"
        self.assertTrue(promoted.is_file(), "字幕应挪到视频旁边（原地归档时即源目录内）")
        self.assertFalse(srt.exists())
        parked = self.service.trash.assets_dir(current.video_id)
        self.assertTrue((parked / "previews").is_dir(), "截图缓存应 park 进回收站 _assets")

        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"), result)
        self.assertFalse(promoted.exists())
        self.assertTrue(srt.is_file(), "撤销后字幕回到缓存")
        self.assertTrue((preview_dir / "shot_01.jpg").is_file(), "撤销后截图回到缓存")
        entry = self.service.ledger.entries.get(current.video_id)
        self.assertIsNotNone(entry)
        self.assertFalse(entry.archived)

    def test_archive_undo_restores_subtitle_and_previews(self) -> None:
        """撤销顺序回归：先 unpark 再放回字幕——反序会让 rmtree 删掉刚恢复的 .srt。"""
        current = self.service.get_dashboard_state().current_video
        srt, preview_dir = self._seed_video_cache(current.video_id)

        self.service.archive_current()
        archived_srt = self.archive / f"{Path(current.name).stem}.srt"
        self.assertTrue(archived_srt.is_file())

        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"), result)
        self.assertFalse(archived_srt.exists())
        self.assertTrue(srt.is_file(), "撤销后字幕必须回到缓存（不得被 unpark 的 rmtree 删掉）")
        self.assertTrue((preview_dir / "shot_01.jpg").is_file())

    def test_leaving_in_place_mode_requires_rescan_and_reveals_marked(self) -> None:
        """离开原地模式（归档目录改回不同目录）：列表清空等重扫，重扫找回被标记视频。"""
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.service.scan_source_dir()
        current = self.service.get_dashboard_state().current_video
        name = current.name
        self.service.archive_current()
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.pending_videos, 1, "已整理条目不在审查流")
        done = [v for v in self.service.index.videos if v.path.name == name]
        self.assertEqual([v.status for v in done], ["done"])

        self.service.update_settings(SettingsUpdate(archive_dir=str(self.archive)))
        self.assertEqual(self.service.get_dashboard_state().total_videos, 0, "离开原地模式应清列表")
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 2, "重扫找回被标记视频（状态回到待审查）")
        self.assertEqual(state.pending_videos, 2)
        entry = self.service.ledger.entries.get(current.video_id)
        self.assertIsNotNone(entry)
        self.assertFalse(entry.archived, "离开原地模式后标记应被清除")

    def test_delete_current_moves_to_trash_and_updates_list(self) -> None:
        before = self.service.get_dashboard_state()
        name = before.current_video.name
        self.service.delete_current()
        after = self.service.get_dashboard_state()
        # 会话列表保留条目（状态 deleted），待审查减一，当前条前进到下一个
        self.assertEqual(after.total_videos, before.total_videos)
        self.assertEqual(after.pending_videos, before.pending_videos - 1)
        self.assertNotEqual(after.current_video.name, name)
        deleted = [v for v in self.service.index.videos if v.path.name == name]
        self.assertEqual(len(deleted), 1)
        self.assertEqual(deleted[0].status, "deleted")
        self.assertFalse((self.source / name).exists())
        trash = self.archive / "_trash"
        self.assertTrue(trash.is_dir())
        self.assertTrue(list(trash.rglob(name)))

    def test_restore_with_empty_names_restores_nothing(self) -> None:
        """P2 复审回归：names=[] 是显式空选择（什么都不恢复），None 才是全部。"""
        name = self.service.get_dashboard_state().current_video.name
        self.service.delete_current()
        summary = self.service.get_trash_summary()
        date = summary["dates"][0]["date"]
        trash_root = self.archive / "_trash"

        result = self.service.restore_trash(date, [])
        self.assertEqual(result["restored_files"], 0)
        self.assertTrue(list(trash_root.rglob(name)), "空选择不应搬走任何文件")

        result = self.service.restore_trash(date, None)
        self.assertEqual(result["restored_files"], 1)
        self.assertTrue((self.source / name).exists())

    def test_trash_summary_and_purge(self) -> None:
        self.service.delete_current()
        summary = self.service.get_trash_summary()
        self.assertGreaterEqual(summary["total_files"], 1)
        self.assertGreater(summary["total_bytes"], 0)
        result = self.service.purge_trash("all")
        self.assertGreaterEqual(result["removed_files"], 1)
        summary2 = self.service.get_trash_summary()
        self.assertEqual(summary2["total_files"], 0)

    def test_delete_then_undo_restores_file(self) -> None:
        name = self.service.get_dashboard_state().current_video.name
        path = self.source / name
        self.service.delete_current()
        self.assertFalse(path.exists())
        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"), result)
        self.assertTrue(path.exists())
        names = {v.path.name for v in self.service.index.videos}
        self.assertIn(name, names)

    def test_archive_moves_to_archive_dir(self) -> None:
        name = self.service.get_dashboard_state().current_video.name
        self.service.archive_current()
        self.assertFalse((self.source / name).exists())
        self.assertTrue((self.archive / name).exists())

    def test_archive_dir_equal_to_source_is_accepted_as_in_place(self) -> None:
        """归档目录 == 源目录 现在是合法配置：语义即原地归档（只标记不移动）。"""
        self.service.update_settings(SettingsUpdate(archive_dir=str(self.source)))
        self.assertEqual(self.service.settings.archive_dir, str(self.source))
        # 目录变更触发重扫等待，重扫后原地归档模式生效
        self.service.scan_source_dir()
        current = self.service.get_dashboard_state().current_video
        name = current.name
        path = Path(current.source_path)
        self.service.archive_current()
        self.assertTrue(path.exists(), "原地归档不得移动/删除文件")
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 2, "会话列表总数不变")
        self.assertEqual(state.pending_videos, 1)
        entry = self.service.ledger.entries.get(current.video_id)
        self.assertIsNotNone(entry)
        self.assertTrue(entry.archived, "标记必须落在 manifest")
        # 重扫：条目仍在列表（状态 done），但审查流看不到
        self.service.scan_source_dir()
        state = self.service.get_dashboard_state()
        self.assertEqual(state.pending_videos, 1)
        done = [v for v in self.service.index.videos if v.path.name == name]
        self.assertEqual([v.status for v in done], ["done"])
        self.assertNotEqual(state.current_video.name, name)

    def test_trash_dir_conflicts_still_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            self.service.update_settings(SettingsUpdate(trash_dir=str(self.source)))
        with self.assertRaises(RuntimeError):
            self.service.update_settings(SettingsUpdate(trash_dir=str(self.archive)))
        self.assertEqual(self.service.settings.trash_dir, "")

    def test_archive_with_same_dir_marks_instead_of_deleting(self) -> None:
        """P0 回归（新语义）：归档目录与源目录重合时走标记分支，绝不执行先删后搬。

        这里绕过写盘校验，模拟手工编辑 settings.json 造成的重合配置。
        """
        self.service.settings.archive_dir = str(self.source)
        name = self.service.get_dashboard_state().current_video.name
        self.service.archive_current()
        # 文件必须还在；条目保留在列表中、状态 done（审查流不显示）
        self.assertTrue((self.source / "a.mp4").exists())
        self.assertTrue((self.source / "b.mp4").exists())
        state = self.service.get_dashboard_state()
        self.assertEqual(state.total_videos, 2)
        self.assertEqual(state.pending_videos, 1)
        done = [v for v in self.service.index.videos if v.path.name == name]
        self.assertEqual([v.status for v in done], ["done"])
        # 撤销：标记清除、状态回待审查并选中
        result = self.service.undo_last_action()
        self.assertTrue(result.get("restored"), result)
        state = self.service.get_dashboard_state()
        self.assertEqual(state.pending_videos, 2)
        self.assertEqual(state.current_video.name, name)

    def test_archive_overwrite_true_replaces_existing_file(self) -> None:
        """覆盖开关打开时，归档会替换归档目录里的同名文件（这是设置里明示的行为）。

        这条路径是唯一「可能删掉一个已存在视频文件」的归档行为，必须有测试钉住：
        替换的是归档目录里的旧同名文件，源目录里的视频是搬走不是删除。
        """
        existing = self.archive / "a.mp4"
        existing.write_bytes(b"old-archived-copy")
        self.assertEqual(self.service.settings.overwrite_archive, True, "默认覆盖")

        self.service.index.select_by_id(next(v.video_id for v in self.service.index.videos if v.path.name == "a.mp4"))
        self.service.archive_current()

        self.assertFalse((self.source / "a.mp4").exists(), "源文件被搬走")
        self.assertEqual(existing.read_bytes(), b"video-a", "归档目录里的同名文件被替换为本次归档的视频")
        self.assertEqual(
            {v.path.name: v.status for v in self.service.index.videos}["a.mp4"], "archived"
        )

    def test_archive_overwrite_false_refuses_and_keeps_existing(self) -> None:
        """关掉覆盖开关：拒绝归档、两边文件都原样保留、条目留在待审查。"""
        self.service.update_settings(SettingsUpdate(overwrite_archive=False))
        existing = self.archive / "a.mp4"
        existing.write_bytes(b"old-archived-copy")
        video = next(v for v in self.service.index.videos if v.path.name == "a.mp4")
        self.service.index.select_by_id(video.video_id)

        with self.assertRaises(RuntimeError) as ctx:
            self.service.archive_current()
        self.assertIn("already exists", str(ctx.exception))
        self.assertEqual(existing.read_bytes(), b"old-archived-copy", "已有归档文件不被碰")
        self.assertEqual((self.source / "a.mp4").read_bytes(), b"video-a", "源文件留在原地")
        state = self.service.get_dashboard_state()
        self.assertEqual(state.current_video.name, "a.mp4", "游标回到该条，可换个名字或改设置再试")
        self.assertEqual(
            {v.path.name: v.status for v in self.service.index.videos}["a.mp4"], "pending"
        )

    def test_unique_target_collision(self) -> None:
        name = self.service.get_dashboard_state().current_video.name
        self.service.delete_current()
        # 放回源目录再删一次，回收站应避让重名
        (self.source / name).write_bytes(b"video-a-again")
        self.service.scan_source_dir()
        # 指到同名文件
        for i, v in enumerate(self.service.index.videos):
            if v.path.name == name:
                self.service.index.cursor = i
                break
        self.service.delete_current()
        trash_day = next(p for p in (self.archive / "_trash").iterdir() if p.is_dir() and p.name[0].isdigit())
        matches = list(trash_day.glob(f"{Path(name).stem}*"))
        self.assertGreaterEqual(len(matches), 2)

    def test_constants_shared_identity(self) -> None:
        # 常量唯一来源：internals.constants（领域模块与门面均从这里导入）
        from shizhen.internals import constants as c
        from shizhen.internals import media_pipeline as mp
        from shizhen.internals import queue_engine as qe
        from shizhen.internals import scanner as sc

        self.assertIs(c.QueueStopRequested, qe.QueueStopRequested)
        self.assertIs(c.QueueStopRequested, mp.QueueStopRequested)
        self.assertIs(QueueStopRequested, c.QueueStopRequested)
        self.assertIs(c.VIDEO_EXTENSIONS, sc.VIDEO_EXTENSIONS)
        self.assertIs(VIDEO_EXTENSIONS, c.VIDEO_EXTENSIONS)
        self.assertEqual(len(VIDEO_EXTENSIONS), 8)


if __name__ == "__main__":
    unittest.main()
