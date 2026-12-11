"""Background job queue: preview/subtitle generation workers."""
from __future__ import annotations

import json
import logging
import shlex
import shutil
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path

from .. import paths
from ..config import atomic_write_text
from ..models import AppSettings, QueueStatusModel, QueueWorkerStatusModel, VideoEntry
from ..providers import (
    CommandSubtitleGenerator,
    CommandSubtitleTranslator,
    StubSubtitleGenerator,
    StubSubtitleTranslator,
    SubtitleGenerator,
    SubtitleTranslator,
)
from .cache_paths import CachePaths
from .constants import QueueStopRequested
from .fsutil import SMALL_WRITE_MARGIN_BYTES, ensure_free_space
from .ledger import ManifestLedger
from .media_pipeline import MediaPipeline, delete_live_files, preview_positions
from .previews import PreviewCache, publish_preview_group
from .process_runner import ProcessRunner
from .videos import VideoIndex


class QueueEngine:
    """Worker threads that generate previews and subtitles."""

    def __init__(
        self,
        *,
        lock: threading.RLock,
        settings_provider: Callable[[], AppSettings],
        project_root: Path,
        index: VideoIndex,
        ledger: ManifestLedger,
        previews: PreviewCache,
        cache_paths: CachePaths,
        runner: ProcessRunner,
        media: MediaPipeline,
        ensure_duration: Callable[[VideoEntry], float],
        detect_language: Callable[[Path], str | None],
        scan_state: Callable[[], str],
        log,
        notify: Callable[[], None],
        before_preview: Callable[[VideoEntry], None] | None = None,
    ) -> None:
        self._lock = lock
        self._settings = settings_provider
        self._project_root = project_root
        self._index = index
        self._ledger = ledger
        self._previews = previews
        self._cache_paths = cache_paths
        self._runner = runner
        self._media = media
        self._ensure_duration = ensure_duration
        self._detect_language = detect_language
        self._scan_state = scan_state
        self._log = log
        self._notify = notify
        self._before_preview = before_preview

        self.status = QueueStatusModel()
        self._queue: deque[str] = deque()
        self._queued_ids: set[str] = set()
        self._stop_requested = False
        self._worker_threads: list[threading.Thread] = []
        self._worker_counter = 0
        self._running_jobs = 0
        # 出队后、收尾前的作业 id：服务层守卫与重复 start 防重入的唯一事实来源
        self._inflight_ids: set[str] = set()
        self._active_workers: dict[str, QueueWorkerStatusModel] = {}

    # ---- status / stage reporting ----

    def update_status(self, **changes: object) -> None:
        with self._lock:
            touched = False
            for key, value in changes.items():
                if not hasattr(self.status, key):
                    continue
                if getattr(self.status, key) != value:
                    setattr(self.status, key, value)
                    touched = True
            if touched:
                self.status.updated_at = time.time()
                self._notify()

    def _sync_active_workers_locked(self) -> None:
        workers = list(self._active_workers.values())
        workers.sort(key=lambda item: item.worker_name)
        self.status.active_workers = [worker.model_copy(deep=True) for worker in workers]
        if workers:
            lead = workers[0]
            self.status.current_video_id = lead.current_video_id
            self.status.current_video_name = lead.current_video_name
            self.status.current_stage = lead.current_stage
            self.status.current_detail = lead.current_detail
            self.status.stage_step_index = lead.stage_step_index
            self.status.stage_step_total = lead.stage_step_total
        else:
            self.status.current_video_id = None
            self.status.current_video_name = ""
            self.status.current_stage = ""
            self.status.current_detail = ""
            self.status.stage_step_index = 0
            self.status.stage_step_total = 0
        self.status.updated_at = time.time()

    @staticmethod
    def _worker_name() -> str:
        return threading.current_thread().name

    def _ensure_worker_progress_locked(self) -> QueueWorkerStatusModel:
        worker_name = self._worker_name()
        worker = self._active_workers.get(worker_name)
        if worker is None:
            worker = QueueWorkerStatusModel(worker_name=worker_name)
            self._active_workers[worker_name] = worker
        return worker

    def _update_current_worker(
        self,
        *,
        video: VideoEntry | None = None,
        stage: str | None = None,
        detail: str | None = None,
        step_index: int | None = None,
        step_total: int | None = None,
        clear: bool = False,
    ) -> None:
        with self._lock:
            if clear:
                self._active_workers.pop(self._worker_name(), None)
                self._sync_active_workers_locked()
                self._notify()
                return

            worker = self._ensure_worker_progress_locked()
            if video is not None:
                worker.current_video_id = video.video_id
                worker.current_video_name = video.path.name
            if stage is not None:
                worker.current_stage = stage
            if detail is not None:
                worker.current_detail = detail
            if step_index is not None:
                worker.stage_step_index = step_index
            if step_total is not None:
                worker.stage_step_total = step_total
            worker.updated_at = time.time()
            self._sync_active_workers_locked()
            self._notify()

    def set_active_video(self, video: VideoEntry | None) -> None:
        if video is None:
            self._update_current_worker(clear=True)
            return
        self._update_current_worker(video=video)

    def set_stage(
        self,
        stage: str,
        detail: str = "",
        *,
        step_index: int = 0,
        step_total: int = 0,
    ) -> None:
        self._update_current_worker(
            stage=stage,
            detail=detail,
            step_index=step_index,
            step_total=step_total,
        )

    def clear_stage(self) -> None:
        with self._lock:
            self._active_workers.clear()
            self._sync_active_workers_locked()

    def reset_status_for_rescan(self, *, force_idle: bool = False) -> None:
        """Scan 完成/清空时清零队列计数（与旧行为一致的条件语义）。"""
        with self._lock:
            changes: dict = {
                "queued_videos": 0,
                "processed_videos": 0,
                "total_videos": 0,
                "last_error": None,
            }
            if force_idle:
                changes["state"] = "idle"
                self._queue.clear()
                self._queued_ids.clear()
            self.update_status(**changes)
            self.clear_stage()

    # ---- subtitle providers ----

    def _subtitle_generator(self) -> SubtitleGenerator:
        config = self._settings().subtitle_generator
        if config.mode == "local":
            python_path = self._local_python()
            script_path = paths.scripts_dir(self._project_root) / "faster_whisper_srt.py"
            # 占位符不自己加引号：provider 会做 shell 安全引用
            command = (
                f'{shlex.quote(str(python_path))} {shlex.quote(str(script_path))} --input-video {{input_video}} '
                f"--output-srt {{output_srt}} --model {self._settings().local_whisper_model} --device cpu --compute-type int8"
            )
            return CommandSubtitleGenerator(command, runner=self._runner)
        if config.mode == "command":
            return CommandSubtitleGenerator(config.command, runner=self._runner)
        return StubSubtitleGenerator()

    def _subtitle_translator(self) -> SubtitleTranslator:
        config = self._settings().subtitle_translator
        if config.mode == "local":
            python_path = self._local_python()
            script_path = paths.scripts_dir(self._project_root) / "nllb_translate_srt.py"
            if not script_path.is_file():
                raise RuntimeError("本地翻译尚未提供，请在设置中配置命令翻译器")
            command = (
                f'{shlex.quote(str(python_path))} {shlex.quote(str(script_path))} --input-srt {{input_srt}} --output-srt {{output_srt}}'
            )
            return CommandSubtitleTranslator(command, runner=self._runner)
        if config.mode == "command":
            return CommandSubtitleTranslator(config.command, runner=self._runner)
        return StubSubtitleTranslator()

    def _local_python(self) -> Path:
        # 字幕脚本用独立解释器跑（避免把重模型加载进主进程）。
        # 跨平台：Linux/macOS 用 bin/python，Windows 用 Scripts/python.exe。
        candidates = paths.local_python_candidates(self._project_root)
        for candidate in candidates:
            if candidate.exists():
                return candidate
        raise RuntimeError(
            "local model environment is missing: "
            + ", ".join(str(c) for c in candidates)
        )

    # ---- job execution ----

    @staticmethod
    def _mark_busy(video: VideoEntry, busy: bool) -> None:
        video.is_busy = busy

    def run_preview_generation(self, video: VideoEntry) -> None:
        if self._before_preview:
            self._before_preview(video)
        self._mark_busy(video, True)
        try:
            preview_dir = self._cache_paths.preview_dir(video.video_id)
            self.set_active_video(video)
            self.set_stage("preview", f"prepare preview directory: {preview_dir}", step_total=self._settings().screenshot_count)
            self._log(logging.INFO, f"preview generation started: {video.path.name}", recent=True)
            preview_dir.mkdir(parents=True, exist_ok=True)
            settings = self._settings()
            count = settings.screenshot_count
            edge = settings.screenshot_max_edge
            ensure_free_space(preview_dir, count * 1024 * 1024, margin_bytes=SMALL_WRITE_MARGIN_BYTES)
            positions = preview_positions(self._ensure_duration(video), count)
            with tempfile.TemporaryDirectory(dir=preview_dir, prefix=".generating-") as temp:
                stage = Path(temp)
                for idx, position in enumerate(positions, start=1):
                    if self._is_stop_requested():
                        raise QueueStopRequested("queue stopped by user")
                    output = stage / f"shot_{idx:02d}.webp"
                    self.set_stage("preview", f"capture screenshot {idx}/{count} at {position:.2f}s",
                                   step_index=idx, step_total=count)
                    # Fit the displayed aspect ratio into the source bounds and the configured edge.
                    # WebP has square pixels, including for anamorphic input.
                    scale = (f"scale=w='max(1,round(min(min(iw,{edge}),min(ih,{edge})*dar)))':"
                             f"h='max(1,round(min(min(ih,{edge}),min(iw,{edge})/dar)))',setsar=1")
                    hw_args = self._media.vaapi_input_args()
                    args = ["ffmpeg", "-y", *hw_args, "-ss", f"{position:.3f}", "-i", str(video.path),
                            "-frames:v", "1", "-vf", scale, "-c:v", "libwebp", "-lossless", "0",
                            "-quality", str(settings.screenshot_webp_quality), "-pix_fmt", "yuv420p", str(output)]
                    completed = self._runner.run(args)
                    if completed.returncode != 0 and hw_args:
                        self._media.mark_hwaccel_broken()
                        self._log(logging.WARNING, f"vaapi screenshot failed, fallback cpu: {completed.stderr.strip()[:200]}", recent=True)
                        completed = self._runner.run(self._media.strip_vaapi_args(args))
                    if completed.returncode != 0:
                        raise RuntimeError(completed.stderr.strip() or "failed to generate WebP preview")
                    if not output.is_file() or output.stat().st_size == 0:
                        raise RuntimeError("ffmpeg produced no WebP preview")
                stat = video.path.stat()
                atomic_write_text(stage / "preview-times.json", json.dumps({
                    "size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                    "first_seconds": positions[0] if positions else 0, "count": count,
                }))
                with self._lock:
                    if self._is_stop_requested():
                        raise QueueStopRequested("queue stopped by user")
                    publish_preview_group(stage, preview_dir)
                    delete_live_files(preview_dir)
                    self._previews.invalidate(video.video_id)
                    entry = self._ledger.entry_for(video)
                    entry.last_error = None
                    self._ledger.save()
            self.set_stage("preview", f"generated {count}/{count} screenshots", step_index=count, step_total=count)
            self._log(logging.INFO, f"preview generation finished: {video.path.name} screenshots={count}", recent=True)
        finally:
            self._mark_busy(video, False)

    def run_original_subtitle(self, video: VideoEntry) -> None:
        self._mark_busy(video, True)
        try:
            entry = self._ledger.entry_for(video)
            subtitle_dir = self._cache_paths.subtitle_dir(video.video_id)
            self.set_active_video(video)
            self.set_stage("subtitle", f"prepare subtitle directory: {subtitle_dir}", step_total=3)
            self._log(logging.INFO, f"original subtitle generation started: {video.path.name}", recent=True)
            subtitle_dir.mkdir(parents=True, exist_ok=True)
            target = subtitle_dir / "original.srt"
            generator = self._subtitle_generator()
            self.set_stage("subtitle", "run subtitle generator", step_index=1, step_total=3)
            generator.generate(video.path, target)
            self.set_stage("subtitle", "detect subtitle language", step_index=2, step_total=3)
            language = self._detect_language(target)
            with self._lock:
                entry.original_subtitle = str(target)
                entry.detected_language = language
                entry.last_error = None
                self._ledger.save()
            language = language or "unknown"
            self.set_stage("subtitle", f"subtitle ready, language={language}", step_index=3, step_total=3)
            self._log(logging.INFO, f"original subtitle generation finished: {video.path.name} language={language}", recent=True)
        finally:
            self._mark_busy(video, False)

    def run_translated_subtitle(self, video: VideoEntry) -> None:
        self._mark_busy(video, True)
        try:
            entry = self._ledger.entry_for(video)
            self.set_active_video(video)
            self.set_stage("translate", "check original subtitle", step_index=1, step_total=3)
            self._log(logging.INFO, f"translated subtitle generation started: {video.path.name}", recent=True)
            if not entry.original_subtitle or not Path(entry.original_subtitle).exists():
                self.run_original_subtitle(video)
                entry = self._ledger.entry_for(video)
            if (entry.detected_language or "unknown") == "zh":
                translated_target = self._cache_paths.subtitle_dir(video.video_id) / "translated_zh.srt"
                self.set_stage("translate", "subtitle already in Chinese, copy result", step_index=2, step_total=3)
                shutil.copy2(entry.original_subtitle, translated_target)
                with self._lock:
                    entry.translated_subtitle = str(translated_target)
                    entry.last_error = None
                    self._ledger.save()
                self.set_stage("translate", "copied Chinese subtitle", step_index=3, step_total=3)
                self._log(logging.INFO, f"translated subtitle skipped copy: {video.path.name}", recent=True)
                return
            target = self._cache_paths.subtitle_dir(video.video_id) / "translated_zh.srt"
            translator = self._subtitle_translator()
            self.set_stage("translate", "run subtitle translator", step_index=2, step_total=3)
            translator.translate_to_chinese(Path(entry.original_subtitle), target)
            with self._lock:
                entry.translated_subtitle = str(target)
                entry.last_error = None
                self._ledger.save()
            self.set_stage("translate", "translated subtitle ready", step_index=3, step_total=3)
            self._log(logging.INFO, f"translated subtitle generation finished: {video.path.name}", recent=True)
        finally:
            self._mark_busy(video, False)

    def _process_video_job(self, video: VideoEntry) -> None:
        if self._needs_work(video):
            self.run_preview_generation(video)
        else:
            self.set_stage("skipped", "preview already exists")
            self._log(logging.INFO, f"queue item skipped: preview already exists for {video.path.name}")
        # 截图已完成但字幕缺失的库也能在开启设置后由队列补齐
        self._run_optional_subtitles(video)

    def _run_optional_subtitles(self, video: VideoEntry) -> None:
        """auto_generate_subtitles / auto_translate_subtitles 的队列接线。

        这两个设置此前只持久化、对队列零作用（dead switch）；阶段标签
        「生成原始字幕/翻译中文字幕」与 job 方法早已存在，只是管线从未调用。
        失败走常规作业失败路径（last_error + 状态可见）。
        """
        settings = self._settings()
        if not (settings.auto_generate_subtitles or settings.auto_translate_subtitles):
            return
        entry = self._ledger.entry_for(video)
        if settings.auto_generate_subtitles and not (
            entry.original_subtitle and Path(entry.original_subtitle).exists()
        ):
            self.run_original_subtitle(video)
            entry = self._ledger.entry_for(video)
        if settings.auto_translate_subtitles and not (
            entry.translated_subtitle and Path(entry.translated_subtitle).exists()
        ):
            self.run_translated_subtitle(video)

    # ---- lifecycle ----

    def _needs_work(self, video: VideoEntry) -> bool:
        """截图不足（一张没有，或中途停止/失败留下半套）就算待处理。

        只按「非空」判断会让停止留下的 1/6 张被当成已完成，该视频从此
        永远显示不完整截图且不报错（P1-3）。
        """
        if not self._settings().auto_generate_previews:
            return False
        expected = max(1, int(self._settings().screenshot_count))
        return len(self._previews.files_for(video.video_id)) < expected

    def _needs_subtitles(self, video: VideoEntry) -> bool:
        settings = self._settings()
        if not (settings.auto_generate_subtitles or settings.auto_translate_subtitles):
            return False
        entry = self._ledger.entry_for(video)
        original = bool(entry.original_subtitle and Path(entry.original_subtitle).is_file())
        translated = bool(entry.translated_subtitle and Path(entry.translated_subtitle).is_file())
        return (settings.auto_generate_subtitles and not original) or (settings.auto_translate_subtitles and not translated)

    def _is_stop_requested(self) -> bool:
        with self._lock:
            return self._stop_requested

    def enqueue_missing(self) -> None:
        with self._lock:
            if self._scan_state() in {"running", "stopping"}:
                raise RuntimeError("scan is still running, please wait for it to finish")
            if not self._index.videos:
                self._log(logging.INFO, "queue start skipped: no videos available", recent=True)
                return

            self._stop_requested = False
            pending_ids: list[str] = []
            for video in self._index.videos:
                # 已处理（归档/删除/已整理）的条目不再入队
                if video.status != "pending":
                    continue
                if video.video_id in self._queued_ids:
                    continue
                # 正在处理的作业不能重复入队：出队后 id 已从 _queued_ids 移除，
                # 二次 start 会把同一视频再排一遍，两个 worker 同时写一组截图
                if video.video_id in self._inflight_ids:
                    continue
                if self._needs_work(video) or self._needs_subtitles(video):
                    pending_ids.append(video.video_id)

            if not pending_ids and not self._queue:
                if self._inflight_ids:
                    self._log(
                        logging.INFO,
                        "queue start skipped: all pending work already in flight",
                        recent=True,
                    )
                    return
                self.update_status(
                    state="idle",
                    processed_videos=0,
                    total_videos=0,
                    queued_videos=0,
                    last_error=None,
                )
                self.clear_stage()
                self._log(logging.INFO, "queue start skipped: no pending work", recent=True)
                return

            for video_id in pending_ids:
                self._queue.append(video_id)
                self._queued_ids.add(video_id)

            total_jobs = len(self._queue)
            if self.status.state == "running":
                # 运行中补投：保留进度计数，只加增量（P1-6：重置 _running_jobs 会破坏收尾判定）
                self.update_status(
                    total_videos=self.status.total_videos + len(pending_ids),
                    queued_videos=total_jobs,
                )
            else:
                self.update_status(
                    state="running",
                    processed_videos=0,
                    total_videos=total_jobs,
                    queued_videos=total_jobs,
                    last_error=None,
                )
            self.clear_stage()
            self._log(logging.INFO, f"queue started: queued={total_jobs}", recent=True)
            alive_workers = [thread for thread in self._worker_threads if thread.is_alive()]
            self._worker_threads = alive_workers
            missing_workers = max(0, min(self._settings().queue_workers, total_jobs) - len(alive_workers))
            for _ in range(missing_workers):
                self._worker_counter += 1
                worker = threading.Thread(
                    target=self._worker_loop,
                    name=f"queue-worker-{self._worker_counter}",
                    daemon=True,
                )
                self._worker_threads.append(worker)
                worker.start()

    def is_stopping(self) -> bool:
        """外部进程（ProcessRunner）询问是否该放弃当前子进程。"""
        with self._lock:
            return self.status.state in {"stopping"}

    def is_inflight(self, video_id: str) -> bool:
        """该视频是否正在被某个 worker 处理（含出队后尚未置忙的窗口）。"""
        with self._lock:
            return video_id in self._inflight_ids

    def active_ids(self) -> set[str]:
        """排队中或正在生成的 id（扫描 GC 的保留集合：不能删正在写的缓存）。"""
        with self._lock:
            return set(self._queued_ids) | set(self._inflight_ids)

    def request_stop(self) -> None:
        with self._lock:
            if self.status.state == "running":
                self._stop_requested = True
                self._queue.clear()
                self._queued_ids.clear()
                self.update_status(state="stopping", queued_videos=0)
                self._log(logging.INFO, "queue stop requested", recent=True)

    def _worker_loop(self) -> None:
        while True:
            stopped_current_job = False
            with self._lock:
                if not self._queue:
                    if self._running_jobs > 0:
                        return
                    final_state = "stopped" if self._stop_requested else "idle"
                    self.update_status(state=final_state, queued_videos=0)
                    self.clear_stage()
                    self._queued_ids.clear()
                    self._stop_requested = False
                    self._worker_threads = [thread for thread in self._worker_threads if thread.is_alive()]
                    self._log(logging.INFO, f"queue finished: state={final_state}", recent=True)
                    return

                video_id = self._queue.popleft()
                self._queued_ids.discard(video_id)
                video = self._index.find(video_id)
                self.update_status(queued_videos=len(self._queue))
                if video is None:
                    self._log(logging.WARNING, f"queue item missing: video_id={video_id}", recent=True)
                    continue
                self._running_jobs += 1
                self._inflight_ids.add(video_id)
                # 出队即在锁内标记忙碌：原来的 _mark_busy 在锁外执行，
                # 出队到置忙之间的窗口里删除/归档能通过 is_busy 检查（P1-4）
                video.is_busy = True
                try:
                    self.set_active_video(video)
                    self.set_stage("pending", "prepare current video")
                    self._log(logging.INFO, f"processing queued video: {video.path.name}", recent=True)
                except Exception:
                    # 前置段抛错不能带着计数逃出循环：否则线程死亡、计数不归零、
                    # 队列永久卡 running（与 P0-3 同一类故障，这里补上同类兜底）
                    self._running_jobs = max(0, self._running_jobs - 1)
                    self._inflight_ids.discard(video_id)
                    video.is_busy = False
                    self._log(logging.ERROR, f"queue item setup failed: {video.path.name}", recent=True, exc_info=True)
                    continue

            try:
                try:
                    self._process_video_job(video)
                except QueueStopRequested:
                    stopped_current_job = True
                    self._record_job_stopped(video)
                except Exception as exc:
                    self._record_job_failure(video, exc)
            finally:
                # P0-3：计数递减必须无条件执行。此前它写在 try/except 之后，
                # handler 内部的落盘/广播一旦抛错（ENOSPC 是现实触发源），
                # 异常逸出 _worker_loop，线程死亡且 _running_jobs 永不归零，
                # 队列永久卡在 running、stop 无效、close 超时。
                with self._lock:
                    self._running_jobs = max(0, self._running_jobs - 1)
                    self._inflight_ids.discard(video_id)
                    video.is_busy = False
                queue_finished = self._finish_job_bookkeeping(stopped_current_job)
            if queue_finished:
                return

    def _record_job_stopped(self, video: VideoEntry) -> None:
        """用户停止任务：清 last_error 并落盘。写盘失败不得杀死 worker。"""
        with self._lock:
            try:
                entry = self._ledger.entry_for(video)
                entry.last_error = None
                self._log(logging.INFO, f"video processing stopped: {video.path.name}", recent=True)
                self._ledger.save()
            except Exception:
                self._log(logging.WARNING, f"failed to record job stop: {video.path.name}", recent=True)

    def _record_job_failure(self, video: VideoEntry, exc: Exception) -> None:
        """记录失败原因并落盘。manifest 写满盘等异常不能让线程死亡。"""
        with self._lock:
            try:
                entry = self._ledger.entry_for(video)
                entry.last_error = str(exc)
                self.update_status(last_error=str(exc))
                self._log(
                    logging.ERROR,
                    f"video processing failed: {video.path.name} error={exc}",
                    recent=True,
                    exc_info=True,
                )
            except Exception:
                self._log(logging.WARNING, f"failed to record job error: {video.path.name}", recent=True)
            try:
                self._ledger.save()
            except Exception:
                self._log(
                    logging.WARNING,
                    f"failed to persist last_error to manifest: {video.path.name}",
                    recent=True,
                )

    def _finish_job_bookkeeping(self, stopped_current_job: bool) -> bool:
        """作业收尾：processed 计数、worker 行清理与 idle 判定。

        返回 True 表示队列已清空且无在途作业，worker 线程可以退出。
        这里的 update_status 会触发状态广播（含磁盘 I/O），失败时只记日志——
        下一轮迭代开头的空闲检查会把状态拉回一致。
        """
        try:
            with self._lock:
                if not stopped_current_job:
                    self.update_status(processed_videos=self.status.processed_videos + 1)
                    self.set_stage("done", "waiting for next task")
                self._update_current_worker(clear=True)
                if self._stop_requested:
                    self._queue.clear()
                    self.update_status(queued_videos=0)
                if not self._queue and self._running_jobs == 0:
                    final_state = "stopped" if self._stop_requested else "idle"
                    self.update_status(state=final_state, queued_videos=0)
                    self._queued_ids.clear()
                    self._stop_requested = False
                    self._log(logging.INFO, f"queue finished: state={final_state}", recent=True)
                    return True
        except Exception:
            self._log(logging.WARNING, "queue status update failed after job; next loop reconciles", recent=True)
        return False

    def wait_for_idle(self, timeout: float = 15.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self.status.state in {"idle", "stopped"} and not self._queue and self._running_jobs == 0:
                    return True
            time.sleep(0.05)
        return False
