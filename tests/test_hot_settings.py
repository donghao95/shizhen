"""Isolated regression coverage for live settings and dedicated trash roots."""
import json
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shizhen.api import create_app
from shizhen.config import SettingsStore
from shizhen.models import AppSettings, SettingsUpdate


class HotSettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "clips"
        self.source.mkdir()
        for name in ("a", "b", "c"):
            (self.source / f"{name}.mp4").write_bytes(b"synthetic")
        self.app = create_app(self.root)
        self.service = self.app.state.service
        self.addCleanup(self.service.close)
        self.client = TestClient(self.app)
        self.service.update_settings(SettingsUpdate(source_dir=str(self.source)))
        self.service.scan_source_dir()

    def test_settings_bounds_migration_and_preserved_session(self):
        limits = {"image_warm_ahead": (0, 10, 30), "image_warm_behind": (0, 1, 10),
                  "image_warm_concurrency": (1, 4, 8), "image_warm_keep_seconds": (15, 120, 600),
                  "screenshot_max_edge": (320, 1280, 3840), "screenshot_webp_quality": (1, 80, 100),
                  "live_hover_delay_ms": (0, 150, 2000), "queue_workers": (1, 3, 8),
                  "live_duration_seconds": (1, 2, 10), "live_width": (160, 480, 1280),
                  "live_crf": (18, 28, 40), "bulk_page_size": (1, 10, 100), "player_seek_seconds": (1, 5, 60)}
        old_file = self.root / "legacy.json"
        old_file.write_text('{"screenshot_count": 6}', encoding="utf-8")
        old = SettingsStore(old_file).load()
        self.assertEqual(old.screenshot_count, 6)
        self.assertEqual({k: getattr(old, k) for k in limits}, {k: v[1] for k, v in limits.items()})
        self.assertEqual((old.local_whisper_model, old.live_hover_enabled, old.live_muted), ("small", True, False))
        current = self.service.next_video().current_video
        original_items = self.service.index.snapshot()
        with mock.patch.object(self.service.ledger, "reload", side_effect=AssertionError("manifest reload")), \
                mock.patch.object(self.service.index, "clear", side_effect=AssertionError("session reset")):
            for ix in (0, 2):
                change = {key: values[ix] for key, values in limits.items()}
                change.update(local_whisper_model="large-v3", live_muted=True, live_hover_enabled=False)
                r = self.client.post("/api/settings", json=change)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["current_video"]["video_id"], current.video_id)
                self.assertEqual(self.service.index.snapshot(), original_items)
                saved = self.service.settings_store.load()
                self.assertEqual(change, {key: getattr(saved, key) for key in change})
        for key, (lo, _, hi) in limits.items():
            for value in (lo - 1, hi + 1, 1.5, True):
                self.assertEqual(self.client.post("/api/settings", json={key: value}).status_code, 422, (key, value))
        self.assertEqual(self.client.post("/api/settings", json={"local_whisper_model": "unsupported"}).status_code, 422)

    def test_live_profiles_reuse_legacy_default_and_pin_returned_url(self):
        vid = self.service.index.current().video_id
        directory = self.service.cache_paths.preview_dir(vid)
        directory.mkdir(parents=True)
        (directory / "shot_01.jpg").write_bytes(b"preview")
        (directory / "shot_01.live.v2.mp4").write_bytes(b"legacy")
        base = f"/api/item/{vid}/live-preview/shot_01.jpg"
        legacy = self.client.post(base).json()["url"]
        self.assertEqual(self.client.get("/" + legacy).content, b"legacy")
        self.service.update_settings(SettingsUpdate(live_duration_seconds=4, live_width=320, live_crf=35, hardware_accel=False))
        with mock.patch.object(self.service.media, "_ensure_duration", return_value=20), mock.patch.object(self.service.runner, "run") as run:
            def encode(args, **kwargs):
                self.assertIn("scale='max(2,trunc(min(iw,320)/2)*2)':-2,format=yuv420p", args)
                self.assertEqual(args[args.index("-crf") + 1], "35")
                self.assertEqual(args[args.index("-t") + 1], "4.000")
                Path(args[-1]).write_bytes(b"updated clip")
                return subprocess.CompletedProcess(args, 0)
            run.side_effect = encode
            configured = base + "?seconds=4&width=320&crf=35"
            new = self.client.post(configured).json()["url"]
            self.assertNotEqual(legacy, new)
            self.assertEqual(self.client.post(configured).json()["url"], new)
            run.assert_called_once()
        self.assertEqual(self.client.post(base).json()["url"], legacy)
        self.assertEqual(self.client.get("/" + legacy.split("?")[0]).content, b"legacy")
        self.assertEqual(self.client.get("/" + new).content, b"updated clip")
        self.assertEqual(self.client.get("/" + legacy).content, b"legacy")
        self.assertEqual(self.client.post(base + "?width=9999").status_code, 422)

    def test_live_width_is_a_ceiling_on_a_real_small_clip(self):
        target = self.source / "small.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=128x96:rate=8",
                        "-t", "2", "-c:v", "libx264", "-threads", "1", str(target)], check=True)
        self.service.scan_source_dir()
        video = next(v for v in self.service.index.videos if v.path == target)
        directory = self.service.cache_paths.preview_dir(video.video_id)
        directory.mkdir(parents=True)
        (directory / "shot_01.webp").write_bytes(b"preview")
        response = self.client.post(f"/api/item/{video.video_id}/live-preview/shot_01.webp?width=700")
        self.assertTrue(response.json()["ready"], response.text)
        clip = self.service.live_media_path(video.video_id, "shot_01.webp", width=700)
        metadata = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                             "-show_entries", "stream=width,height", "-of", "json", str(clip)]))
        self.assertEqual(metadata["streams"], [{"width": 128, "height": 96}])

    def test_subtitle_only_queue_and_selected_model(self):
        settings = SettingsUpdate(auto_generate_subtitles=True, auto_translate_subtitles=True,
                                  subtitle_generator={"mode": "stub"}, subtitle_translator={"mode": "stub"},
                                  screenshot_count=1, queue_workers=1)
        self.service.update_settings(settings)
        for video in self.service.index.videos:
            folder = self.service.cache_paths.preview_dir(video.video_id)
            folder.mkdir(parents=True)
            (folder / "shot_01.jpg").write_bytes(b"complete old image")
        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=AssertionError("unexpected regeneration")):
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle())
            self.assertEqual(self.service.queue._worker_counter, 1)
            self.assertIsNone(self.service.queue.status.last_error)
        for video in self.service.index.videos:
            entry = self.service.ledger.entry_for(video)
            self.assertTrue(Path(entry.original_subtitle).is_file())
            self.assertTrue(Path(entry.translated_subtitle).is_file())
        self.service.update_settings(SettingsUpdate(subtitle_generator={"mode": "local"}, local_whisper_model="medium"))
        args = shlex.split(self.service.queue._subtitle_generator().command_template)
        self.assertEqual(args[args.index("--model") + 1], "medium")

    def test_custom_trash_requires_dedicated_directory_and_keeps_legacy(self):
        foreign = self.root / "photos"
        date = foreign / "2020-01-01"
        date.mkdir(parents=True)
        original = date / "original.mp4"
        original.write_bytes(b"family photos")
        link = self.root / "shortcut"
        link.symlink_to(foreign, target_is_directory=True)
        for invalid in (foreign, link, link / "new", self.root, self.source):
            with self.subTest(path=invalid), self.assertRaises(RuntimeError):
                self.service.update_settings(SettingsUpdate(trash_dir=str(invalid)))
        self.assertEqual(original.read_bytes(), b"family photos")

        # Later directory replacement must not redirect a purge to a media library.
        trash = self.root / "dedicated"
        self.service.update_settings(SettingsUpdate(trash_dir=str(trash), trash_retention_days=6))
        self.assertEqual(self.service.trash.summary()["retention_days"], 6)
        (trash / date.name).symlink_to(date, target_is_directory=True)
        self.assertEqual(self.service.trash.date_dirs(), [])
        with self.assertRaises(RuntimeError):
            self.service.trash.purge(date.name, lambda _: None)
        self.assertEqual(original.read_bytes(), b"family photos")
        self.service.update_settings(SettingsUpdate(trash_dir=""))
        self.service.update_settings(SettingsUpdate(trash_dir=str(trash)))
        self.assertIsNotNone(self.service.settings_store.load()._trash_claim)
        self.assertNotIn("_trash_claim", self.client.get("/api/state").json()["settings"])
        self.assertEqual(trash.parent, self.root)
        trash.rename(self.root / "retired-trash")
        replacement = trash / date.name
        replacement.mkdir(parents=True)
        retained = replacement / "keep.mp4"
        retained.write_bytes(b"unrelated clip")
        with self.assertRaises(RuntimeError):
            self.service.trash.purge("all", lambda _: None)
        self.assertEqual(retained.read_bytes(), b"unrelated clip")
        legacy = AppSettings(source_dir=str(self.source), trash_dir=str(foreign))
        store = SettingsStore(self.root / "legacy.json")
        store.save(legacy)
        store.update(legacy, SettingsUpdate(image_warm_ahead=2))
        self.assertEqual(store.load().trash_dir, str(foreign))
        self.assertEqual(list(foreign.iterdir()), [date])

    def test_manual_media_work_pins_directory_settings(self):
        vid = self.service.index.current().video_id
        for method, endpoint in (("run_preview_generation", "generate_previews_for_video"),
                                 ("run_original_subtitle", "generate_original_subtitle_for_video")):
            active, release = threading.Event(), threading.Event()

            def block(_video, active=active, release=release):
                active.set()
                self.assertTrue(release.wait(4))

            with mock.patch.object(self.service.queue, method, side_effect=block), ThreadPoolExecutor(1) as pool:
                task = pool.submit(getattr(self.service, endpoint), vid)
                try:
                    self.assertTrue(active.wait(2))
                    with self.assertRaises(RuntimeError):
                        self.service.update_settings(SettingsUpdate(source_dir=str(self.root / "other")))
                    self.service.update_settings(SettingsUpdate(image_warm_ahead=5))
                finally:
                    release.set()
                task.result(2)

    def test_hardware_reprobe_and_busy_scan_guard(self):
        self.service.media._hwaccel_probe = False
        self.service.update_settings(SettingsUpdate(hardware_accel=False))
        self.service.update_settings(SettingsUpdate(hardware_accel=True))
        self.assertIsNone(self.service.media._hwaccel_probe)
        self.service.scanner.status.state = "running"
        with self.assertRaises(RuntimeError):
            self.service.update_settings(SettingsUpdate(include_subdirs=False))
        self.service.update_settings(SettingsUpdate(image_warm_ahead=0))
        self.assertEqual(self.service.scanner.status.state, "running")
        self.service.scanner.status.state = "idle"
