from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import chdir
from pathlib import Path
from unittest import mock

APP_DIR = Path(__file__).resolve().parents[1] / "src"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from shizhen.config import atomic_write_text
from shizhen.internals.constants import (
    VIDEO_WINDOW_MAX_COUNT,
    QueueStopRequested,
)
from shizhen.internals.events import StateBroadcaster
from shizhen.internals.fsutil import (
    delete_path_if_safe,
    move_path_safely,
    move_to_unique_target,
    reserve_target,
)
from shizhen.internals.probe import has_media_meta
from shizhen.models import BulkCleanupRule, ProviderConfig, SettingsUpdate
from shizhen.providers.command import CommandSubtitleGenerator, render_command
from shizhen.service import (
    FFPROBE_TIMEOUT_SECONDS,
    ShizhenService,
)


class PathSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.project_root)

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_delete_path_rejects_sibling_prefix(self) -> None:
        cache = self.project_root / "cache"
        evil = self.project_root / "cache-evil"
        cache.mkdir()
        evil.mkdir()
        target = evil / "secret.txt"
        target.write_text("x", encoding="utf-8")

        with self.assertRaisesRegex(RuntimeError, "outside cache root"):
            delete_path_if_safe(target, cache)
        self.assertTrue(target.exists())

    def test_delete_path_allows_inside_root(self) -> None:
        cache = self.project_root / "cache"
        inside = cache / "previews" / "a.jpg"
        inside.parent.mkdir(parents=True)
        inside.write_text("x", encoding="utf-8")
        delete_path_if_safe(inside, cache)
        self.assertFalse(inside.exists())


class FfprobeTimeoutTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.project_root)
        self.video = self.project_root / "a.mp4"
        self.video.write_bytes(b"fake")

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_ffprobe_timeout_returns_zero(self) -> None:
        with mock.patch(
            "shizhen.internals.probe.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="ffprobe", timeout=FFPROBE_TIMEOUT_SECONDS),
        ) as run:
            meta = self.service.probe.ffprobe_media(self.video)
        self.assertEqual(meta, {})
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs.get("timeout"), FFPROBE_TIMEOUT_SECONDS)

    def test_ffprobe_oserror_returns_zero(self) -> None:
        with mock.patch(
            "shizhen.internals.probe.subprocess.run",
            side_effect=OSError("ffprobe missing"),
        ):
            self.assertEqual(self.service.probe.ffprobe_media(self.video), {})

    def test_ffprobe_success_parses_duration(self) -> None:
        completed = subprocess.CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout='{"format":{"duration":"12.5","format_name":"mp4","bit_rate":"1000"},"streams":[{"codec_type":"video","codec_name":"h264","width":640,"height":360,"r_frame_rate":"25/1"}]}',
            stderr="",
        )
        with mock.patch("shizhen.internals.probe.subprocess.run", return_value=completed):
            meta = self.service.probe.ffprobe_media(self.video)
        self.assertEqual(meta["duration_seconds"], 12.5)
        self.assertEqual(meta["width"], 640)
        self.assertEqual(meta["video_codec"], "h264")


class CancellableCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.project_root)

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    @unittest.skipIf(sys.platform == "win32", "uses /bin/sh")
    def test_large_stderr_does_not_deadlock(self) -> None:
        # 刷 200KB 到 stderr，验证排空管道后仍能正常返回
        completed = self.service.runner.run(
            [
                "/bin/sh",
                "-c",
                "python3 -c \"import sys; sys.stderr.write('e'*200000); sys.stdout.write('ok')\"",
            ]
        )
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout.strip(), "ok")
        self.assertGreaterEqual(len(completed.stderr), 200000)


class SubtitleCommandSafetyTests(unittest.TestCase):
    """P0 回归：字幕命令模板把文件名拼进 shell，可被文件名注入任意命令。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_render_quotes_bare_placeholder(self) -> None:
        rendered = render_command("cmd --input {input_video}", input_video="/tmp/a$(id).mp4")
        self.assertEqual(rendered, "cmd --input '/tmp/a$(id).mp4'")

    def test_render_swallows_placeholder_quotes(self) -> None:
        # 老模板自带引号：连引号一起替换，不能变成 "'path'"
        rendered = render_command('cmd --input "{input_video}"', input_video="/tmp/a b.mp4")
        self.assertEqual(rendered, "cmd --input '/tmp/a b.mp4'")

    def test_unknown_placeholder_left_alone(self) -> None:
        self.assertEqual(render_command("cmd {other}", input_video="/tmp/a"), "cmd {other}")

    @unittest.skipIf(sys.platform == "win32", "uses /bin/sh")
    def test_malicious_filename_cannot_execute_command(self) -> None:
        # 文件名不能含 /，所以在临时目录里用相对标记名，并把 cwd 切过去
        evil = self.root / "a$(touch pwned).mp4"
        evil.write_bytes(b"x")
        output = self.root / "out.srt"
        marker = self.root / "pwned"

        generator = CommandSubtitleGenerator("cat {input_video} > {output_srt}")
        with chdir(self.root):
            generator.generate(evil, output)

        # 命令读到的是那个字面文件名（引用正确），且 $() 没有被执行
        self.assertFalse(marker.exists(), "文件名里的 $() 被执行了")
        self.assertEqual(output.read_bytes(), b"x")

    @unittest.skipIf(sys.platform == "win32", "uses /bin/sh")
    def test_legacy_quoted_template_also_safe(self) -> None:
        evil = self.root / "b$(touch pwned2).mp4"
        evil.write_bytes(b"y")
        output = self.root / "out.srt"
        marker = self.root / "pwned2"

        generator = CommandSubtitleGenerator('cat "{input_video}" > "{output_srt}"')
        with chdir(self.root):
            generator.generate(evil, output)

        self.assertFalse(marker.exists(), "文件名里的 $() 被执行了")
        self.assertEqual(output.read_bytes(), b"y")

    def test_runner_receives_timeout_and_shell(self) -> None:
        runner = mock.Mock()
        runner.run.return_value = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        output = self.root / "out.srt"
        output.write_text("x", encoding="utf-8")

        generator = CommandSubtitleGenerator("true {input_video} {output_srt}", runner=runner, timeout=7)
        generator.generate(self.root / "in.mp4", output)

        kwargs = runner.run.call_args.kwargs
        self.assertEqual(kwargs["timeout"], 7)
        self.assertTrue(kwargs["shell"])


class QueueWorkerResilienceTests(unittest.TestCase):
    """P0-3 回归：作业收尾阶段的落盘/广播异常不得杀死 worker 线程。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.project_root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.project_root)
        (self.project_root / "a.mp4").write_bytes(b"fake-video")

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def _prepare_queue(self) -> None:
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.project_root),
                archive_dir=str(self.project_root / "archive"),
            )
        )
        self.service.scan_source_dir()

    def test_normal_failure_returns_queue_to_idle(self) -> None:
        self._prepare_queue()
        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=OSError("boom")):
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle(timeout=10))
        self.assertEqual(self.service.get_dashboard_state().queue.state, "idle")

    def test_save_error_in_failure_handler_does_not_wedge_queue(self) -> None:
        """作业失败 + manifest 落盘也失败（ENOSPC）：计数必须归零、状态必须回 idle。"""
        self._prepare_queue()
        enospc = OSError("No space left on device")
        with (
            mock.patch.object(self.service.queue, "run_preview_generation", side_effect=OSError("boom")),
            mock.patch.object(self.service.ledger, "save", side_effect=enospc),
        ):
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle(timeout=10))
        self.assertEqual(self.service.get_dashboard_state().queue.state, "idle")
        self.assertEqual(self.service.queue._running_jobs, 0)

    def test_save_error_in_stop_handler_does_not_wedge_queue(self) -> None:
        """停止路径同样受保护：stop + 落盘失败也不得卡死队列。"""
        self._prepare_queue()
        enospc = OSError("No space left on device")
        with (
            mock.patch.object(self.service.queue, "run_preview_generation", side_effect=QueueStopRequested("stop")),
            mock.patch.object(self.service.ledger, "save", side_effect=enospc),
        ):
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle(timeout=10))
        self.assertEqual(self.service.queue._running_jobs, 0)


class QueueRaceTests(unittest.TestCase):
    """P1-3/4/6 回归：部分截图误判已完成、删除与队列竞态、重复 start。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        (self.root / "a.mp4").write_bytes(b"fake-video")
        self._release = None

    def tearDown(self) -> None:
        if self._release is not None:
            self._release.set()
        self.service.close()
        self.tmpdir.cleanup()

    def _prepare(self) -> None:
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.root),
                archive_dir=str(self.root / "archive"),
            )
        )
        self.service.scan_source_dir()

    def _write_shots(self, video, count: int) -> None:
        preview_dir = self.service.cache_paths.preview_dir(video.video_id)
        preview_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, count + 1):
            (preview_dir / f"shot_{i:02d}.jpg").write_bytes(b"jpg")
        self.service.previews.invalidate(video.video_id)

    def test_partial_previews_are_still_pending(self) -> None:
        """中途停止留下的 1/6 张不能被当成「已完成」而永久跳过。"""
        self._prepare()
        video = self.service.index.videos[0]
        self._write_shots(video, 1)
        self.assertTrue(self.service.queue._needs_work(video))

    def test_complete_previews_not_needed(self) -> None:
        self._prepare()
        video = self.service.index.videos[0]
        self._write_shots(video, self.service.settings.screenshot_count)
        self.assertFalse(self.service.queue._needs_work(video))

    def _start_blocked_job(self):
        started = threading.Event()
        release = threading.Event()
        self._release = release

        def slow_job(video):
            started.set()
            release.wait(timeout=10)

        return started, release, slow_job

    def test_second_start_while_running_does_not_duplicate_jobs(self) -> None:
        self._prepare()
        started, release, slow_job = self._start_blocked_job()
        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=slow_job):
            self.service.enqueue_missing_jobs()
            self.assertTrue(started.wait(timeout=10))
            # 队列在跑时再次 start：不能把在途作业重复入队，不能清零计数
            self.service.enqueue_missing_jobs()
            self.assertEqual(self.service.queue._running_jobs, 1)
            self.assertEqual(len(self.service.queue._queued_ids), 0)
            self.assertEqual(self.service.queue.status.processed_videos, 0)
            release.set()
            self.assertTrue(self.service.wait_for_idle(timeout=10))

    def test_delete_rejected_while_job_inflight(self) -> None:
        """worker 已出队（可能还没置忙）时，删除必须被 is_inflight 拦下。"""
        self._prepare()
        started, release, slow_job = self._start_blocked_job()
        with mock.patch.object(self.service.queue, "run_preview_generation", side_effect=slow_job):
            self.service.enqueue_missing_jobs()
            self.assertTrue(started.wait(timeout=10))
            with self.assertRaisesRegex(RuntimeError, "busy"):
                self.service.delete_current()
            self.assertTrue((self.root / "a.mp4").exists())
            release.set()
            self.assertTrue(self.service.wait_for_idle(timeout=10))


class ProbeNegativeCacheTests(unittest.TestCase):
    """P1-10 回归：探测不出元数据的视频不得在每次状态构建时重起 ffprobe。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        (self.root / "a.mp4").write_bytes(b"fake-video")

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def _wait_probe_done(self) -> None:
        deadline = time.time() + 5
        while self.service._media_probe_inflight and time.time() < deadline:
            time.sleep(0.01)

    def test_failed_probe_not_retried_within_cooldown(self) -> None:
        video = self.service.index.videos[0] if self.service.index.videos else None
        if video is None:
            self.service.update_settings(
                SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
            )
            self.service.scan_source_dir()
            video = self.service.index.videos[0]

        with mock.patch.object(self.service.probe, "ffprobe_media", return_value={}) as probe:
            self.service._schedule_media_probe_if_needed(video)
            self._wait_probe_done()
            self.assertEqual(probe.call_count, 1)
            # 冷却期内：多次调度都不应再起 ffprobe（旧行为是每次状态读取都重试）
            for _ in range(3):
                self.service._schedule_media_probe_if_needed(video)
            time.sleep(0.05)
            self.assertEqual(probe.call_count, 1, "冷却期内不应再次探测")

    def test_concurrent_probe_capped(self) -> None:
        gate = threading.Event()

        def slow_probe(path):
            gate.wait(timeout=5)
            return {}

        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()
        videos = list(self.service.index.videos)
        for name in ("b.mp4", "c.mp4", "d.mp4"):
            (self.root / name).write_bytes(b"fake")
        self.service.scan_source_dir()
        videos = list(self.service.index.videos)

        with mock.patch.object(self.service.probe, "ffprobe_media", side_effect=slow_probe):
            for video in videos:
                self.service._schedule_media_probe_if_needed(video)
            time.sleep(0.1)
            self.assertLessEqual(self.service._media_probe_active, 2)
            gate.set()
            self._wait_probe_done()
            self.assertEqual(self.service._media_probe_active, 0)


class BulkCandidateCacheTests(unittest.TestCase):
    """P1-14 回归：同规则翻页/重开不再整库 ffprobe，批量探测只落盘一次。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        for name in ("a.mp4", "b.mp4"):
            (self.root / name).write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_same_rule_hits_cache_and_batches_manifest_saves(self) -> None:
        rule = BulkCleanupRule(enable_duration=True, max_duration_seconds=3600.0)

        with (
            mock.patch.object(self.service.probe, "ffprobe_media", return_value={"duration_seconds": 3.0, "width": 640, "height": 360}) as probe,
            mock.patch.object(self.service.ledger, "save", wraps=self.service.ledger.save) as save,
        ):
            self.service.bulk.preview(rule, 1, 20)
            first_probes = probe.call_count
            self.assertEqual(first_probes, 2, "首次收集应探测每个缺时长的视频")
            # 逐条探测不落盘，整批只写一次 manifest
            self.assertEqual(save.call_count, 1)

            # 同规则再次请求（翻页/全选/清除走的都是这条路）：零探测
            self.service.bulk.preview(rule, 1, 20)
            self.service.bulk.select_all(rule, 1, 20)
            self.assertEqual(probe.call_count, first_probes, "同规则不应重新探测")

    def test_probe_failure_not_cached_as_success(self) -> None:
        """探测失败的条目不进缓存语义坏区：下次收集仍会重试。"""
        rule = BulkCleanupRule(enable_duration=True, max_duration_seconds=3600.0)
        with mock.patch.object(self.service.probe, "ffprobe_media", return_value={}):
            self.service.bulk.preview(rule, 1, 20)
        # 失败 → 无 meta；换规则重收集时仍会尝试探测（不做负面缓存）
        with mock.patch.object(
            self.service.probe,
            "ffprobe_media",
            return_value={"duration_seconds": 3.0, "width": 640, "height": 360},
        ) as probe:
            self.service.bulk.preview(BulkCleanupRule(enable_size=True, max_size_bytes=1 << 20), 1, 20)
            self.service.bulk.preview(rule, 1, 20)
            self.assertEqual(probe.call_count, 2)




class SettingsSemanticsTests(unittest.TestCase):
    """P2 回归：部分更新嵌套对象不清空兄弟字段；未知字段拒绝。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_partial_nested_update_keeps_siblings(self) -> None:
        self.service.update_settings(
            SettingsUpdate(
                subtitle_generator=ProviderConfig(mode="command", command="my-cmd {input_video}")
            )
        )
        # 只改 mode，不动 command
        self.service.update_settings(
            SettingsUpdate(subtitle_generator=ProviderConfig(mode="local"))
        )
        self.assertEqual(self.service.settings.subtitle_generator.mode, "local")
        self.assertEqual(
            self.service.settings.subtitle_generator.command,
            "my-cmd {input_video}",
            "部分更新把 command 清空了",
        )

    def test_settings_update_rejects_unknown_fields(self) -> None:
        from pydantic import ValidationError

        with self.assertRaises(ValidationError):
            SettingsUpdate(sourc_dir="/typo")  # noqa: F841  拼写错误必须显式失败

    def test_hotkeys_partial_merge(self) -> None:
        self.service.update_settings(
            SettingsUpdate(hotkeys={"next": "ArrowRight", "prev": "ArrowLeft"})
        )
        self.service.update_settings(SettingsUpdate(hotkeys={"archive": "KeyA"}))
        hotkeys = self.service.settings.hotkeys
        self.assertEqual(hotkeys.get("next"), "ArrowRight")
        self.assertEqual(hotkeys.get("archive"), "KeyA")


class AtomicWriteTextTests(unittest.TestCase):
    """P2 批 E 回归：原子写 fsync 落盘、失败清临时文件、并发写不互踩。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmpdir.name)
        self.target = self.dir / "state.json"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _assert_no_tmp_leftovers(self) -> None:
        self.assertEqual(list(self.dir.glob("*.tmp")), [], "临时文件应被清理")

    def test_success_writes_content_and_cleans_tmp(self) -> None:
        atomic_write_text(self.target, '{"a": 1}')
        self.assertEqual(self.target.read_text(encoding="utf-8"), '{"a": 1}')
        self._assert_no_tmp_leftovers()

    def test_replace_failure_keeps_original_and_cleans_tmp(self) -> None:
        self.target.write_text("original", encoding="utf-8")
        with mock.patch("shizhen.config.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                atomic_write_text(self.target, "new content")
        self.assertEqual(self.target.read_text(encoding="utf-8"), "original")
        self._assert_no_tmp_leftovers()

    def test_concurrent_writes_leave_no_tmp_and_valid_content(self) -> None:
        def hammer(text: str) -> None:
            for _ in range(25):
                atomic_write_text(self.target, text)

        threads = [threading.Thread(target=hammer, args=(payload,)) for payload in ('"a"', '"b"')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertIn(self.target.read_text(encoding="utf-8"), {'"a"', '"b"'})
        self._assert_no_tmp_leftovers()


class VideoWindowCapTests(unittest.TestCase):
    """P2 批 E 回归：count 无上限的请求不再能撑爆响应。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        for i in range(230):
            (self.root / f"v{i:03d}.mp4").write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_oversized_count_is_capped(self) -> None:
        window = self.service.get_video_window(0, 10**9)
        self.assertEqual(window.count, VIDEO_WINDOW_MAX_COUNT)
        self.assertEqual(len(window.items), VIDEO_WINDOW_MAX_COUNT)


class ScannerMissingDirTests(unittest.TestCase):
    """P2 批 E 回归：不存在的源目录应报错，而不是被静默创建后扫个寂寞。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        self.service.update_settings(
            SettingsUpdate(
                source_dir=str(self.root / "typo-dir"),
                archive_dir=str(self.root / "archive"),
            )
        )

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_scan_does_not_create_missing_source_dir(self) -> None:
        with self.assertRaises(FileNotFoundError):
            self.service.scanner.scan()
        self.assertFalse((self.root / "typo-dir").exists(), "拼错的源目录不应被创建")


class BulkExecuteStopTests(unittest.TestCase):
    """P2 批 E 回归：服务关闭信号能中断批量删除循环，按已完成部分收尾。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        for name in ("a.mp4", "b.mp4"):
            (self.root / name).write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()
        self.rule = BulkCleanupRule(enable_duration=True, max_duration_seconds=3600.0)
        with mock.patch.object(
            self.service.probe,
            "ffprobe_media",
            return_value={"duration_seconds": 3.0, "width": 640, "height": 360},
        ):
            self.service.bulk.preview(self.rule, 1, 20)

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_execute_aborts_when_should_stop_is_true(self) -> None:
        deleted: list[str] = []
        result = self.service.bulk.execute(
            self.rule,
            [],
            wait=True,
            delete_video=lambda video: deleted.append(video.video_id),
            should_stop=lambda: True,
        )
        self.assertEqual(deleted, [])
        self.assertEqual(result.requested_count, 2)
        self.assertEqual(result.deleted_count, 0)
        self.assertEqual(result.failed_count, 0)
        self.assertFalse(self.service.bulk.progress.active)

    def test_service_shutdown_signal_stops_bulk_cleanup(self) -> None:
        self.service._shutdown.set()
        result = self.service.execute_bulk_cleanup(self.rule, [], wait=True)
        self.assertEqual(result.deleted_count, 0)
        self.service._shutdown.clear()

    def test_execute_without_stop_signal_still_deletes(self) -> None:
        deleted: list[str] = []
        result = self.service.bulk.execute(
            self.rule,
            [],
            wait=True,
            delete_video=lambda video: deleted.append(video.video_id),
        )
        self.assertEqual(len(deleted), 2)
        self.assertEqual(result.deleted_count, 2)


class ProbeShutdownTests(unittest.TestCase):
    """P2 批 E 回归：close() 后探测线程不再发起 ffprobe，active 计数归零。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        (self.root / "a.mp4").write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_probe_skipped_after_shutdown(self) -> None:
        video = self.service.index.snapshot()[0]
        self.assertFalse(has_media_meta(video))
        self.service._shutdown.set()
        with mock.patch.object(self.service.probe, "ffprobe_media") as ffprobe:
            self.service._schedule_media_probe_if_needed(video)
            self.service._wait_for_probes(timeout=2.0)
            self.assertEqual(self.service._media_probe_active, 0)
            ffprobe.assert_not_called()

    def test_retention_loop_exits_on_shutdown(self) -> None:
        with mock.patch.object(self.service, "purge_expired_trash") as purge:
            self.service._shutdown.set()
            self.service._retention_loop()
            purge.assert_not_called()

    def test_retention_loop_purges_periodically(self) -> None:
        done = threading.Event()

        with (
            mock.patch("shizhen.service.TRASH_RETENTION_INTERVAL_SECONDS", 0.01),
            mock.patch.object(self.service, "purge_expired_trash", side_effect=lambda: done.set()),
        ):
            worker = threading.Thread(target=self.service._retention_loop, daemon=True)
            worker.start()
            self.assertTrue(done.wait(timeout=5.0), "周期清理应在首个间隔后执行")
            self.service._shutdown.set()
            worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())


class ReserveTargetTests(unittest.TestCase):
    """三轮复审回归：同名搬移先原子占名，并发下不再互相覆盖。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_reserve_target_never_returns_same_name_twice(self) -> None:
        first = reserve_target(self.root, "movie.mp4")
        second = reserve_target(self.root, "movie.mp4")
        third = reserve_target(self.root, "movie.mp4")
        self.assertEqual([first.name, second.name, third.name], ["movie.mp4", "movie (1).mp4", "movie (2).mp4"])
        # 占位真实存在（原子占名），且都是空文件
        for path in (first, second, third):
            self.assertTrue(path.is_file())
            self.assertEqual(path.stat().st_size, 0)

    def test_move_to_unique_target_keeps_both_same_named_files(self) -> None:
        a_dir, b_dir = self.root / "a", self.root / "b"
        a_dir.mkdir()
        b_dir.mkdir()
        src_a, src_b = a_dir / "movie.mp4", b_dir / "movie.mp4"
        src_a.write_bytes(b"first-copy")
        src_b.write_bytes(b"second-copy")
        dest = self.root / "trash"

        moved_a = move_to_unique_target(src_a, dest / "movie.mp4")
        moved_b = move_to_unique_target(src_b, dest / "movie.mp4")

        self.assertNotEqual(moved_a, moved_b)
        self.assertEqual(moved_a.read_bytes(), b"first-copy")
        self.assertEqual(moved_b.read_bytes(), b"second-copy")
        self.assertFalse(src_a.exists())
        self.assertFalse(src_b.exists())

    def test_move_to_unique_target_rolls_back_placeholder_on_failure(self) -> None:
        src = self.root / "movie.mp4"
        src.write_bytes(b"payload")
        dest = self.root / "trash"

        with mock.patch(
            "shizhen.internals.fsutil.move_path_safely", side_effect=OSError("boom")
        ):
            with self.assertRaises(OSError):
                move_to_unique_target(src, dest / "movie.mp4")

        # 搬移失败：占位必须回滚，不留空文件；源文件仍在
        self.assertEqual(list(dest.iterdir()), [])
        self.assertTrue(src.exists())

    def test_same_device_move_skips_space_preflight(self) -> None:
        """同卷 rename 不消耗新空间：99% 满盘上大文件删除/归档不得被预检误杀。"""
        src = self.root / "movie.mp4"
        src.write_bytes(b"payload")
        dest = self.root / "dest"
        dest.mkdir()
        with mock.patch(
            "shizhen.internals.fsutil.ensure_free_space",
            side_effect=RuntimeError("insufficient disk space: fake"),
        ):
            move_path_safely(src, dest / "movie.mp4")
        self.assertEqual((dest / "movie.mp4").read_bytes(), b"payload")
        self.assertFalse(src.exists())

    def test_cross_device_move_still_preflights(self) -> None:
        src = self.root / "movie.mp4"
        src.write_bytes(b"payload")
        dest = self.root / "dest"
        dest.mkdir()
        with (
            mock.patch("shizhen.internals.fsutil._same_device", return_value=False),
            mock.patch(
                "shizhen.internals.fsutil.ensure_free_space",
                side_effect=RuntimeError("insufficient disk space: fake"),
            ) as preflight,
        ):
            with self.assertRaises(RuntimeError):
                move_path_safely(src, dest / "movie.mp4")
        preflight.assert_called_once()
        self.assertTrue(src.exists(), "预检失败时源文件必须原样保留")

    def test_rollback_keeps_completed_move_when_only_cleanup_failed(self) -> None:
        """replace 已完成、仅源清理失败时：成品是唯一副本，回滚不得删它。"""
        import os as _os

        src = self.root / "movie.mp4"
        src.write_bytes(b"payload")
        dest = self.root / "dest"
        dest.mkdir()

        def moved_then_failed(source, target):
            _os.replace(source, target)  # 模拟 replace 已完成
            raise OSError("source cleanup failed")

        with mock.patch("shizhen.internals.fsutil.move_path_safely", side_effect=moved_then_failed):
            with self.assertRaises(OSError):
                move_to_unique_target(src, dest / "movie.mp4")

        self.assertEqual((dest / "movie.mp4").read_bytes(), b"payload", "成品必须保留")

    def test_cross_device_failure_cleans_part_file(self) -> None:
        """跨卷复制中途失败（ENOSPC 现实场景）：.part 残片必须清掉。"""

        def failing_copy2(src, dst, **kwargs):
            Path(dst).write_bytes(b"partial")
            raise OSError("no space left on device")

        src = self.root / "movie.mp4"
        src.write_bytes(b"payload")
        dest = self.root / "dest"
        dest.mkdir()

        with (
            mock.patch("shizhen.internals.fsutil._same_device", return_value=False),
            mock.patch("shizhen.internals.fsutil.shutil.copy2", side_effect=failing_copy2),
        ):
            with self.assertRaises(OSError):
                move_path_safely(src, dest / "movie.mp4")

        self.assertEqual(list(dest.iterdir()), [], "半截 .part 文件必须清理")
        self.assertTrue(src.exists())


class JournalInPlaceUpdateTests(unittest.TestCase):
    """三轮复审回归：start() 原地更新，不再整字典替换回退并发 finish。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        (self.root / "a.mp4").write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_start_mutates_journal_in_place(self) -> None:
        journal = self.service.journal
        ref = journal._operations
        video = self.service.index.snapshot()[0]
        journal.start("op-1", "delete", video, str(self.root / "archive"))
        self.assertIs(journal._operations, ref, "start() 不应替换整个字典对象")
        journal.finish("op-1", status="completed")
        record = journal.get("op-1")
        self.assertIsNotNone(record)
        self.assertEqual(record.status, "completed")


class EventsBuilderResilienceTests(unittest.TestCase):
    """三轮复审回归：payload 构建抛错不再杀死唯一的构建线程。"""

    def test_builder_survives_payload_exception(self) -> None:
        calls = {"n": 0}

        def build() -> str:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return '{"ok": true}'

        broadcaster = StateBroadcaster(lock=threading.RLock(), build_payload=build)
        loop = asyncio.new_event_loop()
        queue: asyncio.Queue[str] = asyncio.Queue()
        broadcaster.subscribe(loop, queue)
        try:
            broadcaster.notify()
            time.sleep(0.3)  # 首次构建抛错（线程必须存活）
            broadcaster.notify()  # 下一次通知触发重建并推送
            deadline = time.time() + 5.0
            got = None
            while got is None and time.time() < deadline:
                loop.call_soon(loop.stop)
                loop.run_forever()
                try:
                    got = queue.get_nowait()
                except asyncio.QueueEmpty:
                    time.sleep(0.05)
            self.assertEqual(got, '{"ok": true}', "首次构建失败后线程应继续工作")
        finally:
            broadcaster.close()
            loop.close()


class QueuePrologueResilienceTests(unittest.TestCase):
    """三轮复审回归：worker 前置段抛错时计数回滚、线程存活、队列不卡 running。"""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.service = ShizhenService(self.root)
        for name in ("a.mp4", "b.mp4"):
            (self.root / name).write_bytes(b"fake-video")
        self.service.update_settings(
            SettingsUpdate(source_dir=str(self.root), archive_dir=str(self.root / "archive"))
        )
        self.service.scan_source_dir()

    def tearDown(self) -> None:
        self.service.close()
        self.tmpdir.cleanup()

    def test_setup_failure_does_not_kill_worker_or_leak_counter(self) -> None:
        original = self.service.queue.set_active_video
        calls = {"n": 0}

        def flaky(video):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom in setup")
            return original(video)

        with (
            mock.patch.object(self.service.queue, "set_active_video", side_effect=flaky),
            mock.patch.object(
                self.service.probe,
                "ffprobe_media",
                return_value={"duration_seconds": 3.0, "width": 640, "height": 360},
            ),
        ):
            self.service.enqueue_missing_jobs()
            self.assertTrue(self.service.wait_for_idle(timeout=20))

        state = self.service.get_dashboard_state()
        self.assertNotEqual(state.queue.state, "running", "前置段失败后队列不应卡 running")
        self.assertEqual(self.service.queue._running_jobs, 0, "计数必须归零")
        self.assertEqual(self.service.queue._inflight_ids, set())


if __name__ == "__main__":
    unittest.main()
