"""TS playback tests use only generated media and temporary project state."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from fastapi.testclient import TestClient

from shizhen.api import create_app
from shizhen.internals.feed_remux import TIMELINE_SHIFT, FeedRemux, codec_string
from shizhen.models import SettingsUpdate


def probe(path: Path, packets=False) -> dict:
    args = ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json"]
    if packets:
        args += ["-show_packets"]
    return json.loads(subprocess.run([*args, str(path)], capture_output=True, check=True, timeout=15).stdout)


async def connected() -> bool:
    return False


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg required")
class TsMediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.assets = tempfile.TemporaryDirectory(prefix="shizhen-remux-assets-")
        cls.ts = Path(cls.assets.name) / "complete.ts"
        # Complete file, nonzero TS origin, B frames, video/audio start skew.
        subprocess.run([
            "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=12",
            "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", "25", "-c:v", "libx264", "-threads", "1",
            "-preset", "medium", "-g", "24", "-bf", "2", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-output_ts_offset", "37", str(cls.ts),
        ], check=True, capture_output=True, timeout=30)

    @classmethod
    def tearDownClass(cls):
        cls.assets.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="shizhen-remux-test-")
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.path = self.source / "complete.ts"
        shutil.copyfile(self.ts, self.path)
        self.app = create_app(self.root, enable_feed=True)
        self.service = self.app.state.service
        self.service.update_settings(SettingsUpdate(
            source_dir=str(self.source), archive_dir=str(self.root / "archive"), trash_dir=str(self.root / "trash"),
            auto_generate_previews=False, auto_generate_subtitles=False, auto_translate_subtitles=False,
        ))
        self.service.scan_source_dir()
        self.id = self.service.get_dashboard_state().current_video.video_id
        self.client = TestClient(self.app)
        self.url = f"/api/item/{self.id}/feed-fragment"
        self.manifest = self.service.feed_manifest(self.id)

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def test_complete_ts_manifest_and_finite_stream_copy(self):
        self.assertEqual(self.manifest["mode"], "remux")
        self.assertRegex(self.manifest["mime_type"], r'avc1\.[A-F0-9]{6}, mp4a\.40\.2')
        self.assertGreater(self.manifest["duration_seconds"], 24)
        self.assertNotIn("extradata", self.manifest["video_tracks"][0])
        response = self.client.get(self.url, params={"version": self.manifest["source_version"], "start": 13})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "private, no-store")
        fragment = self.root / "check.mp4"
        fragment.write_bytes(response.content)
        result = probe(fragment, packets=True)
        self.assertEqual([s["codec_name"] for s in result["streams"]], ["h264", "aac"])
        self.assertGreater(result["streams"][1]["extradata_size"], 0, "AAC init is required by MSE")
        # fMP4 retains each original track's logical timestamps after removing the common shift.
        original = probe(self.path, packets=True)
        origin = float(original["format"]["start_time"])
        source_pts = {i: [float(p["pts_time"]) - origin for p in original["packets"] if p["stream_index"] == i]
                      for i in (0, 1)}
        for packet in result["packets"]:
            logical = float(packet["pts_time"]) - TIMELINE_SHIFT
            self.assertLess(min(abs(logical - t) for t in source_pts[packet["stream_index"]]), .001)
        video_pts = [float(p["pts_time"]) - TIMELINE_SHIFT for p in result["packets"] if p["stream_index"] == 0]
        self.assertLess(min(video_pts), 13)
        self.assertGreater(max(video_pts), 20)
        self.assertLess(max(video_pts) - min(video_pts), 13)
        self.assertFalse((self.source / ".shizhen" / "playback").exists())
        self.assertFalse(self.service.feed_media._remux._processes)

    def test_start_and_end_of_complete_file(self):
        for start in (0, self.manifest["duration_seconds"] - .1):
            with self.subTest(start=start):
                response = self.client.get(self.url, params={"version": self.manifest["source_version"], "start": start})
                self.assertEqual(response.status_code, 200)
                self.assertGreater(len(response.content), 1000)

    def test_lightweight_window_retains_full_logical_timeline(self):
        response = self.client.get(self.url, params={"version": self.manifest["source_version"], "start": 13, "lightweight": True})
        self.assertEqual(response.status_code, 200)
        target = self.root / "light-check.mp4"
        target.write_bytes(response.content)
        result = probe(target, packets=True)
        self.assertEqual([s["codec_name"] for s in result["streams"]], ["h264", "aac"])
        self.assertEqual(result["streams"][0]["profile"], "Main")
        self.assertEqual(result["streams"][0]["level"], 31)
        self.assertEqual(result["streams"][0]["has_b_frames"], 0)
        starts, ends = {}, {}
        for packet in result["packets"]:
            logical = float(packet["pts_time"]) - TIMELINE_SHIFT
            starts[packet["stream_index"]] = min(logical, starts.get(packet["stream_index"], logical))
            ends[packet["stream_index"]] = max(logical, ends.get(packet["stream_index"], logical))
        # Input TS seek can start video at a later keyframe than audio; both
        # still finish at the same original logical window boundary.
        self.assertLess(abs(ends[0] - ends[1]), .15)
        self.assertLess(starts[0], 13)
        self.assertGreater(ends[0], 20)
        self.assertLess(len(response.content), 3 * 1024 * 1024)
        self.assertFalse(self.service.feed_media._remux._processes)

    def test_invalid_starts_and_stale_source(self):
        for start in ("nan", "inf", "-inf", -1, self.manifest["duration_seconds"]):
            with self.subTest(start=start):
                self.assertEqual(self.client.get(self.url, params={"version": self.manifest["source_version"], "start": start}).status_code, 400)
        self.assertEqual(self.client.get(self.url, params={"version": "old"}).status_code, 409)
        with self.path.open("ab") as f:
            f.write(b"changed")
        self.assertEqual(self.client.get(self.url, params={"version": self.manifest["source_version"]}).status_code, 409)

    def test_processed_or_missing_source_rejected(self):
        self.service.delete_current(self.id, "synthetic-ts-delete")
        self.assertEqual(self.client.get(self.url, params={"version": self.manifest["source_version"]}).status_code, 404)

    def test_container_detection_does_not_depend_on_ts_suffix(self):
        renamed = self.path.with_suffix(".mp4")
        self.path.rename(renamed)
        self.service.scan_source_dir()
        video_id = self.service.get_dashboard_state().current_video.video_id
        self.assertEqual(self.service.feed_manifest(video_id)["mode"], "remux")

    def test_unsupported_audio_is_explicit_video_only(self):
        manifest = self.manifest
        fake = {"format": {"format_name": "mpegts", "duration": "25"}, "streams": [
            {"index": 0, "codec_type": "video", "codec_name": "h264", "extradata": "\n00000000: 0000 0001 6742 c016  123\n"},
            {"index": 1, "codec_type": "audio", "codec_name": "ac3"},
        ]}
        self.service.feed_media._cache.clear()
        with patch("shizhen.internals.feed_media.subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(fake))):
            manifest = self.service.feed_manifest(self.id)
        self.assertEqual(manifest["mode"], "remux")
        self.assertIsNone(manifest["remux_audio_index"])
        self.assertTrue(manifest["audio_notice"])
        self.assertNotIn("mp4a", manifest["mime_type"])

    def test_unsupported_video_and_nonfinite_duration(self):
        for codec, duration in (("mpeg2video", "25"), ("h264", "nan")):
            fake = {"format": {"format_name": "mpegts", "duration": duration}, "streams": [
                {"index": 0, "codec_type": "video", "codec_name": codec},
            ]}
            self.service.feed_media._cache.clear()
            with patch("shizhen.internals.feed_media.subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps(fake))):
                manifest = self.service.feed_manifest(self.id)
            self.assertEqual(manifest["mode"], "poster")
            if codec == "mpeg2video":
                self.assertIn(codec, manifest["reason"])
            else:
                self.assertEqual(manifest["duration_seconds"], 0)


class RemuxBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.remux = FeedRemux()
        self.manifest = {"remux_video_index": 0, "remux_audio_index": None, "duration_seconds": 40,
                         "video_tracks": [{"codec_name": "h264"}]}
        self.children = []
        self.original_spawn = asyncio.create_subprocess_exec

    async def asyncTearDown(self):
        self.remux.close()
        for process in self.children:
            if process.returncode is None:
                process.kill()
            await process.wait()
        self.assertFalse(self.remux._processes)
        self.assertFalse(self.remux._active_sources)
        self.assertTrue(self.remux._slots.acquire(False))
        self.assertTrue(self.remux._slots.acquire(False))
        self.assertFalse(self.remux._slots.acquire(False))

    async def spawn_stalled(self, *args, **kwargs):
        process = await self.original_spawn(sys.executable, "-c", "import time; time.sleep(30)", **kwargs)
        self.children.append(process)
        return process

    async def test_wall_clock_timeout_reaps_process_and_readers(self):
        with patch("shizhen.internals.feed_remux.asyncio.create_subprocess_exec", self.spawn_stalled), \
             patch("shizhen.internals.feed_remux.FRAGMENT_TIMEOUT_SECONDS", .1):
            with self.assertRaisesRegex(RuntimeError, "timed out"):
                await self.remux.fragment(Path("synthetic.ts"), self.manifest, 0, connected)
        self.assertIsNotNone(self.children[0].returncode)

    async def test_byte_budget_reaps_process(self):
        async def spawn(*args, **kwargs):
            process = await self.original_spawn(sys.executable, "-c", "import sys,time; sys.stdout.buffer.write(b'x'*131072); sys.stdout.flush(); time.sleep(30)", **kwargs)
            self.children.append(process)
            return process
        with patch("shizhen.internals.feed_remux.asyncio.create_subprocess_exec", spawn), \
             patch("shizhen.internals.feed_remux.MAX_FRAGMENT_BYTES", 1024):
            with self.assertRaisesRegex(RuntimeError, "budget"):
                await self.remux.fragment(Path("synthetic.ts"), self.manifest, 0, connected)

    async def test_disconnect_reaps_stalled_stdout(self):
        async def disconnected():
            return True
        with patch("shizhen.internals.feed_remux.asyncio.create_subprocess_exec", self.spawn_stalled):
            with self.assertRaises(RuntimeError):
                await asyncio.wait_for(self.remux.fragment(Path("synthetic.ts"), self.manifest, 0, disconnected), 2)
        self.assertIsNotNone(self.children[0].returncode)

    async def test_concurrency_per_source_cancel_and_shutdown(self):
        with patch("shizhen.internals.feed_remux.asyncio.create_subprocess_exec", self.spawn_stalled):
            one = asyncio.create_task(self.remux.fragment(Path("one.ts"), self.manifest, 0, connected))
            two = asyncio.create_task(self.remux.fragment(Path("two.ts"), self.manifest, 0, connected))
            while len(self.children) < 2:
                await asyncio.sleep(.01)
            for name in ("one.ts", "three.ts"):
                with self.assertRaisesRegex(RuntimeError, "busy"):
                    await self.remux.fragment(Path(name), self.manifest, 0, connected)
            one.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await one
            with self.assertRaisesRegex(RuntimeError, "busy"):
                await self.remux.fragment(Path("two.ts"), self.manifest, 0, connected)
            self.remux.close()
            with self.assertRaises(RuntimeError):
                await two
            with self.assertRaisesRegex(RuntimeError, "closed"):
                await self.remux.fragment(Path("three.ts"), self.manifest, 0, connected)

    async def test_codec_strings(self):
        self.assertEqual(codec_string({"codec_name": "h264", "extradata": "\n00000000: 0000 0167 6400 1f  abc\n"}), "avc1.64001F")
        self.assertEqual(codec_string({"codec_name": "hevc", "extradata": "\n00000000: 0000 0001 4201 0101 6000 0000 9000 0000\n00000010: 0000 78  abc\n"}), "hvc1.1.6.L120.90")
        self.assertEqual(codec_string({"codec_name": "h264", "extradata": "broken"}), "")


if __name__ == "__main__":
    unittest.main()
