"""First-minute proxy, cache and file-safety regression with generated data."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from fastapi.testclient import TestClient

from shizhen.api import create_app
from shizhen.models import SettingsUpdate


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class FeedPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = tempfile.TemporaryDirectory(prefix="shizhen-proxy-assets-")
        cls.sample = Path(cls.assets.name) / "original.ts"
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12",
            "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", "65", "-c:v", "libx264", "-preset", "ultrafast",
            "-threads", "1", "-crf", "20", "-g", "24", "-c:a", "aac", "-output_ts_offset", "37", str(cls.sample),
        ], check=True, timeout=45, capture_output=True)

    @classmethod
    def tearDownClass(cls):
        cls.assets.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shizhen-proxy-test-")
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.path = self.source / "original.ts"
        shutil.copyfile(self.sample, self.path)
        self.original_hash = hashlib.sha256(self.path.read_bytes()).digest()
        self.app = create_app(self.root, enable_feed=True)
        self.service = self.app.state.service
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.root / "archive"), trash_dir=str(self.root / "trash"),
            auto_generate_previews=False, auto_generate_subtitles=False, auto_translate_subtitles=False,
        ))
        self.service.scan_source_dir()
        self.id = self.service.get_dashboard_state().current_video.video_id
        self.version = self.service.feed_manifest(self.id)["source_version"]
        self.client = TestClient(self.app)

    def tearDown(self):
        self.service.close()
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), self.original_hash)
        self.tmp.cleanup()

    def ready(self):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            result = self.service.feed_warm_previews([self.id])[0]
            if result["state"] == "failed":
                self.fail("synthetic proxy encoding failed")
            if result["state"] == "ready":
                return self.service.feed_preview_file(self.id, self.version)
            time.sleep(.05)
        self.fail("synthetic proxy did not finish")

    def test_complete_source_first_minute_range_and_cache_reuse(self):
        response = self.client.post("/api/feed-previews", json={"video_ids": [self.id]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()[0]["preview_seconds"], 60)
        target = self.ready()
        stat = target.stat()
        result = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(target)],
                                          capture_output=True, check=True, timeout=10).stdout)
        self.assertAlmostEqual(float(result["format"]["duration"]), 60, delta=.1)
        self.assertEqual([s["codec_name"] for s in result["streams"]], ["h264", "aac"])
        self.assertEqual(result["streams"][0]["width"], 320, "do not upscale a smaller source")
        self.assertLess(stat.st_size, 12 * 1024 * 1024)
        self.assertEqual(self.service.feed_manifest(self.id)["duration_seconds"], 65.023222)
        url = f"/api/item/{self.id}/feed-preview"
        response = self.client.get(url, params={"version": self.version}, headers={"Range": "bytes=0-127"})
        self.assertEqual(response.status_code, 206)
        self.assertEqual(len(response.content), 128)
        self.assertIn("private", response.headers["cache-control"])
        self.assertEqual(self.client.head(url, params={"version": self.version}).status_code, 200)
        self.assertEqual(self.client.get(url, params={"version": "old"}).status_code, 409)
        self.service.feed_warm_previews([self.id])
        self.assertEqual(target.stat().st_ino, stat.st_ino, "ready proxies are reused")
        self.assertEqual(self.client.post("/api/feed-previews", json={"video_ids": [self.id] * 5}).status_code, 400)
        self.assertFalse((self.source / ".shizhen" / "playback").exists())
        self.service.index.find(self.id).status = "archived"
        self.assertEqual(self.client.get(url, params={"version": self.version}).status_code, 404)

    def test_source_version_changes_during_encoding_never_publish(self):
        original_source = self.service.feed_media.source
        proxy = self.service.feed_media._preview
        spec = proxy._spec(self.id)
        with patch.object(proxy, "_source", side_effect=lambda video_id: (self.path, "changed")):
            self.assertFalse(proxy._encode(spec))
        self.assertFalse(spec["target"].exists())
        self.assertFalse(spec["target"].with_suffix(".part").exists())
        self.assertEqual(original_source(self.id)[1], self.version)

    def test_cache_symlink_is_rejected(self):
        cache = self.source / ".shizhen"
        external = self.root / "outside"
        external.mkdir()
        (cache / "feed-proxies").symlink_to(external, target_is_directory=True)
        self.assertEqual(self.service.feed_warm_previews([self.id])[0]["state"], "unavailable")
        self.assertEqual(list(external.iterdir()), [])

    def test_cache_lru_prunes_only_owned_files(self):
        folder = self.source / ".shizhen" / "feed-proxies"
        folder.mkdir()
        old = folder / ("a" * 16 + "-" + "b" * 16 + "-v1.mp4")
        pinned = folder / ("c" * 16 + "-" + "d" * 16 + "-v1.mp4")
        unknown = folder / "my-video.mp4"
        stale_part = old.with_suffix(".part")
        for p in (old, pinned, unknown):
            p.write_bytes(b"x" * 100)
        stale_part.write_bytes(b"interrupted")
        with patch("shizhen.internals.feed_preview.MAX_CACHE_BYTES", 150):
            self.service.feed_media._preview._prune(folder, pinned=pinned)
        self.assertFalse(old.exists())
        self.assertTrue(pinned.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(stale_part.exists())

    def test_partial_file_link_cannot_overwrite_source(self):
        proxy = self.service.feed_media._preview
        spec = proxy._spec(self.id)
        spec["target"].parent.mkdir(parents=True)
        spec["target"].with_suffix(".part").symlink_to(self.path)
        self.assertFalse(proxy._encode(spec))

    def test_one_worker_and_latest_window_replace_waiting_jobs(self):
        proxy = self.service.feed_media._preview
        spec = proxy._spec(self.id)
        entered, released = threading.Event(), threading.Event()

        def encode(_):
            entered.set()
            released.wait(3)
            return True

        def candidate(video_id):
            return dict(spec, video_id=video_id)

        with patch.object(proxy, "_spec", side_effect=candidate), \
             patch.object(proxy, "_source", return_value=(self.path, self.version)), \
             patch.object(proxy, "_encode", side_effect=encode):
            proxy.warm(["a" * 16, "b" * 16, "c" * 16, "d" * 16])
            self.assertTrue(entered.wait(3))
            proxy.warm(["e" * 16, "f" * 16])
            with proxy._condition:
                self.assertEqual([s["video_id"] for s in proxy._queue], ["e" * 16, "f" * 16])
                self.assertEqual(proxy._active[0], "a" * 16)
            released.set()
            proxy.close()
        self.assertFalse(proxy._thread.is_alive())

    def test_low_disk_and_byte_timeout_budgets_cleanup(self):
        proxy = self.service.feed_media._preview
        spec = proxy._spec(self.id)
        with patch("shizhen.internals.feed_preview.shutil.disk_usage", return_value=shutil._ntuple_diskusage(100, 99, 1)):
            self.assertFalse(proxy._encode(spec))
        for name, value in (("MAX_PREVIEW_BYTES", 128), ("ENCODE_TIMEOUT", 0)):
            with patch(f"shizhen.internals.feed_preview.{name}", value):
                self.assertFalse(proxy._encode(spec))
            self.assertFalse(spec["target"].exists())
            self.assertFalse(spec["target"].with_suffix(".part").exists())

    def test_shutdown_reaps_encoding_process(self):
        self.service.feed_warm_previews([self.id])
        proxy = self.service.feed_media._preview
        deadline = time.monotonic() + 3
        while proxy._process is None and time.monotonic() < deadline:
            time.sleep(.01)
        process = proxy._process
        proxy.close()
        self.assertFalse(proxy._thread.is_alive())
        if process is not None:
            self.assertIsNotNone(process.poll())
        self.assertEqual(list((self.source / ".shizhen" / "feed-proxies").glob("*.part")), [])


class FeedEncodingQualityTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
    def test_hd_proxy_quality_and_bandwidth(self):
        import re

        from shizhen.internals.feed_preview import FeedPreview

        with tempfile.TemporaryDirectory(prefix="shizhen-proxy-quality-") as directory:
            root = Path(directory)
            source = root / "hd-source.ts"
            subprocess.run([
                "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=12",
                "-t", "6", "-c:v", "libx264", "-preset", "ultrafast", "-threads", "2", "-crf", "16", str(source),
            ], check=True, timeout=45, capture_output=True)
            manifest = {"source_version": "synthetic-version", "duration_seconds": 6.0,
                        "video_tracks": [{"index": 0}], "audio_tracks": []}
            proxy = FeedPreview(lambda _: (source, "synthetic-version"), lambda _: manifest, lambda: root)
            try:
                spec = proxy._spec("a" * 16)
                self.assertTrue(proxy._encode(spec))
                result = json.loads(subprocess.run([
                    "ffprobe", "-v", "error", "-show_streams", "-of", "json", str(spec["target"]),
                ], check=True, timeout=10, capture_output=True).stdout)
                self.assertEqual((result["streams"][0]["width"], result["streams"][0]["height"]), (1280, 720))
                self.assertLess(spec["target"].stat().st_size / 6, 220 * 1024, "room below 300KB/s for playback and warming")
                compared = subprocess.run([
                    "ffmpeg", "-v", "info", "-filter_complex_threads", "2", "-i", str(source), "-i", str(spec["target"]),
                    "-filter_complex", "[0:v]scale=1280:720,setsar=1,setpts=PTS-STARTPTS[r];[1:v]setsar=1,setpts=PTS-STARTPTS[c];[r][c]ssim",
                    "-an", "-f", "null", "-",
                ], check=True, timeout=30, capture_output=True, text=True)
                score = float(re.search(r"SSIM.*All:([\d.]+)", compared.stderr)[1])
                self.assertGreater(score, .94, "retain detail compared with the source at the display resolution")
                print(f"Synthetic 1080p->720p: SSIM={score:.4f}, proxy={spec['target'].stat().st_size / 6 / 1024:.1f} KiB/s")
            finally:
                proxy.close()


if __name__ == "__main__":
    unittest.main()
