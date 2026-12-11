"""Preview encoding and old-cache compatibility through service/API entry points."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.api import create_app
from shizhen.models import SettingsUpdate


class PreviewWebPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        app = create_app(self.root, enable_feed=True)
        self.client = TestClient(app)
        self.service = app.state.service
        self.addCleanup(self.service.close)
        self.service.update_settings(SettingsUpdate(source_dir=str(self.source), screenshot_count=2, hardware_accel=False))

    def test_ffmpeg_dimensions_and_encoding(self):
        self.service.update_settings(SettingsUpdate(screenshot_count=1))
        dimensions = {"landscape": (1920, 1080, 1280, 720), "portrait": (1080, 1920, 720, 1280),
                      "small": (321, 181, 321, 181)}
        for name, (w, h, _, _) in dimensions.items():
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc=size={w}x{h}:rate=2",
                            "-frames:v", "4", "-c:v", "ffv1", "-threads", "1", str(self.source / f"{name}.mkv")], check=True)
        self.service.scan_source_dir()
        self.assertEqual(len(self.service.index.videos), 3)
        for video in self.service.index.videos:
            with self.subTest(name=video.path.stem):
                self.service.generate_previews_for_video(video.video_id)
                [image] = self.service.previews.files_for(video.video_id)
                self.assertEqual(image.name, "shot_01.webp")
                stream = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(image)]))["streams"][0]
                self.assertEqual((stream["codec_name"], stream["width"], stream["height"]),
                                 ("webp", *dimensions[video.path.stem][2:]))
                self.assertEqual(image.read_bytes()[12:16], b"VP8 ")  # lossy WebP bitstream
                url = f"/api/previews/{video.video_id}/{image.name}"
                self.assertEqual(self.client.get(url).headers["content-type"], "image/webp")
                manifest = self.client.get(f"/api/item/{video.video_id}/feed-manifest").json()
                self.assertGreater(manifest["preview_start_seconds"], 0)

    def prepare_cache(self):
        (self.source / "clip.mp4").write_bytes(b"test source")
        self.service.scan_source_dir()
        video = self.service.index.videos[0]
        directory = self.service.cache_paths.preview_dir(video.video_id)
        directory.mkdir(parents=True, exist_ok=True)
        for name in ("shot_01.jpg", "shot_02.jpg", "shot_01.live.v2.mp4", "preview-times.json"):
            (directory / name).write_bytes(name.encode())
        return video, directory

    def test_failed_or_empty_encode_keeps_complete_old_group(self):
        video, directory = self.prepare_cache()
        old = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
        for fail_code in (1, 0):
            def attempt(args, fail_code=fail_code):
                if args[-1].endswith("shot_01.webp"):
                    Path(args[-1]).write_bytes(b"staged WebP")
                    return subprocess.CompletedProcess(args, 0, stderr="")
                return subprocess.CompletedProcess(args, fail_code, stderr="test encoder error")
            with self.subTest(code=fail_code), mock.patch.object(self.service.queue, "_ensure_duration", return_value=6), \
                    mock.patch.object(self.service.runner, "run", side_effect=attempt), self.assertRaises(RuntimeError):
                self.service.generate_previews_for_video(video.video_id)
            self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}, old)
            self.assertFalse(video.is_busy)

    def test_publish_error_restores_previous_generation(self):
        video, directory = self.prepare_cache()
        (directory / "shot_01.webp").write_bytes(b"previous WebP")
        original = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}
        replace = Path.replace

        def fail_second(frame, target):
            if frame.parent.name.startswith(".generating-") and frame.name == "shot_02.webp":
                raise OSError("simulated publish error")
            return replace(frame, target)

        def encode(args):
            Path(args[-1]).write_bytes(b"new frame")
            return subprocess.CompletedProcess(args, 0, stderr="")

        with mock.patch.object(self.service.queue, "_ensure_duration", return_value=6), \
                mock.patch.object(self.service.runner, "run", side_effect=encode), \
                mock.patch.object(Path, "replace", fail_second), self.assertRaisesRegex(OSError, "publish error"):
            self.service.generate_previews_for_video(video.video_id)
        self.assertEqual({p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in directory.iterdir()}, original)

    def test_hardware_retry_and_legacy_listing(self):
        video, directory = self.prepare_cache()
        (directory / "shot_01.webp").write_bytes(b"")
        (directory / "shot_02.webp").write_bytes(b"valid alternate image")
        self.service.previews.invalidate(video.video_id)
        self.assertEqual([p.name for p in self.service.previews.files_for(video.video_id)], ["shot_01.jpg", "shot_02.webp"])
        self.assertFalse(self.service.queue._needs_work(video))
        jpg_url = f"/api/previews/{video.video_id}/shot_01.jpg"
        self.assertEqual(self.client.get(jpg_url).headers["content-type"], "image/jpeg")
        (directory / "missing.live.v2.mp4").write_bytes(b"clip")
        self.assertEqual(self.client.get(f"/api/previews/{video.video_id}/missing.jpg").status_code, 404)
        attempts = []
        def encode(args):
            attempts.append(args)
            if "-hwaccel" in args:
                return subprocess.CompletedProcess(args, 1, stderr="hardware failure")
            Path(args[-1]).write_bytes(b"new WebP frame")
            return subprocess.CompletedProcess(args, 0, stderr="")
        with mock.patch.object(self.service.queue, "_ensure_duration", return_value=6), \
                mock.patch.object(self.service.media, "vaapi_input_args", side_effect=[["-hwaccel", "vaapi"], []]), \
                mock.patch.object(self.service.runner, "run", side_effect=encode):
            self.service.generate_previews_for_video(video.video_id)
        self.assertEqual(self.service.media.strip_vaapi_args(attempts[0]), attempts[1])
        self.assertEqual(attempts[1][attempts[1].index("-quality") + 1], "80")
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["preview-times.json", "shot_01.webp", "shot_02.webp"])
        self.assertEqual(self.client.get(jpg_url).status_code, 404)
