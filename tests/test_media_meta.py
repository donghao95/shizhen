from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.internals.probe import parse_frame_rate
from shizhen.models import SettingsUpdate
from shizhen.service import ShizhenService

PROBE_JSON = {
    "format": {
        "duration": "1716.275867",
        "format_name": "mpegts",
        "bit_rate": "1662986",
    },
    "streams": [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 1280,
            "height": 720,
            "r_frame_rate": "30/1",
        },
        {
            "index": 1,
            "codec_type": "audio",
            "codec_name": "aac",
            "sample_rate": "44100",
            "channels": 2,
        },
    ],
}


class MediaMetaTests(unittest.TestCase):
    def testparse_frame_rate(self) -> None:
        self.assertEqual(parse_frame_rate("30/1"), 30.0)
        self.assertEqual(parse_frame_rate("30000/1001"), 29.97)
        self.assertEqual(parse_frame_rate("0/0"), 0.0)
        self.assertEqual(parse_frame_rate(None), 0.0)
        self.assertEqual(parse_frame_rate("25"), 25.0)

    def test_ensure_media_meta_probes_once_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            archive = root / "archive"
            source.mkdir()
            archive.mkdir()
            video_path = source / "clip.ts"
            video_path.write_bytes(b"fake")
            service = ShizhenService(root)
            try:
                service.update_settings(
                    SettingsUpdate(
                        source_dir=str(source),
                        archive_dir=str(archive),
                        auto_generate_previews=False,
                    )
                )
                service.scan_source_dir()
                video = service.index.videos[0]
                self.assertEqual(video.duration_seconds, 0.0)

                completed = type("C", (), {"returncode": 0, "stdout": json.dumps(PROBE_JSON)})()
                with patch("shizhen.internals.probe.subprocess.run", return_value=completed) as run:
                    duration = service.ensure_media_meta(video)
                    self.assertAlmostEqual(duration, 1716.275867, places=3)
                    self.assertEqual(run.call_count, 1)
                    # Cached: second call does not re-probe
                    service.ensure_media_meta(video)
                    self.assertEqual(run.call_count, 1)

                self.assertEqual(video.width, 1280)
                self.assertEqual(video.height, 720)
                self.assertEqual(video.video_codec, "h264")
                self.assertEqual(video.audio_codec, "aac")
                self.assertEqual(video.fps, 30.0)
                self.assertEqual(video.container, "mpegts")
                self.assertEqual(video.bitrate_bps, 1662986)
                self.assertEqual(video.audio_sample_rate, 44100)
                self.assertEqual(video.audio_channels, 2)

                view = service.views.build(video, 0, 1)
                self.assertGreater(view.duration_seconds, 0)
                self.assertEqual(view.width, 1280)
                self.assertEqual(view.container, "mpegts")

                entry = service.ledger.entries[video.video_id]
                self.assertGreater(entry.cached_duration_seconds, 0)
                self.assertEqual(entry.width, 1280)
            finally:
                service.close()

    def test_build_video_view_falls_back_to_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            archive = root / "archive"
            source.mkdir()
            archive.mkdir()
            (source / "a.ts").write_bytes(b"a")
            service = ShizhenService(root)
            try:
                service.update_settings(
                    SettingsUpdate(
                        source_dir=str(source),
                        archive_dir=str(archive),
                        auto_generate_previews=False,
                    )
                )
                service.scan_source_dir()
                video = service.index.videos[0]
                entry = service.ledger.entry_for(video)
                entry.cached_duration_seconds = 12.5
                entry.width = 1920
                entry.height = 1080
                entry.video_codec = "hevc"
                entry.container = "matroska"
                # in-memory video still empty
                view = service.views.build(video, 0, 1)
                self.assertEqual(view.duration_seconds, 12.5)
                self.assertEqual(view.width, 1920)
                self.assertEqual(view.video_codec, "hevc")
                self.assertEqual(view.container, "matroska")
            finally:
                service.close()


if __name__ == "__main__":
    unittest.main()
