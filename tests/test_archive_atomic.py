"""覆盖归档的失败路径必须保留新源与旧目标。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService


class ArchiveAtomicTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.archive = self.root / "archive"
        self.source.mkdir()
        self.archive.mkdir()
        self.src = self.source / "a.mp4"
        self.dst = self.archive / "a.mp4"
        self.src.write_bytes(b"new source")
        self.service = ShizhenService(self.root)
        self.addCleanup(self.service.close)
        self.service._schedule_media_probe_if_needed = lambda video: None
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.archive), auto_generate_previews=False,
        ))
        self.service.scan_source_dir()

    def test_failures_keep_both_files(self) -> None:
        cases = (
            (True, "os.replace", OSError("rename failed")),
            (False, "ensure_free_space", RuntimeError("insufficient disk space")),
            (False, "shutil.copy2", OSError("copy failed")),
            (False, "os.replace", OSError("commit failed")),
        )
        for same_device, failure, error in cases:
            with self.subTest(failure=failure, same_device=same_device):
                self.dst.write_bytes(b"old archive")
                with (
                    mock.patch("shizhen.internals.fsutil._same_device", return_value=same_device),
                    mock.patch("shizhen.internals.fsutil." + failure, side_effect=error),
                    self.assertRaises((OSError, RuntimeError)),
                ):
                    self.service._replace_file(self.src, self.dst)
                self.assertEqual(self.src.read_bytes(), b"new source")
                self.assertEqual(self.dst.read_bytes(), b"old archive")
                self.assertEqual(list(self.archive.glob("*.part")), [])

    def test_directory_conflict_is_never_removed(self) -> None:
        self.dst.mkdir()
        child = self.dst / "keep.txt"
        child.write_text("keep")
        with self.assertRaises(RuntimeError):
            self.service.archive_current()
        self.assertEqual(child.read_text(), "keep")
        self.assertEqual(self.src.read_bytes(), b"new source")
        self.assertEqual(self.service.index.current().status, "pending")

    def test_successful_cross_device_overwrite_commits_complete_file(self) -> None:
        self.dst.write_bytes(b"old archive")
        with mock.patch("shizhen.internals.fsutil._same_device", return_value=False):
            self.service.archive_current()
        self.assertFalse(self.src.exists())
        self.assertEqual(self.dst.read_bytes(), b"new source")
        self.assertEqual(list(self.archive.glob("*.part")), [])
