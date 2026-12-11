from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class VideoIndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "a.mp4").write_bytes(b"aaaa")
        (self.source / "b.mp4").write_bytes(b"bbbb")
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

    def test_find_video_uses_index(self) -> None:
        vid = self.service.index.videos[0].video_id
        found = self.service.index.find(vid)
        self.assertIsNotNone(found)
        self.assertEqual(found.video_id, vid)
        self.assertIsNone(self.service.index.find("missing"))

    def test_window_snapshot_safe(self) -> None:
        window = self.service.get_video_window(0, 10)
        self.assertEqual(window.total, 2)
        self.assertEqual(len(window.items), 2)

    def test_clear_resets_index(self) -> None:
        vid = self.service.index.videos[0].video_id
        self.service.index.clear()
        self.assertIsNone(self.service.index.find(vid))
        self.assertEqual(len(self.service.index.videos), 0)


if __name__ == "__main__":
    unittest.main()
