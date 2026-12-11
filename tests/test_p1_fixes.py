from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.config import SettingsStore, atomic_write_text
from shizhen.manifest import ManifestStore
from shizhen.models import AppSettings, ManifestEntry, SettingsUpdate
from shizhen.service import ShizhenService


class AtomicWriteAndSettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_atomic_write_leaves_no_tmp(self) -> None:
        path = self.root / "a.json"
        atomic_write_text(path, '{"x":1}')
        self.assertEqual(path.read_text(encoding="utf-8"), '{"x":1}')
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_corrupt_settings_falls_back_and_backs_up(self) -> None:
        path = self.root / "settings.json"
        path.write_text("{not json", encoding="utf-8")
        store = SettingsStore(path)
        settings = store.load()
        self.assertIsInstance(settings, AppSettings)
        self.assertTrue((self.root / "settings.json.bak").exists())
        # 重新写回了合法默认值
        json.loads(path.read_text(encoding="utf-8"))

    def test_manifest_save_atomic_and_tolerant_load(self) -> None:
        path = self.root / "manifest.json"
        store = ManifestStore(path)
        store.save({"abc": ManifestEntry(video_path="/x/y.mp4", cached_duration_seconds=1.5)})
        loaded = store.load()
        self.assertIn("abc", loaded)
        self.assertEqual(loaded["abc"].cached_duration_seconds, 1.5)
        path.write_text('{"entries":{"bad":{"nope":1},"ok":{"video_path":"/z.mp4"}}}', encoding="utf-8")
        loaded2 = store.load()
        self.assertIn("ok", loaded2)
        self.assertNotIn("bad", loaded2)


class ReinsertNestedVideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.nested = self.source / "nested"
        self.nested.mkdir(parents=True)
        # 用最小假文件，不依赖 ffmpeg
        self.root_file = self.source / "a.mp4"
        self.nested_file = self.nested / "b.mp4"
        self.root_file.write_bytes(b"root-video")
        self.nested_file.write_bytes(b"nested-video-xxxx")
        self.service = ShizhenService(self.root)
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.source),
                archive_dir=str(self.root / "archive"),
                include_subdirs=True,
                auto_generate_previews=False,
            )
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_scan_finds_nested(self) -> None:
        names = {v.path.name for v in self.service.index.videos}
        self.assertEqual(names, {"a.mp4", "b.mp4"})

    def test_reinsert_nested_after_list_cleared(self) -> None:
        # 空列表（如设置变更清空后）恢复一条嵌套视频：应插回并被选中
        nested_path = self.nested_file
        before_ids = {v.video_id for v in self.service.index.videos}
        self.service.index.clear()
        self.assertEqual(len(self.service.index.videos), 0)

        self.service._reinsert_video(nested_path)
        names = [v.path.name for v in self.service.index.videos]
        self.assertEqual(names, ["b.mp4"])
        self.assertEqual(self.service.get_dashboard_state().current_video.name, "b.mp4")
        self.assertTrue(before_ids.intersection({v.video_id for v in self.service.index.videos}))

    def test_reinsert_order_matches_os_walk(self) -> None:
        # 根目录 z.mp4 应排在 nested/b.mp4 之前（os.walk 先根文件再子目录）
        z = self.source / "z.mp4"
        z.write_bytes(b"z-video")
        self.service.scan_source_dir()
        order = [v.path.name for v in self.service.index.videos]
        self.assertEqual(order, ["a.mp4", "z.mp4", "b.mp4"])

        self.service.index.clear()
        self.service._reinsert_video(self.nested_file)
        self.service._reinsert_video(z)
        order2 = [v.path.name for v in self.service.index.videos]
        self.assertEqual(order2, ["z.mp4", "b.mp4"])


class CancellableTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    @unittest.skipIf(sys.platform == "win32", "uses sleep binary")
    def test_cancellable_command_timeout(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            self.service.runner.run(["sleep", "10"], timeout=0.3)


if __name__ == "__main__":
    unittest.main()
